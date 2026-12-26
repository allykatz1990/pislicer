"""
thumbnail.py: draws a picture of the sliced plate and puts it in the G-code.

Why this exists
---------------
The picture a printer shows when you pick a file on its screen (and the one
Mainsail/Fluidd show) is a PNG stored inside the G-code, between
"; thumbnail begin WxH LEN" and "; thumbnail end" comment lines. OrcaSlicer's
desktop app renders it with OpenGL, but its command line never does: in
OrcaSlicer.cpp the CLI calls export_gcode(..., nullptr) with no thumbnail
callback (checked against OrcaSlicer's source, Dec 2026). So G-code from the
Pi had no picture.

What it does
------------
1. Reads the toolpaths from the finished G-code (no OpenGL, no GPU: plain
   Python and Pillow, so it runs on any Pi).
2. Draws them from the front-right and above, like a slicer's plate view, in
   the filament's colour, shaded by height.
3. Writes one picture for each size the printer profile asks for in its
   "thumbnails" setting (the Kobra S1 profile asks for "230x110/PNG"), in the
   exact block format OrcaSlicer's desktop app writes, right after the
   G-code's header block, where printers and Moonraker look for it.
4. Saves a bigger copy as out/preview.png for the job card on the web page.

Any failure here is logged and ignored: a missing picture never fails a slice.
Set PISLICER_THUMBNAILS=0 to turn it off.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import math
import os
import pathlib
import re
import shutil
from array import array

log = logging.getLogger("pislicer.thumbnail")

DEFAULT_SIZES = [(230, 110, "PNG")]     # the Kobra S1's own setting, used if a profile has none
PREVIEW_SIZE = (480, 360)              # the web page's job card picture
DEFAULT_COLOUR = (245, 166, 35)        # orange, when the filament has no colour set
MAX_SEGMENTS = 400_000                 # keeps drawing time bounded on a Pi

# Feature types that make the outside of a print. Drawing only these gives the
# clean "finished part" look and skips the infill nobody can see.
SURFACE_TYPES = ("outer wall", "external perimeter", "overhang", "top surface", "top solid",
                 "ironing", "bridge", "bottom surface", "brim", "skirt")


def enabled() -> bool:
    return os.environ.get("PISLICER_THUMBNAILS", "1") not in ("0", "false", "no")


# ---------------------------------------------------------------------------
# Reading settings from the profiles
# ---------------------------------------------------------------------------

def sizes_from_profile(machine: dict) -> list[tuple[int, int, str]]:
    """
    The "thumbnails" setting, e.g. "230x110/PNG, 96x96/PNG" (a string or a list).
    Only PNG and JPG can be written here; any other format (QOI, ColPic, BTT)
    falls back to PNG at the same size.
    """
    raw = machine.get("thumbnails")
    if isinstance(raw, list):
        raw = ",".join(str(x) for x in raw)
    out = []
    for part in re.split(r"[,;]", str(raw or "")):
        m = re.match(r"\s*(\d+)\s*x\s*(\d+)(?:\s*/\s*(\w+))?", part)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            fmt = (m.group(3) or machine.get("thumbnails_format") or "PNG").upper()
            if 8 <= w <= 1024 and 8 <= h <= 1024:
                out.append((w, h, "JPG" if fmt in ("JPG", "JPEG") else "PNG"))
    return out or list(DEFAULT_SIZES)


def colour_from_filament(filament: dict) -> tuple[int, int, int]:
    """filament_colour is a list like ["#1A1A1A"]; the first one is the plate's colour."""
    value = filament.get("filament_colour") or filament.get("default_filament_colour")
    if isinstance(value, list):
        value = value[0] if value else ""
    m = re.match(r"#?([0-9a-fA-F]{6})", str(value or ""))
    if not m:
        return DEFAULT_COLOUR
    h = m.group(1)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def bed_from_profile(machine: dict):
    """printable_area like ["0x0","250x0","250x250","0x250"] -> [x0, y0, x1, y1]."""
    pts = []
    for p in machine.get("printable_area") or []:
        m = re.match(r"\s*(-?[\d.]+)\s*x\s*(-?[\d.]+)", str(p))
        if m:
            pts.append((float(m.group(1)), float(m.group(2))))
    if len(pts) < 3:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


# ---------------------------------------------------------------------------
# Reading the toolpaths
# ---------------------------------------------------------------------------

def has_thumbnail(gcode: pathlib.Path) -> bool:
    """True when the G-code already carries a picture (a newer Orca might add one)."""
    with open(gcode, "rb") as fh:
        head = fh.read(400_000)
    return re.search(rb";\s*thumbnail(?:_\w+)?\s+begin", head) is not None


def read_segments(gcode: pathlib.Path):
    """
    Every extruding move as (x0, y0, x1, y1, z), in one flat float array.
    Handles absolute/relative moves (G90/G91) and extrusion (M82/M83), G92 E
    resets, and G2/G3 arcs (OrcaSlicer's "arc fitting" option writes those).
    Returns surface segments when the G-code labels features (;TYPE: lines),
    otherwise every extruding segment.
    """
    surface, other = array("f"), array("f")
    x = y = z = e = 0.0
    abs_xyz, abs_e = True, True
    is_surface, labelled = True, False
    with open(gcode, "r", errors="replace") as fh:
        for line in fh:
            if line.startswith(";"):
                low = line.lower()
                if low.startswith((";type:", "; feature:")):
                    labelled = True
                    t = low.split(":", 1)[1].strip()
                    is_surface = any(s in t for s in SURFACE_TYPES)
                continue
            words = line.split(";", 1)[0].split()
            if not words:
                continue
            cmd = words[0].upper()
            if cmd in ("G0", "G1", "G2", "G3"):
                nx, ny, nz, ne, i, j = x, y, z, None, 0.0, 0.0
                for w in words[1:]:
                    k = w[0].upper()
                    try:
                        v = float(w[1:])
                    except ValueError:
                        continue
                    if k == "X":
                        nx = v if abs_xyz else x + v
                    elif k == "Y":
                        ny = v if abs_xyz else y + v
                    elif k == "Z":
                        nz = v if abs_xyz else z + v
                    elif k == "E":
                        ne = v if abs_e else e + v
                    elif k == "I":
                        i = v
                    elif k == "J":
                        j = v
                extruding = ne is not None and ne > e + 1e-6 and (nx != x or ny != y)
                if extruding:
                    target = surface if is_surface else other
                    if cmd in ("G2", "G3") and (i or j):
                        pts = _arc_points(x, y, nx, ny, i, j, cmd == "G2")
                    else:
                        pts = [(x, y), (nx, ny)]
                    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                        target.extend((ax, ay, bx, by, nz))
                x, y, z = nx, ny, nz
                if ne is not None:
                    e = ne
            elif cmd == "G90":
                abs_xyz = True
            elif cmd == "G91":
                abs_xyz = False
            elif cmd == "M82":
                abs_e = True
            elif cmd == "M83":
                abs_e = False
            elif cmd == "G92":
                for w in words[1:]:
                    if w[:1].upper() == "E":
                        try:
                            e = float(w[1:])
                        except ValueError:
                            pass
    segs = surface if labelled and len(surface) else surface + other
    return segs


def _arc_points(x0, y0, x1, y1, i, j, clockwise):
    """Split a G2/G3 arc into short straight pieces (about 10 degrees each)."""
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if clockwise:
        while a1 >= a0:
            a1 -= 2 * math.pi
    else:
        while a1 <= a0:
            a1 += 2 * math.pi
    n = max(2, int(abs(a1 - a0) / math.radians(10)) + 1)
    pts = [(cx + r * math.cos(a0 + (a1 - a0) * k / n), cy + r * math.sin(a0 + (a1 - a0) * k / n))
           for k in range(n)]
    pts.append((x1, y1))
    return pts


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------

def render(segs, width: int, height: int, colour, line_mm: float = 0.45):
    """
    Draw the segments from the front-right, looking down 35 degrees, on a
    transparent background (what OrcaSlicer's own thumbnails use). Drawn at 3x
    and scaled down, which smooths the lines.
    """
    from PIL import Image, ImageDraw     # imported here so the app starts without Pillow

    n = len(segs) // 5
    if n == 0:
        raise ValueError("no extrusion moves in the G-code")
    stride = max(1, n // MAX_SEGMENTS)   # thin out very large prints evenly

    # Centre of the toolpaths, so the view rotates around the part, not the bed.
    xs, ys = segs[0::5], segs[1::5]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    zs = segs[4::5]
    zmin, zmax = min(zs), max(zs)

    az, el = math.radians(-35), math.radians(35)
    ca, sa, ce, se = math.cos(az), math.sin(az), math.cos(el), math.sin(el)

    def project(px, py, pz):
        rx = (px - cx) * ca - (py - cy) * sa          # turn around the vertical axis
        ry = (px - cx) * sa + (py - cy) * ca          # distance away from the viewer
        return rx, -(pz * ce + ry * se)               # screen x, screen y (down)

    # Light comes from the viewer's upper left. A wall faces the light more or
    # less depending on its direction on the bed, which gives the round, solid
    # look; the sign of the wall's normal isn't known, so abs() is used.
    lx, ly = math.cos(az + math.radians(120)), math.sin(az + math.radians(120))
    pts = []
    for k in range(0, n, stride):
        b = k * 5
        x0, y0, x1, y1, z = segs[b], segs[b + 1], segs[b + 2], segs[b + 3], segs[b + 4]
        a = project(x0, y0, z)
        c = project(x1, y1, z)
        dx, dy = x1 - x0, y1 - y0
        ln = math.hypot(dx, dy) or 1.0
        facing = abs((dy * lx - dx * ly) / ln)
        # Depth along the view direction: farther and lower first (painter's order).
        my = ((x0 + x1) / 2 - cx) * sa + ((y0 + y1) / 2 - cy) * ca
        depth = my * ce - z * se
        pts.append((depth, a, c, z, facing))
    pts.sort(key=lambda t: -t[0])

    sx = [p[1][0] for p in pts] + [p[2][0] for p in pts]
    sy = [p[1][1] for p in pts] + [p[2][1] for p in pts]
    minx, maxx, miny, maxy = min(sx), max(sx), min(sy), max(sy)
    ss = 3                                             # supersampling factor
    W, H = width * ss, height * ss
    margin = 0.08
    scale = min(W * (1 - 2 * margin) / max(maxx - minx, 1e-3),
                H * (1 - 2 * margin) / max(maxy - miny, 1e-3))
    ox = W / 2 - (minx + maxx) / 2 * scale
    oy = H / 2 - (miny + maxy) / 2 * scale
    lw = max(1, int(round(line_mm * scale)))

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    span = max(zmax - zmin, 1e-3)
    dark = sum(colour) < 120
    # Near-black filament: draw it as charcoal so the shading still shows.
    r0, g0, b0 = (max(colour[0], 60), max(colour[1], 60), max(colour[2], 64)) if dark else colour
    for (_, a, c, z, facing) in pts:
        shade = 0.45 + 0.35 * facing + 0.2 * (z - zmin) / span   # light + a little height
        col = (min(255, int(r0 * shade * 1.15)), min(255, int(g0 * shade * 1.15)),
               min(255, int(b0 * shade * 1.15)), 255)
        draw.line((a[0] * scale + ox, a[1] * scale + oy, c[0] * scale + ox, c[1] * scale + oy),
                  fill=col, width=lw)
    # A very dark filament would vanish on a dark printer screen: give it a
    # light outline so the shape still shows.
    if dark:
        from PIL import ImageFilter
        alpha = img.split()[3]
        edge = alpha.filter(ImageFilter.MaxFilter(ss * 2 + 1))
        halo = Image.new("RGBA", (W, H), (150, 150, 150, 255))
        halo.putalpha(edge)
        img = Image.alpha_composite(halo, img)
    return img.resize((width, height), Image.LANCZOS)


def _encode(img, fmt: str) -> bytes:
    buf = io.BytesIO()
    if fmt == "JPG":
        from PIL import Image
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(img, mask=img.split()[3])
        flat.save(buf, "JPEG", quality=85)
    else:
        img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def block(pictures: list[tuple[int, int, str, bytes]]) -> str:
    """
    The comment block, byte for byte the layout OrcaSlicer's desktop app writes
    (src/libslic3r/GCode/Thumbnails.hpp): base64 in rows of 78 characters.
    """
    out = []
    for w, h, fmt, data in pictures:
        tag = "thumbnail_JPG" if fmt == "JPG" else "thumbnail"
        enc = base64.b64encode(data).decode()
        out.append("; THUMBNAIL_BLOCK_START\n")
        out.append(f"\n;\n; {tag} begin {w}x{h} {len(enc)}\n")
        for k in range(0, len(enc), 78):
            out.append(f"; {enc[k:k + 78]}\n")
        out.append(f"; {tag} end\n")
        out.append("; THUMBNAIL_BLOCK_END\n\n")
    return "".join(out)


def insert_block(gcode: pathlib.Path, text: str) -> None:
    """
    Put the block right after "; HEADER_BLOCK_END" (where Orca puts its own),
    or at the very top if there's no header block. Streams the file, so a big
    G-code file never has to fit in memory.
    """
    tmp = gcode.with_suffix(gcode.suffix + ".tmp")
    with open(gcode, "r", errors="replace", newline="") as src, open(tmp, "w", newline="") as dst:
        head = []
        for _ in range(400):                       # the header block is near the top
            line = src.readline()
            if not line:
                break
            head.append(line)
            if line.strip().upper() == "; HEADER_BLOCK_END":
                break
        if head and head[-1].strip().upper() == "; HEADER_BLOCK_END":
            dst.writelines(head)
            dst.write("\n" + text)
        else:
            dst.write(text)
            dst.writelines(head)
        shutil.copyfileobj(src, dst, 1 << 20)
    tmp.replace(gcode)


def extract_largest(gcode: pathlib.Path):
    """The biggest PNG already in a G-code file, as bytes (or None)."""
    with open(gcode, "r", errors="replace") as fh:
        head = fh.read(2_000_000)
    best = None
    for m in re.finditer(r";\s*thumbnail\s+begin\s+(\d+)x(\d+)\s+\d+\s*\n(.*?);\s*thumbnail\s+end",
                         head, re.S):
        w, h = int(m.group(1)), int(m.group(2))
        data = "".join(l.lstrip("; ").strip() for l in m.group(3).splitlines())
        if best is None or w * h > best[0]:
            try:
                best = (w * h, base64.b64decode(data))
            except ValueError:
                continue
    return best[1] if best else None


# ---------------------------------------------------------------------------
# The one call the job worker makes
# ---------------------------------------------------------------------------

def add_to_gcode(gcode: pathlib.Path, machine_json: pathlib.Path, filament_json: pathlib.Path,
                 preview_png: pathlib.Path) -> dict:
    """
    Embed the printer's thumbnails (unless the G-code already has some) and
    save the web preview. Returns what was done, for the job record.
    """
    machine = json.loads(machine_json.read_text())
    filament = json.loads(filament_json.read_text())
    info = {"bed": bed_from_profile(machine), "embedded": [], "preview": False}
    if has_thumbnail(gcode):
        data = extract_largest(gcode)
        if data:
            preview_png.write_bytes(data)
            info["preview"] = True
        info["embedded"] = ["already in the G-code"]
        return info
    segs = read_segments(gcode)
    colour = colour_from_filament(filament)
    pictures = []
    for w, h, fmt in sizes_from_profile(machine):
        pictures.append((w, h, fmt, _encode(render(segs, w, h, colour), fmt)))
    insert_block(gcode, block(pictures))
    info["embedded"] = [f"{w}x{h} {fmt}" for w, h, fmt, _ in pictures]
    render(segs, *PREVIEW_SIZE, colour).save(preview_png, "PNG", optimize=True)
    info["preview"] = True
    return info

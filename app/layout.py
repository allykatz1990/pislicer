"""
layout.py: a plate that another program laid out, every part with its place.

MonsterMate packs the parts of a whole project onto as few plates as it can and shows them
before anything is sliced. So here nothing may be moved again. OrcaSlicer's command line
takes such a plate as a list (--load-assemble-list): a file, a place and settings for every
piece. It can't turn a part, so each one is turned here first, flat on the bed only.

A piece may be the mirror image of its file ("mirror": true, left to right, before it is turned).
Places are in mm from the front left corner of the bed to the front left corner of the
part's outline, after it was turned.
"""
import json
import math
import pathlib
import re

from . import config, mirror

# Options of a slice that would move or turn what is laid out. They are left out.
MOVES = ("auto_orient", "rotate_z", "scale_pct", "ensure_on_bed", "repair")


def clean(part: dict) -> dict:
    """{"at": [...], "settings": {...}, "as_is", "mirrored"} of one part, checked. ValueError if it makes no sense."""
    at = []
    for a in part["at"][:config.MAX_COPIES]:
        x, y, spin = float(a["x"]), float(a["y"]), float(a.get("spin") or 0)
        if not (0 <= x < 5000 and 0 <= y < 5000 and math.isfinite(spin)):
            raise ValueError("off the bed")
        at.append({"x": x, "y": y, "spin": spin % 360, **({"mirror": True} if a.get("mirror") is True else {})})
    s, out = part.get("settings") or {}, {}
    if s.get("walls"):
        out["walls"] = max(1, min(20, int(s["walls"])))
    if s.get("infill_pct") is not None:
        out["infill_pct"] = max(0, min(100, int(s["infill_pct"])))
    if s.get("supports") is not None:
        out["supports"] = bool(s["supports"])
    return {"at": at, "settings": out, "as_is": sum("mirror" not in a for a in at), "mirrored": sum("mirror" in a for a in at)}


def _points(values) -> list:
    """Orca's outlines: ["0x0", "250x0", ...] -> [[0, 0], [250, 0], ...]"""
    values = values.split(",") if isinstance(values, str) else values or []
    return [[float(n) for n in v.split("x")] for v in values if re.fullmatch(r"\s*-?[\d.]+x-?[\d.]+\s*", str(v))]


def bed(machine: dict) -> dict:
    """What a printer profile says about its bed: size, where it begins, its shape if it isn't a rectangle, no-go areas."""
    area = _points(machine.get("printable_area"))
    if len(area) < 3:
        return {}
    low, high = ([f(p[i] for p in area) for i in (0, 1)] for f in (min, max))
    tall = machine.get("printable_height")
    tall = float((tall[0] if isinstance(tall, list) else tall) or 0)
    out = {"bed": [high[0] - low[0], high[1] - low[1], tall or 1000.0], "bed_low": low}
    if len(area) != 4 or any(p[i] not in (low[i], high[i]) for p in area for i in (0, 1)):
        out["bed_shape"] = area
    no = _points(machine.get("bed_exclude_area"))
    if len(no) > 2:
        out["bed_exclude"] = [no[i:i + 4] for i in range(0, len(no), 4)] if len(no) % 4 == 0 else [no]
    return out


def write(jdir: pathlib.Path, parts: list, machine: dict) -> pathlib.Path:
    """Turn the parts and write the list for OrcaSlicer. Answers where the list is."""
    x0, y0 = bed(machine).get("bed_low") or (0.0, 0.0)
    objects = []
    for i, part in enumerate(parts):
        tris, s, turned = mirror._read_stl(jdir / part["file"]), part.get("settings") or {}, {}
        own = {}                                     # this part's settings, by Orca's names; the rest stays the profile's
        if "walls" in s:
            own["wall_loops"] = str(s["walls"])
        if "infill_pct" in s:
            own["sparse_infill_density"] = f"{s['infill_pct']}%"
        if "supports" in s:
            own["enable_support"] = "1" if s["supports"] else "0"
        for a in part["at"]:
            way = (a["spin"], bool(a.get("mirror")))
            if way not in turned:                    # mirrored left to right first, then turned
                to = jdir / "laid" / f"{i}-{a['spin']:g}{'-mirrored' if way[1] else ''}" / pathlib.Path(part["file"]).name
                to.parent.mkdir(parents=True, exist_ok=True)
                now = mirror._transform(mirror._mirror(tris, "x") if way[1] else tris, a["spin"], 1.0)
                low = [min(v[k] for t in now for v in t) for k in range(3)]
                mirror._write_stl(to, [tuple((v[0] - low[0], v[1] - low[1], v[2] - low[2]) for v in t) for t in now])
                turned[way] = to
            objects.append({"path": str(turned[way].resolve()), "count": 1, "filaments": [1],
                            "pos_x": [x0 + a["x"]], "pos_y": [y0 + a["y"]], "pos_z": [0.0], "print_params": own})
    out = jdir / "laid" / "plate.json"
    out.write_text(json.dumps({"plates": [{"plate_name": "", "need_arrange": False, "objects": objects}]}))
    return out


_NAMED = re.compile(rb"(printing object .+?|NAME='?\S+?)_1( id:\d+ copy \d+|_id_\d+_copy_\d+)")


def names(gcode: pathlib.Path) -> None:
    """
    Orca calls a part from a list "hull_3_1", and one from a file "hull_3.stl". Programs that
    read which parts are on a plate know the second way, so the names are put back to that.
    """
    tmp = gcode.with_suffix(".tmp")
    with gcode.open("rb") as src, tmp.open("wb") as to:
        for line in src:
            if b"copy" in line:
                line = _NAMED.sub(rb"\1.stl\2", line)
            to.write(line)
    tmp.replace(gcode)

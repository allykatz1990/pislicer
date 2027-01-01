"""
mirror.py: mirrored copies on one plate ("half as is, half mirrored").

For parts that come in left and right pairs (boat hull halves, brackets, ...),
the Slice page can mirror half of the copies. OrcaSlicer's command line has no
mirror option, so the Pi writes two STL files and loads each the right number
of times:

  original.stl   the model as it will sit on the plate: the page's rotation
                 and scale are applied here ("baked in"), so the mirror is of
                 the part as you set it up, not of the raw file
  mirrored.stl   the same mesh flipped across one axis

Flipping one axis turns a mesh inside out unless each triangle's corner order
is reversed too, so every triangle is written with two corners swapped (and its
normal flipped). Both meshes are set down with their lowest point at Z = 0,
which matters for a Z mirror (upside down), where the part would otherwise sit
below the bed.

Axes, as seen on the printer's bed: x = left/right, y = front/back,
z = upside down.

Models that aren't STL (3MF, OBJ, STEP) are first turned into one STL by
OrcaSlicer itself (slicer.export_stl), so every format OrcaSlicer reads works.
"""
import math
import pathlib
import struct

AXES = ("x", "y", "z")


def split(total: int) -> tuple[int, int]:
    """How many as is and how many mirrored. An odd total gets the extra as is."""
    mirrored = total // 2
    return total - mirrored, mirrored


def _read_stl(path: pathlib.Path) -> list:
    """Triangles as [(v1, v2, v3)], each vertex an (x, y, z) tuple."""
    raw = path.read_bytes()
    if len(raw) >= 84:
        (count,) = struct.unpack_from("<I", raw, 80)
        if len(raw) == 84 + 50 * count:          # binary STL: exact size is the tell
            tris = []
            for rec in struct.iter_unpack("<12fH", raw[84:84 + 50 * count]):
                tris.append((rec[3:6], rec[6:9], rec[9:12]))
            return tris
    # ASCII STL: "vertex x y z" lines, three per facet.
    verts = []
    for line in raw.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0].lower() == "vertex":
            verts.append(tuple(float(v) for v in parts[1:]))
    if not verts or len(verts) % 3:
        raise ValueError("That STL has no readable triangles")
    return [tuple(verts[i:i + 3]) for i in range(0, len(verts), 3)]


def _normal(a, b, c):
    ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
    n = (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)
    length = math.sqrt(n[0] ** 2 + n[1] ** 2 + n[2] ** 2) or 1.0
    return (n[0] / length, n[1] / length, n[2] / length)


def _write_stl(path: pathlib.Path, tris: list) -> None:
    """Binary STL, normals worked out from each triangle's corner order."""
    out = bytearray(b"Pi Slicer".ljust(80, b" "))
    out += struct.pack("<I", len(tris))
    pack = struct.Struct("<12fH").pack
    for a, b, c in tris:
        out += pack(*_normal(a, b, c), *a, *b, *c, 0)
    path.write_bytes(bytes(out))


def _transform(tris: list, rotate_z_deg: float, scale: float) -> list:
    """The page's scale and Z rotation, about the origin (Orca arranges afterwards)."""
    t = math.radians(rotate_z_deg or 0.0)
    cos, sin, s = math.cos(t), math.sin(t), scale or 1.0
    def f(v):
        x, y, z = v[0] * s, v[1] * s, v[2] * s
        return (x * cos - y * sin, x * sin + y * cos, z)
    if not rotate_z_deg and s == 1.0:
        return tris
    return [(f(a), f(b), f(c)) for a, b, c in tris]


def _on_bed(tris: list) -> list:
    """Shift so the lowest point is at Z = 0."""
    zmin = min(v[2] for tri in tris for v in tri)
    if abs(zmin) < 1e-9:
        return tris
    return [tuple((v[0], v[1], v[2] - zmin) for v in tri) for tri in tris]


def _mirror(tris: list, axis: str) -> list:
    i = AXES.index(axis)
    def f(v):
        v = list(v)
        v[i] = -v[i]
        return tuple(v)
    # b and c swapped: keeps the outside facing out after the flip.
    return [(f(a), f(c), f(b)) for a, b, c in tris]


def flipped(stl: pathlib.Path, to: pathlib.Path, axis: str = "x") -> pathlib.Path:
    """
    Just the mirror image, for a part on a plate of several. Any axis along the bed
    gives the same part, only turned, and OrcaSlicer places it anyway.
    """
    to.parent.mkdir(parents=True, exist_ok=True)
    _write_stl(to, _on_bed(_mirror(_read_stl(stl), axis)))
    return to


def prepare_model(model: pathlib.Path, out_dir: pathlib.Path, axis: str,
                  rotate_z: float = 0.0, scale_pct: float = 100.0):
    """Like prepare(), for any model file: non-STL models go through OrcaSlicer first."""
    if model.suffix.lower() == ".stl":
        return prepare(model, out_dir, axis, rotate_z, scale_pct)
    from . import slicer
    stls = slicer.export_stl(model, out_dir / "export")
    # Several objects (a multi-part 3MF) become one part, kept where they sat.
    merged = out_dir / "model.stl"
    _write_stl(merged, [t for f in stls for t in _read_stl(f)])
    return prepare(merged, out_dir, axis, rotate_z, scale_pct)


def prepare(stl: pathlib.Path, out_dir: pathlib.Path, axis: str,
            rotate_z: float = 0.0, scale_pct: float = 100.0) -> tuple[pathlib.Path, pathlib.Path]:
    """Write original.stl and mirrored.stl into out_dir. Returns both paths."""
    if axis not in AXES:
        raise ValueError("Pick the mirror axis: x, y or z")
    tris = _transform(_read_stl(stl), rotate_z, (scale_pct or 100.0) / 100.0)
    out_dir.mkdir(parents=True, exist_ok=True)
    orig, mirr = out_dir / "original.stl", out_dir / "mirrored.stl"
    _write_stl(orig, _on_bed(tris))
    _write_stl(mirr, _on_bed(_mirror(tris, axis)))
    return orig, mirr

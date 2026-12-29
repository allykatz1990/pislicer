"""
options.py: turn the Slice page's options into OrcaSlicer command-line arguments.

Only options you actually set are passed, so the profile's own value wins for
anything left blank. Setting names follow Orca's settings, written with hyphens
(layer_height becomes --layer-height).
"""
import re

# Free-form settings may only use plain setting names.
_NAME_OK = re.compile(r"^[a-z][a-z0-9_]{1,60}$")

# Free-form names that are never accepted: they hold G-code that runs on the
# printer, or paths on the server. Change those in the profile in your slicer.
_BLOCKED = re.compile(r"gcode|script|post_process|_path$|^filename|^output")


# OrcaSlicer's bed plate types (its "curr_bed_type" values). Each plate has its
# own bed temperature in the filament profile, and the Kobra S1 levels at the
# plate's temperature, so the plate has to be right.
PLATES = ("Textured PEI Plate", "High Temp Plate", "Cool Plate", "Textured Cool Plate",
          "Engineering Plate", "Supertack Plate")


def _num(v, cast=float):
    if v is None or v == "":
        return None
    return cast(v)


def clean(opts: dict) -> dict:
    """Keep only known options with sane values (also what gets remembered)."""
    o = {}
    for key in ("auto_orient", "supports", "brim", "repair", "ensure_on_bed",
                "allow_mix_temp", "strict"):
        if key in opts and opts[key] is not None:
            o[key] = bool(opts[key])
    rot = _num(opts.get("rotate_z"))
    if rot:
        o["rotate_z"] = max(-360.0, min(360.0, rot))
    scale = _num(opts.get("scale_pct"))
    if scale and scale != 100:
        o["scale_pct"] = max(1.0, min(1000.0, scale))
    lh = _num(opts.get("layer_height"))
    if lh:
        o["layer_height"] = max(0.04, min(1.0, lh))
    inf = _num(opts.get("infill_pct"), int)
    if inf is not None:
        o["infill_pct"] = max(0, min(100, inf))
    walls = _num(opts.get("walls"), int)
    if walls:
        o["walls"] = max(1, min(20, walls))
    brim_mm = _num(opts.get("brim_mm"))
    if brim_mm:
        o["brim_mm"] = max(1.0, min(30.0, brim_mm))
    # Temperatures: written into this job's copy of the filament profile (see
    # jobs._job_filament), so they apply whatever bed plate type is selected.
    nozzle = _num(opts.get("nozzle_temp"), int)
    if nozzle:
        o["nozzle_temp"] = max(150, min(350, nozzle))
    bed = _num(opts.get("bed_temp"), int)
    if bed is not None:
        o["bed_temp"] = max(0, min(130, bed))
    # Fuzzy skin (outer walls only) and first layer height: plain fields on
    # the Slice page, so they no longer need typing in "Any other setting".
    if opts.get("fuzzy_skin") is not None:
        o["fuzzy_skin"] = bool(opts["fuzzy_skin"])
    th = _num(opts.get("fuzzy_thickness"))
    if th is not None:
        o["fuzzy_thickness"] = max(0.0, min(2.0, th))          # Orca's own limits
    pd = _num(opts.get("fuzzy_point_distance"))
    if pd is not None:
        o["fuzzy_point_distance"] = max(0.01, min(5.0, pd))
    flh = _num(opts.get("first_layer_height"))
    if flh:
        o["first_layer_height"] = max(0.05, min(1.0, flh))
    # Mirrored copies (mirror.py): half the parts mirrored across one axis.
    if opts.get("mirror"):
        o["mirror"] = True
        o["mirror_axis"] = opts.get("mirror_axis") if opts.get("mirror_axis") in ("x", "y", "z") else "x"
    if opts.get("bed_type") in PLATES:
        o["bed_type"] = opts["bed_type"]
    # Custom settings: free_form is what's ticked (sent to the slicer),
    # free_form_off is unticked (kept on the page, never sent).
    for group in ("free_form", "free_form_off"):
        free = clean_free(opts.get(group))
        if free:
            o[group] = free
    return o


def clean_free(rows) -> dict:
    """Custom settings with safe names only (see _NAME_OK and _BLOCKED)."""
    free = {}
    for name, value in (rows or {}).items():
        name = str(name).strip().replace("-", "_")
        if _NAME_OK.match(name) and not _BLOCKED.search(name):
            free[name] = str(value).strip()[:200]
    return free


def to_args(o: dict) -> list[str]:
    """Cleaned options -> CLI arguments, in a fixed order."""
    args = []
    if "auto_orient" in o:
        args += ["--orient", "1" if o["auto_orient"] else "0"]
    # With mirrored copies the rotation and scale are already in the two STL
    # files (mirror.prepare), so they're not passed again.
    if o.get("rotate_z") and not o.get("mirror"):
        args += ["--rotate", str(o["rotate_z"])]
    if o.get("scale_pct") and not o.get("mirror"):
        args += ["--scale", str(round(o["scale_pct"] / 100, 4))]   # percent -> factor
    if o.get("layer_height"):
        args += ["--layer-height", str(o["layer_height"])]
    if "infill_pct" in o:
        args += ["--sparse-infill-density", f"{o['infill_pct']}%"]
    if o.get("walls"):
        args += ["--wall-loops", str(o["walls"])]
    if "supports" in o:
        args += ["--enable-support", "1" if o["supports"] else "0"]
    if o.get("brim") is True:
        args += ["--brim-type", "outer_only", "--brim-width", str(o.get("brim_mm", 5.0))]
    elif o.get("brim") is False:
        args += ["--brim-type", "no_brim"]
    if o.get("repair"):
        args.append("--repair")
    if o.get("ensure_on_bed"):
        args.append("--ensure-on-bed")
    if o.get("allow_mix_temp"):
        args.append("--allow-mix-temp")
    if o.get("fuzzy_skin") is True:
        args += ["--fuzzy-skin", "external",
                 "--fuzzy-skin-thickness", str(o.get("fuzzy_thickness", 0.3)),
                 "--fuzzy-skin-point-distance", str(o.get("fuzzy_point_distance", 0.8))]
    elif o.get("fuzzy_skin") is False:
        args += ["--fuzzy-skin", "none"]
    if o.get("first_layer_height"):
        args += ["--initial-layer-print-height", str(o["first_layer_height"])]
    # "Any other setting" never repeats one of the fields above: the field wins,
    # so a setting left over in Advanced can't fight it on the command line.
    taken = {a[2:].replace("-", "_") for a in args if a.startswith("--")}
    for name, value in (o.get("free_form") or {}).items():
        if name in taken:
            continue
        args += [f"--{name.replace('_', '-')}", value]
    return args

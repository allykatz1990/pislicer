"""
profiles.py: the profile library (printer, process and filament presets).

You make presets in OrcaSlicer or Anycubic Slicer Next, export them, and upload
them here. Those exports usually store only what you changed and point at a
parent preset with "inherits". The slicer's command line can't always find that
parent, so every preset is "flattened" on upload: the parent chain is merged
into one complete JSON file that stands on its own.

Parents are looked up in two places:
  1. OrcaSlicer's own bundled vendor presets (inside the Orca download).
  2. Any presets you uploaded, including base presets copied from Anycubic
     Slicer Next's install folder (those have "instantiation": "false" and
     are kept as parents only, not shown as choices).

Folder layout under DATA_DIR/profiles:
  machine/  process/  filament/   one flattened JSON per usable preset
  base/                           raw uploaded presets, used only as parents
  trash/                          deleted or replaced files (recoverable)
  library.json                    labels, notes, defaults, remembered options
"""
import datetime
import io
import json
import pathlib
import re
import shutil
import threading
import zipfile

from . import config

KINDS = ("machine", "process", "filament")
LIB_FILE = config.PROFILES_DIR / "library.json"
_lock = threading.Lock()
_bundled_cache = None   # name -> preset dict, from Orca's resources (read once)

# Settings that tie a process or filament preset to specific printers. If they
# survive flattening, Orca may refuse to combine a preset with your printer, so
# they are cleared. The printer preset you choose is what counts.
_COMPAT_KEYS = ("compatible_printers", "compatible_printers_condition",
                "compatible_prints", "compatible_prints_condition")

# Biggest single JSON accepted, and biggest total unpacked from a zip.
_MAX_JSON = 5 * 1024 * 1024
_MAX_ZIP_TOTAL = 50 * 1024 * 1024


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _safe_filename(name: str) -> str:
    """Turn a preset name into a safe file name (keeps spaces for readability)."""
    cleaned = re.sub(r"[^A-Za-z0-9 ._()+@-]", "_", name).strip(" .")
    return (cleaned or "preset")[:120] + ".json"


def _read_json(path: pathlib.Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_library() -> dict:
    """library.json, with the sections always present."""
    lib = _read_json(LIB_FILE) or {}
    for k in KINDS:
        lib.setdefault(k, {})
    lib.setdefault("defaults", {})
    lib["defaults"].setdefault("process_by_material", {})
    return lib


def save_library(lib: dict) -> None:
    LIB_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(lib, indent=2))
    tmp.replace(LIB_FILE)    # atomic swap, so a crash never leaves half a file


def classify(data: dict, hint: str = "") -> str | None:
    """
    Work out whether a preset is a printer (machine), process or filament.
    Orca system presets carry "type"; user exports often don't, so fall back to
    the folder name inside a bundle, then to tell-tale setting names.
    """
    t = str(data.get("type", "")).lower()
    if t in KINDS:
        return t
    if t == "printer":
        return "machine"
    # Folder names inside preset bundles. Orca and Anycubic Slicer Next bundles
    # (.orca_printer, .anycubic_printer, ...) use "printer" for machine presets.
    folders = {"machine": "machine", "printer": "machine", "process": "process",
               "print": "process", "filament": "filament"}
    parts = hint.lower().replace("\\", "/").split("/")[:-1]
    for part in reversed(parts):
        if part in folders:
            return folders[part]
    if any(k in data for k in ("printable_area", "machine_start_gcode", "printer_model",
                                "nozzle_diameter", "printer_settings_id")):
        return "machine"
    if any(k in data for k in ("filament_type", "nozzle_temperature", "filament_settings_id",
                                "filament_flow_ratio")):
        return "filament"
    if any(k in data for k in ("layer_height", "wall_loops", "sparse_infill_density",
                                "print_settings_id")):
        return "process"
    return None


# ---------------------------------------------------------------------------
# Finding parents
# ---------------------------------------------------------------------------

def _bundled_index() -> dict:
    """Every preset that ships inside OrcaSlicer, by name. Read once, then cached."""
    global _bundled_cache
    if _bundled_cache is None:
        idx = {}
        root = config.ORCA_DIR / "resources" / "profiles"
        if root.is_dir():
            for f in root.rglob("*.json"):
                d = _read_json(f)
                if isinstance(d, dict) and d.get("name"):
                    d["_vendor"] = f.relative_to(root).parts[0]   # e.g. "Anycubic"
                    idx.setdefault(d["name"], d)
        _bundled_cache = idx
    return _bundled_cache


def _uploaded_index() -> dict:
    """Every raw preset you uploaded (base/ folder), by name."""
    idx = {}
    base = config.PROFILES_DIR / "base"
    if base.is_dir():
        for f in base.rglob("*.json"):
            d = _read_json(f)
            if isinstance(d, dict) and d.get("name"):
                idx[d["name"]] = d
    return idx


def flatten(preset: dict, index: dict, _seen=None) -> dict:
    """
    Merge a preset with its parents so the result needs no lookups.
    Parent values come first, then each child overrides them.
    Raises ValueError naming the missing parent, so the page can say what to upload.
    """
    _seen = _seen or set()
    parent_name = (preset.get("inherits") or "").strip()
    if not parent_name:
        merged = dict(preset)
    else:
        if parent_name in _seen:
            raise ValueError(f"Presets inherit from each other in a loop at '{parent_name}'")
        parent = index.get(parent_name)
        if parent is None:
            raise ValueError(
                f"Its parent preset '{parent_name}' wasn't found. Upload the slicer's "
                f"base profiles too (see docs/profiles.md), then upload this one again.")
        merged = flatten(parent, index, _seen | {parent_name})
        merged.update(preset)
    merged.pop("inherits", None)
    merged.pop("_vendor", None)
    return merged


# ---------------------------------------------------------------------------
# Adding presets
# ---------------------------------------------------------------------------

def _iter_upload(filename: str, raw: bytes):
    """
    Yield (inner_path, preset_dict) for every preset in an upload.
    Accepts a single .json, or any zip, whatever its extension: plain .zip,
    OrcaSlicer bundles (.orca_printer, .orca_filament), Anycubic Slicer Next
    bundles (.anycubic_printer, .anycubic_filament), Bambu Studio (.bbscfg,
    .bbsflmt). The file is recognised by its contents, not its name.
    Zip entries are only read, never extracted to disk, so a crafted zip can't
    write outside our folders.
    """
    if raw[:2] == b"PK":   # zip signature
        total = 0
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".json"):
                    continue
                # A bundle's own index file describes the bundle, it isn't a preset.
                if info.filename.rsplit("/", 1)[-1].lower() == "bundle_structure.json":
                    continue
                total += info.file_size
                if info.file_size > _MAX_JSON or total > _MAX_ZIP_TOTAL:
                    raise ValueError("That zip is too large to be a preset bundle")
                try:
                    data = json.loads(zf.read(info).decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("name"):
                    yield info.filename, data
        return
    if len(raw) > _MAX_JSON:
        raise ValueError("That file is too large to be a preset")
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError(f"{filename} isn't a preset JSON file or a preset bundle zip")
    if not isinstance(data, dict) or not data.get("name"):
        raise ValueError(f"{filename} doesn't look like a slicer preset (it has no name)")
    yield filename, data


def add_upload(filename: str, raw: bytes, replace: bool = False, as_base: bool = False) -> dict:
    """
    Store every preset in an upload. Returns a report the page shows:
      added:   [{kind, name}]   usable presets now in the library
      bases:   [name]           parent-only presets kept for flattening
      skipped: [{name, reason}] presets that couldn't be used, and why
      exists:  [{kind, name}]   already in the library (re-send with replace=True)

    as_base=True stores everything as parents only (for a slicer's whole
    built-in profile folder), so hundreds of vendor presets don't fill your lists.
    """
    items = list(_iter_upload(filename, raw))
    if not items:
        raise ValueError("No slicer presets were found in that file")

    report = {"added": [], "bases": [], "skipped": [], "exists": []}
    with _lock:
        # Keep every raw preset as a possible parent first, so a bundle that
        # contains both parents and children resolves in one upload.
        base_dir = config.PROFILES_DIR / "base"
        base_dir.mkdir(parents=True, exist_ok=True)
        for _, data in items:
            (base_dir / _safe_filename(data["name"])).write_text(json.dumps(data, indent=2))

        index = {**_bundled_index(), **_uploaded_index()}
        lib = load_library()
        lib.setdefault("pending", [])
        for inner, data in items:
            name = data["name"]
            if as_base or str(data.get("instantiation", "true")).lower() == "false":
                report["bases"].append(name)          # a parent only, not a choice
                continue
            _add_one(data, inner, index, lib, replace, report)

        # Presets uploaded earlier whose parent was missing may resolve now
        # (e.g. you uploaded your presets first and the base profiles second).
        for name in list(lib["pending"]):
            raw_file = base_dir / _safe_filename(name)
            data = _read_json(raw_file)
            if not data:
                lib["pending"].remove(name)
                continue
            before = len(report["added"])
            _add_one(data, "", index, lib, replace, {**report, "skipped": []})
            if len(report["added"]) > before:
                lib["pending"].remove(name)
        save_library(lib)
    return report


def _add_one(data: dict, inner: str, index: dict, lib: dict, replace: bool, report: dict) -> None:
    """Flatten one preset and store it in the library (or note why not)."""
    name = data["name"]
    kind = classify(data, inner)
    if kind is None:
        # A parent-only preset (e.g. a base) may also lack type hints; keep it as base.
        report["skipped"].append({"name": name, "reason": "unknown preset type"})
        return
    try:
        full = flatten(data, index)
    except ValueError as e:
        report["skipped"].append({"name": name, "reason": str(e)})
        if "wasn't found" in str(e) and name not in lib["pending"]:
            lib["pending"].append(name)          # retried after later uploads
        return
    for k in _COMPAT_KEYS:
        if k in full:
            full[k] = [] if isinstance(full[k], list) else ""
    full["type"] = kind
    dest = config.PROFILES_DIR / kind / _safe_filename(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not replace:
        report["exists"].append({"kind": kind, "name": name})
        return
    if dest.exists():
        _to_trash(dest)                       # keep the old copy recoverable
    dest.write_text(json.dumps(full, indent=2))
    entry = lib[kind].setdefault(name, {})
    entry.setdefault("label", name)
    entry.setdefault("note", "")
    entry["file"] = dest.name
    entry["added"] = datetime.date.today().isoformat()
    entry["tested"] = None                   # set after the test slice
    # First preset of a kind becomes the default automatically.
    lib["defaults"].setdefault(kind, name)
    report["added"].append({"kind": kind, "name": name})


def add_bundled_printer(name: str) -> dict:
    """Copy one of Orca's bundled printer presets into the library (first-run setup)."""
    index = _bundled_index()
    data = index.get(name)
    if not data or classify(data) != "machine":
        raise ValueError("That printer isn't in OrcaSlicer's bundled list")
    raw = json.dumps({k: v for k, v in data.items() if k != "_vendor"}).encode()
    return add_upload(f"{name}.json", raw, replace=True)


def bundled_printers() -> list:
    """Orca's bundled printer presets you can pick from, grouped by vendor."""
    out = []
    for name, d in _bundled_index().items():
        if classify(d) == "machine" and str(d.get("instantiation", "true")).lower() != "false":
            out.append({"vendor": d.get("_vendor", ""), "name": name})
    return sorted(out, key=lambda x: (x["vendor"].lower(), x["name"].lower()))


# ---------------------------------------------------------------------------
# Reading and managing the library
# ---------------------------------------------------------------------------

def list_profiles() -> dict:
    """Everything the page needs to draw the profile pickers."""
    lib = load_library()
    out = {"defaults": lib["defaults"]}
    for kind in KINDS:
        rows = []
        for name, meta in lib[kind].items():
            path = config.PROFILES_DIR / kind / meta.get("file", _safe_filename(name))
            if not path.exists():
                continue
            data = _read_json(path) or {}
            rows.append({
                "name": name,
                "label": meta.get("label") or name,
                "note": meta.get("note", ""),
                "tested": meta.get("tested"),
                # Handy facts for the picker, when present in the preset.
                "material": _first(data.get("filament_type")),
                "layer_height": _first(data.get("layer_height")),
            })
        out[kind] = sorted(rows, key=lambda r: r["label"].lower())
    return out


def _first(v):
    """Orca stores many values as one-item lists; show the first item."""
    if isinstance(v, list):
        return v[0] if v else None
    return v


def path_for(kind: str, name: str) -> pathlib.Path:
    """The stored JSON for a library preset, or ValueError if it's gone."""
    lib = load_library()
    meta = lib.get(kind, {}).get(name)
    if not meta:
        raise ValueError(f"No {kind} profile called '{name}'")
    path = config.PROFILES_DIR / kind / meta.get("file", _safe_filename(name))
    if not path.exists():
        raise ValueError(f"The file for '{name}' is missing")
    return path


def update(kind: str, name: str, label=None, note=None, make_default=False,
           default_for_material=None) -> None:
    """Rename (label), add a note, or set a default."""
    with _lock:
        lib = load_library()
        meta = lib.get(kind, {}).get(name)
        if meta is None:
            raise ValueError(f"No {kind} profile called '{name}'")
        if label is not None:
            meta["label"] = label.strip()[:60] or name
        if note is not None:
            meta["note"] = note.strip()[:120]
        if make_default:
            lib["defaults"][kind] = name
        if default_for_material:
            lib["defaults"]["process_by_material"][default_for_material.upper()] = name
        save_library(lib)


def delete(kind: str, name: str) -> None:
    """Move a preset to trash/ (recoverable) and drop it from the library."""
    with _lock:
        lib = load_library()
        meta = lib.get(kind, {}).pop(name, None)
        if meta is None:
            raise ValueError(f"No {kind} profile called '{name}'")
        path = config.PROFILES_DIR / kind / meta.get("file", _safe_filename(name))
        if path.exists():
            _to_trash(path)
        if lib["defaults"].get(kind) == name:
            remaining = list(lib[kind])
            if remaining:
                lib["defaults"][kind] = remaining[0]
            else:
                lib["defaults"].pop(kind, None)
        save_library(lib)


def mark_tested(kind: str, name: str, ok: bool, message: str = "") -> None:
    with _lock:
        lib = load_library()
        meta = lib.get(kind, {}).get(name)
        if meta is not None:
            meta["tested"] = {"ok": ok, "message": message[:300],
                              "at": datetime.datetime.now().isoformat(timespec="minutes")}
            save_library(lib)


def remember_options(process_name: str, options: dict) -> None:
    """Save the options used with a process profile, so they come back next time."""
    with _lock:
        lib = load_library()
        meta = lib.get("process", {}).get(process_name)
        if meta is not None:
            meta["last_options"] = options
            save_library(lib)


def remembered_options(process_name: str) -> dict:
    return load_library().get("process", {}).get(process_name, {}).get("last_options", {})


def forget_options(process_name: str) -> None:
    remember_options(process_name, {})


def _to_trash(path: pathlib.Path) -> None:
    trash = config.PROFILES_DIR / "trash"
    trash.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.move(str(path), str(trash / f"{path.stem}.{stamp}{path.suffix}"))

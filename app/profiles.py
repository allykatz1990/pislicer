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

from . import compat, config, layout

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
            # OrcaSlicer 2.5 ships its built-in profiles packed, so they aren't
            # in the index: read the parent from Orca's published JSON instead
            # (orca_library.py), then remember it for the rest of this upload.
            from . import orca_library
            try:
                parent = orca_library.find(parent_name, preset.get("_vendor"))
            except ValueError:
                parent = None
            if parent is not None:
                index[parent_name] = parent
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


def add_upload(filename: str, raw: bytes, replace: bool = False, as_base: bool = False,
               printers: list | None = None) -> dict:
    """
    Store every preset in an upload. Returns a report the page shows:
      added:   [{kind, name}]   usable presets now in the library
      bases:   [name]           parent-only presets kept for flattening
      skipped: [{name, reason}] presets that couldn't be used, and why
      exists:  [{kind, name}]   already in the library (re-send with replace=True)

      hidden:  int              presets kept only as parents because they're
                                for printers you didn't pick

    as_base=True stores everything as parents only (for a slicer's whole
    built-in profile folder), so hundreds of vendor presets don't fill your lists.

    printers=[names] keeps as choices only those printer presets, plus the print
    and filament presets made for them. Everything else is still kept as a
    parent (so your own presets can inherit from it), just not shown.
    """
    items = list(_iter_upload(filename, raw))
    if not items:
        raise ValueError("No slicer presets were found in that file")

    report = {"added": [], "bases": [], "skipped": [], "exists": [], "hidden": 0}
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
        keep = _printer_filter(printers, index) if printers is not None else None
        for inner, data in items:
            name = data["name"]
            if as_base or str(data.get("instantiation", "true")).lower() == "false":
                report["bases"].append(name)          # a parent only, not a choice
                continue
            _add_one(data, inner, index, lib, replace, report, keep)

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


def _printer_filter(printers: list, index: dict):
    """
    Build the keep(kind, name, flattened_preset) test for an upload where you
    picked your printers. Printer presets are matched by name; print and filament
    presets by what they say they're compatible with (see compat.py).
    """
    chosen = set(printers)
    pmap = {}
    for name in chosen:
        if name in index:
            try:
                pmap[name] = flatten(index[name], index)
            except ValueError:
                pass
        else:   # already in your library (uploaded earlier)
            meta = load_library().get("machine", {}).get(name)
            if meta:
                d = _read_json(config.PROFILES_DIR / "machine" / meta.get("file", _safe_filename(name)))
                if d:
                    pmap[name] = d

    def keep(kind, name, full):
        if kind == "machine":
            return name in chosen or _is_users_own(name)
        if _is_users_own(name):
            return True          # your own presets always stay; only vendor ones are filtered
        return compat.fits(full, pmap) if pmap else True
    return keep


def _is_users_own(name: str) -> bool:
    """True for presets you made yourself (exports say "from": "User")."""
    raw = _read_json(config.PROFILES_DIR / "base" / _safe_filename(name)) or {}
    return str(raw.get("from", "")).lower() == "user"


def _add_one(data: dict, inner: str, index: dict, lib: dict, replace: bool, report: dict,
             keep=None) -> None:
    """Flatten one preset and store it in the library (or note why not)."""
    name = data["name"]
    try:
        full = flatten(data, index)
    except ValueError as e:
        report["skipped"].append({"name": name, "reason": str(e)})
        if "wasn't found" in str(e) and name not in lib["pending"]:
            lib["pending"].append(name)          # retried after later uploads
        return
    # A small user preset may hold only a few changed settings, so its type is
    # often only clear from its parents: classify the flattened result too.
    kind = classify(data, inner) or classify(full, inner)
    if kind is None:
        report["skipped"].append({"name": name, "reason": "unknown preset type"})
        return
    if keep is not None and not keep(kind, name, full):
        report["hidden"] = report.get("hidden", 0) + 1   # kept as a parent only
        return
    # Remember what it said it was for, so "Tidy up" can filter it later.
    compat_info = {k: full[k] for k in _COMPAT_KEYS if full.get(k)}
    for k in _COMPAT_KEYS:
        if k in full:
            full[k] = [] if isinstance(full[k], list) else ""
    full["type"] = kind
    _fix_from(full)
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
    entry["compat"] = compat_info
    entry["parents"] = _parents(data, index)       # e.g. a "- Copy" printer's original
    # First preset of a kind becomes the default automatically.
    lib["defaults"].setdefault(kind, name)
    report["added"].append({"kind": kind, "name": name})


def inspect_upload(filename: str, raw: bytes) -> dict:
    """
    Look inside an upload without storing anything: which printer presets it
    holds (so the page can ask which ones you have) and how many of each kind.
    """
    items = list(_iter_upload(filename, raw))
    if not items:
        raise ValueError("No slicer presets were found in that file")
    index = {**_bundled_index(), **_uploaded_index(), **{d["name"]: d for _, d in items}}
    counts = {"machine": 0, "process": 0, "filament": 0}
    printers = []
    for inner, data in items:
        kind = classify(data, inner)
        if kind:
            counts[kind] += 1
        if kind == "machine" and str(data.get("instantiation", "true")).lower() != "false":
            try:
                full = flatten(data, index)
            except ValueError:
                full = data
            printers.append({"name": data["name"],
                             "model": full.get("printer_model") or "",
                             "nozzle": _first(full.get("nozzle_diameter"))})
    printers.sort(key=lambda p: p["name"].lower())
    return {"counts": counts, "printers": printers,
            "yours": sorted(load_library().get("machine", {}).keys())}


def prune(printers: list, dry_run: bool = True) -> dict:
    """
    Tidy up: keep only the printers you picked and the print/filament profiles
    made for them. Everything removed goes to trash/ (recoverable) and stays
    available as a parent. dry_run=True only counts what would go.
    """
    chosen = set(printers)
    if not chosen:
        raise ValueError("Pick at least one printer to keep")
    with _lock:
        lib = load_library()
        index = {**_bundled_index(), **_uploaded_index()}
        pmap = {}
        for name in chosen:
            meta = lib["machine"].get(name)
            d = _read_json(config.PROFILES_DIR / "machine" / meta["file"]) if meta else None
            if d:
                pmap[name] = d
        if not pmap:
            raise ValueError("None of those printers are in your library")
        drop = {"machine": [n for n in lib["machine"] if n not in chosen and not _is_users_own(n)],
                "process": [], "filament": []}
        for kind in ("process", "filament"):
            for name, meta in lib[kind].items():
                if _is_users_own(name):
                    continue          # never tidy away presets you made yourself
                info = meta.get("compat")
                if info is None:      # added before compatibility was recorded
                    raw = _read_json(config.PROFILES_DIR / "base" / _safe_filename(name))
                    try:
                        full = flatten(raw, index) if raw else {}
                    except ValueError:
                        full = {}
                    info = {k: full[k] for k in _COMPAT_KEYS if full.get(k)}
                if not compat.fits(info, pmap):
                    drop[kind].append(name)
        counts = {k: len(v) for k, v in drop.items()}
        if dry_run:
            return {"would_remove": counts}
    for kind, names in drop.items():
        for name in names:
            delete(kind, name)
    return {"removed": counts}


def add_bundled_printer(name: str, vendor: str = "") -> dict:
    """
    Copy one of Orca's built-in printers into the library (first-run setup).
    With a vendor (OrcaSlicer 2.5 and later, see orca_library.py): the printer,
    its vendor's print profiles for it and filaments named for it, plus Orca's
    generic filaments, all in one upload. Without one: the older JSON layout.
    """
    if vendor:
        from . import orca_library
        items = orca_library.bundle_for_printer(vendor, name)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for i, (kind, data) in enumerate(items):
                zf.writestr(f"{kind}/{i:03d}.json", json.dumps(data))
        report = add_upload(f"{name}.zip", buf.getvalue(), replace=True)
        report["vendor"] = vendor
        return report
    index = _bundled_index()
    data = index.get(name)
    if not data or classify(data) != "machine":
        raise ValueError("That printer isn't in OrcaSlicer's bundled list")
    raw = json.dumps({k: v for k, v in data.items() if k != "_vendor"}).encode()
    return add_upload(f"{name}.json", raw, replace=True)


def bundled_printers(vendor: str = ""):
    """
    Orca's built-in printers. Older Orca: every printer, with its vendor.
    OrcaSlicer 2.5+: {"vendors": [...]} without a vendor, and that vendor's
    printers with one (orca_library.py reads them from Orca's published JSON).
    """
    if vendor or not any(classify(d) == "machine" for d in _bundled_index().values()):
        from . import orca_library
        if not vendor:
            return {"vendors": orca_library.vendors()}
        return [{"vendor": vendor, "name": n} for n in orca_library.printers(vendor)]
    out = []
    for name, d in _bundled_index().items():
        if classify(d) == "machine" and str(d.get("instantiation", "true")).lower() != "false":
            out.append({"vendor": d.get("_vendor", ""), "name": name})
    return sorted(out, key=lambda x: (x["vendor"].lower(), x["name"].lower()))


# ---------------------------------------------------------------------------
# Reading and managing the library
# ---------------------------------------------------------------------------

def _parents(data: dict, index: dict) -> list:
    """The names a preset inherits from, nearest first (up to 10 levels)."""
    out, name = [], (data.get("inherits") or "").strip()
    while name and name not in out and len(out) < 10:
        out.append(name)
        parent = index.get(name)
        name = ((parent or {}).get("inherits") or "").strip() if isinstance(parent, dict) else ""
    return out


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
                "reset_to_default": meta.get("reset_to_default", []),
                # Handy facts for the picker, when present in the preset.
                "material": _first(data.get("filament_type")),
                "layer_height": _first(data.get("layer_height")),
                **(layout.bed(data) if kind == "machine" else {}),
            })
        out[kind] = sorted(rows, key=lambda r: r["label"].lower())
    # For each print and filament profile, which of your printers it suits, so
    # the Slice page can show only the ones for the printer you picked.
    printers = {}
    for name, meta in lib["machine"].items():
        data = _read_json(config.PROFILES_DIR / "machine" / meta.get("file", _safe_filename(name)))
        if data:
            printers[name] = (data, meta.get("parents", []))
    for kind in ("process", "filament"):
        for row in out[kind]:
            info = lib[kind].get(row["name"], {}).get("compat") or {}
            row["machines"] = [m for m, (data, parents) in printers.items()
                               if compat.fits_printer(row["name"], info, m, data, parents)]
    return out


def _first(v):
    """Orca stores many values as one-item lists; show the first item."""
    if isinstance(v, list):
        return v[0] if v else None
    return v


# OrcaSlicer's command line refuses a profile file unless its "from" field is
# exactly "system", "User" or "user" (OrcaSlicer.cpp, load_config_file:
# "file ...'s from ... unsupported", exit -5). Base presets exported from
# Anycubic Slicer Next can have it empty. Stored profiles are complete
# (flattened), so "User" is always right for them.
_ORCA_FROM = ("system", "User", "user")


def _fix_from(data: dict) -> bool:
    if data.get("from") in _ORCA_FROM:
        return False
    data["from"] = "User"
    return True


def repair_stored() -> list:
    """
    Run at startup: fix the "from" field in profiles stored by older versions.
    Returns the names that changed, so their failed tests can be run again.
    """
    changed = []
    lib = load_library()
    for kind in KINDS:
        for name, meta in lib.get(kind, {}).items():
            path = config.PROFILES_DIR / kind / meta.get("file", _safe_filename(name))
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if _fix_from(data):
                path.write_text(json.dumps(data, indent=2))
                changed.append({"kind": kind, "name": name})
    return changed


def failed_tests() -> list:
    """Profiles whose last test slice failed (or never finished), as [{kind, name}]."""
    lib = load_library()
    return [{"kind": kind, "name": name} for kind in KINDS
            for name, meta in lib.get(kind, {}).items()
            if meta.get("tested") and meta["tested"].get("ok") is not True]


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


def mark_tested(kind: str, name: str, ok: bool, message: str = "", job_id: str = "",
                rejected=None) -> None:
    """Record a profile's test-slice result. A failed test keeps its job id and the
    refused settings, so the page can offer the same one-tap fix as a failed slice."""
    with _lock:
        lib = load_library()
        meta = lib.get(kind, {}).get(name)
        if ok is None and ((meta or {}).get("tested") or {}).get("job") == job_id:
            return              # that test already finished; don't put "testing" back
        if meta is not None:
            meta["tested"] = {"ok": ok, "message": message[:300], "job": job_id,
                              "rejected": [r["key"] for r in (rejected or [])],
                              "at": datetime.datetime.now().isoformat(timespec="minutes")}
            save_library(lib)


def note_reset(kind: str, name: str, keys: list) -> None:
    """Record which settings were reset to OrcaSlicer's defaults, for the profile's note."""
    with _lock:
        lib = load_library()
        meta = lib.get(kind, {}).get(name)
        if meta is not None:
            meta["reset_to_default"] = sorted(set(meta.get("reset_to_default", [])) | set(keys))
            save_library(lib)


# OrcaSlicer keeps one bed temperature per plate type, plus a first-layer one.
_PLATE_KEYS = {"Cool Plate": "cool_plate_temp", "Engineering Plate": "eng_plate_temp",
               "High Temp Plate": "hot_plate_temp", "Textured PEI Plate": "textured_plate_temp",
               "Textured Cool Plate": "textured_cool_plate_temp", "Supertack Plate": "supertack_plate_temp"}
DEFAULT_PLATE = "Textured PEI Plate"      # the plate a Kobra S1 ships with


def plate_for(machine_name: str, machine: dict, chosen: str | None = None) -> str:
    """
    The bed plate a slice uses: the one picked on the Slice page, else the last
    one used with this printer, else the printer profile's default_bed_type,
    else textured PEI. Never left to OrcaSlicer: with no plate named, its
    command line falls back to the Cool Plate and its 35 C bed (Dec 25).
    """
    if chosen in _PLATE_KEYS:
        return chosen
    meta = load_library().get("machine", {}).get(machine_name) or {}
    if meta.get("plate") in _PLATE_KEYS:
        return meta["plate"]
    d = str((machine or {}).get("default_bed_type") or "")
    return d if d in _PLATE_KEYS else DEFAULT_PLATE


def remember_plate(machine_name: str, plate: str) -> None:
    if plate not in _PLATE_KEYS:
        return
    with _lock:
        lib = load_library()
        meta = lib.get("machine", {}).get(machine_name)
        if meta is not None and meta.get("plate") != plate:
            meta["plate"] = plate
            save_library(lib)


def _first_int(v):
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def temperatures(filament: dict, machine: dict | None = None, plate: str | None = None) -> dict:
    """
    A filament profile's nozzle and bed temperature (other layers), for the
    Slice page to show. The bed value is the one for the given plate.
    """
    plate = plate if plate in _PLATE_KEYS else ((machine or {}).get("default_bed_type") or DEFAULT_PLATE)
    key = _PLATE_KEYS.get(plate, "textured_plate_temp")
    if key not in filament:
        key = next((k for k in ("textured_plate_temp", "hot_plate_temp") if k in filament),
                   next((k for k in filament if k.endswith("_plate_temp")), key))
    return {"nozzle": _first_int(filament.get("nozzle_temperature")),
            "bed": _first_int(filament.get(key)), "plate": key}


def apply_temperatures(data: dict, nozzle=None, bed=None) -> dict:
    """
    Set a filament profile's temperatures. The first layer keeps the profile's
    own difference (a profile with 220 and 225 on the first layer, set to 230,
    becomes 230 and 235). The bed value goes on every plate type, so it applies
    whichever plate the printer profile picks.
    """
    def shift(key, first_key, value):
        old = _first_int(data.get(key))
        first = _first_int(data.get(first_key))
        n = len(data[key]) if isinstance(data.get(key), list) else 1
        data[key] = [str(value)] * n
        if first is not None and old is not None:
            data[first_key] = [str(value + first - old)] * n
        elif first_key in data:
            data[first_key] = [str(value)] * n
    if nozzle:
        shift("nozzle_temperature", "nozzle_temperature_initial_layer", int(nozzle))
    if bed is not None:
        keys = [k for k in data if k.endswith("_plate_temp")] or ["textured_plate_temp", "hot_plate_temp"]
        for k in keys:
            shift(k, k + "_initial_layer", int(bed))
    return data


def remember_options(process_name: str, options: dict) -> None:
    """Save the options used with a process profile, so they come back next time."""
    with _lock:
        lib = load_library()
        meta = lib.get("process", {}).get(process_name)
        if meta is not None:
            meta["last_options"] = options
            save_library(lib)


def remember_custom(process_name: str, on: dict, off: dict) -> None:
    """Save just the custom settings (ticked and unticked) for a process profile."""
    with _lock:
        lib = load_library()
        meta = lib.get("process", {}).get(process_name)
        if meta is None:
            raise ValueError(f"No process profile called '{process_name}'")
        opts = dict(meta.get("last_options") or {})
        for key, rows in (("free_form", on), ("free_form_off", off)):
            if rows:
                opts[key] = rows
            else:
                opts.pop(key, None)
        meta["last_options"] = opts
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

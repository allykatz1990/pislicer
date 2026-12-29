"""
orca_library.py: OrcaSlicer's own printer, print and filament profiles.

Why this exists
---------------
Older OrcaSlicer releases shipped their built-in profiles as plain JSON files
under resources/profiles/<Vendor>/. OrcaSlicer 2.5 packs each vendor into one
binary <Vendor>.opc file instead (it starts with "ZCRO"), which Pi Slicer can't
read. So "Add a printer from OrcaSlicer's list" found nothing, and uploads that
inherit from a built-in profile (most OrcaSlicer exports do) couldn't find
their parent.

The same profiles are published as JSON in OrcaSlicer's source on GitHub, for
every release tag. This module reads them from there, for the exact release
the Pi runs (so they match the slicer), and keeps every file it fetched in
DATA_DIR/orca-library/<version>/, so each file is downloaded once. The Pi needs
internet the first time a vendor is opened; after that it works offline.

What is read:
  resources/profiles/<Vendor>.json         the vendor's index: name -> file
  resources/profiles/<Vendor>/<sub_path>   one profile
OrcaFilamentLibrary is Orca's shared filament vendor ("Generic PLA @System"
and friends, which suit any printer).

Nothing here changes a profile: the files are used as Orca publishes them, and
flattened (parents merged in) by profiles.py like any upload.
"""
import concurrent.futures
import json
import pathlib
import re
import threading
import urllib.parse

import requests

from . import config

REPO_RAW = "https://raw.githubusercontent.com/OrcaSlicer/OrcaSlicer"
SHARED_FILAMENTS = "OrcaFilamentLibrary"
TIMEOUT = 20
# Generic filaments added with every printer (from OrcaFilamentLibrary; they
# have no compatible_printers, so they suit any printer).
GENERIC_FILAMENTS = ("Generic PLA @System", "Generic PETG @System", "Generic ABS @System",
                     "Generic ASA @System", "Generic TPU @System", "Generic PA @System",
                     "Generic PC @System")
KINDS = {"machine_list": "machine", "process_list": "process", "filament_list": "filament"}

_lock = threading.Lock()
_index_cache: dict = {}       # vendor -> {name: (kind, sub_path)}


def version() -> str:
    """The OrcaSlicer release the Pi runs, e.g. '2.5.4' (from slicer.orca_version)."""
    from . import slicer
    v = slicer.orca_version()
    return v if re.match(r"^\d+\.\d+\.\d+$", v or "") else "2.5.4"


def _cache_dir() -> pathlib.Path:
    return config.DATA_DIR / "orca-library" / version()


def _url(path: str) -> str:
    return f"{REPO_RAW}/v{version()}/resources/profiles/" + urllib.parse.quote(path)


def _get_json(path: str):
    """One file from Orca's profiles folder: from the cache, else GitHub (then cached)."""
    local = _cache_dir() / path
    if local.exists():
        try:
            return json.loads(local.read_text())
        except ValueError:
            local.unlink(missing_ok=True)         # a broken download: fetch again
    try:
        r = requests.get(_url(path), timeout=TIMEOUT)
    except requests.RequestException as e:
        raise ValueError("Couldn't reach GitHub for OrcaSlicer's profiles. The Pi needs "
                         f"internet the first time ({e.__class__.__name__}).")
    if r.status_code == 404:
        return None
    if not r.ok:
        raise ValueError(f"GitHub answered {r.status_code} for OrcaSlicer's profiles")
    data = r.json()
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(json.dumps(data))
    return data


def vendors() -> list:
    """
    The vendors in the OrcaSlicer on this Pi (one .opc or .json per vendor in
    its profiles folder), so the list matches the slicer exactly.
    """
    root = config.ORCA_DIR / "resources" / "profiles"
    names = set()
    if root.is_dir():
        for f in root.iterdir():
            if f.suffix in (".opc", ".json") and f.stem not in ("blacklist",):
                names.add(f.stem)
    names.discard(SHARED_FILAMENTS)
    return sorted(names, key=str.lower)


def vendor_index(vendor: str) -> dict:
    """{profile name: (kind, sub_path)} for one vendor."""
    if vendor in _index_cache:
        return _index_cache[vendor]
    if not re.match(r"^[\w .+-]{1,60}$", vendor or ""):
        raise ValueError("Unknown vendor")
    data = _get_json(f"{vendor}.json") or {}
    idx = {}
    for key, kind in KINDS.items():
        for e in data.get(key) or []:
            if e.get("name") and e.get("sub_path"):
                idx[e["name"]] = (kind, e["sub_path"])
    _index_cache[vendor] = idx
    return idx


def get_profile(vendor: str, name: str):
    """One profile by name from a vendor (with _vendor set), or None."""
    hit = vendor_index(vendor).get(name)
    if not hit:
        return None
    data = _get_json(f"{vendor}/{hit[1]}")
    if isinstance(data, dict):
        data["_vendor"] = vendor
        return data
    return None


def find(name: str, vendor_hint: str | None = None):
    """
    A built-in profile by name, for a parent that an upload inherits from.
    Looks in the hinted vendor, then the shared filament library, then every
    vendor (that last step downloads every vendor's index once).
    """
    order = [v for v in (vendor_hint, SHARED_FILAMENTS) if v]
    for v in order:
        try:
            d = get_profile(v, name)
        except ValueError:
            d = None
        if d:
            return d
    for v in vendors():
        if v in order:
            continue
        try:
            if name in vendor_index(v):
                return get_profile(v, name)
        except ValueError:
            return None          # offline: stop, the caller reports the missing parent
    return None


def _is_choice(name: str, data: dict | None = None) -> bool:
    """A profile people pick, not a shared base like 'fdm_machine_common'."""
    if name.startswith("fdm_") or "common" in name.lower():
        return False
    if data is not None and str(data.get("instantiation", "true")).lower() == "false":
        return False
    return True


def printers(vendor: str) -> list:
    """The printers a vendor offers, for the Profiles tab's picker."""
    return sorted((n for n, (k, _) in vendor_index(vendor).items() if k == "machine" and _is_choice(n)),
                  key=str.lower)


def _fetch_all(vendor: str, names: list) -> dict:
    """Several profiles at once (a few downloads in parallel), by name."""
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for name, data in zip(names, pool.map(lambda n: get_profile(vendor, n), names)):
            if data:
                out[name] = data
    return out


def _compatible(data: dict, vendor: str, machine: str, _depth=0) -> list | None:
    """compatible_printers of a profile, looking up its parents if it has none."""
    cp = data.get("compatible_printers")
    if cp or _depth > 8:
        return cp or None
    parent = (data.get("inherits") or "").strip()
    if not parent:
        return None
    p = get_profile(vendor, parent) or get_profile(SHARED_FILAMENTS, parent)
    return _compatible(p, vendor, machine, _depth + 1) if p else None


def bundle_for_printer(vendor: str, machine: str) -> list:
    """
    The profiles to add for one printer: the printer itself, the vendor's print
    profiles made for it (compatible_printers names it), the vendor's filaments
    named for it ("... @<printer>"), and the generic filaments from Orca's shared
    library. Returns [(kind, data)] with each profile's parents still to resolve.
    """
    with _lock:
        m = get_profile(vendor, machine)
        if not m or vendor_index(vendor).get(machine, ("",))[0] != "machine":
            raise ValueError("That printer isn't in OrcaSlicer's list")
        idx = vendor_index(vendor)
        model = str(m.get("printer_model") or "").strip()
        procs = [n for n, (k, _) in idx.items() if k == "process" and _is_choice(n)]
        out = [("machine", m)]
        for name, d in _fetch_all(vendor, procs).items():
            if not _is_choice(name, d):
                continue
            cp = _compatible(d, vendor, machine)
            if cp and machine in cp:
                out.append(("process", d))
        # "Anycubic PETG @Anycubic Kobra S1 0.4 nozzle", "Generic PLA @Sovol SV08"
        tails = tuple(t for t in (f"@{machine}", f"@{model}" if model else None) if t)
        fils = [n for n, (k, _) in idx.items() if k == "filament" and _is_choice(n) and n.endswith(tails)]
        for name, d in _fetch_all(vendor, fils).items():
            if _is_choice(name, d):
                out.append(("filament", d))
        for name, d in _fetch_all(SHARED_FILAMENTS, list(GENERIC_FILAMENTS)).items():
            out.append(("filament", d))
        return out

"""
addons.py: optional integrations (Spoolman, SpoolTag via the printer, Moonraker).

Each add-on is off until its address is set, and is checked with a short
timeout before the page shows it. Results are cached for 30 seconds so a
sleeping server never slows the page. Nothing in here raises into a slice:
a failure only means "this feature is unavailable right now".
"""
import json
import time

import requests

from . import config

CACHE_SECONDS = 30
TIMEOUT = 3          # seconds for any add-on request
_cache = {}          # key -> (time, value)


def _cached(key, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        value = fn()
    except Exception:          # any network or parsing problem = unavailable
        value = None
    _cache[key] = (time.time(), value)
    return value


def clear_cache() -> None:
    """Called after the Settings page changes an address."""
    _cache.clear()


# ---------------------------------------------------------------------------
# Spoolman
# ---------------------------------------------------------------------------

def spoolman_ok(url: str | None = None) -> bool:
    url = (url if url is not None else config.get("spoolman_url")).rstrip("/")
    if not url:
        return False

    def check():
        # Spoolman answers /api/v1/info on all recent versions.
        return requests.get(f"{url}/api/v1/info", timeout=TIMEOUT).ok
    return bool(_cached(("spoolman", url), check))


def list_spools() -> list:
    """Active spools from Spoolman, trimmed to what the page needs. [] if off."""
    url = config.get("spoolman_url").rstrip("/")
    if not url or not spoolman_ok():
        return []

    def fetch():
        r = requests.get(f"{url}/api/v1/spool", params={"allow_archived": "false"},
                         timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()
    spools = _cached(("spools", url), fetch) or []
    loaded = loaded_spool_slots()
    out = []
    for s in spools:
        f = s.get("filament") or {}
        extra = f.get("extra") or {}
        try:
            # Spoolman stores custom fields as JSON-encoded text.
            orca_profile = json.loads(extra.get("orca_profile", "null"))
        except ValueError:
            orca_profile = None
        price, weight = f.get("price"), f.get("weight")
        out.append({
            "id": s["id"],
            "name": f.get("name") or "",
            "vendor": (f.get("vendor") or {}).get("name") or "",
            "material": (f.get("material") or "").upper(),
            "color": (f.get("color_hex") or "").lstrip("#")[:6],
            "left_g": round(s.get("remaining_weight") or 0),
            "location": s.get("location") or "",
            "density": f.get("density"),
            "orca_profile": orca_profile,
            # Spool price spread over its filament weight = cost per gram.
            "cost_per_g": (price / weight) if price and weight else None,
            "ace_slot": loaded.get(s["id"]),           # 1-based slot, if loaded
            "nozzle_temp": f.get("settings_extruder_temp"),   # Spoolman's own fields, if filled in
            "bed_temp": f.get("settings_bed_temp"),
        })
    # Loaded spools first (by slot), then the rest by material and name.
    out.sort(key=lambda x: (x["ace_slot"] is None, x["ace_slot"] or 0,
                            x["material"], x["name"].lower()))
    return out


def get_spool(spool_id: int) -> dict | None:
    for s in list_spools():
        if s["id"] == spool_id:
            return s
    return None


# ---------------------------------------------------------------------------
# Printer (Moonraker) and SpoolTag
# ---------------------------------------------------------------------------

def moonraker_ok(url: str | None = None) -> bool:
    url = (url if url is not None else config.get("moonraker_url")).rstrip("/")
    if not url:
        return False
    return bool(_cached(("moonraker", url),
                        lambda: requests.get(f"{url}/server/info", timeout=TIMEOUT).ok))


def loaded_spool_slots() -> dict:
    """
    {spool_id: slot_number} for spools sitting in the ACE right now.
    SpoolTag + Rinkhals bind each ACE slot to a Spoolman spool, and Moonraker
    reports that as mmu.gate_spool_id. One small query, cached 30 s, so the
    printer's CPU is never polled hard. {} when there's no printer or no ACE.
    """
    url = config.get("moonraker_url").rstrip("/")
    if not url:
        return {}

    def fetch():
        r = requests.get(f"{url}/printer/objects/query",
                         params={"mmu": "gate_spool_id"}, timeout=TIMEOUT)
        r.raise_for_status()
        ids = r.json()["result"]["status"]["mmu"].get("gate_spool_id") or []
        return {sid: i + 1 for i, sid in enumerate(ids) if sid and sid > 0}
    return _cached(("slots", url), fetch) or {}


def send_to_printer(gcode_path, start: bool = False) -> dict:
    """
    Upload one G-code file to the printer through Moonraker. One request, no
    polling. start=True also starts the print (the page asks you to confirm).
    """
    url = config.get("moonraker_url").rstrip("/")
    if not url:
        raise ValueError("No printer address is set (Settings)")
    with open(gcode_path, "rb") as fh:
        r = requests.post(f"{url}/server/files/upload",
                          files={"file": (gcode_path.name, fh, "application/octet-stream")},
                          data={"root": "gcodes", "print": "true" if start else "false"},
                          timeout=120)
    if not r.ok:
        raise ValueError(f"The printer refused the upload ({r.status_code})")
    return r.json()


def features() -> dict:
    """What the page shows. Each value is True only if the add-on answers now."""
    sm_set = bool(config.get("spoolman_url"))
    mr_set = bool(config.get("moonraker_url"))
    sm = spoolman_ok() if sm_set else False
    mr = moonraker_ok() if mr_set else False
    return {
        "spoolman": {"configured": sm_set, "ok": sm},
        "printer": {"configured": mr_set, "ok": mr},
        "password": bool(config.get("app_password")),
    }

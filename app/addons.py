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


def mr_headers() -> dict:
    """Moonraker's optional API key (Settings), as its X-Api-Key header."""
    key = config.get("moonraker_api_key")
    return {"X-Api-Key": key} if key else {}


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
                        lambda: requests.get(f"{url}/server/info", headers=mr_headers(), timeout=TIMEOUT).ok))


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
        r = requests.get(f"{url}/printer/objects/query", headers=mr_headers(),
                         params={"mmu": "gate_spool_id"}, timeout=TIMEOUT)
        r.raise_for_status()
        ids = r.json()["result"]["status"]["mmu"].get("gate_spool_id") or []
        return {sid: i + 1 for i, sid in enumerate(ids) if sid and sid > 0}
    return _cached(("slots", url), fetch) or {}


# ---------------------------------------------------------------------------
# "Level the bed first" (Rinkhals printers)
# ---------------------------------------------------------------------------
# A print file can't ask an Anycubic Kobra to level: its firmware skips
# leveling commands in print files. A print started through Moonraker on
# Rinkhals is handed to Anycubic's own print start, with auto_leveling taken
# from the Rinkhals Moonraker app setting "mqtt_print_auto_leveling", which
# Rinkhals reads fresh for every print (kobra.py, mqtt_print_file). So the Pi
# signs in to the printer over SSH (Rinkhals has it built in) and sets that one
# setting just before it starts the print. The same leveling as the printer
# screen's own "auto leveling" option runs.

RINKHALS_TOOLS = ". /useremain/rinkhals/.current/tools.sh"
RINKHALS_LOGIN = ("root", "rockchip")          # Rinkhals' documented standard login


def _printer_host() -> str:
    from urllib.parse import urlparse
    host = urlparse(config.get("moonraker_url")).hostname
    if not host:
        raise ValueError("No printer address is set (Settings)")
    return host


def set_leveling(on: bool) -> None:
    """Switch Rinkhals' "Auto leveling when starting prints" setting, and check it took."""
    set_print_option("mqtt_print_auto_leveling", on)


def set_flow_calibration(on: bool) -> None:
    """
    Switch Rinkhals' "Flow calibration when starting prints" setting
    (mqtt_print_flow_calibration in the Rinkhals Moonraker app, read for every
    print in kobra.py, sent as task_settings.flow_calibration).
    """
    set_print_option("mqtt_print_flow_calibration", on)


_PRINT_OPTIONS = ("mqtt_print_auto_leveling", "mqtt_print_flow_calibration")


def set_print_option(prop: str, on: bool) -> None:
    """Set one of Rinkhals' per-print start options over SSH, and check it took."""
    import paramiko                               # only needed for this feature
    if prop not in _PRINT_OPTIONS:                # only these two, never anything typed in
        raise ValueError("Unknown printer option")
    value = "True" if on else "False"
    password = config.get("printer_ssh_password") or RINKHALS_LOGIN[1]
    ssh = paramiko.SSHClient()
    # A printer on your own network; its host key isn't known ahead of time.
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(_printer_host(), port=22, username=RINKHALS_LOGIN[0], password=password,
                    timeout=8, banner_timeout=8, auth_timeout=8,
                    look_for_keys=False, allow_agent=False)
    except paramiko.AuthenticationException:
        raise ValueError("The printer refused the SSH login. If you changed its SSH "
                         "password, enter it in Settings.")
    except Exception as e:                        # noqa: BLE001
        raise ValueError(f"Couldn't reach the printer over SSH ({e.__class__.__name__}). "
                         "Leveling needs Rinkhals on the printer.")
    try:
        cmd = (f"{RINKHALS_TOOLS} && set_app_property 40-moonraker {prop} {value}"
               f" && get_app_property 40-moonraker {prop}")
        _, out, err = ssh.exec_command(cmd, timeout=15)
        result = out.read().decode(errors="replace").strip().splitlines()
        if not result or result[-1].strip() != value:
            raise ValueError("The printer didn't take the print start setting. "
                             "Is Rinkhals installed and up to date?")
    finally:
        ssh.close()


def send_to_printer(gcode_path, start: bool = False, level=None, flow=None) -> dict:
    """
    Upload one G-code file to the printer through Moonraker. One request, no
    polling. start=True also starts the print (the page asks you to confirm).
    level=True/False sets "level the bed first" for this print (Rinkhals only);
    if that can't be set, nothing is sent, so a print never starts on the
    wrong setting.
    """
    url = config.get("moonraker_url").rstrip("/")
    if not url:
        raise ValueError("No printer address is set (Settings)")
    # Leveling and flow calibration go through Rinkhals (Kobra S1 only). With
    # Kobra S1 compatibility off they're ignored, and a plain upload is sent:
    # on Klipper printers the profile's start G-code decides those.
    if not config.kobra_s1():
        level = flow = None
    if start and level is not None:
        set_leveling(bool(level))
    if start and flow is not None:
        set_flow_calibration(bool(flow))
    with open(gcode_path, "rb") as fh:
        r = requests.post(f"{url}/server/files/upload", headers=mr_headers(),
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
        # A full address from Settings, or only the port: the page then uses the host it was opened with.
        "monstermate": config.get("monstermate_url") or config.get("monstermate_port"),
        "password": bool(config.get("app_password")),
        "kobra_s1": config.kobra_s1(),
    }

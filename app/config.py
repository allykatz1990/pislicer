"""
config.py: every setting the app uses, in one place.

Settings come from environment variables (the .env file that install.sh writes,
or Docker's environment). The Settings page can override the add-on addresses;
those overrides are saved in DATA_DIR/settings.json and win over the environment.

Every add-on setting is optional. An empty value simply turns that feature off,
so the app never errors because Spoolman, a printer or a password isn't set up.
"""
import json
import os
import pathlib
import threading

# ---------------------------------------------------------------------------
# Fixed settings (environment only; changing them needs a restart)
# ---------------------------------------------------------------------------

# Where profiles, jobs, uploads and settings.json live. Docker mounts ./data here.
DATA_DIR = pathlib.Path(os.getenv("DATA_DIR", "/data"))

# The extracted OrcaSlicer AppImage. The Docker image puts it at /opt/orca.
ORCA_DIR = pathlib.Path(os.getenv("ORCA_DIR", "/opt/orca"))
ORCA_BIN = os.getenv("ORCA_BIN", str(ORCA_DIR / "AppRun"))

# Run Orca inside a throwaway virtual display. Orca's command line is meant to
# run headless, but some builds still touch GTK at startup; xvfb-run makes that
# harmless. Set to 0 to call Orca directly.
ORCA_XVFB = os.getenv("ORCA_XVFB", "1") == "1"

# Lower the slicer's CPU priority so a kiosk screen or Plex on the same Pi
# stays smooth while a slice runs. 0 = normal priority, 19 = lowest.
SLICE_NICE = int(os.getenv("SLICE_NICE", "10"))

# Give up on one slice after this many seconds.
SLICE_TIMEOUT = int(os.getenv("SLICE_TIMEOUT", "900"))

# Upload and copy limits, to protect a small Pi from huge jobs.
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))
MAX_COPIES = int(os.getenv("MAX_COPIES", "50"))

# Finished jobs (and their G-code) are kept this many days, then cleaned up.
JOB_KEEP_DAYS = int(os.getenv("JOB_KEEP_DAYS", "7"))

# Folders under DATA_DIR. Created on startup if missing.
PROFILES_DIR = DATA_DIR / "profiles"
JOBS_DIR = DATA_DIR / "jobs"
UPLOADS_DIR = DATA_DIR / "uploads"
ORCA_DATA_DIR = DATA_DIR / "orca-data"   # Orca's own config folder (--datadir)
SETTINGS_FILE = DATA_DIR / "settings.json"

# ---------------------------------------------------------------------------
# Changeable settings (environment, overridable from the Settings page)
# ---------------------------------------------------------------------------

# name -> environment variable it starts from
_EDITABLE = {
    "spoolman_url": "SPOOLMAN_URL",     # e.g. http://192.168.1.10:7912  (optional)
    "moonraker_url": "MOONRAKER_URL",   # e.g. http://192.168.1.20:7125 (optional)
    "app_password": "APP_PASSWORD",     # optional page password
    # Rinkhals printers only: the printer's SSH password, used to switch "level
    # the bed first" per print (addons.set_leveling). Empty = Rinkhals' own
    # standard login (root / rockchip).
    "printer_ssh_password": "PRINTER_SSH_PASSWORD",
    # Optional Moonraker API key, sent as X-Api-Key. Most Klipper printers
    # trust the home network and don't need one.
    "moonraker_api_key": "MOONRAKER_API_KEY",
    # "1" = Anycubic Kobra S1 compatibility: the ACE (slot picker, dryer) over
    # Anycubic LAN Mode, and leveling / flow calibration through Rinkhals.
    # "0" = a plain Moonraker printer (Klipper: Qidi, Sovol, Voron, InfiMech...),
    # and none of those parts are shown or sent. See init_kobra_s1().
    "kobra_s1": "KOBRA_S1",
    # MonsterMate (github.com/allykatz1990/monstermate), optional: where its page
    # is, for the "Put in a MonsterMate project" link on a finished slice. On the
    # same machine nobody has to fill this in: MonsterMate says its port with
    # every request (main.py, _monstermate), and that is kept in monstermate_port.
    "monstermate_url": "MONSTERMATE_URL",
    "monstermate_port": "MONSTERMATE_PORT",
}

_lock = threading.Lock()


def ensure_dirs() -> None:
    """Create the data folders the first time the app starts."""
    for d in (PROFILES_DIR, JOBS_DIR, UPLOADS_DIR, ORCA_DATA_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _saved() -> dict:
    """Overrides saved from the Settings page (empty if none yet)."""
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def get(name: str) -> str:
    """Current value of an editable setting: Settings page first, then environment."""
    saved = _saved()
    if name in saved:
        return (saved[name] or "").strip()
    return os.getenv(_EDITABLE[name], "").strip()


def all_editable() -> dict:
    """Every editable setting with its current value (password hidden)."""
    out = {k: get(k) for k in _EDITABLE}
    out["app_password"] = "set" if out["app_password"] else ""
    out["printer_ssh_password"] = "set" if out["printer_ssh_password"] else ""   # never sent back
    out["moonraker_api_key"] = "set" if out["moonraker_api_key"] else ""         # never sent back
    out["kobra_s1"] = kobra_s1()
    return out


def kobra_s1() -> bool:
    """Is Anycubic Kobra S1 compatibility (ACE, LAN Mode, Rinkhals) on?"""
    return get("kobra_s1").lower() in ("1", "true", "on", "yes")


def init_kobra_s1(existing_install: bool) -> None:
    """
    Run once at startup. The Kobra S1 switch arrived in 0.3.0; before that the
    Kobra S1 parts were always on. So an install that already has printer
    profiles keeps them on, and a new install starts with them off (a plain
    Moonraker printer). The choice is saved, so this only decides once.
    The KOBRA_S1 environment variable, if set, wins as usual.
    """
    if "kobra_s1" in _saved() or os.getenv("KOBRA_S1"):
        return
    save({"kobra_s1": "1" if existing_install else "0"})


def save(changes: dict) -> None:
    """Store Settings-page changes. Unknown names are ignored on purpose."""
    with _lock:
        saved = _saved()
        for k, v in changes.items():
            if k in _EDITABLE:
                v = (v or "").strip()
                saved[k] = v if k.endswith(("password", "_key")) else v.rstrip("/")
        SETTINGS_FILE.write_text(json.dumps(saved, indent=2))

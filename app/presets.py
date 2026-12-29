"""
presets.py: named Slice-page presets ("save my current settings").

A preset is everything on the Slice page that applies to a print: the printer,
print profile, filament (or Spoolman spool), copies, and every option, including
the custom settings with their on/off state. They live on the Pi in
DATA_DIR/presets.json, so a preset saved on the phone also shows in a browser,
and survives reinstalling the Android app.

Options go through options.clean() on the way in, the same check every slice
gets, so a preset can't smuggle in a blocked custom setting (start G-code etc.).
"""
import json
import threading

from . import config, options

FILE_NAME = "presets.json"
MAX_PRESETS = 100
MAX_NAME = 60
_lock = threading.Lock()


def _path():
    return config.DATA_DIR / FILE_NAME


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    # Write to a temp file then rename, so a power cut can't leave half a file.
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(_path())


def list_presets() -> list:
    """Presets sorted by name, for the chips on the Slice page."""
    data = _load()
    return [dict(v, name=k) for k, v in sorted(data.items(), key=lambda kv: kv[0].lower())]


def _text(v, limit=200):
    return str(v).strip()[:limit] if v not in (None, "") else None


def save_preset(name: str, body: dict) -> dict:
    """Save (or replace) a preset. Raises ValueError for a bad name or too many presets."""
    name = (name or "").strip()
    if not name or len(name) > MAX_NAME:
        raise ValueError(f"Give the preset a name of 1 to {MAX_NAME} characters")
    try:
        copies = max(1, min(50, int(body.get("copies") or 1)))
    except (TypeError, ValueError):
        copies = 1
    spool = body.get("spool")
    try:
        spool = int(spool) if spool not in (None, "") else None
    except (TypeError, ValueError):
        spool = None
    preset = {
        "machine": _text(body.get("machine")),
        "process": _text(body.get("process")),
        "filament": _text(body.get("filament")),
        "spool": spool,
        "copies": copies,
        "options": options.clean(body.get("options") or {}),
    }
    with _lock:
        data = _load()
        if name not in data and len(data) >= MAX_PRESETS:
            raise ValueError(f"You already have {MAX_PRESETS} presets; delete one first")
        data[name] = preset
        _save(data)
    return dict(preset, name=name)


def delete_preset(name: str) -> bool:
    with _lock:
        data = _load()
        if name not in data:
            return False
        del data[name]
        _save(data)
        return True

"""
slicer.py: run OrcaSlicer's command line and read the result.

One slice = one Orca process:
  orca --datadir ... --slice 1
       --load-settings "printer.json;process.json" --load-filaments filament.json
       --arrange 1 [--repetitions N] [options] --outputdir OUT model.stl

Copies on one plate use --repetitions. If Orca rejects that (older builds, or a
model it can't repeat), the same model is loaded N times with --arrange 1,
which always works.
"""
import json
import os
import pathlib
import re
import shutil
import subprocess

from . import config

MODEL_EXTS = {".stl", ".3mf", ".obj", ".step", ".stp", ".amf"}


# ---------------------------------------------------------------------------
# Model files
# ---------------------------------------------------------------------------

def looks_like_stl(data: bytes) -> bool:
    """ASCII STL starts with 'solid'; binary STL is 84 bytes + 50 per triangle."""
    if data[:512].lstrip().lower().startswith(b"solid"):
        return True
    if len(data) >= 84:
        count = int.from_bytes(data[80:84], "little")
        return len(data) == 84 + 50 * count
    return False


def normalize_model(path: pathlib.Path) -> pathlib.Path:
    """
    Make sure the model has an extension Orca understands.
    STLs sent through chat apps often arrive as .txt; if the bytes are an STL,
    rename it. Anything else that isn't a model is refused.
    """
    ext = path.suffix.lower()
    if ext in MODEL_EXTS:
        return path
    data = path.read_bytes()
    if looks_like_stl(data):
        new = path.with_suffix(".stl")
        path.rename(new)
        return new
    raise ValueError("That file isn't a 3D model (STL, 3MF, OBJ, STEP or AMF)")


# ---------------------------------------------------------------------------
# Running Orca
# ---------------------------------------------------------------------------

def _base_cmd() -> list[str]:
    cmd = []
    if config.SLICE_NICE > 0 and shutil.which("nice"):
        cmd += ["nice", "-n", str(config.SLICE_NICE)]
    if config.ORCA_XVFB and shutil.which("xvfb-run"):
        cmd += ["xvfb-run", "-a"]          # private virtual display, auto-numbered
    cmd += [config.ORCA_BIN, "--datadir", str(config.ORCA_DATA_DIR)]
    return cmd


def _run(cmd: list[str], cwd: pathlib.Path) -> tuple[int, str]:
    """Run Orca, return (exit code, last part of its output for error messages)."""
    env = dict(os.environ, HOME=str(config.ORCA_DATA_DIR))   # keep Orca's files in /data
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=config.SLICE_TIMEOUT, env=env)
        return p.returncode, (p.stdout + "\n" + p.stderr)[-6000:]
    except subprocess.TimeoutExpired:
        return 124, f"Slicing took longer than {config.SLICE_TIMEOUT} seconds and was stopped."
    except FileNotFoundError:
        return 127, f"OrcaSlicer wasn't found at {config.ORCA_BIN}."


_version_cache = None


def orca_version() -> str:
    """
    The OrcaSlicer release in use, for the Settings page. Read from the note the
    Docker build leaves next to Orca; falls back to asking Orca itself once.
    '' if Orca isn't there.
    """
    global _version_cache
    if _version_cache is None:
        note = config.ORCA_DIR / "PISLICER_ORCA_VERSION"
        if note.exists():
            _version_cache = note.read_text().splitlines()[0].lstrip("vV")
        else:
            code, out = _run(_base_cmd() + ["--help"], config.DATA_DIR)
            m = re.search(r"OrcaSlicer[^\d]*(\d+\.\d+\.\d+)", out)
            _version_cache = m.group(1) if m else ("unknown" if code == 0 else "")
    return _version_cache


def export_stl(model: pathlib.Path, out_dir: pathlib.Path) -> list[pathlib.Path]:
    """
    Any model OrcaSlicer reads (3MF, OBJ, STEP...) as STL files, one per object,
    written by OrcaSlicer itself (--export-stl puts them in out_dir/stl/).
    Used by mirrored copies (mirror.py), which work on STL triangles.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    code, log = _run(_base_cmd() + ["--export-stl", "--outputdir", str(out_dir), str(model)], out_dir)
    stls = sorted((out_dir / "stl").glob("*.stl")) or sorted(out_dir.glob("*.stl"))
    if code != 0 or not stls:
        raise SliceError("OrcaSlicer couldn't turn this model into STL for mirroring. " + _explain(log, code))
    return stls


def slice_model(model: pathlib.Path, out_dir: pathlib.Path, machine: pathlib.Path,
                process: pathlib.Path, filament: pathlib.Path, copies: int,
                extra_args: list[str], files: list | None = None,
                laid: pathlib.Path | None = None) -> dict:
    """
    Slice one model. Returns {"gcode": path, "log": text, "method": ...}.
    files=[paths] instead loads exactly those files, each once, on one plate
    (mirrored copies: the original N times and the mirrored file M times).
    laid=path instead slices a plate that is laid out already (layout.py).
    Raises RuntimeError with Orca's own message when slicing fails.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    settings = ["--load-settings", f"{machine};{process}", "--load-filaments", str(filament)]

    def attempt(model_args, copy_args, method):
        for old in out_dir.glob("*.gcode"):
            old.unlink()
        # With a laid out plate Orca refuses --arrange, even "0": the list says it already.
        cmd = (_base_cmd() + ["--slice", "1"] + settings + ([] if laid else ["--arrange", "1"])
               + copy_args + extra_args + ["--outputdir", str(out_dir)] + model_args)
        code, log = _run(cmd, out_dir)
        gcodes = sorted(out_dir.glob("*.gcode"))
        return code, log, (gcodes[0] if gcodes else None), method

    if laid:
        code, log, gcode, method = attempt([], ["--load-assemble-list", str(laid)], "laid out")
    elif files:
        code, log, gcode, method = attempt([str(f) for f in files], [], "files")
    elif copies > 1:
        code, log, gcode, method = attempt([str(model)], ["--repetitions", str(copies)],
                                           "repetitions")
        if code != 0 or gcode is None:
            # Fallback: the same model loaded several times, arranged by Orca.
            code, log, gcode, method = attempt([str(model)] * copies, [], "repeat-file")
    else:
        code, log, gcode, method = attempt([str(model)], [], "single")

    (out_dir / "orca.log").write_text(log)
    if code != 0 or gcode is None:
        raise SliceError(_explain(log, code), rejected_settings(log))
    return {"gcode": gcode, "log": log, "method": method}


class SliceError(RuntimeError):
    """Slicing failed. .rejected lists settings Orca refused, if that was the cause."""
    def __init__(self, message: str, rejected=None):
        super().__init__(message)
        self.rejected = rejected or []


def rejected_settings(log: str) -> list[dict]:
    """
    Settings OrcaSlicer refused while checking the profiles (its error -18,
    "Param values in 3mf/config error"). Orca prints one "name: reason" line per
    bad setting between that heading and "run found error". Profiles converted
    from another slicer (like Anycubic Slicer Next) can carry a value mainline
    Orca doesn't allow.
    """
    out, inside = [], False
    for line in log.splitlines():
        text = line.strip()
        if "param values in 3mf/config error" in text.lower():
            inside = True
            continue
        if not inside:
            continue
        if "run found error" in text.lower():
            break
        m = re.match(r"^(?:\[[^\]]*\]\s*)*([a-z][a-z0-9_]*)\s*:\s*(.*)$", text)
        if m:
            out.append({"key": m.group(1), "reason": m.group(2).strip()[:200]})
    return out[:30]


def _explain(log: str, code: int) -> str:
    """Pick the most useful lines out of Orca's output for the page."""
    bad = rejected_settings(log)
    if bad:
        return ("OrcaSlicer refused these settings from your profiles: "
                + "; ".join(f"{b['key']} ({b['reason']})" if b["reason"] else b["key"] for b in bad))
    lines = [l.strip() for l in log.splitlines() if l.strip()]
    useful = [l for l in lines if re.search(r"error|fail|invalid|not found|cannot|can't", l, re.I)]
    text = "\n".join((useful or lines)[-8:])
    return text or f"OrcaSlicer stopped with code {code} and no message."


def warnings_in(log: str) -> list[str]:
    """Warning lines Orca printed (used by strict mode)."""
    return [l.strip() for l in log.splitlines() if re.search(r"\bwarn(ing)?\b", l, re.I)][:10]


# ---------------------------------------------------------------------------
# Reading the G-code
# ---------------------------------------------------------------------------

def _tail(path: pathlib.Path, size=400_000) -> str:
    """Orca writes its summary and settings at the end; read only that part."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - size))
        return fh.read().decode("utf-8", "replace")


def _head(path: pathlib.Path, size=200_000) -> str:
    with open(path, "rb") as fh:
        return fh.read(size).decode("utf-8", "replace")


def read_stats(gcode: pathlib.Path, out_dir: pathlib.Path) -> dict:
    """Print time, filament grams and how many copies made it onto the plate."""
    text = _head(gcode) + "\n" + _tail(gcode)
    stats = {"time": None, "seconds": None, "grams": None, "meters": None, "objects": None}

    m = re.search(r";\s*(?:model printing time|estimated printing time[^=]*)\s*[:=]\s*([^;\n]+)",
                  text, re.I)
    if m:
        stats["time"] = m.group(1).strip()
        stats["seconds"] = _to_seconds(stats["time"])
    m = re.search(r";\s*(?:total )?filament used \[g\]\s*=\s*([\d.,\s]+)", text, re.I)
    if m:
        stats["grams"] = round(sum(float(x) for x in re.findall(r"[\d.]+", m.group(1))), 2)
    m = re.search(r";\s*(?:total )?filament used \[mm\]\s*=\s*([\d.,\s]+)", text, re.I)
    if m:
        stats["meters"] = round(sum(float(x) for x in re.findall(r"[\d.]+", m.group(1))) / 1000, 2)

    # Objects on the plate: Klipper-style printers get EXCLUDE_OBJECT_DEFINE
    # lines, one per object, which is the most reliable count.
    names = set(re.findall(r"EXCLUDE_OBJECT_DEFINE NAME=['\"]?([^\s'\"]+)", text))
    if names:
        stats["objects"] = len(names)
    else:
        # Statistics JSON from --export-statistics, if Orca wrote one.
        for f in out_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text())
            except ValueError:
                continue
            count = _find_key(data, "sliced_count")
            if count:
                stats["objects"] = int(count)
                break
    return stats


def _find_key(data, key):
    if isinstance(data, dict):
        if key in data:
            return data[key]
        for v in data.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(data, list):
        for v in data:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _to_seconds(text: str):
    """'1d 2h 3m 4s' -> seconds."""
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    total = sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([dhms])", text))
    return total or None

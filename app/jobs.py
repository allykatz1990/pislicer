"""
jobs.py: the slice queue.

A small Pi should only ever run one slicer at a time, so every slice goes into
a queue and one background worker handles them in order. The phone asks this
app for the job's status every couple of seconds; nothing ever polls the printer.

Each job lives in DATA_DIR/jobs/<id>/ with job.json (status and results), the
model, the per-job filament profile, Orca's log and the finished G-code.
"""
import datetime
import json
import logging
import pathlib
import queue
import re
import shutil
import threading
import time
import traceback
import uuid

from . import addons, mirror, config, layout, options, profiles, slicer, thumbnail

log = logging.getLogger("pislicer.jobs")

MAX_PIECES = 200          # on one plate, all parts and copies together

_queue: "queue.Queue[str]" = queue.Queue()
_lock = threading.Lock()


def _job_dir(job_id: str) -> pathlib.Path:
    if not re.fullmatch(r"[a-f0-9]{10}", job_id):
        raise ValueError("Bad job id")
    return config.JOBS_DIR / job_id


def read(job_id: str) -> dict:
    try:
        return json.loads((_job_dir(job_id) / "job.json").read_text())
    except FileNotFoundError:
        raise ValueError("That job doesn't exist (it may have been cleaned up)")


def _write(job_id: str, data: dict) -> None:
    with _lock:
        path = _job_dir(job_id) / "job.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(path)


def _update(job_id: str, **changes) -> dict:
    data = read(job_id)
    data.update(changes)
    _write(job_id, data)
    return data


def recent(limit=30) -> list:
    """Newest jobs first, for the Jobs list."""
    rows = []
    for d in config.JOBS_DIR.glob("*/job.json"):
        try:
            rows.append(json.loads(d.read_text()))
        except ValueError:
            continue
    rows.sort(key=lambda r: r.get("created", ""), reverse=True)
    return rows[:limit]


def short_name(text: str) -> str:
    """Printer-friendly file name part: letters, digits, dash, underscore."""
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")
    return s[:28] or "model"


# ---------------------------------------------------------------------------
# Creating a job
# ---------------------------------------------------------------------------

def create(upload_path: pathlib.Path, original_name: str, copies: int, machine: str,
           process: str, filament: str | None, spool_id: int | None, opts: dict,
           test_for: dict | None = None, plate: list | None = None,
           material: str = "", remember: bool = True) -> str:
    """
    Validate the request, copy the model into a new job folder, and queue it.
    plate: several different parts on one plate, as [{path, name, as_is, mirrored}].
    Then copies means how many times the whole set, and upload_path isn't used.
    material: what the parts are meant to be made of. A filament profile of anything else is refused.
    remember: False leaves the options you last used with this print profile as they are.
    """
    copies = max(1, min(int(copies), config.MAX_COPIES))
    clean_opts = options.clean(opts or {})
    if plate:
        plate = [p for p in plate if p["as_is"] + p["mirrored"] > 0]
        if not plate:
            raise ValueError("Set at least one part to 1 or more")
        # Each part says itself how many are mirrored, so the page's "Mirrored copies" is off.
        clean_opts = {k: v for k, v in clean_opts.items() if k not in ("mirror", "mirror_axis")}
        if "at" in plate[0]:             # laid out already: one of it, and nothing may move or turn a part
            copies = 1
            clean_opts = {k: v for k, v in clean_opts.items() if k not in layout.MOVES}
        pieces = copies * sum(p["as_is"] + p["mirrored"] for p in plate)
        if pieces > MAX_PIECES:
            raise ValueError(f"That's {pieces} parts on one plate, and {MAX_PIECES} is the most")
    # Resolve profiles now so a bad choice is reported immediately.
    machine_path = profiles.path_for("machine", machine)
    process_path = profiles.path_for("process", process)

    spool = None
    if spool_id:
        spool = addons.get_spool(int(spool_id))
        if spool is None:
            raise ValueError("That spool wasn't found in Spoolman")
        filament = filament or spool.get("orca_profile") or _filament_for_material(spool["material"], machine)
    if not filament:
        filament = profiles.load_library()["defaults"].get("filament")
    if not filament:
        raise ValueError("Pick a filament profile (or link one to the spool in Spoolman)")
    filament_path = profiles.path_for("filament", filament)
    if material:
        of = str(profiles._first((profiles._read_json(filament_path) or {}).get("filament_type")) or "")
        if of.upper() != material.upper():
            raise ValueError(f"The filament profile {filament} is {of or 'of no known material'}, and these parts want {material}")

    job_id = uuid.uuid4().hex[:10]
    jdir = _job_dir(job_id)
    jdir.mkdir(parents=True)
    if plate:
        kept = []
        for i, part in enumerate(plate):
            to = jdir / "parts" / str(i) / part["path"].name      # its own name: OrcaSlicer writes it into the G-code
            to.parent.mkdir(parents=True)
            shutil.copy(part["path"], to)
            kept.append({"file": str(to.relative_to(jdir)), **{k: part[k] for k in ("name", "as_is", "mirrored", "at", "settings") if k in part}})
        plate = kept
        model = jdir / kept[0]["file"]
    else:
        model = jdir / ("model" + upload_path.suffix.lower())
        shutil.copy(upload_path, model)
        model = slicer.normalize_model(model)

    stem = short_name(original_name if plate else pathlib.Path(original_name).stem)
    # Mirrored copies count on top of the original, as asked for (Dec 29):
    # 1 copy = the part plus 1 mirrored, 15 copies = 16 parts, 8 of each.
    parts = pieces if plate else copies + 1 if clean_opts.get("mirror") else copies
    data = {
        "id": job_id,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "status": "queued",
        "model_name": original_name,
        "model_file": str(model.relative_to(jdir)),
        "plate_parts": plate,              # several different parts, or None for one model
        "copies": copies,
        "parts": parts,                    # pieces asked for on the plate
        "machine": machine, "process": process, "filament": filament,
        "spool": spool,
        "options": clean_opts,
        "paths": {"machine": str(machine_path), "process": str(process_path),
                  "filament": str(filament_path)},
        "output_name": f"{stem}_{short_name(process)[:16]}.gcode" if plate else f"{stem}_x{parts}{'_mirror' if clean_opts.get('mirror') else ''}_{short_name(process)[:16]}.gcode",
        # Set when this job is the test slice for a newly uploaded profile.
        "test_for": test_for,
    }
    _write(job_id, data)
    if remember and not test_for:
        # Temperatures belong to the filament, not the print profile, so they
        # aren't remembered with the print profile's other options.
        profiles.remember_options(process, {k: v for k, v in clean_opts.items()
                                            if k not in ("nozzle_temp", "bed_temp", "bed_type",
                                                         # remembered on the phone instead, across profiles:
                                                         "fuzzy_skin", "fuzzy_thickness",
                                                         "fuzzy_point_distance", "first_layer_height",
                                                         # per model, not per profile:
                                                         "mirror", "mirror_axis")})
        if clean_opts.get("bed_type"):
            profiles.remember_plate(machine, clean_opts["bed_type"])   # the plate is per printer
    _queue.put(job_id)
    return job_id


def filament_for(filament: str | None, spool_id, machine: str | None = None) -> str | None:
    """Which filament profile a slice would use (the same choice create() makes)."""
    if spool_id:
        spool = addons.get_spool(int(spool_id))
        if spool:
            filament = filament or spool.get("orca_profile") or _filament_for_material(spool["material"], machine)
    return filament or profiles.load_library()["defaults"].get("filament")


def _filament_for_material(material: str, machine: str | None = None) -> str | None:
    """
    The filament profile to use for a spool that doesn't name one: one of that
    material that suits the chosen printer. A vendor folder holds one per nozzle
    size ("Anycubic PETG @Anycubic Kobra S1 0.25 nozzle", "... 0.4 nozzle"), and
    the 0.25 one limits flow to a trickle, so picking the first by name made a
    0.4 nozzle print take three times as long (Dec 25). Your default filament
    wins when it is that material and suits the printer.
    """
    lib = profiles.list_profiles()
    same = [r for r in lib["filament"] if (r.get("material") or "").upper() == material.upper()]
    if machine:
        suits = [r for r in same if machine in (r.get("machines") or [])]
        same = suits or same                       # nothing suits: fall back to any match
    default = lib["defaults"].get("filament")
    for row in same:
        if row["name"] == default:
            return row["name"]
    return same[0]["name"] if same else None


def _filament_for_spool(base: pathlib.Path, spool: dict, jdir: pathlib.Path) -> pathlib.Path:
    """
    A per-job copy of the filament profile with this spool's colour, density and
    cost, so the G-code colour, the gram estimate and the cost are right for the
    spool you picked. Temperatures stay as your tuned profile has them.
    """
    data = json.loads(base.read_text())
    if spool.get("color"):
        data["filament_colour"] = ["#" + spool["color"].upper()]
    if spool.get("density"):
        data["filament_density"] = [str(spool["density"])]
    if spool.get("cost_per_g"):
        data["filament_cost"] = [str(round(spool["cost_per_g"] * 1000, 2))]  # Orca: per kg
    out = jdir / "filament_for_spool.json"
    out.write_text(json.dumps(data, indent=2))
    return out


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------

def _process(job_id: str) -> None:
    job = _update(job_id, status="slicing", started=time.time())
    jdir = _job_dir(job_id)
    p = job["paths"]
    auto_fixed = []
    plate = profiles.plate_for(job["machine"], json.loads(pathlib.Path(p["machine"]).read_text()),
                               job["options"].get("bed_type"))
    _update(job_id, plate=plate)
    # Profiles converted from another slicer (Anycubic Slicer Next especially)
    # can hold a value OrcaSlicer refuses, e.g. retraction_distances_when_cut = 0
    # when Orca allows 10 to 18. Orca itself is the judge: when it names refused
    # settings, remove them from the stored profiles (so Orca's own default
    # applies), keep a backup, and slice again. A few rounds at most, because
    # Orca lists every refused setting at once and one round normally does it.
    files = None
    if job["options"].get("mirror"):
        # Half as is, half mirrored (mirror.py): two STL files, each loaded
        # as many times as needed. Rotation and scale are baked into both.
        o = job["options"]
        try:
            orig, mirr = mirror.prepare_model(jdir / job["model_file"], jdir / "mirror",
                                              o.get("mirror_axis", "x"), o.get("rotate_z") or 0.0,
                                              o.get("scale_pct") or 100.0)
        except (RuntimeError, ValueError) as e:
            _update(job_id, status="failed", error=f"Couldn't make the mirrored copy: {e}",
                    finished=time.time())
            return
        n_orig, n_mirr = mirror.split(job.get("parts") or job["copies"] + 1)
        files = [orig] * n_orig + [mirr] * n_mirr
        _update(job_id, mirror={"axis": o.get("mirror_axis", "x"), "as_is": n_orig, "mirrored": n_mirr})
    laid = None
    if job.get("plate_parts"):
        try:
            if "at" in job["plate_parts"][0]:
                laid = layout.write(jdir, job["plate_parts"], json.loads(pathlib.Path(p["machine"]).read_text()))
            else:
                files = _plate_files(jdir, job["plate_parts"], job["copies"])
        except (RuntimeError, ValueError, OSError) as e:
            _update(job_id, status="failed", error=f"Couldn't get the parts ready: {e}", finished=time.time())
            return
    for attempt in range(3):
        filament = pathlib.Path(p["filament"])
        if job.get("spool"):
            filament = _filament_for_spool(filament, job["spool"], jdir)
        temps = {k: job["options"].get(k) for k in ("nozzle_temp", "bed_temp")}
        if any(v is not None for v in temps.values()):
            # Temperature overrides from the Slice page, on this job's copy only;
            # the stored filament profile keeps its own temperatures.
            data = profiles.apply_temperatures(json.loads(filament.read_text()),
                                               temps["nozzle_temp"], temps["bed_temp"])
            filament = jdir / "filament_for_job.json"
            filament.write_text(json.dumps(data, indent=2))
        # The bed plate picks the bed temperature (and the Kobra S1's leveling
        # temperature). OrcaSlicer 2.5.4's command line takes it as
        # --curr-bed-type, applied over the loaded profiles; without it, it
        # uses the Cool Plate and its 35 C bed. (Newer Orca also reads the
        # printer profile's default_bed_type, so the job's copy of the printer
        # profile carries it too.)
        mdata = json.loads(pathlib.Path(p["machine"]).read_text())
        mdata["default_bed_type"] = plate
        machine_file = jdir / "machine_for_job.json"
        machine_file.write_text(json.dumps(mdata, indent=2))
        try:
            result = slicer.slice_model(
                model=jdir / job["model_file"], out_dir=jdir / "out",
                machine=machine_file, process=pathlib.Path(p["process"]),
                filament=filament, copies=job["copies"], files=files, laid=laid,
                extra_args=options.to_args(job["options"]) + ["--curr-bed-type", plate])
            break
        except RuntimeError as e:
            rejected = getattr(e, "rejected", [])
            fixed = _drop_settings(job, [r["key"] for r in rejected]) if rejected else []
            if fixed and attempt < 2:
                auto_fixed += fixed
                log.info("job %s: reset %s to OrcaSlicer defaults, slicing again", job_id,
                         [f["key"] for f in fixed])
                _update(job_id, auto_fixed=auto_fixed)
                continue
            _update(job_id, status="failed", error=str(e), finished=time.time(),
                    rejected=rejected, auto_fixed=auto_fixed)
            _report_test(job, False, str(e), job_id, rejected)
            return

    final = jdir / job["output_name"]
    if laid:
        layout.names(result["gcode"])
    shutil.move(str(result["gcode"]), final)
    stats = slicer.read_stats(final, jdir / "out")
    if laid and stats.get("objects") and stats["objects"] != job["parts"]:
        _update(job_id, status="failed", finished=time.time(),
                error=f"OrcaSlicer put {stats['objects']} of the {job['parts']} parts on the plate")
        return
    # The picture the printer's screen (and the job card) shows. OrcaSlicer's
    # command line doesn't write one, so thumbnail.py draws it from the
    # toolpaths. A failure here only means no picture, never a failed slice.
    pic = {}
    if thumbnail.enabled():
        try:
            pic = thumbnail.add_to_gcode(final, pathlib.Path(p["machine"]), filament,
                                         jdir / "out" / "preview.png")
        except Exception as e:                 # noqa: BLE001 - keep the G-code either way
            log.warning("thumbnail for %s failed: %s", job_id, e)
            pic = {"error": str(e)[:200]}
    warnings = slicer.warnings_in(result["log"])
    spool = job.get("spool") or {}
    cost = None
    if stats["grams"] and spool.get("cost_per_g"):
        cost = round(stats["grams"] * spool["cost_per_g"], 2)
    enough = None
    if stats["grams"] and spool.get("left_g") is not None:
        enough = spool["left_g"] >= stats["grams"]

    status = "done"
    if job["options"].get("strict") and warnings:
        status = "held"    # strict mode: show the warnings, hold the download back
    _update(job_id, status=status, finished=time.time(), stats=stats, cost=cost,
            spool_enough=enough, warnings=warnings, method=result["method"],
            gcode=final.name, size=final.stat().st_size,
            thumbnail=pic, preview=bool(pic.get("preview")), bed=pic.get("bed"))
    fixed_note = (f" (reset {', '.join(sorted({f['key'] for f in auto_fixed}))} to OrcaSlicer's default)"
                  if auto_fixed else "")
    _report_test(job, True, f"Test cube sliced: {stats.get('time') or 'time unknown'}{fixed_note}", job_id)


def _plate_files(jdir: pathlib.Path, parts: list, sets: int) -> list:
    """
    Every STL to load for a plate of different parts, each as often as it's wanted.
    A mirrored one is written next to it under the same file name, so the G-code
    calls both by the part's name.
    """
    files = []
    for part in parts:
        src = jdir / part["file"]
        files += [src] * (part["as_is"] * sets)
        if part["mirrored"]:
            files += [mirror.flipped(src, src.parent / "mirrored" / src.name)] * (part["mirrored"] * sets)
    return files


def _report_test(job: dict, ok: bool, message: str, job_id: str = "", rejected=None) -> None:
    """If this was a profile's test slice, record the result on that profile."""
    t = job.get("test_for")
    if t:
        profiles.mark_tested(t["kind"], t["name"], ok, message, job_id, rejected or [])


def _worker() -> None:
    while True:
        job_id = _queue.get()
        try:
            _process(job_id)
        except Exception as e:      # never let one bad job stop the queue
            try:
                _update(job_id, status="failed", error=f"Unexpected error: {e}",
                        trace=traceback.format_exc()[-2000:])
            except Exception:
                pass
        finally:
            _queue.task_done()


def release_held(job_id: str) -> dict:
    """Strict mode: you read the warnings and chose to keep the G-code anyway."""
    job = read(job_id)
    if job.get("status") != "held":
        raise ValueError("That job isn't waiting on warnings")
    return _update(job_id, status="done")


def fix_and_retry(job_id: str) -> dict:
    """
    For a job that failed because OrcaSlicer refused some settings: remove those
    settings from the stored printer/process/filament profiles (so Orca uses its
    own default for each), keep the old files in trash/, and queue the same job
    again. Returns {"job": new id, "fixed": [{key, profile}]}.
    """
    job = read(job_id)
    bad = [b["key"] for b in job.get("rejected") or []]
    if not bad:
        raise ValueError("That job didn't fail on refused settings")
    fixed = _drop_settings(job, bad)
    if not fixed:
        raise ValueError("Those settings weren't found in the profiles this job used")
    model = _job_dir(job_id) / job["model_file"]
    new_id = create(model, job["model_name"], job["copies"], job["machine"], job["process"],
                    None if job.get("spool") else job["filament"],
                    (job.get("spool") or {}).get("id"), job.get("options") or {},
                    plate=[{**x, "path": _job_dir(job_id) / x["file"]} for x in job.get("plate_parts") or []] or None,
                    test_for=job.get("test_for"))      # a profile test re-tests the profile
    return {"job": new_id, "fixed": fixed}


def _drop_settings(job: dict, bad: list) -> list:
    """
    Remove the named settings from the stored printer/process/filament profiles
    this job used, so OrcaSlicer uses its own default for each. The old file is
    copied to profiles/trash first. Returns [{key, profile}] for what changed.
    """
    fixed = []
    for kind in ("machine", "process", "filament"):
        name = job[kind]
        try:
            path = profiles.path_for(kind, name)
        except ValueError:
            continue
        data = json.loads(path.read_text())
        keys = [k for k in bad if k in data]
        if not keys:
            continue
        backup = config.PROFILES_DIR / "trash" / f"{path.stem}.before-fix-{int(time.time())}.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, backup)                      # the old version stays recoverable
        for k in keys:
            data.pop(k)
            fixed.append({"key": k, "profile": name})
        path.write_text(json.dumps(data, indent=2))
        profiles.note_reset(kind, name, keys)
    return fixed


def log_text(job_id: str) -> str:
    """OrcaSlicer's own output for a job, for troubleshooting."""
    path = _job_dir(job_id) / "out" / "orca.log"
    return path.read_text() if path.exists() else "No slicer log for this job (it may not have started)."


def preview_path(job_id: str) -> pathlib.Path:
    """The plate picture drawn for the job card (see thumbnail.py)."""
    path = _job_dir(job_id) / "out" / "preview.png"
    if not path.exists():
        raise ValueError("No preview picture for this job")
    return path


def gcode_path(job_id: str) -> pathlib.Path:
    job = read(job_id)
    if job.get("status") != "done" or not job.get("gcode"):
        raise ValueError("That job has no finished G-code")
    return _job_dir(job_id) / job["gcode"]


def cleanup() -> None:
    """Delete jobs and stray uploads older than JOB_KEEP_DAYS."""
    cutoff = time.time() - config.JOB_KEEP_DAYS * 86400
    for base in (config.JOBS_DIR, config.UPLOADS_DIR):
        for d in base.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)


def start() -> None:
    """Start the worker, and re-queue jobs that were waiting when the app stopped."""
    threading.Thread(target=_worker, daemon=True, name="slice-worker").start()
    for job in sorted(recent(200), key=lambda j: j.get("created", "")):
        if job.get("status") in ("queued", "slicing"):
            _update(job["id"], status="queued")
            _queue.put(job["id"])

    def janitor():
        while True:
            try:
                cleanup()
            except Exception:
                pass
            time.sleep(3600)
    threading.Thread(target=janitor, daemon=True, name="cleanup").start()

"""
main.py: the web app (FastAPI). Serves the phone page and its small JSON API.

Pages and files:
  GET  /                      the app (static/index.html)
  GET  /manifest.webmanifest  install-as-app + Android Share target
  POST /share                 Android's Share sheet sends a file here

API (all under /api):
  GET  health, features, settings     status and add-on checks
  POST settings                        save add-on addresses from the Settings page
  POST upload                          store a model, returns an upload id
  POST plate                           store several models that go on one plate, returns an upload id
  POST slice                           queue a slice job
  GET  jobs, jobs/{id}                 job list and one job's status
  GET  jobs/{id}/download              the G-code, as a proper .gcode download
  POST jobs/{id}/send                  send to the printer (optional add-on)
  POST jobs/{id}/release               strict mode: keep G-code despite warnings
  GET  profiles                        the profile library
  POST profiles/upload                 add presets (JSON or bundle zip)
  POST profiles/update, profiles/delete, profiles/forget-options
  GET  printers/bundled                OrcaSlicer's built-in printer list
  POST printers/bundled                add one of those to the library
  GET  spools                          Spoolman spools (empty when Spoolman is off)
"""
import contextlib
import hashlib
import hmac
import json
import os
import pathlib
import re
import shutil
import time
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import ace, addons, config, jobs, layout, presets, profiles, slicer

STATIC = pathlib.Path(__file__).parent / "static"
VERSION = "0.6.0"

@contextlib.asynccontextmanager
async def _lifespan(_app):
    """On startup: make the data folders and start the slice worker."""
    config.ensure_dirs()
    try:
        config.init_kobra_s1(existing_install=bool(profiles.load_library().get("machine")))
    except Exception as e:      # noqa: BLE001
        print(f"Kobra S1 setting not decided: {e}")
    jobs.start()
    # Profiles stored by older versions may carry fixable problems (a "from"
    # field OrcaSlicer refuses, or settings it refuses, which test slices now
    # fix by themselves). Test every profile whose last test failed again.
    try:
        profiles.repair_stored()
        _queue_tests(profiles.failed_tests())
    except Exception as e:      # noqa: BLE001 - never stop the app from starting
        print(f"startup retest skipped: {e}")
    yield


app = FastAPI(title="Pi Slicer", version=VERSION, docs_url=None, redoc_url=None,
              lifespan=_lifespan)


# ---------------------------------------------------------------------------
# Optional password. Off unless APP_PASSWORD (or the Settings page) sets one.
# ---------------------------------------------------------------------------

def _token(password: str) -> str:
    return hmac.new(password.encode(), b"pislicer-login", hashlib.sha256).hexdigest()


@app.middleware("http")
async def _auth(request: Request, call_next):
    password = config.get("app_password")
    # /api/printfile/ is how the printer itself downloads a print (LAN Mode
    # start); it has no password, so each link is a one-time random token.
    open_paths = ("/login", "/static/", "/manifest.webmanifest", "/sw.js", "/api/health",
                  "/api/printfile/")
    if not password or request.url.path.startswith(open_paths):
        return await call_next(request)
    if hmac.compare_digest(request.cookies.get("ps_auth", ""), _token(password)):
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Log in first"}, status_code=401)
    return RedirectResponse("/login" + _opens(request.query_params.get("upload", "")))


@app.middleware("http")
async def _monstermate(request: Request, call_next):
    """
    MonsterMate on this same machine says which port its page is on. Only a port
    number is taken, never an address, so the link can't lead to another computer.
    (Added after _auth, so this runs around it: with a password set, a caller
    that isn't logged in teaches us nothing.)
    """
    response = await call_next(request)
    port = request.headers.get("x-monstermate-port", "")
    if response.status_code < 400 and re.fullmatch(r"[1-9]\d{1,4}", port) and int(port) < 65536 \
            and request.url.path.startswith("/api/") and request.url.path != "/api/health" and config.get("monstermate_port") != port:
        config.save({"monstermate_port": port})
    return response


def _opens(upload: str, start: str = "?") -> str:
    """Keeps the model that a link or the Share sheet came with, across the login."""
    return f"{start}upload={upload}" if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", upload) else ""


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return (STATIC / "login.html").read_text()


@app.post("/login")
def login(password: str = Form(...), upload: str = ""):
    current = config.get("app_password")
    if not current or not hmac.compare_digest(password, current):
        return RedirectResponse("/login?wrong=1" + _opens(upload, "&"), status_code=303)
    resp = RedirectResponse("/" + _opens(upload), status_code=303)
    resp.set_cookie("ps_auth", _token(current), httponly=True, samesite="lax",
                    max_age=60 * 60 * 24 * 365)
    return resp


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def _asset_stamp() -> str:
    """Changes whenever any page file changes (used to make phones load new code)."""
    h = hashlib.sha1()
    for f in sorted(STATIC.glob("*")):
        if f.is_file():
            h.update(f.name.encode()); h.update(str(f.stat().st_mtime_ns).encode())
    return h.hexdigest()[:10]


@app.get("/", response_class=HTMLResponse)
def index():
    # Phones (and the Android app's WebView) can keep an old app.js after an
    # update. A stamp on each script and style link makes them fetch the new one.
    stamp = _asset_stamp()
    html = (STATIC / "index.html").read_text()
    for name in ("app.js", "viewer.js", "style.css"):
        html = html.replace(f"/static/{name}\"", f"/static/{name}?v={stamp}\"")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    # Served from the root so it may control the whole app (needed to install it).
    return FileResponse(STATIC / "sw.js", media_type="application/javascript")


@app.middleware("http")
async def _revalidate_static(request: Request, call_next):
    """Page files: the phone may keep a copy, but must ask the Pi if it changed."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------------------------------------------------------------------
# Status and settings
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health():
    return {"ok": True, "version": VERSION}


@app.get("/api/features")
def features():
    return addons.features()


@app.get("/api/settings")
def get_settings():
    return {"settings": config.all_editable(), "features": addons.features(),
            "orca": slicer.orca_version(), "version": VERSION}


@app.post("/api/settings")
async def set_settings(request: Request):
    body = await request.json()
    changes = {k: body[k] for k in ("spoolman_url", "moonraker_url", "monstermate_url") if k in body}
    if "kobra_s1" in body:
        changes["kobra_s1"] = "1" if body["kobra_s1"] else "0"
    if body.get("moonraker_api_key_new") is not None:
        changes["moonraker_api_key"] = body["moonraker_api_key_new"]
    if body.get("app_password_new") is not None:
        changes["app_password"] = body["app_password_new"]
    if body.get("printer_ssh_password_new") is not None:
        changes["printer_ssh_password"] = body["printer_ssh_password_new"]
    for k in ("spoolman_url", "moonraker_url", "monstermate_url"):
        v = (changes.get(k) or "").strip()
        if v and not re.match(r"^https?://", v):
            raise HTTPException(400, f"{k.replace('_', ' ')} must start with http:// or https://")
    config.save(changes)
    addons.clear_cache()
    return get_settings()


@app.post("/api/settings/test")
async def test_address(request: Request):
    """Test buttons on the Settings page: does this address answer right now?"""
    body = await request.json()
    url = (body.get("url") or "").strip().rstrip("/")
    addons.clear_cache()
    if body.get("kind") == "spoolman":
        return {"ok": addons.spoolman_ok(url)}
    return {"ok": addons.moonraker_ok(url)}


# ---------------------------------------------------------------------------
# Models and slicing
# ---------------------------------------------------------------------------

def _save_upload(file: UploadFile) -> dict:
    """Stream an uploaded model to disk with a size cap. Returns its upload id."""
    upload_id = uuid.uuid4().hex[:12]
    udir = config.UPLOADS_DIR / upload_id
    udir.mkdir(parents=True)
    name = pathlib.Path(file.filename or "model.stl").name
    ext = pathlib.Path(name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext or ""):
        ext = ".stl"
    dest = udir / ("upload" + ext)
    limit = config.MAX_UPLOAD_MB * 1024 * 1024
    size = 0
    with dest.open("wb") as fh:
        while chunk := file.file.read(1 << 20):
            size += len(chunk)
            if size > limit:
                fh.close()
                shutil.rmtree(udir, ignore_errors=True)
                raise HTTPException(413, f"That file is bigger than {config.MAX_UPLOAD_MB} MB")
            fh.write(chunk)
    try:
        slicer.normalize_model(dest)       # also renames chat-app .txt STLs to .stl
    except ValueError as e:
        shutil.rmtree(udir, ignore_errors=True)
        raise HTTPException(400, str(e))
    (udir / "name.txt").write_text(name)
    return {"upload_id": upload_id, "name": name, "size": size}


def _upload_file(upload_id: str) -> tuple[pathlib.Path, str]:
    if not re.fullmatch(r"[a-f0-9]{12}", upload_id or ""):
        raise HTTPException(400, "Bad upload id")
    udir = config.UPLOADS_DIR / upload_id
    if (udir / "plate.json").exists():           # several parts (save_plate): the first stands for all
        plate = _read_plate(upload_id)
        return plate["parts"][0]["path"], plate["name"]
    files = [f for f in udir.glob("upload.*")] if udir.is_dir() else []
    if not files:
        raise HTTPException(404, "That upload is gone. Pick the file again.")
    name = (udir / "name.txt").read_text() if (udir / "name.txt").exists() else files[0].name
    return files[0], name


# --- several parts on one plate -------------------------------------------------
# For programs like MonsterMate, which know which parts belong together: they send
# the STL files with how many of each, and open /?upload=<id>. Kept as
# uploads/<id>/plate.json and uploads/<id>/parts/<n>/<the file's own name>.
# Each part keeps its own folder, because its file name is what OrcaSlicer calls
# it in the G-code, and two parts may share a name.

MAX_PARTS = 40          # different parts on one plate


def _count(v) -> int:
    try:
        return max(0, min(int(v or 0), config.MAX_COPIES))
    except (TypeError, ValueError):
        raise HTTPException(400, "How many of each part has to be a number")


@app.post("/api/plate")
def save_plate(files: list[UploadFile] = File(...), plan: str = Form(...)):
    """
    files: STL files. plan: JSON {"name": "...", "parts": [{"as_is": 1, "mirrored": 0}, ...]},
    one entry per file, in the same order. Another program may also lay the plate out itself
    (MonsterMate's batches do): a part then has "at": [{"x": 10, "y": 20, "spin": 90}, ...], one
    for each piece, and may have "settings": {"walls", "infill_pct", "supports"} of its own.
    """
    try:
        data = json.loads(plan)
        wanted, title = list(data["parts"]), str(data.get("name") or "").strip()[:120]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "The plan for this plate can't be read")
    if not wanted or len(wanted) != len(files) or len(files) > MAX_PARTS:
        raise HTTPException(400, f"A plate takes 1 to {MAX_PARTS} files, each with its own entry in the plan")
    upload_id = uuid.uuid4().hex[:12]
    udir = config.UPLOADS_DIR / upload_id
    udir.mkdir(parents=True)
    limit, size, parts = config.MAX_UPLOAD_MB * 1024 * 1024, 0, []
    try:
        for i, (f, w) in enumerate(zip(files, wanted)):
            name = re.sub(r"[^\w .()+-]", "_", pathlib.Path((f.filename or "").replace("\\", "/")).name).strip(". ")[-120:]
            if not name.lower().endswith(".stl"):
                raise HTTPException(400, f"{name or 'One file'} isn't an STL. A plate of several parts takes only those.")
            dest = udir / "parts" / str(i) / (name[:-4] + ".stl")
            dest.parent.mkdir(parents=True)
            with dest.open("wb") as fh:
                while chunk := f.file.read(1 << 20):
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, f"Those files are bigger than {config.MAX_UPLOAD_MB} MB together")
                    fh.write(chunk)
            with dest.open("rb") as fh:
                head, total = fh.read(512), dest.stat().st_size
            if not (head.lstrip().lower().startswith(b"solid") or total == 84 + 50 * int.from_bytes(head[80:84], "little")):
                raise HTTPException(400, f"{name} isn't an STL that can be read")
            w = w if isinstance(w, dict) else {}
            parts.append({"file": f"parts/{i}/{dest.name}", "name": dest.stem,
                          "as_is": _count(w.get("as_is")), "mirrored": _count(w.get("mirrored"))})
            if w.get("at"):
                try:
                    parts[-1].update(layout.clean(w))
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise HTTPException(400, f"Where {name} goes on the plate can't be read")
        if 0 < sum("at" in p for p in parts) < len(parts):
            raise HTTPException(400, "Either every part has its place on the plate, or none has")
        (udir / "plate.json").write_text(json.dumps({"name": title or parts[0]["name"], "size": size, "parts": parts}))
    except BaseException:
        shutil.rmtree(udir, ignore_errors=True)
        raise
    return upload_info(upload_id)


def _read_plate(upload_id: str) -> dict:
    """plate.json, with each part's full path added."""
    udir = config.UPLOADS_DIR / upload_id
    data = json.loads((udir / "plate.json").read_text())
    return {**data, "parts": [{**p, "path": udir / p["file"]} for p in data["parts"]]}


@app.post("/api/upload")
def upload(file: UploadFile = File(...)):
    return _save_upload(file)


@app.get("/api/upload/{upload_id}")
def upload_info(upload_id: str):
    path, name = _upload_file(upload_id)
    if path.parent.parent.name == "parts":
        plate = _read_plate(upload_id)
        return {"upload_id": upload_id, "name": name, "size": plate["size"],
                "parts": [{k: p[k] for k in ("name", "as_is", "mirrored")} for p in plate["parts"]]}
    return {"upload_id": upload_id, "name": name, "size": path.stat().st_size}


@app.post("/share")
def share_target(model: UploadFile = File(...)):
    """Android Share sheet (installed web app): save the file, open the page with it."""
    info = _save_upload(model)
    return RedirectResponse(f"/?upload={info['upload_id']}", status_code=303)


@app.post("/api/slice")
async def slice_job(request: Request):
    body = await request.json()
    path, name = _upload_file(body.get("upload_id"))
    plate = None
    if path.parent.parent.name == "parts":       # several parts: the page may have changed how many of each
        plate = _read_plate(body["upload_id"])["parts"]
        for p, now in zip(plate, [] if "at" in plate[0] else body.get("parts") or []):
            p.update(as_is=_count(now.get("as_is")), mirrored=_count(now.get("mirrored")))
    try:
        job_id = jobs.create(
            upload_path=path, original_name=name, copies=int(body.get("copies") or 1),
            machine=body.get("machine") or "", process=body.get("process") or "",
            filament=body.get("filament") or None, spool_id=body.get("spool_id") or None,
            opts=body.get("options") or {}, plate=plate,
            material=str(body.get("material") or ""), remember=body.get("remember") is not False)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"job": job_id}


@app.get("/api/jobs")
def list_jobs():
    return jobs.recent()


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    try:
        job = jobs.read(job_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    job.pop("paths", None)          # server paths are of no use to the page
    return job


@app.get("/api/jobs/{job_id}/download")
def download(job_id: str):
    try:
        path = jobs.gcode_path(job_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    # application/octet-stream stops Android saving it as ".gcode.txt";
    # filename= makes FastAPI send Content-Disposition: attachment.
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@app.post("/api/jobs/{job_id}/send")
async def send(job_id: str, request: Request):
    body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
    lan = None
    if not config.kobra_s1():
        # Kobra S1 compatibility off: a plain Moonraker upload (and start).
        # The ACE slot, drying, leveling and flow calibration are never sent.
        body = {"start": body.get("start")}
    try:
        path = jobs.gcode_path(job_id)
        level = body.get("level")
        if body.get("start") and body.get("slot") is not None:
            # Send and print with an ACE slot chosen: start it through the
            # printer's LAN Mode, which takes the slot (and leveling) directly.
            # In a worker thread: while this waits for the printer's answer,
            # the printer is downloading the file from this same app.
            from starlette.concurrency import run_in_threadpool
            result = await run_in_threadpool(_lan_print, job_id, path, body["slot"], bool(level),
                                             bool(body.get("flow")))
            lan = {"lan": True}
        else:
            flow = body.get("flow")
            result = addons.send_to_printer(path, start=bool(body.get("start")),
                                            level=None if level is None else bool(level),
                                            flow=None if flow is None else bool(flow))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(502, "The printer didn't answer. Is it on and on the network?")
    out = {"ok": True, "result": result}
    out.update(lan or {})
    if body.get("start") and body.get("dry"):
        # Dry while it prints: the print has started, so a dryer problem is
        # reported next to it, never as a failed send.
        try:
            from starlette.concurrency import run_in_threadpool
            out["dry"] = await run_in_threadpool(_dry_during, jobs.read(job_id))
        except Exception as e:      # noqa: BLE001
            out["dry_error"] = str(e)
    return out


# One-time download links for the printer (token -> (file, expiry)).
_print_links: dict = {}


def _pi_address(printer_host: str) -> str:
    """This Pi's own address on the network the printer is on."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((printer_host, 9))          # no packet is sent; picks the route
        return sock.getsockname()[0]


def _lan_print(job_id: str, path: pathlib.Path, slot: dict, level: bool, flow: bool = False) -> dict:
    """Have the printer download this G-code from the Pi and print it from `slot`."""
    import hashlib as _h
    import secrets
    from urllib.parse import urlparse
    host = urlparse(config.get("moonraker_url")).hostname
    if not host:
        raise ValueError("No printer address is set (Settings)")
    if not isinstance(slot, dict) or "index" not in slot:
        raise ValueError("Pick an ACE slot")
    md5 = _h.md5(path.read_bytes()).hexdigest()
    token = secrets.token_urlsafe(16)
    _print_links[token] = (path, time.time() + 30 * 60)
    port = int(os.environ.get("PORT", "8090"))
    url = f"http://{_pi_address(host)}:{port}/api/printfile/{token}/{path.name}"
    job = jobs.read(job_id)
    colour = ((job.get("spool") or {}).get("color")) or ""
    return ace.start_print(url, md5, path.stat().st_size, path.name, slot, colour, level, flow)


@app.get("/api/printfile/{token}/{name}")
def printfile(token: str, name: str):
    """The printer fetches a print here (one link per print, valid 30 minutes)."""
    item = _print_links.get(token)
    if not item or item[1] < time.time() or item[0].name != name:
        raise HTTPException(404, "Link expired")
    return FileResponse(item[0], media_type="application/octet-stream", filename=name)


def _dry_during(job: dict) -> dict:
    """
    Start the ACE dryer for about as long as the print takes, at the preset for
    the job's filament material, capped at the unit's limit. The first ACE unit
    the printer reports is used (the Kobra S1 normally has one).
    """
    material = ""
    try:
        f = json.loads(profiles.path_for("filament", job["filament"]).read_text())
        material = str((f.get("filament_type") or [""])[0] if isinstance(f.get("filament_type"), list)
                       else f.get("filament_type") or "").upper()
    except ValueError:
        pass
    temp = ace.PRESETS.get(material, (45, 240))[0]
    seconds = ((job.get("stats") or {}).get("seconds")) or 4 * 3600
    minutes = max(30, -(-int(seconds) // 1800) * 30)          # print time, rounded up to 30 min
    boxes = ace.status()["boxes"]
    if not boxes:
        raise ace.AceError("The printer reported no ACE unit.")
    b = boxes[0]
    return {**ace.start_drying(b["id"], temp, minutes, b.get("model_id")), "material": material or None}


def _need_kobra():
    if not config.kobra_s1():
        raise HTTPException(404, "Anycubic Kobra S1 compatibility is off (Settings)")


@app.get("/api/ace")
def ace_status():
    """The ACE dryer card: each unit's temperature and dryer state (printer LAN Mode)."""
    _need_kobra()
    try:
        return {"ok": True, **ace.status()}
    except ace.AceError as e:
        return {"ok": False, "error": str(e), "boxes": [], "presets": ace.PRESETS}


@app.post("/api/ace/dry")
async def ace_dry(request: Request):
    """Start ({box, temp, minutes, model_id}) or stop ({box, stop: true}) drying."""
    _need_kobra()
    body = await request.json()
    try:
        if body.get("stop"):
            return ace.stop_drying(int(body.get("box", 0)))
        return ace.start_drying(int(body.get("box", 0)), int(body["temp"]), int(body["minutes"]),
                                body.get("model_id"))
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(400, str(e) or "Give a temperature and a time")


@app.post("/api/jobs/{job_id}/fix")
def fix(job_id: str):
    """Slicing failed on refused settings: reset them in the profiles and slice again."""
    try:
        return jobs.fix_and_retry(job_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/jobs/{job_id}/preview.png")
def job_preview(job_id: str):
    """The plate picture for the job card (the printer gets the same drawing inside the G-code)."""
    try:
        return FileResponse(jobs.preview_path(job_id), media_type="image/png")
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/jobs/{job_id}/log")
def job_log(job_id: str):
    from fastapi.responses import PlainTextResponse
    try:
        return PlainTextResponse(jobs.log_text(job_id))
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/jobs/{job_id}/release")
def release(job_id: str):
    try:
        return jobs.release_held(job_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------

@app.get("/api/profiles")
def get_profiles():
    return profiles.list_profiles()


@app.post("/api/profiles/upload")
def upload_profiles(file: UploadFile = File(...), replace: bool = Form(False),
                    as_base: bool = Form(False), printers: str = Form("")):
    """printers: JSON list of printer names to keep (from the inspect step), or empty."""
    raw = file.file.read(60 * 1024 * 1024 + 1)
    try:
        chosen = json.loads(printers) if printers else None
        report = profiles.add_upload(file.filename or "preset.json", raw, replace=replace,
                                     as_base=as_base, printers=chosen)
    except (ValueError, OSError) as e:
        raise HTTPException(400, str(e))
    report["tests"] = _queue_tests(report["added"])
    return report


def _queue_tests(added: list) -> list:
    """
    Slice the built-in test cube with each new process or filament profile, so a
    profile that can't slice is caught now rather than on a real job.
    Needs a printer profile; without one the test is skipped (and says so).
    """
    lib = profiles.load_library()
    d = lib["defaults"]
    cube = STATIC / "testcube.stl"
    out = []
    for item in added:
        kind, name = item["kind"], item["name"]
        machine = name if kind == "machine" else d.get("machine")
        process = name if kind == "process" else d.get("process")
        filament = name if kind == "filament" else d.get("filament")
        if not (machine and process and filament):
            out.append({**item, "job": None,
                        "note": "Test skipped until you have a printer, process and filament profile"})
            continue
        try:
            job = jobs.create(cube, "test cube.stl", 1, machine, process, filament, None, {},
                              test_for=item)
            profiles.mark_tested(kind, name, None, "Testing…", job)   # shows "testing" meanwhile
            out.append({**item, "job": job})
        except ValueError as e:
            out.append({**item, "job": None, "note": str(e)})
    return out


@app.get("/api/temperatures")
def temperatures(machine: str = "", filament: str = "", spool: int | None = None, plate: str = ""):
    """The plate, nozzle and bed temperature the Slice page shows before you change them."""
    try:
        m = json.loads(profiles.path_for("machine", machine).read_text()) if machine else {}
    except ValueError as e:
        raise HTTPException(404, str(e))
    bed_plate = profiles.plate_for(machine, m, plate or None)
    name = jobs.filament_for(filament or None, spool, machine or None)
    if not name:
        return {"nozzle": None, "bed": None, "filament": None, "bed_type": bed_plate}
    try:
        f = json.loads(profiles.path_for("filament", name).read_text())
    except ValueError as e:
        raise HTTPException(404, str(e))
    sp = addons.get_spool(int(spool)) if spool else None
    return {**profiles.temperatures(f, m, bed_plate), "filament": name, "bed_type": bed_plate,
            # Spoolman's own suggested temperatures for the spool, shown as a hint.
            "spool_nozzle": (sp or {}).get("nozzle_temp"), "spool_bed": (sp or {}).get("bed_temp")}


@app.post("/api/profiles/retest")
async def retest_profiles(request: Request):
    """Test a profile again ({kind, name}), or every failed one ({} or {"failed": true})."""
    body = await request.json()
    if body.get("kind") and body.get("name"):
        items = [{"kind": body["kind"], "name": body["name"]}]
    else:
        items = profiles.failed_tests()
    return {"tests": _queue_tests(items)}


@app.post("/api/profiles/inspect")
def inspect_profiles(file: UploadFile = File(...)):
    """Step 1 of an upload: which printers are in this file? Stores nothing."""
    raw = file.file.read(60 * 1024 * 1024 + 1)
    try:
        return profiles.inspect_upload(file.filename or "preset.json", raw)
    except (ValueError, OSError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/profiles/prune")
async def prune_profiles(request: Request):
    """Tidy up: keep only presets for the printers you picked (dry_run first)."""
    b = await request.json()
    try:
        return profiles.prune(b.get("printers") or [], dry_run=bool(b.get("dry_run", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/profiles/update")
async def update_profile(request: Request):
    b = await request.json()
    try:
        profiles.update(b["kind"], b["name"], label=b.get("label"), note=b.get("note"),
                        make_default=bool(b.get("make_default")),
                        default_for_material=b.get("default_for_material"))
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))
    return profiles.list_profiles()


@app.post("/api/profiles/delete")
async def delete_profile(request: Request):
    b = await request.json()
    try:
        profiles.delete(b["kind"], b["name"])
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))
    return profiles.list_profiles()


@app.get("/api/profiles/options/{process_name}")
def get_remembered(process_name: str):
    return profiles.remembered_options(process_name)


@app.post("/api/profiles/options/{process_name}")
async def save_custom(process_name: str, request: Request):
    """Custom settings rows: save the ticked and unticked ones right away."""
    from . import options as _opts
    body = await request.json()
    try:
        profiles.remember_custom(process_name, _opts.clean_free(body.get("free_form")),
                                 _opts.clean_free(body.get("free_form_off")))
    except ValueError as e:
        raise HTTPException(404, str(e))
    return profiles.remembered_options(process_name)


# --- Presets: saved Slice-page settings (see presets.py) ---
@app.get("/api/presets")
def get_presets():
    return presets.list_presets()


@app.post("/api/presets")
async def save_preset(request: Request):
    b = await request.json()
    try:
        return presets.save_preset(b.get("name", ""), b)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/presets/{name}")
def delete_preset(name: str):
    if not presets.delete_preset(name):
        raise HTTPException(404, "No preset with that name")
    return {"ok": True}


@app.post("/api/profiles/forget-options")
async def forget(request: Request):
    b = await request.json()
    profiles.forget_options(b.get("name", ""))
    return {"ok": True}


@app.get("/api/printers/bundled")
def bundled_printers(vendor: str = ""):
    try:
        return profiles.bundled_printers(vendor)
    except ValueError as e:
        raise HTTPException(502, str(e))


@app.post("/api/printers/bundled")
async def add_bundled(request: Request):
    b = await request.json()
    from starlette.concurrency import run_in_threadpool
    try:
        # Downloads a few dozen small files the first time: off the event loop.
        report = await run_in_threadpool(profiles.add_bundled_printer, b.get("name", ""), b.get("vendor", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    report["tests"] = _queue_tests(report.get("added", []))   # like an upload
    return report


# ---------------------------------------------------------------------------
# Spools (Spoolman add-on)
# ---------------------------------------------------------------------------

@app.get("/api/spools")
def spools():
    return addons.list_spools()

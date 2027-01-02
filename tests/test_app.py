"""
test_app.py: end-to-end tests of the web app with a stand-in slicer.

Run:  python -m pytest -q tests
The tests point the app at tests/fake_orca.py instead of OrcaSlicer, and at a
fake bundled-profile folder, so they run anywhere in seconds.
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import zipfile
import io

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="pislicer-test-"))

# A fake "OrcaSlicer folder": AppRun is our stand-in, and resources/profiles
# holds one bundled vendor printer + process + filament.
ORCA = TMP / "orca"
(ORCA / "resources/profiles/Acme/machine").mkdir(parents=True)
(ORCA / "resources/profiles/Acme/process").mkdir(parents=True)
(ORCA / "resources/profiles/Acme/filament").mkdir(parents=True)
(ORCA / "AppRun").symlink_to(ROOT / "tests/fake_orca.py")
(ORCA / "resources/profiles/Acme/machine/acme_base.json").write_text(json.dumps(
    {"type": "machine", "name": "Acme Base", "instantiation": "false",
     "printable_area": ["0x0", "250x0", "250x250", "0x250"], "nozzle_diameter": ["0.4"]}))
(ORCA / "resources/profiles/Acme/machine/acme_one.json").write_text(json.dumps(
    {"type": "machine", "name": "Acme One 0.4 nozzle", "inherits": "Acme Base",
     "instantiation": "true", "printer_model": "Acme One"}))
(ORCA / "resources/profiles/Acme/process/acme_proc.json").write_text(json.dumps(
    {"type": "process", "name": "0.20mm Standard @Acme", "instantiation": "true",
     "layer_height": "0.2", "wall_loops": "2", "compatible_printers": ["Acme One 0.4 nozzle"]}))
(ORCA / "resources/profiles/Acme/filament/acme_pla.json").write_text(json.dumps(
    {"type": "filament", "name": "Acme PLA", "instantiation": "true",
     "filament_type": ["PLA"], "nozzle_temperature": ["210"]}))

os.environ.update(DATA_DIR=str(TMP / "data"), ORCA_DIR=str(ORCA), ORCA_XVFB="0",
                  SLICE_NICE="0", FAKE_ORCA_LOG=str(TMP / "args.json"),
                  SPOOLMAN_URL="", MOONRAKER_URL="", APP_PASSWORD="",
                  KOBRA_S1="1")     # most tests cover the Kobra S1 extras; see test_kobra_s1_switch_off
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app                    # noqa: E402

client = TestClient(app)
client.__enter__()      # runs startup (folders + slice worker)


def wait_job(job_id, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/api/jobs/{job_id}").json()
        if j["status"] not in ("queued", "slicing"):
            return j
        time.sleep(0.1)
    raise AssertionError("job never finished")


def last_args():
    return json.loads((TMP / "args.json").read_text())


def upload_cube(name="cube.stl"):
    data = (ROOT / "app/static/testcube.stl").read_bytes()
    r = client.post("/api/upload", files={"file": (name, data)})
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------

def test_health_and_features_without_addons():
    assert client.get("/api/health").json()["ok"]
    f = client.get("/api/features").json()
    # Nothing configured: every add-on is simply off, no errors.
    assert f["spoolman"] == {"configured": False, "ok": False}
    assert f["printer"] == {"configured": False, "ok": False}
    assert client.get("/api/spools").json() == []


def test_bundled_printer_list_and_add():
    printers = client.get("/api/printers/bundled").json()
    names = [p["name"] for p in printers]
    assert "Acme One 0.4 nozzle" in names and "Acme Base" not in names
    r = client.post("/api/printers/bundled", json={"name": "Acme One 0.4 nozzle"})
    assert r.status_code == 200, r.text
    stored = json.loads((TMP / "data/profiles/machine/Acme One 0.4 nozzle.json").read_text())
    # Flattened: the parent's bed size is now in the file, and "inherits" is gone.
    assert stored["printable_area"][1] == "250x0" and "inherits" not in stored


def test_upload_user_presets_flattens_and_tests():
    # A user process that inherits from a bundled one (like an Orca export).
    user = {"name": "ASA high quality", "inherits": "0.20mm Standard @Acme",
            "from": "User", "layer_height": "0.12", "wall_loops": "5"}
    fil = {"name": "iSANMATE ASA Black", "inherits": "Acme PLA", "from": "User",
           "filament_type": ["ASA"], "nozzle_temperature": ["255"]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("process/ASA high quality.json", json.dumps(user))
        z.writestr("filament/iSANMATE ASA Black.json", json.dumps(fil))
    r = client.post("/api/profiles/upload", files={"file": ("bundle.zip", buf.getvalue())})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert {a["name"] for a in rep["added"]} == {"ASA high quality", "iSANMATE ASA Black"}
    proc = json.loads((TMP / "data/profiles/process/ASA high quality.json").read_text())
    assert proc["layer_height"] == "0.12" and proc["wall_loops"] == "5"
    assert proc["compatible_printers"] == []          # cleared so any printer works
    # Test slices were queued and finish as "tested".
    for t in rep["tests"]:
        if t.get("job"):
            assert wait_job(t["job"])["status"] == "done"
    prof = client.get("/api/profiles").json()
    tested = {p["name"]: p["tested"] for p in prof["process"]}
    assert tested["ASA high quality"]["ok"] is True


def test_missing_parent_is_explained():
    bad = {"name": "Orphan", "inherits": "Some Slicer Next Base", "layer_height": "0.2"}
    r = client.post("/api/profiles/upload", files={"file": ("o.json", json.dumps(bad).encode())})
    rep = r.json()
    assert rep["skipped"] and "Some Slicer Next Base" in rep["skipped"][0]["reason"]


def test_slice_with_copies_and_options():
    up = upload_cube("bottle opener.stl")
    r = client.post("/api/slice", json={
        "upload_id": up["upload_id"], "copies": 4,
        "machine": "Acme One 0.4 nozzle", "process": "ASA high quality",
        "filament": "iSANMATE ASA Black",
        "options": {"infill_pct": 20, "supports": True, "brim": False, "scale_pct": 110,
                    "free_form": {"seam_position": "rear", "machine_start_gcode": "M999"}}})
    assert r.status_code == 200, r.text
    job = wait_job(r.json()["job"])
    assert job["status"] == "done", job
    args = last_args()
    assert args[args.index("--repetitions") + 1] == "4"
    assert "--sparse-infill-density" in args and "20%" in args
    assert args[args.index("--enable-support") + 1] == "1"
    assert args[args.index("--brim-type") + 1] == "no_brim"
    assert args[args.index("--scale") + 1] == "1.1"
    assert "--seam-position" in args
    assert "--machine-start-gcode" not in args          # G-code fields are blocked
    assert job["stats"]["objects"] == 4
    assert job["stats"]["grams"] == pytest.approx(14.8)
    assert job["stats"]["seconds"] == 3723
    assert job["gcode"].startswith("bottle-opener_x4_") and job["gcode"].endswith(".gcode")
    # The download is a proper .gcode attachment, not text.
    d = client.get(f"/api/jobs/{job['id']}/download")
    assert d.status_code == 200
    assert d.headers["content-type"] == "application/octet-stream"
    assert ".gcode" in d.headers["content-disposition"]
    # Options are remembered for that profile.
    assert client.get("/api/profiles/options/ASA high quality").json()["infill_pct"] == 20


def test_repetitions_fallback(monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_NO_REPS", "1")
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 3,
                                        "machine": "Acme One 0.4 nozzle",
                                        "process": "ASA high quality",
                                        "filament": "iSANMATE ASA Black"})
    job = wait_job(r.json()["job"])
    assert job["status"] == "done" and job["method"] == "repeat-file"
    assert sum(1 for a in last_args() if a.endswith(".stl")) == 3


def test_txt_stl_from_chat_is_accepted_and_junk_refused():
    data = (ROOT / "app/static/testcube.stl").read_bytes()
    r = client.post("/api/upload", files={"file": ("lantern_frame.txt", data)})
    assert r.status_code == 200
    r = client.post("/api/upload", files={"file": ("notes.txt", b"just some notes")})
    assert r.status_code == 400


def test_strict_mode_holds_gcode():
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "Acme One 0.4 nozzle",
                                        "process": "ASA high quality",
                                        "filament": "iSANMATE ASA Black",
                                        "options": {"strict": True}})
    job = wait_job(r.json()["job"])
    assert job["status"] == "held" and job["warnings"]
    assert client.get(f"/api/jobs/{job['id']}/download").status_code == 404
    assert client.post(f"/api/jobs/{job['id']}/release").json()["status"] == "done"


def test_rename_default_delete():
    client.post("/api/profiles/update", json={"kind": "process", "name": "ASA high quality",
                                              "label": "ASA HQ", "note": "0.12 layers"})
    prof = client.get("/api/profiles").json()
    row = [p for p in prof["process"] if p["name"] == "ASA high quality"][0]
    assert row["label"] == "ASA HQ" and row["note"] == "0.12 layers"
    r = client.post("/api/profiles/delete", json={"kind": "filament", "name": "iSANMATE ASA Black"})
    assert r.status_code == 200
    assert list((TMP / "data/profiles/trash").glob("iSANMATE ASA Black*"))   # recoverable


def test_password_when_set():
    from app import config
    config.save({"app_password": "hunter2"})
    try:
        assert client.get("/api/profiles").status_code == 401
        r = client.post("/login", data={"password": "hunter2"}, follow_redirects=False)
        assert r.status_code == 303
        assert client.get("/api/profiles").status_code == 200   # cookie kept by client
    finally:
        # a model that came with a link or the Share sheet is still there after the login
        client.cookies.clear()
        assert client.get("/?upload=abc123", follow_redirects=False).headers["location"] == "/login?upload=abc123"
        assert client.get("/?upload=//evil.example", follow_redirects=False).headers["location"] == "/login"
        go = lambda word: client.post("/login?upload=abc123", data={"password": word}, follow_redirects=False).headers["location"]
        assert go("nope") == "/login?wrong=1&upload=abc123" and go("hunter2") == "/?upload=abc123"
        config.save({"app_password": ""})


def test_spool_picks_profile_and_sets_colour(monkeypatch):
    """A Spoolman spool: its linked profile is used and its colour/cost go into the job."""
    from app import addons
    # Re-add a filament profile (an earlier test deleted it).
    fil = {"name": "iSANMATE ASA Black", "inherits": "Acme PLA", "filament_type": ["ASA"]}
    client.post("/api/profiles/upload", data={"replace": "true"},
                files={"file": ("f.json", json.dumps(fil).encode())})
    spool = {"id": 12, "name": "Black", "vendor": "iSANMATE", "material": "ASA",
             "color": "112233", "left_g": 5, "location": "", "density": 1.07,
             "orca_profile": None, "cost_per_g": 0.02, "ace_slot": 2}
    monkeypatch.setattr(addons, "get_spool", lambda sid: spool if sid == 12 else None)
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 2,
                                        "machine": "Acme One 0.4 nozzle",
                                        "process": "ASA high quality", "spool_id": 12})
    assert r.status_code == 200, r.text
    job = wait_job(r.json()["job"])
    assert job["status"] == "done", job
    assert job["filament"] == "iSANMATE ASA Black"          # matched by material
    per_job = json.loads((TMP / f"data/jobs/{job['id']}/filament_for_spool.json").read_text())
    assert per_job["filament_colour"] == ["#112233"]
    assert job["cost"] == pytest.approx(7.4 * 0.02, abs=0.01)
    assert job["spool_enough"] is False                     # 5 g left, needs 7.4 g


def test_child_first_then_base_resolves():
    """Upload a Slicer Next-style preset before its parent; it finishes when the parent arrives."""
    child = {"name": "PLA fast", "inherits": "SN Base Process", "layer_height": "0.28"}
    r = client.post("/api/profiles/upload", files={"file": ("c.json", json.dumps(child).encode())})
    assert r.json()["skipped"]
    base = {"name": "SN Base Process", "type": "process", "instantiation": "true",
            "layer_height": "0.2", "wall_loops": "3"}
    r = client.post("/api/profiles/upload", data={"as_base": "true"},
                    files={"file": ("b.json", json.dumps(base).encode())})
    rep = r.json()
    assert "SN Base Process" in rep["bases"]
    assert {"kind": "process", "name": "PLA fast"} in rep["added"]
    names = [p["name"] for p in client.get("/api/profiles").json()["process"]]
    assert "PLA fast" in names and "SN Base Process" not in names


def test_anycubic_bundles_with_base_profiles():
    """Anycubic Slicer Next exports (.anycubic_printer / .anycubic_filament) are zips
    with printer/ process/ filament/ folders and a bundle_structure.json."""
    def bundle(files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("bundle_structure.json", json.dumps({"bundle_type": "printer config bundle"}))
            for path, data in files.items():
                z.writestr(path, json.dumps(data))
        return buf.getvalue()

    printer_bundle = bundle({
        "printer/My Kobra S1.json": {"name": "My Kobra S1", "from": "User",
                                      "inherits": "Anycubic Kobra S1 0.4 nozzle (SN)",
                                      "machine_start_gcode": "G28 ; mine"},
        "process/My ASA 0.20.json": {"name": "My ASA 0.20", "from": "User",
                                      "inherits": "0.20mm Standard @Anycubic S1 (SN)", "wall_loops": "5"},
    })
    r = client.post("/api/profiles/upload", files={"file": ("Kobra.anycubic_printer", printer_bundle)})
    rep = r.json()
    assert r.status_code == 200, rep
    # Parents aren't on the Pi yet: reported, and kept waiting.
    assert {s["name"] for s in rep["skipped"]} == {"My Kobra S1", "My ASA 0.20"}
    assert not any("bundle" in s["name"] for s in rep["skipped"])

    # Now Slicer Next's own built-in Anycubic folder, uploaded as base profiles.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Anycubic/machine/s1.json", json.dumps(
            {"type": "machine", "name": "Anycubic Kobra S1 0.4 nozzle (SN)", "instantiation": "true",
             "printable_area": ["0x0", "250x0", "250x250", "0x250"], "nozzle_diameter": ["0.4"]}))
        z.writestr("Anycubic/process/p.json", json.dumps(
            {"type": "process", "name": "0.20mm Standard @Anycubic S1 (SN)", "instantiation": "true",
             "layer_height": "0.2", "wall_loops": "2"}))
    r = client.post("/api/profiles/upload", data={"as_base": "true"},
                    files={"file": ("Anycubic.zip", buf.getvalue())})
    added = {a["name"] for a in r.json()["added"]}
    assert {"My Kobra S1", "My ASA 0.20"} <= added
    m = json.loads((TMP / "data/profiles/machine/My Kobra S1.json").read_text())
    assert m["machine_start_gcode"] == "G28 ; mine" and m["printable_area"][1] == "250x0"
    p = json.loads((TMP / "data/profiles/process/My ASA 0.20.json").read_text())
    assert p["wall_loops"] == "5" and p["layer_height"] == "0.2"

    fil = bundle({"filament/iSANMATE ASA.json": {"name": "iSANMATE ASA", "inherits": "Acme PLA",
                                                  "filament_type": ["ASA"]}})
    r = client.post("/api/profiles/upload", files={"file": ("ASA.anycubic_filament", fil)})
    assert {"kind": "filament", "name": "iSANMATE ASA"} in r.json()["added"]


def _vendor_zip():
    """A small 'built-in vendor folder': two printers, processes and filaments for each."""
    buf = io.BytesIO()
    presets = [
        {"type": "machine", "name": "VX Base", "instantiation": "false", "nozzle_diameter": ["0.4"],
         "printable_area": ["0x0", "250x0", "250x250", "0x250"]},
        {"type": "machine", "name": "VX S1 0.4 nozzle", "inherits": "VX Base", "instantiation": "true",
         "printer_model": "VX S1", "printer_notes": "PRINTER_MODEL_VX_S1"},
        {"type": "machine", "name": "VX Max 0.6 nozzle", "inherits": "VX Base", "instantiation": "true",
         "printer_model": "VX Max", "printer_notes": "PRINTER_MODEL_VX_MAX", "nozzle_diameter": ["0.6"]},
        {"type": "process", "name": "0.20 @VX S1", "instantiation": "true", "layer_height": "0.2",
         "compatible_printers": ["VX S1 0.4 nozzle"]},
        {"type": "process", "name": "0.30 @VX Max", "instantiation": "true", "layer_height": "0.3",
         "compatible_printers": ["VX Max 0.6 nozzle"]},
        {"type": "filament", "name": "VX PLA @S1", "instantiation": "true", "filament_type": ["PLA"],
         "compatible_printers_condition": "printer_notes=~/.*PRINTER_MODEL_VX_S1.*/ and nozzle_diameter[0]==0.4"},
        {"type": "filament", "name": "VX PLA @Max", "instantiation": "true", "filament_type": ["PLA"],
         "compatible_printers_condition": "printer_notes=~/.*PRINTER_MODEL_VX_MAX.*/"},
        {"type": "filament", "name": "VX Generic PETG", "instantiation": "true", "filament_type": ["PETG"]},
    ]
    with zipfile.ZipFile(buf, "w") as z:
        for p in presets:
            z.writestr(f"VX/{p['type']}/{p['name']}.json", json.dumps(p))
    return buf.getvalue()


def test_pick_printer_on_upload_and_tidy_up():
    data = _vendor_zip()
    info = client.post("/api/profiles/inspect", files={"file": ("VX.zip", data)}).json()
    assert [p["name"] for p in info["printers"]] == ["VX Max 0.6 nozzle", "VX S1 0.4 nozzle"]
    assert info["counts"] == {"machine": 3, "process": 2, "filament": 3}

    r = client.post("/api/profiles/upload", files={"file": ("VX.zip", data)},
                    data={"printers": json.dumps(["VX S1 0.4 nozzle"])}).json()
    added = {a["name"] for a in r["added"]}
    assert added == {"VX S1 0.4 nozzle", "0.20 @VX S1", "VX PLA @S1", "VX Generic PETG"}
    assert r["hidden"] == 3

    # "Import everything", then tidy up to the S1 only.
    r = client.post("/api/profiles/upload", files={"file": ("VX.zip", data)},
                    data={"replace": "true"}).json()
    assert "VX Max 0.6 nozzle" in {a["name"] for a in r["added"]}
    dry = client.post("/api/profiles/prune", json={"printers": ["VX S1 0.4 nozzle"], "dry_run": True}).json()
    assert dry["would_remove"]["process"] >= 1 and dry["would_remove"]["filament"] >= 1
    done = client.post("/api/profiles/prune", json={"printers": ["VX S1 0.4 nozzle"], "dry_run": False}).json()
    prof = client.get("/api/profiles").json()
    # The ticked printer stays, plus the user's own "My Kobra S1" from an earlier test.
    assert {m["name"] for m in prof["machine"]} == {"VX S1 0.4 nozzle", "My Kobra S1"}
    procs = {p["name"] for p in prof["process"]}
    assert "0.30 @VX Max" not in procs and "0.20 @VX S1" in procs
    fils = {p["name"] for p in prof["filament"]}
    assert "VX PLA @Max" not in fils and "VX PLA @S1" in fils and "VX Generic PETG" in fils
    assert done["removed"]["machine"] >= 1


def test_tidy_keeps_users_own_presets():
    mine = {"name": "My ASA tuned", "from": "User", "inherits": "0.30 @VX Max", "wall_loops": "5"}
    client.post("/api/profiles/upload", files={"file": ("m.json", json.dumps(mine).encode())})
    client.post("/api/profiles/prune", json={"printers": ["VX S1 0.4 nozzle"], "dry_run": False})
    procs = {p["name"] for p in client.get("/api/profiles").json()["process"]}
    assert "My ASA tuned" in procs


def test_refused_setting_is_fixed_automatically(monkeypatch):
    """
    Orca error -18 on import: the profile's test slice removes the refused
    setting (so Orca's default applies), slices again and passes.
    """
    monkeypatch.setenv("FAKE_ORCA_REJECT", "sn_only_speed")
    weird = {"name": "SN odd process", "inherits": "0.20mm Standard @Acme", "from": "User",
             "sn_only_speed": "999"}
    rep = client.post("/api/profiles/upload", files={"file": ("w.json", json.dumps(weird).encode())}).json()
    test = wait_job(rep["tests"][0]["job"])
    assert test["status"] == "done", test
    assert test["auto_fixed"] == [{"key": "sn_only_speed", "profile": "SN odd process"}]
    prof = [p for p in client.get("/api/profiles").json()["process"] if p["name"] == "SN odd process"][0]
    assert prof["reset_to_default"] == ["sn_only_speed"]
    assert prof["tested"]["ok"] is True and "reset sn_only_speed" in prof["tested"]["message"]

def test_empty_from_is_repaired_and_failed_tests_rerun():
    """Orca exit -5 ("from ... unsupported"): stored profiles get from=User."""
    from app import profiles as _pr
    path = _pr.path_for("machine", "VX S1 0.4 nozzle")
    data = json.loads(path.read_text()); data["from"] = ""; path.write_text(json.dumps(data))
    assert {"kind": "machine", "name": "VX S1 0.4 nozzle"} in _pr.repair_stored()
    assert json.loads(path.read_text())["from"] == "User"
    _pr.mark_tested("machine", "VX S1 0.4 nozzle", False, "old failure")
    r = client.post("/api/profiles/retest", json={}).json()
    job = [t for t in r["tests"] if t["name"] == "VX S1 0.4 nozzle"][0]["job"]
    assert wait_job(job)["status"] == "done"
    m = [p for p in client.get("/api/profiles").json()["machine"] if p["name"] == "VX S1 0.4 nozzle"][0]
    assert m["tested"]["ok"] is True

def test_parses_real_orca_range_error():
    """The exact text OrcaSlicer printed for a converted Slicer Next profile (Dec 25)."""
    from app import slicer
    log = ("Param values in 3mf/config error: \n"
           "retraction_distances_when_cut: 0 not in range [10, 18]\n"
           "run found error, return -18, exit...\n")
    assert slicer.rejected_settings(log) == [
        {"key": "retraction_distances_when_cut", "reason": "0 not in range [10, 18]"}]


def test_thumbnail_is_drawn_and_embedded():
    """The printer's screen picture: drawn from the toolpaths and put in the G-code like Orca does."""
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG"})
    assert r.status_code == 200, r.text
    job = wait_job(r.json()["job"])
    assert job["status"] == "done", job
    assert job["preview"] is True, job.get("thumbnail")
    g = client.get(f"/api/jobs/{job['id']}/download").text
    head = g.split("; HEADER_BLOCK_END", 1)[1][:300]
    assert "; THUMBNAIL_BLOCK_START" in head
    from app import thumbnail
    import re as _re
    sizes = _re.findall(r"; thumbnail begin (\d+x\d+) \d+", g)
    assert sizes, g[:500]
    png = client.get(f"/api/jobs/{job['id']}/preview.png")
    assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    # The embedded picture decodes and isn't empty.
    import pathlib as _p
    from PIL import Image
    import io as _io
    from app import jobs as _jobs
    data = thumbnail.extract_largest(_jobs.gcode_path(job["id"]))
    img = Image.open(_io.BytesIO(data))
    assert img.getbbox() is not None


def test_thumbnail_sizes_from_profile():
    from app import thumbnail
    assert thumbnail.sizes_from_profile({"thumbnails": "230x110/PNG"}) == [(230, 110, "PNG")]
    assert thumbnail.sizes_from_profile({"thumbnails": ["96x96/PNG", "300x300/JPG"]}) == [
        (96, 96, "PNG"), (300, 300, "JPG")]
    assert thumbnail.sizes_from_profile({}) == [(230, 110, "PNG")]
    assert thumbnail.colour_from_filament({"filament_colour": ["#1A2B3C"]}) == (26, 43, 60)


def test_browser_viewer_parses_gcode(tmp_path):
    """The phone-side viewer's parser (viewer.js), run with Node when it's installed."""
    import shutil as _sh, subprocess
    node = _sh.which("node")
    if not node:
        import pytest
        pytest.skip("node not installed")
    g = tmp_path / "t.gcode"
    g.write_text("\n".join([
        "G90", "M83", "G1 Z0.2", "G1 X10 Y10", ";TYPE:Outer wall", "G1 X20 Y10 E1",
        "G3 X10 Y10 I-5 J0 E1",           # half circle: several pieces
        "G1 Z0.6", "G1 X10 Y10",           # Z-hop travel: no new layer
        "G1 Z0.4", ";TYPE:Sparse infill", "G1 X20 Y20 E1", "G1 X10 Y20 E0",  # E0: not extruding
    ]))
    out = json.loads(subprocess.run([node, str(pathlib.Path(__file__).parent / "viewer_parse.js"), str(g)],
                                    capture_output=True, text=True, check=True).stdout)
    assert out["layers"] == 2
    assert [round(z, 2) for z in out["z"]] == [0.2, 0.4]
    assert out["types"] == ["Outer wall", "Sparse infill"]
    assert out["vertices"] > 6                       # the arc became several segments
    assert out["bbox"][3] == 20 and out["bbox"][4] >= 15


def test_temperature_overrides():
    """Nozzle/bed boxes: shown from the filament profile, applied to the job's copy only."""
    from app import profiles as _pr
    f = {"nozzle_temperature": ["240"], "nozzle_temperature_initial_layer": ["245"],
         "textured_plate_temp": ["80"], "textured_plate_temp_initial_layer": ["85"],
         "hot_plate_temp": ["70"], "hot_plate_temp_initial_layer": ["70"]}
    assert _pr.temperatures(f) == {"nozzle": 240, "bed": 80, "plate": "textured_plate_temp"}
    out = _pr.apply_temperatures(dict(f), 250, 90)
    assert out["nozzle_temperature"] == ["250"] and out["nozzle_temperature_initial_layer"] == ["255"]
    assert out["textured_plate_temp"] == ["90"] and out["textured_plate_temp_initial_layer"] == ["95"]
    assert out["hot_plate_temp"] == ["90"] and out["hot_plate_temp_initial_layer"] == ["90"]

    t = client.get("/api/temperatures", params={"machine": "VX S1 0.4 nozzle",
                                                "filament": "VX Generic PETG"}).json()
    assert t["filament"] == "VX Generic PETG"
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG",
                                        "options": {"nozzle_temp": 251, "bed_temp": 77}})
    job = wait_job(r.json()["job"])
    assert job["status"] == "done", job
    used = json.loads(pathlib.Path(last_args()[last_args().index("--load-filaments") + 1]).read_text())
    assert used["nozzle_temperature"][0] == "251"
    stored = json.loads(_pr.path_for("filament", "VX Generic PETG").read_text())
    assert stored.get("nozzle_temperature") != ["251"]          # the profile itself is unchanged
    assert "nozzle_temp" not in client.get("/api/profiles/options/0.20 @VX S1").json()


def test_page_links_are_stamped_so_phones_load_new_code():
    html = client.get("/").text
    assert "/static/app.js?v=" in html and "/static/viewer.js?v=" in html
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert 'id="t_nozzle"' in client.get("/static/app.js").text


def test_print_profiles_follow_the_printers_nozzle():
    from app import compat
    s1_04 = {"printer_model": "Anycubic Kobra S1", "nozzle_diameter": ["0.4"]}
    s1_025 = {"printer_model": "Anycubic Kobra S1", "nozzle_diameter": ["0.25"]}
    lst = {"compatible_printers": ["Anycubic Kobra S1 0.4 nozzle"]}
    # The original printer, and a copy made in the slicer (no parents recorded).
    assert compat.fits_printer("0.20mm Standard @Anycubic Kobra S1 0.4 nozzle", lst,
                               "Anycubic Kobra S1 0.4 nozzle", s1_04)
    assert compat.fits_printer("0.20mm Standard @Anycubic Kobra S1 0.4 nozzle", lst,
                               "Anycubic Kobra S1 0.4 nozzle - Copy", s1_04)
    # A 0.25 nozzle print profile never shows for a 0.4 printer, even without compat info.
    assert not compat.fits_printer("0.08mm Standard @Anycubic Kobra S1 0.25 nozzle", {},
                                   "Anycubic Kobra S1 0.4 nozzle - Copy", s1_04)
    assert compat.fits_printer("0.08mm Standard @Anycubic Kobra S1 0.25 nozzle", {},
                               "Anycubic Kobra S1 0.25 nozzle", s1_025)
    # "Kobra S1 Max" isn't a "Kobra S1".
    assert not compat.is_printer("Anycubic Kobra S1 Max 0.4 nozzle", "x", s1_04)
    # Generic profiles show everywhere.
    assert compat.fits_printer("My PLA", {}, "Anycubic Kobra S1 0.4 nozzle", s1_04)
    rows = client.get("/api/profiles").json()["process"]
    assert all("machines" in r for r in rows)


def test_spool_uses_the_filament_profile_for_the_printers_nozzle(monkeypatch):
    """Dec 25: a PETG spool got the 0.25 nozzle PETG profile on a 0.4 printer (3x the time)."""
    from app import addons, profiles as _pr
    path = _pr.path_for("machine", "VX S1 0.4 nozzle")
    data = json.loads(path.read_text()); data["nozzle_diameter"] = ["0.4"]; path.write_text(json.dumps(data))
    for n in ("0.25", "0.4"):
        fil = {"name": f"Acme PETG @VX S1 {n} nozzle", "inherits": "Acme PLA", "filament_type": ["PETG"]}
        client.post("/api/profiles/upload", files={"file": (f"{n}.json", json.dumps(fil).encode())})
    spool = {"id": 13, "name": "Red", "vendor": "Acme", "material": "PETG", "color": "FF0000",
             "left_g": 500, "location": "", "density": 1.27, "orca_profile": None,
             "cost_per_g": None, "ace_slot": None}
    monkeypatch.setattr(addons, "get_spool", lambda sid: spool if sid == 13 else None)
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle",
                                        "process": "0.20 @VX S1", "spool_id": 13})
    assert r.status_code == 200, r.text
    assert wait_job(r.json()["job"])["filament"] == "Acme PETG @VX S1 0.4 nozzle"
    t = client.get("/api/temperatures", params={"machine": "VX S1 0.4 nozzle", "spool": 13}).json()
    assert t["filament"] == "Acme PETG @VX S1 0.4 nozzle"


def test_bed_plate_is_always_set_and_remembered_per_printer():
    """Dec 25: a converted Kobra S1 profile named no plate, so Orca used the Cool Plate (35 C bed)."""
    from app import profiles as _pr
    path = _pr.path_for("filament", "VX Generic PETG")
    f = json.loads(path.read_text())
    f.update(textured_plate_temp=["75"], hot_plate_temp=["70"], cool_plate_temp=["35"])
    path.write_text(json.dumps(f))
    base = {"machine": "VX S1 0.4 nozzle", "filament": "VX Generic PETG"}
    assert client.get("/api/temperatures", params=base).json()["bed_type"] == "Textured PEI Plate"

    def slice_with(opts):
        up = upload_cube()
        r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                            "process": "0.20 @VX S1", "options": opts, **base})
        job = wait_job(r.json()["job"])
        assert job["status"] == "done", job
        machine_file = last_args()[last_args().index("--load-settings") + 1].split(";")[0]
        return job, json.loads(pathlib.Path(machine_file).read_text())

    job, m = slice_with({})
    assert job["plate"] == "Textured PEI Plate" and m["default_bed_type"] == "Textured PEI Plate"
    args = last_args()
    assert args[args.index("--curr-bed-type") + 1] == "Textured PEI Plate"   # what Orca 2.5.4 reads
    job, m = slice_with({"bed_type": "High Temp Plate"})
    assert m["default_bed_type"] == "High Temp Plate"
    t = client.get("/api/temperatures", params=base).json()     # remembered for this printer
    assert t["bed_type"] == "High Temp Plate" and t["bed"] == 70
    assert client.get("/api/temperatures", params={**base, "plate": "Cool Plate"}).json()["bed"] == 35


def test_level_first_switches_rinkhals_setting_before_printing(monkeypatch):
    """Send and print with leveling: the Rinkhals setting is set over SSH first, then the upload."""
    import paramiko
    from app import addons, config as _cfg
    calls = []

    class FakeSSH:
        def set_missing_host_key_policy(self, p): pass
        def connect(self, host, **kw): calls.append(("connect", host, kw["username"], kw["password"]))
        def exec_command(self, cmd, timeout=None):
            calls.append(("cmd", cmd))
            value = cmd.split("mqtt_print_auto_leveling ")[1].split()[0]
            return None, io.BytesIO(value.encode() + b"\n"), io.BytesIO(b"")
        def close(self): pass

    monkeypatch.setattr(paramiko, "SSHClient", FakeSSH)
    monkeypatch.setattr(addons.requests, "post", lambda *a, **k: (calls.append(("upload", k["data"]["print"])),
                                                                 type("R", (), {"ok": True, "json": lambda s: {}})())[1])
    monkeypatch.setattr(_cfg, "get", lambda k: {"moonraker_url": "http://192.168.2.50:7125",
                                                "kobra_s1": "1"}.get(k, ""))
    g = TMP / "lvl.gcode"; g.write_text("G1 X1\n")
    addons.send_to_printer(g, start=True, level=True)
    assert calls[0] == ("connect", "192.168.2.50", "root", "rockchip")
    assert "set_app_property 40-moonraker mqtt_print_auto_leveling True" in calls[1][1]
    assert calls[2] == ("upload", "true")

    # If the setting can't be switched, nothing is sent.
    calls.clear()
    monkeypatch.setattr(FakeSSH, "exec_command", lambda self, cmd, timeout=None:
                        (None, io.BytesIO(b"sh: tools.sh: not found\n"), io.BytesIO(b"")))
    with pytest.raises(ValueError):
        addons.send_to_printer(g, start=True, level=False)
    assert not [c for c in calls if c[0] == "upload"]


def test_ssh_password_is_never_sent_back():
    client.post("/api/settings", json={"printer_ssh_password_new": "hunter2"})
    s = client.get("/api/settings").json()["settings"]
    assert s["printer_ssh_password"] == "set"
    client.post("/api/settings", json={"printer_ssh_password_new": " "})
    assert client.get("/api/settings").json()["settings"]["printer_ssh_password"] == ""


def test_ace_lan_handshake_decrypts_broker_credentials(monkeypatch):
    """PROTOCOL.md section 3: AES-128-CBC with the second half of the token, IV from data.token."""
    import base64 as _b64
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from app import ace
    token = "0123456789abcdeffedcba9876543210"
    creds = {"broker": "mqtts://10.0.0.9:9883", "username": "u", "password": "p", "deviceId": "dev1"}
    iv = b"ivsource".ljust(16, b"\0")
    pad = padding.PKCS7(128).padder()
    raw = pad.update(json.dumps(creds).encode()) + pad.finalize()
    enc = Cipher(algorithms.AES(token[16:].encode()), modes.CBC(iv)).encryptor()
    info = _b64.b64encode(enc.update(raw) + enc.finalize()).decode()

    class R:
        def __init__(self, text): self.text = text
        def json(self): return json.loads(self.text)
    monkeypatch.setattr(ace.requests, "get", lambda url, timeout: R(json.dumps(
        {"ctrlType": "lan", "token": token, "ctrlInfoUrl": "http://10.0.0.9:18910/ctrl", "modelId": "20025"})))
    monkeypatch.setattr(ace.requests, "post", lambda url, timeout: R(json.dumps(
        {"code": 200, "data": {"info": info, "token": "ivsource"}})))
    out = ace.handshake("10.0.0.9")
    assert out == {"host": "10.0.0.9", "port": 9883, "tls": True, "username": "u", "password": "p",
                   "device_id": "dev1", "model_id": "20025"}
    monkeypatch.setattr(ace.requests, "get", lambda url, timeout: R(json.dumps(
        {"ctrlType": "cloud", "token": token, "ctrlInfoUrl": "x", "modelId": "20025"})))
    with pytest.raises(ace.AceError, match="LAN Mode is off"):
        ace.handshake("10.0.0.9")


def test_ace_drying_commands_and_limits(monkeypatch):
    from app import ace
    sent = []
    monkeypatch.setattr(ace, "_creds", {"x": 1})
    monkeypatch.setattr(ace, "_exchange", lambda c, kind, action, data: (sent.append((kind, action, data)),
        {"type": kind, "code": 200, "data": {"multi_color_box": [{"id": 0, "model_id": 40002, "temp": 24,
         "drying_status": {"status": 0}, "slots": [{"type": "PETG"}]}]}})[1])
    st = ace.status()
    assert st["boxes"][0]["max_temp"] == 65 and st["boxes"][0]["materials"] == ["PETG"]
    r = ace.start_drying(0, 80, 240, model_id=40002)          # ACE Pro 2: capped at 65
    assert r["temp"] == 65
    assert sent[-1][:2] == ("multiColorBox", "setDry")
    assert sent[-1][2]["multi_color_box"][0]["drying_status"] == {"status": 1, "target_temp": 65,
                                                                  "duration": 240, "remain_time": None}
    assert ace.start_drying(0, 65, 240, model_id=40001)["temp"] == 55   # ACE Pro: capped at 55
    ace.stop_drying(0)
    assert sent[-1][2]["multi_color_box"][0]["drying_status"]["status"] == 0
    # The printer's own refusal comes back as an error.
    monkeypatch.setattr(ace, "_exchange", lambda *a: {"type": "multiColorBox", "code": 11505})
    with pytest.raises(ace.AceError, match="11505"):
        ace.start_drying(0, 55, 60)


def test_send_and_print_can_dry_for_the_prints_length(monkeypatch):
    from app import ace, addons
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG"})
    job = wait_job(r.json()["job"])                       # fake slicer: 1h 2m 3s
    monkeypatch.setattr(addons, "send_to_printer", lambda *a, **k: {})
    monkeypatch.setattr(ace, "status", lambda: {"boxes": [{"id": 0, "model_id": 40002}], "presets": ace.PRESETS})
    started = {}
    monkeypatch.setattr(ace, "start_drying", lambda box, temp, minutes, model_id=None:
                        started.update(box=box, temp=temp, minutes=minutes) or {"box": box, "temp": temp, "minutes": minutes})
    out = client.post(f"/api/jobs/{job['id']}/send", json={"start": True, "dry": True}).json()
    assert started == {"box": 0, "temp": 65, "minutes": 90}   # PETG preset, 1h02 rounded up to 1h30
    assert out["dry"]["material"] == "PETG"
    # A dryer problem doesn't turn a started print into an error.
    def boom(): raise ace.AceError("LAN Mode is off")
    monkeypatch.setattr(ace, "status", boom)
    out = client.post(f"/api/jobs/{job['id']}/send", json={"start": True, "dry": True}).json()
    assert out["ok"] is True and "LAN Mode" in out["dry_error"]


def test_send_and_print_with_ace_slot_uses_lan_mode(monkeypatch):
    """The printer downloads the file from the Pi and prints it from the chosen ACE slot."""
    from app import ace, addons, config as _cfg, main
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG"})
    job = wait_job(r.json()["job"])
    real_get = _cfg.get
    monkeypatch.setattr(_cfg, "get", lambda k: "http://192.168.2.50:7125" if k == "moonraker_url" else real_get(k))
    monkeypatch.setattr(main, "_pi_address", lambda host: "192.168.2.10")
    monkeypatch.setattr(addons, "send_to_printer", lambda *a, **k: pytest.fail("used Moonraker"))
    sent = {}
    def fake_request(kind, action, data):
        sent.update(kind=kind, action=action, data=data)
        # The printer fetches the file from the link it was given.
        path = data["url"].split("192.168.2.10:8090", 1)[1]
        got = client.get(path)
        sent["fetched"] = got.status_code, len(got.content)
        return {"type": "print", "state": "downloading", "code": 200}
    monkeypatch.setattr(ace, "_request", fake_request)
    out = client.post(f"/api/jobs/{job['id']}/send", json={
        "start": True, "level": True, "slot": {"index": 2, "type": "PETG", "color": "FF0000"}}).json()
    assert out["ok"] and out["lan"]
    d = sent["data"]
    assert (sent["kind"], sent["action"]) == ("print", "start")
    assert d["task_settings"]["auto_leveling"] == 1 and d["filetype"] == 0
    assert d["ams_settings"]["ams_box_mapping"][0] == {"paint_index": 0, "ams_index": 2, "paint_color": [255, 0, 0],
                                                       "ams_color": [255, 0, 0], "material_type": "PETG"}
    assert sent["fetched"] == (200, d["filesize"])
    assert client.get(d["url"].split("192.168.2.10:8090", 1)[1] + "x").status_code == 404


def test_fuzzy_skin_and_first_layer_fields(monkeypatch):
    """Both switch positions, real slices through the (fake) slicer, and no clash with Advanced."""
    def slice_with(opts):
        up = upload_cube()
        r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                            "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                            "filament": "VX Generic PETG", "options": opts})
        assert wait_job(r.json()["job"])["status"] == "done"
        return last_args()

    def val(args, flag):
        assert args.count(flag) == 1, (flag, args)
        return args[args.index(flag) + 1]

    on = slice_with({"fuzzy_skin": True, "fuzzy_thickness": 0.3, "fuzzy_point_distance": 0.8,
                     "first_layer_height": 0.3,
                     # left over in Advanced: the fields win, and nothing is sent twice
                     "free_form": {"fuzzy_skin": "all", "initial_layer_print_height": "0.2",
                                   "initial_layer_speed": "30"}})
    assert val(on, "--fuzzy-skin") == "external"
    assert val(on, "--fuzzy-skin-thickness") == "0.3"
    assert val(on, "--fuzzy-skin-point-distance") == "0.8"
    assert val(on, "--initial-layer-print-height") == "0.3"
    assert val(on, "--initial-layer-speed") == "30"          # other Advanced settings still go through
    off = slice_with({"fuzzy_skin": False, "first_layer_height": 0.3})
    assert val(off, "--fuzzy-skin") == "none"
    assert "--fuzzy-skin-thickness" not in off


def test_flow_calibration_reaches_the_printer(monkeypatch):
    from app import ace, addons, config as _cfg, main
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG"})
    job = wait_job(r.json()["job"])
    real_get = _cfg.get
    monkeypatch.setattr(_cfg, "get", lambda k: "http://192.168.2.50:7125" if k == "moonraker_url" else real_get(k))
    monkeypatch.setattr(main, "_pi_address", lambda host: "192.168.2.10")
    sent = {}
    monkeypatch.setattr(ace, "_request", lambda kind, action, data: sent.update(data=data) or
                        {"type": "print", "state": "downloading", "code": 200})
    client.post(f"/api/jobs/{job['id']}/send", json={"start": True, "flow": True, "level": False,
                                                    "slot": {"index": 0, "type": "PETG", "color": "FFFFFF"}})
    assert sent["data"]["task_settings"]["flow_calibration"] == 1
    assert "auto_leveling" not in sent["data"]["task_settings"]
    # Without a slot (Moonraker path), the Rinkhals setting is switched instead.
    props = []
    monkeypatch.setattr(addons, "set_print_option", lambda prop, on: props.append((prop, on)))
    monkeypatch.setattr(addons.requests, "post", lambda *a, **k: type("R", (), {"ok": True, "json": lambda s: {}})())
    client.post(f"/api/jobs/{job['id']}/send", json={"start": True, "flow": True, "level": True})
    assert props == [("mqtt_print_auto_leveling", True), ("mqtt_print_flow_calibration", True)]


def test_custom_settings_can_be_switched_off_and_deleted():
    """Ticked rows reach the slicer, unticked ones are only kept, and rows save without slicing."""
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG",
                                        "options": {"free_form": {"initial_layer_speed": "30"},
                                                    "free_form_off": {"seam_position": "rear"}}})
    assert wait_job(r.json()["job"])["status"] == "done"
    args = last_args()
    assert "--initial-layer-speed" in args and "--seam-position" not in args
    kept = client.get("/api/profiles/options/0.20 @VX S1").json()
    assert kept["free_form"] == {"initial_layer_speed": "30"}
    assert kept["free_form_off"] == {"seam_position": "rear"}
    # Untick one and delete the other, straight from the page (no slice needed).
    saved = client.post("/api/profiles/options/0.20 @VX S1",
                        json={"free_form": {}, "free_form_off": {"initial_layer_speed": "30"}}).json()
    assert "free_form" not in saved and saved["free_form_off"] == {"initial_layer_speed": "30"}
    # Blocked names are still refused.
    saved = client.post("/api/profiles/options/0.20 @VX S1",
                        json={"free_form": {"machine_start_gcode": "M112"}}).json()
    assert "free_form" not in saved


def test_presets_save_load_and_delete():
    """A preset keeps the profiles, copies and every option, custom settings on and off included."""
    body = {"name": "Boat parts", "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
            "filament": "VX Generic PETG", "spool": None, "copies": 3,
            "options": {"fuzzy_skin": True, "fuzzy_thickness": 0.3, "fuzzy_point_distance": 0.8,
                        "first_layer_height": 0.3, "bed_type": "Textured PEI Plate", "bed_temp": 75,
                        "free_form": {"initial_layer_speed": "30"},
                        "free_form_off": {"seam_position": "rear"}}}
    r = client.post("/api/presets", json=body)
    assert r.status_code == 200
    got = {p["name"]: p for p in client.get("/api/presets").json()}["Boat parts"]
    assert got["copies"] == 3 and got["process"] == "0.20 @VX S1"
    assert got["options"]["free_form_off"] == {"seam_position": "rear"}
    assert got["options"]["fuzzy_point_distance"] == 0.8 and got["options"]["bed_temp"] == 75
    # Saving again under the same name replaces it.
    client.post("/api/presets", json=dict(body, copies=1))
    assert [p["copies"] for p in client.get("/api/presets").json() if p["name"] == "Boat parts"] == [1]
    # Blocked custom settings never get into a preset.
    bad = dict(body, name="Bad", options={"free_form": {"machine_start_gcode": "M112"}})
    assert "free_form" not in client.post("/api/presets", json=bad).json()["options"]
    assert client.post("/api/presets", json=dict(body, name=" ")).status_code == 400
    assert client.delete("/api/presets/Boat parts").status_code == 200
    assert client.delete("/api/presets/Boat parts").status_code == 404
    client.delete("/api/presets/Bad")



def test_kobra_s1_switch_off(monkeypatch):
    """With Kobra S1 compatibility off: a plain Moonraker send, no ACE, no SSH, no LAN Mode."""
    from app import addons, ace, config as cfg
    sent, ssh = {}, []
    monkeypatch.setattr(addons, "set_print_option", lambda *a, **k: ssh.append(a))
    monkeypatch.setattr(ace, "start_print", lambda *a, **k: (_ for _ in ()).throw(AssertionError("LAN used")))

    class R:
        ok, status_code = True, 201
        def json(self): return {"result": "ok"}
    def fake_post(url, files=None, data=None, headers=None, timeout=None):
        sent.update(url=url, data=data, headers=headers)
        return R()
    monkeypatch.setattr(addons.requests, "post", fake_post)
    try:
        client.post("/api/settings", json={"moonraker_url": "http://printer.test:7125",
                                           "moonraker_api_key_new": "abc123", "kobra_s1": False})
        s = client.get("/api/settings").json()
        assert s["settings"]["kobra_s1"] is False and s["settings"]["moonraker_api_key"] == "set"
        assert client.get("/api/ace").status_code == 404
        up = upload_cube()
        r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 1,
                                            "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                            "filament": "VX Generic PETG"})
        job = wait_job(r.json()["job"])
        r = client.post(f"/api/jobs/{job['id']}/send",
                        json={"start": True, "level": True, "flow": True, "dry": True, "slot": {"index": 1}})
        assert r.status_code == 200, r.text
        assert "dry" not in r.json() and "lan" not in r.json()
        assert sent["data"]["print"] == "true" and sent["headers"] == {"X-Api-Key": "abc123"}
        assert not ssh
    finally:
        client.post("/api/settings", json={"moonraker_url": "", "moonraker_api_key_new": "", "kobra_s1": True})
        cfg.save({"kobra_s1": "1"})


def test_new_install_starts_with_kobra_s1_off(tmp_path, monkeypatch):
    """Existing installs (with printers) keep the Kobra S1 parts on; new ones start off."""
    from app import config as cfg
    monkeypatch.delenv("KOBRA_S1", raising=False)
    monkeypatch.setattr(cfg, "SETTINGS_FILE", tmp_path / "settings.json")
    cfg.init_kobra_s1(existing_install=False)
    assert cfg.kobra_s1() is False
    (tmp_path / "settings.json").unlink()
    cfg.init_kobra_s1(existing_install=True)
    assert cfg.kobra_s1() is True
    cfg.init_kobra_s1(existing_install=False)      # decided once, never changed again
    assert cfg.kobra_s1() is True


def _signed_volume(tris):
    """Positive when the triangles face outwards (right-hand rule)."""
    v = 0.0
    for a, b, c in tris:
        v += (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
              + a[2] * (b[0] * c[1] - b[1] * c[0])) / 6
    return v


def _lopsided_stl(path):
    """An L: a 20x10x5 bar with a 5x5x15 post at its +X, +Y corner. Lopsided on every axis."""
    from app import mirror
    def box(x0, y0, z0, x1, y1, z1):
        p = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
             (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
        f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
        return [(p[a], p[b], p[c]) for a, b, c in f]
    tris = box(0, 0, 0, 20, 10, 5) + box(15, 5, 5, 20, 10, 20)
    mirror._write_stl(path, tris)
    return tris


def test_mirror_flips_the_part_and_keeps_it_outside_out(tmp_path):
    from app import mirror
    src = tmp_path / "l.stl"
    tris = _lopsided_stl(src)
    assert _signed_volume(tris) > 0
    for axis, i in (("x", 0), ("y", 1), ("z", 2)):
        orig, mirr = mirror.prepare(src, tmp_path / axis, axis)
        a, b = mirror._read_stl(orig), mirror._read_stl(mirr)
        assert _signed_volume(b) > 0                      # not inside out
        assert abs(_signed_volume(a) - _signed_volume(b)) < 1e-3
        assert min(v[2] for t in b for v in t) == 0       # sits on the bed, even upside down
        # The post's centre moves to the other side along the mirror axis only.
        post = lambda m: [sum(v[k] for t in m for v in t if v[2] > 5) for k in range(3)]
        pa, pb = post(a), post(b)
        if axis != "z":
            assert pa[i] > 0 > pb[i] and abs(pa[1 - i] - pb[1 - i]) < 1e-6
    # Rotation is applied before mirroring: 90 degrees turns +X into +Y.
    orig, _ = mirror.prepare(src, tmp_path / "r", "x", rotate_z=90)
    xs = [v[0] for t in mirror._read_stl(orig) for v in t]
    assert max(xs) <= 1e-4 and min(xs) >= -10 - 1e-4
    assert mirror.split(2) == (1, 1) and mirror.split(16) == (8, 8) and mirror.split(3) == (2, 1)


def test_mirrored_copies_load_both_files():
    up = upload_cube()
    r = client.post("/api/slice", json={"upload_id": up["upload_id"], "copies": 2,
                                        "machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1",
                                        "filament": "VX Generic PETG",
                                        "options": {"mirror": True, "mirror_axis": "y", "rotate_z": 30}})
    job = wait_job(r.json()["job"])
    assert job["status"] == "done", job
    args = last_args()
    assert sum(a.endswith("original.stl") for a in args) == 2
    assert sum(a.endswith("mirrored.stl") for a in args) == 1
    assert "--rotate" not in args                          # baked into the files
    assert job["parts"] == 3 and job["mirror"] == {"axis": "y", "as_is": 2, "mirrored": 1}
    kept = client.get("/api/profiles/options/0.20 @VX S1").json()
    assert "mirror" not in kept                            # per model, not remembered


PLATE_ON = {"machine": "VX S1 0.4 nozzle", "process": "0.20 @VX S1", "filament": "VX Generic PETG"}


def _plate(parts, name="Plate 11: hull_3, lid_1", plan=None, data=None):
    data = data or (ROOT / "app/static/testcube.stl").read_bytes()
    plan = {"name": name, "parts": [{"as_is": a, "mirrored": m} for _, a, m in parts]} if plan is None else plan
    return client.post("/api/plate", data={"plan": json.dumps(plan)}, files=[("files", (n, data)) for n, _, _ in parts])


def test_a_plate_of_several_parts(tmp_path, monkeypatch):
    """Another program sends the STLs of one plate; the page opens them, and each is loaded as often as it's wanted."""
    from app import jobs, mirror
    _lopsided_stl(tmp_path / "l.stl")
    r = _plate([("hull_3.stl", 1, 0), ("rail post.STL", 1, 2), ("spare.stl", 0, 0)], data=(tmp_path / "l.stl").read_bytes())
    assert r.status_code == 200, r.text
    up = r.json()
    assert up["name"] == "Plate 11: hull_3, lid_1" and up["parts"][1] == {"name": "rail post", "as_is": 1, "mirrored": 2}
    assert client.get(f"/api/upload/{up['upload_id']}").json() == up
    body = {"upload_id": up["upload_id"], "copies": 2, **PLATE_ON, "options": {"mirror": True}}
    job = wait_job(client.post("/api/slice", json=body).json()["job"])
    assert job["status"] == "done", job
    files = [pathlib.Path(a) for a in last_args() if a.endswith(".stl")]
    assert [f.name for f in files] == ["hull_3.stl"] * 2 + ["rail post.stl"] * 6          # the G-code calls parts by these names
    assert [f.parent.name == "mirrored" for f in files] == [False] * 4 + [True] * 4
    center = lambda f: sum(v[0] for t in mirror._read_stl(f) for v in t if v[2] > 5)
    assert center(files[2]) > 0 > center(files[-1])
    assert job["parts"] == 8 and "mirror" not in job["options"] and job["output_name"].startswith("Plate-11-hull-3-lid-1_")
    assert "--repetitions" not in last_args()
    # the page changes the counts
    job = wait_job(client.post("/api/slice", json={**body, "copies": 1, "parts": [{"as_is": 0, "mirrored": 1}, {"as_is": 1, "mirrored": 0}, {}]}).json()["job"])
    files = [pathlib.Path(a) for a in last_args() if a.endswith(".stl")]
    assert [(f.name, f.parent.name == "mirrored") for f in files] == [("hull_3.stl", True), ("rail post.stl", False)]
    r = client.post("/api/slice", json={**body, "parts": [{}, {}, {}]})
    assert r.status_code == 400 and "at least one" in r.json()["detail"]
    # "slice it again" after a refused setting brings the whole plate along
    jobs._update(job["id"], rejected=[{"key": "wall_loops"}])
    monkeypatch.setattr(jobs, "_drop_settings", lambda job, bad: [{"key": bad[0], "profile": "x"}])
    again = wait_job(jobs.fix_and_retry(job["id"])["job"])
    assert again["status"] == "done" and [p["name"] for p in again["plate_parts"]] == ["hull_3", "rail post"]


def test_a_plate_that_is_laid_out_already(tmp_path, monkeypatch):
    """MonsterMate packs the parts itself. Nothing may be moved here, each part has its own settings, and its name stays."""
    from app import config, jobs, layout, mirror, profiles
    _lopsided_stl(tmp_path / "l.stl")
    plan = {"name": "Batch plate 1", "parts": [{"at": [{"x": 10, "y": 20, "spin": 90}, {"x": 100, "y": 20}], "settings": {"walls": 6, "infill_pct": 50, "supports": False}},
                                               {"at": [{"x": 0, "y": 150, "spin": 0}, {"x": 60, "y": 150, "mirror": True}]}]}
    up = _plate([("hull_1.stl", 0, 0), ("rail post.stl", 0, 0)], plan=plan, data=(tmp_path / "l.stl").read_bytes()).json()
    assert [(p["as_is"], p["mirrored"]) for p in up["parts"]] == [(2, 0), (1, 1)]
    asked = []
    monkeypatch.setattr(profiles, "remember_options", lambda *a: asked.append(a))
    body = {"upload_id": up["upload_id"], "copies": 3, **PLATE_ON, "remember": False, "options": {"auto_orient": True, "rotate_z": 45, "layer_height": 0.2}}
    job = wait_job(client.post("/api/slice", json=body).json()["job"])
    assert job["status"] == "done" and job["parts"] == 4 and job["copies"] == 1 and job["options"] == {"layer_height": 0.2} and not asked, job
    args = last_args()
    assert "--arrange" not in args and "--orient" not in args and "--rotate" not in args and "--layer-height" in args
    objects = json.loads(pathlib.Path(args[args.index("--load-assemble-list") + 1]).read_text())["plates"][0]["objects"]
    assert [(pathlib.Path(o["path"]).name, o["pos_x"], o["pos_y"], o["print_params"]) for o in objects] == [
        ("hull_1.stl", [10], [20], {"wall_loops": "6", "sparse_infill_density": "50%", "enable_support": "0"}),
        ("hull_1.stl", [100], [20], {"wall_loops": "6", "sparse_infill_density": "50%", "enable_support": "0"}), ("rail post.stl", [0], [150], {}), ("rail post.stl", [60], [150], {})]
    right = lambda f: sum(v[0] for t in mirror._read_stl(pathlib.Path(f)) for v in t if v[2] > 5)
    wide = max(v[0] for t in mirror._read_stl(pathlib.Path(objects[2]["path"])) for v in t)
    n = sum(v[2] > 5 for t in mirror._read_stl(pathlib.Path(objects[2]["path"])) for v in t)
    assert abs(right(objects[2]["path"]) + right(objects[3]["path"]) - n * wide) < .01 and right(objects[2]["path"]) != right(objects[3]["path"])
    was, turned, flat = (sorted({v for t in mirror._read_stl(pathlib.Path(f)) for v in t}) for f in (tmp_path / "l.stl", objects[0]["path"], objects[1]["path"]))
    size = lambda pts: [round(max(p[i] for p in pts) - min(p[i] for p in pts), 3) for i in range(3)]
    assert size(turned) == [size(was)[1], size(was)[0], size(was)[2]] and size(flat) == size(was)               # a quarter turn, lying as before
    assert all(abs(min(p[i] for p in pts)) < 1e-4 for pts in (turned, flat) for i in range(3))
    text = jobs.gcode_path(job["id"]).read_text()
    assert "; printing object hull_1.stl id:0 copy 0" in text and "NAME=rail_post.stl_id_2_copy_0" in text       # as if they came from files
    monkeypatch.setenv("FAKE_ORCA_LOSE", "1")
    job = wait_job(client.post("/api/slice", json=body).json()["job"])
    assert job["status"] == "failed" and "3 of the 4 parts" in job["error"]
    for bad in ({"at": [{"x": -5, "y": 1}]}, {"at": [{"y": 1}]}, {"at": "here"}, {"at": [{"x": "nan", "y": 1}]}):
        assert _plate([("a.stl", 1, 0)], plan={"parts": [bad]}).status_code == 400
    assert _plate([("a.stl", 1, 0), ("b.stl", 1, 0)], plan={"parts": [plan["parts"][1], {"as_is": 1}]}).status_code == 400
    # the parts say what they want to be made of
    r = client.post("/api/slice", json={**body, "material": "TPU"})
    assert r.status_code == 400 and "want TPU" in r.json()["detail"]
    # a bed that begins in its middle, one that is round, one with a corner nothing may touch
    assert layout.bed({"printable_area": ["0x0", "250x0", "250x250", "0x250"], "printable_height": "260"}) == {"bed": [250, 250, 260], "bed_low": [0, 0]}
    b = layout.bed({"printable_area": ["100x0", "0x100", "-100x0", "0x-100"], "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"]})
    assert b["bed"][:2] == [200, 200] and b["bed_low"] == [-100, -100] and len(b["bed_shape"]) == 4 and len(b["bed_exclude"]) == 1
    assert layout.bed({}) == {} and "bed" in client.get("/api/profiles").json()["machine"][0]


def test_bad_plates_are_refused():
    from app import config
    before = len(list(config.UPLOADS_DIR.iterdir()))
    for r, words in ((_plate([("a.3mf", 1, 0)]), "isn't an STL"), (_plate([("a.stl", 1, 0)], data=b"hello" * 50), "isn't an STL"),
                     (_plate([("a.stl", 1, 0)], plan={"parts": []}), "own entry"), (_plate([("a.stl", 1, 0)], plan=[]), "can't be read"),
                     (_plate([("a.stl", "x", 0)]), "a number")):
        assert r.status_code == 400 and words in r.json()["detail"], r.text
    up = _plate([("../../evil<b>.stl", 1, 0)]).json()                    # a path in the name goes nowhere
    assert up["parts"][0]["name"] == "evil_b_"
    assert len(list(config.UPLOADS_DIR.iterdir())) == before + 1


def test_the_link_to_monstermate():
    """MonsterMate says its port with its requests; the page then links to it. Settings win."""
    said = lambda: client.get("/api/features").json()["monstermate"]
    assert said() == ""
    for bad in ("0", "99999", "80 evil.example", "//evil", ""):
        client.get("/api/jobs", headers={"X-MonsterMate-Port": bad})
    client.get("/api/health", headers={"X-MonsterMate-Port": "9000"})        # open to anyone, so it teaches nothing
    client.get("/api/nothing", headers={"X-MonsterMate-Port": "9000"})
    assert said() == ""
    client.get("/api/jobs", headers={"X-MonsterMate-Port": "8095"})
    assert said() == "8095" and client.get("/api/settings").json()["settings"]["monstermate_url"] == ""
    assert client.post("/api/settings", json={"monstermate_url": "javascript:alert(1)"}).status_code == 400
    client.post("/api/settings", json={"monstermate_url": "http://10.0.0.5:8095/"})
    assert said() == "http://10.0.0.5:8095"
    client.post("/api/settings", json={"monstermate_url": "", "app_password_new": "secret"})
    try:
        other = TestClient(app)                                              # not logged in
        assert other.get("/api/jobs", headers={"X-MonsterMate-Port": "9000"}).status_code == 401
        other.post("/login", data={"password": "wrong"}, headers={"X-MonsterMate-Port": "9000"})
    finally:
        client.post("/login", data={"password": "secret"})
        client.post("/api/settings", json={"app_password_new": ""})
    assert said() == "8095"

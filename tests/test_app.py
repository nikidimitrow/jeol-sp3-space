# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""The Gradio page: handlers, a real server process, and the files around it."""
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import app
import convert as cv
import httpx
import pytest
import vendor_exporter
import yaml
from conftest import ROOT, zip_folder

SECRET = "SecretSampleName"


def files_in(folder):
    return [p for p in Path(folder).rglob("*") if p.is_file()]


# ---------------------------------------------------------------- handlers
def test_example_then_convert():
    upload, expect = app.on_example()
    outcome, message, archive, checks, report, preview, scan, *cleared = app.on_convert(upload, expect)
    assert "Exit code 0" in outcome and "<b>83</b>PASS" in outcome and "<b>0</b>FAIL" in outcome
    assert message["visible"] is False and report["visible"] and checks["visible"] and archive["visible"]
    assert preview["visible"] and "data:image/jpeg;base64," in preview["value"] and "<svg " in preview["value"]
    assert scan["visible"] and "Missed-element" in scan["value"]
    assert cleared == [None, None]
    assert files_in(app.CACHE) == [Path(archive["value"])]      # both uploads are deleted
    Path(archive["value"]).unlink()


def test_not_validated_and_not_decoded_are_said_clearly(session):
    damaged = session / "SampleA" / "ViewA" / "S1.SP3"
    good = damaged.read_bytes()
    damaged.write_bytes(good[:-1])
    outcome, message, _, _, _, preview, scan, *_ = app.on_convert(zip_folder(session, app.new_folder() / "u.zip"), None)
    assert "Exit code 2: COULD NOT BE DECODED" in outcome and "at offset 0x" in message["value"]
    assert preview["visible"] is False and scan["visible"] is False
    damaged.write_bytes(good)

    expect = app.new_folder() / "e.json"
    wrong = json.loads((cv.EXPORTER_DIR / "examples" / "expectations.example.json").read_text(encoding="utf-8"))
    wrong["acquisition"]["mag"] = 501
    expect.write_text(json.dumps(wrong))
    outcome, _, archive, checks, _, preview, scan, *_ = app.on_convert(
        zip_folder(session, app.new_folder() / "u.zip"), expect
    )
    assert "Exit code 1: NOT VALIDATED" in outcome and "<b>1</b>FAIL" in outcome
    assert checks["value"][0][0] == "FAIL" and "NOT-VALIDATED" in archive["value"]
    assert preview["visible"] and scan["visible"]

    expect = app.new_folder() / "e.json"
    expect.write_text("{}")
    outcome, *_ = app.on_convert(zip_folder(session, app.new_folder() / "u.zip"), expect)
    assert "Exit code 2: the expectations file is invalid" in outcome


def test_rejected_missing_and_expired_uploads(tmp_path):
    bad = app.new_folder() / "u.zip"
    bad.write_bytes(b"no zip")
    assert "Upload rejected" in app.on_convert(str(bad), None)[0] and not bad.exists()
    assert "has expired" in app.on_convert(str(bad), None)[0]
    assert "Choose a ZIP" in app.on_convert(None, None)[0]


def test_only_files_in_the_cache_are_deleted(tmp_path):
    outside = tmp_path / "u.zip"
    outside.write_bytes(b"no zip")
    app.on_convert(str(outside), None)
    assert outside.exists()


def test_internal_errors_do_not_log_names(monkeypatch, capfd):
    def broken(*_):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(cv, "convert", broken)
    assert "Internal error" in app.on_convert(str(app.new_folder() / f"{SECRET}.zip"), None)[0]
    out, err = capfd.readouterr()
    assert SECRET not in out + err and "RuntimeError" in err


def test_outcome_is_escaped():
    assert "<img" not in app.outcome_html("ok", "<img src=x>", "<img src=x>")


def test_sweep_deletes_only_old_files():
    old, new = app.new_folder() / "old.zip", app.new_folder() / "new.zip"
    for path in (old, new):
        path.write_bytes(b"x")
    real, app.KEEP_SECONDS = app.KEEP_SECONDS, 1
    try:
        time.sleep(1.5)
        new.write_bytes(b"y")
        app.sweep()
        assert not old.exists() and new.exists()
        time.sleep(1.5)
        app.sweep()             # removes the last file, then the folder it was in
        app.sweep()
        assert files_in(app.CACHE) == [] and app.CACHE.exists()
    finally:
        app.KEEP_SECONDS = real


# ---------------------------------------------------------------- the server as Hugging Face starts it
@contextlib.contextmanager
def running(tmp, *command):
    (tmp / "systemp").mkdir()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = os.environ | {"GRADIO_SERVER_PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"} \
        | dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp / "systemp"))
    with open(tmp / "log.txt", "wb") as log:
        process = subprocess.Popen([sys.executable, *command], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60)
    try:
        for _ in range(120):
            try:
                config = client.get("/config").json()
                break
            except httpx.HTTPError:
                time.sleep(0.5)
        yield client, config, tmp
    finally:
        client.close()
        for p in cv._tree(process.pid):
            p.kill()
        process.wait()


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with running(tmp_path_factory.mktemp("server"), "app.py") as everything:
        yield everything


def submit(client, config, fn, data):
    """What the page does when a button is clicked."""
    index = next(d["id"] for d in config["dependencies"] if d["api_name"] == fn)
    client.post("/gradio_api/queue/join", json={"data": data, "fn_index": index, "session_hash": "t"}).raise_for_status()
    with client.stream("GET", "/gradio_api/queue/data", params={"session_hash": "t"}) as stream:
        for line in stream.iter_lines():
            event = json.loads(line[5:]) if line.startswith("data:") else {}
            if event.get("msg") == "process_completed":
                return event
    raise AssertionError("no result")


def upload(client, name, content):
    path = client.post("/gradio_api/upload", files={"files": (name, content)}).raise_for_status().json()[0]
    return {"path": path, "orig_name": name, "meta": {"_type": "gradio.FileData"}}


def test_server_converts_and_leaves_no_trace(server, session):
    client, config, tmp = server
    (session / "SampleA").rename(session / SECRET)
    content = zip_folder(session, session.parent / "u.zip", f"{SECRET}/").read_bytes()
    event = submit(client, config, "on_convert", [upload(client, f"{SECRET}.zip", content), None])
    assert event["success"] and "COULD NOT BE DECODED" in event["output"]["data"][0]
    result = event["output"]["data"][2]["value"]
    assert client.get(f"/gradio_api/file={result['path']}").content[:2] == b"PK"
    # gradio also leaves an empty placeholder for every file it passes to a function
    assert [p.name for p in files_in(tmp / "systemp") if p.stat().st_size] == ["jeol-export-NOT-DECODED.zip"]

    event = submit(client, config, "on_convert", [upload(client, f"{SECRET}.txt", b"x"), None])     # not a .zip
    assert not event["success"]
    assert SECRET not in (tmp / "log.txt").read_text(encoding="utf-8")


def test_server_refuses_large_uploads(server):
    client, _, tmp = server
    before = len(files_in(tmp / "systemp"))
    answer = client.post("/gradio_api/upload", files={"files": ("u.zip", bytes(cv.MAX_ZIP_BYTES + 1))})
    assert answer.status_code == 413 and len(files_in(tmp / "systemp")) == before


def test_server_sweeps_results_and_broken_uploads(tmp_path, session):
    code = "import app; app.KEEP_SECONDS = 4; app.SWEEP_SECONDS = 1; app.main()"
    with running(tmp_path, "-c", code) as (client, config, tmp):
        head = (f'--XX\r\nContent-Disposition: form-data; name="files"; filename="{SECRET}.zip"\r\n'
                "Content-Type: application/zip\r\n\r\n").encode()
        with socket.create_connection((client.base_url.host, client.base_url.port)) as s:
            s.sendall(b"POST /gradio_api/upload HTTP/1.1\r\nHost: x\r\nContent-Length: 9000000\r\n"
                      b"Content-Type: multipart/form-data; boundary=XX\r\n\r\n" + head + b"P" * 2_000_000)
            time.sleep(1)
        assert any(p.stat().st_size >= 1_000_000 for p in files_in(tmp / "systemp"))
        content = zip_folder(session, tmp_path / "u.zip").read_bytes()
        assert submit(client, config, "on_convert", [upload(client, "u.zip", content), None])["success"]
        upload(client, "never-converted.zip", content)
        assert files_in(tmp / "systemp")
        time.sleep(8)
        assert files_in(tmp / "systemp") == []
        assert SECRET not in (tmp / "log.txt").read_text(encoding="utf-8")


def test_server_settings(server):
    client, config, _ = server
    assert config["run_history"] is False and not config["analytics_enabled"]
    assert client.get("/monitoring").status_code != 200
    assert all(d["api_visibility"] == "private" for d in config["dependencies"])


# ---------------------------------------------------------------- repository
def test_vendored_exporter_is_unchanged():
    assert vendor_exporter.changed() == []
    assert (ROOT / "LICENSE").read_bytes() == (cv.EXPORTER_DIR / "LICENSE").read_bytes()


def test_space_metadata_and_requirements_agree():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    meta = yaml.safe_load(text.split("---")[1])
    ours = (ROOT / "requirements.txt").read_text().splitlines()
    theirs = (cv.EXPORTER_DIR / "requirements.txt").read_text().splitlines()
    assert {line for line in theirs if line and not line.startswith("#")} <= set(ours)
    assert f"gradio=={meta['sdk_version']}" in (ROOT / "requirements-dev.txt").read_text().splitlines()
    assert meta["license"] == "gpl-3.0" and meta["sdk"] == "gradio" and (ROOT / meta["app_file"]).is_file()
    for value in (cv.MAX_ZIP_BYTES // cv.MB, cv.MAX_UNPACKED_BYTES // cv.MB, cv.MAX_OUTPUT_BYTES // cv.MB):
        assert f"{value} MB" in text
    assert f"{cv.MAX_ENTRIES} entries" in text and f"{cv.MAX_SECONDS} seconds" in text
    assert f"about {app.KEEP_SECONDS // 60} minutes" in text
    for link in (app.REPO, app.DOI, app.ARTICLE, app.COLLECTION, app.ISSUE):
        assert link in text


def test_no_mail_address_in_the_repository():
    for p in files_in(ROOT):
        if not {"vendor", ".git", "__pycache__", ".pytest_cache"} & set(p.relative_to(ROOT).parts):
            found = re.findall(rb"[\w.+-]+@(?:gmail|abv|mail|yahoo|outlook)\.\w+", p.read_bytes())
            assert not found, p.name

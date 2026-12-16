# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""Conversions of synthetic sessions, good and damaged, and the limits on the exporter process."""
import hashlib
import json
import sys
import time
import zipfile

import convert as cv
import pytest
import synthetic_session as syn
from conftest import RawName, zip_folder

SECRET_NAME = "secret-sample-name"


def pack(session, tmp_path, top="Session/"):
    return zip_folder(session, tmp_path / "upload.zip", top)


def test_synthetic_example_is_exit_0(tmp_path, results, private_tmp):
    r = cv.convert(*cv.write_example(tmp_path), results)
    assert (r.status, r.exit_code, r.message) == (cv.OK, 0, "")
    assert r.counts["FAIL"] == r.counts["WARN"] == 0 and r.counts["PASS"] > 80 and r.counts["SKIPPED"] == 1
    assert r.archive == results / "jeol-export.zip"
    assert r.report.lstrip().startswith("====") and "\x1b" not in r.report and "RESULT: OK" in r.report
    assert "data:image/jpeg;base64," in r.preview and "<svg " in r.preview and "P001" in r.preview
    assert "Missed-element" in r.scan and "P001" in r.scan
    with zipfile.ZipFile(r.archive) as z:
        files = {n.removeprefix("jeol-export/"): z.read(n) for n in z.namelist()}
    assert {"metadata.json", "report.txt", "image.tif", "P001_S1.msa", "P001_S1.csv", "tree_S1.SP3.json"} <= set(files)
    listed = json.loads(files["metadata.json"])["outputs_sha256"]
    assert listed and all(hashlib.sha256(files[n]).hexdigest() == digest for n, digest in listed.items())
    assert list(private_tmp.iterdir()) == []


def test_scan_detects_missed_element_and_explains_pileup():
    import numpy as np
    from eds_scan.physics import ELEMENT_LINES, detector_sigma_keV
    from eds_scan.scanner import scan_spectrum

    rng = np.random.default_rng(7)
    e = np.arange(2048, dtype=np.float64) * 0.01

    # 1. Synthetic Ag-S-Cu-As spectrum with unquantified Sb
    mu = 900.0 * np.exp(-0.22 * e) * (1.0 - np.exp(-2.8 * np.maximum(e, 0.05)))
    for el, amp in (("S", 55_000), ("Ag", 65_000), ("Cu", 5_000), ("As", 2_000), ("Sb", 1_600)):
        for _, (en, rel) in ELEMENT_LINES[el].items():
            mu += amp * rel * np.exp(-0.5 * ((e - en) / detector_sigma_keV(en, 129.0)) ** 2)
    rep_sb = scan_spectrum(e, rng.poisson(mu).astype(np.float64), ["S", "Ag", "Cu", "As"], voltage_kV=20.0)
    assert "Sb" in {f.element for f in rep_sb.findings if f.confidence == "HIGH"}

    # 2. Synthetic clean pyrite with strong S Ka + Fe La pile-up @ 3.013 keV (must NOT flag Ag)
    mu2 = 1_000.0 * np.exp(-0.22 * e) * (1.0 - np.exp(-2.8 * np.maximum(e, 0.05)))
    for el, amp in (("S", 150_000), ("Fe", 35_000)):
        for _, (en, rel) in ELEMENT_LINES[el].items():
            mu2 += amp * rel * np.exp(-0.5 * ((e - en) / detector_sigma_keV(en, 129.0)) ** 2)
    mu2 += 220.0 * np.exp(-0.5 * ((e - (2.3078 + 0.7050)) / detector_sigma_keV(3.013, 129.0)) ** 2)
    rep_py = scan_spectrum(e, rng.poisson(mu2).astype(np.float64), ["S", "Fe"], voltage_kV=20.0)
    assert not [f for f in rep_py.findings if f.confidence in ("HIGH", "MEDIUM")]
    assert any("S Ka+Fe La" in a.label for a in rep_py.artifacts)


@pytest.mark.parametrize("top", ["", "Session/", "a/b/Session/"])
def test_without_expectations_checks_are_skipped(session, tmp_path, results, top):
    r = cv.convert(pack(session, tmp_path, top), None, results)
    assert r.status == cv.OK and r.counts["SKIPPED"] == 20
    assert len(r.checks) == 20 and {row[0] for row in r.checks} == {"SKIPPED"}


def test_failed_check_is_not_validated(session, tmp_path, results):
    (session / "synthetic.asw").write_bytes(syn.build_asw(fov_w=syn.FOV_W * 1.01))
    r = cv.convert(pack(session, tmp_path), None, results)
    assert (r.status, r.exit_code, r.counts["FAIL"]) == (cv.NOT_VALIDATED, 1, 1)
    assert r.checks[0][0] == "FAIL" and r.checks[0][2].startswith("FOV width")
    assert r.archive.name == "jeol-export-NOT-VALIDATED.zip"
    with zipfile.ZipFile(r.archive) as z:
        assert all(n.startswith("jeol-export-NOT-VALIDATED/") for n in z.namelist())


def test_damaged_spectrum_shows_the_offset(session, tmp_path, results, private_tmp):
    f = session / "SampleA" / "ViewA" / "S2.SP3"
    data = bytearray(f.read_bytes())
    at = data.index(b"\x01\x08\x00\x00\x00RawData\x00")
    data[at] = 0x55
    f.write_bytes(data)
    r = cv.convert(pack(session, tmp_path), None, results)
    assert (r.status, r.exit_code) == (cv.NOT_DECODED, 2)
    assert r.message.startswith("FATAL: cannot decode S2.SP3 safely: UNKNOWN record marker 0x55")
    assert f"at offset {at:#08x}" in r.message and f"{at:#08x}: 55 08 00 00" in r.message
    assert r.archive.name == "jeol-export-NOT-DECODED.zip" and list(private_tmp.iterdir()) == []


def test_damaged_project_shows_the_offset(session, tmp_path, results):
    f = session / "synthetic.asw"
    f.write_bytes(f.read_bytes()[:-3])
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == cv.NOT_DECODED and r.counts is None
    assert f"at offset {f.stat().st_size - 1:#08x}" in r.message
    with zipfile.ZipFile(r.archive) as z:       # the exporter writes no report.txt in this case
        assert r.message in z.read("jeol-export-NOT-DECODED/report.txt").decode("utf-8").replace("\r\n", "\n")


def test_missing_spectrum_is_named_without_server_paths(session, tmp_path, results, private_tmp):
    (session / "SampleA" / "ViewA" / "S3.SP3").unlink()
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == cv.NOT_DECODED and "S3.SP3" in r.message and "not in the ZIP" in r.message
    assert "Traceback" not in r.message and private_tmp.name not in r.message


@pytest.mark.parametrize("text", ["not json", '{"schema": "jeol-sp3-export/expect/1", "typo": 1}', "[" * 100_000])
def test_invalid_expectations(session, tmp_path, results, text):
    expect = tmp_path / "e.json"
    expect.write_text(text)
    r = cv.convert(pack(session, tmp_path), expect, results)
    assert r.status == cv.NOT_DECODED and r.message


def test_oversized_expectations(session, tmp_path, results):
    expect = tmp_path / "e.json"
    expect.write_bytes(b" " * (cv.MAX_EXPECT_BYTES + 1))
    with pytest.raises(cv.Rejected, match="expectations file is larger"):
        cv.convert(pack(session, tmp_path), expect, results)


@pytest.mark.parametrize("label", ["\\..\\..\\x", "/../../x", "1/2", "12:30", "a" * 300])
def test_label_that_is_no_file_name(session, tmp_path, results, label):
    """Point labels from the .asw are part of the output names. The message says which label is the problem."""
    (session / "synthetic.asw").write_bytes(syn.build_asw(labels={"S1.SP3": label}))
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == cv.NOT_DECODED and r.message.startswith("FATAL: synthetic.asw: cannot export point label")
    assert repr(label) in r.message and "Nothing was written" in r.message
    with zipfile.ZipFile(r.archive) as z:
        assert z.namelist() == ["jeol-export-NOT-DECODED/report.txt"]


@pytest.mark.parametrize("codec", [None, "utf-8", "cp932"])     # None: with the UTF-8 flag
def test_japanese_names(session, tmp_path, results, codec):
    """A label, project, view and folder in Japanese: exported, with the same names in the result ZIP."""
    (session / "synthetic.asw").write_bytes(syn.build_asw(
        labels={"S1.SP3": "\u70b91"}, project="\u8a66\u6599", view_name="\u8996\u91ce", folder="\u8868\u9762"))
    (session / "SampleA" / "ViewA").rename(session / "\u8868\u9762")
    upload = tmp_path / "upload.zip"
    with zipfile.ZipFile(upload, "w") as z:
        for p in sorted(q for q in session.rglob("*") if q.is_file()):
            name = f"\u6e2c\u5b9a/{p.relative_to(session).as_posix()}"
            z.writestr(RawName(name.encode(codec)) if codec else name, p.read_bytes())
    r = cv.convert(upload, None, results)
    assert (r.status, r.message) == (cv.OK, "")
    with zipfile.ZipFile(r.archive) as z:
        files = {n.removeprefix("jeol-export/"): z.read(n) for n in z.namelist()}
    assert {"P\u70b91_S1.msa", "P\u70b91_S1.csv"} <= set(files)
    assert b"\\u70b91" in files["P\u70b91_S1.msa"] and files["P\u70b91_S1.msa"].isascii()
    metadata = json.loads(files["metadata.json"])
    assert metadata["points"][0]["memo"] == "\u70b91" and metadata["input_folder"] == "\u6e2c\u5b9a"
    assert "\u70b91" in r.report


def test_two_points_with_the_same_output_file(session, tmp_path, results):
    (session / "synthetic.asw").write_bytes(syn.build_asw(files=("S1.SP3", "S1.SP3", "S2.SP3")))
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == cv.NOT_DECODED and "is the same output file as for point label" in r.message


@pytest.mark.parametrize("listed, written, code, status", [
    ("a.csv", ["a.csv"], 0, cv.OK),
    ("a.csv", ["a.csv"], 1, cv.NOT_VALIDATED),
    ("a.csv", [], 0, cv.STOPPED),                       # missing
    ("a.csv", ["b.csv"], 1, cv.STOPPED),                # another name
    ("a.csv", ["a.csv", "b.csv"], 0, cv.STOPPED),       # one that is not listed
    ("a.csv", ["../a.csv"], 0, cv.STOPPED),             # outside the folder
    ("../a.csv", ["../a.csv"], 0, cv.STOPPED),          # outside, and listed like that
    ("d/a.csv", ["d/a.csv"], 0, cv.STOPPED),            # in a subfolder
    pytest.param("P12:30.csv", ["P12:30.csv"], 0, cv.STOPPED, id="stream",
                 marks=pytest.mark.skipif(sys.platform != "win32", reason="an ordinary file name on Linux")),
])
def test_result_must_be_exactly_the_listed_files(session, tmp_path, results, monkeypatch, listed, written, code, status):
    """Even if the exporter reports success."""
    fake = tmp_path / "fake.py"
    fake.write_text(f"""
import hashlib, json, pathlib, sys
out = pathlib.Path(sys.argv[4]); out.mkdir()
for name in {written!r}:
    (out / name).parent.mkdir(exist_ok=True)
    (out / name).write_bytes(b"x")
listed = {{{listed!r}: hashlib.sha256(b"x").hexdigest()}}
(out / "metadata.json").write_text(json.dumps({{"outputs_sha256": listed}}))
sys.exit({code})
""")
    monkeypatch.setattr(cv, "EXPORTER", fake)
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == status and (r.archive is None) == (status == cv.STOPPED)


def test_nothing_is_printed(session, tmp_path, results, capfd):
    (session / "SampleA").rename(session / SECRET_NAME)
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == cv.NOT_DECODED
    assert capfd.readouterr() == ("", "")


# ---------------------------------------------------------------- limits on the process
def run(code, work):
    work.mkdir()
    return cv.run_limited([sys.executable, "-I", "-c", code], work)


def test_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "MAX_SECONDS", 1)
    started = time.monotonic()
    code, reason, _ = run("import time; time.sleep(60)", tmp_path / "w")
    assert code is None and "longer than 1 seconds" in reason and time.monotonic() - started < 15


def test_memory_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "MAX_MEMORY_BYTES", 200 * cv.MB)
    code, reason, _ = run("import time; x = bytearray(b'1') * 400_000_000; time.sleep(60)", tmp_path / "w")
    assert code is None and "memory" in reason


@pytest.mark.parametrize("wait", [60, 0])
@pytest.mark.parametrize("target", ["open('big', 'wb')", "sys.stdout.buffer"])
def test_output_limit(tmp_path, monkeypatch, wait, target):
    monkeypatch.setattr(cv, "MAX_OUTPUT_BYTES", 5 * cv.MB)
    code, reason, _ = run(f"import sys, time; f = {target}; f.write(bytes(6_000_000)); f.flush(); time.sleep({wait})",
                          tmp_path / "w")
    assert code is None and "wrote more than 5 MB" in reason


def test_killed_process_is_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "MAX_SECONDS", 1)
    work = tmp_path / "w"
    run("import os, time, pathlib; pathlib.Path('pid').write_text(str(os.getpid())); time.sleep(60)", work)
    assert not cv.psutil.pid_exists(int((work / "pid").read_text()))


def test_server_secrets_are_not_passed_on(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_x")
    work = tmp_path / "w"
    assert run("import os; print(sorted(os.environ))", work)[0] == 0
    assert "HF_TOKEN" not in (work / "stdout.txt").read_text()


def test_stopped_conversion_has_no_archive(session, tmp_path, results, monkeypatch, private_tmp):
    monkeypatch.setattr(cv, "MAX_OUTPUT_BYTES", 1000)
    r = cv.convert(pack(session, tmp_path), None, results)
    assert r.status == cv.STOPPED and r.archive is None and "wrote more than" in r.message
    assert list(results.iterdir()) == [] and list(private_tmp.iterdir()) == []

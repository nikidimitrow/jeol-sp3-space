# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unpack an untrusted ZIP, run the pinned exporter on it in its own process, and
collect the result. No user interface and no logging here: names and contents of
uploaded files only ever go into the returned Result.

The exporter runs as a separate command, exactly as a user would run it:

    python parse_jeol_sp3.py --input SESSION --out OUT [--expect FILE]
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import psutil

EXPORTER_DIR = Path(__file__).resolve().parent / "vendor" / "jeol-sp3-export"
EXPORTER = EXPORTER_DIR / "parse_jeol_sp3.py"

MB = 1_000_000
MAX_ZIP_BYTES = 50 * MB         # the uploaded file
MAX_ENTRIES = 500               # files and folders in the ZIP
MAX_UNPACKED_BYTES = 200 * MB   # real unpacked size, not the size the ZIP declares
MAX_EXPECT_BYTES = 1 * MB
MAX_SECONDS = 120               # run time of the exporter
MAX_MEMORY_BYTES = 3000 * MB    # resident memory of the exporter
MAX_OUTPUT_BYTES = 500 * MB     # files written by the exporter
POLL_SECONDS = 0.2
MAX_REPORT_CHARS = 200_000      # shown on the page; the ZIP has the whole report

OK, NOT_VALIDATED, NOT_DECODED, STOPPED = "ok", "not_validated", "not_decoded", "stopped"
ZIP_STEM = {OK: "jeol-export", NOT_VALIDATED: "jeol-export-NOT-VALIDATED",
            NOT_DECODED: "jeol-export-NOT-DECODED"}
STATUSES = ("PASS", "WARN", "SKIPPED", "FAIL")


class Rejected(Exception):
    """The upload is not accepted. The message is safe to show: it repeats no file name."""


@dataclass
class Result:
    status: str                                     # OK, NOT_VALIDATED, NOT_DECODED or STOPPED
    exit_code: int | None = None
    counts: dict[str, int] | None = None            # {"PASS": n, "WARN": n, "SKIPPED": n, "FAIL": n}
    message: str = ""                               # why it stopped, as printed by the exporter
    checks: list[list[str]] = field(default_factory=list)   # FAIL, WARN and SKIPPED rows
    report: str = ""
    archive: Path | None = None
    seconds: float = 0.0


# --------------------------------------------------------------------------
# Unpacking
# --------------------------------------------------------------------------
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f:*?"<>|]')
_DEVICE_NAME = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.IGNORECASE)


def _check_directory_size(path: Path) -> None:
    """
    Look at the end-of-central-directory record before zipfile does: ZipFile()
    builds one object per entry of the directory, however many there are.
    """
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - (22 + 65535 + 20)))
        tail = f.read()
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        raise Rejected("This is not a complete ZIP file.")
    if tail[max(0, at - 20):at].startswith(b"PK\x06\x07"):
        raise Rejected("ZIP64 files are not supported. Pack the session folder as an ordinary ZIP.")
    count, directory_bytes = struct.unpack_from("<HI", tail, at + 10)
    if count > MAX_ENTRIES or directory_bytes > MAX_ENTRIES * 1024:
        raise Rejected(f"The ZIP has too many entries (limit {MAX_ENTRIES}).")


def _entry_name(info: zipfile.ZipInfo) -> str:
    """
    Name of an entry as text. Without the UTF-8 flag, zipfile takes the bytes for cp437, but macOS writes UTF-8
    and Japanese Windows writes Shift-JIS there, the two encodings that the exporter knows as well.
    """
    name = info.orig_filename       # ZipInfo.filename is already cut at a NUL byte
    if not info.flag_bits & 0x800:
        for codec in ("utf-8", "cp932"):
            try:
                return name.encode("cp437").decode(codec)
            except UnicodeDecodeError:
                pass
    return name


def _safe_parts(info: zipfile.ZipInfo) -> tuple[str, ...]:
    """Path components of an entry; Rejected if it could leave the target folder."""
    # Decode first: the second byte of a Shift-JIS character can be a backslash.
    name = _entry_name(info).replace("\\", "/")
    if name.startswith("/") or re.match(r"[A-Za-z]:", name):
        raise Rejected("The ZIP contains an absolute path.")
    parts = name.removesuffix("/").split("/")
    if ".." in parts:
        raise Rejected("The ZIP contains a path with '..'.")
    if _BAD_CHARS.search(name) or len(parts) > 20 or any(
            part in ("", ".") or part[-1] in ". " or len(part.encode("utf-8", "replace")) > 200
            or _DEVICE_NAME.fullmatch(part) for part in parts):
        raise Rejected("The ZIP contains a file or folder name that is not allowed.")
    if stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise Rejected("The ZIP contains a link or another special file.")
    return tuple(parts)


def _is_clutter(parts: tuple[str, ...]) -> bool:
    """Files that operating systems add; the '._x.asw' ones would look like a second project."""
    return parts[0] == "__MACOSX" or parts[-1].startswith("._") or parts[-1] in (".DS_Store", "Thumbs.db")


def unpack(zip_path: Path, target: Path) -> Path:
    """Unpack into the new folder `target`; return the folder that holds the .asw project."""
    if zip_path.stat().st_size > MAX_ZIP_BYTES:
        raise Rejected(f"The ZIP is larger than {MAX_ZIP_BYTES // MB} MB.")
    _check_directory_size(zip_path)
    target.mkdir()
    projects, seen, total = [], set(), 0
    try:
        with zipfile.ZipFile(zip_path) as archive:
            entries = [(info, _safe_parts(info)) for info in archive.infolist()]     # all names before any write
            if len(entries) > MAX_ENTRIES:
                raise Rejected(f"The ZIP has too many entries (limit {MAX_ENTRIES}).")
            for info, parts in entries:
                if _entry_name(info)[-1] in "/\\" or _is_clutter(parts):
                    continue
                if info.flag_bits & 0x1:
                    raise Rejected("The ZIP is password-protected.")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise Rejected("The ZIP uses an unusual compression method. Use the normal 'Deflate' method.")
                key = "/".join(parts).casefold()
                if key in seen:
                    raise Rejected("The ZIP contains the same file name twice.")
                seen.add(key)
                path = target.joinpath(*parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, open(path, "xb") as out:
                    while chunk := source.read(1 << 20):
                        total += len(chunk)
                        if total > MAX_UNPACKED_BYTES:
                            raise Rejected(f"The ZIP unpacks to more than {MAX_UNPACKED_BYTES // MB} MB.")
                        out.write(chunk)
                if path.suffix.lower() == ".asw":
                    projects.append(path)
    except (zipfile.BadZipFile, zlib.error, struct.error, EOFError, NotImplementedError, RuntimeError,
            ValueError, OSError):
        raise Rejected("The ZIP is damaged or could not be unpacked.") from None
    if len(projects) != 1:
        raise Rejected(f"The ZIP must contain exactly one .asw project; this one has {len(projects)}.")
    return projects[0].parent


# --------------------------------------------------------------------------
# Running the exporter
# --------------------------------------------------------------------------
def _folder_bytes(folder: Path) -> int:
    total = 0
    for path in folder.rglob("*"):
        try:
            total += path.stat().st_size if path.is_file() else 0
        except OSError:         # a temporary file that is gone already
            pass
    return total


def _tree(pid: int) -> list[psutil.Process]:
    """The process and its children: in a Windows venv, python.exe only starts the real one."""
    try:
        process = psutil.Process(pid)
        return [process, *process.children(recursive=True)]
    except psutil.Error:
        return []


def _memory(processes: list[psutil.Process]) -> int:
    total = 0
    for p in processes:
        try:
            total += p.memory_info().rss
        except psutil.Error:
            pass
    return total


def run_limited(command: list[str], work: Path) -> tuple[int | None, str, float]:
    """
    Run a command inside `work` with limits on time, memory and written bytes.
    Returns (exit code, reason it was stopped, seconds); the code is None if it was stopped.
    stdout and stderr go to files, so that they count as written bytes as well.
    """
    # Only what Python needs to start: no tokens or other secrets of this server.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "LANG", "LD_LIBRARY_PATH") if k in os.environ}
    env |= {"TMPDIR": str(work), "TEMP": str(work), "TMP": str(work),
            "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    unpacked = _folder_bytes(work)
    started = time.monotonic()
    reason = ""
    with open(work / "stdout.txt", "wb") as out, open(work / "stderr.txt", "wb") as err:
        child = subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        try:
            while not reason:
                try:
                    child.wait(POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() - started > MAX_SECONDS:
                    reason = f"it ran longer than {MAX_SECONDS} seconds"
                elif _memory(_tree(child.pid)) > MAX_MEMORY_BYTES:
                    reason = f"it needed more than {MAX_MEMORY_BYTES // MB} MB of memory"
                elif _folder_bytes(work) - unpacked > MAX_OUTPUT_BYTES:
                    reason = f"it wrote more than {MAX_OUTPUT_BYTES // MB} MB"
        finally:
            if child.poll() is None:
                processes = _tree(child.pid)
                for p in processes:
                    try:
                        p.kill()
                    except psutil.Error:
                        pass
                psutil.wait_procs(processes, timeout=10)    # `work` can only be deleted when they are gone
            code = child.wait()
    if not reason and _folder_bytes(work) - unpacked > MAX_OUTPUT_BYTES:
        reason = f"it wrote more than {MAX_OUTPUT_BYTES // MB} MB"
    return (None if reason else code), reason, time.monotonic() - started


# --------------------------------------------------------------------------
# Reading the result
# --------------------------------------------------------------------------
_COUNTS = re.compile(r"^COUNTS: PASS (\d+), WARN (\d+), SKIPPED (\d+), FAIL (\d+)$", re.MULTILINE)
_LOGGER = re.compile(r"^\x1b\[[\d;]*m.*\x1b\[0m\n", re.MULTILINE)     # coloured rosettasciio log lines, not in report.txt
_FATAL = re.compile(r"^FATAL: .*(?:\n {6}.*)*", re.MULTILINE)       # message + indented hexdump


def _message(stdout: str, stderr: str) -> str:
    """The exporter's own explanation of exit code 2, without Python tracebacks."""
    found = _FATAL.findall(stdout)
    if stderr.strip():
        at = stderr.rfind("\nFATAL: ")
        found.append(stderr[at + 1:] if at >= 0 else stderr[-2000:])
    text = "\n\n".join(part.strip() for part in found)
    if re.search(r"FileNotFoundError.*'session[\\/]", text):     # not for a path in the output folder
        text += ("\n\nThe project refers to a file that is not in the ZIP. "
                 "Upper and lower case in file names matter on this server.")
    return text


def _metadata(out: Path) -> dict:
    try:
        return json.loads((out / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}


def _open_checks(metadata: dict) -> list[list[str]]:
    rows = [[c[k] for k in ("status", "group", "name", "expected", "observed", "note")]
            for c in metadata.get("validation", []) if c["status"] in ("FAIL", "WARN", "SKIPPED")]
    return sorted(rows, key=lambda row: ("FAIL", "WARN", "SKIPPED").index(row[0]))


def _outputs_complete(metadata: dict, out: Path) -> bool:
    """
    The folder holds exactly the files that the exporter lists, with the SHA-256 it lists. This does not rely on
    the exporter's own check of file names: the folder is read, and no listed name is used as a path. (On Windows,
    "P12:30.csv" as a path leads to a hidden stream of the empty file "P12".)
    """
    found = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
             for path in out.iterdir() if path.name not in ("metadata.json", "report.txt")}
    return found == metadata.get("outputs_sha256")


def convert(zip_path: Path, expect_path: Path | None, results: Path) -> Result:
    """
    Convert one uploaded session. Everything happens in a temporary folder that is
    deleted before this function returns; only the result ZIP is moved to `results`.
    Raises Rejected if the upload is not accepted.
    """
    if expect_path is not None and expect_path.stat().st_size > MAX_EXPECT_BYTES:
        raise Rejected(f"The expectations file is larger than {MAX_EXPECT_BYTES // MB} MB.")
    with tempfile.TemporaryDirectory(prefix="jeol-") as tmp:
        work = Path(tmp).resolve()
        session = unpack(zip_path, work / "session")
        out = work / "out"
        command = [sys.executable, "-I", "-B", str(EXPORTER), "--input", str(session), "--out", str(out)]
        if expect_path is not None:
            command += ["--expect", shutil.copyfile(expect_path, work / "expectations.json")]
        code, reason, seconds = run_limited([str(part) for part in command], work)

        def console(name):      # without the path of the temporary folder
            text = (work / name).read_bytes().decode("utf-8", "replace").replace("\r\n", "\n")
            for prefix in (str(work).replace("\\", "\\\\") + "\\\\", str(work) + os.sep):
                text = text.replace(prefix, "")
            return _LOGGER.sub("", text)

        if reason:
            return Result(STOPPED, message=f"The conversion was stopped because {reason}.", seconds=seconds)
        stdout, stderr = console("stdout.txt"), console("stderr.txt")
        status = {0: OK, 1: NOT_VALIDATED, 2: NOT_DECODED}.get(code, STOPPED)
        if status == STOPPED:
            return Result(STOPPED, code, message=f"The exporter ended unexpectedly (exit code {code}).",
                          seconds=seconds)
        metadata = _metadata(out)
        if status != NOT_DECODED and not (metadata and _outputs_complete(metadata, out)):
            return Result(STOPPED, code, message="The exporter finished, but its output files are not complete.",
                          seconds=seconds)
        counts = _COUNTS.findall(stdout)
        result = Result(status, code, seconds=seconds, checks=_open_checks(metadata),
                        counts=dict(zip(STATUSES, map(int, counts[-1]))) if counts else None,
                        message=_message(stdout, stderr) if status == NOT_DECODED else "",
                        report=stdout[-MAX_REPORT_CHARS:])

        out.mkdir(exist_ok=True)        # missing if the expectations file was invalid
        if not (out / "report.txt").is_file():
            (out / "report.txt").write_text(f"{stdout}\n{result.message}\n", encoding="utf-8")
        result.archive = results / f"{ZIP_STEM[status]}.zip"
        with zipfile.ZipFile(result.archive, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(out.iterdir()):
                archive.write(path, f"{ZIP_STEM[status]}/{path.name}")
        return result


# --------------------------------------------------------------------------
# Synthetic example
# --------------------------------------------------------------------------
def write_example(folder: Path) -> tuple[Path, Path]:
    """ZIP of the synthetic session of the exporter's own tests, and its expectations file."""
    zip_path, expect_path = folder / "synthetic-session.zip", folder / "synthetic.expect.json"
    with tempfile.TemporaryDirectory(prefix="jeol-") as tmp:
        session = Path(tmp) / "synthetic"
        subprocess.run([sys.executable, "-I", "-B", str(EXPORTER_DIR / "tests" / "synthetic_session.py"), str(session)],
                       check=True, capture_output=True, timeout=60)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(p for p in session.rglob("*") if p.is_file()):
                archive.write(path, path.relative_to(session.parent).as_posix())
    shutil.copyfile(EXPORTER_DIR / "examples" / "expectations.example.json", expect_path)
    return zip_path, expect_path

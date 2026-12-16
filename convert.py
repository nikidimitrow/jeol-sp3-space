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

import base64
import csv
import hashlib
import html
import io
import json
import math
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

from PIL import Image, ImageDraw
import psutil

from eds_scan.scanner import load_spectrum, scan_spectrum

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
MAX_PREVIEW_SPECTRA = 10
MAX_SCAN_SPECTRA = 10

OK, NOT_VALIDATED, NOT_DECODED, STOPPED = "ok", "not_validated", "not_decoded", "stopped"
ZIP_STEM = {OK: "jeol-export", NOT_VALIDATED: "jeol-export-NOT-VALIDATED",
            NOT_DECODED: "jeol-export-NOT-DECODED"}
STATUSES = ("PASS", "WARN", "SKIPPED", "FAIL")
PALETTE = ("#009E73", "#E69F00", "#0072B2", "#CC79A7", "#D55E00", "#56B4E9", "#B7950B", "#4B5563")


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
    preview: str = ""                               # HTML preview (annotated SEM image + log-scale spectra SVG)
    scan: str = ""                                  # HTML missed-element & artifact scan summary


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


def _safe_out_file(out: Path, name: object) -> Path | None:
    if not isinstance(name, str) or not name or Path(name).name != name:
        return None
    path = out / name
    return path if path.is_file() else None


def _point_label(pt: dict, index: int) -> str:
    memo = str(pt.get("memo") or index + 1)
    return memo if memo.startswith(("P", "p")) else f"P{memo}"


def _preview_image_html(metadata: dict, out: Path) -> str:
    img_info = metadata.get("image") if isinstance(metadata.get("image"), dict) else {}
    img_path = _safe_out_file(out, img_info.get("export"))
    if img_path is None:
        return ""
    with Image.open(img_path) as raw:
        w, h = raw.size
        if w <= 0 or h <= 0:
            return ""
        scale = min(1.0, 640.0 / w)
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        im = raw.convert("RGB")
        if scale < 1.0:
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(im)
    points = metadata.get("points") if isinstance(metadata.get("points"), list) else []
    for i, pt in enumerate(points[:20]):
        pos = pt.get("position_px") if isinstance(pt, dict) else None
        if not (isinstance(pos, list) and len(pos) == 2):
            continue
        x, y = round(float(pos[0]) * scale), round(float(pos[1]) * scale)
        color = PALETTE[i % len(PALETTE)]
        arm = 9
        for dx, dy in ((-arm, 0), (arm, 0), (0, -arm), (0, arm)):
            draw.line((x, y, x + dx, y + dy), fill="#111111", width=5)
        draw.line((x - arm, y, x + arm, y), fill=color, width=2)
        draw.line((x, y - arm, x, y + arm), fill=color, width=2)
        draw.rectangle((x - 1, y - 1, x + 1, y + 1), fill="#ffffff")
        label = _point_label(pt, i)[:16]
        bbox = draw.textbbox((0, 0), label)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        lx = x + 10 if x + 10 + tw + 8 < nw else max(4, x - 10 - tw - 8)
        ly = max(4, min(nh - th - 10, y - th // 2 - 3))
        draw.rounded_rectangle((lx, ly, lx + tw + 8, ly + th + 6), radius=3, fill=color, outline="#ffffff", width=1)
        draw.text((lx + 4, ly + 2), label, fill="#ffffff")

    sb = metadata.get("scale_bar") if isinstance(metadata.get("scale_bar"), dict) else {}
    sb_len = sb.get("length_px")
    sb_label = sb.get("label")
    if isinstance(sb_len, (int, float)) and sb_len > 0 and isinstance(sb_label, str) and sb_label:
        bar_w = max(8, round(float(sb_len) * scale))
        bx1, by = nw - 16, nh - 16
        bx0 = max(16, bx1 - bar_w)
        draw.rectangle((bx0 - 2, by - 5, bx1 + 2, by + 2), fill="#111111")
        draw.rectangle((bx0, by - 3, bx1, by), fill="#ffffff")
        tb = draw.textbbox((0, 0), sb_label)
        tx = max(8, min(nw - (tb[2] - tb[0]) - 8, (bx0 + bx1 - (tb[2] - tb[0])) // 2))
        ty = max(4, by - (tb[3] - tb[1]) - 10)
        draw.rectangle((tx - 3, ty - 2, tx + (tb[2] - tb[0]) + 3, ty + (tb[3] - tb[1]) + 2), fill="#111111")
        draw.text((tx, ty), sb_label, fill="#ffffff")

    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    view = metadata.get("view") if isinstance(metadata.get("view"), dict) else {}
    bits = []
    if img_info.get("signal"):
        bits.append(str(img_info["signal"]))
    if view.get("Volt_kV") is not None:
        bits.append(f"{float(view['Volt_kV']):g} kV")
    if view.get("Mag") is not None:
        bits.append(f"×{int(round(float(view['Mag'])))}")
    fov = view.get("fov_um")
    if isinstance(fov, list) and len(fov) == 2:
        bits.append(f"{float(fov[0]):.1f} × {float(fov[1]):.1f} µm")
    caption = " · ".join(bits) if bits else "SEM image"
    return (
        '<div class="preview-card">'
        '<div class="preview-head">SEM image &amp; analysis points</div>'
        f'<img src="data:image/jpeg;base64,{b64}" alt="SEM image with analysis points" />'
        f'<div class="preview-cap">{html.escape(caption)}</div>'
        '</div>'
    )


def _preview_spectra_html(metadata: dict, out: Path) -> str:
    spectra_meta = metadata.get("spectra") if isinstance(metadata.get("spectra"), dict) else {}
    points = metadata.get("points") if isinstance(metadata.get("points"), list) else []
    series = []
    for i, pt in enumerate(points[:MAX_PREVIEW_SPECTRA]):
        if not isinstance(pt, dict) or not isinstance(pt.get("file"), str):
            continue
        sp = spectra_meta.get(Path(pt["file"]).name)
        if not isinstance(sp, dict):
            continue
        csv_path = _safe_out_file(out, (sp.get("exports") or {}).get("csv"))
        if csv_path is None:
            continue
        energies, counts = [], []
        with open(csv_path, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                try:
                    energies.append(float(row["energy_keV"]))
                    counts.append(max(0, int(float(row["counts"]))))
                except (KeyError, ValueError):
                    continue
        if not energies:
            continue
        lt = sp.get("live_time_s")
        lt_text = f" ({float(lt):.1f} s)" if isinstance(lt, (int, float)) else ""
        series.append((_point_label(pt, i), lt_text, PALETTE[i % len(PALETTE)], energies, counts))
    if not series:
        return ""

    data_max_e = max(e[-1] for *_, e, _ in series)
    active_e = [e[j] for *_, e, c in series for j, v in enumerate(c) if v >= 10]
    x_max = min(data_max_e, max(12.0, math.ceil((max(active_e) if active_e else 12.0) + 1.0)))
    x_max = max(2.0, min(20.0, float(x_max)))
    max_count = max(max(c) for *_, c in series)
    y_max = max(3.0, float(math.ceil(math.log10(max(10, max_count)))))

    w, h = 640, 360
    ml, mr, mt, mb = 52, 16, 14, 38
    pw, ph = w - ml - mr, h - mt - mb

    def sx(ev: float) -> float:
        return ml + max(0.0, min(1.0, ev / x_max)) * pw

    def sy(cnt: int) -> float:
        lv = math.log10(max(1, cnt))
        return mt + (1.0 - max(0.0, min(1.0, lv / y_max))) * ph

    svg = [
        f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="EDS spectra (log scale)">',
        f'<rect x="{ml}" y="{mt}" width="{pw}" height="{ph}" fill="none" stroke="currentColor" stroke-opacity="0.22" />',
    ]
    step = 2 if x_max <= 16 else 4
    for ev in range(0, int(x_max) + 1, step):
        gx = sx(float(ev))
        svg.append(f'<line x1="{gx:.1f}" y1="{mt}" x2="{gx:.1f}" y2="{mt + ph}" stroke="currentColor" stroke-opacity="0.10" />')
        svg.append(f'<text x="{gx:.1f}" y="{mt + ph + 16}" text-anchor="middle" font-size="11" fill="currentColor" fill-opacity="0.75">{ev}</text>')
    svg.append(f'<text x="{ml + pw / 2:.1f}" y="{h - 4}" text-anchor="middle" font-size="12" fill="currentColor" fill-opacity="0.85">Energy (keV)</text>')

    sup = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
    for dec in range(0, int(y_max) + 1):
        gy = sy(10 ** dec)
        svg.append(f'<line x1="{ml}" y1="{gy:.1f}" x2="{ml + pw}" y2="{gy:.1f}" stroke="currentColor" stroke-opacity="0.10" />')
        lbl = f"10{str(dec).translate(sup)}" if dec else "1"
        svg.append(f'<text x="{ml - 7}" y="{gy + 4:.1f}" text-anchor="end" font-size="11" fill="currentColor" fill-opacity="0.75">{lbl}</text>')
    svg.append(f'<text x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" font-size="12" fill="currentColor" fill-opacity="0.85" transform="rotate(-90 14 {mt + ph / 2:.1f})">Counts (log)</text>')

    bins = 480
    for label, _, color, energies, counts in series:
        pts_in = [(e, c) for e, c in zip(energies, counts) if 0.0 <= e <= x_max]
        if not pts_in:
            continue
        if len(pts_in) > bins:
            # Max-pool per horizontal bin so narrow peaks are never attenuated.
            bucket: dict[int, tuple[float, int]] = {}
            for e, c in pts_in:
                b = min(bins - 1, int(e / x_max * bins))
                prev = bucket.get(b)
                if prev is None or c > prev[1]:
                    bucket[b] = (e, c)
            pts_in = [bucket[b] for b in sorted(bucket)]
        coords = " ".join(f"{sx(e):.1f},{sy(c):.1f}" for e, c in pts_in)
        svg.append(f'<polyline fill="none" stroke="{color}" stroke-width="1.4" stroke-opacity="0.9" points="{coords}"><title>{html.escape(label)}</title></polyline>')
    svg.append("</svg>")

    legend = "".join(
        f'<span><i style="background:{color}"></i>{html.escape(label + lt_text)}</span>'
        for label, lt_text, color, _, _ in series
    )
    extra = f" · showing first {len(series)} of {len(points)}" if len(points) > len(series) else ""
    return (
        '<div class="preview-card">'
        f'<div class="preview-head">EDS spectra (log scale){html.escape(extra)}</div>'
        + "".join(svg)
        + f'<div class="preview-legend">{legend}</div>'
        + '</div>'
    )


def _build_preview(metadata: dict, out: Path) -> str:
    """Self-contained HTML preview (base64 JPEG + SVG) with no extra files left on disk."""
    try:
        panels = [p for p in (_preview_image_html(metadata, out), _preview_spectra_html(metadata, out)) if p]
    except Exception:  # noqa: BLE001 - preview is optional and must never fail conversion or leak paths
        return ""
    return f'<div class="preview-grid">{"".join(panels)}</div>' if panels else ""


def _build_scan(metadata: dict, out: Path) -> str:
    """Experimental bounded-NNLS residual scan for unquantified elements and pile-up/escape peaks."""
    try:
        spectra_meta = metadata.get("spectra") if isinstance(metadata.get("spectra"), dict) else {}
        points = metadata.get("points") if isinstance(metadata.get("points"), list) else []
        view = metadata.get("view") if isinstance(metadata.get("view"), dict) else {}
        voltage = float(view.get("Volt_kV") or 20.0)
        blocks: list[str] = []
        for i, pt in enumerate(points[:MAX_SCAN_SPECTRA]):
            if not isinstance(pt, dict) or not isinstance(pt.get("file"), str):
                continue
            fname = Path(pt["file"]).name
            sp = spectra_meta.get(fname)
            if not isinstance(sp, dict):
                continue
            csv_path = _safe_out_file(out, (sp.get("exports") or {}).get("csv"))
            if csv_path is None:
                continue
            label = _point_label(pt, i)
            reported = list((sp.get("jeol_identified_elements") or sp.get("jeol_quant_mass_pct") or {}).keys())
            if not reported:
                blocks.append(
                    '<div class="scan-point">'
                    f'<div class="scan-pt-head"><strong>{html.escape(label)}</strong>'
                    '<span class="scan-pt-rep">JEOL reported: none (skipped scan)</span></div>'
                    '</div>'
                )
                continue
            fwhm = float(((sp.get("detector_params") or {}).get("fwhm_mn_ka_eV")) or 129.0)
            e, c = load_spectrum(csv_path)
            rep = scan_spectrum(e, c, reported, voltage_kV=voltage, fwhm_mn_eV=fwhm, point=label, file=fname)
            rows: list[str] = []
            real_hits = [f for f in rep.findings if f.confidence in ("HIGH", "MEDIUM")]
            for f in rep.findings:
                cls = {"HIGH": "high", "MEDIUM": "medium"}.get(f.confidence, "artifact")
                lines_str = ", ".join(f"{lf.name} ({lf.sigma:.1f}σ)" for lf in f.lines_detected)
                note_html = f'<span class="scan-note">{html.escape(f.note)}</span>' if f.note else ""
                rows.append(
                    '<div class="scan-hit">'
                    f'<span class="scan-badge {cls}">{html.escape(f.confidence)}</span>'
                    f'<strong>{html.escape(f.element)}</strong> — {html.escape(lines_str)} '
                    f'(χ²/ndf {f.chi2_red_before:.2f} → {f.chi2_red_after:.2f}){note_html}'
                    '</div>'
                )
            if not real_hits:
                rows.insert(0, '<div class="scan-clean">No unquantified elements detected.</div>')
            if rep.artifacts:
                arts = ", ".join(f"{a.label} @ {a.energy_keV:.2f} keV ({a.sigma:.0f}σ)" for a in rep.artifacts)
                rows.append(f'<div class="scan-art">Explained artifacts (not flagged as elements): {html.escape(arts)}</div>')
            rep_list = ", ".join(reported)
            blocks.append(
                '<div class="scan-point">'
                f'<div class="scan-pt-head"><strong>{html.escape(label)}</strong>'
                f'<span class="scan-pt-rep">JEOL reported: {html.escape(rep_list)}</span></div>'
                + "".join(rows)
                + '</div>'
            )
    except Exception:  # noqa: BLE001 - scan is optional and must never fail conversion or leak paths
        return ""
    if not blocks:
        return ""
    extra = f" (first {len(blocks)} of {len(points)} points)" if len(points) > len(blocks) else ""
    return (
        '<div class="scan-card">'
        f'<div class="scan-head">Missed-element &amp; artifact scan (experimental){html.escape(extra)}</div>'
        '<div class="scan-sub">Bounded physical NNLS residual check against JEOL\'s reported elements. '
        'Always verify findings on raw spectra; this check is not part of jeol-sp3-export\'s validation.</div>'
        + "".join(blocks)
        + '</div>'
    )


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
                        report=stdout[-MAX_REPORT_CHARS:],
                        preview=_build_preview(metadata, out) if status != NOT_DECODED else "",
                        scan=_build_scan(metadata, out) if status != NOT_DECODED else "")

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

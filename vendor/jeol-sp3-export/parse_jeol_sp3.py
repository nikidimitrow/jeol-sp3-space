#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""
parse_jeol_sp3.py - isolated, validating exporter for one JEOL Analysis Station
SEM-EDS session (JED-2300 "2003" schema: .asw project, .SP3 point spectra, .BMP image).

The original files are opened strictly read-only (their SHA-256 and mtime are
compared before/after the run). Everything is written to --out:

  P<pt>_<file>.msa        EMSA/MAS spectral data file (ISO 22029), DATATYPE Y
  P<pt>_<file>.csv        channel,energy_keV,counts
  <image>.tif             uncompressed 8-bit greyscale TIFF of the SEM image
  metadata.json           all extracted parameters + SHA-256 of every input
  tree_<file>.json        lossless dump of every TLV record of .asw / .SP3
                          (proved by re-serialising the JSON to the original bytes)
  rsciio_parsejeol_value_node_fix.diff   minimal proposed fix for rosettasciio
  report.txt              copy of the console validation report

Checks. Format and consistency checks (TLV grammar, lossless round-trips,
rosettasciio cross-check, geometry, image, scale bar, counts, exports, read-only
inputs) always run. Checks against values known from outside the files
(acquisition conditions, expected X-ray lines, vendor quantification, marker
positions in a report image) run only with --expect FILE, a JSON expectations
file that is kept with the data, not with this program; without it they are
reported as SKIPPED, never as PASS.

Exit code: 0 = every mandatory check passed, 1 = at least one check failed,
2 = an input could not be decoded safely (unknown tag/marker; offset + hex shown),
a required record or file is missing, a point label cannot be used in a file
name, or the expectations file is invalid.

License
-------
GPL-3.0-or-later. The script imports rosettasciio (GPL-3.0-or-later) and runs a
patched copy of rsciio.jeol._api._parsejeol, so it is a stand-alone GPL program.
The only boundary towards other software are the exported open files
(.msa, .csv, .tif, .json); nothing needs to import this module.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See <https://www.gnu.org/licenses/gpl-3.0.html>.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import difflib
import gc
import hashlib
import importlib.metadata
import inspect
import json
import math
import platform
import re
import struct
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image

import rsciio
import rsciio.jeol
import rsciio.msa
from rsciio.jeol import _api as jeol_api

SCRIPT_VERSION = "1.1.4"
DIFF_NAME = "rsciio_parsejeol_value_node_fix.diff"
TESTED_RSCIIO = "0.16.0"
EXPECT_SCHEMA = "jeol-sp3-export/expect/1"

# --------------------------------------------------------------------------
# Physical reference data and tolerances (no session-specific values here;
# those belong in the --expect file)
# --------------------------------------------------------------------------
# X-ray lines for the energy checks. An EDS detector cannot resolve Ka1/Ka2
# (La1/La2), so the measured peak is the intensity-weighted centroid of the
# components (E keV, relative intensity): energies from the X-Ray Data Booklet
# (LBNL), Table 1-2, after Bearden, Rev. Mod. Phys. 39, 78 (1967);
# I(Ka2)/I(Ka1) = 0.5, I(La2)/I(La1) = 0.11.
# The first component is Ka1 (La1), the default reference of the WARN check.
# An expectations file may override that reference (lines.<name>.ref_keV) and
# may define further lines (lines.<name>.components).
XRAY_LINES = {
    "Si Ka": [(1.73998, 1.0), (1.73938, 0.5)],
    "S Ka": [(2.30784, 1.0), (2.30664, 0.5)],
    "Ca Ka": [(3.69168, 1.0), (3.68809, 0.5)],
    "Ti Ka": [(4.51084, 1.0), (4.50486, 0.5)],
    "Cr Ka": [(5.41472, 1.0), (5.405509, 0.5)],
    "Mn Ka": [(5.89875, 1.0), (5.88765, 0.5)],
    "Fe Ka": [(6.40384, 1.0), (6.39084, 0.5)],
    "Co Ka": [(6.93032, 1.0), (6.9153, 0.5)],
    "Ni Ka": [(7.47815, 1.0), (7.46089, 0.5)],
    "Cu Ka": [(8.04778, 1.0), (8.02783, 0.5)],
    "Zn Ka": [(8.63886, 1.0), (8.61578, 0.5)],
    "As Ka": [(10.54372, 1.0), (10.50799, 0.5)],
    "Ag La": [(2.98431, 1.0), (2.97821, 0.11)],
    "Sn La": [(3.44398, 1.0), (3.43542, 0.11)],
    "Au La": [(9.7133, 1.0), (9.628, 0.11)],
    "Pb La": [(10.5515, 1.0), (10.4495, 0.11)],
}
# Energy criterion:
#   mandatory  |E_meas - Ka1/Ka2 (La1/La2) centroid| <= 20 eV (= 2 channels at
#              10 eV/ch; FWHM is 90-180 eV). The centroid is what an EDS
#              detector measures and what JEOL's own line library inside the
#              .SP3 (Match/<El>/LineInfo) uses;
#   mandatory  fitted peak channel within +-1 ch of the vendor's automatic peak
#              search stored in the file (PeakTable/<n>/Pos);
#   WARN only  |E_meas - Ka1 (La1) reference| > 20 eV (Ka2 alone pulls the
#              centroid below Ka1, e.g. by 12 eV for As Ka).
DELTA_E_TOL_EV = 20.0
MATCH_WINDOW_EV = 60.0     # search window around a reference line
PEAKTABLE_TOL_CH = 1.0
PEAKTABLE_SEARCH_CH = 3

# Tolerances of the comparisons against the expectations file.
WD_TOL_MM = 0.5            # displayed WD is an integer, .asw WorkD a float32
TIME_TOL_S = 0.005         # LiveTime/RealTime are printed with 2 decimals
DEAD_TOL_PCT = 0.005
RATE_TOL_CPS = 0.5
QUANT_TOL_PCT = 0.0051     # vendor mass % printed with 2 decimals

# Small line library used only to label the detected peaks (keV).
LINE_LIBRARY = {
    "C Ka": 0.277, "O Ka": 0.525, "Fe La": 0.705, "Cu La": 0.930, "Na Ka": 1.041, "Mg Ka": 1.254,
    "As La": 1.282, "Al Ka": 1.487, "Si Ka": 1.740, "S Ka": 2.307, "S Kb": 2.464, "Ag Ll": 2.634,
    "Ag La": 2.984, "Ag Lb1": 3.151, "Ag Lb2": 3.348, "K Ka": 3.314, "Sn La": 3.444, "Ag Lg1": 3.520,
    "Sb La": 3.604, "Ca Ka": 3.692, "Te La": 3.768, "Sb Lb1": 3.844, "Sb Lb2": 4.101, "Sb Lg1": 4.348,
    "Ti Ka": 4.511, "Cr Ka": 5.415, "Mn Ka": 5.899, "Fe Ka": 6.404, "Co Ka": 6.930,
    "Fe Kb": 7.058, "Ni Ka": 7.478, "Cu Ka": 8.048, "Zn Ka": 8.639, "Cu Kb": 8.905, "Au La": 9.713,
    "As Ka": 10.544, "As Kb": 11.726,
}
SI_KA = 1.740

MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

LOG: list[str] = []


def log(msg: str = "") -> None:
    print(msg)
    LOG.append(msg)


# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------
def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(in_dir: Path) -> dict:
    snap = {}
    for p in sorted(in_dir.rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[p.relative_to(in_dir).as_posix()] = {
                "sha256": sha256_file(p), "bytes": st.st_size, "mtime_ns": st.st_mtime_ns}
    return snap


def hexdump(buf: bytes, start: int, length: int = 48) -> str:
    start = max(0, start)
    end = min(len(buf), start + length)
    out = []
    for p in range(start, end, 16):
        chunk = buf[p:min(p + 16, end)]
        hx = " ".join(f"{b:02x}" for b in chunk)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        out.append(f"      {p:#08x}: {hx:<47}  {asc}")
    return "\n".join(out)


def f32(v) -> float:
    """Shortest decimal that round-trips the float32 value (0.10000000149011612 -> 0.1)."""
    return float(np.format_float_positional(np.float32(v), unique=True, trim="-"))


def table(headers, rows, right=()):
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))

    def fmt(r):
        return "  ".join((c.rjust(w) if i in right else c.ljust(w))
                         for i, (c, w) in enumerate(zip(r, widths))).rstrip()
    log("  " + fmt(headers))
    log("  " + "  ".join("-" * w for w in widths))
    for r in rows:
        log("  " + fmt(r))


@dataclass
class Check:
    group: str
    name: str
    expected: str
    observed: str
    status: str
    note: str = ""


class Checks:
    def __init__(self):
        self.items: list[Check] = []

    def add(self, group, name, expected, observed, ok, note="", mandatory=True) -> bool:
        st = "PASS" if ok else ("FAIL" if mandatory else "WARN")
        self.items.append(Check(group, name, str(expected), str(observed), st, note))
        return bool(ok)

    def skip(self, group, name, observed, reason):
        """An expectation-based check that could not run: never counted as PASS."""
        self.items.append(Check(group, name, f"({reason})", str(observed), "SKIPPED"))

    def info(self, group, name, observed, note=""):
        self.items.append(Check(group, name, "", str(observed), "INFO", note))

    def show(self, group):
        rows = [[c.status, c.name, c.expected, c.observed, c.note]
                for c in self.items if c.group == group]
        if rows:
            table(["status", "check", "expected / reference", "parsed / measured", "note"], rows)

    def count(self, status):
        return sum(1 for c in self.items if c.status == status)


def section(title):
    log("")
    log("=" * 100)
    log(title)
    log("=" * 100)


# --------------------------------------------------------------------------
# Expectations file (--expect): values known from outside the session files
# --------------------------------------------------------------------------
class ExpectError(Exception):
    pass


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_str(v):
    return isinstance(v, str)


def _num_list(n):
    return lambda v: isinstance(v, list) and len(v) == n and all(_is_num(x) for x in v)


def _str_list(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _date(v):
    return isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) is not None


EXPECT_ACQUISITION = {
    "voltage_kV": (_is_num, "number"), "wd_mm": (_is_num, "number"), "mag": (_is_int, "integer"),
    "pixels": (lambda v: isinstance(v, list) and len(v) == 2 and all(_is_int(x) and x > 0 for x in v),
               "[width, height]"),
    "process_time": (_is_str, "string"), "date": (_date, "'YYYY-MM-DD'"), "instrument": (_is_str, "string"),
    "live_time_s": (_is_num, "number"), "real_time_s": (_is_num, "number"),
    "dead_time_pct": (_is_num, "number"), "count_rate_cps": (_is_num, "number"),
}
EXPECT_SPECTRUM = {
    "lines": (_str_list, "list of line names"),
    "two_strongest": (lambda v: _str_list(v) and len(v) == 2, "list of 2 line names"),
    "quant_mass_pct": (lambda v: isinstance(v, dict) and all(_is_num(x) for x in v.values()),
                       "{element: mass %}"),
}
EXPECT_MARKER = {
    "file": (_is_str, "file name relative to the input folder"),
    "window_half_px": (lambda v: _is_int(v) and v > 0, "positive integer"),
    "max_offset_px": (_is_num, "number"), "max_spread_px": (_is_num, "number"),
}
ACQ_LTRTDTCR = ("live_time_s", "real_time_s", "dead_time_pct", "count_rate_cps")


def _check_keys(d, spec, where, required=()):
    if not isinstance(d, dict):
        raise ExpectError(f"{where}: must be an object")
    unknown = sorted(set(d) - set(spec))
    if unknown:
        raise ExpectError(f"{where}: unknown key(s) {unknown}; allowed: {sorted(spec)}")
    for k in required:
        if k not in d:
            raise ExpectError(f"{where}: missing key {k!r}")
    for k, v in d.items():
        ok, what = spec[k]
        if not ok(v):
            raise ExpectError(f"{where}.{k}: expected {what}, got {v!r}")


def load_expectations(path: Path) -> dict:
    raw = path.read_bytes()
    try:
        d = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ExpectError(f"not valid UTF-8 JSON: {e}") from None
    top = {"schema": (lambda v: v == EXPECT_SCHEMA, repr(EXPECT_SCHEMA)), "description": (_is_str, "string"),
           "acquisition": (lambda v: True, ""), "lines": (lambda v: True, ""), "spectra": (lambda v: True, ""),
           "marker_image": (lambda v: True, ""), "quant_tolerance_pct": (_is_num, "number")}
    _check_keys(d, top, "expectations", required=("schema",))
    _check_keys(d.get("acquisition", {}), EXPECT_ACQUISITION, "acquisition")
    lines = d.get("lines", {})
    if not isinstance(lines, dict):
        raise ExpectError("lines: must be an object")
    for name, ld in lines.items():
        _check_keys(ld, {"ref_keV": (_is_num, "number"),
                         "components": (lambda v: isinstance(v, list) and v and all(_num_list(2)(c) and c[1] > 0
                                                                                   for c in v),
                                        "list of [energy_keV, relative_intensity]")}, f"lines.{name}")
        if name not in XRAY_LINES and "components" not in ld:
            raise ExpectError(f"lines.{name}: not a built-in line {sorted(XRAY_LINES)}; give 'components'")
    spectra = d.get("spectra", {})
    if not isinstance(spectra, dict):
        raise ExpectError("spectra: must be an object keyed by .SP3 file name")
    for fname, sd in spectra.items():
        _check_keys(sd, EXPECT_SPECTRUM, f"spectra.{fname}")
        for ln in sd.get("lines", []) + sd.get("two_strongest", []):
            if ln not in XRAY_LINES and ln not in lines:
                raise ExpectError(f"spectra.{fname}: line {ln!r} is neither built in nor defined under 'lines'")
    if "marker_image" in d:
        _check_keys(d["marker_image"], EXPECT_MARKER, "marker_image", required=tuple(EXPECT_MARKER))
        mf = Path(d["marker_image"]["file"])
        if mf.is_absolute() or ".." in mf.parts:
            raise ExpectError("marker_image.file: must be a plain path relative to the input folder")
    d["_file"] = path.name
    d["_sha256"] = sha256_bytes(raw)
    return d


def line_table(expect: dict | None) -> dict:
    """Built-in lines, overridden/extended by the expectations file."""
    tbl = {k: {"ref": comps[0][0], "components": list(comps)} for k, comps in XRAY_LINES.items()}
    for name, ld in (expect or {}).get("lines", {}).items():
        e = tbl.setdefault(name, {})
        if "components" in ld:
            e["components"] = [tuple(c) for c in ld["components"]]
            e["ref"] = e["components"][0][0]
        if "ref_keV" in ld:
            e["ref"] = ld["ref_keV"]
    for e in tbl.values():
        w = sum(i for _, i in e["components"])
        e["blend"] = sum(en * i for en, i in e["components"]) / w
    return tbl


# --------------------------------------------------------------------------
# Strict, lossless parser for the JEOL "2003" TLV record tree (.asw, .SP3)
# --------------------------------------------------------------------------
# File layout (established from the bytes, see README in metadata.json):
#   root record   = int32 key_len | key | int32 type | int32 nbytes | value
#   child record  = 0x01 | int32 key_len | key | int32 type | int32 nbytes | value
#   every record  is followed by its child records and closed by 0xFF.
# .asw root: key "" (12 zero bytes = what rsciio treats as "magic 0" + skip 12)
# .SP3 root: key "EDS\0", type 0, nbytes 0 (the 16-byte "header").
TLV_TYPES = {
    0: ("container", None),
    1: ("uint8", "<u1"), 2: ("uint16", "<u2"), 3: ("int32", "<i4"),
    4: ("float32", "<f4"), 5: ("float64", "<f8"),
    6: ("uint8[]", "<u1"), 7: ("uint16[]", "<u2"), 8: ("int32[]", "<i4"),
    9: ("float32[]", "<f4"), 10: ("float64[]", "<f8"),
    11: ("bool", "|b1"), 12: ("string", None),
}
# codes actually seen (and cross-checked against rsciio) in real instrument
# files; any other code is decoded only if listed above and is reported.
VERIFIED_TYPE_CODES = {0, 2, 3, 4, 5, 7, 8, 9, 10, 11, 12}


class OutputNameError(Exception):
    pass


WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"{d}{i}" for d in ("COM", "LPT") for i in range(1, 10))}


def output_path(out_dir: Path, name: str) -> Path:
    """Path of an output file directly inside out_dir, or OutputNameError.

    Parts of the names come from the input files (point labels are free text), so
    a name must be a plain file name on Windows, Linux and macOS alike: no path
    separators, no ':' (drive or NTFS alternate data stream), no device names.
    An existing link that leads out of out_dir is refused too.
    """
    bad = sorted({c for c in name if c in '<>:"/\\|?*' or ord(c) < 32 or ord(c) == 127})
    if bad:
        raise OutputNameError("contains " + " ".join(repr(c) for c in bad))
    if not name or name[-1] in ". ":
        raise OutputNameError("is empty or ends with a dot or a space")
    if name.split(".")[0].rstrip().upper() in WINDOWS_DEVICES:
        raise OutputNameError("is a Windows device name")
    if len(name.encode("utf-8", "surrogatepass")) > 255:
        raise OutputNameError("is longer than 255 bytes")
    path = out_dir / name
    if path.resolve().parent != out_dir.resolve():
        raise OutputNameError("leads out of the output folder")
    return path


class TLVFormatError(Exception):
    def __init__(self, msg, buf, offset, suggestion=""):
        self.offset = offset
        self.msg = msg
        self.hex = hexdump(buf, offset - 16, 64)
        self.suggestion = suggestion
        text = f"{msg} at offset {offset:#08x}\n{self.hex}"
        if suggestion:
            text += f"\n      suggestion: {suggestion}"
        super().__init__(text)


@dataclass(eq=False)
class Node:
    name: str
    name_raw: bytes
    type_code: int
    offset: int
    value_offset: int
    nbytes: int
    raw: bytes
    value: object = None
    codec: str = ""
    children: list = field(default_factory=list)
    parent: "Node | None" = field(default=None, repr=False)
    path: str = ""
    end: int = 0

    @property
    def kind(self):
        return TLV_TYPES[self.type_code][0]

    @property
    def dtype(self):
        return TLV_TYPES[self.type_code][1]

    def child(self, name):
        hits = [c for c in self.children if c.name == name]
        if len(hits) != 1:
            raise KeyError(f"{self.path or '<root>'}/{name}: {len(hits)} records")
        return hits[0]

    def has(self, path):
        try:
            self.at(path)
            return True
        except KeyError:
            return False

    def at(self, path):
        n = self
        for part in path.split("/"):
            n = n.child(part)
        return n

    def scalar(self):
        if isinstance(self.value, np.ndarray) and self.value.size == 1:
            return self.value[0].item()
        raise ValueError(f"{self.path}: not a scalar ({self.kind})")

    @property
    def text(self):
        if self.kind != "string":
            raise ValueError(f"{self.path}: not a string")
        return self.value if isinstance(self.value, str) else "\x00".join(self.value)

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()


def _decode_bytes(b: bytes):
    for codec in ("ascii", "utf-8", "shift_jis"):
        try:
            return b.decode(codec), codec
        except UnicodeDecodeError:
            pass
    return b.decode("latin-1"), "latin-1"


def _decode_string(raw: bytes):
    parts = raw.rstrip(b"\x00").split(b"\x00")
    dec = [_decode_bytes(p) for p in parts]
    order = ["ascii", "utf-8", "shift_jis", "latin-1"]
    codec = max((c for _, c in dec), key=order.index)
    vals = [s for s, _ in dec]
    return (vals[0] if len(vals) == 1 else vals), codec


def _need(buf, pos, n, what):
    if pos + n > len(buf):
        raise TLVFormatError(f"truncated {what} (need {n} bytes)", buf, pos)


def parse_tlv(buf: bytes, warnings: list) -> Node:
    root, pos = _parse_record(buf, 0, False, None, warnings)
    if pos != len(buf):
        raise TLVFormatError(f"{len(buf) - pos} trailing byte(s) after the root record", buf, pos)
    return root


def _parse_record(buf, pos, marker, parent, warnings):
    start = pos
    if marker:
        pos += 1
    _need(buf, pos, 4, "key length")
    (name_len,) = struct.unpack_from("<i", buf, pos)
    pos += 4
    if not 0 <= name_len <= 1024:
        raise TLVFormatError(f"implausible key length {name_len}", buf, start)
    _need(buf, pos, name_len + 8, "key + type/length words")
    name_raw = bytes(buf[pos:pos + name_len])
    pos += name_len
    type_code, nbytes = struct.unpack_from("<ii", buf, pos)
    pos += 8
    name, _ = _decode_bytes(name_raw.rstrip(b"\x00"))
    path = (f"{parent.path}/{name}" if parent is not None and parent.path else name) if parent else ""
    if type_code not in TLV_TYPES:
        jt = jeol_api.jTYPE.get(type_code)
        raise TLVFormatError(
            f"UNKNOWN value type code {type_code} in record {path!r} ({nbytes} value bytes)", buf, start,
            suggestion=(f"rsciio jTYPE maps it to {jt!r}; " if jt else "not in rsciio jTYPE either; ")
            + "confirm the item size from a record with a known element count (e.g. NumCH) "
              "and add the code to TLV_TYPES - do not skip it")
    if nbytes < 0:
        raise TLVFormatError(f"negative value length {nbytes} in record {path!r}", buf, start)
    _need(buf, pos, nbytes, f"value of {path!r}")
    value_offset = pos
    raw = bytes(buf[pos:pos + nbytes])
    pos += nbytes
    node = Node(name, name_raw, type_code, start, value_offset, nbytes, raw, parent=parent, path=path)
    if type_code not in VERIFIED_TYPE_CODES:
        warnings.append(f"type code {type_code} ({node.kind}) not verified on reference data: "
                        f"record {path!r} at {start:#08x}\n{hexdump(buf, start, 48)}")
    kind, dtype = TLV_TYPES[type_code]
    if kind == "container":
        if nbytes:
            raise TLVFormatError(f"container record {path!r} carries {nbytes} value bytes", buf, start)
    elif kind == "string":
        node.value, node.codec = _decode_string(raw)
        if node.codec == "latin-1":
            warnings.append(f"string in {path!r} at {start:#08x} is not ASCII/UTF-8/Shift-JIS "
                            f"(kept as raw bytes): {raw.hex(' ')}")
    else:
        itemsize = np.dtype(dtype).itemsize
        if nbytes % itemsize:
            raise TLVFormatError(f"{nbytes} value bytes of {path!r} not a multiple of "
                                 f"{dtype} item size {itemsize}", buf, value_offset)
        if dtype == "|b1":
            u = np.frombuffer(raw, np.uint8)
            if np.any(u > 1):
                raise TLVFormatError(f"bool record {path!r} holds a byte other than 0/1", buf, value_offset)
            node.value = u.astype(bool)
        else:
            node.value = np.frombuffer(raw, np.dtype(dtype)).copy()
    while True:
        if pos >= len(buf):
            raise TLVFormatError(f"end of file inside record {path!r} (missing 0xFF)", buf, len(buf) - 1)
        m = buf[pos]
        if m == 0x01:
            ch, pos = _parse_record(buf, pos, True, node, warnings)
            node.children.append(ch)
        elif m == 0xFF:
            pos += 1
            break
        else:
            raise TLVFormatError(
                f"UNKNOWN record marker 0x{m:02x} inside {path or '<root>'!r} "
                "(known: 0x01 = child record, 0xFF = end of record)", buf, pos,
                suggestion="the previous record's length word is probably not a byte count for this "
                           "type, or this file uses a different marker; inspect the bytes above")
    node.end = pos
    names = [c.name for c in node.children]
    dups = sorted({n for n in names if names.count(n) > 1})
    if dups:
        warnings.append(f"duplicate sibling keys under {path or '<root>'!r}: {dups} "
                        "(kept in order in tree JSON; a dict-based reader would lose data)")
    return node, pos


def _value_bytes(node: Node) -> bytes:
    """Re-encode the *decoded* value (proves the typed decoding is lossless)."""
    if node.kind == "container":
        return b""
    if node.kind == "string":
        return node.raw
    arr = np.asarray(node.value)
    if node.dtype == "|b1":
        return arr.astype(np.uint8).tobytes()
    return arr.astype(np.dtype(node.dtype)).tobytes()


def serialize(node: Node, marker=False, out=None) -> bytes:
    top = out is None
    out = bytearray() if top else out
    if marker:
        out += b"\x01"
    out += struct.pack("<i", len(node.name_raw)) + node.name_raw
    vb = _value_bytes(node)
    out += struct.pack("<ii", node.type_code, len(vb)) + vb
    for c in node.children:
        serialize(c, True, out)
    out += b"\xff"
    return bytes(out) if top else b""


def string_roundtrip_ok(node: Node) -> bool:
    vals = [node.value] if isinstance(node.value, str) else node.value
    enc = b"\x00".join(v.encode(node.codec) for v in vals)
    return len(enc) <= len(node.raw) and enc + b"\x00" * (len(node.raw) - len(enc)) == node.raw


def node_to_json(n: Node) -> dict:
    d = {"name": n.name, "offset": n.offset, "type": n.type_code, "kind": n.kind}
    if n.name_raw != n.name.encode("utf-8") + b"\x00":
        d["name_raw_hex"] = n.name_raw.hex()
    if n.kind == "string":
        d["value"] = n.value
        d["raw_hex"] = n.raw.hex()
    elif n.kind != "container":
        arr = n.value
        d["dtype"] = n.dtype
        d["count"] = int(arr.size)
        if arr.dtype.kind == "f" and not np.all(np.isfinite(arr)):
            d["value_hex"] = n.raw.hex()
        else:
            v = arr.tolist()
            d["value"] = v[0] if arr.size == 1 else v
    if n.children:
        d["children"] = [node_to_json(c) for c in n.children]
    return d


def json_to_bytes(d: dict, marker=False, out=None) -> bytes:
    top = out is None
    out = bytearray() if top else out
    name_raw = bytes.fromhex(d["name_raw_hex"]) if "name_raw_hex" in d else d["name"].encode("utf-8") + b"\x00"
    if d["kind"] == "container":
        vb = b""
    elif d["kind"] == "string":
        vb = bytes.fromhex(d["raw_hex"])
    elif "value_hex" in d:
        vb = bytes.fromhex(d["value_hex"])
    elif d["count"] == 0:
        vb = b""
    else:
        vb = np.asarray(d["value"], dtype=np.dtype(d["dtype"])).reshape(-1).tobytes()
    if marker:
        out += b"\x01"
    out += struct.pack("<i", len(name_raw)) + name_raw + struct.pack("<ii", d["type"], len(vb)) + vb
    for c in d.get("children", []):
        json_to_bytes(c, True, out)
    out += b"\xff"
    return bytes(out) if top else b""


def py_value(n: Node, big=16):
    """Compact JSON-able value: float32 as shortest decimal, big arrays summarised."""
    if n.kind == "string":
        return n.value
    arr = n.value
    conv = (lambda v: f32(v)) if arr.dtype == np.float32 else (lambda v: v.item())
    if arr.size == 1:
        return conv(arr[0])
    if arr.size <= big:
        return [conv(v) for v in arr]
    return {"array": n.kind, "dtype": arr.dtype.str, "count": int(arr.size),
            "min": arr.min().item(), "max": arr.max().item(), "sum": arr.sum().item(),
            "file_offset": n.value_offset, "sha256_of_bytes": sha256_bytes(n.raw)}


def flat_fields(root: Node, big=16) -> dict:
    return {n.path: py_value(n, big) for n in root.walk() if n is not root and n.kind != "container"}


# --------------------------------------------------------------------------
# rosettasciio comparison helpers
# --------------------------------------------------------------------------
EMPTY = "<empty>"

PATCH_ANCHOR = (
    "            else:\n"
    "                tmp_dict = tmp_dict[kwrd]\n")
PATCH_REPLACEMENT = (
    "            else:\n"
    "                if not isinstance(tmp_dict[kwrd], dict):\n"
    "                    # JED2003spc (.SP3): a record may carry a value AND own\n"
    "                    # child records (e.g. Match/<El> = Z, Quant/<El>,\n"
    "                    # DigData -> Weight): keep the value under \"value\".\n"
    "                    _pos = fd.tell()\n"
    "                    _has_children = fd.read(1) == b\"\\x01\"\n"
    "                    fd.seek(_pos)\n"
    "                    if _has_children:\n"
    "                        tmp_dict[kwrd] = {\"value\": tmp_dict[kwrd]}\n"
    "                tmp_dict = tmp_dict[kwrd]\n")


def build_patched_parsejeol():
    src = inspect.getsource(jeol_api._parsejeol)
    if src.count(PATCH_ANCHOR) != 1:
        raise RuntimeError("patch anchor not found exactly once in rsciio _parsejeol "
                           f"(rsciio {rsciio.__version__}; tested with {TESTED_RSCIIO})")
    ns = {"np": np, "jTYPE": jeol_api.jTYPE, "_decode": jeol_api._decode}
    exec(compile(src.replace(PATCH_ANCHOR, PATCH_REPLACEMENT),
                 "<rsciio._parsejeol + JED2003spc value-node fix>", "exec"), ns)
    return ns["_parsejeol"]


def patch_diff() -> str:
    src_file = Path(inspect.getsourcefile(jeol_api))
    full = src_file.read_text(encoding="utf-8")
    if full.count(PATCH_ANCHOR) != 1:
        raise RuntimeError("patch anchor not unique in rsciio/jeol/_api.py")
    new = full.replace(PATCH_ANCHOR, PATCH_REPLACEMENT)
    return "".join(difflib.unified_diff(full.splitlines(True), new.splitlines(True),
                                        "a/rsciio/jeol/_api.py", "b/rsciio/jeol/_api.py"))


def _rsciio_key(name_raw: bytes) -> str:
    kwrd = name_raw.rstrip(b"\x00")
    if kwrd == b"\xce\xdf\xb0\xc4":
        return "Port"
    if kwrd and kwrd[-1] == 222:
        return jeol_api._decode(kwrd[:-1])
    return jeol_api._decode(kwrd)


def _rsciio_value(n: Node):
    if n.kind == "string":
        v = jeol_api._decode(n.raw.rstrip(b"\x00")).split("\x00")
    else:
        v = n.value
    return v[0] if len(v) == 1 else v


def flatten_strict_as_rsciio(node: Node, prefix=()):
    """Flatten the strict tree exactly the way (patched) _parsejeol nests it."""
    out = {}
    for c in node.children:
        name = _rsciio_key(c.name_raw)
        if c.type_code == 0:
            key = prefix + (name,)
            sub = flatten_strict_as_rsciio(c, key)
            out.update(sub if sub else {key: EMPTY})
            continue
        val = _rsciio_value(c)
        if name[-5:-1] == "PAGE":
            key = prefix + (f"{name}_{val}",)
            sub = flatten_strict_as_rsciio(c, key)
            out.update(sub if sub else {key: EMPTY})
        elif name == "Limits":
            out[prefix + (name,)] = "<dropped by rsciio>"
        elif name in ("CountRate", "DeadTime") or c.type_code == 14:
            out[prefix + (name, "index" if c.type_code == 14 else "value")] = val
            out.update(flatten_strict_as_rsciio(c, prefix + (name,)))
        elif c.children:
            out[prefix + (name, "value")] = val
            out.update(flatten_strict_as_rsciio(c, prefix + (name,)))
        else:
            out[prefix + (name,)] = val
    return out


def flatten_dict(d, prefix=()):
    out = {}
    for k, v in d.items():
        key = prefix + (k,)
        if isinstance(v, dict):
            sub = flatten_dict(v, key)
            out.update(sub if sub else {key: EMPTY})
        else:
            out[key] = v
    return out


def same_value(a, b) -> bool:
    if isinstance(a, (list, str)) or isinstance(b, (list, str)):
        return a == b
    aa, bb = np.asarray(a), np.asarray(b)
    if aa.dtype != bb.dtype or aa.shape != bb.shape:
        return False
    return bool(np.array_equal(aa, bb, equal_nan=aa.dtype.kind == "f"))


def compare_trees(strict_root: Node, rsciio_tree: dict):
    a = flatten_strict_as_rsciio(strict_root)
    b = flatten_dict(rsciio_tree)
    keys = set(a) | set(b)
    bad = [k for k in sorted(keys, key=str) if k not in a or k not in b or not same_value(a[k], b[k])]
    return len(keys), bad


# --------------------------------------------------------------------------
# Images
# --------------------------------------------------------------------------
def read_bmp8(path: Path):
    b = path.read_bytes()
    if b[:2] != b"BM":
        raise ValueError(f"{path.name}: not a BMP")
    file_size, _r1, _r2, off = struct.unpack_from("<IHHI", b, 2)
    (hsize, w, h, planes, bpp, comp, isize, xppm, yppm, clr_used, _clr_imp) = struct.unpack_from("<IiiHHIIiiII", b, 14)
    info = {"file_size_field": file_size, "pixel_offset": off, "header_size": hsize, "width": w, "height": h,
            "planes": planes, "bits_per_pixel": bpp, "compression": comp, "image_size_field": isize,
            "x_pixels_per_m": xppm, "y_pixels_per_m": yppm, "colors_used": clr_used,
            "row_order": "bottom-up" if h > 0 else "top-down"}
    if hsize != 40 or planes != 1 or bpp != 8 or comp != 0:
        raise ValueError(f"{path.name}: unsupported BMP variant {info}")
    ncol = clr_used or 256
    pal = np.frombuffer(b, np.uint8, ncol * 4, 14 + hsize).reshape(ncol, 4)  # B,G,R,0
    stride = ((w * bpp + 31) // 32) * 4
    if off + stride * abs(h) != len(b):
        raise ValueError(f"{path.name}: size mismatch ({off}+{stride}*{abs(h)} != {len(b)})")
    idx = np.frombuffer(b, np.uint8, stride * abs(h), off).reshape(abs(h), stride)[:, :w]
    if h > 0:
        idx = idx[::-1]
    grey_pal = bool(np.all(pal[:, 0] == pal[:, 1]) and np.all(pal[:, 1] == pal[:, 2]))
    identity = grey_pal and bool(np.all(pal[:, 2] == np.arange(ncol)))
    info.update(palette_entries=ncol, palette_greyscale=grey_pal, palette_identity=identity)
    if not grey_pal:
        raise ValueError(f"{path.name}: palette is not greyscale")
    return np.ascontiguousarray(pal[idx, 2]), info


def find_scale_bar(img: np.ndarray):
    """Longest horizontal run of the brightest level, repeated on consecutive rows."""
    level = int(img.max())
    runs = []
    for y in range(img.shape[0]):
        row = img[y] == level
        best, cur, bx = 0, 0, 0
        for x, v in enumerate(row):
            cur = cur + 1 if v else 0
            if cur > best:
                best, bx = cur, x - cur + 1
        runs.append((best, bx))
    groups, cur = [], None
    for y, (ln, x0) in enumerate(runs):
        if ln >= 50 and cur and cur["len"] == ln and cur["x0"] == x0 and cur["y1"] == y - 1:
            cur["y1"] = y
        elif ln >= 50:
            cur = {"len": ln, "x0": x0, "y0": y, "y1": y}
            groups.append(cur)
        else:
            cur = None
    if not groups:
        return None
    g = max(groups, key=lambda g: (g["len"], g["y1"] - g["y0"]))
    return {"length_px": g["len"], "x0": g["x0"], "x1": g["x0"] + g["len"] - 1,
            "y0": g["y0"], "y1": g["y1"], "grey_level": level}


def measure_marker(rgb: np.ndarray, x: float, y: float, half: int):
    """Centre of a magenta '+' marker near (x, y) in a report image (window +-half px)."""
    r, g, b = (rgb[..., i].astype(int) for i in range(3))
    m = ((r > 150) & (b > 150) & (g < 120)).astype(float)
    xi, yi = int(round(x)), int(round(y))
    win = m[yi - half:yi + half + 1, xi - half:xi + half + 1]
    rows, cols = win.sum(1), win.sum(0)
    if rows.max() < 5 or cols.max() < 5:
        return None
    ry = np.where(rows >= 0.6 * rows.max())[0]
    cx = np.where(cols >= 0.6 * cols.max())[0]
    return xi - half + cx.mean(), yi - half + ry.mean()


# --------------------------------------------------------------------------
# Side-car text files written by the SEM (img.txt)
# --------------------------------------------------------------------------
def parse_jeol_txt(path: Path) -> dict:
    raw = path.read_bytes()
    try:
        txt = raw.decode("cp932")
    except UnicodeDecodeError:
        txt = raw.decode("latin-1")
    d = {}
    for line in txt.splitlines():
        m = re.match(r"^\${1,2}([A-Z0-9_]+)\s?(.*)$", line)
        if m:
            d[m.group(1)] = m.group(2).strip()
    return d


def num(s):
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s or "")
    return float(m.group()) if m else None


# --------------------------------------------------------------------------
# Spectrum analysis
# --------------------------------------------------------------------------
def smooth(y, sigma=2.0):
    half = int(4 * sigma)
    x = np.arange(-half, half + 1)
    k = np.exp(-0.5 * (x / sigma) ** 2)
    return np.convolve(y, k / k.sum(), mode="same")


def refine_peak(y, i, li, ri):
    """Weighted log-parabola (Gaussian) fit of the net counts above half maximum."""
    ch = np.arange(li, ri + 1)
    bl, br = y[max(li - 1, 0):li + 2].mean(), y[ri - 1:ri + 2].mean()
    net = y[li:ri + 1] - (bl + (br - bl) * (ch - li) / (ri - li))
    k0 = i - li
    lo, hi = max(k0 - 2, 0), min(k0 + 3, net.size)
    k0 = lo + int(np.argmax(net[lo:hi]))
    top = net[k0]
    if top <= 0:
        return float(i), None, False
    a = b = k0
    while a - 1 >= 0 and net[a - 1] >= 0.5 * top:
        a -= 1
    while b + 1 < net.size and net[b + 1] >= 0.5 * top:
        b += 1
    if b - a + 1 < 3 or np.any(net[a:b + 1] <= 0):
        return float(ch[k0]), None, False
    x = (ch[a:b + 1] - ch[k0]).astype(float)
    v = net[a:b + 1]
    w = np.sqrt(v)
    A = np.vstack([x * x, x, np.ones_like(x)]).T * w[:, None]
    (qa, qb, _), *_ = np.linalg.lstsq(A, np.log(v) * w, rcond=None)
    if qa >= 0:
        return float(ch[k0]), None, False
    mu = ch[k0] - qb / (2 * qa)
    if abs(mu - ch[k0]) > (b - a + 1):
        return float(ch[k0]), None, False
    return float(mu), math.sqrt(-1.0 / (2 * qa)), True


def detect_peaks(counts, coef_a, coef_b, emin=0.15, nsig=5.0, rel=0.002, W=30):
    y = counts.astype(np.float64)
    s = smooth(y)
    n = y.size
    energy = coef_a * np.arange(n) + coef_b
    cands = []
    for i in range(W, n - W):
        if energy[i] < emin or s[i] <= 0 or s[i] < s[i - 4:i + 5].max() or s[i] == s[i - 1]:
            continue
        li = i - W + int(np.argmin(s[i - W:i - 3]))
        ri = i + 4 + int(np.argmin(s[i + 4:i + W + 1]))
        bg = s[li] + (s[ri] - s[li]) * (i - li) / (ri - li)
        net = s[i] - bg
        if net > nsig * math.sqrt(max(bg, 1.0)):
            cands.append((i, net, bg, li, ri))
    if not cands:
        return []
    top = max(c[1] for c in cands)
    peaks = []
    for i, net, bg, li, ri in sorted(cands, key=lambda c: -c[1]):
        if net < rel * top:
            continue
        mu, sig, ok = refine_peak(y, i, li, ri)
        if any(abs(mu - q["ch"]) < 3.0 for q in peaks):
            continue  # shoulder of a stronger peak that refined onto the same centroid
        peaks.append({"ch_max": i, "ch": mu, "E_keV": coef_a * mu + coef_b,
                      "fwhm_eV": (2.3548200450309493 * sig * coef_a * 1e3) if sig else None,
                      "net_height": net, "background": bg,
                      "significance_sigma": net / math.sqrt(max(bg, 1.0)), "gauss_fit": ok,
                      "rel_height_pct": 100.0 * net / top})
    peaks.sort(key=lambda p: -p["net_height"])
    for p in peaks:
        p["label"] = label_peak(p["E_keV"], peaks, p["net_height"])
    return peaks


def label_peak(e, peaks, net_height=None):
    name, de = min(((k, abs(v - e)) for k, v in LINE_LIBRARY.items()), key=lambda t: t[1])
    strong = [p for p in peaks[:4] if net_height is None or p["net_height"] >= 10.0 * net_height]
    sum_de = min((abs(p1["E_keV"] + p2["E_keV"] - e) for p1 in strong for p2 in strong), default=float("inf"))
    # A weak peak that matches the sum of two much stronger peaks closer than any library line
    # (for example S Ka + Fe La = 3.013 keV vs Ag La 2.984 keV) is a pile-up peak.
    if net_height is not None and sum_de <= 0.025 and sum_de < de:
        return "sum peak"
    if de <= 0.040:
        return name
    if sum_de <= 0.050:
        return "sum peak"
    for k, v in LINE_LIBRARY.items():
        if v > SI_KA + 0.1 and abs(v - SI_KA - e) <= 0.040:
            return f"Si-escape of {k}"
    strong_any = [p for p in peaks[:3]]
    for p1 in strong_any:
        for p2 in strong_any:
            if abs(p1["E_keV"] + p2["E_keV"] - e) <= 0.050:
                return "sum peak"
    return "?"


# --------------------------------------------------------------------------
# Writers
# --------------------------------------------------------------------------
def ascii_text(text, limit=None) -> str:
    r"""Text for an .msa header: the format is ASCII, so other characters become \xNN, \uNNNN or \UNNNNNNNN.

    The result is cut after at most limit characters, but never inside an escape.
    The original text stays in metadata.json and in the record trees.
    """
    out = ""
    for c in str(text):
        c = c.encode("ascii", "backslashreplace").decode("ascii")
        if limit is not None and len(out) + len(c) > limit:
            break
        out += c
    return out


def write_msa(path: Path, counts, coef_a, coef_b, hdr: dict, user: dict):
    lines = []

    def kw(k, v, limit=None):
        lines.append(f"#{k:<12}: {ascii_text(v, limit)}")
    kw("FORMAT", "EMSA/MAS Spectral Data File")
    kw("VERSION", "1.0")
    kw("TITLE", hdr["title"], 64)
    kw("DATE", hdr["date"])
    kw("TIME", hdr["time"])
    kw("OWNER", hdr["owner"])
    kw("NPOINTS", len(counts))
    kw("NCOLUMNS", 1)
    kw("XUNITS", "keV")
    kw("YUNITS", "counts")
    kw("DATATYPE", "Y")
    kw("XPERCHAN", repr(float(coef_a)))
    kw("OFFSET", repr(float(coef_b)))
    kw("SIGNALTYPE", "EDS")
    for k in ("BEAMKV", "MAGCAM", "XPOSITION", "YPOSITION", "ZPOSITION", "ELEVANGLE",
              "LIVETIME", "REALTIME", "FWHMMNKA"):
        if hdr.get(k) is not None:
            kw(k, hdr[k])
    for c in hdr.get("comments", []):
        kw("COMMENT", c, 64)
    for k, v in user.items():  # user-defined keywords: '##' prefix
        lines.append(f"##{k:<11}: {ascii_text(v)}")
    kw("SPECTRUM", "Spectral Data Starts Here")
    lines.extend(f"{int(c)}," for c in counts)
    kw("ENDOFDATA", "")
    text = "\r\n".join(lines) + "\r\n"
    path.write_bytes(text.encode("ascii"))


def write_csv(path: Path, counts, energy):
    with open(path, "w", newline="", encoding="ascii") as f:
        w = csv.writer(f)
        w.writerow(["channel", "energy_keV", "counts"])
        for ch, (e, c) in enumerate(zip(energy, counts)):
            w.writerow([ch, f"{e:.6f}", int(c)])


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def run(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    ap.add_argument("--input", type=Path, required=True,
                    help="session folder with exactly one .asw project (opened read-only)")
    ap.add_argument("--out", type=Path, required=True, help="output folder (must not be inside --input)")
    ap.add_argument("--expect", type=Path, default=None, metavar="FILE",
                    help="optional expectations JSON (schema " + EXPECT_SCHEMA + "); without it the "
                         "expectation-based checks are reported as SKIPPED")
    ap.add_argument("--version", action="version", version=f"%(prog)s {SCRIPT_VERSION}")
    args = ap.parse_args(argv)
    LOG.clear()
    in_dir, out_dir = args.input.resolve(), args.out.resolve()
    if not in_dir.is_dir():
        print(f"input folder not found: {in_dir}", file=sys.stderr)
        return 2
    if out_dir == in_dir or in_dir in out_dir.parents:
        print("refusing to write inside the original session folder", file=sys.stderr)
        return 2
    expect = None
    if args.expect is not None:
        try:
            expect = load_expectations(args.expect.resolve())
        except (OSError, ExpectError) as e:
            print(f"invalid expectations file {args.expect}: {e}", file=sys.stderr)
            return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    C = Checks()
    meta: dict = {}
    fatal: list[str] = []
    written: list[Path] = []
    versions = {"python": platform.python_version(), "numpy": np.__version__,
                "pillow": importlib.metadata.version("pillow"), "rosettasciio": rsciio.__version__}
    section(f"parse_jeol_sp3.py {SCRIPT_VERSION}  (GPL-3.0-or-later)  input: {in_dir.name}  out: {out_dir}")
    log("versions: " + ", ".join(f"{k} {v}" for k, v in versions.items()))
    no_exp = "no --expect file"
    if expect is None:
        log("expectations: none (--expect not given) - expectation-based checks are SKIPPED")
    else:
        log(f"expectations: {expect['_file']} (sha256 {expect['_sha256'][:16]}...)")
    lines_tbl = line_table(expect)
    if rsciio.__version__ != TESTED_RSCIIO:
        log(f"NOTE: tested with rosettasciio {TESTED_RSCIIO}; running {rsciio.__version__}")
    before = snapshot(in_dir)
    log(f"{len(before)} input files hashed (SHA-256) before processing")

    # ------------------------------------------------------------------ ASW
    section("A. Project file (.asw) - rsciio.jeol._api._parsejeol from offset 12")
    asw_files = sorted(p for p in in_dir.iterdir() if p.suffix.lower() == ".asw")
    if len(asw_files) != 1:
        log(f"expected exactly one .asw in {in_dir}, found {len(asw_files)}")
        return 2
    asw_path = asw_files[0]
    asw_buf = asw_path.read_bytes()
    asw_warn: list[str] = []
    try:
        asw_root = parse_tlv(asw_buf, asw_warn)
    except TLVFormatError as e:
        log(f"FATAL: {asw_path.name}: {e}")
        return 2
    with open(asw_path, "rb") as fd:
        magic = int(np.fromfile(fd, "<I", 1)[0])
        fd.seek(12)
        asw = jeol_api._parsejeol(fd)
        asw_end = fd.tell()
    G = "P. parser integrity"
    C.add(G, "asw: rsciio _parsejeol(fd@12) consumes whole file", f"{len(asw_buf)} bytes", f"stopped at {asw_end}",
          asw_end == len(asw_buf), f"uint32 'magic' = {magic}")
    C.add(G, "asw: strict parser root record", "key '' type 0 len 0 (12 bytes)",
          f"key {asw_root.name_raw!r} type {asw_root.type_code} len {asw_root.nbytes}",
          asw_root.name_raw == b"" and asw_root.type_code == 0 and asw_root.nbytes == 0,
          "= the 12 'header' bytes rsciio skips")
    C.add(G, "asw: re-serialised tree == original bytes", sha256_bytes(asw_buf)[:16],
          sha256_bytes(serialize(asw_root))[:16], serialize(asw_root) == asw_buf)
    n_leaf, bad = compare_trees(asw_root, asw)
    C.add(G, "asw: strict parser == rsciio _parsejeol (all leaves)", f"{n_leaf} leaves equal",
          f"{n_leaf - len(bad)} equal", not bad, ("mismatch: " + str(bad[:5])) if bad else "")
    for w in asw_warn:
        log("WARNING " + w)

    sample_key = next(iter(asw["SampleInfo"]))
    sample = asw["SampleInfo"][sample_key]
    view_key = next(iter(sample["ViewInfo"]))
    view = sample["ViewInfo"][view_key]
    if len(asw["SampleInfo"]) != 1 or len(sample["ViewInfo"]) != 1:
        log("NOTE: more than one sample/view in .asw - only the first one is exported")
    items = view["ViewData"]
    base = in_dir.resolve()

    def resolve_ref(ref):
        p = (base.joinpath(*[s for s in ref.split("\\") if s])).resolve()
        if base not in p.parents:
            raise ValueError(f"reference outside session folder: {ref!r}")
        return p

    image_item = next((v for v in items.values() if str(v.get("Keyword", "")).startswith("BMP")), None)
    if image_item is None:
        log(f"FATAL: {asw_path.name}: the view has no image item (Keyword 'BMP') - geometry cannot be checked")
        return 2
    info_item = next((v for v in items.values() if str(v.get("Keyword", "")).startswith("ETC")), None)
    point_items = [v for v in items.values() if str(v.get("Filename", "")).upper().endswith(".SP3")]
    mag = int(view["Mag"])
    scan_size = float(view["ScanSize"])
    work_d = f32(view["WorkD"])
    volt = f32(view["Volt"])
    stage_z = f32(view["StageZ"])
    pos_img = [int(v) for v in image_item["2003Position"]]
    width_px, height_px = pos_img[2] - pos_img[0], pos_img[3] - pos_img[1]
    fov_w_um = scan_size / mag * 1e3          # rsciio _read_img: ScanSize/Mag*1e3 = um
    um_per_px = fov_w_um / width_px
    fov_h_um = um_per_px * height_px
    pmm = [float(v) for v in view["2003PositionMM"]]
    vmm = [float(v) for v in view["PositionMM"]]
    G = "G. geometry (.asw)"
    C.add(G, "FOV width = ScanSize/Mag  vs  View 2003PositionMM[2]", f"{fov_w_um:.4f} um",
          f"{pmm[2] * 1e3:.4f} um", abs(pmm[2] * 1e3 - fov_w_um) < 1e-3)
    C.add(G, f"FOV height = um/px * {height_px}  vs  View 2003PositionMM[3]", f"{fov_h_um:.4f} um",
          f"{pmm[3] * 1e3:.4f} um", abs(pmm[3] * 1e3 - fov_h_um) < 1e-3)

    # scan-grid units of 2003Position, derived from the point items (mm vs units)
    if not point_items:
        log(f"FATAL: {asw_path.name}: the view lists no .SP3 point spectra - nothing to export")
        return 2
    U = np.array([[float(p["2003Position"][0]), float(p["2003Position"][1])] for p in point_items])
    M = np.array([[float(p["PositionMM"][0]), float(p["PositionMM"][1])] for p in point_items])
    img_mm = [float(v) for v in image_item["PositionMM"]]
    if all(len(set(U[:, k])) >= 2 for k in (0, 1)):
        fit = [np.polyfit(U[:, k], M[:, k], 1) for k in (0, 1)]
        resid = max(float(np.abs(M[:, k] - np.polyval(fit[k], U[:, k])).max()) for k in (0, 1))
        units_x = fov_w_um / 1e3 / fit[0][0]
        units_y = fov_h_um / 1e3 / fit[1][0]
        grid = (int(round(units_x)), int(round(units_y)))
        C.add(G, "2003Position scan grid (fit of PositionMM vs units)", "integer grid, residual < 0.1 um",
              f"{units_x:.4f} x {units_y:.4f} units/FOV, resid {resid * 1e3:.4f} um",
              abs(units_x - grid[0]) < 0.25 and abs(units_y - grid[1]) < 0.25 and resid < 1e-4)
        origin = (float(fit[0][1]), float(fit[1][1]))
        C.add(G, "grid origin == image item PositionMM (top-left)", f"({img_mm[0]:.6f}, {img_mm[1]:.6f}) mm",
              f"({origin[0]:.6f}, {origin[1]:.6f}) mm",
              abs(origin[0] - img_mm[0]) < 1e-5 and abs(origin[1] - img_mm[1]) < 1e-5)
    else:
        # fewer than 2 distinct scan positions on an axis: no independent fit is
        # possible, so take the image item's top-left corner as the grid origin
        origin = (img_mm[0], img_mm[1])
        per_unit = []
        for k in (0, 1):
            nz = U[:, k] != 0
            if not nz.any():
                log(f"FATAL: {asw_path.name}: cannot derive the 2003Position scan grid "
                    "(all points at scan unit 0 on one axis)")
                return 2
            per_unit.append(float(np.mean((M[nz, k] - origin[k]) / U[nz, k])))
        units_x = fov_w_um / 1e3 / per_unit[0]
        units_y = fov_h_um / 1e3 / per_unit[1]
        grid = (int(round(units_x)), int(round(units_y)))
        why = "needs >= 2 points with distinct scan X and Y"
        C.skip(G, "2003Position scan grid (fit of PositionMM vs units)",
               f"{units_x:.4f} x {units_y:.4f} units/FOV assuming the image origin", why)
        C.skip(G, "grid origin == image item PositionMM (top-left)", f"({img_mm[0]:.6f}, {img_mm[1]:.6f}) mm", why)
    centre = (origin[0] + fov_w_um / 2e3, origin[1] + fov_h_um / 2e3)
    C.add(G, "image centre == View PositionMM (stage X,Y)", f"({vmm[0]:.6f}, {vmm[1]:.6f}) mm",
          f"({centre[0]:.6f}, {centre[1]:.6f}) mm",
          abs(centre[0] - vmm[0]) < 1e-5 and abs(centre[1] - vmm[1]) < 1e-5)
    px_per_unit = (width_px / grid[0], height_px / grid[1])

    points = []
    for p in point_items:
        ux, uy = float(p["2003Position"][0]), float(p["2003Position"][1])
        mx, my = float(p["PositionMM"][0]), float(p["PositionMM"][1])
        path = resolve_ref(p["Filename"])
        points.append({
            "memo": str(p["Memo"]), "file": path.relative_to(base).as_posix(), "path": path,
            "item_id": int(p["2003ItemID"]), "keyword": str(p["Keyword"]),
            "position_mm": [f32(mx), f32(my)],
            "scan_units": [int(ux), int(uy)],
            "position_px": [ux * px_per_unit[0], uy * px_per_unit[1]],
            "offset_from_centre_um": [(mx - centre[0]) * 1e3, (my - centre[1]) * 1e3],
        })

    # Every output name is checked before the first file is written: labels and
    # file names come from the .asw file and must not choose where output goes.
    img_path = resolve_ref(image_item["Filename"])
    for pt in points:
        fname = pt["path"].name
        pt["outputs"] = {"tree": f"tree_{fname}.json", "stem": f"P{pt['memo']}_{Path(fname).stem}"}
    planned = [(n, "fixed name") for n in (DIFF_NAME, "metadata.json", "report.txt")]
    planned += [(f"tree_{asw_path.name}.json", f"project file {asw_path.name!r}"),
                (f"{img_path.stem}.tif", f"image {img_path.name!r}")]
    for pt in points:
        src = f"point label {pt['memo']!r} of {pt['path'].name!r}"
        planned += [(pt["outputs"]["tree"], src), *((pt["outputs"]["stem"] + ext, src) for ext in (".msa", ".csv"))]
    seen: dict[str, str] = {}
    for name, src in planned:
        try:
            output_path(out_dir, name)
            if name.casefold() in seen:
                raise OutputNameError(f"is the same output file as for {seen[name.casefold()]}")
        except OutputNameError as e:
            log(f"FATAL: {asw_path.name}: cannot export {src}: the output name {name!r} {e}. Nothing was written.")
            return 2
        seen[name.casefold()] = src

    # point markers rendered by the vendor software in a report image (independent
    # check; which image and its tolerances come from the expectations file)
    marker_rows = []
    mcfg = (expect or {}).get("marker_image")
    if mcfg is None:
        C.skip(G, "point markers in a report image vs predicted px", f"{len(points)} points",
               no_exp if expect is None else "marker_image not in expectations file")
    elif not (in_dir / mcfg["file"]).is_file():
        C.add(G, f"report image {mcfg['file']} (marker_image.file)", "file in the input folder", "missing", False)
    else:
        jpg = in_dir / mcfg["file"]
        with Image.open(jpg) as im:
            rgb = np.array(im.convert("RGB"))
        s = rgb.shape[1] / width_px
        deltas = []
        for pt in points:
            px, py = pt["position_px"]
            m = measure_marker(rgb, px * s, py * s, mcfg["window_half_px"])
            pt["marker_in_report_jpg_px"] = None if m is None else [m[0] / s, m[1] / s]
            if m is not None:
                deltas.append((m[0] - px * s, m[1] - py * s))
        if len(deltas) == len(points):
            d = np.array(deltas)
            mean = d.mean(0)
            spread = float(np.abs(d - mean).max())
            C.add(G, f"{len(points)} markers in {jpg.name} vs predicted px (scale {s:g})",
                  f"common offset <= {mcfg['max_offset_px']:g} report px, "
                  f"spread <= {mcfg['max_spread_px']:g} report px",
                  f"offset ({mean[0]:+.2f}, {mean[1]:+.2f}), spread {spread:.2f} report px",
                  abs(mean).max() <= mcfg["max_offset_px"] and spread <= mcfg["max_spread_px"],
                  "constant offset = marker glyph anchor; scale ok")
            for pt, (dx, dy) in zip(points, deltas):
                marker_rows.append([pt["memo"], f"{dx / s:+.1f}", f"{dy / s:+.1f}"])
        else:
            C.add(G, f"markers found in {jpg.name}", len(points), len(deltas), False)

    log(f"FileType {asw_root.child('FileType').text!r}, Memo {asw_root.child('Memo').text!r}, "
        f"Version {asw_root.child('Version').scalar()}, sample {sample['Memo']!r}, view {view['Memo']!r}")
    log(f"Mag {mag}, ScanSize {scan_size:g} mm, WorkD {work_d} mm, Volt {volt} kV, StageZ {stage_z} mm")
    log(f"FOV {fov_w_um:.3f} x {fov_h_um:.3f} um  ->  {um_per_px:.6f} um/px  "
        f"(ScanSize/Mag/{width_px} = {scan_size:g}/{mag}/{width_px} mm)")
    log(f"2003Position grid: {grid[0]} x {grid[1]} units over {width_px} x {height_px} px "
        f"-> {px_per_unit[0]:g} px/unit; origin (top-left) {origin[0]:.6f}, {origin[1]:.6f} mm")
    log(f"image  : {image_item['Filename']}  2003Position {pos_img}")
    if info_item is not None:
        log(f"infobar: {info_item['Filename']}  2003Position {[int(v) for v in info_item['2003Position']]}")
    rows = []
    for pt in points:
        mk = pt.get("marker_in_report_jpg_px")
        rows.append([pt["memo"], pt["file"].split("/")[-1], pt["item_id"],
                     f"{pt['position_mm'][0]:.6f}", f"{pt['position_mm'][1]:.6f}",
                     f"{pt['scan_units'][0]}", f"{pt['scan_units'][1]}",
                     f"{pt['position_px'][0]:.2f}", f"{pt['position_px'][1]:.2f}",
                     f"{pt['offset_from_centre_um'][0]:+.2f}", f"{pt['offset_from_centre_um'][1]:+.2f}",
                     "" if not mk else f"{mk[0]:.1f},{mk[1]:.1f}"])
    table(["pt", "file", "ItemID", "X mm", "Y mm", "ux", "uy", "x px", "y px", "dX um", "dY um",
           "JPG marker px"], rows, right=set(range(2, 12)))

    # ------------------------------------------------------------------ image
    section(f"B. {image_item.get('Memo', '')} image ({img_path.name}) and scale bar")
    grey, bmp_info = read_bmp8(img_path)
    with Image.open(img_path) as im:
        pil = np.array(im)
    G = "I. image / scale"
    bmp_obs = (f"{grey.shape[1]} x {grey.shape[0]}, {bmp_info['bits_per_pixel']} bpp, "
               f"identity palette={bmp_info['palette_identity']}")
    exp_px = (expect or {}).get("acquisition", {}).get("pixels")
    if exp_px is None:
        C.skip(G, "BMP 8-bit greyscale, size", bmp_obs,
               no_exp if expect is None else "acquisition.pixels not in expectations file")
    else:
        C.add(G, "BMP 8-bit greyscale, size", f"{exp_px[0]} x {exp_px[1]}, 8 bpp", bmp_obs,
              grey.shape == (exp_px[1], exp_px[0]) and grey.dtype == np.uint8)
    C.add(G, "own BMP decoder == Pillow decoder", "identical", "identical" if np.array_equal(grey, pil) else "DIFF",
          np.array_equal(grey, pil))
    C.add(G, ".asw 2003Position extent == BMP size", f"{width_px} x {height_px}",
          f"{grey.shape[1]} x {grey.shape[0]}", (width_px, height_px) == (grey.shape[1], grey.shape[0]))

    tif_path = output_path(out_dir, f"{img_path.stem}.tif")
    px_per_cm = round(1e4 / um_per_px, 6)
    desc = json.dumps({"source": image_item["Filename"].replace("\\", "/").lstrip("/"),
                       "source_sha256": sha256_bytes(img_path.read_bytes()),
                       "signal": str(image_item.get("Memo", "")), "um_per_px": um_per_px,
                       "mag": mag, "voltage_kV": volt, "wd_mm": work_d}, ensure_ascii=True)
    Image.fromarray(grey).save(tif_path, format="TIFF", compression="raw", resolution_unit=3,
                               x_resolution=px_per_cm, y_resolution=px_per_cm, description=desc,
                               software=f"parse_jeol_sp3.py {SCRIPT_VERSION} (GPL-3.0-or-later)")
    with Image.open(tif_path) as t:
        tags = t.tag_v2
        back = np.array(t)
        comp, bps, photo = tags.get(259), tags.get(258), tags.get(262)
        bps = bps[0] if isinstance(bps, tuple) else bps
        xres = float(tags.get(282))
        tmode = t.mode
    C.add(G, f"TIFF {tif_path.name}: uncompressed 8-bit, pixels identical",
          "Compression=1, BitsPerSample=8, MinIsBlack, equal",
          f"Compression={comp}, BitsPerSample={bps}, Photometric={photo}, mode {tmode}, "
          f"{'equal' if np.array_equal(back, grey) else 'DIFF'}",
          comp == 1 and bps == 8 and photo == 1 and tmode == "L" and np.array_equal(back, grey),
          f"XResolution {xres:g} px/cm")

    txt_path = in_dir / "img.txt"
    imgtxt = parse_jeol_txt(txt_path) if txt_path.is_file() else {}
    bar = None
    pnu = in_dir / "pnu.bmp"
    bar_um = None
    inferred_bar_um = None
    if not pnu.is_file() or not txt_path.is_file():
        C.skip(G, "scale bar in pnu.bmp vs label in img.txt", "",
               "SEM side-car " + " and ".join(f.name for f in (pnu, txt_path) if not f.is_file()) + " not present")
    else:
        strip, strip_info = read_bmp8(pnu)
        bar = find_scale_bar(strip)
        mm = re.match(r"\s*([\d.]+)\s*(μm|µm|um|nm|mm)", imgtxt.get("SM_MICRON_MARKER", ""))
        if mm:
            bar_um = float(mm.group(1)) * {"nm": 1e-3, "mm": 1e3}.get(mm.group(2), 1.0)
        if bar and bar_um:
            expect_px = bar_um / um_per_px
            if abs(bar["length_px"] - expect_px) <= 1.0:
                inferred_bar_um = bar_um
                C.add(G, f"scale bar '{imgtxt.get('SM_MICRON_MARKER')}' in pnu.bmp",
                      f"{bar_um:g} um / {um_per_px:.6f} um/px = {expect_px:.2f} px",
                      f"{bar['length_px']} px (x {bar['x0']}..{bar['x1']}, rows {bar['y0']}..{bar['y1']})",
                      True, f"um/px from bar = {bar_um / bar['length_px']:.6f}")
            else:
                std_bars = (0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 500.0, 1000.0, 2000.0)
                obs_um = bar["length_px"] * um_per_px
                best_std = min(std_bars, key=lambda v: abs(v - obs_um))
                if abs(bar["length_px"] - best_std / um_per_px) <= 1.0:
                    inferred_bar_um = best_std
                    C.add(G, f"scale bar {best_std:g} um in pnu.bmp vs .asw um/px",
                          f"{best_std:g} um / {um_per_px:.6f} um/px = {best_std / um_per_px:.2f} px",
                          f"{bar['length_px']} px (x {bar['x0']}..{bar['x1']}, rows {bar['y0']}..{bar['y1']})",
                          True, f"um/px from bar = {best_std / bar['length_px']:.6f}")
                    C.add(G, f"scale bar label '{imgtxt.get('SM_MICRON_MARKER')}' in img.txt vs pnu.bmp",
                          f"{best_std:g} um (from pnu.bmp bar length)",
                          f"{bar_um:g} um in img.txt SM_MICRON_MARKER", False,
                          "known InTouchScope side-car mismatch: pnu.bmp matches .asw magnification", mandatory=False)
                else:
                    C.add(G, f"scale bar '{imgtxt.get('SM_MICRON_MARKER')}' in pnu.bmp",
                          f"{bar_um:g} um / {um_per_px:.6f} um/px = {expect_px:.2f} px",
                          f"{bar['length_px']} px (x {bar['x0']}..{bar['x1']}, rows {bar['y0']}..{bar['y1']})",
                          False, f"um/px from bar = {bar_um / bar['length_px']:.6f}")
        else:
            C.add(G, "scale bar found in pnu.bmp", "bar + label", f"bar={bar}, label={bar_um}", False)
    log(f"{img_path.relative_to(base).as_posix()}: {grey.shape[1]} x {grey.shape[0]} px, "
        f"{bmp_info['bits_per_pixel']} bpp, {bmp_info['row_order']}, identity grey palette "
        f"{bmp_info['palette_identity']} -> {tif_path.name} (raw, {px_per_cm:g} px/cm)")
    if bar and bar_um:
        log(f"pnu.bmp scale bar: {bar['length_px']} px at x {bar['x0']}..{bar['x1']}, rows {bar['y0']}..{bar['y1']}, "
            f"label {imgtxt.get('SM_MICRON_MARKER')!r} -> {bar_um / bar['length_px']:.6f} um/px "
            f"(.asw: {um_per_px:.6f} um/px)")

    # ------------------------------------------------------------------ SP3
    section("C. Point spectra (.SP3) - strict TLV parser, rsciio diagnostics, exports")
    patched_parsejeol = build_patched_parsejeol()
    diff_text = patch_diff()
    diff_path = output_path(out_dir, DIFF_NAME)
    diff_path.write_text(diff_text, encoding="utf-8", newline="\n")
    written += [tif_path, diff_path]
    log(f"rsciio.jeol extension_to_reader_mapping: {sorted(jeol_api.extension_to_reader_mapping)}")
    log(f"rsciio.jeol.file_reader({asw_path.name!r}) -> {len(rsciio.jeol.file_reader(str(asw_path)))} signals "
        "(.bmp and .sp3 references are skipped)")

    spectra = []
    type_hist: dict[int, int] = {}
    G = "P. parser integrity"
    for pt in points:
        fname = Path(pt["file"]).name
        buf = pt["path"].read_bytes()
        warn: list[str] = []
        log("")
        log(f"--- {pt['file']}  (point {pt['memo']}, {len(buf)} bytes, sha256 {sha256_bytes(buf)[:16]}...)")
        # 1) rsciio as-is
        try:
            n = len(rsciio.jeol.file_reader(str(pt["path"])))
            r_reader = f"{n} signals"
        except Exception as e:  # noqa: BLE001
            r_reader = f"{type(e).__name__}: {e}"
        try:
            jeol_api._read_eds(str(pt["path"]))
            r_eds = "no error"
        except Exception as e:  # noqa: BLE001
            r_eds = f"{type(e).__name__}: {str(e)[:90]}"
        gc.collect()  # _read_eds leaves its read-only handle open on error
        # 2) strict parser
        try:
            root = parse_tlv(buf, warn)
        except TLVFormatError as e:
            log(f"FATAL: cannot decode {fname} safely: {e}")
            C.add(G, f"{fname}: strict TLV decode", "complete", f"{e.msg} @ {e.offset:#08x}", False)
            fatal.append(fname)
            continue
        for w in warn:
            log("WARNING " + w)
        for nd in root.walk():
            type_hist[nd.type_code] = type_hist.get(nd.type_code, 0) + 1
        unknown_codes = sorted({nd.type_code for nd in root.walk()} - VERIFIED_TYPE_CODES)
        C.add(G, f"{fname}: strict TLV decode to EOF, no unknown tag/marker",
              "0 unknown, 0 trailing bytes", f"{sum(1 for _ in root.walk())} records, "
              f"root {root.name!r} type {root.type_code} len {root.nbytes}, unverified codes {unknown_codes}",
              not unknown_codes and not warn)
        C.add(G, f"{fname}: re-serialised typed tree == original bytes", sha256_bytes(buf)[:16],
              sha256_bytes(serialize(root))[:16], serialize(root) == buf)
        bad_str = [nd.path for nd in root.walk() if nd.kind == "string" and not string_roundtrip_ok(nd)]
        C.add(G, f"{fname}: every string re-encodes to its raw bytes", "0 failures", f"{len(bad_str)} failures",
              not bad_str, ", ".join(bad_str[:3]))
        tree_json = node_to_json(root)
        tree_path = output_path(out_dir, pt["outputs"]["tree"])
        tree_path.write_text(json.dumps(tree_json, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        written.append(tree_path)
        rebuilt = json_to_bytes(json.loads(tree_path.read_text(encoding="utf-8")))
        C.add(G, f"{fname}: {tree_path.name} -> bytes == original", "lossless JSON",
              "identical" if rebuilt == buf else "DIFF", rebuilt == buf)

        # 3) rsciio _parsejeol as installed, then with the minimal patch
        value_nodes = [nd for nd in root.walk() if nd.kind not in ("container",) and nd.children
                       and nd.name[-5:-1] != "PAGE"]
        start = root.value_offset + root.nbytes  # first byte after the root record (= 16)
        with open(pt["path"], "rb") as fd:
            fd.seek(start)
            try:
                jeol_api._parsejeol(fd)
                r_parse, fail_info = "parsed without error", None
            except Exception as e:  # noqa: BLE001
                pos = fd.tell()
                r_parse = f"{type(e).__name__}: {e}"
                child = next((nd for nd in root.walk() if nd.value_offset + nd.nbytes == pos and nd is not root), None)
                fail_info = (pos, child)
        with open(pt["path"], "rb") as fd:
            fd.seek(start)
            ptree = patched_parsejeol(fd)
            pend = fd.tell()
        n_leaf, bad = compare_trees(root, ptree)
        log(f"rsciio.jeol.file_reader(.SP3): {r_reader}")
        log(f"rsciio _read_eds(.SP3)       : {r_eds}")
        log(f"rsciio _parsejeol(fd@{start})    : {r_parse}")
        if fail_info and fail_info[1] is not None:
            ch_node = fail_info[1]
            par = ch_node.parent
            log(f"   failing assignment: child record {ch_node.path!r} at {ch_node.offset:#08x} "
                f"(fd stopped at {fail_info[0]:#08x})")
            log(f"   cause: parent record {par.path!r} at {par.offset:#08x} is type {par.type_code} "
                f"({par.kind}) with value {py_value(par)!r} AND {len(par.children)} child records;")
            log("          _parsejeol sets tmp_dict = <that numpy scalar> and then tmp_dict[key] = value")
            log(hexdump(buf, par.offset, (ch_node.value_offset + ch_node.nbytes) - par.offset))
        log(f"   value-carrying records with children in this file ({len(value_nodes)}): "
            + ", ".join(f"{nd.path}={py_value(nd) if not isinstance(nd.value, np.ndarray) or nd.value.size == 1 else nd.kind}"
                        for nd in value_nodes))
        C.add(G, f"{fname}: rsciio _parsejeol as installed", "TypeError reproduced (value node with children)",
              r_parse[:60], r_parse.startswith("TypeError") and fail_info and fail_info[1] is not None
              and fail_info[1].parent in value_nodes, mandatory=False)
        C.add(G, f"{fname}: patched _parsejeol == strict parser", f"{n_leaf} leaves equal, reads to EOF",
              f"{n_leaf - len(bad)} equal, stopped at {pend}/{len(buf)}", not bad and pend == len(buf),
              ("mismatch: " + str(bad[:3])) if bad else "")

        # 4) parameters
        g = root.at
        num_ch = g("Params/PARAMPAGE1/NumCH").scalar()
        rawn = g("RawData")
        counts = rawn.value
        coef_a, coef_b = g("CoefA").scalar(), g("CoefB").scalar()
        bgn, chres = g("BgnEnergy").scalar(), g("Params/PARAMPAGE1/CH Res").scalar()
        lt, rt = g("LiveTime").scalar(), g("RealTime").scalar()
        dtp, cr = g("DeadTime").scalar(), g("CountRate").scalar()
        created = g("Created").scalar()
        created_dt = dt.datetime(1899, 12, 30) + dt.timedelta(days=created)
        quantised = float(created * 256).is_integer()
        sp = {
            "point": pt["memo"], "file": pt["file"], "sha256": sha256_bytes(buf), "bytes": len(buf),
            "root_record": {"key": root.name, "type": root.type_code, "nbytes": root.nbytes,
                            "header_bytes": root.value_offset + root.nbytes},
            "file_type": g("FileType").text, "process_time": g("TemplateName").text,
            "created": created_dt.isoformat(timespec="seconds"), "created_ole_days": created,
            "created_note": ("OLE automation date; value is a multiple of 1/256 day (float32 precision, "
                             "+-2.8 min)") if quantised else "OLE automation date",
            "operator": g("Operator").text,
            "instrument": g("Params/PARAMPAGE0/SEM").text, "detector": g("Params/PARAMPAGE0/DetT").text,
            "voltage_kV": g("Voltage").scalar(), "probe_current_A": g("Current").scalar(),
            "probe_current_valid": bool(g("CurrentValid").scalar()),
            "live_time_s": lt, "real_time_s": rt, "dead_time_pct": dtp, "count_rate_cps": cr,
            "num_channels": num_ch,
            "calibration": {
                "formula": "E_keV = CoefA * channel + CoefB  (channel index 0..NumCH-1)",
                "CoefA_keV_per_channel": coef_a, "CoefB_keV": coef_b,
                "nominal": {"BgnEnergy_keV": bgn, "CH_Res_keV_per_channel": chres},
            },
            "detector_params": {k: f32(g(f"Params/PARAMPAGE0/{k}").scalar())
                                for k in ("MnKaRES", "WorkD", "InsD", "XtiltAng", "TakeAng", "IncAng", "DetH",
                                          "DirAng", "ElevAng", "ScanSize")},
            "raw_data": {"record_offset": rawn.offset, "value_offset": rawn.value_offset, "type_code": rawn.type_code,
                         "dtype": "int32 little-endian (<i4)", "count": int(counts.size),
                         "nbytes": rawn.nbytes, "sum": int(counts.sum()), "min": int(counts.min()),
                         "max": int(counts.max()), "sha256_of_bytes": sha256_bytes(rawn.raw)},
            "position": {k: pt[k] for k in ("position_mm", "scan_units", "position_px", "offset_from_centre_um")},
            "fields": flat_fields(root),
            "warnings": warn,
        }
        spectra.append({"pt": pt, "root": root, "counts": counts, "sp": sp, "fname": fname,
                        "coef": (coef_a, coef_b), "lt": lt, "rt": rt, "dt": dtp, "cr": cr,
                        "bgn": bgn, "chres": chres, "num_ch": num_ch, "created": created_dt,
                        "rsciio": {"file_reader": r_reader, "_read_eds": r_eds, "_parsejeol": r_parse,
                                   "patched_leaves_equal": n_leaf - len(bad), "patched_leaves_total": n_leaf,
                                   "value_records_with_children": [nd.path for nd in value_nodes],
                                   "failing_child_record": None if not fail_info or not fail_info[1] else
                                   {"path": fail_info[1].path, "offset": fail_info[1].offset,
                                    "parent": fail_info[1].parent.path,
                                    "parent_offset": fail_info[1].parent.offset,
                                    "parent_type": fail_info[1].parent.type_code}}})

    if fatal:
        log("")
        log(f"STOP: {len(fatal)} file(s) could not be decoded safely: {fatal}")
    log("")
    log("TLV type codes seen in .SP3 files: "
        + ", ".join(f"{k}={TLV_TYPES[k][0]}:{v}" for k, v in sorted(type_hist.items())))

    # ------------------------------------------------------------------ validation 1
    section("1. Acquisition conditions (.SP3 / .asw / img.txt) vs expectations file")
    G = "1. acquisition"
    acq = (expect or {}).get("acquisition", {})

    def expected(key, name, fmt, observed, ok_fn, note="", internal=None):
        """One row against the expectations file, or SKIPPED. 'internal' = agreement of
        the session's own files; it is part of the row above and gets its own row when
        there is no expected value, so that it is never left unchecked."""
        if key in acq:
            C.add(G, name, fmt(acq[key]), observed, ok_fn(acq[key]), note)
            return
        C.skip(G, f"{name} vs expected value", observed,
               no_exp if expect is None else f"acquisition.{key} not in expectations file")
        if internal is not None:
            what, ok, mandatory = internal
            C.add(G, f"{name}: {what}", "equal", observed, ok, "internal consistency only", mandatory=mandatory)

    def side(key):
        """Numeric img.txt field, or None when the optional side-car does not have it."""
        return num(imgtxt.get(key))

    def all_near(values, v):  # .asw stores float32, .SP3 float64
        return bool(values) and all(abs(x - v) < 1e-3 for x in values)

    v_sp3 = sorted({s["sp"]["voltage_kV"] for s in spectra})
    v_img, wd_img, mag_img, date_img = side("CM_ACCEL_VOLT"), side("SM_WD"), side("CM_MAG"), imgtxt.get("CM_DATE")
    expected("voltage_kV", "Voltage [kV]", lambda v: f"{v:.2f}",
             f"SP3 Voltage {v_sp3}; asw Volt {volt}; img.txt {imgtxt.get('CM_ACCEL_VOLT')}",
             lambda v: all_near(v_sp3 + [volt] + ([] if v_img is None else [v_img]), v),
             internal=(".SP3 == .asw == img.txt", all_near(v_sp3 + ([] if v_img is None else [v_img]), volt), True))
    expected("wd_mm", "WD [mm]", lambda v: f"{v:g} (+-{WD_TOL_MM:g})",
             f"asw WorkD {work_d}; img.txt SM_WD {imgtxt.get('SM_WD')}",
             lambda v: abs(work_d - v) <= WD_TOL_MM and (wd_img is None or abs(wd_img - v) <= WD_TOL_MM),
             "img.txt shows the WD rounded to 1 mm",
             internal=None if wd_img is None else (".asw == img.txt (+-0.5 mm)", abs(work_d - wd_img) <= WD_TOL_MM, True))
    wd_sp3 = sorted({s["sp"]["detector_params"]["WorkD"] for s in spectra})
    C.add(G, "WD in SP3 Params/PARAMPAGE0/WorkD", f"{work_d} mm (.asw)", f"{wd_sp3} mm",
          wd_sp3 == [work_d], "EDS system parameter (SSPF sysparam), not the actual WD", mandatory=False)
    expected("mag", "Magnification", lambda v: f"{v}", f"asw Mag {mag}; img.txt {imgtxt.get('CM_MAG')}",
             lambda v: mag == v and mag_img in (None, v),
             internal=None if mag_img is None else (".asw == img.txt", mag == mag_img, True))
    expected("pixels", "Pixels", lambda v: f"{v[0]} x {v[1]}", f"BMP {grey.shape[1]} x {grey.shape[0]}",
             lambda v: [grey.shape[1], grey.shape[0]] == v)
    pt_sp3 = sorted({s["sp"]["process_time"] for s in spectra})
    expected("process_time", "Process Time", lambda v: v, f"SP3 TemplateName {pt_sp3}", lambda v: pt_sp3 == [v])
    dates = sorted({s["created"].date().isoformat() for s in spectra})
    expected("date", "Date", lambda v: v, f"SP3 Created {dates}; img.txt {date_img}",
             lambda v: dates == [v] and date_img in (None, v),
             internal=None if date_img is None else (".SP3 Created == img.txt", dates == [date_img], False))
    instruments = sorted({s["sp"]["instrument"] for s in spectra})
    expected("instrument", "Instrument", lambda v: v, f"SP3 {instruments}", lambda v: instruments == [v])
    missing = [k for k in ACQ_LTRTDTCR if k not in acq]
    rows, matches = [], []
    for s in spectra:
        ok = not missing and (abs(s["lt"] - acq["live_time_s"]) < TIME_TOL_S
                              and abs(s["rt"] - acq["real_time_s"]) < TIME_TOL_S
                              and abs(s["dt"] - acq["dead_time_pct"]) < DEAD_TOL_PCT
                              and abs(s["cr"] - acq["count_rate_cps"]) < RATE_TOL_CPS)
        if ok:
            matches.append(s["fname"])
        rows.append([s["pt"]["memo"], s["fname"], f"{s['lt']:.2f}", f"{s['rt']:.2f}", f"{s['dt']:.2f}",
                     f"{s['cr']:.0f}", "<- matches expectations" if ok else ""])
    table(["pt", "file", "LiveTime s", "RealTime s", "DeadTime %", "CountRate cps", ""], rows, right={2, 3, 4, 5})
    name = "LT/RT/DT/CR of >= 1 spectrum"
    if missing:
        C.skip(G, f"{name} vs expected values", f"{len(spectra)} spectra",
               no_exp if expect is None else f"acquisition {missing} not in expectations file")
    else:
        C.add(G, name, f"{acq['live_time_s']:.2f} s / {acq['real_time_s']:.2f} s / {acq['dead_time_pct']:.2f} % / "
              f"{acq['count_rate_cps']:.0f} cps", ", ".join(matches) or "none", bool(matches))
    log("")
    C.show(G)

    # ------------------------------------------------------------------ validation 2
    section("2. Raw counts: dtype and RawData.sum()/LiveTime vs CountRate")
    G = "2. raw counts"
    rows = []
    for s in spectra:
        c, sp = s["counts"], s["sp"]
        is_int = c.dtype.kind == "i" and c.dtype.itemsize == 4
        sign_free = int(c.min()) >= 0
        C.add(G, f"{s['fname']}: RawData dtype/size", f"int32, NumCH={s['num_ch']}, >=0",
              f"{c.dtype.str} x {c.size} ({sp['raw_data']['nbytes']} B), min {c.min()}",
              is_int and c.size == s["num_ch"] and sp["raw_data"]["nbytes"] == 4 * s["num_ch"] and sign_free,
              "sign bit never set -> int32 == uint32 reading")
        n_tot = int(c.sum())
        ocr_lt = n_tot / s["lt"]
        f = sp["fields"]
        cr_avg = (f["CountRateSum"] / f["CountRateNum"]) if f.get("CountRateNum") else s["cr"]
        diff = ocr_lt - cr_avg
        rel = diff / cr_avg * 100
        C.add(G, f"{s['fname']}: sum/LiveTime vs CountRate", f"{cr_avg:.0f} cps (+-10 %)",
              f"{ocr_lt:.1f} cps (diff {diff:+.1f} cps = {rel:+.3f} %)", abs(rel) <= 10.0,
              "compared against acquisition-mean CountRateSum/CountRateNum (CountRate is final poll)")
        if 2.0 < abs(rel) <= 10.0:
            C.add(G, f"{s['fname']}: sum/LiveTime vs CountRate (>2 % drift)", f"{cr_avg:.0f} cps (+-2 %)",
                  f"{ocr_lt:.1f} cps ({rel:+.3f} %)", False,
                  "beam/charging drift or short LiveTime polling ramp", mandatory=False)
        dt_calc = 100 * (1 - s["lt"] / s["rt"])
        dt_avg = (f["DeadTimeSum"] / f["DeadTimeNum"]) if f.get("DeadTimeNum") else s["dt"]
        C.add(G, f"{s['fname']}: DeadTime vs 1-LT/RT", f"{dt_avg:.2f} % (mean poll; integer {s['dt']:.0f} %)",
              f"{dt_calc:.2f} %", abs(dt_calc - dt_avg) < 2.0)
        if 1.0 <= abs(dt_calc - dt_avg) < 2.0:
            C.add(G, f"{s['fname']}: DeadTime vs 1-LT/RT (>1 % diff)", f"{dt_avg:.2f} % (+-1 %)",
                  f"{dt_calc:.2f} %", False, "polling average vs live/real time ratio", mandatory=False)
        rows.append([s["pt"]["memo"], s["fname"], n_tot, f"{s['lt']:.2f}", f"{s['rt']:.2f}", f"{ocr_lt:.1f}",
                     f"{s['cr']:.0f}", f"{diff:+.1f}", f"{rel:+.3f}", f"{n_tot / s['rt']:.1f}",
                     f"{cr_avg:.1f}", f"{dt_calc:.2f}",
                     f"{dt_avg:.2f}"])
    table(["pt", "file", "sum counts", "LT s", "RT s", "sum/LT", "CountRate", "diff", "diff %", "sum/RT",
           "CRSum/CRNum", "1-LT/RT %", "DTSum/DTNum"], rows, right=set(range(2, 13)))
    log("")
    C.show(G)

    # ------------------------------------------------------------------ validation 3
    section("3. Energy calibration: peaks in RawData -> keV via CoefA/CoefB, vs X-ray lines")
    G = "3. energy calibration"
    calib_pts = []
    exp_spectra = (expect or {}).get("spectra", {})
    for fname in sorted(set(exp_spectra) - {Path(pt["file"]).name for pt in points}):
        C.add(G, f"{fname}: spectrum named in the expectations file", "present in .asw", "missing", False)
    for s in spectra:
        exp_s = exp_spectra.get(s["fname"], {})
        coef_a, coef_b = s["coef"]
        counts = s["counts"]
        nominal = s["bgn"] + s["chres"] * np.arange(counts.size)
        calib = coef_a * np.arange(counts.size) + coef_b
        s["sp"]["calibration"]["max_abs_calibrated_minus_nominal_eV"] = float(np.abs(calib - nominal).max() * 1e3)
        peaks = detect_peaks(counts, coef_a, coef_b)
        s["peaks"] = peaks
        log("")
        log(f"{s['fname']} (point {s['pt']['memo']}): CoefA {coef_a!r} keV/ch, CoefB {coef_b!r} keV "
            f"(nominal BgnEnergy {s['bgn']:g} + CH Res {s['chres']!r}); main peaks (net >= 2 % of strongest):")
        rows = []
        for p in [p for p in peaks if p["rel_height_pct"] >= 2.0][:12]:
            rows.append([f"{p['ch']:.2f}", f"{p['E_keV']:.4f}", f"{p['fwhm_eV']:.0f}" if p["fwhm_eV"] else "-",
                         f"{p['net_height']:.0f}", f"{p['rel_height_pct']:.1f}", f"{p['significance_sigma']:.0f}",
                         p["label"]])
        table(["channel", "E keV", "FWHM eV", "net height", "rel %", "sigma", "label"], rows, right={0, 1, 2, 3, 4, 5})
        # the vendor's own results stored in the file: line library (Match/<El>/LineInfo)
        # and automatic peak search (PeakTable/<n>/Pos, channel numbers)
        root = s["root"]
        jeol_lines = {}
        if root.has("Match"):
            for el in root.at("Match").children:
                if el.has("LineInfo"):
                    for li in el.at("LineInfo").children:
                        jeol_lines[f"{li.child('Elemname').text} {li.child('Linename').text}"] = \
                            li.child("Energy").scalar()
        jeol_pos = [pk.child("Pos").scalar() for pk in root.at("PeakTable").children] \
            if root.has("PeakTable") else []
        if "lines" in exp_s:
            log("  reference lines expected for this point (dE = E_meas - E_line):")
        else:
            C.skip(G, f"{s['fname']}: expected X-ray lines (centroid, Ka1/La1, PeakTable)", f"{len(peaks)} peaks found",
                   no_exp if expect is None else f"spectra.{s['fname']}.lines not in expectations file")
        rows = []
        for ln in exp_s.get("lines", []):
            ref, blend = lines_tbl[ln]["ref"], lines_tbl[ln]["blend"]
            e_jeol = jeol_lines.get(ln)
            cand = [p for p in peaks if abs(p["E_keV"] - ref) * 1e3 <= MATCH_WINDOW_EV]
            if not cand:
                rows.append([ln, f"{ref:.3f}", f"{blend:.4f}", "-", "-", "-", "-", "-", "-", "-", "-", "NOT FOUND"])
                C.add(G, f"{s['fname']}: {ln}", f"{ref:.3f} keV", f"no peak within +-{MATCH_WINDOW_EV:.0f} eV", False)
                continue
            p = min(cand, key=lambda p: abs(p["E_keV"] - ref))
            de, deb = (p["E_keV"] - ref) * 1e3, (p["E_keV"] - blend) * 1e3
            dej = (p["E_keV"] - e_jeol) * 1e3 if e_jeol is not None else None
            ok = abs(deb) <= DELTA_E_TOL_EV and p["gauss_fit"]
            near = [q for q in jeol_pos if abs(q - p["ch"]) <= PEAKTABLE_SEARCH_CH]
            jp = min(near, key=lambda q: abs(q - p["ch"])) if near else None
            calib_pts.append((p["ch"], blend, s["fname"], ln))
            rows.append([ln, f"{ref:.3f}", f"{blend:.4f}", "-" if e_jeol is None else f"{e_jeol:.3f}",
                         f"{p['E_keV']:.4f}", f"{de:+.1f}", f"{deb:+.1f}", "-" if dej is None else f"{dej:+.1f}",
                         f"{p['ch']:.2f}", "-" if jp is None else jp,
                         f"{p['fwhm_eV']:.0f}" if p["fwhm_eV"] else "-", "ok" if ok else "OUT"])
            C.add(G, f"{s['fname']}: {ln} vs Ka1/Ka2 (La1/La2) centroid",
                  f"{blend:.4f} keV +-{DELTA_E_TOL_EV:.0f} eV",
                  f"{p['E_keV']:.4f} keV, dE {deb:+.1f} eV (JEOL line {e_jeol}: "
                  f"{'-' if dej is None else f'{dej:+.1f}'} eV)", ok)
            C.add(G, f"{s['fname']}: {ln} vs Ka1/La1 reference", f"{ref:.3f} keV +-{DELTA_E_TOL_EV:.0f} eV",
                  f"dE {de:+.1f} eV", abs(de) <= DELTA_E_TOL_EV,
                  "unresolved doublet: Ka2 pulls the centroid below Ka1", mandatory=False)
            if jp is not None:
                C.add(G, f"{s['fname']}: {ln} channel vs JEOL PeakTable", f"Pos {jp} +-{PEAKTABLE_TOL_CH:g} ch",
                      f"{p['ch']:.2f} ch", abs(p["ch"] - jp) <= PEAKTABLE_TOL_CH, "vendor peak search stored in the file")
            else:
                C.info(G, f"{s['fname']}: {ln} channel vs JEOL PeakTable", f"no JEOL peak within {PEAKTABLE_SEARCH_CH} ch")
            p["matched_line"] = ln
            p["jeol_line_keV"] = e_jeol
            p["jeol_peaktable_pos"] = jp
        if rows:
            table(["line", "E_ref", "E_blend", "E_JEOL", "E_meas keV", "dE_ref", "dE_blend", "dE_JEOL",
                   "channel", "JEOL Pos", "FWHM eV", ""], rows, right=set(range(1, 11)))
        s["sp"]["jeol_line_library_keV"] = jeol_lines
        s["sp"]["jeol_peaktable_pos"] = jeol_pos
        if "two_strongest" in exp_s:
            top2 = [p.get("matched_line") or p["label"] for p in peaks[:2]]
            C.add(G, f"{s['fname']}: two strongest peaks", "{" + ", ".join(exp_s["two_strongest"]) + "}", str(top2),
                  set(top2) == set(exp_s["two_strongest"]))
        elif expect is None:
            C.skip(G, f"{s['fname']}: two strongest peaks", str([p["label"] for p in peaks[:2]]), no_exp)
        s["sp"]["peaks"] = [{k: (round(v, 6) if isinstance(v, float) else v) for k, v in p.items()} for p in peaks]
    if len(calib_pts) >= 3:
        mu = np.array([c[0] for c in calib_pts])
        eb = np.array([c[1] for c in calib_pts])
        gain, off = np.polyfit(mu, eb, 1)
        coef_a, coef_b = spectra[0]["coef"]
        res = (coef_a * mu + coef_b - eb) * 1e3
        log("")
        log(f"Independent fit over {len(calib_pts)} matched lines (blend energies): E = {gain:.8f}*ch + {off:+.5f} keV")
        log(f"   file calibration: E = {coef_a:.8f}*ch + {coef_b:+.5f} keV; gain ratio {gain / coef_a:.5f}, "
            f"offset diff {(off - coef_b) * 1e3:+.1f} eV; mean dE_blend {res.mean():+.2f} eV, sd {res.std(ddof=1):.2f} eV")
        C.add(G, "mean dE vs Ka1/Ka2 blend, all lines (channel-index base)",
              "|mean| < 5 eV (1-based index would give 10 eV)", f"{res.mean():+.2f} eV (sd {res.std(ddof=1):.2f})",
              abs(res.mean()) < 5.0)
        meta["calibration_crosscheck"] = {
            "lines": [{"file": c[2], "line": c[3], "channel": c[0], "blend_keV": c[1]} for c in calib_pts],
            "fit_gain_keV_per_ch": gain, "fit_offset_keV": off, "mean_residual_eV": float(res.mean()),
            "sd_residual_eV": float(res.std(ddof=1))}
    else:
        C.skip(G, "mean dE vs Ka1/Ka2 blend, all lines (channel-index base)", f"{len(calib_pts)} matched lines",
               no_exp if expect is None else "needs >= 3 matched expected lines")
    log("")
    C.show(G)

    # vendor quantification stored in the .SP3 (element mode: ChemWeight; oxide mode: Formula + Weight)
    G = "4. JEOL quant"
    section("4. JEOL quantification stored in SP3 (ChemWeight or oxide Formula/Weight) vs expectations file [mass %]")
    quant_tol = (expect or {}).get("quant_tolerance_pct", QUANT_TOL_PCT)
    rows = []
    for s in spectra:
        root = s["root"]
        chem_q = {}
        oxide_q = {}
        if root.has("Quant"):
            for el in root.at("Quant").children:
                if not el.children:
                    continue
                if el.has("ChemWeight"):
                    chem_q[el.name] = el.child("ChemWeight").scalar()
                if el.has("Formula") and el.has("Weight"):
                    formula = el.child("Formula").text.strip()
                    wt_val = el.child("Weight").scalar()
                    if formula:
                        oxide_q[formula] = wt_val
        if sum(chem_q.values()) > 0.0:
            quant_mode = "element"
            q = chem_q
        elif sum(oxide_q.values()) > 0.0:
            quant_mode = "oxide"
            q = {k: v for k, v in oxide_q.items() if v > 0.0}
        else:
            quant_mode = "none"
            q = chem_q
        s["sp"]["jeol_quant_mode"] = quant_mode
        s["sp"]["jeol_quant_mass_pct"] = q
        if quant_mode == "oxide":
            s["sp"]["jeol_quant_oxide_mass_pct"] = oxide_q
        s["sp"]["jeol_identified_elements"] = {c.name: c.scalar() for c in root.at("Match").children} \
            if root.has("Match") else {}
        name = f"{s['fname']} (pt {s['pt']['memo']})"
        q_txt = ", ".join(f"{e} {v:.3f}" for e, v in q.items())
        ref = exp_spectra.get(s["fname"], {}).get("quant_mass_pct")
        if ref is None:
            C.skip(G, name, q_txt,
                   no_exp if expect is None else f"spectra.{s['fname']}.quant_mass_pct not in expectations file")
            continue
        ok = set(q) == set(ref) and all(abs(q[e] - ref[e]) <= quant_tol for e in ref)
        C.add(G, name, ", ".join(f"{e} {v:.2f}" for e, v in ref.items()), q_txt, ok)
    C.show(G)

    # ------------------------------------------------------------------ scale/geometry summary
    section("5. Pixel size, scale bar and point geometry")
    C.show("G. geometry (.asw)")
    C.show("I. image / scale")
    if marker_rows:
        log("  marker offsets (image px) per point: "
            + "; ".join(f"{r[0]}: ({r[1]}, {r[2]})" for r in marker_rows))

    # ------------------------------------------------------------------ exports
    section("6. Exports (EMSA/MSA, CSV) and read-back")
    G = "E. exports"
    for s in spectra:
        pt, sp = s["pt"], s["sp"]
        coef_a, coef_b = s["coef"]
        stem = pt["outputs"]["stem"]
        energy = coef_a * np.arange(s["counts"].size) + coef_b
        msa_path, csv_path = output_path(out_dir, f"{stem}.msa"), output_path(out_dir, f"{stem}.csv")
        c_dt = s["created"]
        dpar = sp["detector_params"]
        write_msa(msa_path, s["counts"], coef_a, coef_b, {
            "title": f"{asw_root.child('Memo').text} {view['Memo']} point {pt['memo']} ({s['fname']})",
            "date": f"{c_dt.day:02d}-{MONTHS[c_dt.month - 1]}-{c_dt.year}",
            "time": f"{c_dt.hour:02d}:{c_dt.minute:02d}",
            "owner": sp["operator"],
            "BEAMKV": repr(float(sp["voltage_kV"])), "MAGCAM": mag,
            "XPOSITION": f"{pt['position_mm'][0]:.6f}", "YPOSITION": f"{pt['position_mm'][1]:.6f}",
            "ZPOSITION": f"{stage_z:g}", "ELEVANGLE": f"{dpar['ElevAng']:g}",
            "LIVETIME": repr(float(s["lt"])), "REALTIME": repr(float(s["rt"])),
            "FWHMMNKA": f"{dpar['MnKaRES']:g}",
            "comments": [f"JEOL {sp['instrument']} / {sp['detector']} / {sp['file_type']}",
                         f"source {pt['file']} sha256 {sp['sha256'][:16]}",
                         "TIME from SP3 Created (OLE date, 1/256 day resolution)",
                         f"parse_jeol_sp3.py {SCRIPT_VERSION} (GPL-3.0-or-later)"],
        }, {
            "JEOLFILE": s["fname"], "POINT": pt["memo"], "PROCTIME": sp["process_time"],
            "DEADTIME": f"{s['dt']:g}", "COUNTRATE": f"{s['cr']:g}",
            "XPIXEL": f"{pt['position_px'][0]:.4f}", "YPIXEL": f"{pt['position_px'][1]:.4f}",
            "UMPERPIXEL": f"{um_per_px:.8f}", "WORKDIST": f"{work_d:g}",
        })
        write_csv(csv_path, s["counts"], energy)
        written += [msa_path, csv_path]
        rd = rsciio.msa.file_reader(str(msa_path))[0]
        ax = rd["axes"][0]
        ok = (np.array_equal(rd["data"], s["counts"].astype(float)) and ax["scale"] == coef_a
              and ax["offset"] == coef_b and ax.get("units") == "keV" and ax["size"] == s["counts"].size)
        C.add(G, f"{msa_path.name}: rsciio.msa read-back", "counts/scale/offset/units identical",
              f"scale {ax['scale']!r}, offset {ax['offset']!r}, {ax.get('units')}, n={ax['size']}", ok)
        with open(csv_path, newline="", encoding="ascii") as f:
            rr = list(csv.reader(f))
        ok = (rr[0] == ["channel", "energy_keV", "counts"] and len(rr) == s["counts"].size + 1
              and all(int(r[0]) == i and int(r[2]) == int(s["counts"][i]) and abs(float(r[1]) - energy[i]) < 6e-7
                      for i, r in enumerate(rr[1:])))
        C.add(G, f"{csv_path.name}: read-back", f"header + {s['counts'].size} rows identical", f"{len(rr) - 1} rows", ok)
        sp["exports"] = {"msa": msa_path.name, "csv": csv_path.name, "tree_json": f"tree_{s['fname']}.json"}
    C.show(G)

    # ------------------------------------------------------------------ parser integrity summary
    section("7. Parser integrity and rosettasciio diagnostics")
    C.show("P. parser integrity")
    log(f"  minimal fix proposal written to {diff_path}")

    # ------------------------------------------------------------------ metadata.json + read-only proof
    after = snapshot(in_dir)
    unchanged = before == after
    C.add("R. read-only", "input files unchanged (SHA-256, size, mtime)", f"{len(before)} files",
          "unchanged" if unchanged else "CHANGED", unchanged)
    outputs = {p.name: sha256_file(p) for p in sorted(written)}  # this run's files only
    meta.update({
        "schema": "jeol-sp3-export/1",
        "generator": {"script": "parse_jeol_sp3.py", "version": SCRIPT_VERSION, "license": "GPL-3.0-or-later",
                      "run_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **versions},
        "license_boundary": "stand-alone GPL-3.0-or-later program; other software only reads the exported files",
        "input_folder": in_dir.name,
        "inputs": {k: {"sha256": v["sha256"], "bytes": v["bytes"]} for k, v in before.items()},
        "inputs_unchanged_after_run": unchanged,
        "outputs_sha256": outputs,
        "format_notes": {
            "tlv_record": "0x01 | int32 key_len | key (NUL-terminated) | int32 type | int32 nbytes | value | "
                          "child records... | 0xFF",
            "root_record": "same layout without the 0x01 marker: .asw key '' (12 zero bytes), .SP3 key 'EDS' "
                           "(16 bytes)",
            "type_codes": {str(k): v[0] for k, v in TLV_TYPES.items()},
            "value_records_with_children": "a record may carry a value AND child records (PARAMPAGEn, "
                                           "Match/<El>, Quant/<El>, DigData->Weight); rsciio 0.16.0 handles "
                                           "only *PAGE* keys -> TypeError",
            "float32_values": "summary values of float32 records are their shortest round-trip decimal; exact "
                              "binary values are in tree_*.json",
        },
        "project": {"file": asw_path.name, "sha256": sha256_bytes(asw_buf),
                    "FileType": asw_root.child("FileType").text, "Memo": asw_root.child("Memo").text,
                    "Version": asw_root.child("Version").scalar(), "tree_json": f"tree_{asw_path.name}.json"},
        "view": {"sample": str(sample["Memo"]), "view": str(view["Memo"]), "Mag": mag, "ScanSize_mm": scan_size,
                 "WorkD_mm": work_d, "Volt_kV": volt, "StageZ_mm": stage_z,
                 "stage_centre_mm": [f32(vmm[0]), f32(vmm[1])],
                 "fov_um": [fov_w_um, fov_h_um], "um_per_px": um_per_px,
                 "um_per_px_formula": f"ScanSize/Mag/{width_px} = {scan_size:g} mm/{mag}/{width_px}",
                 "image_px": [width_px, height_px],
                 "scan_grid_units": list(grid), "px_per_scan_unit": list(px_per_unit),
                 "image_origin_mm": list(origin),
                 "coordinate_convention": "x right, y down; px = 2003Position * px_per_scan_unit; "
                                          "mm = image_origin_mm + 2003Position * fov/grid"},
        "image": {"file": img_path.relative_to(base).as_posix(), "sha256": sha256_bytes(img_path.read_bytes()),
                  "bmp_header": bmp_info, "signal": str(image_item.get("Memo", "")), "export": tif_path.name,
                  "tiff_x_resolution_px_per_cm": px_per_cm,
                  "identical_copies": [k for k, v in before.items()
                                       if v["sha256"] == sha256_bytes(img_path.read_bytes())]},
        "scale_bar": {"file": "pnu.bmp", "label": imgtxt.get("SM_MICRON_MARKER"), "label_um": bar_um,
                      "inferred_bar_um": inferred_bar_um,
                      **(bar or {}), "expected_px": ((inferred_bar_um or bar_um) / um_per_px) if (inferred_bar_um or bar_um) else None,
                      "um_per_px_from_bar": ((inferred_bar_um or bar_um) / bar["length_px"]) if bar and (inferred_bar_um or bar_um) else None},
        "points": [{k: v for k, v in p.items() if k not in ("path", "outputs")} for p in points],
        "img_txt": imgtxt,
        "expectations": None if expect is None else {
            "schema": expect["schema"], "file": expect["_file"], "sha256": expect["_sha256"],
            "spectra_matching_acquisition": matches},
        "spectra": {s["fname"]: s["sp"] for s in spectra},
        "rsciio_diagnostics": {
            "extension_to_reader_mapping": sorted(jeol_api.extension_to_reader_mapping),
            "per_file": {s["fname"]: s["rsciio"] for s in spectra},
            "proposed_fix": DIFF_NAME,
        },
        "validation": [c.__dict__ for c in C.items],
    })
    asw_tree_path = output_path(out_dir, f"tree_{asw_path.name}.json")
    asw_tree_path.write_text(json.dumps(node_to_json(asw_root), ensure_ascii=False, allow_nan=False), encoding="utf-8")
    meta["outputs_sha256"][asw_tree_path.name] = sha256_file(asw_tree_path)
    meta_path = output_path(out_dir, "metadata.json")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1, allow_nan=False,
                                    default=lambda o: o.item() if hasattr(o, "item") else str(o)),
                         encoding="utf-8")
    back = json.loads(meta_path.read_text(encoding="utf-8"))
    C.add("R. read-only", "metadata.json parses back", "valid JSON", f"{len(back['spectra'])} spectra",
          len(back["spectra"]) == len(points))

    section("SUMMARY")
    C.show("R. read-only")
    n_pass, n_fail, n_warn, n_skip = (C.count(k) for k in ("PASS", "FAIL", "WARN", "SKIPPED"))
    log("")
    for c in C.items:
        if c.status in ("FAIL", "WARN"):
            log(f"  {c.status}: [{c.group}] {c.name}: expected {c.expected}; got {c.observed}. {c.note}")
    if n_skip:
        log(f"  SKIPPED: {n_skip} check(s) did not run and are NOT counted as passed:")
        for c in C.items:
            if c.status == "SKIPPED":
                log(f"    [{c.group}] {c.name} {c.expected}")
    log(f"COUNTS: PASS {n_pass}, WARN {n_warn}, SKIPPED {n_skip}, FAIL {n_fail}")
    if fatal:
        log(f"RESULT: STOPPED - {len(fatal)} file(s) not decodable safely; nothing declared successful.")
        rc = 2
    elif n_fail:
        log(f"RESULT: {n_fail} CHECK(S) FAILED ({n_pass} passed, {n_warn} warnings, {n_skip} skipped) - export NOT validated.")
        rc = 1
    else:
        log(f"RESULT: OK - no mandatory check failed ({n_pass} passed, {n_warn} warning(s), "
            f"{n_skip} skipped, see above).")
        rc = 0
    output_path(out_dir, "report.txt").write_text("\n".join(LOG) + "\n", encoding="utf-8")
    return rc


def main(argv=None) -> int:
    try:
        return run(argv)
    except Exception as e:  # noqa: BLE001 - missing record/file, unsupported image or rosettasciio version
        traceback.print_exc()
        print(f"FATAL: {type(e).__name__}: {e} - the session was NOT exported/validated", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

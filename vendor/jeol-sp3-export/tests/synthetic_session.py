# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: Apache-2.0
"""
Build a complete SYNTHETIC session in the JEOL "2003" record layout: a .asw
project, three .SP3 spectra, an 8-bit BMP image and the SEM side-cars img.txt
and pnu.bmp. It contains no measured data: every value below is made up.
Standard library only (no rosettasciio, no GPL code).

The single-spectrum generator this extends is make_synthetic_sp3.py, see
https://huggingface.co/datasets/nikidimitrow/jeol-sp3-synthetic

Usage:  python synthetic_session.py <new folder>
"""

import datetime as dt
import math
import struct
import sys
from pathlib import Path

CONTAINER, U16, I32, F32, F64, I32_ARR, F32_ARR, BOOL, STR = 0, 2, 3, 4, 5, 8, 9, 11, 12

# made-up acquisition
KV, MAG, SCAN_MM, WD, WD_SHOWN = 15.0, 500, 120.0, 8.2, 8
WIDTH, HEIGHT = 642, 450            # width not a multiple of 4: BMP rows are padded
GRID = (4096, 3072)                 # scan units of 2003Position
ORIGIN = (1.0, 2.0)                 # mm, top-left corner of the image
DATE = dt.date(2001, 2, 3)
NUM_CH, COEF_A, COEF_B = 1024, 0.01002, -0.006
LIVE, REAL = 20.0, 25.0
FOV_W = SCAN_MM / MAG               # mm
FOV_H = FOV_W / WIDTH * HEIGHT
BAR_UM, BAR_PX = 30, 80             # 30 um / (240 um / 642 px) = 80.25 px

# line centroids (keV) = intensity-weighted Ka1/Ka2 or La1/La2
CENTROID = {
    "V Ka": (4.95220 + 0.5 * 4.94464) / 1.5,
    "Fe Ka": (6.40384 + 0.5 * 6.39084) / 1.5,
    "Cu Ka": (8.04778 + 0.5 * 8.02783) / 1.5,
    "Ag La": (2.98431 + 0.11 * 2.97821) / 1.11,
}
Z = {"V": 23, "Fe": 26, "Cu": 29, "Ag": 47}
# file -> (memo, scan units, {line: peak height}, {element: made-up mass %})
SPECTRA = {
    "S1.SP3": ("001", (1000, 600), {"V Ka": 9000, "Cu Ka": 4000}, {"V": 63.6, "Cu": 36.4}),
    "S2.SP3": ("002", (2200, 1500), {"Fe Ka": 7000, "Cu Ka": 3000}, {"Fe": 71.25, "Cu": 28.75}),
    "S3.SP3": ("003", (3300, 2400), {"Ag La": 6000, "V Ka": 5000}, {"Ag": 55.0, "V": 45.0}),
}


def value_bytes(t, v):
    if t == CONTAINER:
        return b""
    if t == STR:
        return v.encode("ascii" if v.isascii() else "shift_jis") + b"\x00"
    if t == BOOL:
        return bytes([bool(v)])
    if t in (I32_ARR, F32_ARR):
        return struct.pack(f"<{len(v)}{'i' if t == I32_ARR else 'f'}", *v)
    return struct.pack("<" + {U16: "H", I32: "i", F32: "f", F64: "d"}[t], v)


def rec(key, t=CONTAINER, value=None, children=(), marker=True):
    """One record: 0x01 | len | key | type | nbytes | value | children | 0xFF."""
    k = key.encode("ascii") + b"\x00" if key else b""
    v = value_bytes(t, value)
    return ((b"\x01" if marker else b"") + struct.pack("<i", len(k)) + k + struct.pack("<ii", t, len(v)) + v
            + b"".join(children) + b"\xff")


def channel(energy):
    return (energy - COEF_B) / COEF_A


def counts(peaks, sigma_kev=0.060):
    out = []
    for ch in range(NUM_CH):
        e = COEF_A * ch + COEF_B
        y = 40.0 + sum(h * math.exp(-0.5 * ((e - CENTROID[ln]) / sigma_kev) ** 2) for ln, h in peaks.items())
        out.append(int(round(y)))
    return out


def count_rate(fname):
    return float(round(sum(counts(SPECTRA[fname][2])) / LIVE))


def build_sp3(fname, coef_a=COEF_A, peak_shift_ch=0, rate_factor=1.0, voltage=KV, operator="nobody", oxide_mode=False):
    memo, _, peaks, quant = SPECTRA[fname]
    raw, rate = counts(peaks), count_rate(fname) * rate_factor
    created = float((DATE - dt.date(1899, 12, 30)).days) + 0.5
    return rec("EDS", marker=False, children=[
        rec("Number", I32, int(memo)),
        rec("FileType", STR, "JED2003spc.1"),
        rec("TemplateName", STR, "T2"),
        rec("BgnEnergy", F64, 0.0),
        rec("CoefA", F64, coef_a),
        rec("CoefB", F64, COEF_B),
        rec("Created", F64, created),
        rec("Operator", STR, operator),
        rec("Params", children=[
            rec("PARAMPAGE0", STR, "SEM", children=[
                *(rec(k, F32, v) for k, v in (
                    ("MnKaRES", 140.0), ("WorkD", WD), ("InsD", 40.0), ("XtiltAng", 0.0), ("TakeAng", 30.0),
                    ("IncAng", 90.0), ("DetH", 12.0), ("DirAng", 90.0), ("ElevAng", 30.0), ("ScanSize", SCAN_MM))),
                rec("SEM", STR, "SYNTHETIC-SEM"),
                rec("DetT", STR, "SYNTHETIC-DET"),
            ]),
            rec("PARAMPAGE1", STR, "EDXRF", children=[rec("NumCH", I32, NUM_CH), rec("CH Res", F64, 0.01)]),
        ]),
        rec("Voltage", F64, voltage),
        rec("Current", F64, 1e-9),
        rec("CurrentValid", BOOL, False),
        rec("RawData", I32_ARR, raw),
        rec("RealTime", F64, REAL),
        rec("LiveTime", F64, LIVE),
        rec("DeadTime", F64, 100 * (1 - LIVE / REAL)),
        rec("DeadTimeNum", I32, 10),
        rec("DeadTimeSum", F64, 1000 * (1 - LIVE / REAL)),
        rec("CountRate", F64, rate),
        rec("CountRateNum", I32, 10),
        rec("CountRateSum", F64, 10 * rate),
        rec("Match", children=[  # value-carrying records WITH children: rosettasciio 0.16.0 raises TypeError
            rec(el, U16, Z[el], children=[rec("LineInfo", children=[rec("0", children=[
                rec("Elemname", STR, el), rec("Linename", STR, ln.split()[1]), rec("Energy", F64, CENTROID[ln])])])])
            for ln in peaks for el in [ln.split()[0]]]),
        rec("Quant", children=(
            [rec("O", U16, 8, children=[rec("ChemWeight", F64, 0.0), rec("Formula", STR, "O"), rec("Weight", F64, 0.0)])]
            + [rec(el, U16, Z[el], children=[
                rec("ChemWeight", F64, 0.0), rec("Formula", STR, f"{el}O"), rec("Weight", F64, pct + 0.001)])
               for el, pct in quant.items()]
        ) if oxide_mode else [
            rec(el, U16, Z[el], children=[rec("ChemWeight", F64, pct + 0.001)]) for el, pct in quant.items()]),
        rec("PeakTable", children=[
            rec(str(i), children=[rec("Pos", I32, int(round(channel(CENTROID[ln]))) + peak_shift_ch)])
            for i, ln in enumerate(peaks)]),
    ])


def position_mm(units):
    return [ORIGIN[0] + units[0] * FOV_W / GRID[0], ORIGIN[1] + units[1] * FOV_H / GRID[1]]


def build_asw(files=tuple(SPECTRA), fov_w=FOV_W, image_ref=None, labels=None, project="SYN", view_name="ViewA",
              folder="SampleA\\ViewA"):
    """labels: {file: point label} to use instead of the ones in SPECTRA."""
    image_ref = image_ref or f"\\{folder}\\image.BMP"

    def item(i, memo, mm, keyword, units, filename):
        return rec(str(i), children=[
            rec("Memo", STR, memo), rec("PositionMM", F32_ARR, mm), rec("Keyword", STR, keyword),
            rec("2003Position", I32_ARR, units), rec("2003ItemID", I32, i * 100), rec("Filename", STR, filename)])
    items = [item(0, "SEI", [*ORIGIN, ORIGIN[0] + FOV_W, ORIGIN[1] + FOV_H], "BMP,", [0, 0, WIDTH, HEIGHT], image_ref)]
    for i, f in enumerate(files, 1):
        memo, units, _, _ = SPECTRA[f]
        memo = (labels or {}).get(f, memo)
        items.append(item(i, memo, position_mm(units) * 2, "EDS,", [*units, *units], f"\\{folder}\\{f}"))
    centre = [ORIGIN[0] + FOV_W / 2, ORIGIN[1] + FOV_H / 2]
    view = rec("0", children=[
        rec("Memo", STR, view_name), rec("PositionMM", F32_ARR, centre + [0.0, 0.0]),
        rec("2003PositionMM", F32_ARR, centre + [fov_w, FOV_H]), rec("Mag", I32, MAG), rec("ScanSize", F32, SCAN_MM),
        rec("WorkD", F32, WD), rec("Volt", F32, KV), rec("StageZ", F32, 9.0), rec("ViewData", children=items)])
    return rec("", marker=False, children=[
        rec("FileType", STR, "Analysis Station"), rec("Memo", STR, project), rec("Version", I32, 2),
        rec("SampleInfo", children=[rec("0", children=[rec("Memo", STR, "SampleA"),
                                                       rec("ViewInfo", children=[view])])])])


def build_bmp(width, height, pixel):
    """8-bit greyscale BMP, bottom-up rows padded to 4 bytes; pixel(x, y) -> 0..255."""
    pad = b"\x00" * (-width % 4)
    rows = b"".join(bytes(pixel(x, y) for x in range(width)) + pad for y in reversed(range(height)))
    palette = b"".join(bytes((i, i, i, 0)) for i in range(256))
    offset = 14 + 40 + len(palette)
    return (struct.pack("<2sIHHI", b"BM", offset + len(rows), 0, 0, offset)
            + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 8, 0, len(rows), 0, 0, 256, 0) + palette + rows)


def build_img_txt():
    lines = ["$CM_FORMAT SYNTHETIC", f"$CM_DATE {DATE.isoformat()}", f"$CM_ACCEL_VOLT {KV:g}", f"$CM_MAG {MAG}",
             f"$$SM_MICRON_MARKER {BAR_UM}\u03bcm", f"$$SM_WD {WD_SHOWN}"]
    return ("\r\n".join(lines) + "\r\n").encode("cp932")


def write_session(folder):
    folder = Path(folder)
    view = folder / "SampleA" / "ViewA"
    view.mkdir(parents=True)
    (folder / "synthetic.asw").write_bytes(build_asw())
    for f in SPECTRA:
        (view / f).write_bytes(build_sp3(f))
    (view / "image.BMP").write_bytes(build_bmp(WIDTH, HEIGHT, lambda x, y: (x * 3 + y * 5) % 251))
    (folder / "img.txt").write_bytes(build_img_txt())
    (folder / "pnu.bmp").write_bytes(build_bmp(
        WIDTH, 24, lambda x, y: 255 if 500 <= x < 500 + BAR_PX and 10 <= y < 14 else 0))
    return folder


def expectations():
    """Matching expectations file content (examples/expectations.example.json)."""
    return {
        "schema": "jeol-sp3-export/expect/1",
        "description": "SYNTHETIC example: matches the made-up session written by tests/synthetic_session.py",
        "acquisition": {
            "voltage_kV": KV, "wd_mm": WD_SHOWN, "mag": MAG, "pixels": [WIDTH, HEIGHT], "process_time": "T2",
            "date": DATE.isoformat(), "instrument": "SYNTHETIC-SEM", "live_time_s": LIVE, "real_time_s": REAL,
            "dead_time_pct": 20.0, "count_rate_cps": count_rate("S1.SP3")},
        "lines": {"V Ka": {"components": [[4.95220, 1.0], [4.94464, 0.5]]}},
        "spectra": {f: {"lines": list(peaks), "two_strongest": list(peaks), "quant_mass_pct": quant}
                    for f, (_, _, peaks, quant) in SPECTRA.items()},
    }


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print("wrote", write_session(sys.argv[1]))

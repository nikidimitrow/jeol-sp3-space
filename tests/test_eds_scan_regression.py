# SPDX-FileCopyrightText: 2026 Nikolay Dimitrow
# SPDX-License-Identifier: Apache-2.0
"""Synthetic physics regression tests for eds_scan minor-line & candidate-guard upgrades."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eds_scan.physics import detector_sigma_keV
from eds_scan.scanner import scan_spectrum


def make_spectrum(peaks: list[tuple[float, float]], bg: float = 200.0, fwhm_mn: float = 129.0, seed: int = 42):
    rng = np.random.default_rng(seed)
    e = np.arange(2048, dtype=np.float64) * 0.01
    lam = np.full_like(e, bg)
    for en, height in peaks:
        sg = detector_sigma_keV(en, fwhm_mn)
        lam += height * np.exp(-0.5 * ((e - en) / sg) ** 2)
    c = rng.poisson(np.maximum(lam, 0.1)).astype(np.float64)
    return e, c


def test_au_ag_electrum_with_au_ll_and_la2_does_not_false_trigger_w():
    # Realistic Au-Ag electrum: Au La1 + Au La2 (9.628) + Au Lb1 + Au Ll (8.494) + Au M-lines + Ag L-lines
    e, c = make_spectrum([
        (2.118, 28000), (2.203, 15000), (2.408, 2500),
        (2.984, 5000), (3.151, 2600),
        (8.494, 800), (9.628, 2200), (9.713, 20000), (11.443, 12000),
    ], bg=300.0)
    rep = scan_spectrum(e, c, ["Au", "Ag"], voltage_kV=20.0)
    hi_els = {f.element for f in rep.findings if f.confidence == "HIGH"}
    assert "W" not in hi_els


def test_sn_oxide_with_sn_lb3_and_lg23_does_not_false_trigger_te():
    e, c = make_spectrum([
        (0.525, 4000), (3.044, 1200), (3.443, 30000), (3.663, 16000),
        (3.750, 4200), (3.905, 4500), (4.131, 2400), (4.381, 1100),
        (8.041, 6000), (8.905, 800),
    ], bg=400.0)
    rep = scan_spectrum(e, c, ["Sn", "O", "Cu"], voltage_kV=20.0)
    hi_els = {f.element for f in rep.findings if f.confidence == "HIGH"}
    assert "Te" not in hi_els


def test_galena_with_pb_mg_does_not_false_trigger_ag():
    e, c = make_spectrum([
        (2.307, 15000), (2.342, 25000), (2.444, 14000), (2.654, 1800),
        (10.449, 1100), (10.551, 10000), (12.614, 6500),
    ], bg=400.0)
    rep = scan_spectrum(e, c, ["Pb", "S"], voltage_kV=20.0)
    hi_els = {f.element for f in rep.findings if f.confidence == "HIGH"}
    assert "Ag" not in hi_els


def test_isolated_cl_ka_in_ca_silicate_detected_as_cl_not_ag():
    # Ca-Si-Mg silicate with an unquantified Cl Ka peak (2.622 keV) + Si+Mg pile-up near Ag La (2.994)
    e, c = make_spectrum([
        (0.525, 6000), (1.254, 4000), (1.740, 18000), (1.837, 600),
        (2.622, 600), (2.994, 120), (3.690, 16000), (4.013, 2200),
    ], bg=250.0)
    rep = scan_spectrum(e, c, ["O", "Mg", "Si", "Ca"], voltage_kV=20.0)
    hi_els = {f.element for f in rep.findings if f.confidence in ("HIGH", "MEDIUM")}
    assert "Ag" not in hi_els
    assert "Cl" in hi_els


def test_genuine_missed_sb_in_pb_cu_s_still_detected_high():
    # Synthetic genuine missed Sb L-series in a Pb-Cu-S-O sulfosalt
    e, c = make_spectrum([
        (0.525, 2500), (2.307, 10000), (2.342, 16000), (2.444, 8000), (2.654, 900),
        (3.604, 700), (3.844, 380), (4.101, 120),
        (8.041, 6000), (8.905, 800), (10.551, 5000), (12.614, 3200),
    ], bg=300.0)
    rep = scan_spectrum(e, c, ["O", "Cu", "S", "Pb"], voltage_kV=20.0)
    sb_hits = [f for f in rep.findings if f.element == "Sb" and f.confidence == "HIGH"]
    assert len(sb_hits) == 1
    assert len(sb_hits[0].lines_detected) >= 2

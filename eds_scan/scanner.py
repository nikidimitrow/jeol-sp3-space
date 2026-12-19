# SPDX-FileCopyrightText: 2026 Nikolay Dimitrow
# SPDX-License-Identifier: Apache-2.0
"""
Weighted bounded active-set NNLS missed-element scanner with:
  - physically bounded K-beta/K-alpha and L-beta/L-alpha ratios for reported elements,
  - automatic bounded Si-escape and two-photon pile-up (K+K, K+L, L+L) modeling,
  - wide heavy-element L-shell windows (including Pb/Bi Lb1) and low-E0 M-shell fallback,
  - greedy iterative forward selection (adds one confirmed element per pass so
    multi-element mixtures and secondary-line collisions resolve cleanly).
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from .physics import ELEMENT_LINES, SI_KA_KEV, detector_sigma_keV, f_test_pvalue


@dataclass
class LineFit:
    name: str
    energy_keV: float
    height_counts: float
    height_error: float
    sigma: float


@dataclass
class ArtifactHit:
    kind: str               # "pile_up" or "si_escape"
    label: str              # e.g. "sum(S Ka+Fe La)" or "esc(Fe Ka)"
    energy_keV: float
    height_counts: float
    sigma: float


@dataclass
class Finding:
    element: str
    confidence: str         # "HIGH", "MEDIUM", or "ARTIFACT_NOTE"
    primary_line: str
    primary_keV: float
    primary_counts: float
    primary_sigma: float
    lines_detected: list[LineFit]
    chi2_red_before: float
    chi2_red_after: float
    delta_chi2: float
    f_stat: float
    p_value: float
    shift_eV: float
    width_factor: float
    note: str = ""


@dataclass
class ScanReport:
    point: str
    file: str
    reported_elements: list[str]
    voltage_kV: float
    fwhm_mn_eV: float
    artifacts: list[ArtifactHit] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def load_spectrum(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Load (energy_keV, counts) from an exported .csv or ISO 22029 .msa file."""
    if path.suffix.lower() == ".msa":
        return _load_msa(path)
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    e = np.array([float(r["energy_keV"]) for r in rows], dtype=np.float64)
    c = np.array([float(r["counts"]) for r in rows], dtype=np.float64)
    return e, c


def _load_msa(path: Path) -> tuple[np.ndarray, np.ndarray]:
    offset, xperchan, xunits = 0.0, 0.01, "keV"
    counts: list[float] = []
    in_data = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            key, _, rest = line[1:].partition(":")
            key = key.strip().upper()
            val = rest.strip()
            if key.startswith("SPECTRUM"):
                in_data = True
            elif key.startswith("ENDOFDATA"):
                break
            elif key.startswith("OFFSET"):
                offset = float(val.split()[0])
            elif key.startswith("XPERCHAN"):
                xperchan = float(val.split()[0])
            elif key.startswith("XUNITS"):
                xunits = val.split()[0].lower()
        elif in_data:
            for tok in line.replace(",", " ").split():
                counts.append(float(tok))
    c = np.array(counts, dtype=np.float64)
    scale = 1e-3 if xunits == "ev" else 1.0
    e = (offset + xperchan * np.arange(c.size, dtype=np.float64)) * scale
    return e, c


def nnls_active_set(
    a: np.ndarray,
    y: np.ndarray,
    weight: np.ndarray,
    n_nonneg: int,
    compute_err: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """Weighted least squares with non-negativity on columns [0, n_nonneg); background columns unconstrained."""
    n_cols = a.shape[1]
    active = list(range(n_nonneg))
    bg_cols = list(range(n_nonneg, n_cols))
    aw = a * weight[:, None]
    yw = y * weight
    g_full = aw.T @ aw
    rhs_full = aw.T @ yw
    while True:
        cols = active + bg_cols
        g_sub = g_full[np.ix_(cols, cols)]
        rhs_sub = rhs_full[cols]
        chol = None
        try:
            chol = np.linalg.cholesky(g_sub)
            p_sub = np.linalg.solve(chol.T, np.linalg.solve(chol, rhs_sub))
        except np.linalg.LinAlgError:
            p_sub = np.linalg.lstsq(aw[:, cols], yw, rcond=None)[0]
        neg = [(p_sub[i], active[i]) for i in range(len(active)) if p_sub[i] < 0.0]
        if not neg:
            p = np.zeros(n_cols, dtype=np.float64)
            err = np.zeros(n_cols, dtype=np.float64)
            for idx, col in enumerate(cols):
                p[col] = p_sub[idx]
            if compute_err:
                try:
                    if chol is not None:
                        inv_l = np.linalg.solve(chol, np.eye(len(cols), dtype=np.float64))
                        cov_diag = np.einsum("ij,ij->j", inv_l, inv_l)
                    else:
                        cov_diag = np.diag(np.linalg.pinv(g_sub))
                    for idx, col in enumerate(cols):
                        err[col] = math.sqrt(max(0.0, float(cov_diag[idx])))
                except np.linalg.LinAlgError:
                    pass
            return p, err
        active.remove(min(neg)[1])


def _bounded_nnls(
    a: np.ndarray,
    y: np.ndarray,
    weight: np.ndarray,
    n_nonneg: int,
    upper_bounds: dict[int, float] | None = None,
    compute_err: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """Weighted NNLS with physical upper bounds on specified non-negative columns."""
    p, err = nnls_active_set(a, y, weight, n_nonneg, compute_err=compute_err)
    if not upper_bounds:
        return p, err
    clamped: dict[int, float] = {}
    for _ in range(len(upper_bounds)):
        violated = [(p[col] - ub, col, ub) for col, ub in upper_bounds.items() if col not in clamped and p[col] > ub]
        if not violated:
            break
        _, col, ub = max(violated)
        clamped[col] = ub
        fixed_y = y - sum(a[:, k] * v for k, v in clamped.items())
        free_cols = [i for i in range(a.shape[1]) if i not in clamped]
        free_nonneg = sum(1 for i in free_cols if i < n_nonneg)
        p_sub, err_sub = nnls_active_set(a[:, free_cols], fixed_y, weight, free_nonneg, compute_err=compute_err)
        p = np.zeros(a.shape[1], dtype=np.float64)
        err = np.zeros(a.shape[1], dtype=np.float64)
        for idx, fc in enumerate(free_cols):
            p[fc] = p_sub[idx]
            err[fc] = err_sub[idx]
        for k, v in clamped.items():
            p[k] = v
            err[k] = 0.0
    return p, err


def _estimate_net_height(e: np.ndarray, c: np.ndarray, line_keV: float) -> float:
    """Quick local net height estimate around line_keV (peak minus wing median)."""
    idx = int(np.argmin(np.abs(e - line_keV)))
    peak = float(c[max(0, idx - 3):min(len(c), idx + 4)].max())
    left = c[max(0, idx - 28):max(0, idx - 16)]
    right = c[min(len(c), idx + 16):min(len(c), idx + 28)]
    wings = np.concatenate([left, right]) if (left.size + right.size) else np.array([0.0])
    bg = float(np.percentile(wings, 25))
    return max(0.0, peak - bg)


def _reported_shell_bounds(
    reported: list[str],
    e: np.ndarray,
    c: np.ndarray,
    voltage_kV: float,
) -> dict[str, float]:
    """
    Physical upper bounds on well-separated secondary lines (Kb/Ka for Ca..Se where
    e_kb - e_ka >= 0.30 keV, and Lb/La for L-series) so an unconstrained secondary line
    cannot absorb a hidden element (e.g. V Ka under Ti Kb, Mn Ka under Cr Kb).
    """
    bounds: dict[str, float] = {}
    for el in reported:
        lines = ELEMENT_LINES.get(el, {})
        ka_name = f"{el} Ka"
        kb_name = f"{el} Kb"
        if ka_name in lines and kb_name in lines:
            e_ka = lines[ka_name][0]
            e_kb, rel_kb = lines[kb_name]
            if (e_kb - e_ka) >= 0.30 and e_ka < voltage_kV - 0.5 and e_kb < voltage_kV - 0.5:
                h_ka = _estimate_net_height(e, c, e_ka)
                if h_ka >= 2000.0:
                    bounds[kb_name] = h_ka * rel_kb * 1.18
        la_name = f"{el} La"
        lb1_name = f"{el} Lb1"
        if la_name in lines and lb1_name in lines:
            e_la = lines[la_name][0]
            e_lb1, rel_lb1 = lines[lb1_name]
            if (e_lb1 - e_la) >= 0.30 and e_la < voltage_kV - 0.5 and e_lb1 < voltage_kV - 0.5:
                h_la = _estimate_net_height(e, c, e_la)
                if h_la >= 2000.0:
                    bounds[lb1_name] = h_la * rel_lb1 * 1.30
    return bounds


def candidate_artifact_lines(
    reported: list[str],
    e: np.ndarray,
    c: np.ndarray,
    voltage_kV: float,
) -> dict[str, tuple[float, float]]:
    """
    Generate Si-escape and two-photon pile-up (K+K, K+L, L+L) energies with physical
    upper bounds on amplitude: label -> (energy_keV, max_physical_counts).
    """
    strong: list[tuple[str, float, float]] = []
    for el in reported:
        for lname, (en, rel_w) in ELEMENT_LINES.get(el, {}).items():
            if en > voltage_kV - 0.5 or en > float(e[-1]) - 0.2:
                continue
            # Skip weak minor lines (<20% weight, e.g. Ll, La2, Lg2,3, Mg, Si Kb) from pile-up combinations
            if rel_w < 0.20 or lname.endswith((" Ll", " La2")):
                continue
            h = _estimate_net_height(e, c, en)
            if h >= 1500.0:
                strong.append((lname, en, h))
    strong.sort(key=lambda t: -t[2])
    top = strong[:8]

    arts: dict[str, tuple[float, float]] = {}
    for lname, en, h in top:
        if en > SI_KA_KEV + 0.30:
            ub = 0.025 * h
            if ub >= 25.0:
                arts[f"esc({lname})"] = (en - SI_KA_KEV, ub)
    for i, (n1, e1, h1) in enumerate(top):
        for n2, e2, h2 in top[i:]:
            esum = e1 + e2
            ub = 0.030 * min(h1, h2)
            if 0.60 <= esum <= min(voltage_kV - 0.5, float(e[-1]) - 0.2) and ub >= 25.0:
                arts[f"sum({n1}+{n2})"] = (esum, ub)
    return arts


def _fit_window(
    e: np.ndarray,
    c: np.ndarray,
    base_lines: dict[str, float],
    cand_lines: dict[str, float],
    lo: float,
    hi: float,
    fwhm_mn_eV: float,
    base_upper: dict[str, float] | None = None,
) -> tuple[float, float, int, int, dict[str, tuple[float, float]], float, float]:
    mask = (e >= lo) & (e <= hi)
    ew, cw = e[mask], c[mask]
    if ew.size < 16:
        return 0.0, 0.0, 1, 1, {}, 0.0, 1.0
    weight = 1.0 / np.sqrt(np.maximum(cw, 1.0))
    x = (ew - ew.mean()) / max(0.5 * (hi - lo), 0.1)
    bg = [np.ones_like(x), x, x * x]

    in_base = {k: v for k, v in base_lines.items() if lo - 0.25 <= v <= hi + 0.25}
    in_cand = {k: v for k, v in cand_lines.items() if lo <= v <= hi}
    if not in_cand:
        return 0.0, 0.0, 1, 1, {}, 0.0, 1.0

    base_names = list(in_base)
    cand_names = list(in_cand)
    all_names = base_names + cand_names
    ub_map = {i: base_upper[n] for i, n in enumerate(base_names) if base_upper and n in base_upper}
    base_e = [in_base[n] for n in base_names]
    base_s = [detector_sigma_keV(en, fwhm_mn_eV) for en in base_e]
    cand_e = [in_cand[n] for n in cand_names]
    cand_s = [detector_sigma_keV(en, fwhm_mn_eV) for en in cand_e]

    shifts = (-0.010, -0.005, 0.0, 0.005, 0.010)
    widths = (0.93, 0.97, 1.00, 1.03, 1.07, 1.11)

    df_added = len(cand_names)
    ndf_full = max(1, int(ew.size - len(all_names) - len(bg) - 2))

    def _eval_point(shift: float, width: float) -> tuple[float, float]:
        b_peaks = [
            np.exp(-0.5 * ((ew - en - shift) / (sg * width)) ** 2)
            for en, sg in zip(base_e, base_s)
        ]
        a_base = np.array(b_peaks + bg).T
        p_b, _ = _bounded_nnls(a_base, cw, weight, len(b_peaks), ub_map, compute_err=False)
        chi2_b = float((((a_base @ p_b - cw) * weight) ** 2).sum())

        c_peaks = [
            np.exp(-0.5 * ((ew - en - shift) / (sg * width)) ** 2)
            for en, sg in zip(cand_e, cand_s)
        ]
        a_all = np.array(b_peaks + c_peaks + bg).T
        p_a, _ = _bounded_nnls(a_all, cw, weight, len(all_names), ub_map, compute_err=False)
        chi2_a = float((((a_all @ p_a - cw) * weight) ** 2).sum())
        return chi2_b, chi2_a

    # Fast pre-check at nominal calibration: skip full (shift, width) grid when the
    # window already fits cleanly and adding the candidate gives negligible gain.
    chi2_b0, chi2_a0 = _eval_point(0.0, 1.0)
    if (chi2_b0 - chi2_a0) < 18.0 and (chi2_b0 / ndf_full) < 1.8:
        return chi2_b0, chi2_a0, df_added, ndf_full, {n: (0.0, 0.0) for n in cand_names}, 0.0, 1.0

    best_chi2_base = chi2_b0
    best_chi2_with = chi2_a0
    best_shift = 0.0
    best_width = 1.0

    for shift in shifts:
        for width in widths:
            if shift == 0.0 and width == 1.0:
                continue
            chi2_b, chi2_a = _eval_point(shift, width)
            if chi2_b < best_chi2_base:
                best_chi2_base = chi2_b
            if chi2_a < best_chi2_with:
                best_chi2_with = chi2_a
                best_shift = shift
                best_width = width

    for dshift, dwidth in ((-0.0025, 0.0), (0.0025, 0.0), (0.0, -0.015), (0.0, 0.015)):
        shift = best_shift + dshift
        width = best_width + dwidth
        chi2_b, chi2_a = _eval_point(shift, width)
        if chi2_b < best_chi2_base:
            best_chi2_base = chi2_b
        if chi2_a < best_chi2_with:
            best_chi2_with = chi2_a
            best_shift = shift
            best_width = width

    b_peaks = [
        np.exp(-0.5 * ((ew - en - best_shift) / (sg * best_width)) ** 2)
        for en, sg in zip(base_e, base_s)
    ]
    c_peaks = [
        np.exp(-0.5 * ((ew - en - best_shift) / (sg * best_width)) ** 2)
        for en, sg in zip(cand_e, cand_s)
    ]
    a_all = np.array(b_peaks + c_peaks + bg).T
    p_a, e_a = _bounded_nnls(a_all, cw, weight, len(all_names), ub_map, compute_err=True)
    best_amps = {
        n: (float(p_a[len(base_names) + i]), float(e_a[len(base_names) + i]))
        for i, n in enumerate(cand_names)
    }

    df_added = len(cand_names)
    ndf_full = max(1, int(ew.size - len(all_names) - len(bg) - 2))
    return best_chi2_base, best_chi2_with, df_added, ndf_full, best_amps, best_shift, best_width


def _detect_artifacts(
    e: np.ndarray,
    c: np.ndarray,
    base_lines: dict[str, float],
    arts: dict[str, tuple[float, float]],
    fwhm_mn_eV: float,
) -> list[ArtifactHit]:
    """Identify which generated pile-up / Si-escape artifacts are visibly present (>= 5 sigma)."""
    hits: list[ArtifactHit] = []
    for label, (en, max_amp) in sorted(arts.items(), key=lambda kv: kv[1][0]):
        if any(abs(en - be) < 0.08 for be in base_lines.values()):
            continue
        lo = max(0.35, en - 0.25)
        hi = min(float(e[-1]) - 0.1, en + 0.25)
        chi2_b, chi2_a, _, _, amps, _, _ = _fit_window(e, c, base_lines, {label: en}, lo, hi, fwhm_mn_eV)
        val, err = amps.get(label, (0.0, 0.0))
        sig = val / err if err > 0 else 0.0
        if sig >= 5.0 and (chi2_b - chi2_a) >= 35.0 and val <= 1.25 * max_amp:
            kind = "pile_up" if label.startswith("sum(") else "si_escape"
            hits.append(ArtifactHit(kind=kind, label=label, energy_keV=round(en, 3),
                                    height_counts=round(val, 1), sigma=round(sig, 1)))
    hits.sort(key=lambda h: -h.sigma)
    kept: list[ArtifactHit] = []
    for h in hits:
        if any(abs(h.energy_keV - k.energy_keV) < 0.06 for k in kept):
            continue
        kept.append(h)
    kept.sort(key=lambda h: h.energy_keV)
    return kept


def _scan_one_pass(
    e: np.ndarray,
    c: np.ndarray,
    current_elements: list[str],
    voltage_kV: float,
    fwhm_mn_eV: float,
    min_sigma: float,
    max_pvalue: float,
    include_low_energy_oxygen: bool,
    compute_artifacts: bool = True,
) -> tuple[list[Finding], list[ArtifactHit]]:
    reported_set = set(current_elements)
    base_lines: dict[str, float] = {}
    for el in current_elements:
        for lname, (en, _) in ELEMENT_LINES.get(el, {}).items():
            if en < voltage_kV - 0.5:
                base_lines[lname] = en
    if "C" not in reported_set:
        base_lines["C Ka (coating)"] = 0.277

    shell_ub = _reported_shell_bounds(current_elements, e, c, voltage_kV)
    arts_full = candidate_artifact_lines(current_elements, e, c, voltage_kV)
    arts_e = {k: v[0] for k, v in arts_full.items()}
    arts_ub = {k: v[1] for k, v in arts_full.items()}
    base_with_arts = {**base_lines, **arts_e}
    all_ub = {**shell_ub, **arts_ub}
    artifact_hits = _detect_artifacts(e, c, base_lines, arts_full, fwhm_mn_eV) if compute_artifacts else []

    def _neighbor_peak_ratio(en: float, amp: float) -> float:
        worst = 0.0
        for be in base_lines.values():
            if abs(en - be) <= 0.16:
                bh = _estimate_net_height(e, c, be)
                worst = max(worst, bh / max(amp, 1.0))
        return worst

    def _is_line_obstructed(en: float, amp: float) -> bool:
        if any(abs(en - be) < 0.055 for be in base_lines.values()):
            return True
        if any(abs(en - ae) < 0.055 and ub >= 0.25 * max(amp, 1.0) for ae, ub in arts_full.values()):
            return True
        return _neighbor_peak_ratio(en, amp) > 35.0

    raw_findings: list[Finding] = []
    min_energy = 0.45 if include_low_energy_oxygen else 0.90
    max_energy = min(voltage_kV - 1.5, float(e[-1]) - 0.3)

    for el, lines in ELEMENT_LINES.items():
        if el in reported_set or el in ("C", "N"):
            continue
        usable = {n: en for n, (en, _) in lines.items() if min_energy <= en <= max_energy}
        if not usable:
            continue
        primary_name = next(iter(usable))
        primary_e = usable[primary_name]

        max_span = 2.4 if primary_e >= 8.0 else 1.5
        primary_near_base = any(abs(primary_e - be) < 0.060 for be in base_lines.values())

        fam_lines = {primary_name: primary_e}
        for n, en in usable.items():
            if n == primary_name or abs(en - primary_e) > max_span:
                continue
            rel_w = lines[n][1]
            # Minor sub-lines (Ll, Lg2,3, La2, Lb3, Si/Al Kb) explain reported peaks in base_lines
            # but must not act as free candidate degrees of freedom that hijack unrelated peaks (e.g. Cl Ka as Ag Ll, Ca Ka as Sn Lb3).
            if rel_w < 0.08 or n.endswith((" Ll", " La2", " Lg2,3", " Lb3")):
                continue
            if not primary_near_base and rel_w < 0.25 and any(abs(en - be) < 0.15 for be in base_lines.values()):
                continue
            fam_lines[n] = en

        lo = max(0.32 if primary_e < 0.7 else 0.38, min(fam_lines.values()) - 0.25)
        hi = min(float(e[-1]) - 0.1, max(fam_lines.values()) + 0.35)

        chi2_b, chi2_a, df_add, ndf, amps, shift, width = _fit_window(
            e, c, base_with_arts, fam_lines, lo, hi, fwhm_mn_eV, base_upper=all_ub
        )
        dchi2 = max(0.0, chi2_b - chi2_a)
        chi2_red_b = chi2_b / ndf
        chi2_red_a = chi2_a / ndf
        f_stat, p_val = f_test_pvalue(chi2_b, chi2_a, df_add, ndf)

        p_val_c, p_err_c = amps.get(primary_name, (0.0, 0.0))
        p_sig = (p_val_c / p_err_c) if p_err_c > 0 else 0.0
        sig_lines = [
            LineFit(name=n, energy_keV=fam_lines[n], height_counts=round(v, 1),
                    height_error=round(u, 1), sigma=round(v / u, 1))
            for n, (v, u) in amps.items()
            if u > 0 and (v / u) >= 4.0
        ]

        on_bounded_secondary = any(
            abs(primary_e - base_lines[bn]) < 0.060 for bn in shell_ub if bn in base_lines
        )
        bounded_excess_confirmed = (
            on_bounded_secondary and p_sig >= 7.0 and chi2_red_b >= 2.5 and chi2_red_a <= 2.2
            and (chi2_red_b - chi2_red_a) >= 1.2
        )

        unobstructed = [
            lf for lf in sig_lines
            if lines.get(lf.name, (0.0, 1.0))[1] >= 0.14
            and not _is_line_obstructed(lf.energy_keV, lf.height_counts)
        ]
        primary_obstructed = _is_line_obstructed(primary_e, p_val_c)

        # For obstructed primaries: require either an unobstructed companion line (Pb Lb1, Ti Kb, Sb Lb1)
        # or a clear excess above a physically bounded secondary line (V Ka on Ti Kb, Mn Ka on Cr Kb).
        # For Pb M-series at low E0 (on S Ka+Kb), require strong primary + companion (>15s & >5% of S Ka).
        double_m_confirmed = (
            primary_name.endswith(" Ma") and len(sig_lines) >= 2
            and chi2_red_b >= 12.0 and chi2_red_a <= 2.2
            and p_sig >= 15.0 and _neighbor_peak_ratio(primary_e, p_val_c) <= 20.0
        )
        if primary_obstructed and not (unobstructed or bounded_excess_confirmed or double_m_confirmed):
            continue

        if chi2_red_a > 6.0 and chi2_red_a > 0.15 * chi2_red_b:
            continue

        if p_sig >= 12.0 and len(fam_lines) >= 2:
            companion_missing = False
            for lname, (en, rel_w) in lines.items():
                if lname == primary_name or lname not in fam_lines or rel_w < 0.35:
                    continue
                if any(abs(en - be) < 0.065 for be in base_with_arts.values()):
                    continue
                cv, cu = amps.get(lname, (0.0, 0.0))
                if cv < 0.05 * p_val_c and (cu == 0 or cv / cu < 3.0):
                    companion_missing = True
            if companion_missing:
                continue

        best_sig = max([p_sig] + [lf.sigma for lf in unobstructed])
        effective_sig = best_sig if (primary_obstructed and unobstructed) else p_sig

        if effective_sig >= min_sigma and p_val <= max_pvalue and dchi2 >= 70.0 and (chi2_red_b - chi2_red_a) >= 0.7:
            note = ""
            if el == "Si" and p_val_c < 1200.0:
                confidence = "ARTIFACT_NOTE"
                note = "Weak Si Ka (<1200 counts) may be SDD silicon dead-layer internal fluorescence."
            elif len(sig_lines) >= 2 or (effective_sig >= 20.0 and p_val <= 1e-10):
                confidence = "HIGH"
                if el in ("O", "Al", "Fe") and effective_sig >= 20.0:
                    note = "Strong unquantified line; check boundary/matrix overlap or coating."
            else:
                confidence = "MEDIUM"
                note = "Single-line detection; weaker evidence than multi-line confirmation."

            raw_findings.append(
                Finding(
                    element=el,
                    confidence=confidence,
                    primary_line=primary_name,
                    primary_keV=primary_e,
                    primary_counts=round(p_val_c, 1),
                    primary_sigma=round(effective_sig, 1),
                    lines_detected=sig_lines,
                    chi2_red_before=round(chi2_red_b, 2),
                    chi2_red_after=round(chi2_red_a, 2),
                    delta_chi2=round(dchi2, 1),
                    f_stat=round(f_stat, 2),
                    p_value=p_val,
                    shift_eV=round(shift * 1e3, 1),
                    width_factor=round(width, 3),
                    note=note,
                )
            )

    raw_findings.sort(key=lambda f: (round(f.chi2_red_after, 1) > 2.5, -len(f.lines_detected), f.chi2_red_after, -f.delta_chi2))
    kept: list[Finding] = []
    for f in raw_findings:
        if any(abs(f.primary_keV - k.primary_keV) < 0.15 for k in kept):
            continue
        kept.append(f)
    kept.sort(key=lambda f: ({"HIGH": 0, "MEDIUM": 1, "ARTIFACT_NOTE": 2}[f.confidence], -f.delta_chi2))
    return kept, artifact_hits


def scan_spectrum(
    energy_keV: np.ndarray,
    counts: np.ndarray,
    reported_elements: list[str],
    voltage_kV: float = 20.0,
    fwhm_mn_eV: float = 129.0,
    point: str = "",
    file: str = "",
    min_sigma: float = 6.0,
    max_pvalue: float = 1e-4,
    include_low_energy_oxygen: bool = True,
    max_greedy_passes: int = 4,
    detect_artifacts: bool = True,
) -> ScanReport:
    """
    Scan a single EDS spectrum for elements absent from reported_elements using greedy
    iterative forward selection.
    """
    e = np.asarray(energy_keV, dtype=np.float64)
    c = np.asarray(counts, dtype=np.float64)

    current = list(reported_elements)
    accepted: list[Finding] = []
    initial_artifacts: list[ArtifactHit] = []
    artifact_notes: list[Finding] = []

    for pass_idx in range(max_greedy_passes):
        pass_findings, pass_artifacts = _scan_one_pass(
            e, c, current, voltage_kV, fwhm_mn_eV, min_sigma, max_pvalue,
            include_low_energy_oxygen, compute_artifacts=(detect_artifacts and pass_idx == 0),
        )
        if pass_idx == 0:
            initial_artifacts = pass_artifacts
        artifact_notes = [f for f in pass_findings if f.confidence == "ARTIFACT_NOTE"]
        real_hits = [f for f in pass_findings if f.confidence in ("HIGH", "MEDIUM")]
        if not real_hits:
            break
        real_hits.sort(key=lambda f: (0 if f.confidence == "HIGH" else 1, -f.delta_chi2))
        best = real_hits[0]
        accepted.append(best)
        current.append(best.element)

    all_findings = accepted + [n for n in artifact_notes if n.element not in {a.element for a in accepted}]
    all_findings.sort(key=lambda f: ({"HIGH": 0, "MEDIUM": 1, "ARTIFACT_NOTE": 2}[f.confidence], -f.delta_chi2))

    return ScanReport(
        point=point,
        file=file,
        reported_elements=list(reported_elements),
        voltage_kV=voltage_kV,
        fwhm_mn_eV=fwhm_mn_eV,
        artifacts=initial_artifacts,
        findings=all_findings,
    )


def scan_export_dir(export_dir: Path, **kwargs) -> list[ScanReport]:
    """Scan every spectrum in a jeol-sp3-export output directory."""
    meta = json.loads((export_dir / "metadata.json").read_text(encoding="utf-8"))
    voltage = float((meta.get("view") or {}).get("Volt_kV") or 20.0)
    spectra = meta.get("spectra", {})
    reports: list[ScanReport] = []
    for pt in meta.get("points", []):
        fname = Path(pt["file"]).name
        sp = spectra[fname]
        reported = list((sp.get("jeol_identified_elements") or sp.get("jeol_quant_mass_pct") or {}).keys())
        fwhm = float(((sp.get("detector_params") or {}).get("fwhm_mn_ka_eV")) or 129.0)
        csv_path = export_dir / sp["exports"]["csv"]
        e, c = load_spectrum(csv_path)
        reports.append(
            scan_spectrum(
                e, c, reported,
                voltage_kV=voltage,
                fwhm_mn_eV=fwhm,
                point=str(pt.get("memo") or ""),
                file=fname,
                **kwargs,
            )
        )
    return reports

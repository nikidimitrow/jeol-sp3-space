# SPDX-FileCopyrightText: 2026 Nikolay Dimitrow
# SPDX-License-Identifier: Apache-2.0
"""
X-ray line tables, detector resolution scaling, and pure-Python F-test statistics.

Line energies are intensity-weighted unresolved doublets (Ka1:Ka2 = 1:0.5,
La1:La2 = 1:0.11) from the X-Ray Data Booklet (LBNL, Table 1-2, after Bearden 1967
and Deslattes et al. 2003).
"""

from __future__ import annotations

import math

SI_KA_KEV = 1.740

# element -> {line_name: (energy_keV, approx_rel_weight_within_primary_family)}
# Ordered with the primary diagnostic line first for each element (at E0 ~ 15-30 kV).
ELEMENT_LINES: dict[str, dict[str, tuple[float, float]]] = {
    "C":  {"C Ka": (0.277, 1.0)},
    "N":  {"N Ka": (0.392, 1.0)},
    "O":  {"O Ka": (0.525, 1.0)},
    "F":  {"F Ka": (0.677, 1.0)},
    "Na": {"Na Ka": (1.041, 1.0)},
    "Mg": {"Mg Ka": (1.254, 1.0)},
    "Al": {"Al Ka": (1.487, 1.0), "Al Kb": (1.557, 0.08)},
    "Si": {"Si Ka": (1.740, 1.0), "Si Kb": (1.837, 0.08)},
    "P":  {"P Ka": (2.014, 1.0), "P Kb": (2.139, 0.08)},
    "S":  {"S Ka": (2.307, 1.0), "S Kb": (2.464, 0.12)},
    "Cl": {"Cl Ka": (2.622, 1.0), "Cl Kb": (2.816, 0.13)},
    "K":  {"K Ka": (3.313, 1.0), "K Kb": (3.590, 0.13)},
    "Ca": {"Ca Ka": (3.690, 1.0), "Ca Kb": (4.013, 0.14)},
    "Ti": {"Ti Ka": (4.509, 1.0), "Ti Kb": (4.932, 0.14), "Ti La": (0.452, 0.20)},
    "V":  {"V Ka": (4.950, 1.0), "V Kb": (5.427, 0.14), "V La": (0.511, 0.20)},
    "Cr": {"Cr Ka": (5.412, 1.0), "Cr Kb": (5.947, 0.14), "Cr La": (0.573, 0.20)},
    "Mn": {"Mn Ka": (5.895, 1.0), "Mn Kb": (6.490, 0.14), "Mn La": (0.637, 0.20)},
    "Fe": {"Fe Ka": (6.399, 1.0), "Fe Kb": (7.058, 0.14), "Fe La": (0.705, 0.35), "Fe Ll": (0.615, 0.08)},
    "Co": {"Co Ka": (6.925, 1.0), "Co Kb": (7.649, 0.14), "Co La": (0.776, 0.30)},
    "Ni": {"Ni Ka": (7.472, 1.0), "Ni Kb": (8.265, 0.14), "Ni La": (0.851, 0.30)},
    "Cu": {"Cu Ka": (8.041, 1.0), "Cu Kb": (8.905, 0.14), "Cu La": (0.930, 0.40), "Cu Ll": (0.811, 0.08)},
    "Zn": {"Zn Ka": (8.631, 1.0), "Zn Kb": (9.572, 0.14), "Zn La": (1.012, 0.40)},
    "Ga": {"Ga Ka": (9.243, 1.0), "Ga Kb": (10.264, 0.14), "Ga La": (1.098, 0.40)},
    "Ge": {"Ge Ka": (9.876, 1.0), "Ge Kb": (10.982, 0.14), "Ge La": (1.188, 0.40)},
    "As": {"As Ka": (10.532, 1.0), "As Kb": (11.726, 0.15), "As La": (1.282, 0.80), "As Lb1": (1.317, 0.40)},
    "Se": {"Se Ka": (11.209, 1.0), "Se Kb": (12.496, 0.15), "Se La": (1.379, 0.80)},
    "Zr": {"Zr La": (2.042, 1.0), "Zr Lb1": (2.124, 0.55), "Zr Lb2": (2.219, 0.15)},
    "Mo": {"Mo La": (2.293, 1.0), "Mo Lb1": (2.395, 0.55), "Mo Lb2": (2.518, 0.15), "Mo Lg1": (2.623, 0.08)},
    "Ag": {"Ag La": (2.984, 1.0), "Ag Lb1": (3.151, 0.55), "Ag Lb2": (3.348, 0.15), "Ag Lg1": (3.520, 0.08),
           "Ag Lg2,3": (3.747, 0.03), "Ag Ll": (2.634, 0.05)},
    "Cd": {"Cd La": (3.134, 1.0), "Cd Lb1": (3.317, 0.55), "Cd Lb2": (3.528, 0.15), "Cd Lg1": (3.717, 0.08)},
    "In": {"In La": (3.287, 1.0), "In Lb1": (3.487, 0.55), "In Lb2": (3.714, 0.15), "In Lg1": (3.921, 0.08)},
    "Sn": {"Sn La": (3.443, 1.0), "Sn Lb1": (3.663, 0.55), "Sn Lb3": (3.750, 0.14), "Sn Lb2": (3.905, 0.15),
           "Sn Lg1": (4.131, 0.08), "Sn Lg2,3": (4.381, 0.04), "Sn Ll": (3.044, 0.04)},
    "Sb": {"Sb La": (3.604, 1.0), "Sb Lb1": (3.844, 0.55), "Sb Lb3": (3.932, 0.14), "Sb Lb2": (4.101, 0.15),
           "Sb Lg1": (4.348, 0.08), "Sb Lg2,3": (4.602, 0.04), "Sb Ll": (3.192, 0.04)},
    "Te": {"Te La": (3.768, 1.0), "Te Lb1": (4.030, 0.55), "Te Lb2": (4.302, 0.15), "Te Lg1": (4.571, 0.08)},
    "Ba": {"Ba La": (4.466, 1.0), "Ba Lb1": (4.828, 0.55), "Ba Lb2": (5.156, 0.15), "Ba Lg1": (5.531, 0.08)},
    # Heavy elements: L-shell primary when E0 >= 15 kV (M-lines heavily overlap S/Si/P).
    # Includes resolved La2/Ll and M-beta/M-gamma minor lines for reported elements (xraydb / LBNL).
    "W":  {"W La": (8.398, 1.0), "W La2": (8.335, 0.11), "W Lb1": (9.672, 0.65), "W Lb2": (9.962, 0.20),
           "W Ll": (7.387, 0.04), "W Ma": (1.775, 0.90), "W Mb": (1.838, 0.55), "W Mg": (2.038, 0.10)},
    "Au": {"Au La": (9.713, 1.0), "Au La2": (9.628, 0.11), "Au Lb1": (11.442, 0.65), "Au Ll": (8.494, 0.04),
           "Au Ma": (2.123, 0.90), "Au Mb": (2.203, 0.55), "Au Mg": (2.408, 0.10)},
    "Hg": {"Hg La": (9.989, 1.0), "Hg La2": (9.899, 0.11), "Hg Lb1": (11.823, 0.65), "Hg Ll": (8.722, 0.04),
           "Hg Ma": (2.195, 0.90), "Hg Mb": (2.281, 0.55), "Hg Mg": (2.488, 0.10)},
    "Pb": {"Pb La": (10.551, 1.0), "Pb La2": (10.449, 0.11), "Pb Lb1": (12.614, 0.65), "Pb Ll": (9.184, 0.04),
           "Pb Ma": (2.346, 0.90), "Pb Mb": (2.443, 0.55), "Pb Mg": (2.654, 0.10)},
    "Bi": {"Bi La": (10.839, 1.0), "Bi La2": (10.731, 0.11), "Bi Lb1": (13.023, 0.65), "Bi Ll": (9.420, 0.04),
           "Bi Ma": (2.423, 0.90), "Bi Mb": (2.526, 0.55), "Bi Mg": (2.737, 0.10)},
}


def detector_sigma_keV(energy_keV: float, fwhm_mn_eV: float = 129.0, noise_eV: float = 45.0) -> float:
    """Gaussian sigma (keV) of an SDD detector at energy_keV via Fano + electronic noise scaling."""
    noise_sq = noise_eV * noise_eV
    fano_term = max(1800.0, (fwhm_mn_eV * fwhm_mn_eV - noise_sq) / 5.899)
    return math.sqrt(fano_term * max(energy_keV, 0.05) + noise_sq) / 2354.820045


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for regularized incomplete beta I_x(a, b)."""
    eps = 3.0e-12
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def betainc_reg(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) in [0, 1]."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    bt = math.exp(log_bt) if log_bt > -700.0 else 0.0
    if x < (a + 1.0) / (a + b + 2.0):
        return min(1.0, max(0.0, bt * _betacf(a, b, x) / a))
    return min(1.0, max(0.0, 1.0 - bt * _betacf(b, a, 1.0 - x) / b))


def f_test_pvalue(chi2_base: float, chi2_full: float, df_added: int, df_full: int) -> tuple[float, float]:
    """
    Extra-sum-of-squares F-statistic and upper-tail p-value comparing nested models.
    Returns (f_stat, p_value).
    """
    if df_added <= 0 or df_full <= 0 or chi2_full <= 0.0 or chi2_base <= chi2_full:
        return 0.0, 1.0
    f_stat = ((chi2_base - chi2_full) / df_added) / (chi2_full / df_full)
    x = df_full / (df_full + df_added * f_stat)
    p_val = betainc_reg(0.5 * df_full, 0.5 * df_added, x)
    return f_stat, p_val

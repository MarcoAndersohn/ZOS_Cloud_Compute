#!/usr/bin/env python3
"""
physics_engine.py (v2) -- Erweiterte Supraleiter-Physik fuer ZOS_Cloud_Compute:
1. Gamma-ASR-bereinigte Phonon-Stabilitaetsanalyse (ohne falsche INSTABIL-Abbrueche bei q=0)
2. Materialabhaengiges Coulomb-Pseudopotential mu* (Bennemann-Garland) + SOC-UPF-Detektor + Hydrid-Flag
3. Fixed-Spin-Moment (FSM) Stoner-Suszeptibilitaet S = chi/chi_0 & retardierte Berk-Schrieffer-Spinfluktuationen
4. Volles Allen-Dynes (f1, f2) & linearisierter isotroper Migdal-Eliashberg-Solver (Matsubara, inkl. SF-Renormierung)
5. Spinpolarisierter Magnetismus-Vorfilter (nspin=2, conv_thr=1e-9)
6. Stufe-2-Verfeinerung (-nk k-Punkt-Pools, tr2_ph=1e-12, 4h Timeout, recover=.true. Checkpoint-Erhalt)
"""

import glob
import math
import os
import re
import shutil
import subprocess
import numpy as np

_TRAPZ = getattr(np, "trapezoid", None) or getattr(np, "trapz")
RY_TO_EV = 13.605693122994

SPIN_FLUCT_ELEMENTS = {
    "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni",
    "Zr", "Nb", "Mo", "Tc", "Ru", "Rh", "Pd",
    "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt"
}
HEAVY_SOC_ELEMENTS = {
    "Sn", "Sb", "Te", "I", "Cs", "Ba", "La", "Ce", "Pr", "Nd", "Sm", "Eu", "Gd", "Tb", "Dy",
    "Ho", "Er", "Tm", "Yb", "Lu", "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg", "Tl",
    "Pb", "Bi", "Th", "Pa", "U"
}


def parse_scf_metadata(scf_in):
    meta = {"nat": 1, "elements": [], "upfs": [], "ibrav": 0, "kgrid": (12, 12, 12)}
    if not scf_in or not os.path.exists(scf_in):
        return meta
    txt = open(scf_in, "r", errors="ignore").read()

    m_nat = re.search(r"\bnat\s*=\s*(\d+)", txt, re.IGNORECASE)
    if m_nat:
        meta["nat"] = max(1, int(m_nat.group(1)))

    m_ib = re.search(r"\bibrav\s*=\s*(-?\d+)", txt, re.IGNORECASE)
    if m_ib:
        meta["ibrav"] = int(m_ib.group(1))

    m_sp = re.search(
        r"ATOMIC_SPECIES\s*\n((?:[ \t]*[A-Za-z][A-Za-z0-9_]*[ \t]+[-+0-9.eEdD]+[ \t]+\S+[^\n]*\n)+)",
        txt, re.IGNORECASE
    )
    if m_sp:
        elems, upfs = [], []
        for line in m_sp.group(1).strip().splitlines():
            parts = line.strip().split()
            if len(parts) >= 3:
                clean = re.sub(r"[^A-Za-z]", "", parts[0])
                if clean:
                    elems.append(clean.capitalize())
                upfs.append(parts[2])
        meta["elements"] = elems
        meta["upfs"] = upfs

    m_kp = re.search(r"K_POINTS\s+automatic\s*\n\s*(\d+)\s+(\d+)\s+(\d+)", txt, re.IGNORECASE)
    if m_kp:
        meta["kgrid"] = tuple(int(m_kp.group(i)) for i in (1, 2, 3))
    return meta


def check_soc_upf_availability(scf_in, pseudo_dir):
    meta = parse_scf_metadata(scf_in)
    if not meta["upfs"] or not pseudo_dir:
        return {"has_heavy": False, "all_full_rel": False}
    has_heavy = any(e in HEAVY_SOC_ELEMENTS for e in meta["elements"])
    if not has_heavy:
        return {"has_heavy": False, "all_full_rel": False}
    full_rel_flags = []
    for u in meta["upfs"]:
        p = os.path.join(pseudo_dir, u)
        if os.path.exists(p):
            head = open(p, "r", errors="ignore").read(4000)
            is_so = bool(re.search(r'has_so\s*=\s*["\']T["\']|relativistic\s*=\s*["\']full["\']', head, re.IGNORECASE))
            full_rel_flags.append(is_so)
        else:
            full_rel_flags.append(False)
    return {"has_heavy": True, "all_full_rel": bool(full_rel_flags) and all(full_rel_flags)}


def estimate_mu_star_bg(dos_cell_ev, nat=1, mu_min=0.10, mu_max=0.16):
    try:
        n_atom = float(dos_cell_ev) / max(int(nat), 1)
        if n_atom <= 0:
            return 0.12
        mu = 0.26 * n_atom / (1.0 + n_atom)
        return round(max(mu_min, min(mu_max, mu)), 4)
    except Exception:
        return 0.12


def get_physics_flags(elements, dos_cell_ev, nat=1, mag_info=None, fsm_info=None, scf_in=None, pseudo_dir=None):
    flags = []
    n_atom = (float(dos_cell_ev) / max(int(nat), 1)) if dos_cell_ev else 0.0

    if mag_info and mag_info.get("is_magnetic"):
        flags.append(f"MAG({mag_info.get('type', 'M')}:{mag_info.get('abs_mag_per_atom', 0):.2f}uB)")
    elif fsm_info and fsm_info.get("checked") and fsm_info.get("stoner_S", 1.0) > 1.35:
        flags.append(f"SF(S={fsm_info['stoner_S']:.2f})")
    elif any(e in SPIN_FLUCT_ELEMENTS for e in elements) and n_atom >= 0.70:
        flags.append("SF_RISK")

    if any(e in HEAVY_SOC_ELEMENTS for e in elements):
        soc = check_soc_upf_availability(scf_in, pseudo_dir) if (scf_in and pseudo_dir) else {"all_full_rel": False}
        flags.append("SOC_READY" if soc.get("all_full_rel") else "SOC_SCALAR_PP")

    if "H" in elements:
        flags.append("ANHARM_H")

    return ";".join(flags) if flags else "OK"


def analyze_phonon_stability(ph_out, nat=1, non_gamma_thr=-0.15, optical_gamma_thr=-0.15, acoustic_gamma_hard_thr=-2.0):
    if not ph_out or not os.path.exists(ph_out):
        return {"stable": False, "min_physical_thz": None, "min_raw_thz": None,
                "gamma_acoustic_min_thz": None, "reason": "ph.out fehlt"}

    txt = open(ph_out, "r", errors="ignore").read()
    q_pattern = re.compile(r"q\s*=\s*\(\s*([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s*\)")
    freq_pattern = re.compile(r"freq\s*\(\s*(\d+)\s*\)\s*=\s*([-+0-9.]+)\s*\[THz\]")

    matches = list(q_pattern.finditer(txt))
    q_blocks = []
    if matches:
        for i, m in enumerate(matches):
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(txt)
            qvec = (float(m.group(1)), float(m.group(2)), float(m.group(3)))
            freqs = [float(fm.group(2)) for fm in freq_pattern.finditer(txt[start:end])]
            if freqs:
                q_blocks.append((qvec, freqs))
    else:
        freqs = [float(fm.group(2)) for fm in freq_pattern.finditer(txt)]
        if freqs:
            q_blocks.append(((0.0, 0.0, 0.0), freqs))

    if not q_blocks:
        return {"stable": False, "min_physical_thz": None, "min_raw_thz": None,
                "gamma_acoustic_min_thz": None, "reason": "Keine Phononfrequenzen gefunden"}

    all_raw, physical_freqs, gamma_acoustic_freqs = [], [], []
    has_non_gamma = False

    for qvec, freqs in q_blocks:
        all_raw.extend(freqs)
        q_norm = math.sqrt(qvec[0]**2 + qvec[1]**2 + qvec[2]**2)
        sorted_f = sorted(freqs)
        if q_norm < 1e-5:
            gamma_acoustic_freqs.extend(sorted_f[:3])
            if len(sorted_f) > 3:
                physical_freqs.extend(sorted_f[3:])
        else:
            has_non_gamma = True
            physical_freqs.extend(sorted_f)

    min_raw = min(all_raw)
    min_gamma_ac = min(gamma_acoustic_freqs) if gamma_acoustic_freqs else None

    if not physical_freqs:
        if min_gamma_ac is not None and min_gamma_ac < acoustic_gamma_hard_thr:
            return {
                "stable": False, "min_physical_thz": min_gamma_ac, "min_raw_thz": min_raw,
                "gamma_acoustic_min_thz": min_gamma_ac,
                "reason": f"Stark negative akustische Gamma-Mode ({min_gamma_ac:.3f} THz < {acoustic_gamma_hard_thr} THz)"
            }
        return {
            "stable": True, "min_physical_thz": 0.0, "min_raw_thz": min_raw,
            "gamma_acoustic_min_thz": min_gamma_ac,
            "reason": f"1-Atom-Gamma-Check OK (Gamma-ASR={min_gamma_ac:.3f} THz -> physikalisch 0 THz)"
        }

    min_phys = min(physical_freqs)
    thr = non_gamma_thr if has_non_gamma else optical_gamma_thr
    if min_phys < thr:
        return {
            "stable": False, "min_physical_thz": min_phys, "min_raw_thz": min_raw,
            "gamma_acoustic_min_thz": min_gamma_ac,
            "reason": f"Echte imaginaere Mode gefunden: {min_phys:.3f} THz (< {thr} THz)"
        }
    if min_gamma_ac is not None and min_gamma_ac < acoustic_gamma_hard_thr:
        return {
            "stable": False, "min_physical_thz": min_gamma_ac, "min_raw_thz": min_raw,
            "gamma_acoustic_min_thz": min_gamma_ac,
            "reason": f"Extreme ASR-Verletzung bei Gamma ({min_gamma_ac:.3f} THz)"
        }

    return {
        "stable": True, "min_physical_thz": min_phys, "min_raw_thz": min_raw,
        "gamma_acoustic_min_thz": min_gamma_ac,
        "reason": f"STABIL (min physikalisch={min_phys:.3f} THz, Gamma-ASR={min_gamma_ac if min_gamma_ac is not None else 0.0:.3f} THz)"
    }


def _lindhard(x):
    if x < 1e-8:
        return 1.0
    if abs(x - 1.0) < 1e-8:
        return 0.5
    return 0.5 + ((1.0 - x * x) / (4.0 * x)) * math.log(abs((1.0 + x) / (1.0 - x)))


def compute_berk_schrieffer_sf(stoner_S, wlog_K=250.0, W_el_K=25000.0):
    if not stoner_S or float(stoner_S) <= 1.20:
        return 0.0, 0.0
    S_raw = min(float(stoner_S), 25.0)
    # Moriya-SCR-Renormierung: korrigiert PBE-Uebermagnetisierungs-Bias (~15%)
    ins = 0.85 * (1.0 - 1.0 / S_raw)
    S = 1.0 / max(1.0 - ins, 0.04)
    xs = np.linspace(1e-5, 1.0, 300)
    us = np.array([_lindhard(x) for x in xs])
    lsf_raw = float(_TRAPZ(2.0 * xs * 1.5 * ((ins * us) ** 2) / (1.0 - ins * us), xs))
    lam_sf = lsf_raw / 2.5
    w_sf = max(W_el_K / max(S, 1.0), max(float(wlog_K), 1.0))
    log_ratio = max(math.log(w_sf / max(float(wlog_K), 1.0)), 0.0)
    mu_sf_star = lam_sf / (1.0 + lam_sf * log_ratio)
    return round(lam_sf, 4), round(mu_sf_star, 4)


def tc_mcmillan(wlog_K, lam, mu_star=0.13, lam_sf=0.0, mu_sf_star=0.0):
    try:
        wlog, l, mu = float(wlog_K), float(lam), float(mu_star)
        l_eff = l / (1.0 + float(lam_sf))
        mu_eff = (mu + float(mu_sf_star)) / (1.0 + float(lam_sf))
        denom = l_eff - mu_eff * (1.0 + 0.62 * l_eff)
        if denom <= 0 or l_eff <= 0 or wlog <= 0:
            return 0.0
        return (wlog / 1.20) * math.exp(-1.04 * (1.0 + l_eff) / denom)
    except Exception:
        return 0.0


def tc_allen_dynes(wlog_K, lam, w2_K=None, mu_star=0.13, lam_sf=0.0, mu_sf_star=0.0):
    try:
        wlog, l, mu = float(wlog_K), float(lam), float(mu_star)
        l_eff = l / (1.0 + float(lam_sf))
        mu_eff = (mu + float(mu_sf_star)) / (1.0 + float(lam_sf))
        denom = l_eff - mu_eff * (1.0 + 0.62 * l_eff)
        if denom <= 0 or l_eff <= 0 or wlog <= 0:
            return 0.0
        lam1 = 2.46 * (1.0 + 3.8 * mu_eff)
        f1 = (1.0 + (l_eff / lam1) ** 1.5) ** (1.0 / 3.0)
        ratio = (float(w2_K) / wlog) if (w2_K and float(w2_K) > 0) else 1.0
        lam2 = 1.82 * (1.0 + 6.3 * mu_eff) * ratio
        f2 = 1.0 + ((ratio - 1.0) * l_eff * l_eff) / (l_eff * l_eff + lam2 * lam2)
        return (f1 * f2 * wlog / 1.20) * math.exp(-1.04 * (1.0 + l_eff) / denom)
    except Exception:
        return 0.0


def read_a2f_file(filepath):
    ws, vals = [], []
    if not filepath or not os.path.exists(filepath):
        return np.array([]), np.array([])
    for line in open(filepath, "r", errors="ignore"):
        s = line.strip()
        if not s or s.startswith("#") or "lambda" in s.lower() or "broadening" in s.lower():
            continue
        parts = s.split()
        if len(parts) >= 2:
            try:
                w = float(parts[0].replace("D", "E").replace("d", "e"))
                a2f = float(parts[1].replace("D", "E").replace("d", "e"))
                if w > 1e-6 and a2f >= 0.0:
                    ws.append(w)
                    vals.append(a2f)
            except Exception:
                continue
    if len(ws) < 5:
        return np.array([]), np.array([])
    ws = np.asarray(ws, dtype=float)
    vals = np.asarray(vals, dtype=float)
    w_max = float(np.max(ws))
    if w_max < 0.2:
        factor = 157887.66
    elif w_max < 150.0:
        factor = 47.9924
    else:
        factor = 1.43878
    return ws * factor, vals


def solve_eliashberg_tc(ws_K, a2f, mu_star=0.13, lam_sf=0.0, mu_sf_star=0.0, cutoff_mult=8.0, max_matsubara=140):
    ws = np.asarray(ws_K, dtype=float)
    a2f_eff = np.asarray(a2f, dtype=float) / (1.0 + float(lam_sf))
    mu_eff_ref = (float(mu_star) + float(mu_sf_star)) / (1.0 + float(lam_sf))
    mask = (ws > 1e-6) & (a2f_eff >= 0.0)
    ws, a2f_eff = ws[mask], a2f_eff[mask]
    if len(ws) < 5:
        return 0.0

    lam0 = float(2.0 * _TRAPZ(a2f_eff / ws, ws))
    if lam0 <= mu_eff_ref * 0.5:
        return 0.0
    wlog = math.exp(float(2.0 * _TRAPZ((a2f_eff / ws) * np.log(ws), ws)) / lam0)
    w2 = math.sqrt(max(float(2.0 * _TRAPZ(a2f_eff * ws, ws)) / lam0, 1e-12))

    nz = ws[a2f_eff > 1e-6 * np.max(a2f_eff)]
    w_max = float(np.max(nz)) if len(nz) else float(np.max(ws))
    wc = cutoff_mult * w_max
    w_ref = max(wlog, 1.0)

    def max_eigenvalue(T):
        if T <= 1e-4:
            return 2.0
        n_cut = int(max(16, min(max_matsubara, round((wc / (2.0 * math.pi * T)) - 0.5))))
        w_actual = (2.0 * n_cut + 1.0) * math.pi * T
        dm = 1.0 - mu_eff_ref * math.log(max(w_actual / w_ref, 1.0))
        mu_wc = (mu_eff_ref / dm) if dm > 0.15 else (mu_eff_ref / 0.15)

        ks = np.arange(0, 2 * n_cut + 1, dtype=float)
        wm2 = (2.0 * math.pi * T * ks) ** 2
        denom = ws[:, None] ** 2 + wm2[None, :]
        lam_k = 2.0 * _TRAPZ((a2f_eff * ws)[:, None] / denom, ws, axis=0)

        n_idx = np.arange(n_cut)
        wn = (2.0 * n_idx + 1.0) * math.pi * T
        csum = np.zeros(n_cut)
        if n_cut > 1:
            csum[1:] = 2.0 * np.cumsum(lam_k[1:n_cut])
        Z = 1.0 + (math.pi * T / wn) * (lam_k[0] + csum)

        diff = np.abs(n_idx[:, None] - n_idx[None, :])
        summ = n_idx[:, None] + n_idx[None, :] + 1
        M = lam_k[diff] + lam_k[summ] - 2.0 * mu_wc
        scale = 1.0 / np.sqrt(Z * wn)
        K_sym = (math.pi * T) * (scale[:, None] * M * scale[None, :])
        return float(np.linalg.eigvalsh(K_sym)[-1])

    t_guess = max(tc_allen_dynes(wlog, lam0 * (1.0 + float(lam_sf)), w2, mu_star, lam_sf, mu_sf_star), 0.1)
    t_lo = max(0.02, t_guess * 0.25)
    t_hi = max(1.0, t_guess * 2.0)

    for _ in range(10):
        if max_eigenvalue(t_hi) <= 1.0:
            break
        t_hi *= 2.0
    if max_eigenvalue(t_hi) > 1.0:
        return round(t_hi, 3)

    for _ in range(10):
        if max_eigenvalue(t_lo) >= 1.0:
            break
        t_lo *= 0.3
        if t_lo < 0.01:
            return 0.0
    if max_eigenvalue(t_lo) < 1.0:
        return 0.0

    for _ in range(28):
        t_mid = 0.5 * (t_lo + t_hi)
        if max_eigenvalue(t_mid) > 1.0:
            t_lo = t_mid
        else:
            t_hi = t_mid
        if (t_hi - t_lo) < max(0.01, 1e-4 * t_mid):
            break
    return round(0.5 * (t_lo + t_hi), 3)


def evaluate_superconductivity(work_dir, dos_cell_ev=None, nat=1, mu_star_override=None,
                               stoner_S=None, broad_window=(0.015, 0.035)):
    if mu_star_override is not None:
        mu_star = float(mu_star_override)
    elif stoner_S is not None and float(stoner_S) > 1.20:
        mu_star = estimate_mu_star_bg(dos_cell_ev, nat, mu_min=0.10, mu_max=0.11)
    else:
        mu_star = estimate_mu_star_bg(dos_cell_ev, nat, mu_min=0.10, mu_max=0.16)

    lam_file = os.path.join(work_dir, "lambda")
    matdyn_out = os.path.join(work_dir, "matdyn.out")
    text = ""
    if os.path.exists(lam_file):
        text += open(lam_file, "r", errors="ignore").read() + "\n"
    if os.path.exists(matdyn_out):
        text += open(matdyn_out, "r", errors="ignore").read()

    rows = []
    for idx, m in enumerate(re.finditer(
        r"Broadening\s+([0-9\.]+)\s+lambda\s+([0-9\.]+)\s+dos\(Ef\)\s+([0-9\.]+)\s+omega_(?:log|ln)[^0-9\n]*([0-9\.]+)",
        text, re.IGNORECASE
    ), start=1):
        rows.append({
            "idx": idx,
            "broad": float(m.group(1)),
            "lam": float(m.group(2)),
            "dos": float(m.group(3)),
            "wlog": float(m.group(4)),
        })

    chosen = None
    if rows:
        b_lo, b_hi = broad_window
        window = [r for r in rows if b_lo <= r["broad"] <= b_hi]
        if len(window) >= 2:
            best_i = min(
                range(1, len(window)),
                key=lambda i: abs(window[i]["dos"] - window[i - 1]["dos"]) / max(window[i]["dos"], 1e-9)
            )
            chosen = window[best_i]
        elif window:
            chosen = window[0]
        else:
            chosen = min(rows, key=lambda r: abs(r["broad"] - 0.5 * (b_lo + b_hi)))

    a2f_path = None
    if chosen:
        cand = os.path.join(work_dir, f"a2F.dos{chosen['idx']}")
        if os.path.exists(cand):
            a2f_path = cand
    if not a2f_path:
        a2f_files = sorted(
            glob.glob(os.path.join(work_dir, "a2F.dos*")),
            key=lambda p: int(re.search(r"(\d+)$", p).group(1)) if re.search(r"(\d+)$", p) else 999
        )
        if a2f_files:
            a2f_path = a2f_files[min(len(a2f_files) - 1, max(0, len(a2f_files) // 2 - 1))]

    ws_K, a2f = read_a2f_file(a2f_path) if a2f_path else (np.array([]), np.array([]))

    lam, wlog, w2 = None, None, None
    source = "none"
    if chosen:
        lam = chosen["lam"]
        wlog = chosen["wlog"]
        source = f"lambda(b={chosen['broad']:.4f})"
    if len(ws_K) >= 5:
        lam_int = float(2.0 * _TRAPZ(a2f / ws_K, ws_K))
        if lam_int > 1e-6:
            wlog_int = math.exp(float(2.0 * _TRAPZ((a2f / ws_K) * np.log(ws_K), ws_K)) / lam_int)
            w2 = math.sqrt(max(float(2.0 * _TRAPZ(a2f * ws_K, ws_K)) / lam_int, 1e-12))
            if lam is None or wlog is None:
                lam, wlog = lam_int, wlog_int
            source += f"+{os.path.basename(a2f_path)}"

    if lam is None or wlog is None:
        return None

    lam_sf, mu_sf_star = compute_berk_schrieffer_sf(stoner_S, wlog_K=wlog)
    tc_mcm = round(tc_mcmillan(wlog, lam, mu_star, lam_sf, mu_sf_star), 3)
    tc_ad = round(tc_allen_dynes(wlog, lam, w2, mu_star, lam_sf, mu_sf_star), 3)
    tc_eli = solve_eliashberg_tc(ws_K, a2f, mu_star, lam_sf, mu_sf_star) if len(ws_K) >= 5 else tc_ad
    tc_nosf = round(tc_allen_dynes(wlog, lam, w2, estimate_mu_star_bg(dos_cell_ev, nat, 0.10, 0.16), 0.0, 0.0), 3)

    # Smearing-Sensitivitaet ueber das Broadening-Fenster (Konvergenz-Qualitaetsmass)
    smear_spread_pct = 0.0
    if rows:
        b_lo, b_hi = broad_window
        w_rows = [r for r in rows if b_lo <= r["broad"] <= b_hi]
        if len(w_rows) >= 2:
            tcs_w = [tc_allen_dynes(r["wlog"], r["lam"], w2, mu_star, lam_sf, mu_sf_star) for r in w_rows]
            t_mean = sum(tcs_w) / len(tcs_w)
            if t_mean >= 1.5:
                smear_spread_pct = round(100.0 * (max(tcs_w) - min(tcs_w)) / t_mean, 1)

    # Mitrovic-Zarate-Carbotte Starkkopplungs-Gap-Verhaeltnis 2*Delta_0 / (kB*Tc)
    gap_ratio = 3.53
    if tc_eli > 0.5 and wlog > 2.5 * tc_eli:
        x = tc_eli / wlog
        gap_ratio = round(3.53 * (1.0 + 12.5 * (x * x) * math.log(wlog / (2.0 * tc_eli))), 2)

    return {
        "lambda": round(lam, 4),
        "omega_log": round(wlog, 2),
        "omega_2": round(w2, 2) if w2 else None,
        "mu_star": mu_star,
        "stoner_S": round(float(stoner_S), 3) if stoner_S is not None else None,
        "lambda_sf": lam_sf,
        "mu_sf_star": mu_sf_star,
        "broadening": chosen["broad"] if chosen else None,
        "tc_mcmillan": tc_mcm,
        "tc_allen_dynes": tc_ad,
        "tc_eliashberg": tc_eli,
        "tc_nosf": tc_nosf,
        "smear_spread_pct": smear_spread_pct,
        "gap_ratio": gap_ratio,
        "source": source,
    }


def _extract_total_energy_ry(out_file):
    if not out_file or not os.path.exists(out_file):
        return None
    txt = open(out_file, "r", errors="ignore").read()
    ms = re.findall(r"!\s+total energy\s+=\s+([-+0-9.]+)\s+Ry", txt)
    return float(ms[-1]) if ms else None


def run_magnetism_precheck(work_dir, scf_in, pw_exe, cores="8", timeout_sec=600):
    result = {
        "checked": False, "is_magnetic": False, "type": "NM",
        "tot_mag_per_atom": 0.0, "abs_mag_per_atom": 0.0, "energy_ry": None
    }
    if not os.path.exists(scf_in):
        return result

    meta = parse_scf_metadata(scf_in)
    nat = meta["nat"]
    mag_out = os.path.join(work_dir, "scf_mag.out")
    mag_in = os.path.join(work_dir, "scf_mag.in")
    tmp_mag = os.path.join(work_dir, "tmp_mag")

    if not (os.path.exists(mag_out) and "JOB DONE" in open(mag_out, errors="ignore").read()):
        txt = open(scf_in, "r", errors="ignore").read()
        txt = re.sub(r"calculation\s*=\s*['\"][^'\"]+['\"]", "calculation = 'scf'", txt, flags=re.IGNORECASE)
        txt = re.sub(r"outdir\s*=\s*['\"][^'\"]+['\"]", "outdir = './tmp_mag/'", txt, flags=re.IGNORECASE)
        txt = re.sub(r"la2f\s*=\s*\.true\.,?", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"&(?:IONS|CELL)\b.*?/", "", txt, flags=re.IGNORECASE | re.DOTALL)
        txt = re.sub(r"conv_thr\s*=\s*[-+0-9.eEdD]+", "conv_thr = 1.0d-9", txt, flags=re.IGNORECASE)

        ntyp_m = re.search(r"ntyp\s*=\s*(\d+)", txt, re.IGNORECASE)
        ntyp = int(ntyp_m.group(1)) if ntyp_m else max(1, len(meta["elements"]))
        mag_lines = " nspin = 2,\n" + "".join(f" starting_magnetization({i}) = 0.5,\n" for i in range(1, ntyp + 1))
        txt = re.sub(r"&SYSTEM\b", "&SYSTEM\n" + mag_lines, txt, count=1, flags=re.IGNORECASE)
        if "electron_maxstep" not in txt.lower():
            txt = re.sub(r"&ELECTRONS\b", "&ELECTRONS\n electron_maxstep = 80,", txt, count=1, flags=re.IGNORECASE)

        open(mag_in, "w", encoding="utf-8").write(txt)
        shutil.rmtree(tmp_mag, ignore_errors=True)
        nk = 4 if int(cores) >= 8 else (2 if int(cores) >= 4 else 1)
        cmd = [
            "mpirun", "--oversubscribe", "-x", "OMP_NUM_THREADS=1",
            "-np", str(cores), pw_exe, "-nk", str(nk), "-in", mag_in
        ]
        try:
            with open(mag_out, "w") as fout:
                subprocess.run(cmd, cwd=work_dir, stdout=fout, stderr=subprocess.STDOUT, timeout=timeout_sec)
        except Exception as e:
            print(f"      ⚠️ Magnetismus-Vorfilter Timeout/Fehler: {e}")
        finally:
            shutil.rmtree(tmp_mag, ignore_errors=True)

    if not os.path.exists(mag_out):
        return result
    out_txt = open(mag_out, "r", errors="ignore").read()
    if "JOB DONE" not in out_txt:
        return result

    tot_m = re.findall(r"total magnetization\s*=\s*([-+0-9.]+)\s*Bohr mag/cell", out_txt)
    abs_m = re.findall(r"absolute magnetization\s*=\s*([-+0-9.]+)\s*Bohr mag/cell", out_txt)
    if not tot_m or not abs_m:
        return result

    tot_pa = abs(float(tot_m[-1])) / nat
    abs_pa = abs(float(abs_m[-1])) / nat
    result["checked"] = True
    result["tot_mag_per_atom"] = round(tot_pa, 3)
    result["abs_mag_per_atom"] = round(abs_pa, 3)
    result["energy_ry"] = _extract_total_energy_ry(mag_out)

    if tot_pa > 0.15:
        result["is_magnetic"] = True
        result["type"] = "FM"
    elif abs_pa > 0.25:
        result["is_magnetic"] = True
        result["type"] = "AFM"
    return result


def run_fsm_stoner_check(work_dir, scf_in, pw_exe, dos_cell_ev, mag_info=None, cores="8", m_per_atom=0.15, timeout_sec=600):
    res = {"checked": False, "stoner_S": 1.0, "I_Ns": 0.0, "dE_meV_atom": 0.0}
    if not os.path.exists(scf_in) or not dos_cell_ev or float(dos_cell_ev) <= 0:
        return res
    if mag_info and mag_info.get("is_magnetic"):
        return res

    meta = parse_scf_metadata(scf_in)
    nat = meta["nat"]
    n_atom = float(dos_cell_ev) / max(nat, 1)
    tm_types = sum(1 for e in meta["elements"] if e in SPIN_FLUCT_ELEMENTS)
    n_eff_tm = float(dos_cell_ev) / max(tm_types, 1) if tm_types > 0 else 0.0
    if not (tm_types > 0 and (n_atom >= 0.70 or n_eff_tm >= 0.75)):
        return res

    e0_ry = (mag_info.get("energy_ry") if mag_info else None) or _extract_total_energy_ry(os.path.join(work_dir, "scf_mag.out"))
    if e0_ry is None:
        return res

    fsm_in = os.path.join(work_dir, "scf_fsm.in")
    fsm_out = os.path.join(work_dir, "scf_fsm.out")
    tmp_fsm = os.path.join(work_dir, "tmp_fsm")
    m_cell = round(float(m_per_atom) * nat, 5)

    if not (os.path.exists(fsm_out) and "JOB DONE" in open(fsm_out, errors="ignore").read()):
        txt = open(scf_in, "r", errors="ignore").read()
        txt = re.sub(r"calculation\s*=\s*['\"][^'\"]+['\"]", "calculation = 'scf'", txt, flags=re.IGNORECASE)
        txt = re.sub(r"outdir\s*=\s*['\"][^'\"]+['\"]", "outdir = './tmp_fsm/'", txt, flags=re.IGNORECASE)
        txt = re.sub(r"la2f\s*=\s*\.true\.,?", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"&(?:IONS|CELL)\b.*?/", "", txt, flags=re.IGNORECASE | re.DOTALL)
        txt = re.sub(r"conv_thr\s*=\s*[-+0-9.eEdD]+", "conv_thr = 1.0d-9", txt, flags=re.IGNORECASE)
        txt = re.sub(r"&SYSTEM\b", f"&SYSTEM\n nspin = 2,\n tot_magnetization = {m_cell},", txt, count=1, flags=re.IGNORECASE)
        if "electron_maxstep" not in txt.lower():
            txt = re.sub(r"&ELECTRONS\b", "&ELECTRONS\n electron_maxstep = 80,", txt, count=1, flags=re.IGNORECASE)
        open(fsm_in, "w", encoding="utf-8").write(txt)
        shutil.rmtree(tmp_fsm, ignore_errors=True)
        nk = 4 if int(cores) >= 8 else (2 if int(cores) >= 4 else 1)
        cmd = [
            "mpirun", "--oversubscribe", "-x", "OMP_NUM_THREADS=1",
            "-np", str(cores), pw_exe, "-nk", str(nk), "-in", fsm_in
        ]
        try:
            with open(fsm_out, "w") as fout:
                subprocess.run(cmd, cwd=work_dir, stdout=fout, stderr=subprocess.STDOUT, timeout=timeout_sec)
        except Exception as e:
            print(f"      ⚠️ FSM-Stoner-Check Timeout/Fehler: {e}")
        finally:
            shutil.rmtree(tmp_fsm, ignore_errors=True)

    e_fsm_ry = _extract_total_energy_ry(fsm_out)
    if e_fsm_ry is None:
        return res

    dE_eV_atom = (e_fsm_ry - e0_ry) * RY_TO_EV / nat
    dE0_eV_atom = (float(m_per_atom) ** 2) / (2.0 * n_atom)

    if dE_eV_atom <= 1e-6:
        S = 20.0
    else:
        S = max(1.0, min(20.0, dE0_eV_atom / dE_eV_atom))

    res["checked"] = True
    res["stoner_S"] = round(S, 3)
    res["I_Ns"] = round(1.0 - 1.0 / S, 3)
    res["dE_meV_atom"] = round(dE_eV_atom * 1000.0, 3)
    return res


def run_stage2_dense_elph(name, work_dir, scf_in, pw_exe, ph_exe, q2r_exe, matdyn_exe,
                          dos_cell_ev, stoner_S=None, cores="8", max_nat=6, timeout_ph=14400):
    meta = parse_scf_metadata(scf_in)
    nat = meta["nat"]
    if nat > max_nat:
        print(f"      ℹ️ Stufe 2 uebersprungen ({nat} Atome > Limit {max_nat}).")
        return None

    nk = 4 if int(cores) >= 8 else (2 if int(cores) >= 4 else 1)
    s2_dir = os.path.join(work_dir, "stage2_dense")
    os.makedirs(s2_dir, exist_ok=True)
    pseudo_src = os.path.abspath(os.path.join(work_dir, "..", "pseudo"))
    pseudo_dst = os.path.join(s2_dir, "pseudo")
    if os.path.exists(pseudo_src) and not os.path.exists(pseudo_dst):
        try:
            os.symlink(pseudo_src, pseudo_dst)
        except Exception:
            pass

    s2_scf_in = os.path.join(s2_dir, "scf.in")
    s2_scf_out = os.path.join(s2_dir, "scf.out")
    s2_ph_in = os.path.join(s2_dir, "ph.in")
    s2_ph_out = os.path.join(s2_dir, "ph.out")
    s2_q2r_in = os.path.join(s2_dir, "q2r.in")
    s2_q2r_out = os.path.join(s2_dir, "q2r.out")
    s2_mat_in = os.path.join(s2_dir, "matdyn.in")
    s2_mat_out = os.path.join(s2_dir, "matdyn.out")

    txt = open(scf_in, "r", errors="ignore").read()
    m_pref = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", txt, re.IGNORECASE)
    prefix = m_pref.group(1) if m_pref else name

    txt = re.sub(r"calculation\s*=\s*['\"][^'\"]+['\"]", "calculation = 'scf'", txt, flags=re.IGNORECASE)
    txt = re.sub(r"&(?:IONS|CELL)\b.*?/", "", txt, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"degauss\s*=\s*[-+0-9.eEdD]+", "degauss = 0.015", txt, flags=re.IGNORECASE)
    if "la2f" not in txt.lower():
        txt = re.sub(r"&SYSTEM\b", "&SYSTEM\n  la2F = .true.,", txt, count=1, flags=re.IGNORECASE)

    kx, ky, kz = meta["kgrid"]
    k_target = 16 if nat <= 4 else 12
    k_new = (max(k_target, ((kx + 3) // 4) * 4), max(k_target, ((ky + 3) // 4) * 4), max(k_target, ((kz + 3) // 4) * 4))
    txt = re.sub(
        r"(K_POINTS\s+automatic\s*\n)\s*\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+",
        rf"\g<1>  {k_new[0]} {k_new[1]} {k_new[2]} 0 0 0",
        txt, flags=re.IGNORECASE
    )
    open(s2_scf_in, "w", encoding="utf-8").write(txt)

    print(f"   🔬 STUFE 2 (k={k_new[0]}x{k_new[1]}x{k_new[2]}, q=4x4x4, -nk {nk}, tr2_ph=1e-12) fuer {name}...")
    finished_ok = False

    try:
        if not (os.path.exists(s2_scf_out) and "JOB DONE" in open(s2_scf_out, errors="ignore").read()):
            with open(s2_scf_out, "w") as fout:
                subprocess.run(
                    ["mpirun", "--oversubscribe", "-x", "OMP_NUM_THREADS=1", "-np", str(cores), pw_exe, "-nk", str(nk), "-in", s2_scf_in],
                    cwd=s2_dir, stdout=fout, stderr=subprocess.STDOUT, timeout=1800
                )
        if "JOB DONE" not in open(s2_scf_out, errors="ignore").read():
            print("      ⚠️ Stufe 2 SCF fehlgeschlagen -> behalte Stufe-1-Ergebnis.")
            return None

        has_checkpoint = os.path.exists(os.path.join(s2_dir, "tmp", "_ph0")) and os.path.exists(s2_ph_out)
        recover_line = " recover = .true.,\n" if has_checkpoint else ""
        ph_txt = (
            f"Phonons Stage2\n&INPUTPH\n"
            f" tr2_ph = 1.0d-12,\n"
            f"{recover_line}"
            f" prefix = '{prefix}',\n"
            f" outdir = './tmp',\n"
            f" fildyn = '{name}.dyn',\n"
            f" ldisp = .true.,\n"
            f" fildvscf = 'dvscf',\n"
            f" electron_phonon = 'interpolated',\n"
            f" el_ph_sigma = 0.005,\n"
            f" el_ph_nsigma = 10,\n"
            f" nq1 = 4, nq2 = 4, nq3 = 4\n/\n"
        )
        open(s2_ph_in, "w", encoding="utf-8").write(ph_txt)
        if not (os.path.exists(s2_ph_out) and "JOB DONE" in open(s2_ph_out, errors="ignore").read()):
            mode = "a" if has_checkpoint else "w"
            with open(s2_ph_out, mode) as fout:
                subprocess.run(
                    ["mpirun", "--oversubscribe", "-x", "OMP_NUM_THREADS=1", "-np", str(cores), ph_exe, "-nk", str(nk), "-in", s2_ph_in],
                    cwd=s2_dir, stdout=fout, stderr=subprocess.STDOUT, timeout=timeout_ph
                )
        if "JOB DONE" not in open(s2_ph_out, errors="ignore").read():
            print("      ⚠️ Stufe 2 PH nicht fertig -> Checkpoint in stage2_dense/tmp bleibt fuer recover=.true. erhalten.")
            return None

        q2r_txt = f"&input\n fildyn='{name}.dyn',\n zasr='simple',\n flfrc='{name}.fc',\n la2F=.true.\n/\n"
        open(s2_q2r_in, "w", encoding="utf-8").write(q2r_txt)
        with open(s2_q2r_in, "r") as fin, open(s2_q2r_out, "w") as fout:
            subprocess.run([q2r_exe], cwd=s2_dir, stdin=fin, stdout=fout, stderr=subprocess.STDOUT, timeout=600)
        if "JOB DONE" not in open(s2_q2r_out, errors="ignore").read():
            print("      ⚠️ Stufe 2 Q2R fehlgeschlagen -> behalte Stufe-1-Ergebnis.")
            return None

        mat_txt = (
            f"&input\n asr='simple',\n flfrc='{name}.fc',\n flfrq='{name}.freq',\n"
            f" dos=.true.,\n fldos='{name}.phdos',\n la2F=.true.,\n"
            f" nk1=24, nk2=24, nk3=24\n/\n"
        )
        open(s2_mat_in, "w", encoding="utf-8").write(mat_txt)
        with open(s2_mat_in, "r") as fin, open(s2_mat_out, "w") as fout:
            subprocess.run([matdyn_exe], cwd=s2_dir, stdin=fin, stdout=fout, stderr=subprocess.STDOUT, timeout=600)
        if "JOB DONE" not in open(s2_mat_out, errors="ignore").read():
            print("      ⚠️ Stufe 2 Matdyn fehlgeschlagen -> behalte Stufe-1-Ergebnis.")
            return None

        res = evaluate_superconductivity(s2_dir, dos_cell_ev=dos_cell_ev, nat=nat, stoner_S=stoner_S, broad_window=(0.010, 0.025))
        if res:
            res["stage"] = "Stage2_4x4x4"
            finished_ok = True
            print(
                f"   ✅ STUFE 2 FERTIG: lambda={res['lambda']}, omega_log={res['omega_log']} K, "
                f"mu*={res['mu_star']}, lam_sf={res['lambda_sf']}, Tc(AD)={res['tc_allen_dynes']} K, Tc(Eliashberg)={res['tc_eliashberg']} K"
            )
        return res
    except subprocess.TimeoutExpired:
        print(f"      ⏱️ Stufe 2 Timeout nach {timeout_ph}s -> Checkpoint bleibt fuer recover=.true. erhalten!")
        return None
    except Exception as e:
        print(f"      ⚠️ Stufe 2 Ausnahme: {e}")
        return None
    finally:
        if finished_ok:
            shutil.rmtree(os.path.join(s2_dir, "tmp"), ignore_errors=True)
            shutil.rmtree(os.path.join(s2_dir, "elph_dir"), ignore_errors=True)

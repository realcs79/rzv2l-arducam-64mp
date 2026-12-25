#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Automated multi-ROI tile registration & 1:1 spatial correspondence verifier.

Python 3.8+ compatible (uses numpy when available; falls back to stdlib unpack).
Validates every tile's SHA256, CRU-RAW10-P64-CONT packing (top4==0, tail==0),
complete locked controls, boot_id/module_build_id identity consistency, noise-aware
overlap texture sufficiency, zero-phase 3x3 binomial pre-smoothing, per-axis outer
sharpness (rejects 1D stripes), same-phase Bayer 2D even-step ZNCC/MAE sweep,
4x4 block-averaged paired t-test distinguishing real misalignment (FAIL) from
sensor-noise/low-SNR ambiguity (INCONCLUSIVE), fine 1-pixel search + sub-pixel
parabolic peak (<0.5 px on both axes to catch 1-pixel scene shifts with fixed CFA),
RGGB CFA phase consistency, photometric consistency, and wide-range shift estimation.

Noise-aware thresholds grounded in real Arducam 64MP calib-3 hardware data (gain=768):
  - Raw G-plane temporal noise: sigma_G = 6.53..6.88 ADU (G_full = 7.10 ADU)
  - After zero-phase 3x3 binomial smoothing: sigma_G = 3.63 ADU (3.2x variance reduction)
  - Positive misalignment FAIL requires peak ZNCC >= 0.85 (SNR >= 2.38, signal variance
    >= 5.67x noise variance) AND 4x4 block-averaged paired t-statistic >= 4.0 (p < 1e-4)
    so weak-texture corners and noisy linear ramps are classified INCONCLUSIVE instead of
    false FAIL, while preserving 0% false PASS on 1-pixel shifts.

NEVER silently marks unverified, low-texture, or 1D-ambiguous tiles as validated.
"""
import argparse
import array
import hashlib
import json
import math
import sys
from pathlib import Path

try:
    import numpy as np
except ImportError:
    np = None

PACKING_LAYOUT = "CRU-RAW10-P64-CONT"
CONTROL_LOCK_KEYS = (
    "test_pattern",
    "analogue_gain",
    "digital_gain",
    "exposure",
    "horizontal_flip",
    "vertical_flip",
)


def unpack_p64_to_2d(raw_bytes, w, h):
    """Strictly validate CRU-RAW10-P64-CONT and return (img_2d_uint16, packing_meta)."""
    npix = w * h
    expected = npix * 2
    if len(raw_bytes) != expected:
        raise ValueError("buffer size %d != expected %d" % (len(raw_bytes), expected))
    packed_words = (npix + 5) // 6
    axi_words = ((packed_words + 1) // 2) * 2
    axi_bytes = axi_words * 8

    if np is not None:
        words_axi = np.frombuffer(raw_bytes, dtype="<u8", count=axi_words, offset=0)
        if int(np.count_nonzero(words_axi >> np.uint64(60))) != 0:
            raise ValueError("CRU p64_continuous top4 bits nonzero")
        if int(np.count_nonzero(np.frombuffer(raw_bytes, dtype=np.uint8, offset=axi_bytes))) != 0:
            raise ValueError("CRU p64_continuous tail nonzero")
        w_pix = words_axi[:packed_words]
        pix = np.empty(packed_words * 6, dtype=np.uint16)
        mask = np.uint64(0x3FF)
        for k in range(6):
            pix[k::6] = ((w_pix >> np.uint64(10 * k)) & mask).astype(np.uint16)
        img = pix[:npix].reshape((h, w))
    else:
        words = array.array("Q")
        words.frombytes(raw_bytes[:axi_bytes])
        if sys.byteorder != "little":
            words.byteswap()
        if max(words) >= (1 << 60):
            raise ValueError("CRU p64_continuous top4 bits nonzero")
        if raw_bytes[axi_bytes:].strip(b"\x00"):
            raise ValueError("CRU p64_continuous tail nonzero")
        pix = array.array("H")
        ap = pix.append
        for q in words[:packed_words]:
            ap(q & 1023)
            ap((q >> 10) & 1023)
            ap((q >> 20) & 1023)
            ap((q >> 30) & 1023)
            ap((q >> 40) & 1023)
            ap((q >> 50) & 1023)
        del pix[npix:]
        img = pix

    return img, {
        "layout": PACKING_LAYOUT,
        "packed_words": packed_words,
        "axi_bytes": axi_bytes,
        "top4_nonzero_words": 0,
        "tail_nonzero_bytes": 0,
    }


def _extract_rect_np(img, x0, y0, rw, rh):
    return img[y0:y0 + rh, x0:x0 + rw].astype(np.float64)


def _zncc_and_err_np(a, b):
    diff = a - b
    mae = float(np.mean(np.abs(diff)))
    rmse = float(math.sqrt(float(np.mean(diff * diff))))
    a0 = a - float(np.mean(a))
    b0 = b - float(np.mean(b))
    denom = math.sqrt(float(np.sum(a0 * a0)) * float(np.sum(b0 * b0)))
    zncc = float(np.sum(a0 * b0) / denom) if denom > 1e-9 else 0.0
    return zncc, mae, rmse


def _binom3_np(img):
    """Zero-phase 3x3 binomial [1,2,1]x[1,2,1]/16 smoothing (crops 1px border).

    Reduces real Arducam 64MP G-plane temporal noise from 6.53 ADU to 3.63 ADU
    (3.2x variance reduction) without introducing any sub-pixel phase shift.
    """
    h = 0.25 * (img[:, :-2] + 2.0 * img[:, 1:-1] + img[:, 2:])
    return 0.25 * (h[:-2, :] + 2.0 * h[1:-1, :] + h[2:, :])


def _paired_t_stat_np(a, b0, b1, block=4):
    """Non-overlapping 4x4 block-averaged paired t-statistic testing b1 vs b0 fit to a.

    Uses mean-centered unit-variance normalized residuals (same shift/scale invariance as
    ZNCC). Returns t > 0 when shifted patch b1 reduces normalized squared error relative
    to zero-shift patch b0 significantly beyond spatially correlated sensor noise.
    Linear ramps (walls/vignettes) yield t ~ 0 because normalized ramps are shift-invariant.
    """
    a0 = a - float(np.mean(a))
    sa = float(np.std(a0))
    if sa < 1e-9:
        return 0.0
    a_n = a0 / sa

    def _norm(x):
        x0 = x - float(np.mean(x))
        sx = float(np.std(x0))
        return (x0 / sx) if sx > 1e-9 else np.zeros_like(x0)

    d = (a_n - _norm(b0)) ** 2 - (a_n - _norm(b1)) ** 2
    h, w = d.shape
    bh = max(1, h // block)
    bw = max(1, w // block)
    if bh * bw >= 9:
        d_blk = d[:bh * block, :bw * block].reshape(bh, block, bw, block).mean(axis=(1, 3)).ravel()
    else:
        d_blk = d.ravel()
    n = d_blk.size
    if n < 4:
        return 0.0
    sd = float(np.std(d_blk, ddof=1))
    if sd < 1e-12:
        return 0.0 if float(np.mean(d_blk)) <= 0.0 else 1e6
    return float(np.mean(d_blk)) / (sd / math.sqrt(n))


def _bayer_g_plane_np(patch):
    # SRGGB: R=(0,0), Gr=(0,1), Gb=(1,0), B=(1,1)
    return 0.5 * (patch[0::2, 1::2] + patch[1::2, 0::2])


def _bayer_full_g_np(patch):
    """Reconstruct full-resolution 1-pixel-grid green plane from SRGGB Bayer.

    Keeps exact measured Gr/Gb values at green sites and uses 4-neighbor green
    average at interior R/B sites (color-ratio independent, 1-px spatial grid).
    """
    g = patch.copy()
    g[2:-2:2, 2:-2:2] = 0.25 * (
        patch[1:-3:2, 2:-2:2]
        + patch[3:-1:2, 2:-2:2]
        + patch[2:-2:2, 1:-3:2]
        + patch[2:-2:2, 3:-1:2]
    )
    g[3:-1:2, 3:-1:2] = 0.25 * (
        patch[2:-2:2, 3:-1:2]
        + patch[4::2, 3:-1:2]
        + patch[3:-1:2, 2:-2:2]
        + patch[3:-1:2, 4::2]
    )
    return g[2:-2, 2:-2]


def _parabolic_subpixel_peak(z_m, z_0, z_p, step=1.0):
    """Exact 3-point parabola vertex through (-step, z_m), (0, z_0), (+step, z_p)."""
    denom = z_m + z_p - 2.0 * z_0
    if denom >= -1e-12:
        return None
    return 0.5 * step * (z_m - z_p) / denom


def _cfa_phase_check_np(pa, pb):
    """Compare same-phase channel errors vs swapped-phase errors at (0,0)."""
    ra, gra, gba, ba = pa[0::2, 0::2], pa[0::2, 1::2], pa[1::2, 0::2], pa[1::2, 1::2]
    rb, grb, gbb, bb = pb[0::2, 0::2], pb[0::2, 1::2], pb[1::2, 0::2], pb[1::2, 1::2]
    same_r_z, same_r_mae, _ = _zncc_and_err_np(ra, rb)
    same_gr_z, same_gr_mae, _ = _zncc_and_err_np(gra, grb)
    same_gb_z, same_gb_mae, _ = _zncc_and_err_np(gba, gbb)
    same_b_z, same_b_mae, _ = _zncc_and_err_np(ba, bb)
    same_mae_mean = 0.25 * (same_r_mae + same_gr_mae + same_gb_mae + same_b_mae)
    _, hswap_1, _ = _zncc_and_err_np(ra, grb)
    _, hswap_2, _ = _zncc_and_err_np(gba, bb)
    _, vswap_1, _ = _zncc_and_err_np(ra, gbb)
    _, vswap_2, _ = _zncc_and_err_np(gra, bb)
    _, dswap_1, _ = _zncc_and_err_np(ra, bb)
    hswap_mae = 0.5 * (hswap_1 + hswap_2)
    vswap_mae = 0.5 * (vswap_1 + vswap_2)
    raw_00_z, raw_00_mae, _ = _zncc_and_err_np(pa[:-1, :-1], pb[:-1, :-1])
    raw_hp1_z, raw_hp1_mae, _ = _zncc_and_err_np(pa[:-1, 1:], pb[:-1, :-1])
    raw_hm1_z, raw_hm1_mae, _ = _zncc_and_err_np(pa[:-1, :-1], pb[:-1, 1:])
    raw_vp1_z, raw_vp1_mae, _ = _zncc_and_err_np(pa[1:, :-1], pb[:-1, :-1])
    raw_vm1_z, raw_vm1_mae, _ = _zncc_and_err_np(pa[:-1, :-1], pb[1:, :-1])
    raw_h1_mae = min(raw_hp1_mae, raw_hm1_mae)
    raw_v1_mae = min(raw_vp1_mae, raw_vm1_mae)
    raw_h1_z = max(raw_hp1_z, raw_hm1_z)
    raw_v1_z = max(raw_vp1_z, raw_vm1_z)
    phase_ok = (raw_00_mae < raw_h1_mae) and (raw_00_mae < raw_v1_mae)
    return {
        "phase_ok": bool(phase_ok),
        "same_phase_mae": {
            "R": round(same_r_mae, 4),
            "Gr": round(same_gr_mae, 4),
            "Gb": round(same_gb_mae, 4),
            "B": round(same_b_mae, 4),
            "mean": round(same_mae_mean, 4),
        },
        "same_phase_zncc": {
            "R": round(same_r_z, 5),
            "Gr": round(same_gr_z, 5),
            "Gb": round(same_gb_z, 5),
            "B": round(same_b_z, 5),
        },
        "cross_phase_mae": {
            "h_swap_r_gr": round(hswap_mae, 4),
            "v_swap_r_gb": round(vswap_mae, 4),
            "diag_swap_r_b": round(dswap_1, 4),
        },
        "raw_00_mae": round(raw_00_mae, 4),
        "raw_h1_mae": round(raw_h1_mae, 4),
        "raw_v1_mae": round(raw_v1_mae, 4),
        "raw_00_zncc": round(raw_00_z, 5),
        "raw_h1_zncc": round(raw_h1_z, 5),
        "raw_v1_zncc": round(raw_v1_z, 5),
    }


def _wide_shift_estimate_np(img_a, img_b, axis, expected_shift):
    """Coarse 4x-binned 1D shift search along H or V to detect ignored/scaled sensor offsets."""
    ga = _bayer_g_plane_np(img_a.astype(np.float64))
    gb = _bayer_g_plane_np(img_b.astype(np.float64))
    ha, wa = (ga.shape[0] // 2) * 2, (ga.shape[1] // 2) * 2
    hb, wb = (gb.shape[0] // 2) * 2, (gb.shape[1] // 2) * 2
    ca = 0.25 * (ga[:ha:2, :wa:2] + ga[:ha:2, 1:wa:2] + ga[1:ha:2, :wa:2] + ga[1:ha:2, 1:wa:2])
    cb = 0.25 * (gb[:hb:2, :wb:2] + gb[:hb:2, 1:wb:2] + gb[1:hb:2, :wb:2] + gb[1:hb:2, 1:wb:2])
    step_px = 4
    h = min(ca.shape[0], cb.shape[0])
    w = min(ca.shape[1], cb.shape[1])
    span = w if axis == "horizontal" else h
    min_ov = max(16, span // 8)
    max_s = span - min_ov
    max_searchable_px = max_s * step_px
    if expected_shift > max_searchable_px:
        return {
            "applicable": False,
            "axis": axis,
            "coarse_step_px": step_px,
            "expected_shift_px": expected_shift,
            "max_searchable_px": max_searchable_px,
            "reason": "expected_shift_exceeds_wide_search_range",
        }

    best_s = 0
    best_z = -2.0
    z_at_zero = None
    z_at_expected = None
    if axis == "horizontal":
        for s in range(0, max_s + 1):
            ov = w - s
            z, _, _ = _zncc_and_err_np(ca[:h, s:s + ov], cb[:h, :ov])
            if s == 0:
                z_at_zero = z
            if s * step_px == expected_shift:
                z_at_expected = z
            if z > best_z:
                best_z = z
                best_s = s
    else:
        for s in range(0, max_s + 1):
            ov = h - s
            z, _, _ = _zncc_and_err_np(ca[s:s + ov, :w], cb[:ov, :w])
            if s == 0:
                z_at_zero = z
            if s * step_px == expected_shift:
                z_at_expected = z
            if z > best_z:
                best_z = z
                best_s = s
    measured_px = best_s * step_px
    return {
        "applicable": True,
        "axis": axis,
        "coarse_step_px": step_px,
        "expected_shift_px": expected_shift,
        "max_searchable_px": max_searchable_px,
        "measured_shift_px": measured_px,
        "best_zncc": round(best_z, 5),
        "zncc_at_zero_shift": round(z_at_zero, 5) if z_at_zero is not None else None,
        "zncc_at_expected_shift": round(z_at_expected, 5) if z_at_expected is not None else None,
        "offset_ignored_suspected": bool(expected_shift >= 32 and measured_px <= 8 and best_z >= 0.8),
        "coarse_matches_expected": bool(abs(measured_px - expected_shift) <= step_px),
    }


def analyze_seam(
    ta, img_a, tb, img_b,
    max_search, min_std, min_zncc, min_margin, max_subpx, ratio_tol, wide_search,
    fail_zncc=0.85, fail_t=4.0,
):
    """Analyze geometric shift, sub-pixel peak, noise-aware SNR, 2D sharpness, CFA parity, and photometry."""
    x0 = max(ta["x"], tb["x"])
    y0 = max(ta["y"], tb["y"])
    x1 = min(ta["x"] + ta["width"], tb["x"] + tb["width"])
    y1 = min(ta["y"] + ta["height"], tb["y"] + tb["height"])
    ov_w = x1 - x0
    ov_h = y1 - y0
    if ov_w < 8 or ov_h < 8:
        return None
    ov_w = (ov_w // 2) * 2
    ov_h = (ov_h // 2) * 2
    ax, ay = x0 - ta["x"], y0 - ta["y"]
    bx, by = x0 - tb["x"], y0 - tb["y"]

    if np is None:
        raise RuntimeError("numpy is required for 2D registration verification")

    pa_full = _extract_rect_np(img_a, ax, ay, ov_w, ov_h)
    pb_full = _extract_rect_np(img_b, bx, by, ov_w, ov_h)
    ga_full = _bayer_g_plane_np(pa_full)
    gb_full = _bayer_g_plane_np(pb_full)

    std_a = float(np.std(ga_full))
    std_b = float(np.std(gb_full))
    mean_a = float(np.mean(ga_full))
    mean_b = float(np.mean(gb_full))
    ratio = (mean_a / mean_b) if mean_b > 1e-6 else 0.0
    photometry_ok = abs(ratio - 1.0) <= ratio_tol

    # Single-patch high-frequency noise estimate (shift-invariant) via 3x3 binomial residual:
    # For white noise on G plane, std(g - binom3(g)) = sqrt(1 - 0.5 + 36/256) * sigma = 0.8004 * sigma.
    if ga_full.shape[0] >= 6 and ga_full.shape[1] >= 6:
        res_a = ga_full[1:-1, 1:-1] - _binom3_np(ga_full)
        res_b = gb_full[1:-1, 1:-1] - _binom3_np(gb_full)
        hf_noise_a = float(np.median(np.abs(res_a)) / (0.6745 * 0.8004))
        hf_noise_b = float(np.median(np.abs(res_b)) / (0.6745 * 0.8004))
    else:
        hf_noise_a = 0.0
        hf_noise_b = 0.0
    sig_std_a = float(math.sqrt(max(0.0, std_a * std_a - hf_noise_a * hf_noise_a)))
    sig_std_b = float(math.sqrt(max(0.0, std_b * std_b - hf_noise_b * hf_noise_b)))
    texture_ok = (std_a >= min_std) and (std_b >= min_std) and (sig_std_a >= min_std) and (sig_std_b >= min_std)

    # Zero-phase 3x3 binomial smoothing before coarse ZNCC sweep (preserves 0.000 px phase).
    use_smooth_coarse = (ga_full.shape[0] >= 14 and ga_full.shape[1] >= 14)
    ga_use = _binom3_np(ga_full) if use_smooth_coarse else ga_full
    gb_use = _binom3_np(gb_full) if use_smooth_coarse else gb_full
    gh, gw = ga_use.shape

    # On tiny 64x64 corner overlaps, cap coarse radius to +/-8 px so ref_a retains 22x22
    # samples (2.5x larger area than 14x14), eliminating finite-sample border variance.
    corner_cap = 8 if (ov_w <= 64 and ov_h <= 64) else max_search
    rx = min(max_search, corner_cap, max(2, ((gw - 4) // 2) * 2))
    ry = min(max_search, corner_cap, max(2, ((gh - 4) // 2) * 2))
    rx = (rx // 2) * 2
    ry = (ry // 2) * 2

    b_rx = rx // 2
    b_ry = ry // 2
    ref_a = ga_use[b_ry:gh - b_ry, b_rx:gw - b_rx]

    grid_z = {}
    candidates = []
    best = None
    best_nonzero = None
    z00 = mae00 = rmse00 = None

    for dy in range(-ry, ry + 1, 2):
        sby = b_ry + (dy // 2)
        for dx in range(-rx, rx + 1, 2):
            sbx = b_rx + (dx // 2)
            sub_b = gb_use[sby:sby + ref_a.shape[0], sbx:sbx + ref_a.shape[1]]
            z, mae, rmse = _zncc_and_err_np(ref_a, sub_b)
            grid_z[(dx, dy)] = z
            entry = {
                "dx": dx,
                "dy": dy,
                "zncc": round(z, 6),
                "mae": round(mae, 4),
                "rmse": round(rmse, 4),
            }
            if dx == 0 and dy == 0:
                z00, mae00, rmse00 = z, mae, rmse
            if best is None or z > best["zncc"] or (z == best["zncc"] and mae < best["mae"]):
                best = entry
            if (dx != 0 or dy != 0) and (best_nonzero is None or z > best_nonzero["zncc"]):
                best_nonzero = entry
            if abs(dx) <= 4 and abs(dy) <= 4:
                candidates.append(entry)

    # Per-axis outer sharpness (M2): check horizontal (dy=0, |dx|>=h_outer_r) and
    # vertical (dx=0, |dy|>=v_outer_r) independently so 1D stripes are rejected as INCONCLUSIVE.
    h_outer_r = min(8, rx) if rx >= 4 else rx
    v_outer_r = min(8, ry) if ry >= 4 else ry
    h_outer_vals = [grid_z[(dx, 0)] for dx in range(-rx, rx + 1, 2) if abs(dx) >= h_outer_r]
    v_outer_vals = [grid_z[(0, dy)] for dy in range(-ry, ry + 1, 2) if abs(dy) >= v_outer_r]
    h_axis_margin = (z00 - max(h_outer_vals)) if (z00 is not None and h_outer_vals) else 0.0
    v_axis_margin = (z00 - max(v_outer_vals)) if (z00 is not None and v_outer_vals) else 0.0
    axis_2d_ok = (h_axis_margin >= min_margin) and (v_axis_margin >= min_margin)

    # Paired 4x4 block-averaged t-test for coarse nonzero shift
    coarse_t = 0.0
    if best["dx"] != 0 or best["dy"] != 0:
        sub_b0 = gb_use[b_ry:b_ry + ref_a.shape[0], b_rx:b_rx + ref_a.shape[1]]
        sub_b1 = gb_use[
            b_ry + (best["dy"] // 2):b_ry + (best["dy"] // 2) + ref_a.shape[0],
            b_rx + (best["dx"] // 2):b_rx + (best["dx"] // 2) + ref_a.shape[1],
        ]
        coarse_t = _paired_t_stat_np(ref_a, sub_b0, sub_b1, block=4)

    # Fine 1-pixel-step search + sub-pixel parabolic vertex on zero-phase smoothed full-res G plane (M1):
    # catches 1-pixel H, V, and diagonal scene shifts even with a fixed Bayer CFA.
    fa_full = _bayer_full_g_np(pa_full)
    fb_full = _bayer_full_g_np(pb_full)
    use_smooth_fine = (fa_full.shape[0] >= 12 and fa_full.shape[1] >= 12 and max(hf_noise_a, hf_noise_b) >= 1.5)
    fa_use = _binom3_np(fa_full) if use_smooth_fine else fa_full
    fb_use = _binom3_np(fb_full) if use_smooth_fine else fb_full
    fine_r = 2 if (fa_use.shape[0] >= 8 and fa_use.shape[1] >= 8) else 1
    f_ref = fa_use[fine_r:fa_use.shape[0] - fine_r, fine_r:fa_use.shape[1] - fine_r]
    fh, fw = f_ref.shape
    fine_grid = {}
    fine_best = None
    fine_best_nz = None
    for fdy in range(-fine_r, fine_r + 1):
        for fdx in range(-fine_r, fine_r + 1):
            f_sub = fb_use[fine_r + fdy:fine_r + fdy + fh, fine_r + fdx:fine_r + fdx + fw]
            fz, fmae, _ = _zncc_and_err_np(f_ref, f_sub)
            fine_grid[(fdx, fdy)] = fz
            f_ent = {"dx": fdx, "dy": fdy, "zncc": round(fz, 6), "mae": round(fmae, 4)}
            if fine_best is None or fz > fine_best["zncc"] or (fz == fine_best["zncc"] and fmae < fine_best["mae"]):
                fine_best = f_ent
            if (fdx != 0 or fdy != 0) and (fine_best_nz is None or fz > fine_best_nz["zncc"]):
                fine_best_nz = f_ent
    fine_z00 = fine_grid[(0, 0)]
    fine_margin = (fine_z00 - fine_best_nz["zncc"]) if fine_best_nz is not None else 0.0
    fine_exact_zero = (fine_best["dx"] == 0 and fine_best["dy"] == 0 and fine_margin > 0.0)
    subpx_dx = _parabolic_subpixel_peak(fine_grid[(-1, 0)], fine_z00, fine_grid[(1, 0)], step=1.0)
    subpx_dy = _parabolic_subpixel_peak(fine_grid[(0, -1)], fine_z00, fine_grid[(0, 1)], step=1.0)
    subpx_ok = (
        fine_exact_zero
        and subpx_dx is not None
        and subpx_dy is not None
        and abs(subpx_dx) < max_subpx
        and abs(subpx_dy) < max_subpx
    )

    fine_t = 0.0
    if fine_best["dx"] != 0 or fine_best["dy"] != 0:
        f_sub0 = fb_use[fine_r:fine_r + fh, fine_r:fine_r + fw]
        f_sub1 = fb_use[fine_r + fine_best["dy"]:fine_r + fine_best["dy"] + fh,
                        fine_r + fine_best["dx"]:fine_r + fine_best["dx"] + fw]
        fine_t = _paired_t_stat_np(f_ref, f_sub0, f_sub1, block=4)

    # 1-pixel refinement (+/-1 px) around coarse best_shift when nonzero, for accurate shift reporting
    refined_shift = [fine_best["dx"], fine_best["dy"]]
    refined_zncc = fine_best["zncc"]
    if best["dx"] != 0 or best["dy"] != 0:
        pad_x = abs(best["dx"]) + 1
        pad_y = abs(best["dy"]) + 1
        if (fa_use.shape[0] > 2 * pad_y + 4) and (fa_use.shape[1] > 2 * pad_x + 4):
            r_ref = fa_use[pad_y:fa_use.shape[0] - pad_y, pad_x:fa_use.shape[1] - pad_x]
            rh_r, rw_r = r_ref.shape
            r_best_z = -2.0
            r_best_xy = [best["dx"], best["dy"]]
            for rdy in range(best["dy"] - 1, best["dy"] + 2):
                for rdx in range(best["dx"] - 1, best["dx"] + 2):
                    r_sub = fb_use[pad_y + rdy:pad_y + rdy + rh_r, pad_x + rdx:pad_x + rdx + rw_r]
                    rz, _, _ = _zncc_and_err_np(r_ref, r_sub)
                    if rz > r_best_z:
                        r_best_z = rz
                        r_best_xy = [rdx, rdy]
            refined_shift = r_best_xy
            refined_zncc = round(r_best_z, 6)
        else:
            refined_shift = [best["dx"], best["dy"]]
            refined_zncc = best["zncc"]

    cfa = _cfa_phase_check_np(pa_full, pb_full)
    margin = (z00 - best_nonzero["zncc"]) if (z00 is not None and best_nonzero is not None) else 0.0
    shift_exact_zero = (best["dx"] == 0 and best["dy"] == 0)
    zncc_ok = (z00 is not None and z00 >= min_zncc)
    strict_peak_ok = margin > 0.0
    z_peak = max(best["zncc"], fine_best["zncc"])

    wide_diag = None
    if wide_search or (ov_w >= 256 and ta["y"] == tb["y"]) or (ov_h >= 256 and ta["x"] == tb["x"]):
        if ta["y"] == tb["y"] and tb["x"] > ta["x"]:
            wide_diag = _wide_shift_estimate_np(img_a, img_b, "horizontal", tb["x"] - ta["x"])
        elif ta["x"] == tb["x"] and tb["y"] > ta["y"]:
            wide_diag = _wide_shift_estimate_np(img_a, img_b, "vertical", tb["y"] - ta["y"])

    # Evidence-based FAIL vs INCONCLUSIVE separation (PASS gate remains strictly unchanged):
    fail_reasons = []
    inconclusive_reasons = []

    if not photometry_ok:
        fail_reasons.append("photometry_ratio=%.4f_outside_tol_%.2f" % (ratio, ratio_tol))

    cfa_strong_mismatch = (
        (not cfa["phase_ok"])
        and (max(cfa["raw_h1_zncc"], cfa["raw_v1_zncc"]) >= fail_zncc)
        and (cfa["raw_00_mae"] > min(cfa["raw_h1_mae"], cfa["raw_v1_mae"]) * 1.02)
    )
    if cfa_strong_mismatch:
        fail_reasons.append(
            "cfa_phase_mismatch(raw00_mae=%.2f,h1=%.2f,v1=%.2f)"
            % (cfa["raw_00_mae"], cfa["raw_h1_mae"], cfa["raw_v1_mae"])
        )

    if (
        wide_diag is not None
        and wide_diag.get("applicable") is True
        and (not wide_diag["coarse_matches_expected"])
        and (wide_diag.get("best_zncc", 0.0) >= fail_zncc)
    ):
        fail_reasons.append(
            "wide_shift_mismatch_measured=%d_expected=%d_zncc=%.4f"
            % (wide_diag["measured_shift_px"], wide_diag["expected_shift_px"], wide_diag["best_zncc"])
        )

    coarse_shift_proven = (not shift_exact_zero) and (best["zncc"] >= fail_zncc) and (coarse_t >= fail_t)
    fine_shift_proven = (not fine_exact_zero) and (fine_best["zncc"] >= fail_zncc) and (fine_t >= fail_t)
    subpx_shift_proven = fine_exact_zero and (not subpx_ok) and (fine_z00 >= min_zncc) and axis_2d_ok

    if coarse_shift_proven:
        fail_reasons.append(
            "best_shift_nonzero=(%d,%d)_refined=(%d,%d)_zncc=%.5f_z00=%.5f_t=%.2f"
            % (best["dx"], best["dy"], refined_shift[0], refined_shift[1], best["zncc"], z00, coarse_t)
        )
    if fine_shift_proven:
        fail_reasons.append(
            "fine_1px_shift_nonzero=(%d,%d)_zncc=%.5f_z00=%.5f_t=%.2f"
            % (fine_best["dx"], fine_best["dy"], fine_best["zncc"], fine_z00, fine_t)
        )
    if subpx_shift_proven:
        fail_reasons.append(
            "subpixel_shift_exceeds_%.2fpx:(dx=%s,dy=%s)"
            % (
                max_subpx,
                "%.3f" % subpx_dx if subpx_dx is not None else "undef",
                "%.3f" % subpx_dy if subpx_dy is not None else "undef",
            )
        )

    if fail_reasons:
        status = "FAIL"
        reasons = fail_reasons
    else:
        pass_ok = (
            texture_ok
            and shift_exact_zero
            and zncc_ok
            and strict_peak_ok
            and fine_exact_zero
            and subpx_ok
            and axis_2d_ok
            and cfa["phase_ok"]
            and photometry_ok
        )
        if pass_ok:
            status = "PASS"
            reasons = []
        else:
            if not texture_ok:
                inconclusive_reasons.append(
                    "low_texture_std=(%.2f,%.2f)_sig_std=(%.2f,%.2f)_hf_noise=(%.2f,%.2f)_lt_%.2f"
                    % (std_a, std_b, sig_std_a, sig_std_b, hf_noise_a, hf_noise_b, min_std)
                )
            if not zncc_ok:
                inconclusive_reasons.append(
                    "low_snr_zncc00=%.5f_zpeak=%.5f_lt_%.3f" % (z00, z_peak, min_zncc)
                )
            if not shift_exact_zero:
                inconclusive_reasons.append(
                    "weak_or_ambiguous_coarse_shift=(%d,%d)_zncc=%.5f_t=%.2f_lt_%.2f"
                    % (best["dx"], best["dy"], best["zncc"], coarse_t, fail_t)
                )
            elif not strict_peak_ok:
                inconclusive_reasons.append("flat_peak_margin=%.6f" % margin)
            if not fine_exact_zero:
                inconclusive_reasons.append(
                    "weak_or_ambiguous_fine_shift=(%d,%d)_zncc=%.5f_t=%.2f_lt_%.2f"
                    % (fine_best["dx"], fine_best["dy"], fine_best["zncc"], fine_t, fail_t)
                )
            elif not subpx_ok:
                inconclusive_reasons.append(
                    "subpixel_peak_ambiguous:(dx=%s,dy=%s)"
                    % (
                        "%.3f" % subpx_dx if subpx_dx is not None else "undef",
                        "%.3f" % subpx_dy if subpx_dy is not None else "undef",
                    )
                )
            if not cfa["phase_ok"]:
                inconclusive_reasons.append(
                    "cfa_phase_noisy_not_significant(raw00_z=%.4f,h1_z=%.4f,v1_z=%.4f)"
                    % (cfa["raw_00_zncc"], cfa["raw_h1_zncc"], cfa["raw_v1_zncc"])
                )
            if not axis_2d_ok:
                inconclusive_reasons.append(
                    "1d_or_low_axis_sharpness:h_margin=%.5f,v_margin=%.5f_lt_%.4f"
                    % (h_axis_margin, v_axis_margin, min_margin)
                )

            only_1d = (
                texture_ok and shift_exact_zero and zncc_ok and strict_peak_ok
                and fine_exact_zero and subpx_ok and cfa["phase_ok"] and (not axis_2d_ok)
            )
            status = "INCONCLUSIVE_1D_TEXTURE" if only_1d else "INCONCLUSIVE_LOW_TEXTURE"
            reasons = inconclusive_reasons

    return {
        "pair": [ta.get("tile_id", ta["file"]), tb.get("tile_id", tb["file"])],
        "overlap_rect": {"x": x0, "y": y0, "width": ov_w, "height": ov_h},
        "expected_delta": {"dx": tb["x"] - ta["x"], "dy": tb["y"] - ta["y"]},
        "search_radius_px": {"rx": rx, "ry": ry, "step": 2},
        "texture": {
            "std_a": round(std_a, 3),
            "std_b": round(std_b, 3),
            "hf_noise_a": round(hf_noise_a, 3),
            "hf_noise_b": round(hf_noise_b, 3),
            "signal_std_a": round(sig_std_a, 3),
            "signal_std_b": round(sig_std_b, 3),
            "min_required": min_std,
            "ok": texture_ok,
        },
        "photometry": {"mean_a": round(mean_a, 3), "mean_b": round(mean_b, 3), "ratio": round(ratio, 5), "ok": photometry_ok},
        "zero_shift": {"zncc": round(z00, 6), "mae": round(mae00, 4), "rmse": round(rmse00, 4)},
        "best_shift": best,
        "best_nonzero_shift": best_nonzero,
        "peak_margin": round(margin, 6),
        "shift_significance": {
            "z_peak": round(z_peak, 6),
            "fail_zncc": fail_zncc,
            "coarse_t": round(coarse_t, 3),
            "fine_t": round(fine_t, 3),
            "fail_t": fail_t,
            "refined_shift_px": refined_shift,
            "refined_zncc": refined_zncc,
            "smoothing": "3x3_binomial_zero_phase" if use_smooth_coarse else "none",
        },
        "axis_margins": {
            "h_outer_r": h_outer_r,
            "v_outer_r": v_outer_r,
            "h_margin": round(h_axis_margin, 6),
            "v_margin": round(v_axis_margin, 6),
            "min_required": min_margin,
            "ok": axis_2d_ok,
        },
        "subpixel_peak": {
            "fine_1px_best": [fine_best["dx"], fine_best["dy"]],
            "fine_1px_margin": round(fine_margin, 6),
            "dx": round(subpx_dx, 4) if subpx_dx is not None else None,
            "dy": round(subpx_dy, 4) if subpx_dy is not None else None,
            "max_allowed": max_subpx,
            "ok": subpx_ok,
        },
        "cfa_phase": cfa,
        "wide_shift_estimate": wide_diag,
        "nearby_grid": candidates,
        "status": status,
        "reasons": reasons,
    }


def verify_manifest(
    manifest_path,
    max_search=16,
    min_std=3.0,
    min_zncc=0.90,
    min_margin=0.001,
    max_subpx=0.5,
    ratio_tol=0.15,
    wide_search=False,
    report_out=None,
    validated_manifest_out=None,
    calib_report_path=None,
    fail_zncc=0.85,
    fail_t=4.0,
):
    mpath = Path(manifest_path)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    cw, ch = int(manifest["width"]), int(manifest["height"])
    bayer = manifest.get("bayer", "")
    if bayer != "SRGGB":
        raise ValueError("expected bayer SRGGB, got %r" % bayer)
    tile_refs = manifest.get("tiles", [])
    if len(tile_refs) < 2:
        raise ValueError("need at least 2 overlapping tiles to verify registration")

    loaded = []
    ref_controls = None
    ref_boot_id = None
    ref_build_id = None

    for entry in tile_refs:
        tpath = mpath.parent / entry
        t = json.loads(tpath.read_text(encoding="utf-8"))
        x, y, tw, th = int(t["x"]), int(t["y"]), int(t["width"]), int(t["height"])
        if min(x, y) < 0 or tw > 2800 or th > 4096 or x + tw > cw or y + th > ch:
            raise ValueError("tile bounds invalid: %s" % entry)
        if x % 2 or y % 2 or tw % 2 or th % 4:
            raise ValueError("tile alignment invalid: %s" % entry)
        if t.get("layout") != PACKING_LAYOUT or t.get("bayer") != bayer or int(t.get("bytesperline", -1)) != tw * 2:
            raise ValueError("tile packing/bayer invalid: %s" % entry)
        raw_path = tpath.parent / t["file"]
        raw_bytes = raw_path.read_bytes()
        if len(raw_bytes) != tw * th * 2 or int(t.get("sizeimage", -1)) != len(raw_bytes):
            raise ValueError("tile size mismatch: %s" % entry)
        if hashlib.sha256(raw_bytes).hexdigest() != t.get("sha256"):
            raise ValueError("tile sha256 mismatch: %s" % entry)

        # M4: Require ALL locked control keys to be present and identical across tiles
        ctrls = t.get("controls")
        if not isinstance(ctrls, dict):
            raise ValueError("controls missing in %s" % entry)
        missing_keys = [k for k in CONTROL_LOCK_KEYS if k not in ctrls or ctrls[k] is None]
        if missing_keys:
            raise ValueError("required locked controls missing (%s) in %s" % (",".join(missing_keys), entry))
        locked = {k: ctrls[k] for k in CONTROL_LOCK_KEYS}
        if locked["horizontal_flip"] != 0 or locked["vertical_flip"] != 0:
            raise ValueError("flip must be 0 for tile registration: %s" % entry)
        if ref_controls is None:
            ref_controls = locked
        elif locked != ref_controls:
            raise ValueError("controls differ across tiles (%s != %s) at %s" % (locked, ref_controls, entry))

        # M4: Require boot_id and module_build_id on every tile and identical across all tiles
        tile_boot = t.get("boot_id")
        if not isinstance(tile_boot, str) or not tile_boot.strip():
            raise ValueError("boot_id missing or empty in %s" % entry)
        if ref_boot_id is None:
            ref_boot_id = tile_boot
        elif tile_boot != ref_boot_id:
            raise ValueError("boot_id mismatch across tiles (%s != %s) at %s" % (tile_boot, ref_boot_id, entry))

        tile_bid = t.get("module_build_id")
        if not isinstance(tile_bid, str) or not tile_bid.strip():
            raise ValueError("module_build_id missing or empty in %s" % entry)
        if ref_build_id is None:
            ref_build_id = tile_bid
        elif tile_bid != ref_build_id:
            raise ValueError("module_build_id mismatch across tiles (%s != %s) at %s" % (tile_bid, ref_build_id, entry))

        img, _ = unpack_p64_to_2d(raw_bytes, tw, th)
        loaded.append((entry, tpath, t, img))

    cov = np.zeros((ch, cw), dtype=np.uint8)
    for _, _, t, _ in loaded:
        cov[t["y"]:t["y"] + t["height"], t["x"]:t["x"] + t["width"]] = 1
    full_coverage = bool(np.all(cov))
    uncovered_pixels = int(np.count_nonzero(cov == 0))

    seams = []
    for i in range(len(loaded)):
        for j in range(i + 1, len(loaded)):
            res = analyze_seam(
                loaded[i][2], loaded[i][3],
                loaded[j][2], loaded[j][3],
                max_search=max_search,
                min_std=min_std,
                min_zncc=min_zncc,
                min_margin=min_margin,
                max_subpx=max_subpx,
                ratio_tol=ratio_tol,
                wide_search=wide_search,
                fail_zncc=fail_zncc,
                fail_t=fail_t,
            )
            if res is not None:
                seams.append(res)

    if not seams:
        raise ValueError("no overlapping tile pairs found; cannot verify spatial registration")

    statuses = [s["status"] for s in seams]
    if all(st == "PASS" for st in statuses):
        overall = "PASS_ALL_SEAMS_EXACT_1TO1"
    elif any(st == "FAIL" for st in statuses):
        overall = "FAIL_REGISTRATION_MISMATCH"
    elif any(st == "INCONCLUSIVE_1D_TEXTURE" for st in statuses):
        overall = "INCONCLUSIVE_1D_TEXTURE"
    else:
        overall = "INCONCLUSIVE_LOW_TEXTURE"

    calib_sha = None
    calib_build_id = None
    if calib_report_path:
        cp = Path(calib_report_path)
        c_bytes = cp.read_bytes()
        c_json = json.loads(c_bytes.decode("utf-8"))
        if c_json.get("overall_verdict") != "PASS_ALL_SEAMS_EXACT_1TO1":
            raise ValueError("calib report did not pass: %r" % c_json.get("overall_verdict"))
        calib_build_id = c_json.get("module_build_id")
        if not isinstance(calib_build_id, str) or not calib_build_id.strip():
            raise ValueError("calib report missing module_build_id")
        if calib_build_id != ref_build_id:
            raise ValueError(
                "calib report module_build_id mismatch (%s != current tiles %s)"
                % (calib_build_id, ref_build_id)
            )
        calib_sha = hashlib.sha256(c_bytes).hexdigest()

    tile_bid_verified_vals = [t.get("build_id_verified") for _, _, t, _ in loaded if "build_id_verified" in t]
    build_id_verified_summary = None if not tile_bid_verified_vals else all(bool(v) for v in tile_bid_verified_vals)

    report = {
        "manifest": str(mpath),
        "canvas": {"width": cw, "height": ch, "bayer": bayer, "full_coverage": full_coverage, "uncovered_pixels": uncovered_pixels},
        "tiles_count": len(loaded),
        "seams_checked": len(seams),
        "controls_locked": ref_controls,
        "boot_id": ref_boot_id,
        "module_build_id": ref_build_id,
        "build_id_verified": build_id_verified_summary,
        "calib_report_sha256": calib_sha,
        "calib_report_build_id": calib_build_id,
        "thresholds": {
            "max_search_px": max_search,
            "min_std": min_std,
            "min_zncc": min_zncc,
            "fail_zncc": fail_zncc,
            "fail_t": fail_t,
            "smoothing": "3x3_binomial_zero_phase",
            "min_axis_margin": min_margin,
            "max_subpixel_shift_px": max_subpx,
            "ratio_tol": ratio_tol,
        },
        "overall_verdict": overall,
        "seams": seams,
    }

    report_text = json.dumps(report, indent=2) + "\n"
    report_sha = hashlib.sha256(report_text.encode("utf-8")).hexdigest()
    if report_out:
        Path(report_out).parent.mkdir(parents=True, exist_ok=True)
        Path(report_out).write_text(report_text, encoding="utf-8")

    if validated_manifest_out:
        if overall != "PASS_ALL_SEAMS_EXACT_1TO1":
            raise ValueError("refusing to write validated manifest: verdict=%s" % overall)
        if not full_coverage:
            raise ValueError("refusing to write stitchable validated manifest: uncovered_pixels=%d" % uncovered_pixels)
        out_m = Path(validated_manifest_out)
        out_dir = out_m.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        promoted_tiles = []
        for entry, tpath, t, _ in loaded:
            t_copy = dict(t)
            t_copy["validated"] = True
            t_copy["spatial_verified"] = True
            t_copy["registration_report_sha256"] = report_sha
            if calib_sha:
                t_copy["calib_report_sha256"] = calib_sha
            raw_abs = (tpath.parent / t["file"]).resolve()
            try:
                rel_raw = str(raw_abs.relative_to(out_dir.resolve())).replace("\\", "/")
            except ValueError:
                rel_raw = str(raw_abs)
            t_copy["file"] = rel_raw
            out_tile_name = Path(entry).stem + ".validated.json"
            (out_dir / out_tile_name).write_text(json.dumps(t_copy, indent=2) + "\n", encoding="utf-8")
            promoted_tiles.append(out_tile_name)

        m_copy = dict(manifest)
        m_copy["validated_sensor_coordinates"] = True
        m_copy["registration_verdict"] = overall
        m_copy["registration_report_sha256"] = report_sha
        if calib_sha:
            m_copy["calib_report_sha256"] = calib_sha
        m_copy["tiles"] = promoted_tiles
        out_m.write_text(json.dumps(m_copy, indent=2) + "\n", encoding="utf-8")

    return report


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("manifest", help="Path to capture manifest.json")
    ap.add_argument("--report", default="", help="Write JSON verification report to this path")
    ap.add_argument("--write-validated-manifest", default="", help="Write validated manifest ONLY when all seams PASS and canvas is 100%% covered")
    ap.add_argument("--calib-report", default="", help="Optional passed calib-3 registration-report.json whose SHA256 is embedded in promoted manifest")
    ap.add_argument("--max-search", type=int, default=16, help="Max +/- even pixel search radius (default: 16)")
    ap.add_argument("--min-std", type=float, default=3.0, help="Min overlap G-channel stddev & noise-subtracted signal stddev in 10-bit ADU (default: 3.0)")
    ap.add_argument("--min-zncc", type=float, default=0.90, help="Min ZNCC at (0,0) for PASS (default: 0.90)")
    ap.add_argument("--fail-zncc", type=float, default=0.85, help="Min peak ZNCC required to prove geometric FAIL vs INCONCLUSIVE (default: 0.85)")
    ap.add_argument("--fail-t", type=float, default=4.0, help="Min 4x4 block-averaged paired t-statistic required to prove geometric FAIL (default: 4.0)")
    ap.add_argument("--min-margin", type=float, default=0.001, help="Min per-axis outer ZNCC drop (default: 0.001)")
    ap.add_argument("--max-subpx", type=float, default=0.5, help="Max |subpixel parabolic peak| in full-res px (default: 0.5)")
    ap.add_argument("--ratio-tol", type=float, default=0.15, help="Max overlap mean ratio drift from 1.0 (default: 0.15)")
    ap.add_argument("--wide-search", action="store_true", help="Force coarse global 1D shift search when range allows")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        report = verify_manifest(
            args.manifest,
            max_search=args.max_search,
            min_std=args.min_std,
            min_zncc=args.min_zncc,
            min_margin=args.min_margin,
            max_subpx=args.max_subpx,
            ratio_tol=args.ratio_tol,
            wide_search=args.wide_search,
            report_out=args.report or None,
            validated_manifest_out=args.write_validated_manifest or None,
            calib_report_path=args.calib_report or None,
            fail_zncc=args.fail_zncc,
            fail_t=args.fail_t,
        )
    except (ValueError, KeyError, OSError, RuntimeError) as e:
        print("TILES_VERIFY=STOP:%s" % e, file=sys.stderr)
        return 1
    print(json.dumps({
        "overall_verdict": report["overall_verdict"],
        "seams_checked": report["seams_checked"],
        "full_coverage": report["canvas"]["full_coverage"],
        "seams": [
            {
                "pair": s["pair"],
                "status": s["status"],
                "best_shift": [s["best_shift"]["dx"], s["best_shift"]["dy"]],
                "refined_shift": s["shift_significance"]["refined_shift_px"],
                "subpx": [s["subpixel_peak"]["dx"], s["subpixel_peak"]["dy"]],
                "axis_margins": [s["axis_margins"]["h_margin"], s["axis_margins"]["v_margin"]],
                "texture_std": [s["texture"]["std_a"], s["texture"]["std_b"]],
                "signal_std": [s["texture"]["signal_std_a"], s["texture"]["signal_std_b"]],
                "mean_g": [s["photometry"]["mean_a"], s["photometry"]["mean_b"]],
                "zncc_00": s["zero_shift"]["zncc"],
                "z_peak": s["shift_significance"]["z_peak"],
                "t_stats": [s["shift_significance"]["coarse_t"], s["shift_significance"]["fine_t"]],
                "mae_00": s["zero_shift"]["mae"],
                "cfa_ok": s["cfa_phase"]["phase_ok"],
                "wide_shift": s["wide_shift_estimate"].get("measured_shift_px") if s["wide_shift_estimate"] else None,
                "reasons": s["reasons"],
            }
            for s in report["seams"]
        ],
    }, indent=2))
    if report["overall_verdict"] != "PASS_ALL_SEAMS_EXACT_1TO1":
        bad_details = []
        for s in report["seams"]:
            if s["status"] != "PASS":
                bad_details.append(
                    "%s:%s(%s)" % ("-".join(s["pair"]), s["status"], ";".join(s["reasons"]))
                )
        hint = ""
        if report["overall_verdict"] == "INCONCLUSIVE_LOW_TEXTURE":
            hint = " [insufficient signal/texture: use high-contrast non-periodic 2D chart and increase gain/exposure]"
        elif report["overall_verdict"] == "INCONCLUSIVE_1D_TEXTURE":
            hint = " [1D stripe ambiguity: place 2D non-periodic texture across both H and V axes]"
        print(
            "TILES_VERIFY=%s: %s%s" % (report["overall_verdict"], ", ".join(bad_details), hint),
            file=sys.stderr,
        )
    return 0 if report["overall_verdict"] == "PASS_ALL_SEAMS_EXACT_1TO1" else 2


if __name__ == "__main__":
    raise SystemExit(main())

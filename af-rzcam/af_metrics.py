# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Pure Python 3.8 stdlib focus sharpness metrics for RZBoard V2L (no numpy/cv2/PIL).

Supports:
- CRU-RAW10-P64-CONT (64-bit LE word = 6x10-bit pixels, bits 60..63 == 0, 16B AXI
  aligned, zero tail): extracts center ROI of the Gr Bayer channel directly from
  the relevant 64-bit words without unpacking the full frame.
- YUYV 4:2:2 (8-bit Y luma at even byte offsets): extracts center ROI of Y plane.

Sharpness metric & anti-false-positive gates:
- Two-frame temporal noise subtraction on the 2x2 box-averaged plane:
    noise_bin2_ten = 0.5 * mean(sobel_energy(b2_final - b2_prev))
    net_bin2_ten   = max(bin2_ten - noise_bin2_ten, 0.0)
    ten_snr        = net_bin2_ten / max(noise_bin2_ten, 1e-9)
    norm_net_ten   = net_bin2_ten / max(signal_mean, 1.0)**2
  This removes read/shot noise floor completely (eliminating false positives on
  blank walls even under +/-30% per-position illumination jitter) while dividing
  by signal_mean**2 removes uniform brightness drift from focus breathing.
- Multi-gate validation:
  1. Exposure sanity: TOO_DARK, OVEREXPOSED.
  2. Noise-subtracted SNR & absolute score: LOW_TEXTURE (when 2 frames present,
     requires peak ten_snr >= min_snr).
  3. Focus contrast gain: norm_ratio >= 1.35x and raw_ratio >= 1.20x.
  4. Metric agreement: norm Tenengrad, raw Tenengrad, and norm Brenner peaks agree.
  5. Peak shape / neighbor consistency: adjacent neighbor positions must rise
     above the trough floor (rejects isolated single-position spikes).
  6. Confirmation re-measurement: re-measuring best_pos and a distant off-peak
     position must reproduce both peak score and best/far >= 1.35x (rejects
     transient moving objects passing through one focus step).
"""
from __future__ import annotations

import array
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PACKING_LAYOUT = 'CRU-RAW10-P64-CONT'


def write_text_lf(path: Path, text: str) -> None:
    """Write UTF-8 text with LF newlines (Python 3.6+ safe; avoids 3.10+ write_text newline)."""
    with Path(path).open('w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def validate_p64_header_and_tail(data: bytes, w: int, h: int) -> Tuple[array.array, int, int]:
    """Validate CRU-RAW10-P64-CONT framing (100% top4==0 and 100% tail==0 at C speed)."""
    npix = w * h
    expected = npix * 2
    if len(data) != expected:
        raise ValueError('capture length %d != %d' % (len(data), expected))
    packed_words = (npix + 5) // 6
    axi_words = ((packed_words + 1) // 2) * 2
    axi_bytes = axi_words * 8
    words = array.array('Q')
    words.frombytes(data[:axi_bytes])
    if sys.byteorder != 'little':
        words.byteswap()
    if max(words) >= (1 << 60):
        raise ValueError('CRU p64_continuous top4 bits (bits 60..63) nonzero')
    if data[axi_bytes:].strip(b'\x00'):
        raise ValueError('CRU p64_continuous tail after 16B AXI alignment nonzero')
    return words, packed_words, axi_bytes


def extract_p64_gr_center_roi(
    data: bytes,
    w: int,
    h: int,
    roi_frac: float = 0.5,
    max_roi_w: int = 600,
    max_roi_h: int = 450,
    validate_full: bool = True,
) -> Tuple[List[List[int]], int, int]:
    """Extract center ROI of the Gr channel (even rows, odd cols in SRGGB) from p64 RAW10."""
    if w % 2 != 0 or h % 2 != 0:
        raise ValueError('RAW10 Bayer dimensions must be even: %dx%d' % (w, h))
    if validate_full:
        words, _, _ = validate_p64_header_and_tail(data, w, h)
    else:
        npix = w * h
        expected = npix * 2
        if len(data) != expected:
            raise ValueError('capture length %d != %d' % (len(data), expected))
        packed_words = (npix + 5) // 6
        axi_words = ((packed_words + 1) // 2) * 2
        words = array.array('Q')
        words.frombytes(data[:axi_words * 8])
        if sys.byteorder != 'little':
            words.byteswap()

    gw = w // 2
    gh = h // 2
    rw = min(max_roi_w, max(16, int(gw * roi_frac)))
    rh = min(max_roi_h, max(16, int(gh * roi_frac)))
    rw = (rw // 2) * 2
    rh = (rh // 2) * 2
    if rw > gw:
        rw = (gw // 2) * 2
    if rh > gh:
        rh = (gh // 2) * 2
    gx0 = (gw - rw) // 2
    gy0 = (gh - rh) // 2

    rows = []  # type: List[List[int]]
    for gy in range(gy0, gy0 + rh):
        row_pix_start = (2 * gy) * w + (2 * gx0 + 1)
        row_pix_end = row_pix_start + (rw - 1) * 2
        w_start = row_pix_start // 6
        w_end = row_pix_end // 6
        buf = []  # type: List[int]
        ext = buf.extend
        for q in words[w_start:w_end + 1]:
            ext((
                q & 1023,
                (q >> 10) & 1023,
                (q >> 20) & 1023,
                (q >> 30) & 1023,
                (q >> 40) & 1023,
                (q >> 50) & 1023,
            ))
        off = row_pix_start - w_start * 6
        rows.append(buf[off:off + rw * 2:2])

    return rows, rw, rh


def extract_yuyv_y_center_roi(
    data: bytes,
    w: int,
    h: int,
    roi_frac: float = 0.5,
    max_roi_w: int = 600,
    max_roi_h: int = 450,
) -> Tuple[List[List[int]], int, int]:
    """Extract center ROI of 8-bit Y luma from packed YUYV 4:2:2 buffer."""
    expected = w * h * 2
    if len(data) != expected:
        raise ValueError('YUYV length %d != %d' % (len(data), expected))
    rw = min(max_roi_w, max(16, int(w * roi_frac)))
    rh = min(max_roi_h, max(16, int(h * roi_frac)))
    rw = (rw // 2) * 2
    rh = (rh // 2) * 2
    if rw > w:
        rw = (w // 2) * 2
    if rh > h:
        rh = (h // 2) * 2
    x0 = (w - rw) // 2
    y0 = (h - rh) // 2
    stride = w * 2

    rows = []  # type: List[List[int]]
    for y in range(y0, y0 + rh):
        base = y * stride + x0 * 2
        rows.append(list(data[base:base + rw * 2:2]))
    return rows, rw, rh


def _box2_sum_rows(rows: List[List[int]], bw: int, bh: int) -> List[List[int]]:
    out = []  # type: List[List[int]]
    for by in range(bh):
        r0 = rows[2 * by]
        r1 = rows[2 * by + 1]
        out.append([
            r0[x] + r0[x + 1] + r1[x] + r1[x + 1]
            for x in range(0, bw * 2, 2)
        ])
    return out


def _sobel_and_brenner_scaled16(b2_rows: List[List[int]], bw: int, bh: int) -> Tuple[float, float]:
    """Return (tenengrad, brenner) for 2x2-summed integer grid (divided by 16 for 0.25^2)."""
    ten_sum = 0
    for y in range(1, bh - 1):
        ra = b2_rows[y - 1]
        rb = b2_rows[y]
        rc = b2_rows[y + 1]
        for x in range(1, bw - 1):
            a0 = ra[x - 1]
            a1 = ra[x]
            a2 = ra[x + 1]
            b0 = rb[x - 1]
            b2 = rb[x + 1]
            c0 = rc[x - 1]
            c1 = rc[x]
            c2 = rc[x + 1]
            gx = (a2 - a0) + 2 * (b2 - b0) + (c2 - c0)
            gy = (c0 - a0) + 2 * (c1 - a1) + (c2 - a2)
            ten_sum += gx * gx + gy * gy

    n_grad = (bh - 2) * (bw - 2)
    tenengrad = float(ten_sum) / (16.0 * float(n_grad))

    bren_h = 0
    for y in range(bh):
        rb = b2_rows[y]
        for x in range(bw - 2):
            d = rb[x + 2] - rb[x]
            bren_h += d * d
    bren_v = 0
    for y in range(bh - 2):
        ra = b2_rows[y]
        rc = b2_rows[y + 2]
        for x in range(bw):
            d = rc[x] - ra[x]
            bren_v += d * d
    brenner = (
        float(bren_h) / (16.0 * float(bh * (bw - 2)))
        + float(bren_v) / (16.0 * float((bh - 2) * bw))
    )
    return tenengrad, brenner


def score_plane_roi(
    rows: List[List[int]],
    bit_depth: int = 10,
    prev_rows: Optional[List[List[int]]] = None,
) -> Dict[str, float]:
    """Compute brightness-normalized 2x2-binned Tenengrad with optional 2-frame noise subtraction."""
    rh = len(rows)
    if rh < 8:
        raise ValueError('ROI height too small: %d' % rh)
    rw = len(rows[0])
    if rw < 8:
        raise ValueError('ROI width too small: %d' % rw)

    if bit_depth == 10:
        max_val = 1023
        sat_thresh = 1020
        black_cap = 64.0
    elif bit_depth == 8:
        max_val = 255
        sat_thresh = 252
        black_cap = 16.0
    else:
        raise ValueError('unsupported bit_depth: %d' % bit_depth)

    hist = [0] * (max_val + 1)
    total = 0
    sat_cnt = 0
    bh = rh // 2
    bw = rw // 2

    for by in range(bh):
        r0 = rows[2 * by]
        r1 = rows[2 * by + 1]
        for v in r0:
            hist[v] += 1
            total += v
            if v >= sat_thresh:
                sat_cnt += 1
        for v in r1:
            hist[v] += 1
            total += v
            if v >= sat_thresh:
                sat_cnt += 1

    b2_rows = _box2_sum_rows(rows, bw, bh)

    npix = (bh * 2) * (bw * 2)
    mean_v = float(total) / float(npix)
    sat_pct = (100.0 * float(sat_cnt)) / float(npix)

    p01_target = max(1, int(0.01 * npix))
    p99_target = max(1, int(0.99 * npix))
    acc = 0
    p01 = 0
    p99 = max_val
    found_p01 = False
    for val, c in enumerate(hist):
        if c:
            acc += c
            if not found_p01 and acc >= p01_target:
                p01 = val
                found_p01 = True
            if acc >= p99_target:
                p99 = val
                break

    black_est = min(black_cap, float(p01))
    signal_mean = max(mean_v - black_est, 0.0)
    denom_sig = max(signal_mean, 1.0)

    raw_ten, raw_bren = _sobel_and_brenner_scaled16(b2_rows, bw, bh)

    noise_ten = 0.0
    noise_bren = 0.0
    ten_snr = -1.0
    has_prev = prev_rows is not None
    if prev_rows is not None:
        if len(prev_rows) != rh or len(prev_rows[0]) != rw:
            raise ValueError('prev_rows shape mismatch')
        b2_prev = _box2_sum_rows(prev_rows, bw, bh)
        diff_rows = [
            [b2_rows[y][x] - b2_prev[y][x] for x in range(bw)]
            for y in range(bh)
        ]
        dt_e, db_e = _sobel_and_brenner_scaled16(diff_rows, bw, bh)
        noise_ten = 0.5 * dt_e
        noise_bren = 0.5 * db_e
        net_ten = max(raw_ten - noise_ten, 0.0)
        net_bren = max(raw_bren - noise_bren, 0.0)
        ten_snr = net_ten / max(noise_ten, 1e-9)
    else:
        net_ten = raw_ten
        net_bren = raw_bren

    norm_net_ten = net_ten / (denom_sig * denom_sig)
    norm_net_bren = net_bren / (denom_sig * denom_sig)

    out = {
        'roi_w': float(rw),
        'roi_h': float(rh),
        'bin2_w': float(bw),
        'bin2_h': float(bh),
        'mean': round(mean_v, 3),
        'black_est': round(black_est, 2),
        'signal_mean': round(signal_mean, 3),
        'p01': float(p01),
        'p99': float(p99),
        'saturated_pct': round(sat_pct, 4),
        'raw_bin2_tenengrad': round(raw_ten, 4),
        'bin2_tenengrad': round(net_ten, 4),
        'norm_bin2_tenengrad': round(norm_net_ten, 6),
        'brenner2': round(net_bren, 4),
        'norm_brenner2': round(norm_net_bren, 6),
        'temporal_noise_subtracted': 1.0 if has_prev else 0.0,
    }
    if has_prev:
        out['noise_bin2_tenengrad'] = round(noise_ten, 4)
        out['noise_brenner2'] = round(noise_bren, 4)
        out['ten_snr'] = round(ten_snr, 3)
    return out


def score_raw10_p64_bytes(
    data: bytes,
    w: int,
    h: int,
    roi_frac: float = 0.5,
    validate_full: bool = True,
    prev_data: Optional[bytes] = None,
) -> Dict[str, float]:
    rows, _, _ = extract_p64_gr_center_roi(
        data, w, h, roi_frac=roi_frac, validate_full=validate_full
    )
    prev_rows = None
    if prev_data is not None:
        prev_rows, _, _ = extract_p64_gr_center_roi(
            prev_data, w, h, roi_frac=roi_frac, validate_full=validate_full
        )
    return score_plane_roi(rows, bit_depth=10, prev_rows=prev_rows)


def score_yuyv_bytes(
    data: bytes,
    w: int,
    h: int,
    roi_frac: float = 0.5,
    prev_data: Optional[bytes] = None,
) -> Dict[str, float]:
    rows, _, _ = extract_yuyv_y_center_roi(data, w, h, roi_frac=roi_frac)
    prev_rows = None
    if prev_data is not None:
        prev_rows, _, _ = extract_yuyv_y_center_roi(prev_data, w, h, roi_frac=roi_frac)
    return score_plane_roi(rows, bit_depth=8, prev_rows=prev_rows)


def evaluate_focus_samples(
    samples: List[Dict[str, object]],
    bit_depth: int = 10,
    min_signal: Optional[float] = None,
    max_saturated_pct: float = 15.0,
    min_norm_score: Optional[float] = None,
    min_snr: float = 1.5,
    min_norm_ratio: float = 1.35,
    min_raw_ratio: float = 1.20,
    max_metric_disagreement: int = 192,
    neighbor_max_dist: int = 128,
    neighbor_min_prominence_frac: float = 0.12,
    recheck_best: Optional[Dict[str, object]] = None,
    recheck_far: Optional[Dict[str, object]] = None,
    max_recheck_rel_diff: float = 0.35,
) -> Dict[str, object]:
    """Evaluate autofocus search samples with noise-floor, peak-shape, and recheck gates."""
    if len(samples) < 3:
        return {
            'ok': False,
            'reason': 'INSUFFICIENT_SAMPLES',
            'reasons': ['INSUFFICIENT_SAMPLES:got=%d' % len(samples)],
            'best_position': None,
        }

    if min_signal is None:
        min_signal = 12.0 if bit_depth == 10 else 10.0
    if min_norm_score is None:
        min_norm_score = 0.004 if bit_depth == 10 else 0.003

    best_norm = max(samples, key=lambda s: float(s['metrics']['norm_bin2_tenengrad']))
    worst_norm = min(samples, key=lambda s: float(s['metrics']['norm_bin2_tenengrad']))
    best_raw = max(samples, key=lambda s: float(s['metrics']['bin2_tenengrad']))
    worst_raw = min(samples, key=lambda s: float(s['metrics']['bin2_tenengrad']))
    best_bren = max(samples, key=lambda s: float(s['metrics']['norm_brenner2']))

    best_pos = int(best_norm['position'])
    best_m = best_norm['metrics']
    worst_m = worst_norm['metrics']
    best_score = float(best_m['norm_bin2_tenengrad'])
    worst_score = float(worst_m['norm_bin2_tenengrad'])

    norm_ratio = best_score / max(worst_score, 1e-12)
    raw_ratio = float(best_raw['metrics']['bin2_tenengrad']) / max(float(worst_raw['metrics']['bin2_tenengrad']), 1e-12)
    min_sig_obs = min(float(s['metrics']['signal_mean']) for s in samples)
    max_sig_obs = max(float(s['metrics']['signal_mean']) for s in samples)
    sig_drift_pct = ((max_sig_obs - min_sig_obs) / max(min_sig_obs, 1.0)) * 100.0
    best_sig = float(best_m['signal_mean'])
    best_sat = float(best_m['saturated_pct'])
    bren_gap = abs(best_pos - int(best_bren['position']))
    raw_gap = abs(best_pos - int(best_raw['position']))
    has_snr = 'ten_snr' in best_m
    best_snr = float(best_m['ten_snr']) if has_snr else None

    reasons = []  # type: List[str]
    if best_sig < min_signal:
        reasons.append('TOO_DARK:best_signal_mean=%.2f_lt_%.1f' % (best_sig, min_signal))
    if best_sat >= max_saturated_pct:
        reasons.append('OVEREXPOSED:best_saturated_pct=%.2f_ge_%.1f' % (best_sat, max_saturated_pct))
    if has_snr and best_snr is not None and best_snr < min_snr:
        reasons.append('LOW_TEXTURE_SNR:peak_ten_snr=%.2f_lt_%.2f' % (best_snr, min_snr))
    if best_score < min_norm_score:
        reasons.append('LOW_TEXTURE:peak_norm_bin2_tenengrad=%.6f_lt_%.6f' % (best_score, min_norm_score))
    if norm_ratio < min_norm_ratio:
        reasons.append('LOW_TEXTURE_OR_NO_FOCUS_PEAK:norm_ratio=%.3fx_lt_%.2fx' % (norm_ratio, min_norm_ratio))
    if raw_ratio < min_raw_ratio:
        reasons.append('NO_RAW_SHARPNESS_GAIN:raw_ratio=%.3fx_lt_%.2fx' % (raw_ratio, min_raw_ratio))
    if raw_gap > max_metric_disagreement:
        reasons.append(
            'ILLUMINATION_ARTIFACT:norm_peak=%d_raw_peak=%d_gap=%d_gt_%d'
            % (best_pos, int(best_raw['position']), raw_gap, max_metric_disagreement)
        )
    if bren_gap > max_metric_disagreement:
        reasons.append(
            'METRIC_DISAGREEMENT:ten_peak=%d_brenner_peak=%d_gap=%d_gt_%d'
            % (best_pos, int(best_bren['position']), bren_gap, max_metric_disagreement)
        )

    # Neighbor consistency check (peak shape: real optical PSF lifts immediate neighbors above trough)
    left_cands = [s for s in samples if 0 < (best_pos - int(s['position'])) <= neighbor_max_dist]
    right_cands = [s for s in samples if 0 < (int(s['position']) - best_pos) <= neighbor_max_dist]
    left_nb = max(left_cands, key=lambda s: int(s['position'])) if left_cands else None
    right_nb = min(right_cands, key=lambda s: int(s['position'])) if right_cands else None
    elev_thresh = worst_score + neighbor_min_prominence_frac * max(best_score - worst_score, 0.0)
    if left_nb is not None and right_nb is not None:
        l_sc = float(left_nb['metrics']['norm_bin2_tenengrad'])
        r_sc = float(right_nb['metrics']['norm_bin2_tenengrad'])
        # Both immediate neighbors must rise above trough (rejects single-position spike)
        if l_sc < elev_thresh or r_sc < elev_thresh:
            reasons.append(
                'ISOLATED_SPIKE_NO_NEIGHBOR_SUPPORT:best=%d_left(%d)=%.6f_right(%d)=%.6f_thresh=%.6f'
                % (best_pos, int(left_nb['position']), l_sc, int(right_nb['position']), r_sc, elev_thresh)
            )
    elif left_nb is not None:
        l_sc = float(left_nb['metrics']['norm_bin2_tenengrad'])
        if l_sc < elev_thresh:
            reasons.append(
                'ISOLATED_SPIKE_NO_NEIGHBOR_SUPPORT:best=%d_left(%d)=%.6f_thresh=%.6f'
                % (best_pos, int(left_nb['position']), l_sc, elev_thresh)
            )
    elif right_nb is not None:
        r_sc = float(right_nb['metrics']['norm_bin2_tenengrad'])
        if r_sc < elev_thresh:
            reasons.append(
                'ISOLATED_SPIKE_NO_NEIGHBOR_SUPPORT:best=%d_right(%d)=%.6f_thresh=%.6f'
                % (best_pos, int(right_nb['position']), r_sc, elev_thresh)
            )

    # Confirmation re-measurement gate (kills transient moving object at peak)
    recheck_summary = None
    if recheck_best is not None and recheck_far is not None:
        rb_m = recheck_best['metrics']
        rf_m = recheck_far['metrics']
        rb_score = float(rb_m['norm_bin2_tenengrad'])
        rf_score = float(rf_m['norm_bin2_tenengrad'])
        rb_raw = float(rb_m['bin2_tenengrad'])
        rf_raw = float(rf_m['bin2_tenengrad'])
        rel_diff = abs(rb_score - best_score) / max(best_score, rb_score, 1e-12)
        recheck_norm_ratio = rb_score / max(rf_score, 1e-12)
        recheck_raw_ratio = rb_raw / max(rf_raw, 1e-12)
        rb_snr = float(rb_m['ten_snr']) if 'ten_snr' in rb_m else None
        initial_far = next((s for s in samples if int(s['position']) == int(recheck_far['position'])), None)
        far_initial_score = float(initial_far['metrics']['norm_bin2_tenengrad']) if initial_far else None
        far_allowed_diff = max(min_norm_score, max_recheck_rel_diff * max(rf_score, far_initial_score or 0.0))
        if int(recheck_best['position']) != best_pos or initial_far is None:
            reasons.append('RECHECK_POSITION_MISMATCH')
        elif abs(rf_score - far_initial_score) > far_allowed_diff:
            reasons.append('RECHECK_FAR_UNSTABLE_OR_SCENE_CHANGED')
        if float(rb_m['signal_mean']) < min_signal or float(rb_m['saturated_pct']) >= max_saturated_pct:
            reasons.append('RECHECK_EXPOSURE_INVALID')

        recheck_summary = {
            'best_position': int(recheck_best['position']),
            'far_position': int(recheck_far['position']),
            'initial_best_score': best_score,
            'recheck_best_score': rb_score,
            'recheck_far_score': rf_score,
            'best_rel_diff': round(rel_diff, 4),
            'recheck_norm_ratio': round(recheck_norm_ratio, 3),
            'recheck_raw_ratio': round(recheck_raw_ratio, 3),
            'recheck_best_snr': rb_snr,
            'initial_far_score': far_initial_score,
        }
        if rel_diff > max_recheck_rel_diff:
            reasons.append(
                'RECHECK_UNSTABLE_OR_TRANSIENT:init=%.6f_recheck=%.6f_diff=%.1f%%'
                % (best_score, rb_score, rel_diff * 100.0)
            )
        if rb_score < min_norm_score:
            reasons.append('RECHECK_LOW_TEXTURE:recheck=%.6f_lt_%.6f' % (rb_score, min_norm_score))
        if rb_snr is not None and rb_snr < min_snr:
            reasons.append('RECHECK_LOW_SNR:recheck_snr=%.2f_lt_%.2f' % (rb_snr, min_snr))
        if recheck_norm_ratio < min_norm_ratio or recheck_raw_ratio < min_raw_ratio:
            reasons.append(
                'RECHECK_CONTRAST_LOST:norm=%.3fx_raw=%.3fx'
                % (recheck_norm_ratio, recheck_raw_ratio)
            )

    ok = len(reasons) == 0
    return {
        'ok': ok,
        'reason': 'OK' if ok else reasons[0].split(':', 1)[0],
        'reasons': reasons,
        'best_position': best_pos if ok else None,
        'candidate_position': best_pos,
        'worst_position': int(worst_norm['position']),
        'raw_peak_position': int(best_raw['position']),
        'brenner_peak_position': int(best_bren['position']),
        'norm_ratio': round(norm_ratio, 3),
        'raw_ratio': round(raw_ratio, 3),
        'best_norm_score': best_score,
        'worst_norm_score': worst_score,
        'best_snr': best_snr,
        'best_signal_mean': round(best_sig, 3),
        'min_signal_mean': round(min_sig_obs, 3),
        'signal_drift_pct': round(sig_drift_pct, 2),
        'best_saturated_pct': round(best_sat, 4),
        'recheck': recheck_summary,
    }

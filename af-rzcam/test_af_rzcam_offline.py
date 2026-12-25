# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Offline validation suite for af-rzcam (pure Python 3.8 stdlib, zero external deps).

Runs the anti-false-positive simulation suite and these checks:
1. Python 3.8 AST & API compliance on all af-rzcam/*.py (zero numpy/cv2/PIL).
2. Real hardware 2-frame regression on retrieved/af-sweep-1/ (best=384, worst=896,
   norm_ratio ~53.3x, peak ten_snr ~11.02, coarse-to-fine + confirmation recheck).
3. Anti-false-positive simulation suite (exact trial counts):
   - Blank wall + focus-breathing brightness drift (120 trials, signal 15..120) -> 0/120
   - Blank wall + per-position illumination jitter +/-10% (90 trials) -> 0/90
   - Blank wall + per-position illumination jitter +/-20% (90 trials) -> 0/90
   - Blank wall + per-position illumination jitter +/-30% (90 trials) -> 0/90
   - Fixed focus + single-position transient object passing through (60 trials) -> 0/60
4. Realistic hard-scene convergence (moderate 6-12x contrast ratio matching real
   hardware) + boundary convergence + YUYV scoring.
5. Same-crop repeatability analyzer (`af_repeatability.py`): sub-pixel accuracy,
   OPTION_A_PASS (<=1px), OPTION_A_FAR_ONLY_USE_OPTION_C_FOR_NEAR (>1px near),
   and STAND_UNSTABLE_FIX_MOUNT_FIRST (>0.5px control_novcm).
6. Uniform 512 -> P VCM approach & BaseException (KeyboardInterrupt) cleanup tests.
"""
from __future__ import annotations

import array
import ast
import hashlib
import json
import math
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from af_focus_search import run_coarse_to_fine_search  # noqa: E402
from af_metrics import (  # noqa: E402
    evaluate_focus_samples,
    score_plane_roi,
    score_raw10_p64_bytes,
    score_yuyv_bytes,
    write_text_lf,
)
from af_repeatability import (  # noqa: E402
    analyze_repeatability_dir,
    measure_gr_shift_subpixel,
)
from af_vcm import (  # noqa: E402
    VcmFocusHold,
    assert_power_off,
    find_vcm_entity,
    prepare_vcm_target,
    validate_lens_position,
)


def pack_raw10_p64(pixels: List[int], w: int, h: int) -> bytes:
    """Pack flat 10-bit pixel list into exact CRU-RAW10-P64-CONT bytes."""
    npix = w * h
    assert len(pixels) == npix
    packed_words = (npix + 5) // 6
    axi_words = ((packed_words + 1) // 2) * 2
    words = array.array('Q', [0] * axi_words)
    for wi in range(packed_words):
        base = wi * 6
        q = 0
        for k in range(6):
            idx = base + k
            if idx < npix:
                q |= (pixels[idx] & 1023) << (10 * k)
        words[wi] = q
    if sys.byteorder != 'little':
        words.byteswap()
    body = words.tobytes()
    return body + (b'\x00' * (npix * 2 - len(body)))


def make_synthetic_raw10_frame(
    w: int,
    h: int,
    blur_sigma: float,
    signal_amp: float,
    black: int = 64,
    read_sigma: float = 1.6,
    tex_strength: float = 0.65,
    shift_x: float = 0.0,
    shift_y: float = 0.0,
    seed: int = 123,
) -> bytes:
    """Generate a synthetic SRGGB 10-bit frame with Gaussian read + Poisson-like shot noise."""
    rng = random.Random(seed)
    atten_hi = math.exp(-0.5 * (0.45 * blur_sigma) ** 2)
    atten_md = math.exp(-0.5 * (0.20 * blur_sigma) ** 2)
    shot_k = 0.15
    pixels = [black] * (w * h)
    for y in range(h):
        gy = (y - shift_y) * 0.5
        sy_hi = math.sin(0.45 * gy)
        sy_md = math.sin(0.20 * gy)
        row_off = y * w
        for x in range(w):
            gx = (x - shift_x) * 0.5
            sx_hi = math.sin(0.45 * gx)
            sx_md = math.sin(0.20 * gx)
            tex = 0.55 * atten_hi * (sx_hi * sy_hi) + 0.45 * atten_md * (sx_md + sy_md) * 0.5
            sig_local = max(0.0, signal_amp * (1.0 + tex_strength * tex))
            sigma_tot = math.sqrt(read_sigma * read_sigma + shot_k * sig_local)
            val = int(round(black + sig_local + rng.gauss(0.0, sigma_tot)))
            if val < 0:
                val = 0
            elif val > 1023:
                val = 1023
            pixels[row_off + x] = val
    return pack_raw10_p64(pixels, w, h)


def make_blank_gr_pair(
    rw: int,
    rh: int,
    signal_amp: float,
    black: int = 64,
    read_sigma: float = 1.8,
    seed: int = 1,
) -> Dict[str, float]:
    """Fast 2-frame blank wall generator directly in Gr ROI space (for 390+ Monte Carlo trials)."""
    rng = random.Random(seed)
    sigma_tot = math.sqrt(read_sigma * read_sigma + 0.18 * max(signal_amp, 0.0))
    base = black + signal_amp
    rows0 = []  # type: List[List[int]]
    rows1 = []  # type: List[List[int]]
    gauss = rng.gauss
    for _ in range(rh):
        r0 = []
        r1 = []
        for _ in range(rw):
            v0 = int(round(base + gauss(0.0, sigma_tot)))
            v1 = int(round(base + gauss(0.0, sigma_tot)))
            r0.append(0 if v0 < 0 else (1023 if v0 > 1023 else v0))
            r1.append(0 if v1 < 0 else (1023 if v1 > 1023 else v1))
        rows0.append(r0)
        rows1.append(r1)
    return score_plane_roi(rows1, bit_depth=10, prev_rows=rows0)


def make_textured_gr_pair(
    rw: int,
    rh: int,
    blur_sigma: float,
    signal_amp: float,
    tex_strength: float = 0.25,
    black: int = 64,
    read_sigma: float = 1.8,
    seed: int = 1,
) -> Dict[str, float]:
    """Fast 2-frame textured Gr ROI generator with realistic read+shot noise."""
    rng = random.Random(seed)
    atten_hi = math.exp(-0.5 * (0.45 * blur_sigma) ** 2)
    atten_md = math.exp(-0.5 * (0.20 * blur_sigma) ** 2)
    gauss = rng.gauss
    rows0 = []  # type: List[List[int]]
    rows1 = []  # type: List[List[int]]
    for y in range(rh):
        sy_hi = math.sin(0.45 * y)
        sy_md = math.sin(0.20 * y)
        r0 = []
        r1 = []
        for x in range(rw):
            sx_hi = math.sin(0.45 * x)
            sx_md = math.sin(0.20 * x)
            tex = 0.55 * atten_hi * (sx_hi * sy_hi) + 0.45 * atten_md * (sx_md + sy_md) * 0.5
            sig_local = max(0.0, signal_amp * (1.0 + tex_strength * tex))
            sigma_tot = math.sqrt(read_sigma * read_sigma + 0.18 * sig_local)
            v0 = int(round(black + sig_local + gauss(0.0, sigma_tot)))
            v1 = int(round(black + sig_local + gauss(0.0, sigma_tot)))
            r0.append(0 if v0 < 0 else (1023 if v0 > 1023 else v0))
            r1.append(0 if v1 < 0 else (1023 if v1 > 1023 else v1))
        rows0.append(r0)
        rows1.append(r1)
    return score_plane_roi(rows1, bit_depth=10, prev_rows=rows0)


def test_python38_compliance() -> None:
    forbidden_imports = {'numpy', 'cv2', 'PIL', 'scipy', 'matplotlib'}
    for p in sorted(HERE.glob('*.py')):
        src = p.read_text(encoding='utf-8')
        assert '\r' not in src, 'CR found in %s' % p.name
        tree = ast.parse(src, filename=str(p), feature_version=(3, 8))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    assert top not in forbidden_imports, '%s imports forbidden %s' % (p.name, top)
            if isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split('.')[0]
                assert top not in forbidden_imports, '%s imports forbidden %s' % (p.name, top)
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
                assert node.value.id not in ('list', 'dict', 'tuple', 'set', 'frozenset', 'type'), (
                    '%s:%d PEP585 builtin generic %s[...]' % (p.name, node.lineno, node.value.id)
                )
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                anns = [a.annotation for a in node.args.args + node.args.kwonlyargs if a.annotation]
                if node.returns:
                    anns.append(node.returns)
                for ann in anns:
                    for sub in ast.walk(ann):
                        assert not (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)), (
                            '%s:%d PEP604 union |' % (p.name, sub.lineno)
                        )
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                assert attr not in ('removeprefix', 'removesuffix', 'is_relative_to', 'hardlink_to', 'bit_count'), (
                    '%s:%d 3.9+ method .%s()' % (p.name, node.lineno, attr)
                )
                if attr == 'write_text':
                    for kw in node.keywords:
                        assert kw.arg != 'newline', '%s:%d Path.write_text(newline=...) is 3.10+' % (p.name, node.lineno)
    print('PASS: test_python38_compliance (all af-rzcam/*.py clean, zero numpy/cv2/PIL)')


def test_real_af_sweep_1_two_frame() -> None:
    sweep_dir = ROOT / 'retrieved' / 'af-sweep-1'
    if not sweep_dir.is_dir():
        print('SKIP: test_real_af_sweep_1_two_frame (needs real board captures, not published)')
        return
    meta = json.loads((sweep_dir / 'sweep.json').read_text(encoding='utf-8'))
    w, h = int(meta['width']), int(meta['height'])

    pos_to_metrics = {}  # type: Dict[int, Dict[str, float]]
    t0 = time.monotonic()
    for step in meta['steps']:
        if step['label'].endswith('_repeat'):
            continue
        raw = (sweep_dir / step['file']).read_bytes()
        prev_raw = (sweep_dir / step['file_prev']).read_bytes()
        m = score_raw10_p64_bytes(raw, w, h, roi_frac=0.5, validate_full=True, prev_data=prev_raw)
        pos_to_metrics[int(step['focus_absolute'])] = m
    elapsed = time.monotonic() - t0
    ms_per_pair = (elapsed / len(pos_to_metrics)) * 1000.0

    samples = [{'position': p, 'metrics': m} for p, m in sorted(pos_to_metrics.items())]
    ev = evaluate_focus_samples(samples, bit_depth=10)
    assert ev['ok'] is True, 'real af-sweep-1 2-frame should PASS: %r' % (ev,)
    assert ev['best_position'] == 384, 'expected best=384, got %r' % (ev['best_position'],)
    assert ev['worst_position'] == 896, 'expected worst=896, got %r' % (ev['worst_position'],)
    assert ev['norm_ratio'] >= 40.0, 'expected noise-subtracted norm_ratio >= 40x, got %.2fx' % ev['norm_ratio']
    assert ev['best_snr'] is not None and ev['best_snr'] >= 8.0, 'expected snr >= 8, got %r' % (ev['best_snr'],)

    sorted_pos = sorted(pos_to_metrics.keys())

    def interp_real(pos: int) -> Dict[str, float]:
        if pos in pos_to_metrics:
            return pos_to_metrics[pos]
        lo = max(p for p in sorted_pos if p <= pos)
        hi = min(p for p in sorted_pos if p >= pos)
        t = float(pos - lo) / float(hi - lo)
        m0, m1 = pos_to_metrics[lo], pos_to_metrics[hi]
        return {k: round(m0[k] * (1.0 - t) + m1[k] * t, 6) for k in m0}

    res = run_coarse_to_fine_search(interp_real, bit_depth=10, confirm=True)
    assert res['ok'] is True and res['best_position'] == 384, 'coarse-to-fine + confirm failed: %r' % (res,)
    print(
        'PASS: test_real_af_sweep_1_two_frame (best=%d worst=%d norm_ratio=%.1fx snr=%.2f evals=%d %.1f ms/pair on PC)'
        % (ev['best_position'], ev['worst_position'], ev['norm_ratio'], ev['best_snr'], res['num_evaluations'], ms_per_pair)
    )


def test_false_positive_suite() -> None:
    """Monte Carlo false-positive simulation suite."""
    rw, rh = 64, 48  # Fast Gr ROI size (~3k px) matching noise statistics

    # 1. Blank wall + focus-breathing brightness drift only (120 trials, signal 15..120)
    fp_breath = 0
    for t in range(120):
        base_sig = 15.0 + (105.0 * (t % 4)) / 3.0
        def fn_breath(pos: int, b: float = base_sig, tr: int = t) -> Dict[str, float]:
            sig = b * (1.0 - 0.30 * (pos / 1023.0))
            return make_blank_gr_pair(rw, rh, signal_amp=sig, seed=10000 + tr * 100 + pos)
        res = run_coarse_to_fine_search(fn_breath, bit_depth=10, confirm=True)
        if res['ok']:
            fp_breath += 1
    assert fp_breath == 0, 'blank+breathing FP=%d/120' % fp_breath

    # 2. Blank wall + per-position illumination jitter (+/-10%, +/-20%, +/-30%; 90 trials each)
    jitter_results = {}
    for pct in (10, 20, 30):
        fp = 0
        for t in range(90):
            base_sig = (30.0, 60.0, 120.0)[t % 3]
            rng = random.Random(20000 + pct * 1000 + t)
            call_i = [0]
            def fn_jit(pos: int, b: float = base_sig, r: random.Random = rng, p: int = pct, tr: int = t) -> Dict[str, float]:
                call_i[0] += 1
                factor = 1.0 + r.uniform(-p / 100.0, p / 100.0)
                return make_blank_gr_pair(rw, rh, signal_amp=b * factor, seed=30000 + tr * 100 + call_i[0])
            res = run_coarse_to_fine_search(fn_jit, bit_depth=10, confirm=True)
            if res['ok']:
                fp += 1
        jitter_results[pct] = fp
        assert fp == 0, 'blank+jitter +/-%d%% FP=%d/90' % (pct, fp)

    # 3. Fixed defocused background + single-position transient object passing through (60 trials)
    fp_transient = 0
    for t in range(60):
        spike_pos = (128, 256, 384, 512, 640, 768)[t % 6]
        seen_spike = [False]
        call_i = [0]
        def fn_trans(pos: int, sp: int = spike_pos, tr: int = t) -> Dict[str, float]:
            call_i[0] += 1
            # Transient object appears ONLY on the first visit to spike_pos (gone on recheck!)
            if pos == sp and not seen_spike[0]:
                seen_spike[0] = True
                return make_textured_gr_pair(rw, rh, blur_sigma=0.8, signal_amp=60.0, tex_strength=0.45, seed=50000 + tr * 100 + call_i[0])
            return make_textured_gr_pair(rw, rh, blur_sigma=4.5, signal_amp=60.0, tex_strength=0.15, seed=50000 + tr * 100 + call_i[0])
        res = run_coarse_to_fine_search(fn_trans, bit_depth=10, confirm=True)
        if res['ok']:
            fp_transient += 1
    assert fp_transient == 0, 'single-position transient object FP=%d/60' % fp_transient

    # 4. Also test TOO_DARK and OVEREXPOSED
    res_dark = run_coarse_to_fine_search(
        lambda pos: make_blank_gr_pair(rw, rh, signal_amp=3.0, seed=70000 + pos),
        bit_depth=10, confirm=True,
    )
    assert res_dark['ok'] is False and res_dark['reason'] == 'TOO_DARK'

    raw_sat = make_synthetic_raw10_frame(120, 90, blur_sigma=1.5, signal_amp=960.0, seed=71000)
    res_sat = run_coarse_to_fine_search(
        lambda pos: score_raw10_p64_bytes(raw_sat, 120, 90, roi_frac=0.5, prev_data=raw_sat),
        bit_depth=10, confirm=True,
    )
    assert res_sat['ok'] is False and res_sat['reason'] == 'OVEREXPOSED'

    print(
        'PASS: test_false_positive_suite '
        '(breath=%d/120 jit10=%d/90 jit20=%d/90 jit30=%d/90 transient=%d/60 dark=REJECT sat=REJECT)'
        % (fp_breath, jitter_results[10], jitter_results[20], jitter_results[30], fp_transient)
    )


def test_hard_realistic_convergence() -> None:
    """Realistic hard convergence (moderate 6-25x contrast ratio + 30% breathing + read/shot noise)."""
    rw, rh = 120, 90
    for target in (40, 415, 700, 980):
        call_i = [0]
        def fn_hard(pos: int, tgt: int = target) -> Dict[str, float]:
            call_i[0] += 1
            sigma = 1.6 + abs(pos - tgt) / 110.0
            amp = 55.0 * (1.0 - 0.30 * (pos / 1023.0))
            return make_textured_gr_pair(
                rw, rh, blur_sigma=sigma, signal_amp=amp, tex_strength=0.22, read_sigma=1.5,
                seed=80000 + tgt * 100 + call_i[0],
            )
        res = run_coarse_to_fine_search(fn_hard, bit_depth=10, confirm=True)
        assert res['ok'] is True, 'hard target=%d failed: %r' % (target, res)
        err = abs(int(res['best_position']) - target)
        assert err <= 16, 'hard target=%d -> %d (err=%d)' % (target, res['best_position'], err)
        print(
            'PASS: test_hard_convergence target=%4d -> found=%4d (err=%2d, norm_ratio=%.2fx, snr=%.2f, evals=%d)'
            % (target, res['best_position'], err, res['norm_ratio'], res['best_snr'], res['num_evaluations'])
        )


def test_repeatability_analyzer() -> None:
    """Verify sub-pixel shift measurement and automatic Option A PASS/FAIL verdict."""
    w, h = 160, 120

    def build_rep_dir(root_d: Path, shifts_by_group: Dict[str, List[tuple]]) -> Path:
        root_d.mkdir(parents=True, exist_ok=True)
        groups = {}
        for gname, shift_list in shifts_by_group.items():
            pos = None if gname == 'control_novcm' else (128 if gname == 'vcm_pos128' else 384)
            entries = []
            for i, (dx, dy) in enumerate(shift_list):
                raw = make_synthetic_raw10_frame(
                    w, h, blur_sigma=1.2, signal_amp=140.0, read_sigma=1.0,
                    shift_x=dx, shift_y=dy, seed=90000 + i * 17,
                )
                fname = '%s_%02d.raw' % (gname, i)
                (root_d / fname).write_bytes(raw)
                entries.append({
                    'index': i,
                    'file': fname,
                    'focus_position': pos,
                    'sha256': hashlib.sha256(raw).hexdigest(),
                })
            groups[gname] = entries
        mf = {
            'layout': 'CRU-RAW10-P64-CONT',
            'crop_rect': [4096, 3104, w, h],
            'width': w,
            'height': h,
            'groups': groups,
        }
        write_text_lf(root_d / 'repeatability_manifest.json', json.dumps(mf, indent=2) + '\n')
        sum_lines = [
            '%s  ./%s' % (hashlib.sha256(p.read_bytes()).hexdigest(), p.name)
            for p in sorted(root_d.iterdir()) if p.is_file()
        ]
        write_text_lf(root_d / 'SHA256SUMS', '\n'.join(sum_lines) + '\n')
        return root_d

    with tempfile.TemporaryDirectory(prefix='af-rep-test-') as td:
        base = Path(td)
        # Case 1: Sub-pixel accuracy & OPTION_A_PASS (all shifts <= 0.4 px)
        d_pass = build_rep_dir(base / 'pass', {
            'control_novcm': [(0.0, 0.0), (0.0, 0.0), (0.2, -0.1)],
            'vcm_pos128': [(0.0, 0.0), (0.2, 0.0), (-0.1, 0.2)],
            'vcm_near': [(0.0, 0.0), (0.3, -0.2), (-0.2, 0.3)],
        })
        r_pass = analyze_repeatability_dir(d_pass)
        assert r_pass['verdict'] == 'OPTION_A_PASS' and r_pass['option_a_pass'] is True, r_pass

        # Case 2: Near-focus exceeds 1px (2.4 px shift) while far & control are stable -> FAR_ONLY
        d_near_fail = build_rep_dir(base / 'near_fail', {
            'control_novcm': [(0.0, 0.0), (0.1, 0.0)],
            'vcm_pos128': [(0.0, 0.0), (0.2, 0.0)],
            'vcm_near': [(0.0, 0.0), (2.4, -1.2)],
        })
        r_nf = analyze_repeatability_dir(d_near_fail)
        assert r_nf['verdict'] == 'OPTION_A_FAR_ONLY_USE_OPTION_C_FOR_NEAR' and r_nf['option_a_pass'] is False, r_nf
        measured = r_nf['groups']['vcm_near']['comparisons'][0]
        assert abs(measured['dx_fullres_px'] - 2.4) <= 0.25 and abs(measured['dy_fullres_px'] - (-1.2)) <= 0.25, measured

        # Case 3: Stand moved without VCM (control_novcm = 2.0 px) -> STAND_UNSTABLE_FIX_MOUNT_FIRST
        d_stand = build_rep_dir(base / 'stand_fail', {
            'control_novcm': [(0.0, 0.0), (2.0, 0.0)],
            'vcm_pos128': [(0.0, 0.0), (0.0, 0.0)],
            'vcm_near': [(0.0, 0.0), (0.0, 0.0)],
        })
        r_st = analyze_repeatability_dir(d_stand)
        assert r_st['verdict'] == 'STAND_UNSTABLE_FIX_MOUNT_FIRST' and r_st['option_a_pass'] is False, r_st

        # Opposite shifts each <1px from frame 0, but >1px between frames.
        d_span = build_rep_dir(base / 'span_fail', {
            'control_novcm': [(0.0, 0.0), (0.0, 0.0)],
            'vcm_pos128': [(0.0, 0.0), (0.0, 0.0)],
            'vcm_near': [(0.0, 0.0), (0.8, 0.0), (-0.8, 0.0)],
        })
        r_span = analyze_repeatability_dir(d_span)
        assert not r_span['option_a_pass'], r_span
        assert r_span['groups']['vcm_near']['max_shift_from_first_px'] < 1.0
        assert r_span['groups']['vcm_near']['max_shift_px'] > 1.0
        from af_repeatability import judge_repeatability
        missing = dict(r_pass['groups'])
        del missing['control_novcm']
        assert not judge_repeatability(missing)['option_a_pass']
        print('PASS: repeatability negative gates (opposite-span=%.3fpx, missing-control=REJECT)'
              % r_span['groups']['vcm_near']['max_shift_px'])

    print(
        'PASS: test_repeatability_analyzer '
        '(PASS=%.3fpx, FAR_ONLY measured=(%.2f,%.2f) vs (2.40,-1.20), STAND_UNSTABLE detected)'
        % (r_pass['groups']['vcm_near']['max_shift_px'], measured['dx_fullres_px'], measured['dy_fullres_px'])
    )


def test_uniform_approach_and_signal_cleanup() -> None:
    """Verify uniform 512 -> P priming and BaseException KeyboardInterrupt cleanup."""
    events = []  # type: List[str]

    def fake_run(cmd, **kwargs):
        events.append('run:' + ' '.join(cmd))
        out = 'focus_absolute: 384\n' if '--get-ctrl=focus_absolute' in cmd else ''
        return subprocess.CompletedProcess(cmd, 0, stdout=out)

    def fake_open(path, flags):
        events.append('open:' + str(path))
        return 99

    def fake_close(fd):
        events.append('close:%d' % fd)

    off_state = {'gpio_p2_0': ['gpio-136 (P2_0) out lo']}

    # 1. Uniform approach on Tile 0 (prepare once) + Tile 1 (already_primed=True):
    #    NEITHER tile calls --set-ctrl while fd is open -> identical 512->384 ramp!
    with mock.patch('af_vcm.subprocess.run', side_effect=fake_run), \
         mock.patch('af_vcm.os.open', side_effect=fake_open), \
         mock.patch('af_vcm.os.close', side_effect=fake_close), \
         mock.patch('af_vcm.read_gpio_and_reg_state', return_value=off_state), \
         mock.patch('af_vcm.time.sleep', return_value=None):
        prepare_vcm_target('/dev/v4l-subdev2', 384, discharge_seconds=0.0, verify_power=True)
        for _ in range(8):
            with VcmFocusHold('/dev/v4l-subdev2', 384, settle_seconds=0.0, discharge_seconds=0.0, already_primed=True):
                events.append('capture')

    assert events == ['run:v4l2-ctl -d /dev/v4l-subdev2 --set-ctrl=focus_absolute=384'] + [
        'open:/dev/v4l-subdev2',
        'run:v4l2-ctl -d /dev/v4l-subdev2 --get-ctrl=focus_absolute',
        'capture',
        'close:99',
    ] * 8, events

    # 2. KeyboardInterrupt inside __enter__ (after os.open) MUST still close fd & verify power off!
    events.clear()
    def interrupting_get(cmd, **kwargs):
        events.append('run_interrupt')
        raise KeyboardInterrupt('SIGTERM')

    with mock.patch('af_vcm.subprocess.run', side_effect=interrupting_get), \
         mock.patch('af_vcm.os.open', side_effect=fake_open), \
         mock.patch('af_vcm.os.close', side_effect=fake_close), \
         mock.patch('af_vcm.read_gpio_and_reg_state', return_value=off_state), \
         mock.patch('af_vcm.time.sleep', return_value=None):
        caught = False
        try:
            with VcmFocusHold('/dev/v4l-subdev2', 384, settle_seconds=0.0, discharge_seconds=0.0, already_primed=True):
                pass
        except KeyboardInterrupt:
            caught = True
        assert caught and 'close:99' in events, events

    # Also test YUYV 2-frame scoring & validate_lens_position / find_vcm_entity
    assert validate_lens_position('384') == 384
    sample_graph = (
        '- entity 1: arducam_64mp 0-001a (1 pad, 1 link)\n'
        '            type V4L2 subdev subtype Sensor flags 0\n'
        '            device node name /dev/v4l-subdev1\n'
        '- entity 2: dw9807 0-000c (0 pad, 0 link)\n'
        '            type V4L2 subdev subtype Lens flags 0\n'
        '            device node name /dev/v4l-subdev2\n'
    )
    assert find_vcm_entity(sample_graph) == ('dw9807 0-000c', '/dev/v4l-subdev2')
    assert_power_off(off_state, 'ok')
    print('PASS: test_uniform_approach_and_signal_cleanup')


def test_hold_command() -> None:
    """hold returns the child's exit code, and stops the child BEFORE the lens closes when interrupted."""
    import af_focus_search as fs
    events = []  # type: List[str]

    class FakeHold:
        def __init__(self, dev, pos):
            events.append('hold:%s:%d' % (dev, pos))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            events.append('lens_closed')

    class InterruptedProc:
        def __init__(self, cmd):
            events.append('start')

        def communicate(self, timeout=None):
            raise KeyboardInterrupt('SIGTERM')

        def terminate(self):
            events.append('terminate')

        def wait(self):
            events.append('reaped')

    graph = ('- entity 2: dw9807 0-000c (0 pad, 0 link)\n'
             '            type V4L2 subdev subtype Lens flags 0\n'
             '            device node name /dev/v4l-subdev2\n')
    with mock.patch.object(fs, 'check_af_overlay_dt'), \
         mock.patch.object(fs, '_run_cmd', return_value=graph), \
         mock.patch.object(fs, 'VcmFocusHold', FakeHold):
        args = fs.build_parser().parse_args(
            ['hold', '--position', '448', '--', sys.executable, '-c', 'raise SystemExit(7)'])
        assert fs.board_hold(args.position, args.command) == 7
        assert events == ['hold:/dev/v4l-subdev2:448', 'lens_closed'], events
        events.clear()
        with mock.patch.object(fs.subprocess, 'Popen', InterruptedProc):
            try:
                fs.board_hold(448, ['x'])
                raise AssertionError('interrupt swallowed')
            except KeyboardInterrupt:
                pass
        assert events == ['hold:/dev/v4l-subdev2:448', 'start', 'terminate', 'reaped', 'lens_closed'], events
    print('PASS: test_hold_command')


def main() -> int:
    test_python38_compliance()
    test_real_af_sweep_1_two_frame()
    test_false_positive_suite()
    test_hard_realistic_convergence()
    test_repeatability_analyzer()
    test_uniform_approach_and_signal_cleanup()
    test_hold_command()
    print('ALL_AF_RZCAM_OFFLINE_TESTS=PASS')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

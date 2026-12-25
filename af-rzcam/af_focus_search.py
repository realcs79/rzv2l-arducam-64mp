# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Coarse-to-fine autofocus search and manual focus helper for rzcam (Python 3.8 stdlib).

Zero external dependencies (no numpy, cv2, PIL). Runs on RZBoard V2L Python 3.8.14
and offline on PC for unit/regression testing.

Safety & anti-false-positive guarantees:
- Option A power cycling: every probe uses `VcmFocusHold(..., already_primed=False)`
  so every position approaches strictly via the uniform 512 -> pos 16-step ramp
  and powers P2_0 completely OFF (use_count=0) afterward (prevents the failure
  on powered-on sensors).
- Two-frame capture (`--stream-count=2` after `--stream-skip`) per probe for
  exact 2x2-binned temporal noise subtraction (`norm_bin2_tenengrad` + `ten_snr`).
- Peak-shape neighbor consistency check + mandatory confirmation re-measurement
  at both `best_pos` and a distant off-peak position `far_pos` (eliminates
  single-position transient object false positives).
- Supports both baseline KO (`b065dbb1`, 2312x1736 or 1280x720) and multi-ROI
  tiles KO (`8bc1dadf`, center 1:1 crop e.g. 960x736 or 640x480) on one boot.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from af_metrics import (
    evaluate_focus_samples,
    score_raw10_p64_bytes,
    score_yuyv_bytes,
    write_text_lf,
)
from af_vcm import (
    DEFAULT_DISCHARGE_SECONDS,
    DEFAULT_SETTLE_SECONDS,
    VCM_MAX_POS,
    VCM_MIN_POS,
    VcmFocusHold,
    assert_power_off,
    check_af_overlay_dt,
    find_vcm_entity,
    read_gpio_and_reg_state,
    validate_lens_position,
)

MC = ['media-ctl', '-d', '/dev/media0']
SENSOR = 'arducam_64mp 0-001a'
CSI = 'rzg2l_csi2 10830400.csi2'
LINK = "'%s':1 -> 'CRU output':0" % CSI

DEFAULT_COARSE_GRID = (128, 256, 384, 512, 640, 768, 896)
FULL_COARSE_GRID = (0, 128, 256, 384, 512, 640, 768, 896, 1023)

TILES_AF_CROPS = {
    'small': (4256, 3232, 640, 480),
    'medium': (4096, 3104, 960, 736),
    'large': (3936, 2992, 1280, 960),
}


def clamp_pos(pos: int) -> int:
    if pos < VCM_MIN_POS:
        return VCM_MIN_POS
    if pos > VCM_MAX_POS:
        return VCM_MAX_POS
    return int(pos)


def run_coarse_to_fine_search(
    measure_fn: Callable[[int], Dict[str, float]],
    coarse_grid: Sequence[int] = DEFAULT_COARSE_GRID,
    fine_radii: Sequence[Tuple[int, ...]] = ((64, 32), (16,)),
    bit_depth: int = 10,
    min_signal: Optional[float] = None,
    max_saturated_pct: float = 15.0,
    min_norm_score: Optional[float] = None,
    min_snr: float = 1.5,
    min_norm_ratio: float = 1.35,
    min_raw_ratio: float = 1.20,
    max_metric_disagreement: int = 192,
    confirm: bool = True,
) -> Dict[str, object]:
    """Run coarse-to-fine focus search with mandatory best+far confirmation recheck."""
    evaluated = {}  # type: Dict[int, Dict[str, object]]
    order = []  # type: List[int]
    eval_counter = [0]

    def measure_fresh(pos: int, stage: str) -> Dict[str, object]:
        p = validate_lens_position(pos)
        t0 = time.monotonic()
        metrics = measure_fn(p)
        dt = round(time.monotonic() - t0, 4)
        rec = {
            'step': eval_counter[0],
            'stage': stage,
            'position': p,
            'elapsed_s': dt,
            'metrics': metrics,
        }
        eval_counter[0] += 1
        return rec

    def eval_pos(pos: int, stage: str) -> Dict[str, object]:
        p = validate_lens_position(pos)
        if p in evaluated:
            return evaluated[p]
        rec = measure_fresh(p, stage)
        evaluated[p] = rec
        order.append(p)
        return rec

    # 1. Coarse scan
    for p in coarse_grid:
        eval_pos(p, 'coarse')

    coarse_samples = [evaluated[p] for p in order]
    coarse_best = max(
        coarse_samples,
        key=lambda s: float(s['metrics']['norm_bin2_tenengrad']),
    )
    c_pos = int(coarse_best['position'])

    if c_pos == min(coarse_grid) and c_pos > VCM_MIN_POS:
        eval_pos(VCM_MIN_POS, 'coarse_edge')
    if c_pos == max(coarse_grid) and c_pos < VCM_MAX_POS:
        eval_pos(VCM_MAX_POS, 'coarse_edge')

    cur_best = max(
        (evaluated[p] for p in order),
        key=lambda s: float(s['metrics']['norm_bin2_tenengrad']),
    )

    # 2. Fine stages (skip fine search if scene is pitch black or saturated)
    min_sig_gate = (12.0 if bit_depth == 10 else 10.0) if min_signal is None else min_signal
    best_m = cur_best['metrics']
    if float(best_m['signal_mean']) >= min_sig_gate and float(best_m['saturated_pct']) < max_saturated_pct:
        for stage_idx, offsets in enumerate(fine_radii, start=1):
            center = int(cur_best['position'])
            stage_name = 'fine_%d' % stage_idx
            for off in offsets:
                for cand in (clamp_pos(center - off), clamp_pos(center + off)):
                    eval_pos(cand, stage_name)
            cur_best = max(
                (evaluated[p] for p in order),
                key=lambda s: float(s['metrics']['norm_bin2_tenengrad']),
            )

    all_samples = [evaluated[p] for p in order]

    # 3. Confirmation re-measurement at best_pos and a distant off-peak position
    recheck_best = None
    recheck_far = None
    if confirm and len(all_samples) >= 3:
        cand_best = max(all_samples, key=lambda s: float(s['metrics']['norm_bin2_tenengrad']))
        cand_pos = int(cand_best['position'])
        cand_m = cand_best['metrics']
        # Only spend 2 confirmation captures when exposure & basic contrast look plausible
        if float(cand_m['signal_mean']) >= min_sig_gate and float(cand_m['saturated_pct']) < max_saturated_pct:
            far_cands = [s for s in all_samples if abs(int(s['position']) - cand_pos) >= 192]
            if far_cands:
                far_target = min(far_cands, key=lambda s: float(s['metrics']['norm_bin2_tenengrad']))
            else:
                far_target = max(all_samples, key=lambda s: abs(int(s['position']) - cand_pos))
            far_pos = int(far_target['position'])
            # Move to far_pos first, then return to cand_pos so transient objects cannot persist
            recheck_far = measure_fresh(far_pos, 'recheck_far')
            recheck_best = measure_fresh(cand_pos, 'recheck_best')

    verdict = evaluate_focus_samples(
        all_samples,
        bit_depth=bit_depth,
        min_signal=min_signal,
        max_saturated_pct=max_saturated_pct,
        min_norm_score=min_norm_score,
        min_snr=min_snr,
        min_norm_ratio=min_norm_ratio,
        min_raw_ratio=min_raw_ratio,
        max_metric_disagreement=max_metric_disagreement,
        recheck_best=recheck_best,
        recheck_far=recheck_far,
    )
    verdict['num_evaluations'] = eval_counter[0]
    verdict['samples'] = all_samples
    if recheck_far is not None:
        verdict['recheck_far_sample'] = recheck_far
    if recheck_best is not None:
        verdict['recheck_best_sample'] = recheck_best
    return verdict


def _finish(proc: subprocess.Popen, timeout: Optional[int] = None) -> str:
    """Wait for proc. If interrupted, SIGTERM it (timeout(1) forwards it) so streaming stops before the lens closes."""
    try:
        return proc.communicate(timeout=timeout)[0]
    except BaseException:
        proc.terminate()
        proc.wait()
        raise


def _run_cmd(args: List[str], timeout: int = 30) -> str:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    out = _finish(proc, timeout)
    if proc.returncode != 0:
        raise RuntimeError('command failed (rc=%d): %s\n%s' % (proc.returncode, ' '.join(args), out))
    return out


def board_hold(position: int, command: List[str]) -> int:
    """Run command (inheriting stdout/stderr) with the lens held at position; return its exit code."""
    check_af_overlay_dt()
    _, vcm_dev = find_vcm_entity(_run_cmd(MC + ['-p']))
    with VcmFocusHold(vcm_dev, position):
        proc = subprocess.Popen(command)
        _finish(proc)
    return proc.returncode


def _is_tiles_module_loaded() -> bool:
    p = Path('/sys/module/arducam_64mp/parameters/fullres_tiles_mode')
    return p.is_file() and p.read_text(encoding='utf-8').strip() == '1'


def board_autofocus(
    exposure: int = 2000,
    gain: int = 0,
    skip: int = 2,
    width: int = 2312,
    height: int = 1736,
    pixelformat: str = 'RG10',
    tiles_crop_preset: str = 'medium',
    settle_s: float = DEFAULT_SETTLE_SECONDS,
    discharge_s: float = DEFAULT_DISCHARGE_SECONDS,
    full_coarse: bool = False,
    json_out: Optional[Path] = None,
) -> Dict[str, object]:
    """Execute live coarse-to-fine autofocus on RZBoard V2L (requires AF overlay + KOs loaded)."""
    if os.geteuid() != 0:
        raise ValueError('root required')
    check_af_overlay_dt()
    if not Path('/sys/module/dw9807_vcm').is_dir():
        raise ValueError('dw9807_vcm module not loaded')
    if not Path('/sys/module/arducam_64mp').is_dir():
        raise ValueError('arducam_64mp module not loaded')

    graph = _run_cmd(MC + ['-p'])
    video = _run_cmd(MC + ['-e', 'CRU output']).strip()
    sensor = _run_cmd(MC + ['-e', SENSOR]).strip()
    vcm_entity, vcm_dev = find_vcm_entity(graph)
    if video != '/dev/video0' or not sensor.startswith('/dev/v4l-subdev'):
        raise ValueError('unexpected V4L2 nodes: video=%s sensor=%s' % (video, sensor))

    tiles_mode = _is_tiles_module_loaded()
    crop_rect = None  # type: Optional[Tuple[int, int, int, int]]
    if tiles_mode:
        if tiles_crop_preset not in TILES_AF_CROPS:
            raise ValueError('invalid tiles_crop_preset: %s' % tiles_crop_preset)
        crop_rect = TILES_AF_CROPS[tiles_crop_preset]
        width, height = crop_rect[2], crop_rect[3]
        pixelformat = 'RG10'
        vblank = 7030 - height
        if not (9 <= exposure <= 6982):
            raise ValueError('tiles exposure out of range [9..6982]: %d' % exposure)
    else:
        if (width, height) == (2312, 1736):
            vblank = max(545, exposure + 48 - height)
        elif (width, height) == (1280, 720):
            vblank = max(264, exposure + 48 - height)
        elif (width, height) == (1920, 1080):
            vblank = max(318, exposure + 48 - height)
        else:
            raise ValueError('unsupported baseline AF mode: %dx%d' % (width, height))
        if not (9 <= exposure <= height + vblank - 48):
            raise ValueError('baseline exposure out of range: %d' % exposure)

    if pixelformat not in ('RG10', 'YUYV'):
        raise ValueError('unsupported pixelformat: %s' % pixelformat)
    bit_depth = 10 if pixelformat == 'RG10' else 8
    frame_size = width * height * 2

    work_dir = Path(tempfile.mkdtemp(prefix='af-rzcam-search.'))
    link_enabled = False
    try:
        if re.search(r'-> "CRU output":0 \[ENABLED', graph):
            _run_cmd(MC + ['-l', LINK + ' [0]'])
        _run_cmd(MC + ['-l', LINK + ' [1]'])
        link_enabled = True

        if crop_rect is not None:
            cx, cy, cw, ch = crop_rect
            _run_cmd(MC + ['-V', "'%s':0 [crop:(%d,%d)/%dx%d]" % (SENSOR, cx, cy, cw, ch)])

        for entity, pad in ((SENSOR, 0), (CSI, 0), (CSI, 1)):
            _run_cmd(MC + ['-V', "'%s':%d [fmt:SRGGB10_1X10/%dx%d field:none]" % (entity, pad, width, height)])
        _run_cmd([
            'v4l2-ctl', '-d', video,
            '--set-fmt-video=width=%d,height=%d,pixelformat=%s,field=none' % (width, height, pixelformat),
        ])
        _run_cmd([
            'v4l2-ctl', '-d', video,
            '--set-ctrl=min_number_of_capture_buffers=4,linear_matrix_processing_enable=0',
        ])
        _run_cmd(['v4l2-ctl', '-d', sensor, '--set-ctrl=vertical_blanking=%d' % vblank])
        _run_cmd([
            'v4l2-ctl', '-d', sensor,
            '--set-ctrl=test_pattern=0,analogue_gain=%d,digital_gain=256,exposure=%d,horizontal_flip=0,vertical_flip=0'
            % (gain, exposure),
        ])

        assert_power_off(read_gpio_and_reg_state(), 'autofocus_preflight')

        pair_path = work_dir / 'probe_pair.raw'

        def measure_one(pos: int) -> Dict[str, float]:
            if pair_path.exists():
                pair_path.unlink()
            # Uniform 512 -> pos approach on every probe (already_primed=False)
            with VcmFocusHold(
                vcm_dev,
                pos,
                settle_seconds=settle_s,
                discharge_seconds=discharge_s,
                verify_power=True,
                already_primed=False,
            ):
                # Capture 2 consecutive frames after skip for temporal noise subtraction
                _run_cmd(
                    [
                        'timeout', '-k', '5', '40',
                        'v4l2-ctl', '-d', video,
                        '--stream-mmap=8',
                        '--stream-skip=%d' % skip,
                        '--stream-count=2',
                        '--stream-to=%s' % str(pair_path),
                    ],
                    timeout=45,
                )
            data = pair_path.read_bytes()
            if len(data) != frame_size * 2:
                raise ValueError('pos=%d pair size %d != %d' % (pos, len(data), frame_size * 2))
            prev_bytes = data[:frame_size]
            final_bytes = data[frame_size:]
            if pixelformat == 'RG10':
                m = score_raw10_p64_bytes(
                    final_bytes, width, height, roi_frac=0.5, validate_full=True, prev_data=prev_bytes
                )
            else:
                m = score_yuyv_bytes(final_bytes, width, height, roi_frac=0.5, prev_data=prev_bytes)
            print(
                'AF_PROBE pos=%4d norm_net=%.6f net_ten=%.2f snr=%.2f sig=%.2f sat=%.2f%%'
                % (
                    pos,
                    m['norm_bin2_tenengrad'],
                    m['bin2_tenengrad'],
                    m.get('ten_snr', -1.0),
                    m['signal_mean'],
                    m['saturated_pct'],
                ),
                flush=True,
            )
            return m

        grid = FULL_COARSE_GRID if full_coarse else DEFAULT_COARSE_GRID
        result = run_coarse_to_fine_search(measure_one, coarse_grid=grid, bit_depth=bit_depth, confirm=True)
        result['mode'] = {
            'tiles_module': tiles_mode,
            'crop_rect': list(crop_rect) if crop_rect is not None else None,
            'width': width,
            'height': height,
            'pixelformat': pixelformat,
            'exposure': exposure,
            'gain': gain,
            'skip': skip,
            'frames_per_probe': 2,
            'uniform_approach': True,
            'vcm_entity': vcm_entity,
            'vcm_dev': vcm_dev,
        }
        if json_out is not None:
            write_text_lf(json_out, json.dumps(result, indent=2) + '\n')
        return result
    finally:
        if link_enabled:
            try:
                _run_cmd(MC + ['-l', LINK + ' [0]'])
            except Exception:
                pass
        try:
            for f in work_dir.iterdir():
                f.unlink()
            work_dir.rmdir()
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='RZBoard V2L AF focus search & manual lens helper (Python 3.8 stdlib)')
    sub = p.add_subparsers(dest='cmd')

    p_pre = sub.add_parser('preflight', help='Verify AF DT overlay and VCM power-off state')
    p_pre.add_argument('--dt-root', type=Path, default=Path('/proc/device-tree'))

    p_score = sub.add_parser('score-raw', help='Offline score a RAW10 p64 or YUYV frame (optional --prev)')
    p_score.add_argument('file', type=Path)
    p_score.add_argument('--prev', type=Path, default=None)
    p_score.add_argument('--width', type=int, required=True)
    p_score.add_argument('--height', type=int, required=True)
    p_score.add_argument('--format', choices=('RG10', 'YUYV'), default='RG10')
    p_score.add_argument('--roi-frac', type=float, default=0.5)

    p_af = sub.add_parser('autofocus', help='Run live coarse-to-fine autofocus search on board')
    p_af.add_argument('--exposure', type=int, default=2000)
    p_af.add_argument('--gain', type=int, default=0)
    p_af.add_argument('--skip', type=int, default=2)
    p_af.add_argument('--width', type=int, default=2312)
    p_af.add_argument('--height', type=int, default=1736)
    p_af.add_argument('--format', choices=('RG10', 'YUYV'), default='RG10')
    p_af.add_argument('--tiles-crop', choices=tuple(sorted(TILES_AF_CROPS.keys())), default='medium')
    p_af.add_argument('--settle', type=float, default=DEFAULT_SETTLE_SECONDS)
    p_af.add_argument('--discharge', type=float, default=DEFAULT_DISCHARGE_SECONDS)
    p_af.add_argument('--full-coarse', action='store_true')
    p_af.add_argument('--json-out', type=Path, default=None)

    p_hold = sub.add_parser('hold', help='Run a command while the lens is held at --position')
    p_hold.add_argument('--position', type=validate_lens_position, required=True)
    p_hold.add_argument('command', nargs='+', help='use -- before the command')

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    def _on_sig(signum, frame):
        # A second signal must not interrupt the lens/link teardown.
        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, 'SIGHUP', None)):
            if sig is not None:
                signal.signal(sig, signal.SIG_IGN)
        raise KeyboardInterrupt('signal %d' % signum)

    signal.signal(signal.SIGTERM, _on_sig)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, _on_sig)

    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2

    try:
        if args.cmd == 'preflight':
            check_af_overlay_dt(args.dt_root)
            assert_power_off(read_gpio_and_reg_state(), 'preflight')
            print('AF_RZCAM_PREFLIGHT=OK')
            return 0

        if args.cmd == 'hold':
            return board_hold(args.position, args.command)

        if args.cmd == 'score-raw':
            data = args.file.read_bytes()
            prev_data = args.prev.read_bytes() if args.prev is not None else None
            if args.format == 'RG10':
                m = score_raw10_p64_bytes(
                    data, args.width, args.height, roi_frac=args.roi_frac, prev_data=prev_data
                )
            else:
                m = score_yuyv_bytes(data, args.width, args.height, roi_frac=args.roi_frac, prev_data=prev_data)
            print(json.dumps(m, indent=2))
            return 0

        if args.cmd == 'autofocus':
            res = board_autofocus(
                exposure=args.exposure,
                gain=args.gain,
                skip=args.skip,
                width=args.width,
                height=args.height,
                pixelformat=args.format,
                tiles_crop_preset=args.tiles_crop,
                settle_s=args.settle,
                discharge_s=args.discharge,
                full_coarse=args.full_coarse,
                json_out=args.json_out,
            )
            if res['ok']:
                print(
                    'AF_SEARCH=OK best_position=%d norm_ratio=%.3fx raw_ratio=%.3fx snr=%.2f evals=%d'
                    % (
                        res['best_position'],
                        res['norm_ratio'],
                        res['raw_ratio'],
                        res.get('best_snr') if res.get('best_snr') is not None else -1.0,
                        res['num_evaluations'],
                    )
                )
                return 0
            print(
                'AF_SEARCH=FAIL reason=%s details=%s'
                % (res['reason'], ';'.join(res.get('reasons', []))),
                file=sys.stderr,
            )
            return 1
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as e:
        print('AF_SEARCH=ERROR:%s' % e, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

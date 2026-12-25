# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Same-crop VCM repositioning repeatability test & automatic Option A PASS/FAIL judge.

Pure Python 3.8 stdlib (no numpy, cv2, PIL). Runs:
- `capture` on board (with tiles KO 8bc1dadf + dw9807-vcm.ko + AF overlay):
  Captures the EXACT SAME 1:1 center crop repeatedly with P2_0 power-off between
  frames in 3 groups:
    1. `control_novcm` (default 4 frames): VCM subdev NEVER opened (isolates
       stand/mount/camera motion from VCM lens movement).
    2. `vcm_pos128` (default 4 frames, P=128): uniform 512->128 approach
       (far/mechanical-stop region).
    3. `vcm_near` (default 8 frames, P=--near-pos e.g. 384): uniform 512->P
       approach (active spring region mimicking 8-tile Option A).
- `analyze` on PC (or board): verifies SHA256SUMS, computes sub-pixel ZNCC shift
  (in native 1:1 full-res sensor pixels) of every frame relative to Frame 0 of
  its group, and outputs an automatic Option A verdict against the 1.0 px seam
  threshold (and strict 0.5 px green-light note):
    - control_novcm max_shift > 0.5 px -> STAND_UNSTABLE_FIX_MOUNT_FIRST
    - vcm_near max_shift <= 1.0 px and vcm_pos128 <= 1.0 px -> OPTION_A_PASS
    - vcm_pos128 <= 1.0 px and vcm_near > 1.0 px -> OPTION_A_FAR_ONLY_USE_OPTION_C_FOR_NEAR
    - otherwise -> OPTION_A_FAIL_USE_OPTION_C
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from af_metrics import (
    PACKING_LAYOUT,
    extract_p64_gr_center_roi,
    write_text_lf,
)
from af_vcm import (
    DEFAULT_DISCHARGE_SECONDS,
    DEFAULT_SETTLE_SECONDS,
    VcmFocusHold,
    assert_power_off,
    check_af_overlay_dt,
    find_vcm_entity,
    prepare_vcm_target,
    read_gpio_and_reg_state,
    validate_lens_position,
)

MC = ['media-ctl', '-d', '/dev/media0']
SENSOR = 'arducam_64mp 0-001a'
CSI = 'rzg2l_csi2 10830400.csi2'
LINK = "'%s':1 -> 'CRU output':0" % CSI

DEFAULT_CROP = (4096, 3104, 960, 736)  # 8-px aligned center crop on 9152x6944
SEAM_PASS_MAX_PX = 1.0
STRICT_GREEN_MAX_PX = 0.5
CONTROL_STABLE_MAX_PX = 0.5


def measure_gr_shift_subpixel(
    ref_rows: List[List[int]],
    tgt_rows: List[List[int]],
    max_shift_gr: int = 8,
    patch_max: int = 160,
) -> Dict[str, float]:
    """Measure sub-pixel (dx, dy) between two Gr ROIs via ZNCC; returns full-res px (2x Gr)."""
    rh = len(ref_rows)
    rw = len(ref_rows[0])
    if len(tgt_rows) != rh or len(tgt_rows[0]) != rw:
        raise ValueError('ROI shape mismatch')

    ms = min(max_shift_gr, max(1, (min(rw, rh) - 24) // 4))
    pw = min(patch_max, rw - 2 * ms)
    ph = min(patch_max, rh - 2 * ms)
    if pw < 16 or ph < 16:
        raise ValueError('ROI too small for shift measurement: %dx%d' % (rw, rh))

    x0 = (rw - pw) // 2
    y0 = (rh - ph) // 2

    # Precompute zero-mean reference template
    t_vals = []  # type: List[float]
    t_sum = 0.0
    for y in range(y0, y0 + ph):
        row = ref_rows[y][x0:x0 + pw]
        for v in row:
            t_sum += v
        t_vals.extend(row)
    n = float(pw * ph)
    t_mean = t_sum / n
    t_zm = [v - t_mean for v in t_vals]
    t_ss = sum(v * v for v in t_zm)
    t_std = math.sqrt(t_ss / n)
    if t_std < 2.0:
        return {
            'dx_fullres_px': 0.0,
            'dy_fullres_px': 0.0,
            'shift_fullres_px': 0.0,
            'zncc': 0.0,
            'texture_std': round(t_std, 3),
            'low_texture': 1.0,
        }
    t_norm = math.sqrt(t_ss)

    # Integral images (sum and sum-of-squares) for O(1) patch mean & norm at any (dx, dy)
    # Use direct dot product on rows (pure Python, fast for <=160x160 & ms<=8)
    grid = [[0.0] * (2 * ms + 1) for _ in range(2 * ms + 1)]
    best_c = -2.0
    best_dx = 0
    best_dy = 0

    t_rows = [t_zm[i * pw:(i + 1) * pw] for i in range(ph)]
    for idy, dy in enumerate(range(-ms, ms + 1)):
        for idx, dx in enumerate(range(-ms, ms + 1)):
            p_sum = 0.0
            p_sq = 0.0
            dot = 0.0
            yy = y0 + dy
            xx = x0 + dx
            for r in range(ph):
                prow = tgt_rows[yy + r][xx:xx + pw]
                trow = t_rows[r]
                for c_i in range(pw):
                    pv = prow[c_i]
                    p_sum += pv
                    p_sq += pv * pv
                    dot += trow[c_i] * pv
            p_var_sum = p_sq - (p_sum * p_sum) / n
            if p_var_sum <= 1e-12:
                corr = 0.0
            else:
                # Since sum(trow) == 0, sum(trow * (pv - p_mean)) == sum(trow * pv)
                corr = dot / (t_norm * math.sqrt(p_var_sum))
            grid[idy][idx] = corr
            if corr > best_c:
                best_c = corr
                best_dx = dx
                best_dy = dy

    # Parabolic sub-pixel refinement in Gr coordinates
    sdx = float(best_dx)
    sdy = float(best_dy)
    iy = best_dy + ms
    ix = best_dx + ms
    if 0 < ix < 2 * ms:
        c0, c1, c2 = grid[iy][ix - 1], grid[iy][ix], grid[iy][ix + 1]
        denom = c0 - 2.0 * c1 + c2
        if abs(denom) > 1e-12:
            sdx += 0.5 * (c0 - c2) / denom
    if 0 < iy < 2 * ms:
        c0, c1, c2 = grid[iy - 1][ix], grid[iy][ix], grid[iy + 1][ix]
        denom = c0 - 2.0 * c1 + c2
        if abs(denom) > 1e-12:
            sdy += 0.5 * (c0 - c2) / denom

    # 1 Gr pixel = 2 native 1:1 full-res Bayer pixels
    dx_full = sdx * 2.0
    dy_full = sdy * 2.0
    shift_full = math.hypot(dx_full, dy_full)
    return {
        'dx_fullres_px': dx_full,
        'dy_fullres_px': dy_full,
        'shift_fullres_px': shift_full,
        'zncc': round(best_c, 5),
        'texture_std': round(t_std, 3),
        # Search-edge peaks and poor matches cannot support a <=1px claim.
        'low_texture': float(best_c < 0.80 or abs(best_dx) == ms or abs(best_dy) == ms),
    }


def judge_repeatability(
    group_stats: Dict[str, Dict[str, object]],
    seam_max_px: float = SEAM_PASS_MAX_PX,
    control_max_px: float = CONTROL_STABLE_MAX_PX,
) -> Dict[str, object]:
    """Automatic PASS/FAIL verdict separating mount stability from VCM repositioning error."""
    ctrl = group_stats.get('control_novcm')
    far = group_stats.get('vcm_pos128')
    near = group_stats.get('vcm_near')

    if any(g is None or int(g.get('frame_count', 0)) < 2 for g in (ctrl, far, near)):
        return {'verdict': 'INCONCLUSIVE_MISSING_GROUP', 'option_a_pass': False,
                'detail': 'control, far and near groups require at least two frames',
                'groups': group_stats}

    for gname, g in group_stats.items():
        if g.get('low_texture_frames', 0) > 0:
            return {
                'verdict': 'INCONCLUSIVE_LOW_TEXTURE',
                'option_a_pass': False,
                'detail': 'group %s had low-texture frames; repeat on high-contrast static target' % gname,
                'seam_limit_px': seam_max_px,
                'control_limit_px': control_max_px,
                'groups': group_stats,
            }

    if ctrl is not None and float(ctrl['max_shift_px']) > control_max_px:
        return {
            'verdict': 'STAND_UNSTABLE_FIX_MOUNT_FIRST',
            'option_a_pass': False,
            'detail': (
                'control_novcm max_shift=%.3f px > %.2f px (camera/mount moved without VCM)'
                % (float(ctrl['max_shift_px']), control_max_px)
            ),
            'seam_limit_px': seam_max_px,
            'control_limit_px': control_max_px,
            'groups': group_stats,
        }

    far_ok = (float(far['max_shift_px']) <= seam_max_px)
    near_ok = (near is not None) and (float(near['max_shift_px']) <= seam_max_px)
    near_strict = (near is not None) and (float(near['max_shift_px']) <= STRICT_GREEN_MAX_PX)

    if far_ok and near_ok:
        verdict = 'OPTION_A_PASS'
        note = 'strict_green_le_0.5px' if near_strict else 'within_1.0px_seam_threshold'
    elif far_ok and not near_ok:
        verdict = 'OPTION_A_FAR_ONLY_USE_OPTION_C_FOR_NEAR'
        note = 'far_region_ok_but_near_exceeds_1.0px'
    else:
        verdict = 'OPTION_A_FAIL_USE_OPTION_C'
        note = 'vcm_repositioning_exceeds_1.0px_seam_threshold'

    return {
        'verdict': verdict,
        'option_a_pass': (verdict == 'OPTION_A_PASS'),
        'detail': note,
        'seam_limit_px': seam_max_px,
        'strict_green_px': STRICT_GREEN_MAX_PX,
        'control_limit_px': control_max_px,
        'groups': group_stats,
    }


def analyze_repeatability_dir(
    rep_dir: Path,
    skip_manifest: bool = False,
    seam_max_px: float = SEAM_PASS_MAX_PX,
    control_max_px: float = CONTROL_STABLE_MAX_PX,
) -> Dict[str, object]:
    """Verify hashes and analyze all captured groups in a repeatability run directory."""
    if not skip_manifest:
        mf = rep_dir / 'SHA256SUMS'
        if not mf.is_file():
            raise ValueError('SHA256SUMS missing in %s' % rep_dir)
        for line in mf.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            exp, rel = line.split('  ', 1)
            if rel.startswith('./'):
                rel = rel[2:]
            p = rep_dir / rel
            if not p.is_file():
                raise ValueError('missing file from SHA256SUMS: %s' % rel)
            act = hashlib.sha256(p.read_bytes()).hexdigest()
            if act != exp:
                raise ValueError('SHA256 mismatch for %s' % rel)

    manifest = json.loads((rep_dir / 'repeatability_manifest.json').read_text(encoding='utf-8'))
    if manifest.get('layout') != PACKING_LAYOUT:
        raise ValueError('unexpected layout: %r' % (manifest.get('layout'),))
    w = int(manifest['width'])
    h = int(manifest['height'])

    group_stats = {}  # type: Dict[str, Dict[str, object]]
    for gname, frames in manifest['groups'].items():
        if len(frames) < 2:
            raise ValueError('group %s requires >= 2 frames' % gname)
        ref_entry = frames[0]
        ref_bytes = (rep_dir / ref_entry['file']).read_bytes()
        if hashlib.sha256(ref_bytes).hexdigest() != ref_entry['sha256']:
            raise ValueError('hash mismatch: %s' % ref_entry['file'])
        ref_rows, _, _ = extract_p64_gr_center_roi(ref_bytes, w, h, roi_frac=0.75, max_roi_w=320, max_roi_h=320)

        pairs = []  # type: List[Dict[str, object]]
        max_shift = 0.0
        max_abs_dx = 0.0
        max_abs_dy = 0.0
        low_tex = 0
        for entry in frames[1:]:
            tgt_bytes = (rep_dir / entry['file']).read_bytes()
            if hashlib.sha256(tgt_bytes).hexdigest() != entry['sha256']:
                raise ValueError('hash mismatch: %s' % entry['file'])
            tgt_rows, _, _ = extract_p64_gr_center_roi(tgt_bytes, w, h, roi_frac=0.75, max_roi_w=320, max_roi_h=320)
            m = measure_gr_shift_subpixel(ref_rows, tgt_rows)
            if m['low_texture'] > 0.5:
                low_tex += 1
            if m['shift_fullres_px'] > max_shift:
                max_shift = m['shift_fullres_px']
            if abs(m['dx_fullres_px']) > max_abs_dx:
                max_abs_dx = abs(m['dx_fullres_px'])
            if abs(m['dy_fullres_px']) > max_abs_dy:
                max_abs_dy = abs(m['dy_fullres_px'])
            pairs.append({
                'ref_file': ref_entry['file'],
                'tgt_file': entry['file'],
                'dx_fullres_px': m['dx_fullres_px'],
                'dy_fullres_px': m['dy_fullres_px'],
                'shift_fullres_px': m['shift_fullres_px'],
                'zncc': m['zncc'],
                'texture_std': m['texture_std'],
            })

        # Two frames can each lie within 1px of frame 0 but be >1px apart.
        # Judge the diameter of all registered frame positions, including 0.
        coords = [(0.0, 0.0)] + [(p['dx_fullres_px'], p['dy_fullres_px']) for p in pairs]
        diameter = max(math.hypot(a[0] - b[0], a[1] - b[1]) for a in coords for b in coords)
        group_stats[gname] = {
            'focus_position': ref_entry.get('focus_position'),
            'frame_count': len(frames),
            'max_shift_px': diameter,
            'max_shift_from_first_px': max_shift,
            'max_abs_dx_px': round(max_abs_dx, 3),
            'max_abs_dy_px': round(max_abs_dy, 3),
            'low_texture_frames': low_tex,
            'comparisons': pairs,
        }

    report = judge_repeatability(group_stats, seam_max_px=seam_max_px, control_max_px=control_max_px)
    report['width'] = w
    report['height'] = h
    report['crop_rect'] = manifest.get('crop_rect')
    write_text_lf(rep_dir / 'repeatability_report.json', json.dumps(report, indent=2) + '\n')
    return report


def _run_cmd(args: List[str], timeout: int = 45) -> str:
    res = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        universal_newlines=True,
    )
    if res.returncode != 0:
        raise RuntimeError('command failed (rc=%d): %s\n%s' % (res.returncode, ' '.join(args), res.stdout))
    return res.stdout


def capture_repeatability(
    out_dir: Path,
    near_pos: int = 384,
    far_pos: int = 128,
    control_count: int = 4,
    far_count: int = 4,
    near_count: int = 8,
    exposure: int = 1200,
    gain: int = 640,
    skip: int = 2,
    crop: Tuple[int, int, int, int] = DEFAULT_CROP,
    settle_s: float = DEFAULT_SETTLE_SECONDS,
    discharge_s: float = DEFAULT_DISCHARGE_SECONDS,
) -> Dict[str, object]:
    """Capture 3 same-crop repeatability groups on board (tiles KO 8bc1dadf + dw9807-vcm.ko)."""
    if os.geteuid() != 0:
        raise ValueError('root required')
    check_af_overlay_dt()
    if not Path('/sys/module/dw9807_vcm').is_dir():
        raise ValueError('dw9807_vcm module not loaded')
    tmode = Path('/sys/module/arducam_64mp/parameters/fullres_tiles_mode')
    if not (tmode.is_file() and tmode.read_text(encoding='utf-8').strip() == '1'):
        raise ValueError('multi-ROI tiles KO (fullres_tiles_mode=1) required for 1:1 repeatability test')

    validate_lens_position(near_pos)
    validate_lens_position(far_pos)
    cx, cy, cw, ch = crop
    frame_size = cw * ch * 2
    vblank = 7030 - ch

    out_dir.mkdir(parents=True, exist_ok=True)
    graph = _run_cmd(MC + ['-p'])
    video = _run_cmd(MC + ['-e', 'CRU output']).strip()
    sensor = _run_cmd(MC + ['-e', SENSOR]).strip()
    vcm_entity, vcm_dev = find_vcm_entity(graph)
    if video != '/dev/video0' or not sensor.startswith('/dev/v4l-subdev'):
        raise ValueError('unexpected V4L2 nodes: video=%s sensor=%s' % (video, sensor))

    link_enabled = False
    try:
        if re.search(r'-> "CRU output":0 \[ENABLED', graph):
            _run_cmd(MC + ['-l', LINK + ' [0]'])
        _run_cmd(MC + ['-l', LINK + ' [1]'])
        link_enabled = True

        _run_cmd(MC + ['-V', "'%s':0 [crop:(%d,%d)/%dx%d]" % (SENSOR, cx, cy, cw, ch)])
        for entity, pad in ((SENSOR, 0), (CSI, 0), (CSI, 1)):
            _run_cmd(MC + ['-V', "'%s':%d [fmt:SRGGB10_1X10/%dx%d field:none]" % (entity, pad, cw, ch)])
        _run_cmd(['v4l2-ctl', '-d', video, '--set-fmt-video=width=%d,height=%d,pixelformat=RG10,field=none' % (cw, ch)])
        _run_cmd(['v4l2-ctl', '-d', video, '--set-ctrl=min_number_of_capture_buffers=4,linear_matrix_processing_enable=0'])
        _run_cmd(['v4l2-ctl', '-d', sensor, '--set-ctrl=vertical_blanking=%d' % vblank])
        _run_cmd([
            'v4l2-ctl', '-d', sensor,
            '--set-ctrl=test_pattern=0,analogue_gain=%d,digital_gain=256,exposure=%d,horizontal_flip=0,vertical_flip=0'
            % (gain, exposure),
        ])

        groups_out = {}  # type: Dict[str, List[Dict[str, object]]]

        # Group 1: Control (NO VCM open -> VCM stays unpowered at neutral rest)
        ctrl_list = []  # type: List[Dict[str, object]]
        for i in range(control_count):
            assert_power_off(read_gpio_and_reg_state(), 'control_before_%d' % i)
            fname = 'control_novcm_%02d.raw' % i
            fpath = out_dir / fname
            _run_cmd([
                'timeout', '-k', '5', '45',
                'v4l2-ctl', '-d', video,
                '--stream-mmap=8', '--stream-skip=%d' % skip, '--stream-count=1',
                '--stream-to=%s' % str(fpath),
            ], timeout=50)
            time.sleep(discharge_s)
            assert_power_off(read_gpio_and_reg_state(), 'control_after_%d' % i)
            data = fpath.read_bytes()
            if len(data) != frame_size:
                raise ValueError('%s length %d != %d' % (fname, len(data), frame_size))
            ctrl_list.append({
                'index': i,
                'file': fname,
                'focus_position': None,
                'sha256': hashlib.sha256(data).hexdigest(),
            })
            print('AF_REPEAT_CAP group=control_novcm idx=%d/%d OK' % (i + 1, control_count), flush=True)
        groups_out['control_novcm'] = ctrl_list

        # Groups 2 & 3: Uniform 512 -> pos approach (prime once before frame 0 of each group)
        for gname, pos, count in (
            ('vcm_pos128', far_pos, far_count),
            ('vcm_near', near_pos, near_count),
        ):
            prepare_vcm_target(vcm_dev, pos, discharge_seconds=discharge_s, verify_power=True)
            glist = []  # type: List[Dict[str, object]]
            for i in range(count):
                fname = '%s_pos%04d_%02d.raw' % (gname, pos, i)
                fpath = out_dir / fname
                with VcmFocusHold(
                    vcm_dev,
                    pos,
                    settle_seconds=settle_s,
                    discharge_seconds=discharge_s,
                    verify_power=True,
                    already_primed=True,
                ):
                    _run_cmd([
                        'timeout', '-k', '5', '45',
                        'v4l2-ctl', '-d', video,
                        '--stream-mmap=8', '--stream-skip=%d' % skip, '--stream-count=1',
                        '--stream-to=%s' % str(fpath),
                    ], timeout=50)
                data = fpath.read_bytes()
                if len(data) != frame_size:
                    raise ValueError('%s length %d != %d' % (fname, len(data), frame_size))
                glist.append({
                    'index': i,
                    'file': fname,
                    'focus_position': pos,
                    'sha256': hashlib.sha256(data).hexdigest(),
                })
                print('AF_REPEAT_CAP group=%s pos=%d idx=%d/%d OK' % (gname, pos, i + 1, count), flush=True)
            groups_out[gname] = glist

        manifest = {
            'layout': PACKING_LAYOUT,
            'crop_rect': [cx, cy, cw, ch],
            'width': cw,
            'height': ch,
            'exposure': exposure,
            'gain': gain,
            'skip': skip,
            'vcm_entity': vcm_entity,
            'vcm_dev': vcm_dev,
            'uniform_approach': True,
            'groups': groups_out,
        }
        write_text_lf(out_dir / 'repeatability_manifest.json', json.dumps(manifest, indent=2) + '\n')

        # Write SHA256SUMS over all files in out_dir
        sum_lines = []  # type: List[str]
        for p in sorted(out_dir.iterdir()):
            if p.is_file() and p.name not in ('SHA256SUMS', 'SHA256SUMS.tmp'):
                sum_lines.append('%s  ./%s' % (hashlib.sha256(p.read_bytes()).hexdigest(), p.name))
        write_text_lf(out_dir / 'SHA256SUMS', '\n'.join(sum_lines) + '\n')
        print('AF_REPEAT_CAPTURE=OK dir=%s' % out_dir, flush=True)
        return manifest
    finally:
        if link_enabled:
            try:
                _run_cmd(MC + ['-l', LINK + ' [0]'])
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Same-crop VCM repeatability capture & 1px seam PASS/FAIL judge')
    sub = p.add_subparsers(dest='cmd')

    p_cap = sub.add_parser('capture', help='Capture control + far + near repeatability groups on board')
    p_cap.add_argument('out_dir', type=Path)
    p_cap.add_argument('--near-pos', type=int, default=384)
    p_cap.add_argument('--far-pos', type=int, default=128)
    p_cap.add_argument('--control-count', type=int, default=4)
    p_cap.add_argument('--far-count', type=int, default=4)
    p_cap.add_argument('--near-count', type=int, default=8)
    p_cap.add_argument('--exposure', type=int, default=1200)
    p_cap.add_argument('--gain', type=int, default=640)
    p_cap.add_argument('--skip', type=int, default=2)

    p_an = sub.add_parser('analyze', help='Analyze retrieved repeatability dir and output PASS/FAIL')
    p_an.add_argument('rep_dir', type=Path)
    p_an.add_argument('--skip-manifest', action='store_true')
    p_an.add_argument('--seam-max-px', type=float, default=SEAM_PASS_MAX_PX)
    p_an.add_argument('--control-max-px', type=float, default=CONTROL_STABLE_MAX_PX)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    def _on_sig(signum, frame):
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
        if args.cmd == 'capture':
            capture_repeatability(
                out_dir=args.out_dir,
                near_pos=args.near_pos,
                far_pos=args.far_pos,
                control_count=args.control_count,
                far_count=args.far_count,
                near_count=args.near_count,
                exposure=args.exposure,
                gain=args.gain,
                skip=args.skip,
            )
            return 0
        if args.cmd == 'analyze':
            rep = analyze_repeatability_dir(
                args.rep_dir,
                skip_manifest=args.skip_manifest,
                seam_max_px=args.seam_max_px,
                control_max_px=args.control_max_px,
            )
            for gname, gs in rep['groups'].items():
                print(
                    'GROUP=%-14s pos=%-4s n=%d max_shift=%.3fpx (dx=%.3f dy=%.3f)'
                    % (gname, str(gs['focus_position']), gs['frame_count'],
                       gs['max_shift_px'], gs['max_abs_dx_px'], gs['max_abs_dy_px'])
                )
            print('AF_REPEAT_VERDICT=%s (%s)' % (rep['verdict'], rep['detail']))
            return 0 if rep['option_a_pass'] else 1
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as e:
        print('AF_REPEAT=ERROR:%s' % e, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

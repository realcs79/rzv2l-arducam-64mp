#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Full-resolution 9152x6944 4x2 tile stitcher, boundary/Bayer/photometry auditor, and output verifier.

Runs on PC (Python 3.8+ with numpy + cv2). Never modifies rzcam/ or captured raw files.
Strictly separates:
  - PASS_ALL_SEAMS_EXACT_1TO1 -> verified stitch (SUCCESS_VERIFIED)
  - INCONCLUSIVE_LOW_TEXTURE / INCONCLUSIVE_1D_TEXTURE (zero FAIL seams, calib-3 1:1 PASS
    with matching module_build_id) -> coordinate-based stitch clearly labeled
    COORDINATE_STITCH_WITH_UNVERIFIED_SEAMS (never falsely labeled all-seams verified)
  - FAIL_REGISTRATION_MISMATCH, but the seams prove one small rigid correction per tile ->
    CORRECTED_SUBPIXEL_STITCH: tiles are demosaiced, then moved by sub-pixel amounts. PNG/JPG
    only (no RAW), named stitched_corrected_*; the original FAIL verdict stays in the summary
  - any other FAIL_REGISTRATION_MISMATCH -> refuses to produce a completed stitched image
    (outputs=None, writes ABORTED_REGISTRATION_FAIL summary with Korean shift & motion
    diagnostics + a clearly labeled FAILED_DIAGNOSTIC_PREVIEW_DO_NOT_USE_*.jpg preview
    for visual inspection only, and exits with code 2)

Verifies actual stitched canvas dimensions, zero uncovered pixels, written RAW byte length,
written full-size PNG dimensions, written preview JPG dimensions, SRGGB Bayer parity across
every tile boundary, and per-seam brightness differences.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np

# Reuse exact CRU-RAW10-P64-CONT unpacker from sibling verify_tiles.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_tiles as vt  # noqa: E402


def _build_gamma_lut(gamma):
    inv = 1.0 / float(gamma)
    return np.array(
        [min(255, int(((i / 255.0) ** inv) * 255.0 + 0.5)) for i in range(256)],
        dtype=np.uint8,
    )


def _demosaic_srggb_to_bgr8(canvas_u16, gamma=2.2, bgr16=None):
    """Full-resolution SRGGB 10-bit Bayer -> grey-world WB + gamma 2.2 uint8 BGR.

    Black level uses 1st percentile of 4x4-subsampled raw Bayer pixels to align with
    rzcam/rzcam_convert.py:demosaic_srggb_greyworld. Pass bgr16 to tone-map an already
    demosaiced image; the raw canvas then only supplies the black level.
    """
    if bgr16 is None:
        # OpenCV COLOR_BAYER_BG2BGR matches SRGGB (row0: R G, row1: G B) exactly.
        bgr16 = cv2.cvtColor(canvas_u16, cv2.COLOR_BAYER_BG2BGR)
    # L3: Match rzcam/rzcam_convert.py black-level percentile on subsampled raw Bayer
    bl = float(np.percentile(canvas_u16[::4, ::4], 1))
    # Compute grey-world gains & highlight on 4x4 subsampled grid to save RAM/time.
    sub_b = bgr16[::4, ::4, 0].astype(np.float32)
    sub_g = bgr16[::4, ::4, 1].astype(np.float32)
    sub_r = bgr16[::4, ::4, 2].astype(np.float32)
    sb = np.maximum(0.0, sub_b - bl)
    sg = np.maximum(0.0, sub_g - bl)
    sr = np.maximum(0.0, sub_r - bl)
    mb = max(1.0, float(sb.mean()))
    mg = max(1.0, float(sg.mean()))
    mr = max(1.0, float(sr.mean()))
    gain_b = mg / mb
    gain_r = mg / mr
    hi = max(1.0, float(np.percentile(sg, 99.5)))
    scale = 255.0 / hi

    # Build 10-bit (0..1023) per-channel LUTs to convert 64MP uint16 -> uint8 with minimal RAM!
    idx = np.arange(1024, dtype=np.float32)
    g_lut = _build_gamma_lut(gamma) if abs(gamma - 1.0) >= 1e-6 else np.arange(256, dtype=np.uint8)

    def _chan_lut(gain):
        lin = np.clip(np.maximum(0.0, idx - bl) * gain * scale, 0.0, 255.0).astype(np.uint8)
        return g_lut[lin]

    lut_b = _chan_lut(gain_b)
    lut_g = _chan_lut(1.0)
    lut_r = _chan_lut(gain_r)

    bgr8 = np.empty(bgr16.shape, dtype=np.uint8)
    bgr8[:, :, 0] = lut_b[np.minimum(bgr16[:, :, 0], 1023)]
    bgr8[:, :, 1] = lut_g[np.minimum(bgr16[:, :, 1], 1023)]
    bgr8[:, :, 2] = lut_r[np.minimum(bgr16[:, :, 2], 1023)]
    del bgr16
    return bgr8, {
        "black_level_p1": round(bl, 3),
        "black_level_method": "raw_bayer_p1_rzcam_aligned",
        "wb_gain_r": round(gain_r, 4),
        "wb_gain_g": 1.0,
        "wb_gain_b": round(gain_b, 4),
        "highlight_p99_5": round(hi, 3),
        "gamma": gamma,
    }


def _sha256_file(path):
    h = hashlib.sha256()
    with open(str(path), "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _load_tiles(mpath, manifest, reg_bid):
    """Validate and unpack the tiles; returns [(row, col, y, x, meta, uint16 image)] in row-major order."""
    cw, ch = int(manifest["width"]), int(manifest["height"])
    bayer = manifest.get("bayer", "")
    if bayer != "SRGGB" or cw <= 0 or ch <= 0 or cw % 2 != 0 or ch % 2 != 0:
        raise ValueError("invalid canvas/bayer: %dx%d %r" % (cw, ch, bayer))

    tile_refs = manifest.get("tiles", [])
    if not tile_refs:
        raise ValueError("manifest contains no tiles")

    loaded_tiles = []
    for entry in tile_refs:
        tpath = mpath.parent / entry
        t = json.loads(tpath.read_text(encoding="utf-8"))
        x, y, tw, th = int(t["x"]), int(t["y"]), int(t["width"]), int(t["height"])
        if min(x, y) < 0 or tw > 2800 or th > 4096 or x + tw > cw or y + th > ch:
            raise ValueError("tile bounds invalid: %s" % entry)
        if x % 2 or y % 2 or tw % 2 or th % 4 or t.get("bayer") != "SRGGB":
            raise ValueError("tile alignment or SRGGB parity invalid: %s" % entry)
        raw_path = tpath.parent / t["file"]
        raw_bytes = raw_path.read_bytes()
        if len(raw_bytes) != tw * th * 2 or int(t.get("sizeimage", -1)) != len(raw_bytes):
            raise ValueError("tile size mismatch: %s" % entry)
        if hashlib.sha256(raw_bytes).hexdigest() != t.get("sha256"):
            raise ValueError("tile sha256 mismatch: %s" % entry)
        if t.get("module_build_id") != reg_bid:
            raise ValueError("tile module_build_id mismatch: %s" % entry)
        img_u16, _ = vt.unpack_p64_to_2d(raw_bytes, tw, th)
        loaded_tiles.append((int(t.get("row", y)), int(t.get("col", x)), y, x, t, img_u16))

    loaded_tiles.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return loaded_tiles


def _assemble_canvas(manifest, loaded_tiles):
    """Assemble loaded tiles in deterministic row-major order into a uint16 canvas."""
    cw, ch, bayer = int(manifest["width"]), int(manifest["height"]), manifest["bayer"]
    canvas = np.zeros((ch, cw), dtype=np.uint16)
    coverage = np.zeros((ch, cw), dtype=np.uint8)
    stitch_order = []
    tile_stats = []
    bayer_alignment_all_ok = True
    overlap_max_abs_diff = 0
    overlap_samples_total = 0

    for order_i, (_, _, y, x, t, img_u16) in enumerate(loaded_tiles):
        tw, th = int(t["width"]), int(t["height"])
        tid = t.get("tile_id", t["file"])
        parity_ok = (x % 2 == 0) and (y % 2 == 0) and (tw % 2 == 0) and (th % 2 == 0) and (t.get("bayer") == "SRGGB")
        if not parity_ok:
            bayer_alignment_all_ok = False
        stitch_order.append({
            "order": order_i,
            "tile_id": tid,
            "rect": [x, y, tw, th],
            "even_bayer_origin": parity_ok,
        })
        sat_cnt = int(np.count_nonzero(img_u16 >= 1000))
        tile_stats.append({
            "tile_id": tid,
            "rect": [x, y, tw, th],
            "min": int(img_u16.min()),
            "mean": round(float(img_u16.mean()), 3),
            "p99": round(float(np.percentile(img_u16[::2, ::2], 99)), 2),
            "max": int(img_u16.max()),
            "saturated_ge1000_pct": round(100.0 * sat_cnt / float(tw * th), 4),
        })
        roi_cov = coverage[y:y + th, x:x + tw]
        roi_can = canvas[y:y + th, x:x + tw]
        ov_mask = roi_cov != 0
        if np.any(ov_mask):
            ov_diff = int(np.abs(roi_can[ov_mask].astype(np.int32) - img_u16[ov_mask].astype(np.int32)).max())
            overlap_samples_total += int(np.count_nonzero(ov_mask))
            if ov_diff > overlap_max_abs_diff:
                overlap_max_abs_diff = ov_diff
        new_mask = ~ov_mask
        roi_can[new_mask] = img_u16[new_mask]
        roi_cov[new_mask] = 1

    uncovered_pixels = int(np.count_nonzero(coverage == 0))
    return (
        canvas, cw, ch, bayer, uncovered_pixels,
        bayer_alignment_all_ok, stitch_order, tile_stats,
        overlap_max_abs_diff, overlap_samples_total,
    )


def _extract_measured_shift_px(seam):
    """Return best 1-px-resolution [dx, dy] shift estimate for a failed seam."""
    sig = seam.get("shift_significance")
    if isinstance(sig, dict) and isinstance(sig.get("refined_shift_px"), list) and len(sig["refined_shift_px"]) == 2:
        return [int(sig["refined_shift_px"][0]), int(sig["refined_shift_px"][1])]
    bs = seam.get("best_shift") or {}
    dx, dy = int(bs.get("dx", 0)), int(bs.get("dy", 0))
    if dx == 0 and dy == 0:
        sp = seam.get("subpixel_peak") or {}
        fb = sp.get("fine_1px_best")
        if isinstance(fb, list) and len(fb) == 2:
            return [int(fb[0]), int(fb[1])]
    return [dx, dy]


def _build_fail_diagnostic_preview(canvas, cw, ch, fail_details, out, gamma=2.2, preview_scale=4, jpg_quality=88):
    """Generate a clearly stamped FAILED diagnostic preview JPG (never full-res RAW/PNG)."""
    prev_w, prev_h = max(2, cw // preview_scale), max(2, ch // preview_scale)
    bgr8, demosaic_meta = _demosaic_srggb_to_bgr8(canvas, gamma=gamma)
    prev_bgr = cv2.resize(bgr8, (prev_w, prev_h), interpolation=cv2.INTER_AREA)
    del bgr8

    # High-contrast red diagnostic banner so this image can NEVER be mistaken for a valid stitch
    banner_h = min(prev_h // 4, max(72, prev_h // 16))
    cv2.rectangle(prev_bgr, (0, 0), (prev_w, banner_h), (20, 20, 185), thickness=-1)
    line1 = "REGISTRATION FAILED - DIAGNOSTIC PREVIEW ONLY (DO NOT USE AS COMPLETED STITCH)"
    seam_parts = [
        "%s-%s:(%d,%d)px" % (fl["pair"][0][-5:], fl["pair"][1][-5:], fl["measured_shift_px"][0], fl["measured_shift_px"][1])
        for fl in fail_details[:6]
    ]
    line2 = "Failed seams (%d): %s" % (len(fail_details), ", ".join(seam_parts))
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale1 = max(0.55, min(1.0, prev_w / 1900.0))
    scale2 = max(0.45, min(0.85, prev_w / 2200.0))
    cv2.putText(prev_bgr, line1, (16, int(banner_h * 0.42)), font, scale1, (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(prev_bgr, line2, (16, int(banner_h * 0.82)), font, scale2, (230, 255, 255), 1, cv2.LINE_AA)

    jpg_name = "FAILED_DIAGNOSTIC_PREVIEW_DO_NOT_USE_%dx%d.jpg" % (prev_w, prev_h)
    jpg_path = out / jpg_name
    ok_jpg, jpg_buf = cv2.imencode(".jpg", prev_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpg_quality)])
    if not ok_jpg:
        raise RuntimeError("cv2.imencode failed for diagnostic preview JPG")
    jpg_path.write_bytes(jpg_buf.tobytes())
    del jpg_buf, prev_bgr

    chk_jpg = cv2.imread(str(jpg_path), cv2.IMREAD_UNCHANGED)
    if chk_jpg is None or chk_jpg.shape != (prev_h, prev_w, 3):
        raise RuntimeError("diagnostic preview JPG readback shape mismatch")
    del chk_jpg

    return {
        "file": jpg_name,
        "path": str(jpg_path),
        "bytes": jpg_path.stat().st_size,
        "width": prev_w,
        "height": prev_h,
        "sha256": _sha256_file(jpg_path),
        "label_ko": "정합 실패, 참고용(완성본 아님)",
    }, demosaic_meta


# --- Sub-pixel correction, tried only after a FAIL verdict ---
ALIGN_BLOCK = 96  # px along the seam
ALIGN_SIGMA = 1.8  # px, smoothing of the green plane before measuring
ALIGN_MAX_SD = 0.125  # px, a direction counts as measured only when its own error is this small
ALIGN_MODEL_SD = 0.1  # px, scatter of good blocks that no tile model explains
ALIGN_MAX_RESIDUAL = 0.5  # px, same limit as verify_tiles.py --max-subpx
ALIGN_MAX_FIT_SD = 0.25  # px, so that two sigma stay within ALIGN_MAX_RESIDUAL
ALIGN_MAX_CORRECTION = 3.0  # px between neighbouring tiles
ALIGN_MAX_MISMATCH = 3.0  # residual / sensor noise; good captures stay below 2.5, a moved object gave 4.9
CORRECTED_PREFIX = "stitched_corrected_subpixel"
MODEL_KO = {"translation": "이동만", "rigid": "이동 + 회전", "similarity": "이동 + 회전 + 배율"}


def _smooth_green(img, sigma):
    mask = np.zeros(img.shape, np.float32)
    mask[0::2, 1::2] = mask[1::2, 0::2] = 1
    return cv2.GaussianBlur(img * mask, (0, 0), sigma) / cv2.GaussianBlur(mask, (0, 0), sigma)


def _block_residual(a, b, shift, sigma):
    """Zero-mean difference of a(x) and b(x + shift), with the b gradients. Skips a 6 px border."""
    h, w = a.shape
    yy, xx = np.mgrid[6:h - 6, 6:w - 6].astype(np.float32)
    mx, my = xx + np.float32(shift[0]), yy + np.float32(shift[1])
    ga, gb = _smooth_green(a, sigma)[6:-6, 6:-6], _smooth_green(b, sigma)
    gy, gx = np.gradient(gb)
    wb = cv2.remap(gb, mx, my, cv2.INTER_CUBIC)
    grad = np.stack([cv2.remap(g, mx, my, cv2.INTER_LINEAR).ravel() for g in (gx, gy)])
    diff = (ga - wb).ravel()
    return diff - diff.mean(), grad - grad.mean(axis=1, keepdims=True), ga


def _measure_block(a, b):
    """Shift of b against a, as [(unit direction, shift along it, its standard deviation)] for measurable directions."""
    d = np.zeros(2)
    for sigma in (3.0, ALIGN_SIGMA):
        for _ in range(12):
            diff, grad, ga = _block_residual(a, b, d, sigma)
            step = np.linalg.solve((grad @ grad.T).astype(np.float64) + 1e-6 * np.eye(2), grad @ diff)
            d += np.clip(step, -1, 1)
            if np.abs(d).max() > 5:
                return []
            if np.abs(step).max() < 1e-3:
                break
    diff, grad, ga = _block_residual(a, b, d, ALIGN_SIGMA)
    var = max(float(diff.var()), 1e-6)
    if var > 0.2 * float(ga.var()):  # ZNCC below about 0.9: too weak
        return []
    energy, vecs = np.linalg.eigh((grad @ grad.T).astype(np.float64))
    # Noise has gradients too; without removing them, empty blocks look measurable and lock onto noise.
    energy -= diff.size * var / (4 * ALIGN_SIGMA ** 2)
    sd = np.sqrt(4 * np.pi * ALIGN_SIGMA ** 2 * var / np.maximum(energy, 1e-9))
    return [(vecs[:, k], float(vecs[:, k] @ d), float(sd[k])) for k in (0, 1) if sd[k] <= ALIGN_MAX_SD]


def _model_basis(model, x, y, center):
    """2 x n matrix: shift at canvas point (x, y) per tile parameter (dx, dy, rotation, scale)."""
    u, v = (x - center[0]) / 1000.0, (y - center[1]) / 1000.0
    n = {"translation": 2, "rigid": 3, "similarity": 4}[model]
    return np.array([[1, 0, -v, u], [0, 1, u, v]])[:, :n]


def _seam_row(model, i, j, x, y, center, n_tiles):
    basis = _model_basis(model, x, y, center)
    n = basis.shape[1]
    row = np.zeros((2, n * n_tiles))
    row[:, j * n:(j + 1) * n] = basis
    row[:, i * n:(i + 1) * n] = -basis
    return row


def _solve_tiles(model, blocks, center, n_tiles):
    """Least squares over all tiles together. Returns (parameters, covariance)."""
    n = {"translation": 2, "rigid": 3, "similarity": 4}[model]
    # Weak prior: fixes the common offset and keeps unmeasured tiles finite (20 px; 0.17 px per 1000 px).
    normal = np.diag(np.tile(np.array([1 / 20.0, 1 / 20.0, 6.0, 6.0])[:n] ** 2, n_tiles))
    rhs = np.zeros(n * n_tiles)
    for b in blocks:
        rows = _seam_row(model, b["i"], b["j"], b["x"], b["y"], center, n_tiles)
        for vec, shift, sd in b["measured"]:
            r, weight = vec @ rows, 1.0 / (sd ** 2 + ALIGN_MODEL_SD ** 2)
            normal += weight * np.outer(r, r)
            rhs += weight * shift * r
    cov = np.linalg.inv(normal)
    return cov @ rhs, cov


def _plan_correction(loaded, seams):
    """Measure the seams, let held-out blocks choose the per-tile model, then check that one model."""
    ids = [t.get("tile_id", t["file"]) for _, _, _, _, t, _ in loaded]
    rects = [(x, y, im.shape[1], im.shape[0]) for _, _, y, x, _, im in loaded]
    center = (max(r[0] + r[2] for r in rects) / 2.0, max(r[1] + r[3] for r in rects) / 2.0)
    other = sorted({r.split("=")[0].split("(")[0] for s in seams if s["status"] == "FAIL" for r in s["reasons"] if r.startswith(("photometry_ratio", "cfa_phase_mismatch"))})
    if other:  # brightness or colour-phase failures are not something a move can fix
        return {"applied": False, "models_tried": [], "reject_reasons": ["이동이 아닌 불합격 사유가 있음: %s" % ", ".join(other)]}
    pairs, blocks = [], []
    for s in seams:
        ov = s["overlap_rect"]
        x0, y0, w, h = int(ov["x"]), int(ov["y"]), int(ov["width"]), int(ov["height"])
        if max(w, h) < 4 * ALIGN_BLOCK or min(w, h) < 32:
            continue  # corner overlaps repeat what the long seams already show
        i, j = ids.index(s["pair"][0]), ids.index(s["pair"][1])
        pairs.append((i, j, x0, y0, w, h))
        for k in range(max(w, h) // ALIGN_BLOCK):
            bx, by = (x0, y0 + k * ALIGN_BLOCK) if h > w else (x0 + k * ALIGN_BLOCK, y0)
            bw, bh = (w, ALIGN_BLOCK) if h > w else (ALIGN_BLOCK, h)
            a, b = (
                loaded[q][5][by - rects[q][1]:by - rects[q][1] + bh, bx - rects[q][0]:bx - rects[q][0] + bw].astype(np.float32)
                for q in (i, j)
            )
            blocks.append({
                "i": i, "j": j, "x": bx + bw / 2.0, "y": by + bh / 2.0, "a": a, "b": b, "measured": _measure_block(a, b),
            })
    used = [b for b in blocks if b["measured"]]
    if not used:
        return {"applied": False, "models_tried": [], "reject_reasons": ["측정할 수 있는 무늬 구간이 없음"]}

    def name(i, j):
        return "%s-%s" % (ids[i][:7], ids[j][:7])

    seam_evidence = []
    for i, j, *_ in pairs:
        dirs = [[v for v, _, _ in b["measured"]] for b in used if (b["i"], b["j"]) == (i, j)]
        across, down = (sum(any(abs(v[axis]) > 0.5 for v in d) for d in dirs) for axis in (0, 1))
        seam_evidence.append({"pair": [ids[i], ids[j]], "name": name(i, j), "blocks": len(dirs), "horizontal": across, "vertical": down})
    unmeasured = [e["name"] for e in seam_evidence if not e["blocks"]]

    tried, held_by_model = [], []
    for model in ("translation", "rigid", "similarity"):
        params, cov = _solve_tiles(model, used, center, len(ids))

        def at(i, j, x, y, p=params, c=cov):
            row = _seam_row(model, i, j, x, y, center, len(ids))
            return row @ p, row @ c @ row.T

        def worst(b, shift):
            return max(abs(m - vec @ shift) for vec, m, _ in b["measured"])

        residual = [worst(b, at(b["i"], b["j"], b["x"], b["y"])[0]) for b in used]
        held, unverifiable, held_by_block = [], 0, {}
        for k, b in enumerate(used):
            p, c = _solve_tiles(model, used[:k] + used[k + 1:], center, len(ids))
            shift, sc = at(b["i"], b["j"], b["x"], b["y"], p, c)
            if max(np.sqrt(vec @ sc @ vec) for vec, _, _ in b["measured"]) <= ALIGN_MAX_FIT_SD:
                held.append((worst(b, shift), b))
                held_by_block[k] = held[-1][0]
            else:
                unverifiable += 1
        reasons = ["직접 측정한 구간이 없는 이음새: %s" % ", ".join(unmeasured)] if unmeasured else []
        over = [(r, b) for r, b in zip(residual, used) if r > ALIGN_MAX_RESIDUAL]
        for label, rows in (("보정 후 잔차", over), ("계산에서 뺀 구간의 잔차", [h for h in held if h[0] > ALIGN_MAX_RESIDUAL])):
            if rows:
                r, b = max(rows, key=lambda q: q[0])
                reasons.append("%s가 %.1f px를 넘는 구간 %d개, 최대 %.2f px (%s, x=%d y=%d)" % (
                    label, ALIGN_MAX_RESIDUAL, len(rows), r, name(b["i"], b["j"]), b["x"], b["y"]))
        if len(held) < 0.5 * len(used):
            reasons.append("빼고 확인할 수 있는 구간이 부족함: %d개 중 %d개" % (len(used), len(held)))
        weak, largest = [], 0.0
        for i, j, x0, y0, w, h in pairs:
            line = [(x0 + w / 2.0, y0 + h * q) if h > w else (x0 + w * q, y0 + h / 2.0) for q in (0, 0.25, 0.5, 0.75, 1)]
            points = [at(i, j, x, y) for x, y in line]
            if min(np.sqrt(np.diag(c)).max() for _, c in points) > ALIGN_MAX_FIT_SD:
                weak.append(name(i, j))
            largest = max(largest, max(float(np.abs(u).max()) for u, _ in points))
        if weak or not pairs:
            reasons.append("근거가 부족해 위치를 정할 수 없는 이음새: %s" % ", ".join(weak or ["전체"]))
        elif largest > ALIGN_MAX_CORRECTION:
            reasons.append("보정량이 비정상적으로 큼: 이웃 타일 사이 %.2f px (한도 %.1f px)" % (largest, ALIGN_MAX_CORRECTION))
        # Every block, also those too weak to measure: what is left after the correction must be sensor noise.
        noise = []
        for b in blocks:
            shift = np.clip(at(b["i"], b["j"], b["x"], b["y"])[0], -5, 5)
            noise.append((float(_block_residual(b["a"], b["b"], shift, ALIGN_SIGMA)[0].var()), float(b["a"].mean())))
        noise = np.array(noise)
        level = np.maximum(noise[:, 1] - 44.0, 1.0)  # shot noise grows with signal above the 64 ADU black level
        ratio = np.sqrt(noise[:, 0] / level / max(float(np.median(noise[:, 0] / level)), 1e-9))
        if ratio.max() > ALIGN_MAX_MISMATCH:
            b = blocks[int(ratio.argmax())]
            reasons.append("보정해도 내용이 다른 구간 %d개 (잡음의 최대 %.1f배, %s, x=%d y=%d): 움직인 물체일 수 있음" % (
                int((ratio > ALIGN_MAX_MISMATCH).sum()), ratio.max(), name(b["i"], b["j"]), b["x"], b["y"]))
        tried.append({
            "model": model,
            "residual_median_px": round(float(np.median(residual)), 3),
            "residual_max_px": round(float(max(residual)), 3),
            "heldout_checked": len(held),
            "heldout_unverifiable": unverifiable,
            "heldout_max_px": round(float(max([h[0] for h in held] or [0.0])), 3),
            "heldout_rms_px": round(float(np.sqrt(np.mean([h[0] ** 2 for h in held] or [0.0]))), 3),
            "largest_neighbour_correction_px": round(largest, 3),
            "mismatch_max_x_noise": round(float(ratio.max()), 2),
            "reject_reasons": reasons,
        })
        held_by_model.append((held_by_block, params, residual))

    # Simplest model within 10 % (or 0.01 px) of the best held-out error, on blocks every model can predict.
    common = set.intersection(*[set(h[0]) for h in held_by_model])
    rms = [float(np.sqrt(np.mean([h[0][k] ** 2 for k in common] or [0.0]))) for h in held_by_model]
    for t, r in zip(tried, rms):
        t["heldout_common_rms_px"] = round(r, 3)
    best = next(k for k, r in enumerate(rms) if r <= max(1.1 * min(rms), min(rms) + 0.01))
    model, (_, params, residual) = tried[best]["model"], held_by_model[best]
    params = params.reshape(len(ids), -1)
    tiles = []
    for tid, p, (x, y, w, h) in zip(ids, params, rects):
        mid = _model_basis(model, x + w / 2.0, y + h / 2.0, center) @ p
        corners = [_model_basis(model, cx, cy, center) @ p for cx in (x, x + w) for cy in (y, y + h)]
        extra = list(p[2:]) + [0.0, 0.0]
        tiles.append({
            "tile_id": tid,
            "shift_px": [round(float(v), 3) for v in mid],
            "rotation_deg": round(float(np.degrees(extra[0] / 1000.0)), 5),
            "scale_ppm": round(float(extra[1] * 1000.0), 1),
            "max_shift_px": round(float(np.abs(corners).max()), 3),
            "params": [float(v) for v in p],
        })
    return {
        "applied": not tried[best]["reject_reasons"],
        **tried[best],
        "model_rule": "simplest model whose held-out RMS is within 10 % or 0.01 px of the best; only that model is checked for acceptance",
        "models_tried": tried,
        "blocks_total": len(blocks),
        "blocks_measured": len(used),
        "seam_evidence": seam_evidence,
        "center": list(center),
        "tiles": tiles,
        "seam_residuals": [
            {
                "pair": [ids[b["i"]], ids[b["j"]]], "x": b["x"], "y": b["y"], "residual_px": round(float(r), 3),
                "measured": [{"direction": [round(float(c), 3) for c in v], "shift_px": round(m, 3), "sd_px": round(sd, 3)} for v, m, sd in b["measured"]],
            }
            for b, r in zip(used, residual)
        ],
    }


def _render_corrected(loaded, plan, cw, ch):
    """Demosaic each tile, move it, and join the tiles at the middle of each overlap. Linear 16-bit BGR."""
    canvas = np.zeros((ch, cw, 3), np.uint16)
    rects = [(x, y, im.shape[1], im.shape[0]) for _, _, y, x, _, im in loaded]
    xs = sorted({(r[0], r[0] + r[2]) for r in rects})
    ys = sorted({(r[1], r[1] + r[3]) for r in rects})

    def cell(spans, start):
        k = [s[0] for s in spans].index(start)
        lo = (spans[k][0] + spans[k - 1][1]) // 2 if k else spans[k][0]
        return lo, (spans[k + 1][0] + spans[k][1]) // 2 if k + 1 < len(spans) else spans[k][1]

    for (_, _, y, x, _, img), tile in zip(loaded, plan["tiles"]):
        x0, x1 = cell(xs, x)
        y0, y1 = cell(ys, y)

        def source(cx, cy, p=np.array(tile["params"])):
            return np.array([cx - x, cy - y]) + _model_basis(plan["model"], cx, cy, plan["center"]) @ p

        origin = source(x0, y0)
        matrix = np.column_stack([source(x0 + 1, y0) - origin, source(x0, y0 + 1) - origin, origin])
        # Pixels just outside the outermost tiles (at most the correction itself) repeat the edge.
        canvas[y0:y1, x0:x1] = cv2.warpAffine(
            cv2.cvtColor(img, cv2.COLOR_BAYER_BG2BGR), matrix, (x1 - x0, y1 - y0),
            flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE,
        )
    return canvas


def _image_names(prefix, cw, ch, preview_scale):
    return "%s_%dx%d.png" % (prefix, cw, ch), "%s_preview_%dx%d.jpg" % (prefix, max(2, cw // preview_scale), max(2, ch // preview_scale))


def _write_png_and_preview(out, prefix, bgr8, preview_scale, jpg_quality):
    """Write the full-size PNG and preview JPG, read both back, and return their summary entries."""
    ch, cw = bgr8.shape[:2]
    prev_w, prev_h = max(2, cw // preview_scale), max(2, ch // preview_scale)
    png_name, jpg_name = _image_names(prefix, cw, ch, preview_scale)
    png_path, jpg_path = out / png_name, out / jpg_name
    ok_png, png_buf = cv2.imencode(".png", bgr8, [int(cv2.IMWRITE_PNG_COMPRESSION), 3])
    if not ok_png:
        raise RuntimeError("cv2.imencode failed for full-res PNG")
    png_path.write_bytes(png_buf.tobytes())
    del png_buf

    prev_bgr = cv2.resize(bgr8, (prev_w, prev_h), interpolation=cv2.INTER_AREA)
    ok_jpg, jpg_buf = cv2.imencode(".jpg", prev_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpg_quality)])
    if not ok_jpg:
        raise RuntimeError("cv2.imencode failed for preview JPG")
    jpg_path.write_bytes(jpg_buf.tobytes())
    del jpg_buf, prev_bgr

    # Read-back verification of actual output image dimensions
    chk_png = cv2.imread(str(png_path), cv2.IMREAD_UNCHANGED)
    if chk_png is None or chk_png.shape != (ch, cw, 3):
        raise RuntimeError("full-size PNG readback shape mismatch: %r != (%d,%d,3)" % (None if chk_png is None else chk_png.shape, ch, cw))
    del chk_png

    chk_jpg = cv2.imread(str(jpg_path), cv2.IMREAD_UNCHANGED)
    if chk_jpg is None or chk_jpg.shape != (prev_h, prev_w, 3):
        raise RuntimeError("preview JPG readback shape mismatch: %r != (%d,%d,3)" % (None if chk_jpg is None else chk_jpg.shape, prev_h, prev_w))
    del chk_jpg
    return {
        "full_png": {
            "file": png_name,
            "path": str(png_path),
            "bytes": png_path.stat().st_size,
            "width": cw,
            "height": ch,
            "sha256": _sha256_file(png_path),
        },
        "preview_jpg": {
            "file": jpg_name,
            "path": str(jpg_path),
            "bytes": jpg_path.stat().st_size,
            "width": prev_w,
            "height": prev_h,
            "sha256": _sha256_file(jpg_path),
        },
    }


def _write_corrected(out, loaded, canvas, uncovered, plan, gamma, preview_scale, jpg_quality, before):
    if uncovered:
        raise ValueError("stitched canvas has %d uncovered pixels (expected 0)" % uncovered)
    ch, cw = canvas.shape
    names = (*_image_names(CORRECTED_PREFIX, cw, ch, preview_scale), "stitch-summary.json", "stitch-summary.txt")
    bgr8, demosaic_meta = _demosaic_srggb_to_bgr8(canvas, gamma=gamma, bgr16=_render_corrected(loaded, plan, cw, ch))
    summary = {
        "stitch_status": "CORRECTED_SUBPIXEL_STITCH",
        "stitch_mode": "CORRECTED_AFTER_REGISTRATION_FAIL",
        "corrected_ko": "보정함",
        **before,
        "canvas_width": cw,
        "canvas_height": ch,
        "uncovered_pixels": uncovered,
        "correction": plan,
        "demosaic": demosaic_meta,
        "note": "Tiles were moved after demosaicing; this is not the 1:1 sensor image. No RAW is written. The FAIL verdict above is from before the correction.",
    }
    _save_all(
        out, names, lambda tmp: {"raw": None, **_write_png_and_preview(tmp, CORRECTED_PREFIX, bgr8, preview_scale, jpg_quality)},
        summary, {**before, "correction": plan}, "보정본",
    )
    return summary


def _save_all(out, names, write, summary, failed, label):
    """Write and read back in a temporary folder, then move; names[0] (the PNG) gets its final name last."""
    tmp, moved = None, []
    try:
        tmp = Path(tempfile.mkdtemp(prefix=".stitch-tmp-", dir=str(out)))
        summary["outputs"] = write(tmp)
        for entry in summary["outputs"].values():
            if entry:
                entry["path"] = str(out / entry["file"])
        _write_summaries(tmp, summary)
        for name in reversed(names):
            os.replace(str(tmp / name), str(out / name))
            moved.append(out / name)
    except Exception as err:
        for path in moved:
            path.unlink()
        reason = "%s 저장 오류 (%s: %s). 정합 판정과는 별개이며 완성본은 남기지 않았습니다." % (label, type(err).__name__, err)
        try:
            _write_summaries(out, {"stitch_status": "ABORTED_SAVE_ERROR", "stitch_mode": "SAVE_FAILED", **failed, "outputs": None, "note": reason})
        except OSError:  # the disk may be full; the exit code and message still report it
            for name in ("stitch-summary.json", "stitch-summary.txt"):
                if (out / name).exists():
                    (out / name).unlink()
        raise RuntimeError(reason) from err
    finally:
        if tmp:
            shutil.rmtree(str(tmp), ignore_errors=True)


def _write_summaries(out, summary):
    (out / "stitch-summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_text_summary(out / "stitch-summary.txt", summary)


def stitch_4x2(
    manifest_path,
    reg_report_path,
    calib_report_path,
    out_dir,
    gamma=2.2,
    preview_scale=4,
    jpg_quality=92,
):
    mpath = Path(manifest_path)
    rpath = Path(reg_report_path)
    cpath = Path(calib_report_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    reg = json.loads(rpath.read_text(encoding="utf-8"))
    calib_bytes = cpath.read_bytes()
    calib = json.loads(calib_bytes.decode("utf-8"))
    calib_sha = hashlib.sha256(calib_bytes).hexdigest()

    if calib.get("overall_verdict") != "PASS_ALL_SEAMS_EXACT_1TO1":
        raise ValueError("calib-3 report did not PASS: %r" % calib.get("overall_verdict"))
    calib_bid = calib.get("module_build_id")
    reg_bid = reg.get("module_build_id")
    if not calib_bid or not reg_bid or calib_bid != reg_bid:
        raise ValueError("calib-3 module_build_id (%r) != capture module_build_id (%r)" % (calib_bid, reg_bid))

    overall_verdict = reg.get("overall_verdict", "")
    seams = reg.get("seams", [])
    pass_seams = [s for s in seams if s.get("status") == "PASS"]
    fail_seams = [s for s in seams if s.get("status") == "FAIL"]
    inconclusive_seams = [s for s in seams if str(s.get("status", "")).startswith("INCONCLUSIVE")]

    inconclusive_details = [
        {
            "pair": s["pair"],
            "overlap_rect": s["overlap_rect"],
            "status": s["status"],
            "texture_std": [s["texture"]["std_a"], s["texture"]["std_b"]],
            "mean_g": [s["photometry"]["mean_a"], s["photometry"]["mean_b"]],
            "reasons": s["reasons"],
        }
        for s in inconclusive_seams
    ]
    fail_details = []
    for s in fail_seams:
        mshift = _extract_measured_shift_px(s)
        sig = s.get("shift_significance") or {}
        fail_details.append({
            "pair": s["pair"],
            "overlap_rect": s["overlap_rect"],
            "status": s["status"],
            "best_shift": [s["best_shift"]["dx"], s["best_shift"]["dy"]],
            "measured_shift_px": mshift,
            "subpixel_peak": [s["subpixel_peak"]["dx"], s["subpixel_peak"]["dy"]],
            "zncc_00": s["zero_shift"]["zncc"],
            "z_peak": sig.get("z_peak", s["best_shift"]["zncc"]),
            "coarse_t": sig.get("coarse_t"),
            "fine_t": sig.get("fine_t"),
            "cfa_ok": s["cfa_phase"]["phase_ok"],
            "reasons": s["reasons"],
        })

    # A corrected image left by an earlier run in this folder must not sit next to a new verdict.
    for name in _image_names(CORRECTED_PREFIX, int(manifest["width"]), int(manifest["height"]), preview_scale):
        if (out / name).exists():
            (out / name).unlink()

    # Classify stitch eligibility strictly:
    if fail_seams or overall_verdict == "FAIL_REGISTRATION_MISMATCH":
        # L1 + diagnostic preview: assemble canvas strictly for a clearly stamped FAILED
        # reference JPG; NEVER write full-res RAW/PNG and NEVER populate "outputs".
        diag_preview = None
        diag_demosaic = None
        cw_d = ch_d = uncovered_d = plan = None
        try:
            loaded = _load_tiles(mpath, manifest, reg_bid)
            (
                canvas_d, cw_d, ch_d, _, uncovered_d,
                _, _, _, _, _,
            ) = _assemble_canvas(manifest, loaded)
            plan = _plan_correction(loaded, seams)
            if plan["reject_reasons"]:
                diag_preview, diag_demosaic = _build_fail_diagnostic_preview(
                    canvas_d, cw_d, ch_d, fail_details, out,
                    gamma=gamma, preview_scale=preview_scale,
                )
                del canvas_d
        except Exception as diag_err:
            diag_preview = {"error": str(diag_err), "label_ko": "참고용 축소 이미지 생성 실패"}
        if plan and not plan["reject_reasons"]:
            return _write_corrected(
                out, loaded, canvas_d, uncovered_d, plan, gamma, preview_scale, jpg_quality,
                {
                    "registration_verdict": overall_verdict,
                    "calib_report_sha256": calib_sha,
                    "calib_module_build_id": calib_bid,
                    "capture_module_build_id": reg_bid,
                    "seams_total": len(seams),
                    "seams_pass": len(pass_seams),
                    "seams_inconclusive": len(inconclusive_seams),
                    "seams_fail": len(fail_seams),
                    "failed_seams": fail_details,
                    "inconclusive_seams": inconclusive_details,
                },
            ), 0

        failed_seams_ko = []
        for fl in fail_details:
            dx, dy = fl["measured_shift_px"]
            t_max = max(fl.get("coarse_t") or 0.0, fl.get("fine_t") or 0.0)
            failed_seams_ko.append(
                "%s vs %s: 측정 이동 (%+d, %+d) px (ZNCC 최고=%.5f / 원위치=%.5f, t=%.2f)"
                % (fl["pair"][0], fl["pair"][1], dx, dy, fl["z_peak"], fl["zncc_00"], t_max)
            )
        partial_fail = len(fail_seams) < len(seams)
        if partial_fail:
            motion_hint_ko = (
                "어긋남 원인 미확정: 동일 build-id의 calib-3 1:1 정합이 통과했고 "
                "전체 %d개 중 %d개 이음새만 어긋났으며 나머지 이음새는 정합 또는 약한 무늬 상태입니다. "
                "후보는 촬영 순서에 따라 쌓인 느린 밀림과 카메라(삼각대) 또는 피사체의 움직임이며, 이 결과만으로는 구분할 수 없습니다."
                % (len(seams), len(fail_seams))
            )
        else:
            motion_hint_ko = (
                "어긋남 원인 미확정(누적 밀림, 움직임, 좌표/초점 변동 확인 필요): 측정된 이음새 전체에서 어긋남이 감지되었습니다."
            )

        summary = {
            "stitch_status": "ABORTED_REGISTRATION_FAIL",
            "stitch_mode": "REFUSED_REGISTRATION_FAILED",
            "registration_verdict": overall_verdict,
            "canvas_width": cw_d,
            "canvas_height": ch_d,
            "uncovered_pixels": uncovered_d,
            "calib_report_sha256": calib_sha,
            "calib_module_build_id": calib_bid,
            "capture_module_build_id": reg_bid,
            "seams_total": len(seams),
            "seams_pass": len(pass_seams),
            "seams_inconclusive": len(inconclusive_seams),
            "seams_fail": len(fail_seams),
            "failed_seams": fail_details,
            "inconclusive_seams": inconclusive_details,
            "correction": plan,
            "outputs": None,
            "diagnostic_preview": diag_preview,
            "demosaic": diag_demosaic,
            "diagnostic_summary_ko": {
                "verdict_ko": "정합 실패 — 완성본 RAW/PNG 미생성, 확인용 축소 사진(정합 실패, 참고용)만 생성",
                "motion_hint_ko": motion_hint_ko,
                "failed_seams_ko": failed_seams_ko,
                "correction_refused_ko": plan["reject_reasons"] if plan else ["보정을 계산하지 못함"],
            },
            "note": (
                "Registration failed on %d seam(s); no stitched image marked as success. "
                "Diagnostic preview JPG is for failure inspection only (정합 실패, 참고용)."
                % len(fail_seams)
            ),
        }
        (out / "stitch-summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_text_summary(out / "stitch-summary.txt", summary)
        return summary, 2

    if overall_verdict == "PASS_ALL_SEAMS_EXACT_1TO1" and not inconclusive_seams:
        stitch_status = "SUCCESS_VERIFIED"
        stitch_mode = "VERIFIED_ALL_SEAMS_1TO1"
        prefix = "stitched"
        note = "All seams verified 1:1 with exact SRGGB Bayer parity."
    elif overall_verdict in ("INCONCLUSIVE_LOW_TEXTURE", "INCONCLUSIVE_1D_TEXTURE") and not fail_seams:
        stitch_status = "COORDINATE_STITCH_WITH_UNVERIFIED_SEAMS"
        stitch_mode = "COORDINATE_BASED_UNVERIFIED_SEAMS"
        prefix = "stitched_coord_unverified"
        note = (
            "Coordinate-based stitch (calib-3 1:1 PASS verified with matching build-id); "
            "the listed inconclusive seam(s) lacked sufficient 2D texture and remain UNVERIFIED."
        )
    else:
        raise ValueError("unexpected registration verdict: %r" % overall_verdict)

    (
        canvas, cw, ch, bayer, uncovered_pixels,
        bayer_alignment_all_ok, stitch_order, tile_stats,
        overlap_max_abs_diff, overlap_samples_total,
    ) = _assemble_canvas(manifest, _load_tiles(mpath, manifest, reg_bid))

    if uncovered_pixels != 0:
        raise ValueError("stitched canvas has %d uncovered pixels (expected 0)" % uncovered_pixels)

    # Seam-by-seam Bayer boundary & brightness difference audit
    seam_diagnostics = []
    max_abs_brightness_diff = 0.0
    max_rel_brightness_pct = 0.0
    all_seams_bayer_ok = bayer_alignment_all_ok

    for s in seams:
        mean_a = float(s["photometry"]["mean_a"])
        mean_b = float(s["photometry"]["mean_b"])
        abs_diff = abs(mean_a - mean_b)
        rel_pct = (100.0 * abs_diff / mean_b) if mean_b > 1e-6 else 0.0
        if abs_diff > max_abs_brightness_diff:
            max_abs_brightness_diff = abs_diff
        if rel_pct > max_rel_brightness_pct:
            max_rel_brightness_pct = rel_pct
        cfa_ok = bool(s["cfa_phase"]["phase_ok"])
        if s["status"] == "PASS" and not cfa_ok:
            all_seams_bayer_ok = False

        # Measure actual boundary step across the stitched cut line on canvas
        ov = s["overlap_rect"]
        ox, oy, ow, oh = int(ov["x"]), int(ov["y"]), int(ov["width"]), int(ov["height"])
        boundary_step_adu = None
        if ow >= 8 and oh >= 8:
            if oh > ow and ox + ow + 4 <= cw and ox + ow - 4 >= 0:
                left_strip = canvas[oy:oy + oh, ox + ow - 4:ox + ow].astype(np.float64)
                right_strip = canvas[oy:oy + oh, ox + ow:ox + ow + 4].astype(np.float64)
                boundary_step_adu = round(float(abs(left_strip.mean() - right_strip.mean())), 3)
            elif ow > oh and oy + oh + 4 <= ch and oy + oh - 4 >= 0:
                top_strip = canvas[oy + oh - 4:oy + oh, ox:ox + ow].astype(np.float64)
                bot_strip = canvas[oy + oh:oy + oh + 4, ox:ox + ow].astype(np.float64)
                boundary_step_adu = round(float(abs(top_strip.mean() - bot_strip.mean())), 3)

        seam_diagnostics.append({
            "pair": s["pair"],
            "status": s["status"],
            "overlap_rect": ov,
            "bayer_cfa_phase_ok": cfa_ok,
            "raw_00_mae": s["cfa_phase"]["raw_00_mae"],
            "raw_h1_mae": s["cfa_phase"]["raw_h1_mae"],
            "raw_v1_mae": s["cfa_phase"]["raw_v1_mae"],
            "mean_g_a": round(mean_a, 3),
            "mean_g_b": round(mean_b, 3),
            "brightness_ratio": s["photometry"]["ratio"],
            "brightness_abs_diff_adu": round(abs_diff, 3),
            "brightness_rel_diff_pct": round(rel_pct, 3),
            "overlap_mae_adu": s["zero_shift"]["mae"],
            "boundary_step_adu": boundary_step_adu,
            "reasons": s["reasons"],
        })

    # Write outputs: RAW (16-bit LE), full-resolution color PNG, downscaled preview JPG
    raw_name = "%s_%dx%d_rg10_le16.raw" % (prefix, cw, ch)

    def write(tmp):
        raw_path = tmp / raw_name
        raw_bytes = canvas.astype("<u2", copy=False).tobytes()
        raw_path.write_bytes(raw_bytes)
        if raw_path.stat().st_size != cw * ch * 2:
            raise RuntimeError("written RAW size %d != expected %d" % (raw_path.stat().st_size, cw * ch * 2))
        raw = {
            "file": raw_name, "path": None, "bytes": len(raw_bytes), "width": cw, "height": ch,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        del raw_bytes
        return {"raw": raw, **_write_png_and_preview(tmp, prefix, bgr8, preview_scale, jpg_quality)}

    bgr8, demosaic_meta = _demosaic_srggb_to_bgr8(canvas, gamma=gamma)

    # Korean explanation for coordinate-based unverified seams (normal on real scenes with plain corners/1D areas)
    unverified_summary_ko = None
    if stitch_status == "COORDINATE_STITCH_WITH_UNVERIFIED_SEAMS":
        inc_lines_ko = []
        for inc in inconclusive_details:
            ax_note = "양축(무늬/SNR 부족)"
            for r_txt in inc.get("reasons", []):
                # Per-axis margins mean nothing when texture/SNR itself is too low.
                if inc["status"] == "INCONCLUSIVE_1D_TEXTURE" and r_txt.startswith("1d_or_low_axis_sharpness:"):
                    # Parse h_margin and v_margin to report which axis lacked sharpness
                    try:
                        body = r_txt.split(":", 1)[1].split("_lt_")[0]
                        kv = dict(part.split("=", 1) for part in body.split(","))
                        hm_v = float(kv.get("h_margin", "1"))
                        vm_v = float(kv.get("v_margin", "1"))
                        if hm_v < 0.001 and vm_v < 0.001:
                            ax_note = "가로·세로 양축 선명도 부족"
                        elif hm_v < 0.001:
                            ax_note = "가로 방향 확인 불가(1D 무늬)"
                        elif vm_v < 0.001:
                            ax_note = "세로 방향 확인 불가(1D 무늬)"
                    except Exception:
                        ax_note = "한 방향 선명도 부족(1D)"
                    break
            ov_r = inc["overlap_rect"]
            inc_lines_ko.append(
                "%s vs %s (%dx%d): %s — %s"
                % (inc["pair"][0], inc["pair"][1], ov_r["width"], ov_r["height"], ax_note, inc["status"])
            )
        unverified_summary_ko = {
            "verdict_ko": (
                "좌표 기준 합성 완료(어긋남 FAIL 0건, 동일 build-id calib-3 1:1 통과 근거) — "
                "일반 정지 장면에서는 64x64 모서리 6곳이나 단방향 무늬 구간의 판정 불가(INCONCLUSIVE)가 "
                "정상 촬영에서도 흔히 나타나며, 아래 미검증 이음새는 결과 이미지에서 육안으로 확인하세요."
            ),
            "unverified_seams_ko": inc_lines_ko,
        }

    summary = {
        "stitch_status": stitch_status,
        "stitch_mode": stitch_mode,
        "registration_verdict": overall_verdict,
        "canvas_width": cw,
        "canvas_height": ch,
        "uncovered_pixels": uncovered_pixels,
        "bayer": bayer,
        "placement_rule": "row_major_first_write_even_bayer_origin",
        "bayer_alignment_all_tiles_ok": bayer_alignment_all_ok,
        "bayer_phase_preserved_across_verified_seams": all_seams_bayer_ok,
        "calib_report_sha256": calib_sha,
        "calib_module_build_id": calib_bid,
        "capture_module_build_id": reg_bid,
        "seams_total": len(seams),
        "seams_pass": len(pass_seams),
        "seams_inconclusive": len(inconclusive_seams),
        "seams_fail": len(fail_seams),
        "inconclusive_seams": inconclusive_details,
        "unverified_summary_ko": unverified_summary_ko,
        "failed_seams": fail_details,
        "overlap_samples_total": overlap_samples_total,
        "overlap_max_abs_diff_adu": overlap_max_abs_diff,
        "max_seam_brightness_abs_diff_adu": round(max_abs_brightness_diff, 3),
        "max_seam_brightness_rel_diff_pct": round(max_rel_brightness_pct, 3),
        "demosaic": demosaic_meta,
        "stitch_order": stitch_order,
        "tiles": tile_stats,
        "seams": seam_diagnostics,
        "outputs": None,
        "note": note,
    }
    names = (*_image_names(prefix, cw, ch, preview_scale), raw_name, "stitch-summary.json", "stitch-summary.txt")
    before = {k: summary[k] for k in (
        "registration_verdict", "calib_module_build_id", "capture_module_build_id",
        "seams_total", "seams_pass", "seams_inconclusive", "seams_fail",
    )}
    _save_all(out, names, write, summary, before, "합성 결과")
    return summary, 0


def _write_text_summary(path, s):
    lines = [
        "STITCH_STATUS=%s" % s["stitch_status"],
        "STITCH_MODE=%s" % s["stitch_mode"],
        "REGISTRATION_VERDICT=%s" % s["registration_verdict"],
        "BUILD_ID_MATCH=calib:%s == capture:%s" % (s["calib_module_build_id"], s["capture_module_build_id"]),
        "SEAMS=total:%d pass:%d inconclusive:%d fail:%d" % (
            s["seams_total"], s["seams_pass"], s["seams_inconclusive"], s["seams_fail"]
        ),
    ]
    if s.get("canvas_width") is not None and s.get("bayer") is not None:
        lines.append("CANVAS=%dx%d uncovered_pixels=%d bayer=%s bayer_parity_ok=%s" % (
            s["canvas_width"], s["canvas_height"], s["uncovered_pixels"],
            s["bayer"], s["bayer_phase_preserved_across_verified_seams"],
        ))
        lines.append("BRIGHTNESS_DIFF=max_abs:%.3f_ADU max_rel:%.3f%% overlap_max_abs:%d_ADU" % (
            s["max_seam_brightness_abs_diff_adu"],
            s["max_seam_brightness_rel_diff_pct"],
            s["overlap_max_abs_diff_adu"],
        ))
    if s.get("inconclusive_seams"):
        lines.append("UNVERIFIED_INCONCLUSIVE_SEAMS:")
        for inc in s["inconclusive_seams"]:
            lines.append("  - %s vs %s: %s std=%s meanG=%s reasons=%s" % (
                inc["pair"][0], inc["pair"][1], inc["status"],
                inc["texture_std"], inc["mean_g"], ";".join(inc["reasons"]),
            ))
    if s.get("failed_seams"):
        lines.append("FAILED_SEAMS:")
        for fl in s["failed_seams"]:
            lines.append("  - %s vs %s: measured_shift=%spx best_shift=%s subpx=%s cfa_ok=%s reasons=%s" % (
                fl["pair"][0], fl["pair"][1], fl.get("measured_shift_px"), fl["best_shift"],
                fl["subpixel_peak"], fl["cfa_ok"], ";".join(fl["reasons"]),
            ))
    if s.get("diagnostic_preview") and s["diagnostic_preview"].get("file"):
        dp = s["diagnostic_preview"]
        lines.append("DIAGNOSTIC_PREVIEW=%s (%d B, %dx%d) [%s]" % (
            dp["file"], dp["bytes"], dp["width"], dp["height"], dp.get("label_ko", "정합 실패, 참고용"),
        ))
    if s.get("diagnostic_summary_ko"):
        ko = s["diagnostic_summary_ko"]
        lines.append("")
        lines.append("[정합 실패 요약 (한국어)]")
        lines.append("- 판정: %s" % ko["verdict_ko"])
        for fs_line in ko.get("failed_seams_ko", []):
            lines.append("  * %s" % fs_line)
        lines.append("- 원인 추정: %s" % ko["motion_hint_ko"])
        lines.append("- 소수점 보정도 거부됨:")
        for r_line in ko["correction_refused_ko"]:
            lines.append("  * %s" % r_line)
    if s.get("unverified_summary_ko"):
        uko = s["unverified_summary_ko"]
        lines.append("")
        lines.append("[좌표 기준 합성 요약 (한국어)]")
        lines.append("- 판정: %s" % uko["verdict_ko"])
        for u_line in uko.get("unverified_seams_ko", []):
            lines.append("  * %s" % u_line)
    if s.get("stitch_status") == "CORRECTED_SUBPIXEL_STITCH":
        c = s["correction"]
        lines.append("")
        lines.append("[보정함: 소수점 이동 보정 합성 요약 (한국어)]")
        lines.append("- 보정 전 판정: %s (FAIL 이음새 %d곳). 보정해도 이 판정은 바뀌지 않습니다." % (s["registration_verdict"], s["seams_fail"]))
        lines.append("- 모델: %s" % MODEL_KO[c["model"]])
        lines.append("- 측정 구간 %d개의 보정 후 잔차: 중앙값 %.2f px, 최대 %.2f px (기준 %.1f px)" % (
            c["blocks_measured"], c["residual_median_px"], c["residual_max_px"], ALIGN_MAX_RESIDUAL))
        lines.append("- 계산에서 뺀 구간으로 확인한 잔차: %d개, 최대 %.2f px. 빼면 위치를 정할 수 없어 확인하지 못한 구간: %d개" % (
            c["heldout_checked"], c["heldout_max_px"], c["heldout_unverifiable"]))
        for e in c["seam_evidence"]:
            if min(e["horizontal"], e["vertical"]) < 2:
                lines.append("- 근거가 약한 이음새(눈으로 확인): %s, 가로 근거 %d개, 세로 근거 %d개%s" % (
                    e["name"], e["horizontal"], e["vertical"], "" if min(e["horizontal"], e["vertical"]) else " (0개인 방향은 미검증)"))
        lines.append("- 제한: 작고 흐린 물체가 움직이면 찾지 못할 수 있습니다. 무늬 없는 어두운 곳의 위치는 확인되지 않습니다.")
        for t in c["tiles"]:
            lines.append("  * %s 보정함: 가로 %+.2f, 세로 %+.2f px, 회전 %+.4f도, 배율 %+.0f ppm (타일 안 최대 이동 %.2f px)" % (
                t["tile_id"], t["shift_px"][0], t["shift_px"][1], t["rotation_deg"], t["scale_ppm"], t["max_shift_px"]))
    if s.get("outputs"):
        o = s["outputs"]
        if o["raw"]:
            lines.append("OUT_RAW=%s (%d B, %dx%d)" % (o["raw"]["file"], o["raw"]["bytes"], o["raw"]["width"], o["raw"]["height"]))
        lines.append("OUT_PNG=%s (%d B, %dx%d)" % (o["full_png"]["file"], o["full_png"]["bytes"], o["full_png"]["width"], o["full_png"]["height"]))
        lines.append("OUT_JPG=%s (%d B, %dx%d)" % (o["preview_jpg"]["file"], o["preview_jpg"]["bytes"], o["preview_jpg"]["width"], o["preview_jpg"]["height"]))
    lines.append("NOTE=%s" % s["note"])
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("manifest", help="Path to 4x2 manifest.json (or manifest.validated.json)")
    ap.add_argument("--registration-report", required=True, help="Path to verify_tiles.py registration-report.json")
    ap.add_argument("--calib-report", required=True, help="Path to passed calib-3 registration-report.json")
    ap.add_argument("--out-dir", required=True, help="Output directory for stitched RAW, PNG, preview JPG, and summary")
    ap.add_argument("--gamma", type=float, default=2.2, help="Gamma for color PNG/JPG (default: 2.2)")
    ap.add_argument("--preview-scale", type=int, default=4, help="Downscale factor for preview JPG (default: 4)")
    ap.add_argument("--quality", type=int, default=92, help="JPEG quality (default: 92)")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        summary, rc = stitch_4x2(
            args.manifest,
            args.registration_report,
            args.calib_report,
            args.out_dir,
            gamma=args.gamma,
            preview_scale=args.preview_scale,
            jpg_quality=args.quality,
        )
    except (ValueError, KeyError, OSError, RuntimeError, MemoryError, cv2.error) as e:
        print("TILES_STITCH=STOP:%s" % e, file=sys.stderr)
        return 1
    print(json.dumps({
        "stitch_status": summary["stitch_status"],
        "stitch_mode": summary["stitch_mode"],
        "registration_verdict": summary["registration_verdict"],
        "seams": {
            "total": summary["seams_total"],
            "pass": summary["seams_pass"],
            "inconclusive": summary["seams_inconclusive"],
            "fail": summary["seams_fail"],
        },
        "canvas": [summary.get("canvas_width"), summary.get("canvas_height")],
        "uncovered_pixels": summary.get("uncovered_pixels"),
        "bayer_phase_preserved": summary.get("bayer_phase_preserved_across_verified_seams"),
        "max_seam_brightness_abs_diff_adu": summary.get("max_seam_brightness_abs_diff_adu"),
        "max_seam_brightness_rel_diff_pct": summary.get("max_seam_brightness_rel_diff_pct"),
        "outputs": summary.get("outputs"),
        "diagnostic_preview": summary.get("diagnostic_preview"),
    }, indent=2, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

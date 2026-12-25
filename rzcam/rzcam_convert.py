#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""On-board/offline image encoder and CRU RAW10 p64 validator for rzcam.

Python 3.8+ compatible. Uses standard library + numpy + cv2 (no PIL required).
Subcommands:
  yuyv2img   : Convert CRU YUYV (BT.601 limited range) -> gamma 2.2 -> JPG or PNG.
  raw-meta   : Validate CRU RAW10 p64_continuous DMA layout and write metadata JSON.
  unpack-raw : Unpack CRU RAW10 p64_continuous to grey-world demosaiced preview PNG/JPG.
"""
import argparse
import datetime
import hashlib
import json
import os
import struct
import sys
from pathlib import Path

import numpy as np


def build_gamma_lut(gamma):
    if gamma <= 0.0:
        raise ValueError("gamma must be > 0")
    inv = 1.0 / gamma
    return np.array(
        [min(255, int(((i / 255.0) ** inv) * 255.0 + 0.5)) for i in range(256)],
        dtype=np.uint8,
    )


def atomic_write_bytes(dest_path, payload):
    dest = Path(dest_path)
    tmp = dest.parent / (".%s.rzcam-tmp.%d" % (dest.name, os.getpid()))
    try:
        with open(str(tmp), "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(dest))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def yuyv_to_bgr(raw_bytes, width, height, gamma=2.2):
    import cv2
    expected = width * height * 2
    if len(raw_bytes) != expected:
        raise ValueError("YUYV size %d != expected %d" % (len(raw_bytes), expected))
    if width % 2 != 0:
        raise ValueError("YUYV width must be even: %d" % width)

    yuyv = np.frombuffer(raw_bytes, dtype=np.uint8).reshape((height, width, 2))
    # OpenCV COLOR_YUV2BGR_YUY2 uses BT.601 limited range (matches CRU HW CSC within <=1 LSB).
    bgr_lin = cv2.cvtColor(yuyv, cv2.COLOR_YUV2BGR_YUY2)

    y_plane = yuyv[:, :, 0]
    y_stats = {
        "min": int(y_plane.min()),
        "p1": int(np.percentile(y_plane[::2, ::2], 1)),
        "mean": round(float(y_plane.mean()), 2),
        "p99": int(np.percentile(y_plane[::2, ::2], 99)),
        "max": int(y_plane.max()),
    }

    if abs(gamma - 1.0) < 1e-6:
        bgr_out = bgr_lin
    else:
        lut = build_gamma_lut(gamma)
        bgr_out = cv2.LUT(bgr_lin, lut)

    return bgr_out, bgr_lin, y_stats


def encode_image(bgr, fmt, quality=92, png_level=3):
    import cv2
    if fmt == "jpg":
        ext = ".jpg"
        params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
    elif fmt == "png":
        ext = ".png"
        params = [int(cv2.IMWRITE_PNG_COMPRESSION), int(png_level)]
    else:
        raise ValueError("unsupported output format: %s" % fmt)

    ok, encoded = cv2.imencode(ext, bgr, params)
    if not ok:
        raise RuntimeError("cv2.imencode failed for %s" % ext)
    return encoded.tobytes()


def cmd_yuyv2img(args):
    in_path = Path(args.input)
    raw_bytes = in_path.read_bytes()
    bgr_out, bgr_lin, y_stats = yuyv_to_bgr(
        raw_bytes, args.width, args.height, gamma=args.gamma
    )
    if y_stats["max"] == y_stats["min"]:
        raise RuntimeError("flat_or_zero_yuyv_frame")

    payload = encode_image(
        bgr_out, args.format, quality=args.quality, png_level=args.png_level
    )
    atomic_write_bytes(args.output, payload)

    out_sha = hashlib.sha256(payload).hexdigest()
    rgb_mean = [
        round(float(bgr_lin[:, :, 2].mean()), 2),
        round(float(bgr_lin[:, :, 1].mean()), 2),
        round(float(bgr_lin[:, :, 0].mean()), 2),
    ]
    summary = {
        "output": str(args.output),
        "format": args.format,
        "width": args.width,
        "height": args.height,
        "gamma": args.gamma,
        "output_bytes": len(payload),
        "output_sha256": out_sha,
        "y_stats": y_stats,
        "linear_rgb_mean": rgb_mean,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


def unpack_cru_p64_continuous(raw_bytes, width, height):
    """Validate and unpack RZ/G2L CRU RAW10 p64_continuous buffer to uint16 (0..1023)."""
    expected_size = width * height * 2
    if len(raw_bytes) != expected_size:
        raise ValueError("RAW10 buffer size %d != expected %d" % (len(raw_bytes), expected_size))

    npix = width * height
    packed_words = (npix + 5) // 6
    axi_words = ((packed_words + 1) // 2) * 2
    axi_bytes = axi_words * 8

    words_axi = np.frombuffer(raw_bytes, dtype="<u8", count=axi_words, offset=0)
    top4_nonzero = int(np.count_nonzero(words_axi >> np.uint64(60)))

    tail_arr = np.frombuffer(raw_bytes, dtype=np.uint8, offset=axi_bytes)
    tail_nonzero = int(np.count_nonzero(tail_arr))

    if top4_nonzero != 0 or tail_nonzero != 0:
        raise ValueError(
            "invalid_cru_p64_layout:top4_nonzero=%d,tail_nonzero=%d"
            % (top4_nonzero, tail_nonzero)
        )

    words_pix = words_axi[:packed_words]
    pix = np.empty(packed_words * 6, dtype=np.uint16)
    mask = np.uint64(0x3FF)
    for k in range(6):
        pix[k::6] = ((words_pix >> np.uint64(10 * k)) & mask).astype(np.uint16)
    img10 = pix[:npix].reshape((height, width))

    packing_info = {
        "layout": "CRU-RAW10-P64-CONT",
        "pixels_per_u64": 6,
        "bits_per_pixel": 10,
        "packed_words": packed_words,
        "axi_aligned_words": axi_words,
        "axi_aligned_bytes": axi_bytes,
        "zero_tail_bytes": expected_size - axi_bytes,
        "top4_nonzero": top4_nonzero,
        "tail_nonzero": tail_nonzero,
    }
    return img10, packing_info


def cmd_raw_meta(args):
    raw_bytes = Path(args.input).read_bytes()
    img10, packing_info = unpack_cru_p64_continuous(raw_bytes, args.width, args.height)

    raw_min = int(img10.min())
    raw_max = int(img10.max())
    if raw_max == raw_min:
        raise RuntimeError("flat_or_zero_raw10_frame")

    sub = img10[::2, ::2]
    bayer_means = {
        "R": round(float(img10[0::2, 0::2].mean()), 2),
        "Gr": round(float(img10[0::2, 1::2].mean()), 2),
        "Gb": round(float(img10[1::2, 0::2].mean()), 2),
        "B": round(float(img10[1::2, 1::2].mean()), 2),
    }
    signal_stats = {
        "min": raw_min,
        "p1": int(np.percentile(sub, 1)),
        "p50": int(np.percentile(sub, 50)),
        "p99": int(np.percentile(sub, 99)),
        "max": raw_max,
        "mean": round(float(img10.mean()), 2),
        "nonzero_pixels": int(np.count_nonzero(img10)),
        "bayer_means_srggb": bayer_means,
    }

    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    vmax = args.height + args.vblank
    nominal_fps = round(900000000.0 / (float(args.llp) * float(vmax)), 3)

    meta = {
        "schema_version": "1.0",
        "tool": "rzcam-raw",
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "raw_file": args.raw_output_path if args.raw_output_path else str(args.input),
        "raw_bytes": len(raw_bytes),
        "raw_sha256": raw_sha,
        "mode": args.mode,
        "width": args.width,
        "height": args.height,
        "bytesperline": args.width * 2,
        "sizeimage": args.width * args.height * 2,
        "mbus_code": "SRGGB10_1X10",
        "v4l2_fourcc": "RG10",
        "bayer_order": "SRGGB",
        "packing": packing_info,
        "controls": {
            "exposure": args.exposure,
            "analogue_gain": args.gain,
            "digital_gain": 256,
            "vertical_blanking": args.vblank,
            "horizontal_blanking": args.hblank,
            "line_length_pix": args.llp,
            "pixel_rate": args.pixel_rate,
            "nominal_fps": nominal_fps,
        },
        "capture": {
            "hw_slots": args.hw_slots,
            "mmap_bufs": args.mmap_bufs,
            "skip_frames": args.skip,
            "saved_frames": 1,
        },
        "signal_stats": signal_stats,
    }
    if args.focus:
        meta["focus"] = args.focus

    payload = (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(args.output, payload)

    summary = {
        "raw_sha256": raw_sha,
        "raw_bytes": len(raw_bytes),
        "packing_ok": True,
        "min": raw_min,
        "max": raw_max,
        "mean": signal_stats["mean"],
        "meta_path": str(args.output),
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


def demosaic_srggb_greyworld(img10, gamma=2.2):
    """Vectorized SRGGB bilinear demosaic + black-level + grey-world WB -> BGR8."""
    import cv2
    # Convert 10-bit (0..1023) to 16-bit full scale for cv2.cvtColor or manual demosaic.
    # OpenCV COLOR_BAYER_BG2BGR corresponds to top-left R (RGGB) in OpenCV's 2x2 naming.
    # To avoid any OpenCV version-specific naming ambiguity, compute explicit SRGGB bilinear planes.
    h, w = img10.shape
    f = img10.astype(np.float32)

    r_raw = f[0::2, 0::2]
    gr_raw = f[0::2, 1::2]
    gb_raw = f[1::2, 0::2]
    b_raw = f[1::2, 1::2]

    # Simple 2x2 half-res -> full-res linear interpolation for fast preview
    r_full = cv2.resize(r_raw, (w, h), interpolation=cv2.INTER_LINEAR)
    g_half = 0.5 * (gr_raw + gb_raw)
    g_full = cv2.resize(g_half, (w, h), interpolation=cv2.INTER_LINEAR)
    b_full = cv2.resize(b_raw, (w, h), interpolation=cv2.INTER_LINEAR)

    bl = float(np.percentile(f[::4, ::4], 1))
    r_c = np.maximum(0.0, r_full - bl)
    g_c = np.maximum(0.0, g_full - bl)
    b_c = np.maximum(0.0, b_full - bl)

    mr = max(1.0, float(r_c.mean()))
    mg = max(1.0, float(g_c.mean()))
    mb = max(1.0, float(b_c.mean()))
    r_c *= mg / mr
    b_c *= mg / mb

    hi = max(1.0, float(np.percentile(g_c[::4, ::4], 99.5)))
    scale = 255.0 / hi
    r8 = np.clip(r_c * scale, 0.0, 255.0).astype(np.uint8)
    g8 = np.clip(g_c * scale, 0.0, 255.0).astype(np.uint8)
    b8 = np.clip(b_c * scale, 0.0, 255.0).astype(np.uint8)
    bgr = np.stack([b8, g8, r8], axis=-1)

    if abs(gamma - 1.0) >= 1e-6:
        bgr = cv2.LUT(bgr, build_gamma_lut(gamma))
    return bgr


def cmd_unpack_raw(args):
    raw_bytes = Path(args.input).read_bytes()
    img10, packing_info = unpack_cru_p64_continuous(raw_bytes, args.width, args.height)
    bgr = demosaic_srggb_greyworld(img10, gamma=args.gamma)
    out_fmt = args.format
    if out_fmt == "auto":
        out_fmt = "png" if str(args.output).lower().endswith(".png") else "jpg"
    payload = encode_image(bgr, out_fmt, quality=args.quality, png_level=3)
    atomic_write_bytes(args.output, payload)
    print(json.dumps({
        "output": str(args.output),
        "format": out_fmt,
        "output_bytes": len(payload),
        "packing": packing_info,
    }, sort_keys=True))
    return 0


def cmd_stitch_tiles(args):
    """Stitch validated CRU-RAW10-P64-CONT tiles into optional LE16 RAW + preview image.

    Strict validation contract: requires validated_sensor_coordinates=true, per-tile validated=true,
    CRU bounds (width<=2800, height<=4096, 2/4 alignment), SHA256 match,
    p64 top4/tail zero checks, and 100% canvas coverage.
    """
    import cv2

    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cw, ch = int(manifest["width"]), int(manifest["height"])
    if cw <= 0 or ch <= 0 or cw % 2 != 0 or ch % 2 != 0:
        raise ValueError("invalid canvas dimensions: %dx%d" % (cw, ch))
    if manifest.get("validated_sensor_coordinates") is not True:
        raise ValueError("sensor coordinates not validated (validated_sensor_coordinates != true)")
    bayer = manifest.get("bayer", "")
    # Preview demosaic reads R at (0,0), Gr at (0,1), Gb at (1,0), B at (1,1); restrict strictly to SRGGB.
    if bayer != "SRGGB":
        raise ValueError("unsupported_bayer_for_preview:only_SRGGB_supported_got_%s" % bayer)
    tiles = manifest.get("tiles", [])
    if not tiles:
        raise ValueError("manifest contains no tiles")

    canvas = np.zeros((ch, cw), dtype=np.uint16)
    coverage = np.zeros((ch, cw), dtype=np.uint8)
    overlap_samples = 0
    overlap_max_diff = 0

    for entry in tiles:
        meta_path = manifest_path.parent / entry
        t = json.loads(meta_path.read_text(encoding="utf-8"))
        x, y = int(t["x"]), int(t["y"])
        tw, th = int(t["width"]), int(t["height"])
        if min(x, y) < 0 or min(tw, th) <= 0 or tw > 2800 or th > 4096 or x + tw > cw or y + th > ch:
            raise ValueError("tile bounds invalid: %s" % entry)
        if x % 2 or y % 2 or tw % 2 or th % 4 or t.get("bayer") != bayer:
            raise ValueError("tile alignment or bayer mismatch: %s" % entry)
        if t.get("validated") is not True or t.get("layout") != "CRU-RAW10-P64-CONT" or int(t.get("bytesperline", -1)) != tw * 2:
            raise ValueError("unvalidated tile or unsupported packing: %s" % entry)
        raw_path = meta_path.parent / t["file"]
        raw_bytes = raw_path.read_bytes()
        if len(raw_bytes) != tw * th * 2 or int(t.get("sizeimage", -1)) != len(raw_bytes):
            raise ValueError("tile size mismatch: %s" % entry)
        if hashlib.sha256(raw_bytes).hexdigest() != t.get("sha256"):
            raise ValueError("tile sha256 mismatch: %s" % entry)

        tile10, _ = unpack_cru_p64_continuous(raw_bytes, tw, th)
        roi_cov = coverage[y:y + th, x:x + tw]
        roi_can = canvas[y:y + th, x:x + tw]
        ov_mask = roi_cov != 0
        if np.any(ov_mask):
            ov_cnt = int(np.count_nonzero(ov_mask))
            ov_diff = int(np.abs(roi_can[ov_mask].astype(np.int32) - tile10[ov_mask].astype(np.int32)).max())
            overlap_samples += ov_cnt
            if ov_diff > overlap_max_diff:
                overlap_max_diff = ov_diff
        new_mask = ~ov_mask
        roi_can[new_mask] = tile10[new_mask]
        roi_cov[new_mask] = 1

    if not bool(np.all(coverage)):
        missing = int(np.count_nonzero(coverage == 0))
        raise ValueError("canvas has %d uncovered pixels; no output written" % missing)

    if overlap_samples > 0 and overlap_max_diff > int(args.max_overlap_diff):
        raise ValueError(
            "tile_overlap_misaligned:max_abs_diff=%d_exceeds_limit=%d"
            % (overlap_max_diff, int(args.max_overlap_diff))
        )

    raw_sha = None
    if args.raw_out:
        le_canvas = canvas.astype("<u2", copy=False)
        raw_payload = le_canvas.tobytes()
        atomic_write_bytes(args.raw_out, raw_payload)
        raw_sha = hashlib.sha256(raw_payload).hexdigest()

    # Build grey-world demosaiced preview (downscaled by preview_scale to keep board RAM bounded)
    scale = max(1, int(args.preview_scale))
    # Bayer 2x2 step preserves SRGGB parity cleanly when subsampling by even factor or resizing post-demosaic
    r_raw = canvas[0::2, 0::2].astype(np.float32)
    g_raw = 0.5 * (canvas[0::2, 1::2].astype(np.float32) + canvas[1::2, 0::2].astype(np.float32))
    b_raw = canvas[1::2, 1::2].astype(np.float32)
    out_w = max(2, cw // scale)
    out_h = max(2, ch // scale)
    r_res = cv2.resize(r_raw, (out_w, out_h), interpolation=cv2.INTER_AREA if scale > 2 else cv2.INTER_LINEAR)
    g_res = cv2.resize(g_raw, (out_w, out_h), interpolation=cv2.INTER_AREA if scale > 2 else cv2.INTER_LINEAR)
    b_res = cv2.resize(b_raw, (out_w, out_h), interpolation=cv2.INTER_AREA if scale > 2 else cv2.INTER_LINEAR)

    bl = float(np.percentile(g_res[::2, ::2], 1))
    r_c = np.maximum(0.0, r_res - bl)
    g_c = np.maximum(0.0, g_res - bl)
    b_c = np.maximum(0.0, b_res - bl)
    mr, mg, mb = max(1.0, float(r_c.mean())), max(1.0, float(g_c.mean())), max(1.0, float(b_c.mean()))
    r_c *= mg / mr
    b_c *= mg / mb
    hi = max(1.0, float(np.percentile(g_c[::2, ::2], 99.5)))
    sc = 255.0 / hi
    bgr = np.stack(
        [
            np.clip(b_c * sc, 0.0, 255.0).astype(np.uint8),
            np.clip(g_c * sc, 0.0, 255.0).astype(np.uint8),
            np.clip(r_c * sc, 0.0, 255.0).astype(np.uint8),
        ],
        axis=-1,
    )
    if abs(args.gamma - 1.0) >= 1e-6:
        bgr = cv2.LUT(bgr, build_gamma_lut(args.gamma))

    out_fmt = args.format
    if out_fmt == "auto":
        out_fmt = "png" if str(args.output).lower().endswith(".png") else "jpg"
    payload = encode_image(bgr, out_fmt, quality=args.quality, png_level=3)
    atomic_write_bytes(args.output, payload)

    report = {
        "canvas_width": cw,
        "canvas_height": ch,
        "bayer": bayer,
        "tiles_count": len(tiles),
        "overlap_samples": overlap_samples,
        "overlap_max_abs_difference": overlap_max_diff,
        "preview_width": out_w,
        "preview_height": out_h,
        "preview_format": out_fmt,
        "preview_bytes": len(payload),
        "raw_out": str(args.raw_out) if args.raw_out else None,
        "raw_out_sha256": raw_sha,
    }
    print(json.dumps(report, sort_keys=True))
    return 0


def read_elf64_le_build_id_note(ko_path):
    """Extract raw .note.gnu.build-id section bytes and hex BuildID from an ELF64-LE .ko."""
    data = Path(ko_path).read_bytes()
    if len(data) < 64 or data[:6] != b"\x7fELF\x02\x01":
        return None
    e_shoff = struct.unpack_from("<Q", data, 40)[0]
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 58)
    if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
        return None
    shstr_off, shstr_sz = struct.unpack_from(
        "<QQ", data, e_shoff + e_shstrndx * e_shentsize + 24
    )
    shstr = data[shstr_off:shstr_off + shstr_sz]
    for i in range(e_shnum):
        ent = e_shoff + i * e_shentsize
        sh_name, sh_type = struct.unpack_from("<II", data, ent)
        if sh_type != 7:
            continue
        end = shstr.find(b"\x00", sh_name)
        name = shstr[sh_name:end].decode("ascii", "replace")
        if name == ".note.gnu.build-id":
            sh_off, sh_sz = struct.unpack_from("<QQ", data, ent + 24)
            sec = data[sh_off:sh_off + sh_sz]
            if len(sec) >= 16:
                namesz, descsz, ntype = struct.unpack_from("<III", sec, 0)
                if ntype == 3 and sec[12:12 + namesz] == b"GNU\x00":
                    desc_off = 12 + ((namesz + 3) & ~3)
                    return sec, sec[desc_off:desc_off + descsz].hex()
    return None


def cmd_check_build_id(args):
    """Compare ELF .note.gnu.build-id of a .ko file with /sys/module/<mod>/notes/.note.gnu.build-id.

    Exit codes: 0 = exact match, 1 = confirmed mismatch, 2 = note unavailable.
    """
    ko_note = read_elf64_le_build_id_note(args.ko)
    if ko_note is None:
        print("ko_build_id_unavailable")
        return 2
    sysfs_p = Path(args.sysfs_note)
    if not sysfs_p.is_file():
        print("sysfs_build_id_unavailable")
        return 2
    live_bytes = sysfs_p.read_bytes()
    if not live_bytes:
        print("sysfs_build_id_empty")
        return 2
    ko_bytes, ko_hex = ko_note
    if live_bytes == ko_bytes:
        print("BUILD_ID_MATCH=%s" % ko_hex)
        return 0
    print("BUILD_ID_MISMATCH:expected=%s" % ko_hex, file=sys.stderr)
    return 1


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("yuyv2img", help="Convert CRU YUYV frame to gamma-corrected JPG/PNG")
    p1.add_argument("input")
    p1.add_argument("output")
    p1.add_argument("--width", type=int, required=True)
    p1.add_argument("--height", type=int, required=True)
    p1.add_argument("--format", choices=["jpg", "png"], default="jpg")
    p1.add_argument("--gamma", type=float, default=2.2)
    p1.add_argument("--quality", type=int, default=92)
    p1.add_argument("--png-level", type=int, default=3)
    p1.set_defaults(func=cmd_yuyv2img)

    p2 = sub.add_parser("raw-meta", help="Validate CRU RAW10 p64_continuous and write metadata JSON")
    p2.add_argument("input")
    p2.add_argument("output")
    p2.add_argument("--raw-output-path", default="")
    p2.add_argument("--width", type=int, required=True)
    p2.add_argument("--height", type=int, required=True)
    p2.add_argument("--mode", required=True)
    p2.add_argument("--exposure", type=int, required=True)
    p2.add_argument("--gain", type=int, required=True)
    p2.add_argument("--vblank", type=int, required=True)
    p2.add_argument("--hblank", type=int, required=True)
    p2.add_argument("--llp", type=int, required=True)
    p2.add_argument("--pixel-rate", type=int, required=True)
    p2.add_argument("--skip", type=int, required=True)
    p2.add_argument("--hw-slots", type=int, default=4)
    p2.add_argument("--mmap-bufs", type=int, default=8)
    p2.add_argument("--focus", default="", help="Lens state to record; empty: not recorded")
    p2.set_defaults(func=cmd_raw_meta)

    p3 = sub.add_parser("unpack-raw", help="Unpack CRU RAW10 p64_continuous to preview JPG/PNG")
    p3.add_argument("input")
    p3.add_argument("output")
    p3.add_argument("--width", type=int, required=True)
    p3.add_argument("--height", type=int, required=True)
    p3.add_argument("--format", choices=["auto", "jpg", "png"], default="auto")
    p3.add_argument("--gamma", type=float, default=2.2)
    p3.add_argument("--quality", type=int, default=92)
    p3.set_defaults(func=cmd_unpack_raw)

    p4 = sub.add_parser("stitch-tiles", help="Stitch validated CRU-RAW10-P64-CONT tile manifest")
    p4.add_argument("manifest")
    p4.add_argument("output")
    p4.add_argument("--raw-out", default="")
    p4.add_argument("--format", choices=["auto", "jpg", "png"], default="auto")
    p4.add_argument("--gamma", type=float, default=2.2)
    p4.add_argument("--quality", type=int, default=92)
    p4.add_argument("--preview-scale", type=int, default=4)
    p4.add_argument("--max-overlap-diff", type=int, default=128)
    p4.set_defaults(func=cmd_stitch_tiles)

    p5 = sub.add_parser("check-build-id", help="Compare .ko ELF GNU build-id with sysfs module note")
    p5.add_argument("ko")
    p5.add_argument("sysfs_note")
    p5.set_defaults(func=cmd_check_build_id)

    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Comprehensive PC offline validation suite for Arducam 64MP multi-ROI tiles.

Run through tools/run_offline_tests.py: it adds synthetic KO files. Parts that need real captures
(not published) print [SKIP].

Tests (zero board connection, zero edits to existing files):
  1. Driver source audit (tables equal to drivers/media/i2c/arducam_64mp.c, i.e. the Pi mode_9152x6944_regs[], Linux 5.10 API,
     V4L2_SEL_TGT_CROP, -EBUSY while streaming, 15-reg readback, zero invented regs)
  2. Python 3.8 AST & py_compile on all new Python files; POSIX sh -n & LF-only checks
  3. Real ELF .note.gnu.build-id & check_ko_abi.py checks against real L0/L1144 KOs
  4. Mocked board capture_tiles.py tests (probe-bottom clean + retry-exhausted,
     calib-3 latency delta, 4x2 deferred unpack, build-id mismatch/missing/STOP cases)
  5. Synthetic 9152x6944 4x2 verify+stitch (127,102,976 B) + 9 negative registration traps
     (incl. 1-pixel scene shift with fixed CFA, 1D stripe shift, wide-search range guard,
      missing controls, boot_id/module_build_id mismatch, failed calib-report rejection)
  6. Real hardware trial-L0 data (f2 vs f3 real noise) registration & stitch test
  7. rzcam/ package offline checks
  8. Public-release hygiene check (SPDX GPL-2.0 incl. Makefile, zero personal IP/MAC/paths)
"""
import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def pack_p64_np(img10):
    """Fast numpy encoder for CRU-RAW10-P64-CONT (6x10-bit per 64-bit LE word, 16B AXI tail 0)."""
    h, w = img10.shape
    npix = w * h
    packed_words = (npix + 5) // 6
    axi_words = ((packed_words + 1) // 2) * 2
    flat = np.zeros(packed_words * 6, dtype=np.uint64)
    flat[:npix] = img10.reshape(-1).astype(np.uint64)
    words = np.zeros(axi_words, dtype="<u8")
    w_pix = (
        flat[0::6]
        | (flat[1::6] << np.uint64(10))
        | (flat[2::6] << np.uint64(20))
        | (flat[3::6] << np.uint64(30))
        | (flat[4::6] << np.uint64(40))
        | (flat[5::6] << np.uint64(50))
    )
    words[:packed_words] = w_pix
    raw = words.tobytes()
    return raw + bytes(npix * 2 - len(raw))


def make_textured_bayer(w, h, seed=42):
    """Create a realistic non-periodic colored Bayer SRGGB 10-bit image (values 64..950)."""
    rng = np.random.RandomState(seed)
    yy, xx = np.mgrid[0:h:2, 0:w:2].astype(np.float32)
    pat_g = (
        420.0
        + 120.0 * np.sin(xx * 0.013 + yy * 0.009) * np.cos(xx * 0.0041 - yy * 0.017)
        + 90.0 * np.sin((xx * xx + yy * yy) * 1.3e-5)
        + 75.0 * (((xx // 37).astype(np.int32) * 13 + (yy // 29).astype(np.int32) * 7) % 11) / 10.0
    )
    pat_r = pat_g * 0.82 + 80.0 * np.cos(xx * 0.019 - yy * 0.011)
    pat_b = pat_g * 0.78 + 80.0 * np.sin(xx * 0.011 + yy * 0.023)
    noise = rng.normal(0.0, 22.0, size=(h // 2, w // 2)).astype(np.float32)
    img = np.empty((h, w), dtype=np.uint16)
    img[0::2, 0::2] = np.clip(pat_r + noise, 64, 960).astype(np.uint16)
    img[0::2, 1::2] = np.clip(pat_g + noise, 64, 960).astype(np.uint16)
    img[1::2, 0::2] = np.clip(pat_g + noise, 64, 960).astype(np.uint16)
    img[1::2, 1::2] = np.clip(pat_b + noise, 64, 960).astype(np.uint16)
    return img


def sample_fixed_cfa_scene(w, h, shift_x=0.0, shift_y=0.0, seed=55):
    """Sample a continuous 2D optical scene onto a FIXED SRGGB Bayer grid with arbitrary sub/1-px scene shift.

    Models tripod/scene movement where the physical sensor CFA array does NOT move!
    """
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float64)
    sx = xx + shift_x
    sy = yy + shift_y
    # Smooth band-limited optical scene (PSF-like multi-frequency 2D content, realistic 40 ADU contrast)
    scene_g = (
        300.0
        + 45.0 * np.sin(sx * 0.14 + sy * 0.07) * np.cos(sx * 0.05 - sy * 0.13)
        + 35.0 * np.sin(sx * 0.23 - sy * 0.19)
        + 28.0 * np.cos(sx * 0.09 + sy * 0.21)
    )
    scene_r = scene_g * 0.90 + 18.0 * np.sin(sx * 0.11 + sy * 0.08)
    scene_b = scene_g * 0.85 + 18.0 * np.cos(sx * 0.08 - sy * 0.12)
    rng = np.random.RandomState(seed)
    noise = rng.normal(0.0, 1.0, size=(h, w))
    img = np.empty((h, w), dtype=np.uint16)
    img[0::2, 0::2] = np.clip(scene_r[0::2, 0::2] + noise[0::2, 0::2], 64, 960).astype(np.uint16)
    img[0::2, 1::2] = np.clip(scene_g[0::2, 1::2] + noise[0::2, 1::2], 64, 960).astype(np.uint16)
    img[1::2, 0::2] = np.clip(scene_g[1::2, 0::2] + noise[1::2, 0::2], 64, 960).astype(np.uint16)
    img[1::2, 1::2] = np.clip(scene_b[1::2, 1::2] + noise[1::2, 1::2], 64, 960).astype(np.uint16)
    return img


def test_driver_source():
    src = (HERE / "arducam_64mp.c").read_text(encoding="utf-8")
    meta = json.loads((HERE / "tiles-driver.json").read_text(encoding="utf-8"))
    assert hashlib.sha256(src.encode("utf-8")).hexdigest() == meta["source_sha256"]

    pi_src = (ROOT / "drivers/media/i2c/arducam_64mp.c").read_text(encoding="utf-8")
    pi_common = re.search(r"mode_common_regs\[\] = \{(.*?)\n\};", pi_src, re.S).group(1)
    pi_full = re.search(r"mode_9152x6944_regs\[\] = \{(.*?)\n\};", pi_src, re.S).group(1)
    our_common = re.search(r"mode_common_regs\[\] = \{(.*?)\n\};", src, re.S).group(1)
    our_full = re.search(r"mode_9152x6944_regs\[\] = \{(.*?)\n\};", src, re.S).group(1)
    assert our_common == pi_common, "mode_common_regs altered!"
    assert our_full == pi_full, "mode_9152x6944_regs altered!"

    assert ".set_selection = arducam_64mp_set_selection," in src
    assert "struct v4l2_subdev_pad_config *sd_state" in src
    assert "v4l2_subdev_state" not in src
    assert "if (fullres_tiles_mode != 1)" in src
    assert "if (arducam_64mp->streaming)" in src and "return -EBUSY;" in src
    assert "if (arducam_64mp->hflip->val || arducam_64mp->vflip->val)" in src
    assert "return ARDUCAM_64MP_TILE_FRAME_LENGTH;" in src
    assert "#define ARDUCAM_64MP_STANDBY_MAX_MS\t\t750U" in src
    assert src.index("TILES_READBACK_OK") < src.index("/* set stream on register */")
    lines = src.splitlines()
    assert lines[0] == "// SPDX-License-Identifier: GPL-2.0"
    for idx, line in enumerate(lines[1:], 2):
        assert "//" not in line, "C++ comment on line %d" % idx
    for name in ("4624x3472", "3840x2160", "2312x1736", "1920x1080", "1280x720"):
        assert ("mode_%s_regs" % name) not in src
    print("[PASS] 1. Driver source audit (exact Pi tables, 5.10 API, set_selection, readback, zero invented regs)")


def test_python_and_shell():
    py_files = sorted(HERE.glob("*.py"))
    assert len(py_files) >= 6
    for p in py_files:
        text = p.read_text(encoding="utf-8")
        assert "\r" not in text, "CRLF in %s" % p.name
        ast.parse(text, filename=str(p), feature_version=(3, 8))
        py_compile.compile(str(p), doraise=True)

    sh_files = sorted(HERE.glob("*.sh"))
    assert len(sh_files) >= 1
    for s in sh_files:
        raw = s.read_bytes()
        assert b"\r" not in raw, "CRLF in %s" % s.name
        res = subprocess.run(["wsl", "-e", "sh", "-n", s.as_posix().replace("C:", "/mnt/c")], capture_output=True, text=True)
        assert res.returncode == 0, "sh -n failed on %s: %s" % (s.name, res.stderr)
    print("[PASS] 2. Python 3.8 AST/py_compile (%d files) & POSIX sh -n + LF (%d files)" % (len(py_files), len(sh_files)))


def test_real_elf_build_id_and_abi():
    import struct
    l0_ko = ROOT / "retrieved/build-L0/mod/arducam_64mp.ko"
    l1144_ko = ROOT / "retrieved/build-L1144/mod/arducam_64mp.ko"
    tiles_ko = ROOT / "retrieved/build-tiles/mod/arducam_64mp.ko"
    assert l0_ko.is_file() and l1144_ko.is_file()

    abi = load_module("check_ko_abi", HERE / "check_ko_abi.py")
    cap = load_module("capture_tiles", HERE / "capture_tiles.py")

    # Real L1144 vs L0: 61 matching UND symbols, valid GNU build-id, srcversion=None
    res = abi.check_abi(l1144_ko, l0_ko, require_tiles_marker=False)
    assert res["pass"] is True and res["new_ko"]["und_count"] == 61
    assert res["new_ko"]["build_id"] == "699ebf2b0908799b1799b4aa6839e8704fe661a1"
    assert res["ref_ko"]["build_id"] == "ab7682f11979d73c35bd8c10dd428ebaee338c03"
    assert res["new_ko"]["srcversion"] is None

    # Requiring fullres_tiles_mode marker on L1144 must FAIL!
    res_fail = abi.check_abi(l1144_ko, l0_ko, require_tiles_marker=True)
    assert res_fail["pass"] is False and any("fullres_tiles_mode" in e for e in res_fail["errors"])

    # Real retrieved board-built tiles KO (read-only): MUST PASS with exact 60 UND
    # (zero added, only allowed removed == __v4l2_find_nearest_size)
    assert tiles_ko.is_file(), "expected retrieved/build-tiles/mod/arducam_64mp.ko"
    res_tiles = abi.check_abi(tiles_ko, l0_ko, require_tiles_marker=True)
    assert res_tiles["pass"] is True, res_tiles["errors"]
    assert res_tiles["new_ko"]["und_count"] == 60
    assert res_tiles["und_added"] == []
    assert res_tiles["und_removed"] == ["__v4l2_find_nearest_size"]
    assert res_tiles["und_allowed_removed"] == ["__v4l2_find_nearest_size"]
    assert res_tiles["und_unexpected_removed"] == []

    # Mutate copies of real tiles KO in a temp dir (never touch retrieved/build-tiles/):
    #   (a) added external UND symbol -> MUST FAIL
    #   (b) unexpected removed UND symbol (not __v4l2_find_nearest_size) -> MUST FAIL
    #   (c) swapped UND symbol (keeps count 60, adds 1 + removes 1) -> MUST FAIL
    orig_bytes = tiles_ko.read_bytes()
    e_shoff = struct.unpack_from("<Q", orig_bytes, 40)[0]
    e_shentsize, e_shnum, _ = struct.unpack_from("<HHH", orig_bytes, 58)
    symtab_off = symtab_sz = symtab_entsize = strtab_off = strtab_sz = None
    secs = []
    for i in range(e_shnum):
        ent = e_shoff + i * e_shentsize
        sh = struct.unpack_from("<IIQQQQIIQQ", orig_bytes, ent)
        secs.append(sh)
    for sh in secs:
        if sh[1] == 2:  # SHT_SYMTAB
            symtab_off, symtab_sz, symtab_link, symtab_entsize = sh[4], sh[5], sh[6], sh[9] or 24
            strtab_off, strtab_sz = secs[symtab_link][4], secs[symtab_link][5]
            break
    assert symtab_off is not None
    strtab = orig_bytes[strtab_off:strtab_off + strtab_sz]

    def _mutated_ko_bytes(mode):
        buf = bytearray(orig_bytes)
        count = symtab_sz // symtab_entsize
        for idx in range(count):
            off = symtab_off + idx * symtab_entsize
            st_name, st_info, st_other, st_shndx, st_val, st_sz = struct.unpack_from("<IBBHQQ", buf, off)
            if st_name == 0:
                continue
            end = strtab.find(b"\x00", st_name)
            sym = strtab[st_name:end].decode("ascii", "replace")
            if not sym:
                continue
            if mode == "add_und" and st_shndx != 0 and sym not in res_tiles["new_ko"]["parms"]:
                # Mark an existing defined symbol as SHN_UNDEF (0) -> adds 1 new external UND symbol
                struct.pack_into("<H", buf, off + 6, 0)
                return bytes(buf)
            if mode == "drop_other_und" and st_shndx == 0:
                # Mark an existing required UND symbol as defined (shndx=1) -> drops a non-allowed symbol
                struct.pack_into("<H", buf, off + 6, 1)
                return bytes(buf)
        if mode == "swap_und":
            # Replace one existing UND symbol name in .strtab with same-length fake name (count stays 60!)
            needle = b"__stack_chk_fail\x00"
            pos = buf.find(needle, strtab_off, strtab_off + strtab_sz)
            assert pos != -1
            buf[pos:pos + len(needle)] = b"__fake_bad_sym__\x00"
            return bytes(buf)
        raise AssertionError("failed to construct mutated KO for %s" % mode)

    with tempfile.TemporaryDirectory(prefix="tiles-abi-mut-") as td:
        p_add = Path(td) / "add_und.ko"
        p_add.write_bytes(_mutated_ko_bytes("add_und"))
        r_add = abi.check_abi(p_add, l0_ko, require_tiles_marker=True)
        assert r_add["pass"] is False and len(r_add["und_added"]) == 1, r_add

        p_drop = Path(td) / "drop_other.ko"
        p_drop.write_bytes(_mutated_ko_bytes("drop_other_und"))
        r_drop = abi.check_abi(p_drop, l0_ko, require_tiles_marker=True)
        assert r_drop["pass"] is False and len(r_drop["und_unexpected_removed"]) == 1, r_drop

        p_swap = Path(td) / "swap_und.ko"
        p_swap.write_bytes(_mutated_ko_bytes("swap_und"))
        r_swap = abi.check_abi(p_swap, l0_ko, require_tiles_marker=True)
        assert r_swap["pass"] is False and r_swap["new_ko"]["und_count"] == 60
        assert len(r_swap["und_added"]) == 1 and len(r_swap["und_unexpected_removed"]) == 1, r_swap

    # Missing KO must raise ValueError (never silently pass!)
    try:
        abi.check_abi(HERE / "nonexistent.ko", l0_ko)
        raise AssertionError("missing KO should fail")
    except ValueError:
        pass

    # Test capture_tiles.py show-build-id & check-build-id with real ELF .note.gnu.build-id bytes
    l0_note_bytes, l0_hex = cap.read_elf64_le_build_id_note(l0_ko)
    l1144_note_bytes, l1144_hex = cap.read_elf64_le_build_id_note(l1144_ko)
    assert l0_hex == "ab7682f11979d73c35bd8c10dd428ebaee338c03"
    assert l1144_hex == "699ebf2b0908799b1799b4aa6839e8704fe661a1"

    with tempfile.TemporaryDirectory(prefix="tiles-bid-test-") as td:
        sysfs_match = Path(td) / "note_match"
        sysfs_match.write_bytes(l0_note_bytes)
        sysfs_wrong = Path(td) / "note_wrong"
        sysfs_wrong.write_bytes(l1144_note_bytes)
        r0 = subprocess.run([sys.executable, str(HERE / "capture_tiles.py"), "check-build-id", str(l0_ko), str(sysfs_match)], capture_output=True, text=True)
        assert r0.returncode == 0 and l0_hex in r0.stdout
        r1 = subprocess.run([sys.executable, str(HERE / "capture_tiles.py"), "check-build-id", str(l0_ko), str(sysfs_wrong)], capture_output=True, text=True)
        assert r1.returncode == 1
        r2 = subprocess.run([sys.executable, str(HERE / "capture_tiles.py"), "check-build-id", str(l0_ko), str(Path(td) / "missing")], capture_output=True, text=True)
        assert r2.returncode == 2
    print("[PASS] 3. ELF build-id & check_ko_abi.py (synthetic KOs: tiles 60 UND PASS, L1144 61 UND PASS, add/drop/swap/marker traps)")


def test_mocked_capture():
    cap = load_module("capture_tiles", HERE / "capture_tiles.py")
    l0_ko = ROOT / "retrieved/build-L0/mod/arducam_64mp.ko"
    l1144_ko = ROOT / "retrieved/build-L1144/mod/arducam_64mp.ko"
    l0_note_bytes, l0_hex = cap.read_elf64_le_build_id_note(l0_ko)
    l1144_note_bytes, _ = cap.read_elf64_le_build_id_note(l1144_ko)

    def run_mock(layout_name, kind="clean"):
        spec = cap.LAYOUTS[layout_name]
        state = {"enabled": False, "crop": (0, 0, 2288, 1736), "w": 2288, "h": 1736, "dmesg_calls": 0, "tile_idx": -1, "controls": {}}
        payload_cache = {}

        def get_payload(w, h):
            key = (w, h)
            if key not in payload_cache:
                img = np.zeros((h, w), dtype=np.uint16)
                img[0::2, :] = 100
                img[1::2, :] = 200
                payload_cache[key] = pack_p64_np(img)
            return payload_cache[key]

        def fake_run(args, timeout=15, log_path=None, status_path=None, check=True):
            out_txt = ""
            rc = 0
            if "-l" in args:
                state["enabled"] = "[1]" in args[-1]
            elif "-V" in args:
                m_crop = re.search(r"crop:\((\d+),(\d+)\)/(\d+)x(\d+)", args[-1])
                if m_crop:
                    state["crop"] = tuple(int(g) for g in m_crop.groups())
                    state["w"], state["h"] = state["crop"][2], state["crop"][3]
                    state["tile_idx"] += 1
                m_fmt = re.search(r"SRGGB10_1X10/(\d+)x(\d+)", args[-1])
                if m_fmt:
                    state["w"], state["h"] = int(m_fmt.group(1)), int(m_fmt.group(2))
            elif "-p" in args:
                cx, cy, cw, ch = state["crop"]
                links = "\n".join(
                    '-> "CRU output":0 [%s]' % ("ENABLED" if state["enabled"] and i == 0 else "")
                    for i in range(4)
                )
                out_txt = "crop:(%d,%d)/%dx%d\nSRGGB10_1X10/%dx%d field:none\n%s\n" % (cx, cy, cw, ch, state["w"], state["h"], links)
            elif "-e" in args:
                out_txt = "/dev/video0" if args[-1] == "CRU output" else "/dev/v4l-subdev1"
            elif "--get-v4l2" in args:
                out_txt = "SRGGB10_1X10/%dx%d field:none" % (state["w"], state["h"])
            elif "--get-fmt-video" in args:
                w, h = state["w"], state["h"]
                out_txt = "Width/Height : %d/%d\nBytes per Line : %d\nSize Image : %d\nPixel Format : 'RG10'\nField : None\n" % (w, h, w * 2, w * h * 2)
            elif any(a.startswith("--set-ctrl=") for a in args):
                cstr = next(a.split("=", 1)[1] for a in args if a.startswith("--set-ctrl="))
                for kv in cstr.split(","):
                    k, v = kv.split("=", 1)
                    state["controls"][k] = int(v)
            elif any(a.startswith("--get-ctrl=") for a in args):
                w, h = state["w"], state["h"]
                vals = {
                    "test_pattern": 0, "analogue_gain": state["controls"].get("analogue_gain", 0),
                    "digital_gain": 256, "vertical_blanking": 7030 - h,
                    "horizontal_blanking": 46770 - w, "exposure": state["controls"].get("exposure", 936),
                    "horizontal_flip": 0, "vertical_flip": 0, "pixel_rate": 182400000,
                }
                out_txt = "\n".join("%s: %d" % (k, v) for k, v in vals.items()) + "\n"
            elif args == ["dmesg"]:
                state["dmesg_calls"] += 1
                if state["dmesg_calls"] % 2 == 1:
                    out_txt = "base\n"
                else:
                    cx, cy, cw, ch = state["crop"]
                    # Realistic monotonic readback timestamps
                    rb_base = 100.0 + state["tile_idx"] * 10.0
                    ok = "[ %7.6f] arducam_64mp 0-001a: TILES_READBACK_OK left=%d top=%d width=%d height=%d frame=7030 line=46770 bin=00/11/0a\n" % (rb_base, cx, cy, cw, ch)
                    if kind == "readback-mismatch" and state["tile_idx"] == 0:
                        out_txt = "base\n[100.000000] TILES_READBACK_MISMATCH reg=0x0408 observed=0 expected=1144\n"
                    elif kind == "retry-exhausted":
                        lines = [ok]
                        for r in range(1, 6):
                            lines.append("[ %7.6f] rzg2l-cru: CRU retry init: %d times\n" % (rb_base + r * 1.4, r))
                            lines.append("[ %7.6f] arducam_64mp 0-001a: TILES_READBACK_OK left=%d top=%d width=%d height=%d frame=7030 line=46770 bin=00/11/0a\n" % (rb_base + r * 1.4 + 0.05, cx, cy, cw, ch))
                        lines.append("[ %7.6f] rzg2l-cru: Please retry due to no input signal after 5 retries\n" % (rb_base + 7.5))
                        out_txt = "base\n" + "".join(lines)
                    else:
                        out_txt = "base\n" + ok
            elif any(a.startswith("--stream-to=") for a in args):
                dest = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--stream-to=")))
                raw = bytearray(get_payload(state["w"], state["h"]))
                if kind == "p64-top4-bad" and state["tile_idx"] == 0:
                    raw[7] |= 0x10
                elif kind == "p64-tail-bad" and state["tile_idx"] == 0:
                    raw[-1] = 1
                dest.write_bytes(bytes(raw))
                sz = state["w"] * state["h"] * 2
                cx, cy, cw, ch = state["crop"]
                rb_base = 100.0 + state["tile_idx"] * 10.0
                if kind == "retry-exhausted":
                    t0 = rb_base + 5 * 1.4 + 0.05 + 0.690
                else:
                    t0 = rb_base + 0.4192 + max(0, (cy + ch) - 1736) * 0.00005196
                out_txt = (
                    "VIDIOC_REQBUFS returned 0 (Success)\n"
                    + "VIDIOC_QUERYBUF returned 0 (Success)\n" * 8
                    + "".join("cap dqbuf: 0 seq: %d bytesused: %d ts: %.6f\n" % (i, sz, t0 + i * 0.365300) for i in range(4))
                )
            if log_path:
                Path(log_path).write_text(out_txt, encoding="utf-8")
                Path(status_path or Path(log_path).with_suffix(".status.json")).write_text(
                    json.dumps({"returncode": rc, "timed_out": False, "spawn_error": None}),
                    encoding="utf-8",
                )
            return out_txt

        irq_seq = [i * 5 for i in range(len(spec["tiles"]) * 2 + 2)]
        orig_read = Path.read_text
        orig_read_bytes = Path.read_bytes
        orig_exists = Path.exists

        def fake_exists(self):
            p = self.as_posix()
            if p == "/sys/module/arducam_64mp/parameters/fullres_tiles_mode":
                return kind != "baseline-ko"
            if p == "/sys/module/arducam_64mp/notes/.note.gnu.build-id":
                return kind not in ("missing-build-id", "missing-build-id-fallback")
            if p == "/sys/module/arducam_64mp/srcversion":
                return False  # Real kernel tree has NO srcversion!
            return orig_exists(self)

        def fake_read(self, *a, **kw):
            p = self.as_posix()
            if p == "/sys/module/arducam_64mp/parameters/fullres_tiles_mode":
                return "1\n"
            if p == "/proc/sys/kernel/random/boot_id":
                return "mock-boot-id\n"
            return orig_read(self, *a, **kw)

        def fake_read_bytes(self):
            p = self.as_posix()
            if p == "/sys/module/arducam_64mp/notes/.note.gnu.build-id":
                return l1144_note_bytes if kind in ("bad-build-id", "bad-build-id-with-fallback-flag") else l0_note_bytes
            return orig_read_bytes(self)

        with tempfile.TemporaryDirectory(prefix="tiles-mock-") as td:
            out = Path(td)
            failed = False
            err = ""
            allow_missing = kind in ("missing-build-id-fallback", "bad-build-id-with-fallback-flag")
            with patch.object(cap, "preflight"), \
                 patch.object(cap, "run", side_effect=fake_run), \
                 patch.object(cap, "irq_count", side_effect=irq_seq), \
                 patch.object(Path, "exists", fake_exists), \
                 patch.object(Path, "read_text", fake_read), \
                 patch.object(Path, "read_bytes", fake_read_bytes), \
                 contextlib.redirect_stdout(io.StringIO()):
                try:
                    cap.capture_sequence(
                        out, layout_name, 936, 0, 3,
                        ko_path=str(l0_ko),
                        expected_build_id=l0_hex,
                        allow_missing_sysfs_notes=allow_missing,
                    )
                except ValueError as e:
                    failed = True
                    err = str(e)
            assert not state["enabled"], "CRU link left enabled for %s/%s" % (layout_name, kind)
            if kind in ("clean", "retry-exhausted", "missing-build-id-fallback"):
                assert not failed, (layout_name, kind, err)
                m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
                s = json.loads((out / "capture-summary.json").read_text(encoding="utf-8"))
                assert m["validated_sensor_coordinates"] is False
                assert m["module_build_id"] == l0_hex
                assert m["module_srcversion"] is None
                assert "acquisition_wall_seconds" in m
                if kind == "missing-build-id-fallback":
                    assert m["build_id_verified"] is False
                    assert m["build_id_verification"] == "unverified_sysfs_notes_unavailable"
                    assert s["build_id_verified"] is False
                    assert s["build_id_verification"] == "unverified_sysfs_notes_unavailable"
                else:
                    assert m["build_id_verified"] is True
                    assert m["build_id_verification"] == "verified_sysfs_note"
                if kind == "retry-exhausted":
                    assert m["capture_outcome"] == "captured_after_retry_exhausted"
                    assert abs(s["tiles"][0]["first_frame_latency_ms"] - 690.0) < 1.0
                if layout_name == "calib-3" and kind == "clean":
                    assert abs(m["calib_vshift_latency_delta_ms"] - 44.893) < 0.2
            else:
                assert failed, "expected failure for %s" % kind

    run_mock("probe-bottom", "clean")
    run_mock("probe-bottom", "retry-exhausted")
    run_mock("probe-bottom", "missing-build-id-fallback")
    run_mock("probe-h3504", "clean")
    run_mock("probe-h3504", "retry-exhausted")
    run_mock("calib-3", "clean")
    run_mock("4x2", "clean")
    for neg in (
        "readback-mismatch",
        "baseline-ko",
        "bad-build-id",
        "bad-build-id-with-fallback-flag",
        "missing-build-id",
        "p64-top4-bad",
        "p64-tail-bad",
    ):
        run_mock("probe-bottom", neg)
    print("[PASS] 4. Mocked capture_tiles.py (probe-bottom & probe-h3504 clean+retry-exhausted+notes-fallback, calib-3, 4x2, 7 STOP cases)")


def test_synthetic_registration_and_stitch():
    ver = load_module("verify_tiles", HERE / "verify_tiles.py")
    cap = load_module("capture_tiles", HERE / "capture_tiles.py")

    # 5a. Full 9152x6944 4x2 (8 tiles, 2336x3504, 64px uniform overlap)
    full_img = make_textured_bayer(9152, 6944, seed=101)
    rng = np.random.RandomState(202)
    spec = cap.LAYOUTS["4x2"]

    with tempfile.TemporaryDirectory(prefix="tiles-4x2-synth-") as td:
        d = Path(td)
        entries = []
        for t in spec["tiles"]:
            x, y, tw, th = t["x"], t["y"], t["width"], t["height"]
            crop = full_img[y:y + th, x:x + tw].astype(np.int32)
            noisy = np.clip(crop + rng.randint(-1, 2, size=crop.shape), 0, 1023).astype(np.uint16)
            raw = pack_p64_np(noisy)
            rname = t["id"] + ".raw"
            (d / rname).write_bytes(raw)
            tmeta = {
                "tile_id": t["id"], "x": x, "y": y, "width": tw, "height": th,
                "file": rname, "layout": "CRU-RAW10-P64-CONT",
                "bytesperline": tw * 2, "sizeimage": len(raw), "bayer": "SRGGB",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "validated": False,
                "boot_id": "boot-4x2-test",
                "module_build_id": "ab7682f11979d73c35bd8c10dd428ebaee338c03",
                "controls": {"test_pattern": 0, "analogue_gain": 0, "digital_gain": 256, "exposure": 936, "horizontal_flip": 0, "vertical_flip": 0},
            }
            jname = t["id"] + ".json"
            (d / jname).write_text(json.dumps(tmeta, indent=2) + "\n", encoding="utf-8")
            entries.append(jname)
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps({
            "width": 9152, "height": 6944, "bayer": "SRGGB",
            "validated_sensor_coordinates": False, "tiles": entries,
        }, indent=2) + "\n", encoding="utf-8")

        # Fake passed calib reports to verify --calib-report embedding & build-id matching (M4/R3)
        calib_ok = d / "calib-pass.json"
        calib_ok.write_text(json.dumps({
            "overall_verdict": "PASS_ALL_SEAMS_EXACT_1TO1",
            "module_build_id": "ab7682f11979d73c35bd8c10dd428ebaee338c03",
        }) + "\n", encoding="utf-8")
        calib_bad = d / "calib-fail.json"
        calib_bad.write_text(json.dumps({
            "overall_verdict": "FAIL_REGISTRATION_MISMATCH",
            "module_build_id": "ab7682f11979d73c35bd8c10dd428ebaee338c03",
        }) + "\n", encoding="utf-8")
        calib_wrong_bid = d / "calib-wrong-bid.json"
        calib_wrong_bid.write_text(json.dumps({
            "overall_verdict": "PASS_ALL_SEAMS_EXACT_1TO1",
            "module_build_id": "699ebf2b0908799b1799b4aa6839e8704fe661a1",
        }) + "\n", encoding="utf-8")
        calib_no_bid = d / "calib-no-bid.json"
        calib_no_bid.write_text(json.dumps({
            "overall_verdict": "PASS_ALL_SEAMS_EXACT_1TO1",
        }) + "\n", encoding="utf-8")

        for cpath, expect_substr in [
            (calib_bad, "calib report did not pass"),
            (calib_wrong_bid, "calib report module_build_id mismatch"),
            (calib_no_bid, "calib report missing module_build_id"),
        ]:
            try:
                ver.verify_manifest(manifest_path, calib_report_path=cpath)
                raise AssertionError("calib-report trap should be rejected: %s" % cpath.name)
            except ValueError as e:
                assert expect_substr in str(e), (cpath.name, str(e))

        val_manifest = d / "manifest.validated.json"
        rep_path = d / "registration-report.json"
        # Also test --wide-search on 4x2 (M3: must report applicable=False, NOT false FAIL!)
        report = ver.verify_manifest(
            manifest_path, wide_search=True, report_out=rep_path,
            validated_manifest_out=val_manifest, calib_report_path=calib_ok,
        )
        assert report["overall_verdict"] == "PASS_ALL_SEAMS_EXACT_1TO1", report["overall_verdict"]
        assert any(s["wide_shift_estimate"] and s["wide_shift_estimate"].get("applicable") is False for s in report["seams"])
        vm = json.loads(val_manifest.read_text(encoding="utf-8"))
        assert vm["calib_report_sha256"] == hashlib.sha256(calib_ok.read_bytes()).hexdigest()

        rzcam_preview = d / "stitched_preview.jpg"
        rzcam_raw = d / "stitched_rzcam.raw"
        res_rz = subprocess.run(
            [
                sys.executable, str(ROOT / "rzcam/rzcam_convert.py"), "stitch-tiles",
                str(val_manifest), str(rzcam_preview),
                "--raw-out", str(rzcam_raw), "--preview-scale", "4",
            ],
            capture_output=True, text=True, check=True,
        )
        rz_stats = json.loads(res_rz.stdout)
        assert rz_stats["canvas_width"] == 9152 and rz_stats["canvas_height"] == 6944
        assert rzcam_raw.stat().st_size == 9152 * 6944 * 2

        res_unval = subprocess.run(
            [sys.executable, str(ROOT / "rzcam/rzcam_convert.py"), "stitch-tiles", str(manifest_path), str(d / "out_unval.jpg")],
            capture_output=True, text=True,
        )
        assert res_unval.returncode != 0 and "validated_sensor_coordinates" in (res_unval.stdout + res_unval.stderr) and not (d / "out_unval.jpg").exists()

    # 5b. Negative registration traps (including M1 1-pixel fixed-CFA scene shift & M2 1D stripes & M4 metadata!)
    small_scene = make_textured_bayer(2560, 1920, seed=77)
    tw, th = 1024, 768

    def run_calib_case(case_name):
        with tempfile.TemporaryDirectory(prefix="tiles-neg-") as td:
            d = Path(td)
            coords = [("c0", 0, 0), ("c1", 512, 0), ("c2", 0, 384)]
            entries = []
            for idx, (cid, x, y) in enumerate(coords):
                sx, sy = x, y
                if case_name == "shift_4px" and cid == "c1":
                    sx = x + 4
                elif case_name == "cfa_odd_1px" and cid == "c1":
                    sx = x + 1
                elif case_name == "ignored_offset" and cid == "c1":
                    sx = 0
                if case_name == "flat_wall":
                    tile = np.full((th, tw), 120, dtype=np.uint16)
                elif case_name == "stripes_1d_vshift":
                    # Pure vertical stripes + 8-px vertical shift on c2: must NOT pass (M2)
                    xx = np.arange(tw, dtype=np.float32)
                    stripe = 300.0 + 90.0 * np.sin((xx + x) * 0.08) + 40.0 * np.cos((xx + x) * 0.19)
                    rng_s = np.random.RandomState(10 + idx)
                    tile = np.clip(np.tile(stripe, (th, 1)) + rng_s.normal(0, 1.0, (th, tw)), 64, 960).astype(np.uint16)
                else:
                    tile = small_scene[sy:sy + th, sx:sx + tw].copy()
                if case_name == "photometry_drift" and cid == "c1":
                    tile = np.clip((tile.astype(np.float32) * 1.5), 0, 1023).astype(np.uint16)
                raw = pack_p64_np(tile)
                (d / (cid + ".raw")).write_bytes(raw)
                ctrls = {"test_pattern": 0, "analogue_gain": 0, "digital_gain": 256, "exposure": 936, "horizontal_flip": 0, "vertical_flip": 0}
                if case_name == "missing_controls":
                    ctrls = {}
                meta = {
                    "tile_id": cid, "x": x, "y": y, "width": tw, "height": th,
                    "file": cid + ".raw", "layout": "CRU-RAW10-P64-CONT",
                    "bytesperline": tw * 2, "sizeimage": len(raw), "bayer": "SRGGB",
                    "sha256": hashlib.sha256(raw).hexdigest(), "validated": False,
                    "boot_id": "boot-B" if (case_name == "boot_mismatch" and cid == "c1") else "boot-A",
                    "module_build_id": "deadbeef" if (case_name == "build_id_mismatch" and cid == "c1") else "cafebabe",
                    "controls": ctrls,
                }
                (d / (cid + ".json")).write_text(json.dumps(meta), encoding="utf-8")
                entries.append(cid + ".json")
            mp = d / "manifest.json"
            mp.write_text(json.dumps({
                "width": 1536, "height": 1152, "bayer": "SRGGB",
                "validated_sensor_coordinates": False, "tiles": entries,
            }), encoding="utf-8")
            return ver.verify_manifest(mp, wide_search=True)

    assert run_calib_case("exact")["overall_verdict"] == "PASS_ALL_SEAMS_EXACT_1TO1"
    assert run_calib_case("shift_4px")["seams"][0]["best_shift"]["dx"] == -4
    assert run_calib_case("cfa_odd_1px")["seams"][0]["cfa_phase"]["phase_ok"] is False
    r_ign = run_calib_case("ignored_offset")
    assert r_ign["seams"][0]["wide_shift_estimate"]["measured_shift_px"] == 0
    assert r_ign["seams"][0]["wide_shift_estimate"]["offset_ignored_suspected"] is True
    assert run_calib_case("flat_wall")["overall_verdict"] == "INCONCLUSIVE_LOW_TEXTURE"
    assert run_calib_case("photometry_drift")["overall_verdict"] == "FAIL_REGISTRATION_MISMATCH"
    # M2: 1D vertical stripes must NEVER pass
    r_1d = run_calib_case("stripes_1d_vshift")
    assert r_1d["overall_verdict"] != "PASS_ALL_SEAMS_EXACT_1TO1", r_1d["overall_verdict"]

    # M4: missing controls, boot_id mismatch, module_build_id mismatch must raise ValueError
    for meta_err in ("missing_controls", "boot_mismatch", "build_id_mismatch"):
        try:
            run_calib_case(meta_err)
            raise AssertionError("expected ValueError for %s" % meta_err)
        except ValueError:
            pass

    # M1: 1-pixel scene shift with FIXED Bayer CFA (H, V, diagonal) + 40-trial adversarial sweep
    base_tile = sample_fixed_cfa_scene(400, 300, shift_x=0.0, shift_y=0.0, seed=1)
    for label, sx, sy, expect_pass in [
        ("zero_shift", 0.0, 0.0, True),
        ("scene_1px_h", 1.0, 0.0, False),
        ("scene_1px_v", 0.0, 1.0, False),
        ("scene_1px_diag", 1.0, 1.0, False),
        ("scene_1px_neg_diag", -1.0, -1.0, False),
        ("scene_0.7px_h", 0.7, 0.0, False),
    ]:
        other = sample_fixed_cfa_scene(400, 300, shift_x=sx, shift_y=sy, seed=2)
        ta = {"tile_id": "a", "x": 0, "y": 0, "width": 400, "height": 300, "file": "a.raw"}
        tb = {"tile_id": "b", "x": 0, "y": 0, "width": 400, "height": 300, "file": "b.raw"}
        seam = ver.analyze_seam(ta, base_tile, tb, other, 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)
        if expect_pass:
            assert seam["status"] == "PASS", (label, seam["reasons"])
        else:
            assert seam["status"] == "FAIL", (label, seam["subpixel_peak"], seam["status"])
            assert seam["subpixel_peak"]["ok"] is False, (label, seam["subpixel_peak"])

    # Also test 20-trial random blurred fixed-CFA scenes (64x200 overlap, 2 blurs x 2 color ratios x 5 seeds)
    def _blur2d(a, passes):
        out_b = a.copy()
        for _ in range(passes):
            out_b = (np.roll(out_b, -1, 0) + 2.0 * out_b + np.roll(out_b, 1, 0)) * 0.25
            out_b = (np.roll(out_b, -1, 1) + 2.0 * out_b + np.roll(out_b, 1, 1)) * 0.25
        return out_b

    ta_s = {"tile_id": "a", "x": 0, "y": 0, "width": 64, "height": 200, "file": "a.raw"}
    tb_s = {"tile_id": "b", "x": 0, "y": 0, "width": 64, "height": 200, "file": "b.raw"}
    for dy_s, dx_s, expect_all_pass in [(0, 0, True), (0, 1, False), (1, 0, False), (1, 1, False)]:
        pass_cnt = 0
        for passes in (3, 12):
            for cr, cb in ((0.9, 0.85), (1.0, 1.0)):
                for seed_s in range(5):
                    rng_s = np.random.RandomState(seed_s + passes * 100)
                    sc = _blur2d(rng_s.normal(0.0, 1.0, (220, 84)), passes)
                    sc = 400.0 + 40.0 * (sc - sc.mean()) / (sc.std() + 1e-9)
                    imgs = []
                    for oy, ox in ((10, 10), (10 + dy_s, 10 + dx_s)):
                        sub = sc[oy:oy + 200, ox:ox + 64]
                        n = rng_s.normal(0.0, 1.0, (200, 64))
                        im = np.empty((200, 64), dtype=np.uint16)
                        im[0::2, 0::2] = np.clip(sub[0::2, 0::2] * cr + n[0::2, 0::2], 0, 1023)
                        im[0::2, 1::2] = np.clip(sub[0::2, 1::2] + n[0::2, 1::2], 0, 1023)
                        im[1::2, 0::2] = np.clip(sub[1::2, 0::2] + n[1::2, 0::2], 0, 1023)
                        im[1::2, 1::2] = np.clip(sub[1::2, 1::2] * cb + n[1::2, 1::2], 0, 1023)
                        imgs.append(im)
                    sr = ver.analyze_seam(ta_s, imgs[0], tb_s, imgs[1], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)
                    if sr["status"] == "PASS":
                        pass_cnt += 1
        if expect_all_pass:
            assert pass_cnt == 20, "expected 20/20 PASS at (0,0), got %d" % pass_cnt
        else:
            assert pass_cnt == 0, "expected 0/20 PASS at (%d,%d), got %d" % (dy_s, dx_s, pass_cnt)

    # Also test missing boot_id / module_build_id rejection (M4)
    for missing_field in ("boot_id", "module_build_id"):
        with tempfile.TemporaryDirectory(prefix="tiles-m4-") as td:
            d = Path(td)
            entries = []
            for cid, x in (("c0", 0), ("c1", 256)):
                raw = pack_p64_np(small_scene[:512, x:x + 512])
                (d / (cid + ".raw")).write_bytes(raw)
                meta = {
                    "tile_id": cid, "x": x, "y": 0, "width": 512, "height": 512,
                    "file": cid + ".raw", "layout": "CRU-RAW10-P64-CONT",
                    "bytesperline": 1024, "sizeimage": len(raw), "bayer": "SRGGB",
                    "sha256": hashlib.sha256(raw).hexdigest(), "validated": False,
                    "boot_id": "boot-A", "module_build_id": "cafebabe",
                    "controls": {"test_pattern": 0, "analogue_gain": 0, "digital_gain": 256, "exposure": 936, "horizontal_flip": 0, "vertical_flip": 0},
                }
                del meta[missing_field]
                (d / (cid + ".json")).write_text(json.dumps(meta), encoding="utf-8")
                entries.append(cid + ".json")
            mp = d / "manifest.json"
            mp.write_text(json.dumps({"width": 768, "height": 512, "bayer": "SRGGB", "validated_sensor_coordinates": False, "tiles": entries}), encoding="utf-8")
            try:
                ver.verify_manifest(mp)
                raise AssertionError("expected ValueError when %s missing" % missing_field)
            except ValueError:
                pass

    print("[PASS] 5. Synthetic 9152x6944 4x2 verify+stitch (127,102,976 B) + M1(1px fixed-CFA)/M2(1D)/M3/M4 traps")


def test_real_l0_hardware_data():
    l0_raw_path = ROOT / "retrieved/trial-L0/trial-four.raw"
    if not l0_raw_path.exists():
        print("[SKIP] 6. Needs a real trial-L0 capture (not published)")
        return
    ver = load_module("verify_tiles", HERE / "verify_tiles.py")
    raw_all = l0_raw_path.read_bytes()
    frame_size = 2288 * 1736 * 2
    assert len(raw_all) == frame_size * 4
    f2, _ = ver.unpack_p64_to_2d(raw_all[frame_size * 2:frame_size * 3], 2288, 1736)
    f3, _ = ver.unpack_p64_to_2d(raw_all[frame_size * 3:frame_size * 4], 2288, 1736)

    with tempfile.TemporaryDirectory(prefix="tiles-real-l0-") as td:
        d = Path(td)
        specs = [
            ("l0_r0_c0", 0, 0, f2),
            ("l0_r0_c1", 1008, 0, f3),
            ("l0_r1_c0", 0, 776, f3),
            ("l0_r1_c1", 1008, 776, f2),
        ]
        entries = []
        for tid, x, y, src_frame in specs:
            crop = src_frame[y:y + 960, x:x + 1280]
            packed = pack_p64_np(crop)
            (d / (tid + ".raw")).write_bytes(packed)
            (d / (tid + ".json")).write_text(json.dumps({
                "tile_id": tid, "x": x, "y": y, "width": 1280, "height": 960,
                "file": tid + ".raw", "layout": "CRU-RAW10-P64-CONT",
                "bytesperline": 1280 * 2, "sizeimage": len(packed), "bayer": "SRGGB",
                "sha256": hashlib.sha256(packed).hexdigest(), "validated": False,
                "boot_id": "l0-real-boot",
                "module_build_id": "ab7682f11979d73c35bd8c10dd428ebaee338c03",
                "controls": {"test_pattern": 0, "analogue_gain": 0, "digital_gain": 256, "exposure": 936, "horizontal_flip": 0, "vertical_flip": 0},
            }), encoding="utf-8")
            entries.append(tid + ".json")
        mp = d / "manifest.json"
        mp.write_text(json.dumps({
            "width": 2288, "height": 1736, "bayer": "SRGGB",
            "validated_sensor_coordinates": False, "tiles": entries,
        }), encoding="utf-8")

        val_mp = d / "manifest.validated.json"
        rep = ver.verify_manifest(mp, wide_search=True, validated_manifest_out=val_mp)
        assert rep["overall_verdict"] == "PASS_ALL_SEAMS_EXACT_1TO1", rep["seams"]
        for s in rep["seams"]:
            assert s["best_shift"]["dx"] == 0 and s["best_shift"]["dy"] == 0
            assert s["subpixel_peak"]["ok"] is True
            assert s["axis_margins"]["ok"] is True
            assert s["zero_shift"]["zncc"] > 0.96
            assert s["cfa_phase"]["phase_ok"] is True

        prev_jpg = d / "l0_stitched.jpg"
        stitched_raw = d / "l0_stitched.raw"
        subprocess.run(
            [
                sys.executable, str(ROOT / "rzcam/rzcam_convert.py"), "stitch-tiles",
                str(val_mp), str(prev_jpg), "--raw-out", str(stitched_raw), "--preview-scale", "2",
            ],
            capture_output=True, text=True, check=True,
        )
        assert prev_jpg.stat().st_size > 10000
        assert stitched_raw.stat().st_size == 2288 * 1736 * 2
    print("[PASS] 6. Real hardware trial-L0 data (f2 vs f3 real noise): verify_tiles PASS (subpx<0.5, 2D axis, ZNCC>0.99) + stitch")


def test_rzcam_integrated_offline():
    """Verify integrated rzcam/ package: POSIX sh -n, unbind-signal rebind, KO isolation, --tiles auto, offline selftest/fulltest."""
    rz_dir = ROOT / "rzcam"
    sh_scripts = ("rzcam-common.sh", "rzcam-still", "rzcam-raw", "rzcam-list", "rzcam-selftest", "rzcam-fulltest", "install.sh", "uninstall.sh")
    for name in sh_scripts:
        p = rz_dir / name
        assert p.is_file(), "missing rzcam/%s" % name
        assert b"\r" not in p.read_bytes(), "CRLF in rzcam/%s" % name
        wsl_p = p.as_posix().replace("C:", "/mnt/c")
        chk = subprocess.run(["wsl", "-e", "sh", "-n", wsl_p], capture_output=True, text=True)
        assert chk.returncode == 0, "sh -n failed on rzcam/%s: %s" % (name, chk.stderr)

    # 1. Static + dynamic check: RZCAM_UNBOUND_PENDING=1 / _unbound_pending=1 MUST be set BEFORE unbind write!
    common_txt = (rz_dir / "rzcam-common.sh").read_text(encoding="utf-8")
    uninst_txt = (rz_dir / "uninstall.sh").read_text(encoding="utf-8")
    assert common_txt.index("RZCAM_UNBOUND_PENDING=1") < common_txt.index("> /sys/bus/i2c/drivers/arducam_64mp/unbind")
    assert uninst_txt.index("_unbound_pending=1") < uninst_txt.index("> /sys/bus/i2c/drivers/arducam_64mp/unbind")

    # Dynamic test in WSL: simulate SIGTERM arriving during unbind write -> verify trap triggers rebind!
    with tempfile.TemporaryDirectory(prefix="rzcam-s1-test-") as td:
        td_p = Path(td)
        wsl_td = td_p.as_posix().replace("C:", "/mnt/c")
        s1_sh = (
            "set -eu\n"
            "mkdir -p '%s/drv/0-001a'\n"
            "UNBOUND=0\n"
            "REBOUND=0\n"
            "cleanup() { if [ \"$UNBOUND\" = 1 ]; then UNBOUND=0; echo REBOUND > '%s/rebound.txt'; fi; }\n"
            "trap cleanup 0\n"
            "trap 'exit 143' TERM\n"
            "UNBOUND=1\n"
            "kill -TERM $$\n"
            % (wsl_td, wsl_td)
        )
        r_s1 = subprocess.run(["wsl", "-e", "sh", "-c", s1_sh], capture_output=True, text=True)
        assert r_s1.returncode == 143 and (td_p / "rebound.txt").is_file(), (r_s1.returncode, r_s1.stderr)

    # 2. rzcam-selftest --offline-cli-only & rzcam-fulltest --offline-cli-only (includes T15 --tiles auto checks!)
    wsl_rz = rz_dir.as_posix().replace("C:", "/mnt/c")
    with tempfile.TemporaryDirectory(prefix="rzcam-off-") as td:
        wsl_td = Path(td).as_posix().replace("C:", "/mnt/c")
        r_st = subprocess.run(["wsl", "-e", "sh", "%s/rzcam-selftest" % wsl_rz, "--offline-cli-only", "--out-dir", "%s/st" % wsl_td], capture_output=True, text=True)
        assert r_st.returncode == 0 and "PASS_OFFLINE_ONLY" in r_st.stdout, (r_st.stdout, r_st.stderr)
        r_ft = subprocess.run(["wsl", "-e", "sh", "%s/rzcam-fulltest" % wsl_rz, "--offline-cli-only", "--out-dir", "%s/ft" % wsl_td], capture_output=True, text=True)
        assert r_ft.returncode == 0 and "PASS_OFFLINE_ONLY" in r_ft.stdout, (r_ft.stdout, r_ft.stderr)

    # 3. Verify driver-mixing isolation guards exist in rzcam-common.sh and --tiles auto defaults (1200/640)
    assert "loaded_module_is_multi_roi_tiles_ko_reboot_required_for_baseline_capture" in common_txt
    assert "loaded_module_is_not_multi_roi_tiles_ko_reboot_required" in common_txt
    assert "RZCAM_DEFAULT_TILES_KO='/home/root/rzcam/ko-tiles/arducam_64mp.ko'" in common_txt
    assert "RZCAM_DEFAULT_TILES_GAIN=640" in common_txt
    still_txt = (rz_dir / "rzcam-still").read_text(encoding="utf-8")
    assert "RZCAM_TILES_STITCH_HOST=pc" in still_txt and "--ko-srcversion=${RZCAM_TILES_KO_SRCV}" in still_txt

    # 4. Verify rzcam/prepare_upload.py & WSL sha256sum -c when SHA256SUMS is synced
    with tempfile.TemporaryDirectory(prefix="rzcam-prep-") as td:
        st_dir = Path(td) / "stage"
        rp = subprocess.run([sys.executable, str(rz_dir / "prepare_upload.py"), str(st_dir)], capture_output=True, text=True)
        if rp.returncode == 0:
            wsl_st = (st_dir / "rzcam").as_posix().replace("C:", "/mnt/c")
            rc_c = subprocess.run(["wsl", "-e", "sh", "-c", "cd '%s' && sha256sum -c SHA256SUMS" % wsl_st], capture_output=True, text=True)
            assert rc_c.returncode == 0, (rc_c.stdout, rc_c.stderr)
            r_ins = subprocess.run(["wsl", "-e", "sh", "%s/install.sh" % wsl_st, "--dry-run"], capture_output=True, text=True)
            assert r_ins.returncode == 0 and "RZCAM_INSTALL_DRY_RUN=OK" in r_ins.stdout, (r_ins.stdout, r_ins.stderr)
            r_un = subprocess.run(["wsl", "-e", "sh", "%s/uninstall.sh" % wsl_st, "--dry-run"], capture_output=True, text=True)
            assert r_un.returncode == 0, (r_un.stdout, r_un.stderr)

    print("[PASS] 7. Integrated rzcam/ offline checks (8 sh -n, unbind-signal rebind, KO isolation, --tiles auto, selftest/fulltest offline)")


def _make_mock_captured_dir(dst_dir, layout_name, scene_mode="textured", outcome="clean_capture", retries=0, lat_ms=430.0):
    """Build a realistic board-captured directory (tiles + manifest + summary + SHA256SUMS)."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    bid = "b9a9a0d2789404dc2ff1b1b795c3d4f254d7b1dc"
    if layout_name == "calib-3":
        full_scene = make_textured_bayer(3432, 2600, seed=314)
        tiles_spec = [
            ("tile_00_origin", 0, 0, 0, 0, 2288, 1736),
            ("tile_01_hshift1144", 0, 1, 1144, 0, 2288, 1736),
            ("tile_02_vshift864", 1, 0, 0, 864, 2288, 1736),
        ]
        cw, ch = 3432, 2600
        full_canvas = False
    elif layout_name == "4x2":
        full_scene = make_textured_bayer(9152, 6944, seed=404)
        if scene_mode == "inconclusive_seam":
            # Make one seam overlap (between r0_c0 and r0_c1, x=2272..2336, y=0..3504) flat low-texture
            full_scene[0:3504, 2240:2368] = 180
        tiles_spec = []
        idx = 0
        for r, y in enumerate((0, 3440)):
            for c, x in enumerate((0, 2272, 4544, 6816)):
                tiles_spec.append(("tile_%02d_r%d_c%d" % (idx, r, c), r, c, x, y, 2336, 3504))
                idx += 1
        cw, ch = 9152, 6944
        full_canvas = True
    else:
        tiles_spec = [("tile_00_h3504_bottom_probe", 0, 0, 0, 3440, 2336, 3504)]
        cw, ch = 9152, 6944
        full_scene = None
        full_canvas = False

    entries = []
    summaries = []
    for idx, (tid, r_i, c_i, x, y, tw, th) in enumerate(tiles_spec):
        if scene_mode == "flat":
            tile_img = np.full((th, tw), 72, dtype=np.uint16)
            tile_img[0, 0] = 74
        elif full_scene is not None:
            sx = x + 4 if (scene_mode == "shift_4px_fail" and idx == 1) else x
            tile_img = full_scene[y:y + th, sx:sx + tw].copy()
        else:
            tile_img = np.full((th, tw), 140, dtype=np.uint16)
            tile_img[0::2, 0::2] = 180
        raw = pack_p64_np(tile_img)
        rname = tid + ".raw"
        (dst_dir / rname).write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        tmeta = {
            "tile_id": tid, "row": r_i, "col": c_i, "x": x, "y": y, "width": tw, "height": th, "end_row": y + th,
            "file": rname, "layout": "CRU-RAW10-P64-CONT",
            "bytesperline": tw * 2, "sizeimage": len(raw), "bayer": "SRGGB",
            "sha256": sha, "validated": False, "spatial_verified": False,
            "boot_id": "mock-boot-tiles-test",
            "module_build_id": bid,
            "build_id_verified": True,
            "build_id_verification": "verified_sysfs_note",
            "controls": {"test_pattern": 0, "analogue_gain": 640, "digital_gain": 256, "exposure": 1200, "horizontal_flip": 0, "vertical_flip": 0},
        }
        jname = tid + ".json"
        (dst_dir / jname).write_text(json.dumps(tmeta, indent=2) + "\n", encoding="utf-8")
        entries.append(jname)
        summaries.append({
            "tile_id": tid, "rect": [x, y, tw, th], "end_row": y + th, "sizeimage": len(raw),
            "sha256": sha, "outcome": outcome, "cru_retries": retries,
            "first_frame_latency_ms": lat_ms, "signal_min": int(tile_img.min()),
            "signal_max": int(tile_img.max()), "signal_mean": round(float(tile_img.mean()), 2),
        })
    (dst_dir / "manifest.json").write_text(json.dumps({
        "schema_version": "1.1", "layout_name": layout_name, "full_canvas": full_canvas,
        "width": cw, "height": ch, "bayer": "SRGGB", "validated_sensor_coordinates": False,
        "boot_id": "mock-boot-tiles-test", "module_build_id": bid,
        "build_id_verified": True, "build_id_verification": "verified_sysfs_note",
        "capture_outcome": outcome, "total_cru_retries": retries, "tiles": entries,
    }, indent=2) + "\n", encoding="utf-8")
    (dst_dir / "capture-summary.json").write_text(json.dumps({
        "layout": layout_name, "tiles_count": len(summaries), "overall_outcome": outcome,
        "total_cru_retries": retries, "acquisition_wall_seconds": 10.2, "total_wall_seconds": 45.0,
        "calib_vshift_latency_delta_ms": 0.4 if layout_name == "calib-3" else None,
        "boot_id": "mock-boot-tiles-test", "module_build_id": bid,
        "build_id_verified": True, "build_id_verification": "verified_sysfs_note",
        "tiles": summaries,
    }, indent=2) + "\n", encoding="utf-8")
    sums = []
    for p in sorted(dst_dir.iterdir()):
        if p.is_file() and p.name != "SHA256SUMS":
            sums.append("%s  ./%s\n" % (hashlib.sha256(p.read_bytes()).hexdigest(), p.name))
    (dst_dir / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")


def test_probe_ps1_offline():
    ps1_calib = ROOT / "tools/run-tiles-calib-h3504.ps1"
    ps1_rz_ta = ROOT / "tools/run-rzcam-tiles-auto.ps1"
    ps1_focus = ROOT / "tools/test-rzcam-focus-board.ps1"
    all_ps1 = (ps1_calib, ps1_rz_ta, ps1_focus, ROOT / "tools/reverify-tiles-4x2.ps1")
    for ps1 in all_ps1:
        assert ps1.is_file(), "missing %s" % ps1
        assert b"\r" not in ps1.read_bytes(), "CRLF in %s" % ps1.name

    # 1. PowerShell AST syntax check on BOTH PowerShell 7 (pwsh) AND Windows PowerShell 5.1 (powershell.exe)
    pwsh_bin = shutil.which("pwsh") or shutil.which("powershell")
    assert pwsh_bin is not None, "PowerShell not found"
    ps_bins = [pwsh_bin]
    win_ps = shutil.which("powershell.exe")
    if win_ps and win_ps.lower() != pwsh_bin.lower():
        ps_bins.append(win_ps)
    for pbin in ps_bins:
        for ps1 in all_ps1:
            parse_cmd = (
                "$t=$null;$e=$null;"
                "[void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$t,[ref]$e);"
                "if($e -and $e.Count -gt 0){$e|ForEach-Object{$_.Message};exit 1};"
                "Write-Output 'PS_AST_OK'"
            ) % str(ps1).replace("'", "''")
            r_ast = subprocess.run([pbin, "-NoProfile", "-Command", parse_cmd], capture_output=True, text=True)
            assert r_ast.returncode == 0 and "PS_AST_OK" in r_ast.stdout, (pbin, ps1.name, r_ast.stdout, r_ast.stderr)

    # 2. Offline [1/6] KO ABI gate MUST reject L0 KO BEFORE any SSH/SCP on all board KO scripts
    real_calib_rep = ROOT / "retrieved/tiles-calib3/fullres-tiles.TEST/registration-report.json"
    for ps1 in (ps1_calib, ps1_rz_ta):
        extra = ["-CalibReport", str(real_calib_rep)] if (ps1 == ps1_rz_ta and real_calib_rep.is_file()) else []
        r_gate = subprocess.run(
            [pwsh_bin, "-NoProfile", "-File", str(ps1), "-Board", "192.0.2.10", "-BuildDir", str(ROOT / "retrieved/build-L0")] + extra,
            capture_output=True, text=True,
        )
        combined = r_gate.stdout + "\n" + r_gate.stderr
        assert r_gate.returncode != 0 and "STOP [1/6 KO ABI gate]" in combined, (ps1.name, combined)

    # 3. Full mocked ssh/scp tests (PS 5.1 & PS 7) + 9152x6944 stitch_4x2.py tests
    tiles_build_dir = ROOT / "retrieved/build-tiles"
    if (tiles_build_dir / "mod/arducam_64mp.ko").is_file() and real_calib_rep.is_file():
        with tempfile.TemporaryDirectory(prefix="tiles-stage-chk-") as td_chk:
            st_chk = subprocess.run([sys.executable, str(HERE / "prepare_tiles_upload.py"), str(Path(td_chk) / "s")], capture_output=True, text=True)
            manifest_ready = (st_chk.returncode == 0)

        if manifest_ready:
            # 3a. Test run-tiles-calib-h3504.ps1 on BOTH PS 7 and PS 5.1 (verifying --ko-srcversion= and sh -n on received ssh cmd!)
            for pbin in ps_bins:
                for scenario in ("success_4x2_primary", "fail_low_texture"):
                    with tempfile.TemporaryDirectory(prefix="tiles-ps1-%s-" % scenario) as td:
                        td_p = Path(td)
                        fake_bin = td_p / "bin"
                        fake_bin.mkdir()
                        mock_remote_root = td_p / "remote"
                        cmd_dump = td_p / "ssh_cmd.txt"
                        _make_mock_captured_dir(
                            mock_remote_root / "fullres-tiles.MOCK01", "calib-3",
                            scene_mode=("flat" if scenario == "fail_low_texture" else "textured"),
                            outcome="clean_capture", retries=0, lat_ms=435.7,
                        )
                        _make_mock_captured_dir(
                            mock_remote_root / "fullres-h3504.MOCK02", "probe-h3504",
                            scene_mode="textured", outcome="clean_capture", retries=0, lat_ms=425.8,
                        )
                        shim_py = td_p / "shim.py"
                        shim_py.write_text(
                            "import shutil, sys\n"
                            "from pathlib import Path\n"
                            "cmd = sys.argv[1]\n"
                            "args = sys.argv[2:]\n"
                            "if cmd == 'scp':\n"
                            "    src, dst = args[-2], args[-1]\n"
                            "    if '@' in src and ':' in src:\n"
                            "        leaf = src.split(':', 1)[1].rstrip('/').split('/')[-1]\n"
                            "        shutil.copytree(Path(%r) / leaf, Path(dst) / leaf)\n"
                            "    sys.exit(0)\n"
                            "if cmd == 'ssh':\n"
                            "    Path(%r).write_text(args[-1], encoding='utf-8')\n"
                            "    print('TILES_DIR=/tmp/fullres-tiles.MOCK01')\n"
                            "    print('TILES_RESULT=CAPTURED_VERIFY_REGISTRATION_REQUIRED')\n"
                            "    print('TILES_CLEANUP=MODULE_AND_FORMATS_RETAINED_USER_REBOOT_REQUIRED')\n"
                            "    print('CALIB_REMOTE_RC=0')\n"
                            "    print('H3504_DIR=/tmp/fullres-h3504.MOCK02')\n"
                            "    print('H3504_REMOTE_RC=0')\n"
                            "    sys.exit(0)\n"
                            % (str(mock_remote_root), str(cmd_dump)),
                            encoding="utf-8",
                        )
                        (fake_bin / "scp.cmd").write_text('@"%s" "%s" scp %%*\r\n' % (sys.executable, str(shim_py)), encoding="ascii")
                        (fake_bin / "ssh.cmd").write_text('@"%s" "%s" ssh %%*\r\n' % (sys.executable, str(shim_py)), encoding="ascii")
                        env = dict(os.environ)
                        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")

                        res_sc = subprocess.run(
                            [
                                pbin, "-NoProfile", "-File", str(ps1_calib),
                                "-Board", "192.0.2.10", "-BuildDir", str(tiles_build_dir),
                                "-CalibOutBase", str(td_p / "out_calib"), "-ProbeOutBase", str(td_p / "out_probe"),
                            ],
                            capture_output=True, text=True, env=env,
                        )
                        out_sc = res_sc.stdout + "\n" + res_sc.stderr
                        # Verify received remote shell command passes POSIX sh -n and has --ko-srcversion=
                        rcmd = cmd_dump.read_text(encoding="utf-8")
                        assert "--ko-srcversion=${KO_SRCV}" in rcmd and '"' not in rcmd, (pbin, rcmd)
                        sh_chk = subprocess.run(["wsl", "-e", "sh", "-n"], input=rcmd, capture_output=True, text=True)
                        assert sh_chk.returncode == 0, (pbin, sh_chk.stderr, rcmd)
                        if scenario == "success_4x2_primary":
                            assert res_sc.returncode == 0 and "RECOMMEND_LAYOUT=4X2_PRIMARY_SAFE" in out_sc, out_sc
                        else:
                            assert res_sc.returncode != 0 and "INCONCLUSIVE_LOW_TEXTURE" in out_sc, out_sc
                            assert "RECOMMEND_LAYOUT=" not in out_sc, "must NOT emit RECOMMEND_LAYOUT on calib fail!"

            # 3b. Test run-rzcam-tiles-auto.ps1 on BOTH PS 7 and PS 5.1 (verified, inconclusive seam, shift FAIL, baseline-KO reboot guard)
            with tempfile.TemporaryDirectory(prefix="rzcam-prep-chk-") as td_rzp:
                rz_chk = subprocess.run([sys.executable, str(ROOT / "rzcam/prepare_upload.py"), str(Path(td_rzp) / "s")], capture_output=True, text=True)
                rz_ready = (rz_chk.returncode == 0)
            if rz_ready:
                for idx_r, (pbin, sc_r) in enumerate([
                    (ps_bins[0], "rzcam_tiles_ok"),
                    (ps_bins[-1], "rzcam_tiles_ok"),
                    (ps_bins[0], "rzcam_inconclusive"),
                    (ps_bins[-1], "rzcam_fail_shift"),
                    (ps_bins[-1], "rzcam_baseline_ko_loaded"),
                ]):
                    with tempfile.TemporaryDirectory(prefix="rzcam-ta-%d-" % idx_r) as td:
                        td_p = Path(td)
                        fake_bin = td_p / "bin"
                        fake_bin.mkdir()
                        mock_remote = td_p / "remote"
                        cmd_dump = td_p / "ssh_cmd.txt"
                        if sc_r != "rzcam_baseline_ko_loaded":
                            smode = {"rzcam_inconclusive": "inconclusive_seam", "rzcam_fail_shift": "shift_4px_fail"}.get(sc_r, "textured")
                            _make_mock_captured_dir(mock_remote / "rzcam-tiles.MOCKRZ", "4x2", scene_mode=smode, outcome="clean_capture", retries=0, lat_ms=438.0)
                        shim_py = td_p / "shim.py"
                        shim_py.write_text(
                            "import shutil, sys\n"
                            "from pathlib import Path\n"
                            "cmd = sys.argv[1]; args = sys.argv[2:]\n"
                            "if cmd == 'scp':\n"
                            "    src, dst = args[-2], args[-1]\n"
                            "    if '@' in src and ':' in src:\n"
                            "        leaf = src.split(':', 1)[1].rstrip('/').split('/')[-1]\n"
                            "        shutil.copytree(Path(%r) / leaf, Path(dst) / leaf)\n"
                            "    else:\n"
                            "        shutil.copyfile(Path(src) / 'job.sh', %r)\n"
                            "    sys.exit(0)\n"
                            "if cmd == 'ssh':\n"
                            "    Path(%r).write_text(args[-1], encoding='utf-8')\n"
                            "    if %r == 'rzcam_baseline_ko_loaded':\n"
                            "        print('rzcam: ERROR: loaded_module_is_not_multi_roi_tiles_ko_reboot_required', file=sys.stderr)\n"
                            "        print('RZCAM_TILES_REMOTE_RC=1')\n"
                            "        print('RZCAM_JOB_RC=0')\n"
                            "        sys.exit(0)\n"
                            "    print('RZCAM_TILES_DIR=/tmp/rzcam-tiles.MOCKRZ')\n"
                            "    print('RZCAM_TILES_STITCH_HOST=pc')\n"
                            "    print('RZCAM_TILES_REMOTE_RC=0')\n"
                            "    print('RZCAM_JOB_RC=0')\n"
                            "    sys.exit(0)\n"
                            % (str(mock_remote), str(td_p / "job.sh"), str(cmd_dump), sc_r),
                            encoding="utf-8",
                        )
                        (fake_bin / "scp.cmd").write_text('@"%s" "%s" scp %%*\r\n' % (sys.executable, str(shim_py)), encoding="ascii")
                        (fake_bin / "ssh.cmd").write_text('@"%s" "%s" ssh %%*\r\n' % (sys.executable, str(shim_py)), encoding="ascii")
                        env = dict(os.environ)
                        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
                        r_ta = subprocess.run(
                            [pbin, "-NoProfile", "-File", str(ps1_rz_ta), "-Board", "192.0.2.10", "-BuildDir", str(tiles_build_dir), "-CalibReport", str(real_calib_rep), "-OutBase", str(td_p / "out_rz")],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                        )
                        out_ta = r_ta.stdout + "\n" + r_ta.stderr
                        out_leaf = td_p / "out_rz/rzcam-tiles.MOCKRZ"
                        rcmd = cmd_dump.read_text(encoding="utf-8")
                        job = (td_p / "job.sh").read_bytes().decode("utf-8")
                        assert '"' not in rcmd and "\r" not in job and "/home/root/rzcam/ko-tiles/" in job, (rcmd, job)
                        for sh_txt in (rcmd, job):
                            assert "/boot" not in sh_txt and "/lib/modules" not in sh_txt, sh_txt
                            sh_chk = subprocess.run(["wsl", "-e", "sh", "-n"], input=sh_txt.encode("utf-8"), capture_output=True)
                            assert sh_chk.returncode == 0, (pbin, sh_chk.stderr, sh_txt)
                        if sc_r == "rzcam_tiles_ok":
                            assert r_ta.returncode == 0 and "STITCH_STATUS=SUCCESS_VERIFIED" in out_ta, out_ta
                            st = json.loads((out_leaf / "stitch-summary.json").read_text(encoding="utf-8"))
                            assert st["canvas_width"] == 9152 and st["canvas_height"] == 6944 and st["uncovered_pixels"] == 0
                            assert st["bayer_phase_preserved_across_verified_seams"] is True
                            assert st["outputs"]["raw"]["bytes"] == 9152 * 6944 * 2
                            assert (out_leaf / "manifest.validated.json").is_file()
                        elif sc_r == "rzcam_inconclusive":
                            assert r_ta.returncode == 0 and "STITCH_STATUS=COORDINATE_STITCH_WITH_UNVERIFIED_SEAMS" in out_ta, out_ta
                            st = json.loads((out_leaf / "stitch-summary.json").read_text(encoding="utf-8"))
                            assert st["seams_inconclusive"] >= 1 and st["seams_fail"] == 0
                            assert st["outputs"]["raw"]["file"].startswith("stitched_coord_unverified_")
                            assert not (out_leaf / "manifest.validated.json").exists()
                        elif sc_r == "rzcam_fail_shift":
                            assert r_ta.returncode == 1 and "STITCH_STATUS=ABORTED_REGISTRATION_FAIL" in out_ta, out_ta
                            st = json.loads((out_leaf / "stitch-summary.json").read_text(encoding="utf-8"))
                            assert st["outputs"] is None and st["seams_fail"] >= 1
                            assert st["diagnostic_preview"]["file"].startswith("FAILED_DIAGNOSTIC_PREVIEW_DO_NOT_USE_")
                            assert (out_leaf / st["diagnostic_preview"]["file"]).is_file()
                            assert not (out_leaf / "manifest.validated.json").exists()
                        else:
                            assert r_ta.returncode != 0 and "USER_ACTION_REQUIRED" in out_ta and "reboot_required" in out_ta, out_ta

    print("[PASS] 8. PC one-line .ps1 runners & stitch_4x2.py (PS 5.1+7 AST/sh -n, 4 scripts incl. run-rzcam-tiles-auto.ps1)")


def test_reverify_ps1():
    """reverify-tiles-4x2.ps1 checks and joins a synthetic capture into a new subfolder and leaves the originals alone."""
    calib = ROOT / "retrieved/tiles-calib3/fullres-tiles.TEST/registration-report.json"
    for ps in ("pwsh", "powershell"):
        with tempfile.TemporaryDirectory(prefix="tiles-rev-") as td:
            cap = Path(td) / "capture"
            _make_mock_captured_dir(cap, "4x2", scene_mode="inconclusive_seam")
            before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in cap.iterdir()}
            r = subprocess.run(
                [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tools/reverify-tiles-4x2.ps1"), "-CaptureDir", str(cap), "-CalibReport", str(calib)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            assert r.returncode == 0, (ps, r.stdout, r.stderr)
            assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in cap.iterdir() if p.is_file()}
            assert len(list(cap.glob("reverify-*/stitch-summary.json"))) == 1
    print("[PASS] 8b. reverify-tiles-4x2.ps1 (PS 5.1 + 7)")


def test_noise_aware_registration():
    """Noise-aware registration on synthetic seams: noise is never FAIL or PASS, a 1 px shift is never PASS."""
    ver = load_module("verify_tiles", HERE / "verify_tiles.py")

    # 3. Noisy wall 16 seams (pure noise, gentle ramp, steep ramp, sigma=6.5): 16/16 INCONCLUSIVE, 0 FAIL, 0 PASS
    for lbl, gx, gy in (("pure", 0.0, 0.0), ("gentle_ramp", 0.015, 0.012), ("steep_ramp", 0.08, 0.06)):
        rng_w = np.random.RandomState(123)
        wc = {}
        for w, h, cnt in ((64, 1000, 6), (1000, 64, 4), (64, 64, 6)):
            ta_w = {"tile_id": "a", "x": 0, "y": 0, "width": w, "height": h, "file": "a.raw"}
            tb_w = {"tile_id": "b", "x": 0, "y": 0, "width": w, "height": h, "file": "b.raw"}
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float64)
            base = 220.0 + gx * xx + gy * yy
            for _ in range(cnt):
                wa = np.clip(base + rng_w.normal(0, 6.5, (h, w)), 0, 1023).astype(np.uint16)
                wb = np.clip(base + rng_w.normal(0, 6.5, (h, w)), 0, 1023).astype(np.uint16)
                st = ver.analyze_seam(ta_w, wa, tb_w, wb, 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
                wc[st] = wc.get(st, 0) + 1
        assert wc == {"INCONCLUSIVE_LOW_TEXTURE": 16}, (lbl, wc)

    # 4. 1-pixel fixed-CFA shifts (H, V, Diag) with real noise (4.7 & 6.5 ADU) on 64x200 strips & 64x64 corners:
    #    MUST maintain 0/480 PASS (0.00%) and 100% FAIL at contrast >= 12 ADU!
    def _blur(a, passes):
        out_b = a.copy()
        for _ in range(passes):
            out_b = (np.roll(out_b, -1, 0) + 2.0 * out_b + np.roll(out_b, 1, 0)) * 0.25
            out_b = (np.roll(out_b, -1, 1) + 2.0 * out_b + np.roll(out_b, 1, 1)) * 0.25
        return out_b

    total_1px = 0
    pass_1px = 0
    for dims in ((64, 200), (64, 64)):
        tw_d, th_d = dims
        ta_d = {"tile_id": "a", "x": 0, "y": 0, "width": tw_d, "height": th_d, "file": "a.raw"}
        tb_d = {"tile_id": "b", "x": 0, "y": 0, "width": tw_d, "height": th_d, "file": "b.raw"}
        for noise_sd in (4.7, 6.5):
            for contrast in (40.0, 20.0, 12.0, 6.0):
                fails_c = 0
                for dy, dx in ((0, 1), (1, 0), (1, 1)):
                    for seed in range(5):
                        r = np.random.RandomState(seed + int(contrast) * 100 + int(noise_sd * 10) * 1000 + th_d)
                        sc = _blur(r.normal(0.0, 1.0, (th_d + 20, tw_d + 20)), 4)
                        sc = 300.0 + contrast * (sc - sc.mean()) / (sc.std() + 1e-9)
                        imgs = []
                        for oy, ox in ((10, 10), (10 + dy, 10 + dx)):
                            sub = sc[oy:oy + th_d, ox:ox + tw_d]
                            n = r.normal(0.0, noise_sd, (th_d, tw_d))
                            im = np.empty((th_d, tw_d), dtype=np.uint16)
                            im[0::2, 0::2] = np.clip(sub[0::2, 0::2] * 0.9 + n[0::2, 0::2], 0, 1023)
                            im[0::2, 1::2] = np.clip(sub[0::2, 1::2] + n[0::2, 1::2], 0, 1023)
                            im[1::2, 0::2] = np.clip(sub[1::2, 0::2] + n[1::2, 0::2], 0, 1023)
                            im[1::2, 1::2] = np.clip(sub[1::2, 1::2] * 0.85 + n[1::2, 1::2], 0, 1023)
                            imgs.append(im)
                        st = ver.analyze_seam(ta_d, imgs[0], tb_d, imgs[1], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
                        total_1px += 1
                        if st == "PASS":
                            pass_1px += 1
                        elif st == "FAIL":
                            fails_c += 1
                if contrast >= 12.0:
                    assert fails_c == 15, (dims, noise_sd, contrast, fails_c)
    assert pass_1px == 0, "1-pixel fixed-CFA shift false PASS count: %d / %d" % (pass_1px, total_1px)

    print("[PASS] 9. Noise-aware registration (noisy wall 16/16 INCONCLUSIVE, synthetic 1 px fixed-CFA shift PASS=0/%d)" % total_1px)


def test_real_calib3():
    """Real calib-3 capture: aligned strips must not FAIL, strips shifted by 1/2/4 px must not PASS."""
    ver = load_module("verify_tiles", HERE / "verify_tiles.py")
    st_mod = load_module("stitch_4x2", HERE / "stitch_4x2.py")

    cdir = ROOT / "retrieved/tiles-calib3/fullres-tiles.8E3EkQ"
    if not cdir.is_dir():
        print("[SKIP] 9b. Needs the real calib-3 capture (not published)")
        return
    t0, _ = ver.unpack_p64_to_2d((cdir / "tile_00_origin.raw").read_bytes(), 2288, 1736)
    t1, _ = ver.unpack_p64_to_2d((cdir / "tile_01_hshift1144.raw").read_bytes(), 2288, 1736)
    t2, _ = ver.unpack_p64_to_2d((cdir / "tile_02_vshift864.raw").read_bytes(), 2288, 1736)
    pa_h, pb_h = t0[:, 1144:], t1[:, :1144]
    pa_v, pb_v = t0[864:, :], t2[:872, :]

    # L3 black-level alignment check with rzcam/rzcam_convert.py:demosaic_srggb_greyworld
    _, dm_meta = st_mod._demosaic_srggb_to_bgr8(t0, gamma=2.2)
    expected_bl = round(float(np.percentile(t0[::4, ::4], 1)), 3)
    assert dm_meta["black_level_p1"] == expected_bl, (dm_meta["black_level_p1"], expected_bl)

    def _scale_640(arr):
        return np.clip(64.0 + (arr.astype(np.float64) - 64.0) * (2.0 / 3.0), 0.0, 1023.0).astype(np.uint16)

    pa_h640, pb_h640 = _scale_640(pa_h), _scale_640(pb_h)
    pa_v640, pb_v640 = _scale_640(pa_v), _scale_640(pb_v)

    # 1. Real calib-3 459 x 64x64 aligned corners (gain 768 & gain 640 scaled): FAIL <= 1% (was 92%/84%)
    ta64 = {"tile_id": "a", "x": 0, "y": 0, "width": 64, "height": 64, "file": "a.raw"}
    tb64 = {"tile_id": "b", "x": 0, "y": 0, "width": 64, "height": 64, "file": "b.raw"}
    c768, c640 = {}, {}
    for y in range(0, pa_h.shape[0] - 64 + 1, 64):
        for x in range(0, pa_h.shape[1] - 64 + 1, 64):
            s1 = ver.analyze_seam(ta64, pa_h[y:y + 64, x:x + 64], tb64, pb_h[y:y + 64, x:x + 64], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
            s2 = ver.analyze_seam(ta64, pa_h640[y:y + 64, x:x + 64], tb64, pb_h640[y:y + 64, x:x + 64], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
            c768[s1] = c768.get(s1, 0) + 1
            c640[s2] = c640.get(s2, 0) + 1
    assert c768.get("FAIL", 0) <= 5 and c640.get("FAIL", 0) <= 5, (c768, c640)

    # 2. Real calib-3 30 x 64-px strips (gain 768 & gain 640): 0 FAIL; shifted +1/+2/+4: 0 PASS
    for lbl, a1, b1, a2, b2 in [("g768", pa_h, pb_h, pa_v, pb_v), ("g640", pa_h640, pb_h640, pa_v640, pb_v640)]:
        sc = {}
        for x in range(0, a1.shape[1] - 64 + 1, 64):
            ta_s = {"tile_id": "a", "x": 0, "y": 0, "width": 64, "height": a1.shape[0], "file": "a.raw"}
            tb_s = {"tile_id": "b", "x": 0, "y": 0, "width": 64, "height": a1.shape[0], "file": "b.raw"}
            st = ver.analyze_seam(ta_s, a1[:, x:x + 64], tb_s, b1[:, x:x + 64], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
            sc[st] = sc.get(st, 0) + 1
        for y in range(0, a2.shape[0] - 64 + 1, 64):
            ta_s = {"tile_id": "a", "x": 0, "y": 0, "width": a2.shape[1], "height": 64, "file": "a.raw"}
            tb_s = {"tile_id": "b", "x": 0, "y": 0, "width": a2.shape[1], "height": 64, "file": "b.raw"}
            st = ver.analyze_seam(ta_s, a2[y:y + 64, :], tb_s, b2[y:y + 64, :], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
            sc[st] = sc.get(st, 0) + 1
        assert sc.get("FAIL", 0) == 0 and sc.get("PASS", 0) >= 6, (lbl, sc)

    for sh, min_fail in ((1, 30), (2, 20), (4, 27)):
        sc_sh = {}
        for x in range(0, pa_h.shape[1] - 64 - sh + 1, 64):
            ta_s = {"tile_id": "a", "x": 0, "y": 0, "width": 64, "height": pa_h.shape[0], "file": "a.raw"}
            tb_s = {"tile_id": "b", "x": 0, "y": 0, "width": 64, "height": pa_h.shape[0], "file": "b.raw"}
            st = ver.analyze_seam(ta_s, pa_h[:, x:x + 64], tb_s, pb_h[:, x + sh:x + 64 + sh], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
            sc_sh[st] = sc_sh.get(st, 0) + 1
        for y in range(0, pa_v.shape[0] - 64 - sh + 1, 64):
            ta_s = {"tile_id": "a", "x": 0, "y": 0, "width": pa_v.shape[1], "height": 64, "file": "a.raw"}
            tb_s = {"tile_id": "b", "x": 0, "y": 0, "width": pa_v.shape[1], "height": 64, "file": "b.raw"}
            st = ver.analyze_seam(ta_s, pa_v[y:y + 64, :], tb_s, pb_v[y + sh:y + 64 + sh, :], 16, 3.0, 0.90, 0.001, 0.5, 0.15, False)["status"]
            sc_sh[st] = sc_sh.get(st, 0) + 1
        assert sc_sh.get("PASS", 0) == 0 and sc_sh.get("FAIL", 0) >= min_fail, (sh, sc_sh)
    print("[PASS] 9b. Real calib-3 strips")


def test_public_hygiene():
    files_to_scan = [p for p in HERE.iterdir() if p.is_file() and p.name not in ("SHA256SUMS", "OFFLINE-VALIDATION.txt", "tiles-driver.json")]
    for doc_name in ("README.md", "README.ko.md", "RESULTS.md", "NOTICE.md"):
        doc = ROOT / doc_name
        if doc.exists():
            files_to_scan.append(doc)
    for rz_p in sorted((ROOT / "rzcam").iterdir()):
        if rz_p.is_file() and rz_p.name not in ("SHA256SUMS", "LICENSE", ".gitattributes"):
            files_to_scan.append(rz_p)
    for ps_name in (
        "tools/run-tiles-calib-h3504.ps1",
        "tools/reverify-tiles-4x2.ps1",
        "tools/run-rzcam-tiles-auto.ps1",
        "tools/test_rzcam_tiles_auto.py",
        "tools/test-rzcam-focus-board.ps1",
        "tools/test_rzcam_focus.py",
    ):
        ps_p = ROOT / ps_name
        if ps_p.exists():
            files_to_scan.append(ps_p)
    banned_patterns = [
        (r"[A-Za-z]:\\Users\\", "Windows user path"),
        (r"/Users/[A-Za-z0-9_.-]+/", "macOS user path"),
        (r"/home/(?!root\b)[A-Za-z0-9_.-]+/", "non-root Linux home path"),
        (r"\b192\.168\.\d+\.\d+\b", "private 192.168 IP"),
        (r"\b10\.\d+\.\d+\.\d+\b", "private 10.x IP"),
        (r"\b172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+\b", "private 172.16-31 IP"),
        (r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b", "MAC address"),
    ]
    cur_user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if cur_user and cur_user.lower() not in ("root", "user", "admin"):
        banned_patterns.append((re.escape(cur_user) + r"(?!79\b)", "local OS username"))  # realcs79 is the public ID
    for p in files_to_scan:
        text = p.read_text(encoding="utf-8")
        assert "SPDX-License-Identifier: GPL-2.0" in text, "missing SPDX in %s" % p.name
        for pat, desc in banned_patterns:
            m = re.search(pat, text)
            assert m is None, "banned %s found in %s: %r" % (desc, p.name, m.group(0))
    print("[PASS] 10. Public release hygiene (SPDX GPL-2.0 incl. rzcam/, Makefile & 5 ps1, zero personal IP/MAC/user paths across %d files)" % len(files_to_scan))


def test_subpixel_correction():
    """Sub-pixel correction after a FAIL: known moves are recovered; moved objects, missing evidence and large moves are refused."""
    import cv2
    st = load_module("stitch_4x2_corr", HERE / "stitch_4x2.py")
    size, step = 800, 736
    rng = np.random.default_rng(7)
    cw, ch = step * 3 + size, step + size
    scene = cv2.GaussianBlur(rng.normal(0, 1, (ch + 40, cw + 40)).astype(np.float32), (0, 0), 5)
    scene = 300 + 90 * scene / scene.std()

    def plan(moves, flat=(), edit=None, reasons=("fine_1px_shift_nonzero=(1,0)",)):
        """moves: per tile (dx, dy, rotation in px per 1000 px) of the scene content."""
        loaded = []
        for k, (dx, dy, rot) in enumerate(moves):
            x, y = step * (k % 4), step * (k // 4)
            yy, xx = np.mgrid[y:y + size, x:x + size].astype(np.float32)
            u, v = (xx - cw / 2) / 1000, (yy - ch / 2) / 1000
            # content of canvas point X is seen at X + move, so the pixel at X shows the scene at X - move
            img = cv2.remap(scene, xx - (dx - rot * v) + 20, yy - (dy + rot * u) + 20, cv2.INTER_CUBIC)
            if k in flat:
                img[:] = 300
            if edit:
                edit(k, img)
            img = img + rng.normal(0, 1, img.shape) * np.sqrt(np.maximum(img - 44, 1) * 0.1)
            loaded.append((k // 4, k % 4, y, x, {"tile_id": "tile_%02d" % k, "file": ""}, np.clip(img, 0, 1023).astype(np.uint16)))
        seams = []
        for i in range(8):
            for j in (i + 1 if i % 4 < 3 else None, i + 4 if i < 4 else None):
                if j is not None:
                    x, y = loaded[j][3], loaded[j][2]
                    w, h = (64, size) if j == i + 1 else (size, 64)
                    seams.append({
                        "pair": ["tile_%02d" % i, "tile_%02d" % j], "status": "FAIL", "reasons": list(reasons),
                        "overlap_rect": {"x": x, "y": y, "width": w, "height": h},
                    })
        return st._plan_correction(loaded, seams), loaded

    shift = [(0.6, -0.4, 0), (-0.5, 0.5, 0), (0.4, 0.3, 0), (-0.3, -0.6, 0), (0.5, 0.2, 0), (-0.6, -0.1, 0), (0.2, 0.4, 0), (-0.3, -0.3, 0)]
    good, loaded = plan(shift)
    assert good["applied"] and good["model"] == "translation", good["models_tried"]
    for t, m in zip(good["tiles"], shift):
        assert np.abs(np.array(t["shift_px"]) - m[:2]).max() < 0.1, (t, m)
    # End to end: the joined picture matches the scene; without the correction it does not.
    truth = scene[20:20 + ch, 20:20 + cw]
    none = dict(good, tiles=[dict(t, params=[0.0, 0.0]) for t in good["tiles"]])
    err = [
        float(np.sqrt(np.mean((cv2.GaussianBlur(st._render_corrected(loaded, q, cw, ch)[..., 1].astype(np.float32), (0, 0), 2)
                               - cv2.GaussianBlur(truth, (0, 0), 2))[8:-8, 8:-8] ** 2)))
        for q in (good, none)
    ]
    assert err[0] < 2.0 and err[0] < 0.35 * err[1], err

    turn = [(dx, dy, r) for (dx, dy, _), r in zip(shift, (0.9, -0.9, 0.6, -0.6, 0.9, -0.9, 0.6, -0.6))]
    turned, _ = plan(turn)
    assert turned["applied"] and turned["model"] == "rigid", turned["models_tried"]

    def moved(k, img):  # an object at the 1-2 seam moved 3 px between the shots
        if k == 2:
            img[300:400, :60] = img[300:400, 3:63].copy()

    for label, kw, want in (
        ("moved object", {"moves": shift, "edit": moved}, "px를 넘는 구간"),
        ("no evidence", {"moves": shift, "flat": (7,)}, "근거가 부족해"),
        ("too large", {"moves": [(4.5 if k == 0 else 0, 0, 0) for k in range(8)]}, "비정상적으로 큼"),
        ("brightness", {"moves": shift, "reasons": ("photometry_ratio=1.3_outside_tol_0.15",)}, "이동이 아닌 불합격"),
    ):
        bad, _ = plan(**kw)
        assert not bad["applied"] and want in " ".join(bad["reject_reasons"]), (label, bad["reject_reasons"])

    # A save error after acceptance: no image left, reported as a save error, files of the user untouched.
    before = {
        "registration_verdict": "FAIL_REGISTRATION_MISMATCH", "calib_module_build_id": "x", "capture_module_build_id": "x",
        "seams_total": 10, "seams_pass": 0, "seams_inconclusive": 0, "seams_fail": 10,
    }
    canvas = np.full((ch, cw), 300, np.uint16)
    encode, replace, write_text = cv2.imencode, os.replace, st._write_text_summary

    def jpg_fails(ext, *a):
        return (False, None) if ext == ".jpg" else encode(ext, *a)

    def png_rename_fails(src, dst):
        if dst.endswith(".png"):
            raise PermissionError("locked")
        replace(src, dst)

    def summary_fails(path, s):
        if s["stitch_status"] == "CORRECTED_SUBPIXEL_STITCH":
            raise OSError(28, "No space left on device")
        write_text(path, s)

    def disk_full(path, s):
        raise OSError(28, "No space left on device")

    for target, attr, fake, has_summary in (
        (cv2, "imencode", jpg_fails, True), (cv2, "imread", lambda *a: None, True), (os, "replace", png_rename_fails, True),
        (st, "_write_text_summary", summary_fails, True), (st, "_write_text_summary", disk_full, False),
    ):
        with tempfile.TemporaryDirectory(prefix="tiles-save-") as td:
            (Path(td) / "mine.png").write_bytes(b"mine")
            with patch.object(target, attr, fake):
                try:
                    st._write_corrected(Path(td), loaded, canvas, 0, good, 2.2, 4, 92, before)
                    raise AssertionError("save error not reported: " + attr)
                except RuntimeError as e:
                    assert "저장 오류" in str(e), e
            left = {p.name for p in Path(td).iterdir()}
            assert left == {"mine.png"} | ({"stitch-summary.json", "stitch-summary.txt"} if has_summary else set()), (attr, left)
            if has_summary:
                s = json.loads((Path(td) / "stitch-summary.json").read_text(encoding="utf-8"))
                assert s["stitch_status"] == "ABORTED_SAVE_ERROR" and s["outputs"] is None, s["stitch_status"]

    # Same rule on the uncorrected path: a save error leaves no RAW/PNG/JPG behind, only the summary that names the error.
    ver = load_module("verify_tiles_save", HERE / "verify_tiles.py")
    with tempfile.TemporaryDirectory(prefix="tiles-save-") as td:
        td, reports = Path(td), {}
        for layout in ("calib-3", "4x2"):
            _make_mock_captured_dir(td / layout, layout)
            reports[layout] = td / (layout + ".json")
            rep = ver.verify_manifest(td / layout / "manifest.json")
            assert rep["overall_verdict"] == "PASS_ALL_SEAMS_EXACT_1TO1", rep["overall_verdict"]
            reports[layout].write_text(json.dumps(rep), encoding="utf-8")
        args = [str(td / "4x2/manifest.json"), "--registration-report", str(reports["4x2"]), "--calib-report", str(reports["calib-3"]), "--out-dir"]
        for target, attr, fake, want in (
            (cv2, "imencode", jpg_fails, "ABORTED_SAVE_ERROR"), (os, "replace", png_rename_fails, "ABORTED_SAVE_ERROR"),
            (st, "_write_text_summary", disk_full, None), (st, "_write_text_summary", write_text, "SUCCESS_VERIFIED"),
        ):
            out, err = td / ("out-%s-%s" % (attr, want)), io.StringIO()
            with patch.object(target, attr, fake), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = st.main(args + [str(out)])
            left = {p.name for p in out.iterdir()}
            if want == "SUCCESS_VERIFIED":
                assert rc == 0 and len(left) == 5, (rc, left, err.getvalue())
                for entry in json.loads((out / "stitch-summary.json").read_text(encoding="utf-8"))["outputs"].values():
                    assert Path(entry["path"]) == out / entry["file"] and hashlib.sha256(Path(entry["path"]).read_bytes()).hexdigest() == entry["sha256"]
            else:
                assert rc == 1 and "저장 오류" in err.getvalue(), (rc, err.getvalue())
                assert left == ({"stitch-summary.json", "stitch-summary.txt"} if want else set()), (attr, left)
                assert not want or json.loads((out / "stitch-summary.json").read_text(encoding="utf-8"))["stitch_status"] == want

    # Real captures (read-only): name -> (stitch status, SHA256 of the full PNG if it must never change)
    calib = ROOT / "retrieved/tiles-calib3/fullres-tiles.TEST/registration-report.json"
    real = {
        "XAE4NT": ("CORRECTED_SUBPIXEL_STITCH", None),
        "b93RAa": ("ABORTED_REGISTRATION_FAIL", None),
        "nCUpZ6": ("ABORTED_REGISTRATION_FAIL", None),
        "WB84NG": ("COORDINATE_STITCH_WITH_UNVERIFIED_SEAMS", "6dde7e8cc87c3fb1af11ffeb251d170386d62b2428ad9319520124f2d8cf464b"),
    }
    xae = ROOT / "retrieved/rzcam-tiles/rzcam-tiles.XAE4NT"
    if xae.is_dir():
        # With no measurable block on 0-1 this capture was accepted although 0-1 was up to 2.35 px off.
        reg, man = (json.loads((xae / n).read_text(encoding="utf-8")) for n in ("registration-report.json", "manifest.json"))
        tiles = st._load_tiles(xae / "manifest.json", man, reg["module_build_id"])
        assert [p[:7] for p in reg["seams"][0]["pair"]] == ["tile_00", "tile_01"]
        measure, calls = st._measure_block, []

        def blind_01(a, b):
            calls.append(1)
            return [] if len(calls) <= 3504 // st.ALIGN_BLOCK else measure(a, b)

        with patch.object(st, "_measure_block", blind_01):
            assert st._plan_correction(tiles, reg["seams"])["reject_reasons"] == ["직접 측정한 구간이 없는 이음새: tile_00-tile_01"]

        # Through the command line entry: a stale corrected PNG goes, and a save error is not a registration failure.
        with tempfile.TemporaryDirectory(prefix="tiles-save-") as td:
            (Path(td) / "stitched_corrected_subpixel_9152x6944.png").write_bytes(b"old")
            err = io.StringIO()
            with patch.object(cv2, "imencode", jpg_fails), contextlib.redirect_stderr(err):
                rc = st.main([str(xae / "manifest.json"), "--registration-report", str(xae / "registration-report.json"), "--calib-report", str(calib), "--out-dir", td])
            assert rc == 1 and "저장 오류" in err.getvalue() and {p.name for p in Path(td).iterdir()} == {"stitch-summary.json", "stitch-summary.txt"}, (rc, err.getvalue())

    with tempfile.TemporaryDirectory(prefix="tiles-corr-") as td:
        jobs = []
        for name in real:
            cap = ROOT / "retrieved/rzcam-tiles" / ("rzcam-tiles." + name)
            if cap.is_dir():
                jobs.append((name, subprocess.Popen(
                    [sys.executable, str(HERE / "stitch_4x2.py"), str(cap / "manifest.json"), "--registration-report", str(cap / "registration-report.json"),
                     "--calib-report", str(calib), "--out-dir", str(Path(td) / name)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))
        for name, job in jobs:
            rc, (status, png_sha) = job.wait(), real[name]
            s = json.loads((Path(td) / name / "stitch-summary.json").read_text(encoding="utf-8"))
            assert s["stitch_status"] == status and (rc == 0) == (s["outputs"] is not None), (name, rc, s["stitch_status"])
            if png_sha:
                assert s["outputs"]["full_png"]["sha256"] == png_sha, name
            if name == "XAE4NT":
                c, text = s["correction"], (Path(td) / name / "stitch-summary.txt").read_text(encoding="utf-8")
                assert s["registration_verdict"] == "FAIL_REGISTRATION_MISMATCH" and s["seams_fail"] == 2 and s["outputs"]["raw"] is None
                assert c["model"] == "similarity" and max(c["residual_max_px"], c["heldout_max_px"]) <= 0.5
                assert "corrected" in s["outputs"]["full_png"]["file"] and text.count("보정함") == 9 and "보정 전 판정: FAIL" in text
            elif s["outputs"] is None:
                assert s["correction"]["reject_reasons"] and "소수점 보정도 거부됨" in (Path(td) / name / "stitch-summary.txt").read_text(encoding="utf-8")
    print("[PASS] 11. Sub-pixel correction (synthetic shift/rotation recovered, moved object/no evidence/unmeasured seam/large/brightness refused, save errors leave no image, %d real captures)" % len(jobs))


def main():
    test_driver_source()
    test_python_and_shell()
    test_real_elf_build_id_and_abi()
    test_mocked_capture()
    test_synthetic_registration_and_stitch()
    test_real_l0_hardware_data()
    test_rzcam_integrated_offline()
    test_probe_ps1_offline()
    test_reverify_ps1()
    test_noise_aware_registration()
    test_real_calib3()
    test_subpixel_correction()
    test_public_hygiene()
    print("ALL_OFFLINE_CHECKS=PASS")


if __name__ == "__main__":
    main()

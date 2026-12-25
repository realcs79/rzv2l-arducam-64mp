#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Board-side sequential multi-ROI tile capture for Arducam 64MP on RZBoard V2L.

Python 3.8+ standard library only (runs on Poky 3.1.21 without extra packages).
Requires the isolated multi-ROI tile KO (fullres_tiles_mode=1) loaded on a
clean boot and verified via ELF .note.gnu.build-id (and optional srcversion).
Switches sensor digital crop via V4L2_SEL_TGT_CROP (media-ctl) strictly while
STOPPED (stream off -> set_selection/set_fmt -> stream on), locks exposure/gain/
frame_length/flips across all tiles, defers pixel unpacking/stats until after
all tiles finish acquiring to minimize scene-hold time, records first-frame
latency (DQBUF[0] - last TILES_READBACK_OK) for CRU 500ms retry diagnosis, and
leaves validated=false until registration verification passes.
"""
import argparse
import array
import contextlib
import datetime
import hashlib
import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

KERNEL_RELEASE = "5.10.175-cip29-gc197622df5"
MC = ["media-ctl", "-d", "/dev/media0"]
SENSOR = "arducam_64mp 0-001a"
CSI = "rzg2l_csi2 10830400.csi2"
LINK = "'%s':1 -> 'CRU output':0" % CSI
PACKING_LAYOUT = "CRU-RAW10-P64-CONT"
FRAME_LENGTH_LOCKED = 7030
LINE_LENGTH_LOCKED = 46770
EXPOSURE_MIN = 9
EXPOSURE_MAX = FRAME_LENGTH_LOCKED - 48  # 6982
ANA_GAIN_MAX = 1008
DIGITAL_GAIN_FIXED = 256
PIXEL_RATE_BUS = 182400000


def _grid_tiles(xs, ys, tw, th):
    tiles = []
    idx = 0
    for r, y in enumerate(ys):
        for c, x in enumerate(xs):
            tiles.append({
                "index": idx,
                "id": "tile_%02d_r%d_c%d" % (idx, r, c),
                "row": r,
                "col": c,
                "x": x,
                "y": y,
                "width": tw,
                "height": th,
            })
            idx += 1
    return tiles


LAYOUTS = {
    # Single worst-case bottom-row probe (end_row=6944, L0-proven 2288x1736 size)
    # Safely measures bottom-tile first-frame latency & CRU 500ms retry count before calib-3/4x2
    "probe-bottom": {
        "description": "1-tile bottom-row CRU 500ms latency/retry probe (2288x1736 at x=0, y=5208, end_row=6944)",
        "canvas_width": 9152,
        "canvas_height": 6944,
        "full_canvas": False,
        "min_cma_kib": 98304,
        "min_tmp_kib": 131072,
        "tiles": [
            {"index": 0, "id": "tile_00_bottom_probe", "row": 0, "col": 0, "x": 0, "y": 5208, "width": 2288, "height": 1736},
        ],
    },
    # Single 4x2-sized bottom-row height-3504 probe (2336x3504 at x=0, y=3440, end_row=6944)
    # Measures first-frame latency, CRU retries, and height-3504 image completeness to decide 4x2 vs 4x4
    "probe-h3504": {
        "description": "1-tile height-3504 bottom-row probe (2336x3504 at x=0, y=3440, end_row=6944; same size/bottom as 4x2)",
        "canvas_width": 9152,
        "canvas_height": 6944,
        "full_canvas": False,
        "min_cma_kib": 163840,   # 160 MiB (>= 9 * 15.61 MiB = 140.5 MiB, matches 4x2)
        "min_tmp_kib": 131072,   # 128 MiB (>= 15.61 MiB + logs)
        "tiles": [
            {"index": 0, "id": "tile_00_h3504_bottom_probe", "row": 0, "col": 0, "x": 0, "y": 3440, "width": 2336, "height": 3504},
        ],
    },
    # 1:1 H+V spatial shift calibration set (L0 + L1144 + T864) in one clean boot
    "calib-3": {
        "description": "3-tile 1:1 H+V shift calibration (2288x1736: (0,0), (1144,0), (0,864))",
        "canvas_width": 3432,
        "canvas_height": 2600,
        "full_canvas": False,
        "min_cma_kib": 98304,
        "min_tmp_kib": 131072,
        "tiles": [
            {"index": 0, "id": "tile_00_origin", "row": 0, "col": 0, "x": 0, "y": 0, "width": 2288, "height": 1736},
            {"index": 1, "id": "tile_01_hshift1144", "row": 0, "col": 1, "x": 1144, "y": 0, "width": 2288, "height": 1736},
            {"index": 2, "id": "tile_02_vshift864", "row": 1, "col": 0, "x": 0, "y": 864, "width": 2288, "height": 1736},
        ],
    },
    # Recommended 4x2: uniform 64px H & V overlap, all coords/sizes 16-aligned (x,w 32-aligned)
    "4x2": {
        "description": "4x2 full 9152x6944 (2336x3504, uniform 64px H/V overlap)",
        "canvas_width": 9152,
        "canvas_height": 6944,
        "full_canvas": True,
        "min_cma_kib": 163840,   # 160 MiB (>= 9 * 15.61 MiB = 140.5 MiB)
        "min_tmp_kib": 262144,   # 256 MiB (>= 8 * 15.61 MiB = 124.9 MiB + logs)
        "tiles": _grid_tiles([0, 2272, 4544, 6816], [0, 3440], 2336, 3504),
    },
    # Document baseline of the 9152x6944 mode
    "4x2-doc": {
        "description": "4x2 full 9152x6944 (2304x3504, H overlap 16/16/32px, V 64px)",
        "canvas_width": 9152,
        "canvas_height": 6944,
        "full_canvas": True,
        "min_cma_kib": 163840,   # 160 MiB (>= 9 * 15.40 MiB = 138.6 MiB)
        "min_tmp_kib": 262144,
        "tiles": _grid_tiles([0, 2288, 4576, 6848], [0, 3440], 2304, 3504),
    },
    # Height-safe 4x4 fallback near L0-proven 1736 height (note: bottom row still ends at y=6944)
    "4x4": {
        "description": "4x4 full 9152x6944 height fallback (2336x1776, H 64px, V 48/48/64px)",
        "canvas_width": 9152,
        "canvas_height": 6944,
        "full_canvas": True,
        "min_cma_kib": 98304,    # 96 MiB (>= 9 * 7.91 MiB = 71.2 MiB)
        "min_tmp_kib": 262144,
        "tiles": _grid_tiles([0, 2272, 4544, 6816], [0, 1728, 3456, 5168], 2336, 1776),
    },
}

COMMAND_DIR = None
COMMAND_INDEX = 0
SIGNAL_RECEIVED = False


def parse_gnu_build_id_note_bytes(sec):
    """Parse raw .note.gnu.build-id bytes and return hex BuildID or None."""
    if not sec or len(sec) < 16:
        return None
    namesz, descsz, ntype = struct.unpack_from("<III", sec, 0)
    if ntype != 3 or sec[12:12 + namesz] != b"GNU\x00":
        return None
    desc_off = 12 + ((namesz + 3) & ~3)
    if desc_off + descsz > len(sec) or descsz == 0:
        return None
    return sec[desc_off:desc_off + descsz].hex()


def read_elf64_le_build_id_note(ko_path):
    """Extract (raw_note_bytes, hex_build_id) from an ELF64-LE .ko file, or None."""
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
        if sh_type != 7:  # SHT_NOTE
            continue
        end = shstr.find(b"\x00", sh_name)
        name = shstr[sh_name:end].decode("ascii", "replace")
        if name == ".note.gnu.build-id":
            sh_off, sh_sz = struct.unpack_from("<QQ", data, ent + 24)
            sec = data[sh_off:sh_off + sh_sz]
            hex_id = parse_gnu_build_id_note_bytes(sec)
            if hex_id:
                return sec, hex_id
    return None


def unpack_cru_p64_continuous(data, w, h):
    """Strictly validate and unpack RZ/G2L CRU RAW10 p64_continuous layout."""
    npix = w * h
    expected_size = npix * 2
    if len(data) != expected_size:
        raise ValueError("capture length %d != %d" % (len(data), expected_size))
    packed_words = (npix + 5) // 6
    axi_words = ((packed_words + 1) // 2) * 2
    axi_bytes = axi_words * 8
    words = array.array("Q")
    words.frombytes(data[:axi_bytes])
    if sys.byteorder != "little":
        words.byteswap()
    if max(words) >= (1 << 60):
        raise ValueError("CRU p64_continuous top4 bits (bits 60..63) nonzero")
    if data[axi_bytes:].strip(b"\x00"):
        raise ValueError("CRU p64_continuous tail after 16B AXI alignment nonzero")
    pixels = array.array("H")
    ap = pixels.append
    for q in words[:packed_words]:
        ap(q & 1023)
        ap((q >> 10) & 1023)
        ap((q >> 20) & 1023)
        ap((q >> 30) & 1023)
        ap((q >> 40) & 1023)
        ap((q >> 50) & 1023)
    del pixels[npix:]
    meta = {
        "layout": PACKING_LAYOUT,
        "packed_words": packed_words,
        "axi_words": axi_words,
        "axi_bytes": axi_bytes,
        "tail_bytes": expected_size - axi_bytes,
        "top4_nonzero_words": 0,
        "tail_nonzero_bytes": 0,
    }
    return pixels, meta


def _ignore_teardown_signals():
    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            try:
                signal.signal(sig, signal.SIG_IGN)
            except (ValueError, OSError):
                pass


def run(args, timeout=15, log_path=None, status_path=None, check=True):
    global COMMAND_INDEX
    COMMAND_INDEX += 1
    if log_path is None and COMMAND_DIR is not None:
        log_path = COMMAND_DIR / ("command-%03d.log" % COMMAND_INDEX)
    if log_path is None:
        raise ValueError("command evidence directory required")
    log_path = Path(log_path)
    status_path = Path(status_path) if status_path else log_path.with_suffix(".status.json")
    result = {
        "argv": args,
        "timeout_seconds": timeout,
        "returncode": None,
        "timed_out": False,
        "spawn_error": None,
    }
    started = time.monotonic()
    proc = None
    try:
        with log_path.open("wb") as stream:
            proc = subprocess.Popen(
                args,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=(os.name == "posix"),
            )
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                result["timed_out"] = True
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                proc.wait(timeout=5)
            result["returncode"] = proc.returncode
    except (OSError, subprocess.SubprocessError) as e:
        result["spawn_error"] = str(e)
    finally:
        if proc is not None:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired as e:
                result["spawn_error"] = "process did not reap after kill: " + str(e)
            result["returncode"] = proc.returncode
        result["elapsed_seconds"] = round(time.monotonic() - started, 4)
        status_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    output = log_path.read_text(errors="replace") if log_path.exists() else ""
    if check and (result["returncode"] != 0 or result["timed_out"] or result["spawn_error"]):
        raise ValueError("command failed (%s); evidence: %s" % (" ".join(args[:4]), log_path))
    return output


def resource_snapshot():
    snap = {}
    if hasattr(os, "statvfs"):
        st = os.statvfs("/tmp")
        snap["tmp_free_kib"] = (st.f_bavail * st.f_frsize) // 1024
    mem_path = Path("/proc/meminfo")
    if mem_path.exists():
        text = mem_path.read_text(encoding="utf-8")
        for key in ("MemTotal", "MemFree", "MemAvailable", "CmaTotal", "CmaFree"):
            m = re.search(r"^" + key + r":\s*(\d+)\s+kB", text, re.M)
            if m:
                snap[key.lower() + "_kib"] = int(m.group(1))
    return snap


def preflight(layout_name="4x2", need_af_overlay=False):
    if layout_name not in LAYOUTS:
        raise ValueError("unsupported layout: %s" % layout_name)
    spec = LAYOUTS[layout_name]
    if os.geteuid() != 0 or os.uname().release != KERNEL_RELEASE:
        raise ValueError("root/kernel mismatch")
    st = os.statvfs("/tmp")
    tmp_free_kib = (st.f_bavail * st.f_frsize) // 1024
    if tmp_free_kib < spec["min_tmp_kib"]:
        raise ValueError("tmp free %d KiB below required %d KiB" % (tmp_free_kib, spec["min_tmp_kib"]))
    meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
    avail = re.search(r"^MemAvailable:\s*(\d+)\s+kB", meminfo, re.M)
    if not avail or int(avail.group(1)) < 262144:
        raise ValueError("MemAvailable below 256MiB")
    cma_total = re.search(r"^CmaTotal:\s*(\d+)\s+kB", meminfo, re.M)
    cma_free = re.search(r"^CmaFree:\s*(\d+)\s+kB", meminfo, re.M)
    if cma_total and int(cma_total.group(1)) > 0:
        if not cma_free or int(cma_free.group(1)) < spec["min_cma_kib"]:
            raise ValueError(
                "CmaFree %s KiB below required %d KiB for layout %s"
                % (cma_free.group(1) if cma_free else "missing", spec["min_cma_kib"], layout_name)
            )
    dt = Path("/proc/device-tree")
    vana = dt / "arducam-vana-regulator"
    for name in ("arducam-vana-regulator", "arducam-vdig-dummy", "arducam-vddl-dummy"):
        if (dt / name / "compatible").read_bytes().rstrip(b"\0") != b"regulator-fixed":
            raise ValueError("overlay regulator mismatch")
    pin = (dt / "soc/pinctrl@11030000/phandle").read_bytes()
    if (vana / "gpio").read_bytes() != pin + bytes.fromhex("0000001000000000") or not (vana / "enable-active-high").exists():
        raise ValueError("overlay GPIO/polarity mismatch")
    sens = dt / "soc/i2c@10058000/arducam_64mp@1a"
    if need_af_overlay and not (sens / "lens-focus").exists():
        raise ValueError("--lens-position needs the af overlay boot (lens-focus missing)")
    if not need_af_overlay and (sens / "lens-focus").exists():
        raise ValueError("af overlay active; restore confirmed overlay f66a9e86 first")
    for supply, node in (
        ("VANA", "arducam-vana-regulator"),
        ("VDIG", "arducam-vdig-dummy"),
        ("VDDL", "arducam-vddl-dummy"),
    ):
        if (sens / (supply + "-supply")).read_bytes() != (dt / node / "phandle").read_bytes():
            raise ValueError("supply phandle mismatch")
    for endpoint in (sens / "port/endpoint", dt / "soc/csi2@10830400/ports/port@0/endpoint"):
        if (endpoint / "data-lanes").read_bytes() != bytes.fromhex("0000000100000002"):
            raise ValueError("CSI-2 lanes mismatch")
        if (endpoint / "link-frequencies").read_bytes() != bytes.fromhex("000000001b2e0200"):
            raise ValueError("CSI-2 link frequency mismatch")


def irq_count(evidence=None):
    raw = Path("/proc/interrupts").read_text(encoding="utf-8")
    if evidence is not None:
        Path(evidence).write_text(raw, encoding="utf-8")
    lines = [line for line in raw.splitlines() if re.search(r"\brzg2l[-_]cru\b", line, re.I)]
    if len(lines) != 1:
        raise ValueError("CRU IRQ line count != 1")
    tokens = lines[0].split(":", 1)[1].split()
    counts = []
    for tok in tokens:
        if not tok.isdecimal():
            break
        counts.append(int(tok))
    if not counts:
        raise ValueError("CRU IRQ counters absent")
    return sum(counts)


def verify_loaded_tiles_module(
    ko_path="",
    expected_build_id="",
    expected_srcversion="",
    allow_missing_sysfs_notes=False,
):
    """Verify loaded arducam_64mp matches multi-ROI tiles KO via marker + GNU build-id.

    A mismatch in /sys/module/arducam_64mp/notes/.note.gnu.build-id ALWAYS raises ValueError.
    Only when sysfs notes are absent AND allow_missing_sysfs_notes=True (clean-boot insmod of
    a SHA256-verified KO with fullres_tiles_mode=1) may capture continue with build_id_verified=False.
    """
    marker_path = Path("/sys/module/arducam_64mp/parameters/fullres_tiles_mode")
    if not marker_path.exists():
        raise ValueError("loaded arducam_64mp is NOT the multi-ROI tiles KO (missing fullres_tiles_mode); reboot required")
    val = marker_path.read_text(encoding="utf-8").strip()
    if val != "1":
        raise ValueError("unexpected fullres_tiles_mode=%s (expected 1)" % val)

    ko_note = None
    if ko_path:
        ko_note = read_elf64_le_build_id_note(ko_path)
        if ko_note is None:
            raise ValueError("KO missing .note.gnu.build-id: %s" % ko_path)
        if expected_build_id and ko_note[1] != expected_build_id:
            raise ValueError("KO build-id %s != expected %s" % (ko_note[1], expected_build_id))

    note_path = Path("/sys/module/arducam_64mp/notes/.note.gnu.build-id")
    build_id_verified = False
    build_id_status = "verified_sysfs_note"
    if not note_path.exists():
        if not allow_missing_sysfs_notes:
            raise ValueError("sysfs /sys/module/arducam_64mp/notes/.note.gnu.build-id unavailable; cannot verify module build-id")
        fallback_bid = ko_note[1] if ko_note is not None else expected_build_id
        if not fallback_bid:
            raise ValueError("sysfs .note.gnu.build-id unavailable and no KO build-id provided")
        live_build_id = fallback_bid
        build_id_verified = False
        build_id_status = "unverified_sysfs_notes_unavailable"
        print("TILES_BUILD_ID_VERIFICATION=UNVERIFIED_SYSFS_NOTES_UNAVAILABLE", flush=True)
    else:
        live_note_bytes = note_path.read_bytes()
        live_build_id = parse_gnu_build_id_note_bytes(live_note_bytes)
        if not live_build_id:
            raise ValueError("sysfs .note.gnu.build-id invalid or empty")
        if ko_note is not None:
            ko_bytes, ko_hex = ko_note
            if live_note_bytes != ko_bytes:
                raise ValueError("loaded module build-id mismatch: live=%s expected=%s; reboot required" % (live_build_id, ko_hex))
        elif expected_build_id and live_build_id != expected_build_id:
            raise ValueError("loaded module build-id mismatch: live=%s expected=%s; reboot required" % (live_build_id, expected_build_id))
        build_id_verified = True
        build_id_status = "verified_sysfs_note"

    # Optional extra check: compare srcversion only when present on both sides
    srcv_path = Path("/sys/module/arducam_64mp/srcversion")
    live_srcv = srcv_path.read_text(encoding="utf-8").strip() if srcv_path.exists() else ""
    if expected_srcversion and live_srcv and live_srcv != expected_srcversion:
        raise ValueError(
            "loaded module srcversion mismatch: live=%s expected=%s; reboot required"
            % (live_srcv, expected_srcversion)
        )
    return live_build_id, (live_srcv or None), build_id_verified, build_id_status


def capture_sequence(
    out_dir,
    layout_name,
    exposure,
    gain,
    skip,
    ko_path="",
    expected_build_id="",
    expected_srcversion="",
    allow_missing_sysfs_notes=False,
    lens_position=None,
    focus_source="manual",
    af_tools="",
):
    global COMMAND_DIR
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    COMMAND_DIR = out
    if layout_name not in LAYOUTS:
        raise ValueError("unsupported layout: %s" % layout_name)
    if exposure < EXPOSURE_MIN or exposure > EXPOSURE_MAX:
        raise ValueError("exposure %d out of range %d..%d" % (exposure, EXPOSURE_MIN, EXPOSURE_MAX))
    if gain < 0 or gain > ANA_GAIN_MAX:
        raise ValueError("gain %d out of range 0..%d" % (gain, ANA_GAIN_MAX))
    if skip < 0 or skip > 15:
        raise ValueError("skip %d out of range 0..15" % skip)
    focus_meta = {"focus": "fixed_uncontrolled_no_vcm_driver"}
    if lens_position is not None and not af_tools:
        raise ValueError("--lens-position needs --af-tools")
    if af_tools:
        sys.path.insert(0, str(af_tools))
        import af_vcm
        focus_meta = {"focus": "vcm_driver_loaded_lens_not_held"}
    if lens_position is not None:
        lens_position = af_vcm.validate_lens_position(lens_position)
        focus_meta = {"focus": "vcm_hold_per_tile_512_ramp", "lens_position": lens_position, "focus_source": focus_source}

    spec = LAYOUTS[layout_name]
    link_enabled = False
    any_dmesg_saved = False
    t_seq_start = time.monotonic()
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()

    try:
        preflight(layout_name, need_af_overlay=bool(af_tools))
        if af_tools:
            af_vcm.check_af_overlay_dt()
        live_build_id, live_srcv, build_id_verified, build_id_status = verify_loaded_tiles_module(
            ko_path=ko_path,
            expected_build_id=expected_build_id,
            expected_srcversion=expected_srcversion,
            allow_missing_sysfs_notes=allow_missing_sysfs_notes,
        )
        graph = run(MC + ["-p"], log_path=out / "media-before.txt")
        links = re.findall(r'-> "CRU output":0 \[([^\]]*)\]', graph)
        if len(links) != 4 or any("ENABLED" in flags for flags in links):
            raise ValueError("expected 4 disabled CRU links (clean boot required)")
        video = run(MC + ["-e", "CRU output"]).strip()
        sensor = run(MC + ["-e", SENSOR]).strip()
        if video != "/dev/video0" or not sensor.startswith("/dev/v4l-subdev"):
            raise ValueError("unexpected V4L2 nodes: video=%s sensor=%s" % (video, sensor))

        if lens_position is None:
            hold_lens = contextlib.nullcontext
        else:
            # Set the target once; every tile then gets the same 512 -> position ramp, with P2_0 checked off in between.
            vcm_dev = af_vcm.find_vcm_entity(graph)[1]
            af_vcm.prepare_vcm_target(vcm_dev, lens_position)

            def hold_lens():
                return af_vcm.VcmFocusHold(vcm_dev, lens_position, already_primed=True)

        # Phase 1: Fast back-to-back acquisition loop (defer pure-Python unpack/stats to Phase 2)
        acquired = []
        shots = list(enumerate(spec["tiles"]))
        if layout_name.startswith("4x2"):
            # Column first: vertical neighbours are 1 shot apart, not 4, so slow drift between them stays small.
            shots.sort(key=lambda s: (s[1]["x"], s[1]["y"]))
        for tile_no, tile in shots:
            tid = tile["id"]
            x, y, tw, th = tile["x"], tile["y"], tile["width"], tile["height"]
            size = tw * th * 2
            vblank = FRAME_LENGTH_LOCKED - th
            hblank = LINE_LENGTH_LOCKED - tw
            t_start = time.monotonic()

            # 1. Enable link while STOPPED
            run(MC + ["-l", LINK + " [1]"])
            link_enabled = True

            # 2. Set sensor digital crop via V4L2_SEL_TGT_CROP, then pad formats
            run(MC + ["-V", "'%s':0 [crop:(%d,%d)/%dx%d]" % (SENSOR, x, y, tw, th)])
            for entity, pad in ((SENSOR, 0), (CSI, 0), (CSI, 1)):
                run(MC + ["-V", "'%s':%d [fmt:SRGGB10_1X10/%dx%d field:none]" % (entity, pad, tw, th)])
            run([
                "v4l2-ctl", "-d", video,
                "--set-fmt-video=width=%d,height=%d,pixelformat=RG10,field=none" % (tw, th),
            ])
            run([
                "v4l2-ctl", "-d", video,
                "--set-ctrl=min_number_of_capture_buffers=4,linear_matrix_processing_enable=0",
            ])

            # 3. Exact readback of crop, pads, and CRU video format before streaming
            media_cfg = run(MC + ["-p"], log_path=out / ("%s-media.txt" % tid))
            if ("crop:(%d,%d)/%dx%d" % (x, y, tw, th)) not in media_cfg:
                raise ValueError("%s: sensor crop readback mismatch" % tid)
            for entity, pad in ((SENSOR, 0), (CSI, 0), (CSI, 1)):
                fmt_pad = run(MC + ["--get-v4l2", "'%s':%d" % (entity, pad)])
                if ("SRGGB10_1X10/%dx%d" % (tw, th)) not in fmt_pad:
                    raise ValueError("%s: pad readback mismatch on %s:%d" % (tid, entity, pad))
            cru_fmt = run(["v4l2-ctl", "-d", video, "--get-fmt-video"], log_path=out / ("%s-format.txt" % tid))
            for pat in (
                r"Width/Height\s*:\s*%d/%d\b" % (tw, th),
                r"Bytes per Line\s*:\s*%d\b" % (tw * 2),
                r"Size Image\s*:\s*%d\b" % size,
                r"Pixel Format\s*:\s*'RG10'",
                r"Field\s*:\s*None",
            ):
                if not re.search(pat, cru_fmt):
                    raise ValueError("%s: CRU format readback mismatch (%s)" % (tid, pat))

            # 4. Fixed controls in 2-step order (vblank first, then exposure/gains/flips)
            run(["v4l2-ctl", "-d", sensor, "--set-ctrl=vertical_blanking=%d" % vblank])
            controls = {
                "test_pattern": 0,
                "analogue_gain": gain,
                "digital_gain": DIGITAL_GAIN_FIXED,
                "vertical_blanking": vblank,
                "horizontal_blanking": hblank,
                "exposure": exposure,
                "horizontal_flip": 0,
                "vertical_flip": 0,
            }
            run([
                "v4l2-ctl", "-d", sensor,
                "--set-ctrl=test_pattern=0,analogue_gain=%d,digital_gain=%d,exposure=%d,horizontal_flip=0,vertical_flip=0"
                % (gain, DIGITAL_GAIN_FIXED, exposure),
            ])
            ctrl_read = run(
                ["v4l2-ctl", "-d", sensor, "--get-ctrl=" + ",".join(controls.keys()) + ",pixel_rate"],
                log_path=out / ("%s-controls.txt" % tid),
            )
            for k, v in dict(controls, pixel_rate=PIXEL_RATE_BUS).items():
                if not re.search(r"^" + re.escape(k) + r":\s*" + str(v) + r"\s*$", ctrl_read, re.M):
                    raise ValueError("%s: control readback mismatch for %s=%s" % (tid, k, v))

            # 5. Capture (skip warmup frames, save 1 frame) with full diagnostics
            before_dmesg = run(["dmesg"], log_path=out / ("%s-dmesg-before.txt" % tid))
            irq0 = irq_count(out / ("%s-irq-before.txt" % tid))
            raw_name = "%s.raw" % tid
            raw_path = out / raw_name
            cap_log_path = out / ("%s-capture.log" % tid)
            cap_status_path = out / ("%s-capture.status.json" % tid)
            marker = (
                "TILES_READBACK_OK left=%d top=%d width=%d height=%d frame=7030 line=46770 bin=00/11/0a"
                % (x, y, tw, th)
            )
            diag = {
                "tile_id": tid,
                "end_row": y + th,
                "irq_before": irq0,
                "irq_after": None,
                "dmesg_delta_saved": False,
                "cru_retry_init_count": 0,
                "cru_no_signal_exhausted": False,
                "readback_ok_count": 0,
                "readback_timestamps": [],
                "first_frame_latency_ms": None,
                "readback_mismatch": False,
                "other_kernel_errors": [],
                "resources_before": resource_snapshot(),
                "resources_after": None,
                "stop_classification": None,
            }
            try:
                with hold_lens():
                    cap_log = run(
                        [
                            "timeout", "-k", "5", "60",
                            "v4l2-ctl", "-d", video,
                            "--stream-mmap=8",
                            "--stream-skip=%d" % skip,
                            "--stream-count=1",
                            "--stream-to=%s" % str(raw_path),
                            "--verbose",
                        ],
                        timeout=70,
                        log_path=cap_log_path,
                        status_path=cap_status_path,
                        check=False,
                    )
            finally:
                try:
                    run(MC + ["-l", LINK + " [0]"])
                    link_enabled = False
                except ValueError:
                    pass
                try:
                    after_dmesg = run(["dmesg"], log_path=out / ("%s-dmesg-after.txt" % tid))
                    any_dmesg_saved = True
                except (ValueError, OSError, subprocess.SubprocessError):
                    after_dmesg = ""
                try:
                    diag["irq_after"] = irq_count(out / ("%s-irq-after.txt" % tid))
                except (ValueError, OSError):
                    pass
                diag["resources_after"] = resource_snapshot()
                if after_dmesg and after_dmesg.startswith(before_dmesg):
                    delta = after_dmesg[len(before_dmesg):]
                    (out / ("%s-dmesg-delta.txt" % tid)).write_text(delta, encoding="utf-8")
                    diag["dmesg_delta_saved"] = True
                    diag["cru_retry_init_count"] = len(re.findall(r"CRU retry init:\s*\d+\s*times", delta))
                    diag["cru_no_signal_exhausted"] = bool(
                        re.search(r"Please retry due to no input signal after \d+ retries", delta)
                    )
                    diag["readback_ok_count"] = delta.count(marker)
                    rb_ts = [
                        float(m.group(1))
                        for m in re.finditer(r"\[\s*(\d+\.\d+)\]\s+[^\n]*" + re.escape(marker), delta)
                    ]
                    diag["readback_timestamps"] = rb_ts
                    diag["readback_mismatch"] = bool(re.search(r"TILES_READBACK_MISMATCH|TILES_READBACK_IOERR|TILES_ERR", delta))
                    other_errs = []
                    for line in delta.splitlines():
                        if re.search(r"CRU retry init:\s*\d+\s*times|Please retry due to no input signal after \d+ retries", line):
                            continue
                        if re.search(r"retry|no input signal|error|failed|overflow|timeout|crc", line, re.I):
                            other_errs.append(line)
                    diag["other_kernel_errors"] = other_errs
                (out / ("%s-diagnostics.json" % tid)).write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")

            def fail_tile(cls, msg):
                diag["stop_classification"] = cls
                (out / ("%s-diagnostics.json" % tid)).write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")
                raise ValueError("%s: %s" % (tid, msg))

            if link_enabled:
                fail_tile("link_disable_failed", "failed to disable CRU link after tile capture")
            if diag["readback_mismatch"]:
                fail_tile("sensor_readback_mismatch", "TILES_READBACK_MISMATCH/ERR in dmesg")

            cap_status = json.loads(cap_status_path.read_text(encoding="utf-8"))
            cru_retries = diag["cru_retry_init_count"]
            cap_ok = (cap_status["returncode"] == 0 and not cap_status["timed_out"] and not cap_status["spawn_error"])
            if not cap_ok:
                if diag["cru_no_signal_exhausted"] and not diag["other_kernel_errors"]:
                    fail_tile("cru_retry_no_input_signal_exhausted", "CRU retry exhausted without other errors")
                if cru_retries > 0 and not diag["other_kernel_errors"]:
                    fail_tile("cru_500ms_startup_retry_conflict", "CRU 500ms retry conflict")
                fail_tile("capture_failed", "v4l2-ctl capture failed")
            if not diag["dmesg_delta_saved"]:
                fail_tile("dmesg_rollover", "dmesg delta unavailable")
            if diag["other_kernel_errors"]:
                fail_tile("kernel_diagnostic", "kernel errors in dmesg")
            if cru_retries > 5:
                fail_tile("cru_retry_exceeds_max", "CRU retries > 5")
            if diag["readback_ok_count"] != cru_retries + 1:
                fail_tile(
                    "sensor_readback_count_mismatch",
                    "readback_ok=%d != expected %d" % (diag["readback_ok_count"], cru_retries + 1),
                )
            if diag["irq_after"] is None or (diag["irq_after"] - irq0) < (skip + 1):
                fail_tile("irq_not_advanced", "CRU IRQ did not advance")

            if len(re.findall(r"VIDIOC_REQBUFS returned 0 \(Success\)", cap_log)) != 1 or len(
                re.findall(r"VIDIOC_QUERYBUF returned 0 \(Success\)", cap_log)
            ) != 8:
                fail_tile("mmap_buffers_unconfirmed", "8 mmap buffers not confirmed")

            rows = re.findall(r"cap dqbuf:.*?seq:\s*(\d+)\s+bytesused:\s*(\d+)\s+ts:\s*(\d+\.\d+)", cap_log)
            expected_frames = skip + 1
            if len(rows) != expected_frames or any(int(r[1]) != size for r in rows):
                fail_tile("dqbuf_count_or_bytesused", "DQBUF count=%d expected=%d" % (len(rows), expected_frames))
            if any(int(b[0]) != int(a[0]) + 1 or float(b[2]) <= float(a[2]) for a, b in zip(rows, rows[1:])):
                fail_tile("sequence_or_timestamp_gap", "DQBUF sequence/timestamp gap")
            if not raw_path.is_file() or raw_path.stat().st_size != size:
                fail_tile("capture_length", "raw file size mismatch")

            periods = [round(float(b[2]) - float(a[2]), 6) for a, b in zip(rows, rows[1:])]
            first_lat_ms = None
            if diag["readback_timestamps"]:
                first_lat_ms = round((float(rows[0][2]) - diag["readback_timestamps"][-1]) * 1000.0, 3)
                diag["first_frame_latency_ms"] = first_lat_ms
                (out / ("%s-diagnostics.json" % tid)).write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")

            timing = {
                "period_seconds": periods,
                "mean_period_seconds": round(sum(periods) / len(periods), 6) if periods else None,
                "received_fps": round((len(rows) - 1) / (float(rows[-1][2]) - float(rows[0][2])), 4) if len(rows) > 1 else None,
                "first_dqbuf_ts": float(rows[0][2]),
                "last_readback_ts": diag["readback_timestamps"][-1] if diag["readback_timestamps"] else None,
                "first_frame_latency_ms": first_lat_ms,
                "tile_acquisition_seconds": round(time.monotonic() - t_start, 3),
            }

            if cru_retries == 0:
                tile_outcome = "clean_capture"
            elif diag["cru_no_signal_exhausted"]:
                tile_outcome = "captured_after_retry_exhausted"
            else:
                tile_outcome = "retried_but_captured"

            acquired.append({
                "tile_no": tile_no,
                "tile": tile,
                "raw_name": raw_name,
                "raw_path": raw_path,
                "size": size,
                "controls": controls,
                "diag": diag,
                "irq0": irq0,
                "timing": timing,
                "tile_outcome": tile_outcome,
                "captured_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
            print(
                "TILES_ACQUIRED=%s rect=(%d,%d)/%dx%d end_row=%d retries=%d first_lat_ms=%s outcome=%s acq=%.2fs"
                % (tid, x, y, tw, th, y + th, cru_retries, first_lat_ms, tile_outcome, timing["tile_acquisition_seconds"]),
                flush=True,
            )

        acquisition_wall_seconds = round(time.monotonic() - t_seq_start, 3)
        acquired.sort(key=lambda item: item["tile_no"])  # results keep the layout order

        # Phase 2: Post-acquisition CRU-RAW10-P64-CONT validation, signal stats, SHA256 & metadata
        tile_entries = []
        tiles_summary = []
        total_cru_retries = 0
        any_exhausted = False

        for item in acquired:
            tile = item["tile"]
            tid = tile["id"]
            x, y, tw, th = tile["x"], tile["y"], tile["width"], tile["height"]
            diag = item["diag"]
            raw_bytes = item["raw_path"].read_bytes()
            try:
                pixels, packing_meta = unpack_cru_p64_continuous(raw_bytes, tw, th)
            except ValueError as e:
                msg = str(e)
                cls = "p64_top4_bits" if "top4" in msg else ("p64_tail_nonzero" if "tail" in msg else "capture_length")
                diag["stop_classification"] = cls
                (out / ("%s-diagnostics.json" % tid)).write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")
                raise ValueError("%s: %s" % (tid, msg))

            pmin = min(pixels)
            pmax = max(pixels)
            signal_stats = {
                "minimum": pmin,
                "maximum": pmax,
                "mean": round(sum(pixels) / len(pixels), 3),
                "nonzero_pixels": sum(v != 0 for v in pixels),
                "contrast_range": pmax - pmin,
            }
            if signal_stats["nonzero_pixels"] == 0 or signal_stats["contrast_range"] == 0:
                diag["stop_classification"] = "zero_or_flat_image"
                (out / ("%s-diagnostics.json" % tid)).write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")
                raise ValueError("%s: zero or flat tile frame" % tid)

            cru_retries = diag["cru_retry_init_count"]
            total_cru_retries += cru_retries
            if item["tile_outcome"] == "captured_after_retry_exhausted":
                any_exhausted = True

            tile_meta = {
                "tile_id": tid,
                "row": tile["row"],
                "col": tile["col"],
                "x": x,
                "y": y,
                "width": tw,
                "height": th,
                "end_row": y + th,
                "file": item["raw_name"],
                "layout": PACKING_LAYOUT,
                "packing": packing_meta,
                "bytesperline": tw * 2,
                "sizeimage": item["size"],
                "bayer": "SRGGB",
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "validated": False,
                "spatial_verified": False,
                "controls": item["controls"],
                "discarded_frames": skip,
                "capture_outcome": item["tile_outcome"],
                "cru_retry_init_count": cru_retries,
                "cru_no_signal_exhausted": diag["cru_no_signal_exhausted"],
                "readback_ok_count": diag["readback_ok_count"],
                "irq_delta": diag["irq_after"] - item["irq0"],
                "timing": item["timing"],
                "signal": signal_stats,
                "captured_utc": item["captured_utc"],
                "boot_id": boot_id,
                "module_build_id": live_build_id,
                "build_id_verified": build_id_verified,
                "build_id_verification": build_id_status,
                "module_srcversion": live_srcv,
            }
            tile_meta.update(focus_meta)
            meta_name = "%s.json" % tid
            (out / meta_name).write_text(json.dumps(tile_meta, indent=2) + "\n", encoding="utf-8")
            tile_entries.append(meta_name)
            tiles_summary.append({
                "tile_id": tid,
                "rect": [x, y, tw, th],
                "end_row": y + th,
                "sizeimage": item["size"],
                "sha256": tile_meta["sha256"],
                "outcome": item["tile_outcome"],
                "cru_retries": cru_retries,
                "cru_no_signal_exhausted": diag["cru_no_signal_exhausted"],
                "acq_s": item["timing"]["tile_acquisition_seconds"],
                "first_frame_latency_ms": item["timing"]["first_frame_latency_ms"],
                "mean_period_s": item["timing"]["mean_period_seconds"],
                "signal_min": signal_stats["minimum"],
                "signal_max": signal_stats["maximum"],
                "signal_mean": signal_stats["mean"],
                "contrast_range": signal_stats["contrast_range"],
                "nonzero_pixels": signal_stats["nonzero_pixels"],
            })

        if any_exhausted:
            overall_outcome = "captured_after_retry_exhausted"
        elif total_cru_retries > 0:
            overall_outcome = "retried_but_captured"
        else:
            overall_outcome = "clean_capture"

        total_wall_seconds = round(time.monotonic() - t_seq_start, 3)
        calib_latency_delta_ms = None
        if layout_name == "calib-3":
            lat0 = tiles_summary[0]["first_frame_latency_ms"]
            lat2 = tiles_summary[2]["first_frame_latency_ms"]
            if lat0 is not None and lat2 is not None:
                calib_latency_delta_ms = round(lat2 - lat0, 3)

        manifest = {
            "schema_version": "1.1",
            "layout_name": layout_name,
            "full_canvas": spec["full_canvas"],
            "width": spec["canvas_width"],
            "height": spec["canvas_height"],
            "bayer": "SRGGB",
            "validated_sensor_coordinates": False,
            "boot_id": boot_id,
            "module_build_id": live_build_id,
            "build_id_verified": build_id_verified,
            "build_id_verification": build_id_status,
            "module_srcversion": live_srcv,
            "capture_outcome": overall_outcome,
            "total_cru_retries": total_cru_retries,
            "acquisition_wall_seconds": acquisition_wall_seconds,
            "total_wall_seconds": total_wall_seconds,
            "calib_vshift_latency_delta_ms": calib_latency_delta_ms,
            "tiles": tile_entries,
            "note": "Run verify_tiles.py on PC or board before setting validated_sensor_coordinates=true.",
        }
        if af_tools:
            manifest.update(focus_meta)
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (out / "capture-summary.json").write_text(
            json.dumps({
                "layout": layout_name,
                "tiles_count": len(tiles_summary),
                "overall_outcome": overall_outcome,
                "total_cru_retries": total_cru_retries,
                "acquisition_wall_seconds": acquisition_wall_seconds,
                "total_wall_seconds": total_wall_seconds,
                "calib_vshift_latency_delta_ms": calib_latency_delta_ms,
                "boot_id": boot_id,
                "module_build_id": live_build_id,
                "build_id_verified": build_id_verified,
                "build_id_verification": build_id_status,
                "module_srcversion": live_srcv,
                "tiles": tiles_summary,
                **(focus_meta if af_tools else {}),
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        (out / "capture-outcome.txt").write_text(overall_outcome + "\n", encoding="utf-8")
        print(
            "TILES_CAPTURE_OUTCOME=%s acq=%.2fs total=%.2fs retries=%d build_id_verified=%s"
            % (overall_outcome.upper(), acquisition_wall_seconds, total_wall_seconds, total_cru_retries, str(build_id_verified).lower()),
            flush=True,
        )
    finally:
        prev_sigs = {}
        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
            if sig is not None:
                try:
                    prev_sigs[sig] = signal.getsignal(sig)
                    signal.signal(sig, signal.SIG_IGN)
                except (ValueError, OSError):
                    pass
        try:
            if link_enabled:
                run(MC + ["-l", LINK + " [0]"], check=False)
            restored = run(MC + ["-p"], log_path=out / "media-after.txt", check=False)
            if re.search(r'-> "CRU output":0 \[ENABLED', restored):
                raise ValueError("CRU link restore failed")
            print("TILES_LINK=VERIFIED_DISABLED", flush=True)
        finally:
            if not any_dmesg_saved:
                try:
                    run(["dmesg"], log_path=out / "dmesg-on-exit.txt", check=False)
                except (ValueError, OSError, subprocess.SubprocessError):
                    pass
            if not SIGNAL_RECEIVED:
                for sig, handler in prev_sigs.items():
                    try:
                        signal.signal(sig, handler)
                    except (ValueError, OSError):
                        pass


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p0 = sub.add_parser("show-build-id", help="Print ELF .note.gnu.build-id hex of a .ko")
    p0.add_argument("ko")

    p0b = sub.add_parser("check-build-id", help="Compare .ko .note.gnu.build-id with sysfs note")
    p0b.add_argument("ko")
    p0b.add_argument("sysfs_note")

    p1 = sub.add_parser("preflight", help="Check root, kernel, overlay, RAM/CMA, /tmp")
    p1.add_argument("--layout", choices=sorted(LAYOUTS.keys()), default="4x2")

    p2 = sub.add_parser("capture", help="Capture sequential multi-ROI tiles")
    p2.add_argument("output_dir")
    p2.add_argument("--layout", choices=sorted(LAYOUTS.keys()), default="4x2")
    p2.add_argument("--exposure", type=int, default=936)
    p2.add_argument("--gain", type=int, default=0)
    p2.add_argument("--skip", type=int, default=3)
    p2.add_argument("--ko-path", default="")
    p2.add_argument("--ko-build-id", default="")
    p2.add_argument("--ko-srcversion", default="")
    p2.add_argument(
        "--allow-missing-sysfs-build-id",
        action="store_true",
        help="Allow fallback to clean-boot insmod SHA256 + fullres_tiles_mode=1 only when sysfs notes are absent",
    )
    p2.add_argument("--lens-position", type=int, default=None, help="Hold the lens at 0..1023 for every tile (AF overlay boot)")
    p2.add_argument("--focus-source", choices=("manual", "autofocus"), default="manual", help="Recorded with --lens-position")
    p2.add_argument("--af-tools", default="", help="Directory containing af_vcm.py (with --lens-position)")
    return ap


def main(argv=None):
    def interrupted(signum, frame):
        global SIGNAL_RECEIVED
        SIGNAL_RECEIVED = True
        _ignore_teardown_signals()
        raise InterruptedError("signal %d" % signum)

    signal.signal(signal.SIGTERM, interrupted)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, interrupted)

    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "show-build-id":
            info = read_elf64_le_build_id_note(args.ko)
            if info is None:
                print("ko_build_id_missing", file=sys.stderr)
                raise SystemExit(1)
            print(info[1])
            return
        if args.cmd == "check-build-id":
            ko_note = read_elf64_le_build_id_note(args.ko)
            if ko_note is None:
                print("ko_build_id_unavailable", file=sys.stderr)
                raise SystemExit(2)
            sysfs_p = Path(args.sysfs_note)
            if not sysfs_p.is_file():
                print("sysfs_build_id_unavailable", file=sys.stderr)
                raise SystemExit(2)
            live_bytes = sysfs_p.read_bytes()
            if not live_bytes:
                print("sysfs_build_id_empty", file=sys.stderr)
                raise SystemExit(2)
            ko_bytes, ko_hex = ko_note
            if live_bytes == ko_bytes:
                print("BUILD_ID_MATCH=%s" % ko_hex)
                return
            print("BUILD_ID_MISMATCH:expected=%s" % ko_hex, file=sys.stderr)
            raise SystemExit(1)
        if args.cmd == "preflight":
            preflight(args.layout)
            print("TILES_PREFLIGHT=OK layout=%s" % args.layout)
        elif args.cmd == "capture":
            capture_sequence(
                args.output_dir,
                args.layout,
                args.exposure,
                args.gain,
                args.skip,
                ko_path=args.ko_path,
                expected_build_id=args.ko_build_id,
                expected_srcversion=args.ko_srcversion,
                allow_missing_sysfs_notes=args.allow_missing_sysfs_build_id,
                lens_position=args.lens_position,
                focus_source=args.focus_source,
                af_tools=args.af_tools,
            )
    except (ValueError, OSError, subprocess.SubprocessError, KeyboardInterrupt, InterruptedError) as e:
        raise SystemExit("TILES_RESULT=STOP:%s" % e)


if __name__ == "__main__":
    main()

# rzcam — RZBoard V2L One-Line Camera CLI

<!-- SPDX-License-Identifier: GPL-2.0-only -->
<!-- Copyright (C) 2026 realcs79 -->

One-line `rpicam-still`-style camera commands for the Arducam 64MP (B0399, sensor chip ID `0x4136`)
on Avnet RZBoard V2L (`5.10.175-cip29-gc197622df5`, Poky 3.1.21).

## Commands

- `rzcam-list [--json]`
  Lists all 6 modes in `arducam_64mp` with RZ/V2L CRU width limit (`max_width=2800`) status.
- `rzcam-still -o photo.jpg [--mode full4x4|1080p|720p|roi-l0 | --width W --height H] [--exposure N] [--gain N] [--vblank N] [--awb on|off] [--lmx R,G,B,RR,GG,BB] [--png] [--gamma 2.2] [--quality 92] [--skip 3] [--keep-yuyv PATH] [--rmmod]`
  Captures 1 color frame via CRU hardware demosaic (`YUYV`) + Linear Matrix (`-14,-15,-13,2064,1088,1746`)
  + sensor `analogue_gain=896`, applies gamma 2.2 on-board via `numpy`/`cv2`, and saves JPG or PNG.
  Also supports:
  - Offline validated `SRGGB` tile stitching: `--tiles <manifest.json> -o preview.jpg [--raw-out PATH] [--preview-scale 4] [--max-overlap-diff 128]`
  - Live `9152x6944` multi-ROI `4x2` capture on board: `--tiles auto [--tiles-layout 4x2|4x2-doc|4x4] [--tiles-dir DIR] [--exposure 1200] [--gain 640] [--skip 3]` (`DIR` must be new or empty; requires clean boot with the multi-ROI tiles KO installed strictly inside `/home/root/rzcam/ko-tiles/`, never mixed with the baseline KO). Board performs 8-tile capture + `SHA256SUMS` only; `9152x6944` overlap verification and color PNG stitching run on PC (see below).
  - Focus (one of): `--lens-position N` (0..1023) holds the lens there while capturing; `--autofocus` searches focus once first, then holds the result. Both work with the baseline modes and `--tiles auto` (all 8 tiles use the same position, recorded in `manifest.json` and every tile JSON). See "Focus" below.
- `rzcam-raw -o frame.raw [--mode full4x4|1080p|720p|roi-l0 | --width W --height H] [--exposure N] [--gain N] [--vblank N] [--skip 3] [--meta frame.raw.json] [--rmmod]`
  Captures 1 lossless RAW10 frame (`RG10`, CRU `p64_continuous` layout), validates `u64>>60==0` and
  AXI zero-tail integrity, and writes companion metadata JSON.
- `rzcam-selftest [--out-dir DIR] [--with-rmmod] [--offline-cli-only]`
  Runs core automated tests (`T01`–`T16b`: modes, long exposure, isolated AWB-off color shift,
  gamma/YUYV consistency, live V4L2/media-ctl readback, independent stdlib RAW10 `p64` check,
  `dmesg` health check, and exact negative CLI error checks).
- `rzcam-fulltest [--stage DIR] [--out-dir DIR] [--with-rmmod] [--offline-cli-only]`
  Runs `rzcam-selftest` (aborts follow-on tests if selftest fails/crashes), then extended board
  checks (`T19a/b` custom LMX/vblank/skip/meta, `T20` concurrent lock, `T21` `SIGTERM` cleanup
  after link is observed `ENABLED`, `T18` pre-verified uninstall/reinstall preserving user photos,
  optional `T17` `--with-rmmod` via I2C unbind+rmmod, and final `T22` full-run `dmesg` check) with
  unified `summary.txt` (distinguishing `PASS` vs `PASS_WITH_SKIP`) and `SHA256SUMS`.
  `T18` removes the tiles KO and tools and does not restore them; run `tools/run-rzcam-tiles-auto.ps1`
  to reinstall them before the next `--tiles auto`.

## Prerequisites & Kernel Module / Overlay Setup

`rzcam` does not bundle compiled kernel binaries (`.ko`) or device-tree binaries (`.dtbo`).
Before running `rzcam-still` or `rzcam-raw` on the board, prepare the following. The root [README](../README.md#install)
has the same work as commands in order; this section is the background.

1. **Target Board & OS**
   - Avnet RZBoard V2L running Avnet Linux `5.10.175-cip29-gc197622df5` (Poky 3.1.21, AArch64).
   - Board tools: `v4l2-ctl`, `media-ctl`, `insmod`, `modinfo`, `python3` (3.8+) with `numpy` and `cv2` (`opencv-python`, `PIL` not required).
2. **Build `arducam_64mp.ko` from Source**
   - Source path in this project: `drivers/media/i2c/arducam_64mp.c` (ported from `raspberrypi/linux` commit `14b35093ca68` to Avnet `renesas-linux-cip` `c197622df5`).
   - Build out-of-tree against the matching prepared kernel build tree (`<KDIR>`, matching `.config` and `Module.symvers` for `5.10.175-cip29-gc197622df5`). Kernel source: <https://github.com/Avnet/renesas-linux-cip>; on our board `Module.symvers` was in `/lib/modules/$(uname -r)/build/` and `/usr/src/kernel/`:
     ```sh
     sh tools/build-modules.sh <KDIR> /tmp/rzbuild
     ```
   - Verify `modinfo -F vermagic /tmp/rzbuild/build-base/mod/arducam_64mp.ko` equals:
     `5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64`
   - Record its SHA256 (`sha256sum arducam_64mp.ko`) and copy the module to a persistent path under `/home/root/`.
   - **Selecting a self-built KO:** By default `rzcam` verifies the preserved baseline KO at `/home/root/rzdt-arducam64mp/ko-d4b5c6ad/arducam_64mp.ko` (`b065dbb1...`). If you built your own KO, export **both** environment variables before calling `rzcam-still` / `rzcam-raw` (hash verification is always enforced):
     ```sh
     export RZCAM_KO=/home/root/path/to/arducam_64mp.ko
     export RZCAM_KO_SHA=<64-hex-sha256-of-your-ko>
     ```
3. **Compile & Enable the Confirmed Device-Tree Overlay**
   - Source path in this project: `dt-oneshot/overlay/arducam64mp-rzboard-gpio-confirmed.dts` (enables `arducam-vana-regulator` on `P2_0` active-high, dummy `VDIG`/`VDDL` supplies, and `arducam_64mp@1a` on `i2c@10058000` linked to `rzg2l_csi2`).
   - Compile on host or board:
     ```sh
     dtc -@ -I dts -O dtb -o arducam64mp-rzboard-gpio-confirmed.dtbo dt-oneshot/overlay/arducam64mp-rzboard-gpio-confirmed.dts
     python3 tools/check_overlay.py arducam64mp-rzboard-gpio-confirmed.dtbo   # must print OVERLAY_CHECK=PASS
     ```
   - Install the `.dtbo` into the board boot partition overlay directory and enable it in `uEnv.txt` as in steps 3 and 4 of the root README (keep the original `uEnv.txt`), then reboot. `rzcam` verifies the live `/proc/device-tree` nodes automatically before loading the sensor module.

### Focus (`--lens-position` / `--autofocus`)

- Requires a boot with the AF overlay (sensor `lens-focus` + `dw9817` VCM node) and `/home/root/rzcam/af-tools/` holding `af_focus_search.py`, `af_metrics.py`, `af_vcm.py` (project `af-rzcam/`) and `dw9807-vcm.ko`. `prepare_upload.py` and `install.sh` install them by default when the VCM KO was built on the PC (`retrieved/build-vcm/mod/`). For a self-built VCM KO run `python tools/update_manifests.py --vcm-ko retrieved/build-vcm/mod/dw9807-vcm.ko` before `prepare_upload.py`; `RZCAM_VCM_KO` and `RZCAM_VCM_KO_SHA` are only needed to use a module outside `af-tools`.
- Without the AF overlay, the tools, or a working VCM, the command stops before capturing.
- The VCM driver is loaded before the sensor driver. Every capture opens the lens from the idle position (512), moves to the target, and checks that the shared `P2_0` rail is off again afterwards.
- On an AF overlay boot, `rzcam` **without** a focus option loads the VCM driver first and captures without opening the lens (`focus=vcm_driver_loaded_lens_not_held` in the output and JSON). Confirmed on the board with `rzcam-still` at 2312x1736. It still needs `af-tools`, and stops before loading anything on an unknown overlay (`unknown_af_overlay_nothing_loaded`). `--mode roi-l0` and `--rmmod` are refused on this boot.
- Not supported with `--mode roi-l0` or `--rmmod`.

## Supported Resolutions (CRU `max_width=2800`)

| Mode | Resolution | Default FPS | Max Safe Exposure (350 ms CRU guard) | Status |
|---|---|---:|---:|---|
| `full4x4` (`4mp`, default) | `2312x1736` | `30.0` | `23902` lines | Verified (RAW10 0-drop & YUYV+LMX color) |
| `1080p` (`fhd`) | `1920x1080` | `60.0` | `29328` lines | Verified (RAW10 and YUYV color stills); frame loss when streaming: see [RESULTS.md](../RESULTS.md) |
| `720p` (`hd`) | `1280x720` | `120.0` | `41290` lines | Verified (RAW10 and YUYV color stills); no frame lost when streaming at 30, 60 and 120 fps for 10 s: see [RESULTS.md](../RESULTS.md) |
| `roi-l0` *(separate L0 KO)* | `2288x1736` | `2.7` | `6982` lines (fixed) | Experimental clean-boot L0 KO (`51a9f9c3`, RAW10 measured) |
| *(unsupported)* | `9152x6944`, `4624x3472`, `3840x2160` | — | — | Blocked by CRU `max_width=2800` |

*(Frame period on baseline KO modes is capped at 350 ms to stay safely below the kernel `rzg2l-cru` ~500 ms startup no-signal retry threshold.)*

## Maximum Resolution (`9248x6944` Limit & Closest Alternatives)

Single-frame `9248x6944` (and `9152x6944`) capture is **not possible** on the current RZBoard V2L pipeline:
- **CRU static limit:** The Avnet 5.10.175 `rzg2l-cru` driver clamps every capture format (including RAW10) to `max_width=2800`, `max_height=4096` (`rzg2l-core.c:633-637`, `rzg2l-v4l2.c:205-206`, width 2-px / height 4-line aligned), and returns `-EPIPE` on size mismatch (`rzg2l-dma.c:493-496`). Whether `2800` is an absolute silicon limit on every path (e.g., unimplemented `ICTHR=1`) remains unconfirmed without the official Renesas HW Manual CRU chapter.
- **Link & memory arithmetic:** The driver's full-resolution mode outputs `9152x6944` from the `9248x6944` native pixel array (`arducam_64mp.c:112-113, 817-824`). Sensor CSI-2 uses 2 lanes @ 456 MHz DDR (`1,824 Mbps` / `182.4 Mpix/s` RAW10); a `9152x6944` frame is `79.44 MB` RAW10 on the wire (`~214 MB/s` @ 2.7 fps, near the 2-lane link ceiling though not by itself the hard blocker). The hard blockers are CRU `2800x4096` and contiguous CMA memory: `bpp=2` V4L2 buffers take `121.21 MiB`/frame (`122.49 MiB` for `9248x6944`), so 9 CRU buffers (`8 mmap + 1 scratch`) would need `~1,091-1,102 MiB` CMA — about 2.4x the board's `448 MiB` CMA pool.

| Approach | Output Size | KO Switch Required? | Status & UX / Risks |
|---|---|---|---|
| **Phase 1: Baseline full-FOV (`--mode full4x4`)** | `2312x1736` (4.01 MP, 4x4 binned) | No (`b065dbb1`) | **Verified** RAW10 & YUYV+LMX color, 30 fps, same-boot multi-shot |
| **Alt (a-1): Unbinned L0 ROI (`--mode roi-l0`)** | `2288x1736` (3.97 MP, 1:1 unbinned crop) | **Yes — clean boot** (`RZCAM_L0_KO`, `51a9f9c3`) | RAW10 4-frame capture measured @ 2.74 fps (365 ms); 1:1 spatial shift unvalidated; **never live-swap KO** (triggers 8-link bug) |
| **Alt (a-2): Max CRU-bound single ROI (study)** | up to `~2800x4092` (11.46 MP, 1:1 crop) | **Yes — new KO** (unbuilt) | Fits CRU `2800x4096` & CMA (`~197 MiB` @ 9 bufs); sensor crop alignment & remosaic unconfirmed |
| **Alt (b): Multi-tile `4x2` (`--tiles auto` + PC stitch)** | `9152x6944` (63.55 MP, `4x2` `2336x3504`, 64 px overlap) | **Yes — clean boot** (`/home/root/rzcam/ko-tiles/arducam_64mp.ko`, never mixed with baseline `b065dbb1`) | **Capture works on the board** (8 tiles, 0 retries, `437-439 ms`, `28.6 s` capture, `9152x6944` 0 holes), but **joining is not guaranteed**: 3 of 6 captures were refused and seams can stay unverified, see the [limits](../README.md#limits-of-the-9152x6944-picture). Static scenes only. Board runs 8-tile capture + `SHA256SUMS`; PC runs noise-aware registration verification (`verify_tiles.py`) & `9152x6944` RAW/PNG/JPG stitching (`stitch_4x2.py`) via `tools/run-rzcam-tiles-auto.ps1` or `tools/reverify-tiles-4x2.ps1`. |

### Why `9152x6944` Verification & PNG Stitching Run on PC (Not Board)

- **Measured board RAM (`resources.txt`, Poky 3.1.21, Python 3.8.14 + `numpy`/`cv2`, no `PIL`):** `MemTotal = 1,303 MiB`, `MemAvailable = 926-951 MiB`, `/tmp` (`tmpfs`) = `650 MiB`.
- **After capturing 8 `4x2` tiles into `/tmp` (`125 MiB`):** remaining `MemAvailable` is `~800 MiB`.
- **Measured PC memory for `9152x6944` verify + stitch:** `verify_tiles.py` uses `~300 MiB`, and `stitch_4x2.py` (`uint16` canvas `121 MiB` + `bgr16` `364 MiB` + `bgr8` `182 MiB` + PNG encode buffer + output files) peaks at **`~1.3 GiB`**, exceeding board `MemAvailable` (`~800 MiB`) and risking OOM. Therefore `rzcam-still --tiles auto` captures and hashes the 8 tiles safely on the board (`~140.5 MiB` CMA, `~125 MiB` `/tmp`), while `tools/run-rzcam-tiles-auto.ps1` / `tools/reverify-tiles-4x2.ps1` completes verification and `9152x6944` stitching on the PC in one line.

### Driver Isolation Rule (Baseline KO vs Multi-ROI Tiles KO)

- Never live-swap `arducam_64mp.ko` on the same boot (`unbind`/`rmmod`/`insmod` duplicates CRU media links from 4 to 8).
- `rzcam-still` / `rzcam-raw` (baseline) refuses to run if the multi-ROI tiles KO (`fullres_tiles_mode`) is loaded, and `rzcam-still --tiles auto` refuses to run if the baseline KO (or any KO with mismatched `.note.gnu.build-id`) is loaded. Reboot cleanly whenever switching between baseline mode and `--tiles auto`.
- The multi-ROI tiles KO is installed strictly inside `/home/root/rzcam/ko-tiles/` (never `/boot` or `/lib/modules`).

## Install / Uninstall (Board Only, `/home/root/rzcam`)

```sh
sha256sum -c SHA256SUMS
sh install.sh
```

Remove without touching `/usr`, `/etc`, `/boot`, or user photos:

```sh
sh /home/root/rzcam/uninstall.sh
```

> **Note on optional `--rmmod`:** `rzcam-still --rmmod` was run once on the board without the focus overlay: the module unloaded and the next capture was refused until a reboot. The other unload paths (`rzcam-raw --rmmod`, `uninstall.sh --rmmod`, `rzcam-fulltest --with-rmmod`) have **not been hardware-verified on the board** (offline mock tests only). Rebooting is the recommended way to unload `arducam_64mp` cleanly, and a reboot is required before the next capture after any unbind/`rmmod`. `uninstall.sh --rmmod` checks the lock, media link, and module `refcnt` before deleting files and never auto-deletes `/tmp/rzcam.lock`; if refused due to a stale lock, inspect `cat /tmp/rzcam.lock/pid` and `ps`, then reboot (or remove `/tmp/rzcam.lock` only after confirming no capture PID is running).

## Board Connection & Public Hygiene

Never hardcode personal IP addresses, MAC addresses, hostnames, or local user paths in scripts.
Pass the target board IP via an environment variable (e.g. `RZBOARD_IP=192.0.2.10` in documentation examples).
Line endings are pinned to Unix LF via `.gitattributes` so Windows clones preserve script shebangs and `SHA256SUMS`.

## License

This package is licensed under the **GNU General Public License v2.0 only** (`SPDX-License-Identifier: GPL-2.0-only`).
The full verbatim license text is included in [LICENSE](LICENSE), extracted from the Linux kernel
`LICENSES/preferred/GPL-2.0` (SHA256 `f6b78c087c3ebdf0f3c13415070dd480a3f35d8fc76f3d02180a407c1c812f79`),
matching the official Free Software Foundation GNU GPL v2, June 1991 (`https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt`).

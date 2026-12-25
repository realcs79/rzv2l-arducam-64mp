# rzv2l-arducam-64mp: Arducam 64MP (B0399) on Avnet RZBoard V2L

<!-- SPDX-License-Identifier: GPL-2.0-only -->

[한국어](README.ko.md) · [Test results](RESULTS.md) · [Origin and copyright](NOTICE.md)

A Linux 5.10 sensor driver, device-tree overlays, a focus-motor driver, one-line capture commands and
PC tools that join eight pictures into one 9152x6944 image. Experimental work on one board. Not an
official Avnet, Renesas or Arducam product. No warranty.

## Checked setup

| Item | Value |
|---|---|
| Board | Avnet RZBoard V2L (one unit) |
| Kernel | `5.10.175-cip29-gc197622df5`, Poky 3.1.21, Python 3.8 |
| Camera | Arducam 64MP, B0399, 2 lanes, one unit |
| PC | Windows 11, PowerShell 5.1 and 7, Python 3.14, numpy, opencv-python, WSL (tests only) |

Other kernels, boards and cameras were not tried. The scripts stop when the kernel version differs.

## What works and what does not

| Function | State |
|---|---|
| 2312x1736 RAW10 and colour stills | Works on the board |
| 1920x1080 and 1280x720 RAW10 and colour | Still pictures work on the board |
| Streaming without recording | 1280x720 colour up to 120 fps and 2312x1736 RAW10 at 30 fps lost no frame in 10 s. **1920x1080 and 2312x1736 colour lose frames, a different share each time** (1080p: 6.0 to 20.8% at 30 fps, 2.1 to 12.5% at 60 fps), see [RESULTS.md](RESULTS.md) |
| Hardware H.264 recording | Tried with GStreamer, not included. 1280x720 at 30 fps was correct (10 s). **1080p works at 30 fps when scaled to 1920x1056** (3 s). At 1920x1080 the colours are wrong. See [RESULTS.md](RESULTS.md) |
| 9152x6944, eight tiles joined on the PC | Works, but **success is not guaranteed for every shot** |
| Autofocus once, then eight tiles at that position | Works on the board (one lens position, 448) |
| Resume after the SSH connection drops during capture | Works on the board (the test kills the PC's ssh process). It saves the capture; joining the tiles can still be refused |
| `--autofocus` at 2312x1736 | Works on the board (lens position 432 in the recorded run) |
| `rzcam-still --rmmod` | Works on the board without the focus overlay. Reboot before the next capture |
| `rzcam-still` (2312x1736) without a focus option after booting the focus overlay | Works on the board. The lens position is not held |
| `rzcam-raw` (2312x1736) after booting the focus overlay | Works on the board. The lens position is not held |
| 9152x6944 in a single exposure | Not possible: the kernel's CRU driver accepts at most 2800 pixels per line |
| Continuous autofocus, video recording command, tuned colour | Not included |

### Limits of the 9152x6944 picture

- It is eight exposures taken one after another. Capture takes about 30 s and the whole board job about
  4 minutes. Fix the camera firmly and photograph things that do not move.
- **Many shots do not pass.** Six 4x2 captures were examined: two were joined by coordinates with some
  unverified seams, four failed the seam check. Of those four, one could be corrected and three were refused.
  None of the six had every seam verified.
- **Unverified seams**: where a wall or a dark area has no texture, the tools cannot check the seam. They still
  write the picture, name it `stitched_coord_unverified_*` and list those seams. Check them by eye.
- **Corrected picture** (`stitched_corrected_*`): pixels were moved and recalculated, so it has no RAW. Do not
  use it for measurement. The thresholds come from only five captures.
- **Small, dim objects that moved** can be left misaligned without a warning (3 of 1,150 simulated cases).
- The tiles drift by a fraction of a pixel to a few pixels between shots. **The physical cause is not known.**

Read `stitch-summary.txt` for every picture. `SUCCESS_VERIFIED` is the only status with all seams checked.

## Warning before you change `/boot`

The camera needs a device-tree overlay, so one line of `/boot/uEnv.txt` changes. **A mistake or a power cut
while writing can leave the board unable to boot.** `/boot` is a FAT partition on the eMMC.

- Have a serial (UART) console connected and tested first. Use stable power.
- Keep the original `uEnv.txt` as `/boot/uEnv.bak` **and** on your PC (step 3). Never overwrite that backup.
- **There is no verified way in this project to recover a damaged eMMC or boot partition.** Writing back a
  partition image and booting from other media were never tested. If you cannot accept that, do not install.

Nothing in this repository writes to `/boot`. You do it by hand (steps 3, 4 and 7 below).

### If the board does not boot

1. **Linux still starts**: restore the backup and reboot.
   ```sh
   cp /boot/uEnv.bak /boot/uEnv.new && sync && cmp /boot/uEnv.bak /boot/uEnv.new && mv /boot/uEnv.new /boot/uEnv.txt && sync
   reboot
   ```
2. **Linux does not start**: on the serial console press Enter during the 2 s countdown. At the `=>` prompt:
   ```
   setenv bootenvfile uEnv.bak
   boot
   ```
   or, without `uEnv.txt` (no overlays, so **no camera and no HDMI picture**; the serial console is the way in):
   ```
   run bootimage
   ```
   Never type `saveenv`. Stopping the countdown and these U-Boot variables were confirmed on the board.
   **Actually booting with these two commands was not tested.** Once Linux runs, restore the file as in point 1: the U-Boot
   setting lasts for one boot only.
3. **The partition itself is damaged**: no verified method. Ask Avnet support before writing anything.

## Install

No binaries are included. They only fit one exact kernel build, so you build them yourself.

Do the steps in this order. **`powershell` blocks run on the PC in this folder (`rzv2l-arducam-64mp`), `sh` blocks run
on the board as root.** Keep one PowerShell window open: `$env:RZBOARD_IP` and `$B` are lost when you close it. Do not reboot
the board between steps 1 and 4, because `/tmp` may be emptied. Stop at the first error.

The order of these commands was tested with fake files only. Nobody has yet done the whole install from this folder.

### 1. Build the modules and overlays (on the board)

Kernel source: <https://github.com/Avnet/renesas-linux-cip>, commit `c197622df526c82ae9e3674e06b4092dac33eafa`. You do not
need to download it if the board has `/lib/modules/$(uname -r)/build`, but that folder alone is not enough. On our board it was
an unprepared kernel source: generated headers such as `asm/unaligned.h` and tools such as `modpost` and `dtc` were missing.
`build-modules.sh` makes them in the copy in `/tmp` with `make prepare0`, then builds. The original folder is not changed.

```powershell
$env:RZBOARD_IP = "192.0.2.10"   # your board's address
$B = "root@$env:RZBOARD_IP"
ssh $B "mkdir /tmp/src"
scp -r af drivers dt-oneshot fullres tools "${B}:/tmp/src/"
```

```sh
cd /tmp/src
sha256sum "/lib/modules/$(uname -r)/build/Module.symvers"   # ours: e174b414ff6ce068...
cp -a "/lib/modules/$(uname -r)/build/." /tmp/kernel-build
sh tools/build-modules.sh /tmp/kernel-build /tmp/rzbuild
modinfo -F vermagic /tmp/rzbuild/build-tiles/mod/arducam_64mp.ko
# must print: 5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64
D=/tmp/kernel-build/scripts/dtc/dtc
"$D" -@ -I dts -O dtb -o /tmp/arducam64mp-rzboard-gpio-confirmed.dtbo dt-oneshot/overlay/arducam64mp-rzboard-gpio-confirmed.dts
"$D" -@ -I dts -O dtb -o /tmp/arducam64mp-rzboard-gpio-af.dtbo af/overlay/arducam64mp-rzboard-gpio-af.dts
python3 tools/check_overlay.py /tmp/arducam64mp-rzboard-gpio-*.dtbo || { rm -f /tmp/arducam64mp-rzboard-gpio-*.dtbo; false; }
# must print OVERLAY_CHECK=PASS twice. If not, it deletes the two files: do not go on
```

- `Module.symvers` holds the symbol versions of the running kernel. Use the file from the board. On our board the copies in
  `/lib/modules/$(uname -r)/build/` and `/usr/src/kernel/` were the same file as the one we built with.
- The preparation needs `gcc`, `make`, `flex`, `bison`, `bc`, the OpenSSL headers and a few more on the board. Everything that is
  missing is listed as `MISSING=` before it starts.
- If the preparation changes the kernel release, `Module.symvers`, `.config`, or one of the headers that were already there (`bounds.h`,
  `timeconst.h`, `asm-offsets.h`, `vdso-offsets.h`), the script stops with `KERNEL=CHANGED`. The exception
  is the `.config` lines that describe the compiler (`CC_VERSION_TEXT`, `CC_CAN_LINK`, `GCC_PLUGIN` entries that are off). They change
  when you build with the board's own compiler, and the script shows them. The modules we ran on the board were built with these
  lines changed too. It does stop when a plugin that was on disappears.
- The folder on our board also lacks `kernel/bounds.c`, `kernel/time/timeconst.bc`, `arch/arm64/kernel/asm-offsets.c` and the top
  `Kbuild` file that reads them. The headers made from these sources are already there, so nothing needs to be downloaded.
- Our modules were built from a copy of this folder after `make prepare`, with GCC 9.3.0. `build-modules.sh`
  also built all four modules on our board this way. Photos were taken with two of them, `build-base` and `build-vcm`; the `build-tiles`
  and `build-L0` made this way were never loaded.
- `BUILD=OK` must appear four times. Only GCC 9.3.0 was tried; another version may stop with `KERNEL=CHANGED`.
- `dtc` may warn that `#address-cells/#size-cells are not necessary`; that is harmless. `check_overlay.py` stops when a part of the
  overlay would be ignored by the kernel. An overlay must use `&{/} { ... }`, not `/ { ... }`, for new top-level nodes.
  It checks the structure only, not whether values such as pins or `status` are right.
- To repeat this step, first remove `/tmp/src`, `/tmp/kernel-build` and `/tmp/rzbuild` on the board. A reboot also empties `/tmp`.

Copy the results to the PC. Git ignores `retrieved/`.

```powershell
New-Item -ItemType Directory -Force retrieved | Out-Null
scp -r "${B}:/tmp/rzbuild/build-*" retrieved/
```

| Folder | Use |
|---|---|
| `build-base` | normal resolutions |
| `build-tiles` | the eight tiles |
| `build-L0` | only compared with `build-tiles` before upload. Never loaded |
| `build-vcm` | focus motor |

### 2. Install the commands and the focus tools

The scripts accept only the focus module whose hash is in `rzcam/rzcam-common.sh`. The first command writes your hash there.
The second one collects the files, including `af-tools` for the focus overlay. `retrieved/upload` must not exist yet; delete
it, and `/tmp/rzcam-upload` on the board, before you repeat this step.

```powershell
python tools/update_manifests.py --vcm-ko retrieved/build-vcm/mod/dw9807-vcm.ko
python rzcam/prepare_upload.py retrieved/upload   # must print AF_TOOLS=staged
scp -r retrieved/upload/rzcam "${B}:/tmp/rzcam-upload"
scp retrieved/build-base/mod/arducam_64mp.ko "${B}:/home/root/arducam_64mp.ko"
```

```sh
sh /tmp/rzcam-upload/install.sh
```

### 3. Back up `uEnv.txt` once

Read the warning above first. This never overwrites an existing backup, so you can run it again.

```sh
[ -e /boot/uEnv.bak ] || { cp /boot/uEnv.txt /boot/uEnv.tmp && sync && cmp /boot/uEnv.txt /boot/uEnv.tmp && mv /boot/uEnv.tmp /boot/uEnv.bak && sync; }
if [ ! -s /boot/uEnv.bak ] || grep '^fdt_extra_overlays=' /boot/uEnv.bak; then echo "BACKUP=STOP"; else echo "BACKUP=OK"; fi
cmp /boot/uEnv.txt /boot/uEnv.bak   # first time only: must print nothing
```

Go on only after `BACKUP=OK`. On `BACKUP=STOP` the backup is empty or already contains an overlay line, so it is not the
original file. If the last command reports a difference the first time, `uEnv.bak` came from somewhere else. In both cases
find out which file is the original before you change anything.

```powershell
if (-not (Test-Path retrieved/uEnv.bak)) { scp "${B}:/boot/uEnv.bak" retrieved/uEnv.bak }
Get-Content retrieved/uEnv.bak
```

### 4. Start with the overlay without focus

| Overlay | Use |
|---|---|
| `arducam64mp-rzboard-gpio-confirmed` | camera without focus. Needed for steps 5 and 6 |
| `arducam64mp-rzboard-gpio-af` | camera with focus. Both modules must be loaded, or no video device appears |

```sh
cp /tmp/arducam64mp-rzboard-gpio-confirmed.dtbo /tmp/arducam64mp-rzboard-gpio-af.dtbo /boot/overlays/ && sync
(cd /tmp && sha256sum arducam64mp-rzboard-gpio-confirmed.dtbo arducam64mp-rzboard-gpio-af.dtbo) > /home/root/overlays.sha256   # for step 7
DTBO=arducam64mp-rzboard-gpio-confirmed.dtbo
ls -l "/boot/overlays/$DTBO"
{ grep -v '^fdt_extra_overlays=' /boot/uEnv.bak; echo "fdt_extra_overlays=$DTBO"; } > /boot/uEnv.new && sync
diff /boot/uEnv.bak /boot/uEnv.new   # only the last line may be new
```

The new file is always made from the backup, so it has exactly one overlay line. We only tested the camera as the single
overlay. When the comparison is right:

```sh
DTBO=arducam64mp-rzboard-gpio-confirmed.dtbo
if [ -s /boot/uEnv.bak ] && cmp "/tmp/$DTBO" "/boot/overlays/$DTBO"; then
    mv /boot/uEnv.new /boot/uEnv.txt && sync && echo "UENV=OK"
else echo "UENV=STOP"; fi
cat /boot/uEnv.txt
```

When it prints `UENV=OK`, reboot. On `UENV=STOP` nothing was changed: the backup or the overlay is missing, or the copy differs from the file in `/tmp`. Go back to step 1 or 3.

```sh
reboot
```

### 5. Take a photo at normal resolution

The two `export` lines are lost at every login; type them again. More options: [rzcam/README.md](rzcam/README.md).

```sh
export RZCAM_KO=/home/root/arducam_64mp.ko
export RZCAM_KO_SHA=$(sha256sum "$RZCAM_KO" | cut -d ' ' -f1)
/home/root/rzcam/rzcam-still -o /home/root/photo.jpg
```

Copy the picture to the PC and look at it. Do not go on if the command stopped with an error.

```powershell
scp "${B}:/home/root/photo.jpg" retrieved/photo.jpg
```

The tile module of step 6 needs a fresh start:

```sh
reboot
```

### 6. Check the tile coordinates (once per module build)

Works only with the overlay without focus: with the focus overlay this script does not load the focus module, so no video
device appears.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\run-tiles-calib-h3504.ps1
```

You can now take 9152x6944 pictures without autofocus: reboot, then use the command of step 8 without `-Autofocus`.

### 7. Switch to the overlay with focus

```sh
DTBO=arducam64mp-rzboard-gpio-af.dtbo
ls -l "/boot/overlays/$DTBO"
{ grep -v '^fdt_extra_overlays=' /boot/uEnv.bak; echo "fdt_extra_overlays=$DTBO"; } > /boot/uEnv.new && sync
diff /boot/uEnv.bak /boot/uEnv.new   # only the last line may be new
```

When the comparison is right:

```sh
DTBO=arducam64mp-rzboard-gpio-af.dtbo
if [ -s /boot/uEnv.bak ] && (cd /boot/overlays && grep " $DTBO\$" /home/root/overlays.sha256 | sha256sum -c -); then
    mv /boot/uEnv.new /boot/uEnv.txt && sync && echo "UENV=OK"
else echo "UENV=STOP"; fi
cat /boot/uEnv.txt
```

When it prints `UENV=OK`, reboot. On `UENV=STOP` nothing was changed: the backup or the overlay is missing, or the overlay differs from the one of step 4. Repeat step 1 and the first block of step 4.

```sh
reboot
```

With this overlay you can also add `--autofocus` to the `rzcam-still` command of step 5 (type the two `export` lines first).

### 8. 9152x6944 with autofocus

**Reboot the board before each capture.** This captures, downloads, checks and joins.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\run-rzcam-tiles-auto.ps1 -Autofocus
```

Results go to `retrieved/rzcam-tiles/`. If the connection is lost, run the printed `RESUME_COMMAND`.
`tools/reverify-tiles-4x2.ps1` checks and joins a downloaded capture again without the board. Optional:
`tools/test-rzcam-focus-board.ps1` does the same capture with a deliberate connection drop.

### RAW files

`rzcam-raw` and the tiles store RAW10 packed by the camera interface. On the PC:

```powershell
python rzcam/rzcam_convert.py unpack-raw --help
```

## Fixed hashes and paths

These are pinned to the author's build on purpose. A module you build has another hash.

| Pinned value | What happens with your build | Solution |
|---|---|---|
| Normal-resolution module: path and SHA256 in `rzcam-common.sh` | `rzcam-still` and `rzcam-raw` refuse | `RZCAM_KO` and `RZCAM_KO_SHA` (step 5) |
| Focus module: SHA256 in `rzcam-common.sh` | the PC upload stops | `tools/update_manifests.py --vcm-ko` (step 2) |
| Tile calibration belongs to one module build | capture stops: build-id differs | run the calibration again (step 6) |
| Kernel `5.10.175-cip29-gc197622df5` | everything refuses | port and re-check; do not just edit the string |
| PC folder `retrieved/` | runner stops: file missing | step 1, or `-BuildDir`, `-RefL0Ko`, `-CalibReport` |
| Board folder `/home/root/rzcam` | fixed | use the root user of the Avnet image |

After editing any file listed in a `SHA256SUMS`, run `python tools/update_manifests.py`.
The hash changes were tested offline only.

## Tests without a board

```powershell
python tools/run_offline_tests.py
```

Needs Windows, WSL, PowerShell 5.1 and 7, numpy and opencv-python. It uses synthetic modules and images. Parts that
need real photographs print `SKIP`, because those photographs are not published.

Before you publish a fork, run `python tools/check_release.py`. It looks for addresses, names and binaries.

## Licence

GPL-2.0-only, see [LICENSE](LICENSE). Origins are in [NOTICE.md](NOTICE.md).

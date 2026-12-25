#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Run every offline test in parallel. No board, no network.

Windows with WSL, PowerShell 5.1 and 7, Python 3.9+, numpy and opencv-python.
Works on a temporary copy of this folder, so synthetic modules never mix with your own files.
Usage: python tools/run_offline_tests.py
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import make_test_ko
import test_readme_steps
import update_manifests

ROOT = Path(__file__).resolve().parent.parent
SECTION = (
    "import importlib.util as u,sys; sys.path.insert(0,'fullres/trial-tiles');"
    "s=u.spec_from_file_location('v','fullres/trial-tiles/validate_tiles_offline.py');"
    "v=u.module_from_spec(s); s.loader.exec_module(v); getattr(v,sys.argv[1])()"
)
SECTIONS = (
    "driver_source", "python_and_shell", "real_elf_build_id_and_abi", "mocked_capture", "synthetic_registration_and_stitch",
    "real_l0_hardware_data", "rzcam_integrated_offline", "probe_ps1_offline", "reverify_ps1", "noise_aware_registration", "real_calib3",
    "subpixel_correction", "public_hygiene",
)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def wsl(root, script, stdin=""):
    r = subprocess.run(["wsl", "-e", "sh", "-c", script], cwd=root, input=stdin.encode(), capture_output=True)
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    assert r.returncode == 0, out
    return r.stdout.decode("utf-8", "replace")


def sources(root):
    """Patches and generator reproduce the driver sources byte for byte; build-modules.sh works with a fake kernel tree."""
    base, tiles = root / "drivers/media/i2c/arducam_64mp.c", root / "fullres/trial-tiles/arducam_64mp.c"
    out = wsl(root, """set -e; T=$(mktemp -d); trap 'rm -rf "$T"' 0
cp drivers/media/i2c/arducam_64mp.c $T/a.c; patch -s -R $T/a.c patches/0001-*.patch; sha256sum < $T/a.c
cp drivers/media/i2c/arducam_64mp.c $T/b.c; patch -s $T/b.c patches/0002-*.patch; sha256sum < $T/b.c
cat > $T/fake.sh; B=$PWD/tools/build-modules.sh; export PATH=$T/bin:$PATH
sh $T/fake.sh $T/k $T/bin $B; sh $B $T/k $T/out; sh $B $T/k $T/again > /dev/null
for d in $T/out/*; do (cd $d && sha256sum -c --quiet SHA256SUMS); done
# bad NAME EDIT EXPECTED...: a new fake kernel, one change, build-modules.sh must fail and print every EXPECTED text
bad() { n=$1; sh $T/fake.sh $T/$n $T/bin-$n $B; (cd $T/$n; eval "$2"); shift 2
  ! PATH=$T/bin-$n:$PATH sh $B $T/$n $T/out-$n > $T/$n.log 2>&1 || { echo "accepted: $n"; exit 1; }
  for w; do grep -qF -- "$w" $T/$n.log || { cat $T/$n.log; echo "$n: no $w"; exit 1; }; done; }
bad compile "echo 'modules: ; false' >> Makefile" BUILD=FAIL:build-base BUILD=FAIL:build-vcm
bad vermagic "echo 'echo other' > ../bin-vermagic/modinfo" 'BUILD=FAIL:build-base vermagic=other'
[ -z "$(find $T/out-vermagic -name '*.ko')" ]
G=arch/arm64/include/generated
bad headers "echo rm $G/asm/unaligned.h $G/uapi/asm/stat.h > after.sh" MISSING=$G/asm/unaligned.h MISSING=$G/uapi/asm/stat.h PREPARE=FAIL
bad needs "rm Kconfig include/generated/bounds.h; echo CONFIG_SYSTEM_TRUSTED_KEYRING=y >> .config; echo exit 1 > ../bin-needs/gcc; chmod +x ../bin-needs/gcc" MISSING=Kconfig MISSING=include/generated/bounds.h 'MISSING=C library' MISSING=OpenSSL
[ ! -e $T/needs/prepare.log ]
bad config "echo 'echo CONFIG_PREEMPT=y >> .config' > after.sh" 'KERNEL=CHANGED: .config' CONFIG_PREEMPT
bad plugin "echo CONFIG_GCC_PLUGIN_RANDSTRUCT=y >> .config" 'KERNEL=CHANGED: .config'
bad header "echo 'echo other > include/generated/asm-offsets.h' > after.sh" 'KERNEL=CHANGED: include/generated/asm-offsets.h' '< /* original asm-offsets */' '> other'
bad kbuild "touch Kbuild" MISSING=kernel/bounds.c MISSING=kernel/time/timeconst.bc MISSING=arch/arm64/kernel/asm-offsets.c
# A full source tree that was never built: Kbuild and its sources are there, the headers and module.lds are made
sh $T/fake.sh $T/full $T/bin-full $B; (cd $T/full; K="kernel/bounds.c kernel/time/timeconst.bc arch/arm64/kernel/asm-offsets.c"
  mkdir -p kernel/time arch/arm64/kernel; for f in Kbuild $K; do echo x > $f; done
  N="scripts/module.lds include/generated/bounds.h include/generated/timeconst.h include/generated/asm-offsets.h include/generated/vdso-offsets.h"
  rm $N; echo "for f in $N; do echo new > \\$f; done" > after.sh)
PATH=$T/bin-full:$PATH sh $B $T/full $T/out-full | grep -F 'PREPARE=OK:5.10.175-cip29-gc197622df5 (modules_prepare)' > /dev/null
bad symvers "echo 'echo y > Module.symvers' > after.sh" 'KERNEL=CHANGED: Module.symvers'
bad release "echo 'echo 5.10.175+ > include/config/kernel.release' > after.sh" 'KERNEL=CHANGED: kernel.release=5.10.175+'
[ ! -e $T/out-release ]; ! sh $B /usr/src $T/original 2>/dev/null""", test_readme_steps.FAKE_KERNEL)
    assert out.split()[0] == "e3749caecee023ccf38c5bc3f6b4424fdafc9fafa211cef67395ec69b902ed53", out  # raspberrypi/linux 14b35093ca68
    assert out.split()[2] == sha(tiles) and out.count("BUILD=OK") == 4, out
    before = sha(tiles)
    subprocess.run([sys.executable, "fullres/trial-tiles/make_tiles_driver.py"], cwd=root, check=True, capture_output=True)
    assert sha(tiles) == before and sha(base).startswith("d4b5c6ad759f"), "generated tile driver differs"
    return "[PASS] patches, tile driver generator and build-modules.sh"


def main():
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    for tool in ("wsl", "powershell", "pwsh"):
        assert shutil.which(tool), "missing: " + tool
    with tempfile.TemporaryDirectory(prefix="rzpub-", ignore_cleanup_errors=True) as td:
        root = Path(td) / "project"
        shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns("retrieved", "__pycache__", ".git"))
        # The published manifests must match before the test copy is changed.
        for m, base in (("rzcam", "rzcam"), ("af-rzcam", "af-rzcam"), ("fullres/trial-tiles", ".")):
            for line in (root / m / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
                digest, name = line.split("  ", 1)
                assert sha(root / base / name) == digest, "SHA256SUMS mismatch: " + name
        print("[PASS] SHA256SUMS", flush=True)
        print(sources(root), flush=True)
        subprocess.run([sys.executable, "tools/check_release.py", "--self-test"], cwd=root, check=True)
        make_test_ko.make_tree(root / "retrieved")
        update_manifests.update(root, root / "retrieved/build-vcm/mod/dw9807-vcm.ko")

        jobs = {s: ["-c", SECTION, "test_" + s] for s in SECTIONS}
        jobs.update(check_overlay=["tools/test_check_overlay.py"], tiles_auto=["tools/test_rzcam_tiles_auto.py"], focus=["tools/test_rzcam_focus.py"], readme_steps=["tools/test_readme_steps.py"], af_rzcam=["af-rzcam/test_af_rzcam_offline.py"])

        def run(item):
            t = time.monotonic()
            r = subprocess.run([sys.executable] + item[1], cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
            return item[0], r.returncode, r.stdout + r.stderr, time.monotonic() - t

        failed = []
        with ThreadPoolExecutor(7) as ex:
            for name, rc, out, sec in ex.map(run, jobs.items()):
                print("== %s rc=%d %.0f s" % (name, rc, sec))
                print("\n".join(x for x in out.splitlines() if rc or "PASS" in x or "SKIP" in x), flush=True)
                if rc:
                    failed.append(name)
    print("OFFLINE_TESTS=" + ("FAIL:" + ",".join(failed) if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

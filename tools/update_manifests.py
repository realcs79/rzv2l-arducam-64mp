#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Refresh the three SHA256SUMS files after an edit, and pin your own focus motor module.

  python tools/update_manifests.py                                      after editing a listed file
  python tools/update_manifests.py --vcm-ko retrieved/build-vcm/mod/dw9807-vcm.ko   after building it yourself
"""
import argparse
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def update(root=ROOT, vcm_ko=None):
    if vcm_ko:
        common = root / "rzcam/rzcam-common.sh"
        text, n = re.subn("(?m)^RZCAM_DEFAULT_VCM_KO_SHA='[0-9a-f]{64}'$", "RZCAM_DEFAULT_VCM_KO_SHA='%s'" % sha(vcm_ko), common.read_text(encoding="utf-8"))
        assert n == 1, "RZCAM_DEFAULT_VCM_KO_SHA line not found"
        common.write_bytes(text.encode("utf-8"))
    for manifest, base in (("rzcam/SHA256SUMS", "rzcam"), ("af-rzcam/SHA256SUMS", "af-rzcam"), ("fullres/trial-tiles/SHA256SUMS", ".")):
        names = [line.split("  ", 1)[1] for line in (root / manifest).read_text(encoding="utf-8").splitlines() if line]
        (root / manifest).write_bytes("".join("%s  %s\n" % (sha(root / base / n), n) for n in names).encode("utf-8"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vcm-ko", type=Path, help="pin this self-built dw9807-vcm.ko in rzcam/rzcam-common.sh")
    update(vcm_ko=ap.parse_args().vcm_ko)
    print("MANIFESTS=UPDATED")

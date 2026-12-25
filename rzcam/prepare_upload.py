#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Prepare a clean PC upload staging directory containing only hash-verified rzcam files.

Python 3.8+ standard library only.
"""
import argparse
import hashlib
import re
import shutil
from pathlib import Path, PurePosixPath


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("destination", type=Path, help="New staging directory path")
    args = ap.parse_args()

    pkg_dir = Path(__file__).resolve().parent
    manifest = pkg_dir / "SHA256SUMS"
    manifest_bytes = manifest.read_bytes()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    files = []
    for line in manifest_bytes.decode("utf-8").splitlines():
        if not line.strip():
            continue
        digest, name = line.split("  ", 1)
        clean = name[2:] if name.startswith("./") else name
        rel = PurePosixPath(clean)
        if rel.is_absolute() or ".." in rel.parts or "\\" in name or len(rel.parts) != 1:
            raise SystemExit("STOP: unsafe manifest path: " + name)
        source = pkg_dir / clean
        if not source.is_file() or source.is_symlink():
            raise SystemExit("STOP: missing or symlink source: " + clean)
        if pkg_dir not in source.resolve().parents:
            raise SystemExit("STOP: source outside package: " + clean)
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise SystemExit("STOP: hash mismatch: " + clean)
        files.append((source, clean, digest))

    if not files:
        raise SystemExit("STOP: empty manifest")

    dst_pkg = args.destination / "rzcam"
    dst_pkg.mkdir(parents=True, exist_ok=False)

    for source, clean, digest in files:
        target = dst_pkg / clean
        shutil.copyfile(source, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise SystemExit("STOP: copied hash mismatch: " + clean)

    copied_manifest = dst_pkg / "SHA256SUMS"
    shutil.copyfile(manifest, copied_manifest)
    if hashlib.sha256(copied_manifest.read_bytes()).hexdigest() != manifest_sha:
        raise SystemExit("STOP: copied manifest hash mismatch")

    # Lens tools, needed on any boot with the AF overlay. Skipped where the VCM KO was not built.
    vcm_ko = pkg_dir.parent / "retrieved/build-vcm/mod/dw9807-vcm.ko"
    if vcm_ko.is_file():
        af_dir = pkg_dir.parent / "af-rzcam"
        pins = dict(reversed(line.split("  ", 1)) for line in (af_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines() if line)
        common = (pkg_dir / "rzcam-common.sh").read_text(encoding="utf-8")
        pins["dw9807-vcm.ko"] = re.search("RZCAM_DEFAULT_VCM_KO_SHA='([0-9a-f]{64})'", common).group(1)
        dst_af = dst_pkg / "af-tools"
        dst_af.mkdir()
        sums = ""
        for source in (af_dir / "af_focus_search.py", af_dir / "af_metrics.py", af_dir / "af_vcm.py", vcm_ko):
            target = dst_af / source.name
            shutil.copyfile(source, target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != pins[source.name]:
                raise SystemExit("STOP: hash mismatch: " + source.name)
            sums += "%s  %s\n" % (pins[source.name], source.name)
        (dst_af / "SHA256SUMS").write_bytes(sums.encode("utf-8"))
    print("AF_TOOLS=" + ("staged" if vcm_ko.is_file() else "skipped_no_vcm_ko"))

    print("UPLOAD_PREPARED=" + str(args.destination.resolve()))
    print("FILES_VERIFIED=%d" % len(files))
    print("MANIFEST_SHA256=" + manifest_sha)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

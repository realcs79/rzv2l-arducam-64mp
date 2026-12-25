#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Prepare a clean PC upload staging directory for multi-ROI tile build & capture.

Copies only hash-verified files listed in fullres/trial-tiles/SHA256SUMS
so the user can upload everything in one scp command and verify sha256sum -c on board.
"""
import argparse
import hashlib
import shutil
from pathlib import Path, PurePosixPath


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("destination", type=Path, help="New staging directory on PC")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    root = here.parents[1]
    manifest = here / "SHA256SUMS"
    manifest_bytes = manifest.read_bytes()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    files = []
    for line in manifest_bytes.decode("utf-8").splitlines():
        if not line.strip():
            continue
        digest, name = line.split("  ", 1)
        rel = PurePosixPath(name)
        if rel.is_absolute() or ".." in rel.parts or "\\" in name:
            raise SystemExit("STOP: invalid manifest path: %s" % name)
        src = root / name
        if src.is_symlink() or root not in src.resolve().parents:
            raise SystemExit("STOP: unsafe source path: %s" % name)
        actual = hashlib.sha256(src.read_bytes()).hexdigest()
        if actual != digest:
            raise SystemExit("STOP: hash mismatch for %s (%s != %s)" % (name, actual, digest))
        files.append((src, name, digest))

    args.destination.mkdir(exist_ok=False)
    for src, name, digest in files:
        dst = args.destination / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        if hashlib.sha256(dst.read_bytes()).hexdigest() != digest:
            raise SystemExit("STOP: copied hash mismatch: %s" % name)

    copied_manifest = args.destination / "fullres/trial-tiles/SHA256SUMS"
    shutil.copyfile(manifest, copied_manifest)
    if hashlib.sha256(copied_manifest.read_bytes()).hexdigest() != manifest_sha:
        raise SystemExit("STOP: copied manifest hash mismatch")

    print("UPLOAD_PREPARED=%s" % args.destination.resolve())
    print("FILES_STAGED=%d" % len(files))
    print("MANIFEST_SHA256=%s" % manifest_sha)


if __name__ == "__main__":
    main()

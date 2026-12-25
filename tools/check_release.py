#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Search this folder for things that must not be published. Run before every push.

Every file is read as raw bytes (text and UTF-16), so image metadata and binaries are covered too.
Anything that is not plain UTF-8 text is reported by itself: this repository holds no images or binaries.
Usage: python tools/check_release.py [extra word ...]     --self-test checks the checker
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = {
    "private or public IP": rb"(?<![\w.])(?!192\.0\.2\.|127\.0\.0\.1|0\.0\.0\.0)(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?![\w.])",
    "MAC address": rb"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])",
    "email": rb"[\w.+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}",
    "user path": rb"[A-Za-z]:[\\/]+Users[\\/]+\w|/Users/\w|/mnt/c/Users/\w|/home/(?!root\b)[\w-]+/",
    "password or key": rb"(?i)password\s*[=:]\s*\S|ssh[p]ass|BEGIN [A-Z ]*PRIVATE KEY|ssh-(?:rsa|ed25519) AAAA",
}
# Author of the original driver, kept as attribution.
ALLOWED = {b"info@arducam.com"}
# The owner's public GitHub name. Allowed only as a word of its own: emails, user paths and longer names are still reported.
PUBLIC_ID = "realcs79"


def scan(root, words):
    pats = {k: re.compile(v) for k, v in PATTERNS.items()}
    words = [w for w in words if w.lower() != PUBLIC_ID]
    if words:
        pats["private word"] = re.compile(b"|".join(re.escape(w.encode("utf-8")) for w in words), re.I)
    alone = re.compile(rb"(?i)(?<![\w+-])%s(?![\w+@-])" % PUBLIC_ID.encode())  # a private word may be a part of the public ID
    pats["public ID inside a longer name"] = re.compile(rb"(?i)[\w.+-]*(?:[\w+-]%(id)s|%(id)s[\w+@-])[\w.@-]*" % {b"id": PUBLIC_ID.encode()})
    found = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            found.append((rel, "symbolic link", ""))
        if not p.is_file() or rel.split("/")[0] in ("retrieved", ".git") or "__pycache__" in rel:
            continue
        data = p.read_bytes()
        try:
            data.decode("utf-8")
            binary = b"\0" in data
        except UnicodeDecodeError:
            binary = True
        if binary:
            found.append((rel, "not plain text", ""))
        for view in (data, data.replace(b"\0", b"")) if binary else (data,):
            for what, pat in pats.items():
                hits = pat.finditer(alone.sub(b"", view) if what == "private word" else view)
                found += [(rel, what, m.group(0).decode("utf-8", "replace")) for m in hits if m.group(0) not in ALLOWED]
        found += [(rel, what, "in file name") for what, pat in pats.items() if pat.search(rel.encode("utf-8"))]
    return found


def self_test():
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        i = PUBLIC_ID.encode()
        (d / "ok.txt").write_bytes(b"root@192.0.2.10 info@arducam.com 5.10.175 /home/root/rzcam Copyright (C) 2026 %s https://github.com/%s/x" % (i, i))
        assert scan(d, ["secretname", PUBLIC_ID, PUBLIC_ID[:-2]]) == []
        bad = {
            "ip": b"ssh 192.168" + b".7.8", "mac": b"02:11:22:33:44" + b":55", "mail": b"me@example" + b".org",
            "path": b"C:\\Users" + b"\\me", "word": b"SecretName", "photo.jpg": b"\xff\xd8\xff\xe1Exif\0secretname\0",
            "utf16.bin": "secretname".encode("utf-16"),
            "id_mail": i + b"@example" + b".org", "id_mail2": b"x." + i + b"@example" + b".org", "id_path": b"C:\\Users" + b"\\" + i,
            "id_wsl": b"/mnt/c/Users" + b"/" + i, "id_home": b"/home" + b"/" + i + b"/x", "id_folder": i + b"_home", "id_pc": b"pc-" + i, "id_part": i[:-2] + b" pc",
        }
        for name, data in bad.items():
            (d / name).write_bytes(data)
        hits = {f[0] for f in scan(d, ["secretname", PUBLIC_ID, PUBLIC_ID[:-2]])}
        assert hits == set(bad), (hits, set(bad))
    print("CHECK_RELEASE_SELF_TEST=PASS")


def main():
    if sys.argv[1:] == ["--self-test"]:
        return self_test()
    words = set(sys.argv[1:]) | {os.environ.get(k, "") for k in ("USERNAME", "USER", "COMPUTERNAME", "HOSTNAME")}
    for key in ("user.name", "user.email"):
        words.add(subprocess.run(["git", "config", key], capture_output=True, text=True, encoding="utf-8").stdout.strip())
    words = {w for w in words if len(w) > 3 and w.lower() not in ("root", "user", "admin")}
    found = scan(ROOT, sorted(words))
    for f in found:
        print("FOUND %s: %s %s" % f)
    print("CHECK_RELEASE=%s files=%d" % ("FAIL" if found else "PASS", sum(p.is_file() for p in ROOT.rglob("*"))))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

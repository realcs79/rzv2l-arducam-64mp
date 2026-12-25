#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Write synthetic .ko files and a calib-3 report for the offline tests.

They carry only the ELF parts the tools read (.modinfo, build-id note, symbol table) and no code.
They cannot be loaded and must never be copied to a board.
"""
import hashlib
import json
import struct
from pathlib import Path

VERMAGIC = "5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64"
NEAREST = "__v4l2_find_nearest_size"
UND = ["__stack_chk_fail", NEAREST] + ["test_symbol_%02d" % i for i in range(59)]
TILES_BUILD_ID = "b9a9a0d2789404dc2ff1b1b795c3d4f254d7b1dc"


def ko_bytes(name, build_id, und, parms=()):
    modinfo = ["license=GPL v2", "name=" + name, "depends=", "vermagic=" + VERMAGIC] + ["parm=" + p for p in parms]
    strtab, symtab = b"\0", bytes(24)
    for sym, shndx in [("init_module", 1)] + [(s, 0) for s in und]:
        symtab += struct.pack("<IBBHQQ", len(strtab), 0x10, 0, shndx, 0, 0)
        strtab += sym.encode() + b"\0"
    sections = [  # name, type, link, info, entsize, data
        (".modinfo", 1, 0, 0, 0, b"".join(s.encode() + b"\0" for s in modinfo)),
        (".note.gnu.build-id", 7, 0, 0, 0, struct.pack("<III", 4, 20, 3) + b"GNU\0" + bytes.fromhex(build_id)),
        (".symtab", 2, 4, 1, 24, symtab),
        (".strtab", 3, 0, 0, 0, strtab),
    ]
    names = b"\0" + b"".join(s[0].encode() + b"\0" for s in sections) + b".shstrtab\0"
    sections.append((".shstrtab", 3, 0, 0, 0, names))
    body, headers = b"", bytes(64)
    for sec, typ, link, info, entsize, data in sections:
        body += bytes(-len(body) % 8)
        headers += struct.pack("<IIQQQQIIQQ", names.index(sec.encode() + b"\0"), typ, 0, 0, 64 + len(body), len(data), link, info, 8, entsize)
        body += data
    body += bytes(-len(body) % 8)
    ehdr = b"\x7fELF\x02\x01\x01" + bytes(9) + struct.pack("<HHIQQQIHHHHHH", 1, 183, 1, 0, 0, 64 + len(body), 0, 64, 0, 0, 64, len(sections) + 1, len(sections))
    return ehdr + body + headers


def make_tree(retrieved):
    """Create build-L0, build-L1144, build-tiles, build-vcm and tiles-calib3 under `retrieved`."""
    for leaf, name, build_id, und, parms in (
        ("build-L0", "arducam_64mp", "ab7682f11979d73c35bd8c10dd428ebaee338c03", UND, ()),
        ("build-L1144", "arducam_64mp", "699ebf2b0908799b1799b4aa6839e8704fe661a1", UND, ()),
        ("build-tiles", "arducam_64mp", TILES_BUILD_ID, [s for s in UND if s != NEAREST], ("fullres_tiles_mode:test", "fullres_tiles_mode:uint")),
        ("build-vcm", "dw9807-vcm", "11" * 20, UND[:1], ()),
    ):
        mod = Path(retrieved) / leaf / "mod"
        mod.mkdir(parents=True)
        data = ko_bytes(name, build_id, und, parms)
        (mod / (name + ".ko")).write_bytes(data)
        (mod.parent / "build.rc").write_text("0\n")
        (mod.parent / "SHA256SUMS").write_bytes(("%s  mod/%s.ko\n" % (hashlib.sha256(data).hexdigest(), name)).encode())
    calib = Path(retrieved) / "tiles-calib3/fullres-tiles.TEST"
    calib.mkdir(parents=True)
    (calib / "registration-report.json").write_text(json.dumps({"overall_verdict": "PASS_ALL_SEAMS_EXACT_1TO1", "module_build_id": TILES_BUILD_ID}))

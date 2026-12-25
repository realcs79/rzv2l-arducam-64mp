#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Pure-Python ELF64-LE KO ABI & undefined-symbol verifier (no WSL/readelf needed).

Compares a newly built multi-ROI tiles KO against the reviewed L0 reference KO:
  - ELF64-LE AArch64 relocatable module check
  - .modinfo vermagic, license, name, depends, fullres_tiles_mode marker
  - .note.gnu.build-id extraction (must be present on new KO)
  - Strict UND symbol check against L0 reference (61 symbols): zero added
    external symbols allowed; for multi-ROI tiles KO, only the single unused
    symbol __v4l2_find_nearest_size may be removed (any other removal fails)
"""
import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path

EXPECTED_VERMAGIC = "5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64"
EXPECTED_REF_UND_COUNT = 61
ALLOWED_TILES_REMOVED_UND = frozenset({"__v4l2_find_nearest_size"})


def parse_elf64_le_ko(ko_path):
    p = Path(ko_path)
    if not p.is_file():
        raise ValueError("KO file missing: %s" % p)
    data = p.read_bytes()
    if len(data) < 64 or data[:6] != b"\x7fELF\x02\x01":
        raise ValueError("not an ELF64-LE binary: %s" % p)
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    if e_type != 1 or e_machine != 183:  # ET_REL, EM_AARCH64
        raise ValueError("expected AArch64 ET_REL (type=1, machine=183), got (%d, %d)" % (e_type, e_machine))
    e_shoff = struct.unpack_from("<Q", data, 40)[0]
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 58)
    if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
        raise ValueError("invalid section header table in %s" % p)

    sections = []
    for i in range(e_shnum):
        ent = e_shoff + i * e_shentsize
        sh_name, sh_type, sh_flags, sh_addr, sh_off, sh_sz, sh_link, sh_info, sh_align, sh_entsize = (
            struct.unpack_from("<IIQQQQIIQQ", data, ent)
        )
        sections.append({
            "index": i, "name_off": sh_name, "type": sh_type,
            "off": sh_off, "size": sh_sz, "link": sh_link, "entsize": sh_entsize,
        })

    shstr_sec = sections[e_shstrndx]
    shstr = data[shstr_sec["off"]:shstr_sec["off"] + shstr_sec["size"]]
    for sec in sections:
        end = shstr.find(b"\x00", sec["name_off"])
        sec["name"] = shstr[sec["name_off"]:end].decode("ascii", "replace")

    und_syms = set()
    build_id_hex = None
    modinfo = {}
    parms = []

    for sec in sections:
        if sec["type"] == 2:  # SHT_SYMTAB
            strtab_sec = sections[sec["link"]]
            strtab = data[strtab_sec["off"]:strtab_sec["off"] + strtab_sec["size"]]
            entsize = sec["entsize"] or 24
            count = sec["size"] // entsize
            for idx in range(count):
                off = sec["off"] + idx * entsize
                st_name, st_info, st_other, st_shndx, st_val, st_sz = struct.unpack_from("<IBBHQQ", data, off)
                if st_shndx == 0 and st_name != 0:
                    end = strtab.find(b"\x00", st_name)
                    sym = strtab[st_name:end].decode("ascii", "replace")
                    if sym:
                        und_syms.add(sym)
        elif sec["name"] == ".note.gnu.build-id" and sec["type"] == 7:
            blob = data[sec["off"]:sec["off"] + sec["size"]]
            if len(blob) >= 16:
                namesz, descsz, ntype = struct.unpack_from("<III", blob, 0)
                if ntype == 3 and blob[12:12 + namesz] == b"GNU\x00":
                    desc_off = 12 + ((namesz + 3) & ~3)
                    build_id_hex = blob[desc_off:desc_off + descsz].hex()
        elif sec["name"] == ".modinfo":
            blob = data[sec["off"]:sec["off"] + sec["size"]]
            for entry in blob.split(b"\x00"):
                if not entry:
                    continue
                text = entry.decode("utf-8", "replace")
                if "=" in text:
                    k, v = text.split("=", 1)
                    if k == "parm":
                        parms.append(v)
                    else:
                        modinfo[k] = v

    return {
        "path": str(p),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "build_id": build_id_hex,
        "modinfo": modinfo,
        "parms": parms,
        "und_symbols": sorted(und_syms),
        "und_count": len(und_syms),
    }


def check_abi(new_ko, ref_ko, require_tiles_marker=True):
    new_info = parse_elf64_le_ko(new_ko)
    ref_info = parse_elf64_le_ko(ref_ko)

    errors = []
    if not new_info["build_id"]:
        errors.append("new KO missing .note.gnu.build-id")
    if new_info["modinfo"].get("vermagic") != EXPECTED_VERMAGIC:
        errors.append("vermagic mismatch: %r" % new_info["modinfo"].get("vermagic"))
    if new_info["modinfo"].get("license") != "GPL v2":
        errors.append("license mismatch: %r" % new_info["modinfo"].get("license"))
    if new_info["modinfo"].get("name") != "arducam_64mp":
        errors.append("module name mismatch: %r" % new_info["modinfo"].get("name"))
    if new_info["modinfo"].get("depends", "") != "":
        errors.append("unexpected depends: %r" % new_info["modinfo"].get("depends"))
    if require_tiles_marker:
        if not any(p.startswith("fullres_tiles_mode:") for p in new_info["parms"]):
            errors.append("new KO missing fullres_tiles_mode parm")

    if ref_info["und_count"] != EXPECTED_REF_UND_COUNT:
        errors.append("ref KO UND count %d != expected %d" % (ref_info["und_count"], EXPECTED_REF_UND_COUNT))

    new_set = set(new_info["und_symbols"])
    ref_set = set(ref_info["und_symbols"])
    allowed_removed = ALLOWED_TILES_REMOVED_UND if require_tiles_marker else frozenset()
    if allowed_removed and not allowed_removed.issubset(ref_set):
        errors.append("ref KO missing expected baseline UND symbols: %s" % sorted(allowed_removed - ref_set))

    added = sorted(new_set - ref_set)
    removed = sorted(ref_set - new_set)
    allowed_removed_found = sorted(set(removed) & allowed_removed)
    unexpected_removed = sorted(set(removed) - allowed_removed)

    if added:
        errors.append("added UND symbols: %s" % added)
    if unexpected_removed:
        errors.append("unexpected removed UND symbols: %s" % unexpected_removed)

    expected_new_count = EXPECTED_REF_UND_COUNT - len(allowed_removed_found)
    if new_info["und_count"] != expected_new_count:
        errors.append("new KO UND count %d != expected %d" % (new_info["und_count"], expected_new_count))

    result = {
        "pass": len(errors) == 0,
        "errors": errors,
        "new_ko": {
            "path": new_info["path"],
            "sha256": new_info["sha256"],
            "build_id": new_info["build_id"],
            "vermagic": new_info["modinfo"].get("vermagic"),
            "srcversion": new_info["modinfo"].get("srcversion"),
            "parms": new_info["parms"],
            "und_count": new_info["und_count"],
        },
        "ref_ko": {
            "path": ref_info["path"],
            "sha256": ref_info["sha256"],
            "build_id": ref_info["build_id"],
            "und_count": ref_info["und_count"],
        },
        "und_added": added,
        "und_removed": removed,
        "und_allowed_removed": allowed_removed_found,
        "und_unexpected_removed": unexpected_removed,
    }
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("new_ko", help="Path to newly built trial-tiles arducam_64mp.ko")
    ap.add_argument("ref_ko", help="Path to reviewed L0 reference arducam_64mp.ko")
    ap.add_argument("--no-tiles-marker", action="store_true", help="Skip fullres_tiles_mode parm check (for L0 vs L1144 self-test)")
    args = ap.parse_args(argv)
    try:
        res = check_abi(args.new_ko, args.ref_ko, require_tiles_marker=not args.no_tiles_marker)
    except (ValueError, OSError, struct.error) as e:
        print("ABI_SYMBOLS=FAIL:%s" % e, file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2))
    if res["pass"]:
        print("ABI_SYMBOLS=PASS count=%d build_id=%s sha256=%s" % (
            res["new_ko"]["und_count"], res["new_ko"]["build_id"], res["new_ko"]["sha256"]
        ))
        return 0
    print("ABI_SYMBOLS=FAIL:%s" % "; ".join(res["errors"]), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

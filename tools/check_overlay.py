#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Check compiled device-tree overlays before they are copied to /boot. Reads files only.

The kernel applies nothing but fragments, so every node must be inside one. Without --same this is a check of the structure only: a
wrong value, a disabled regulator or a reference that is missing from the fixup tables is not found.
Usage: python3 tools/check_overlay.py A.dtbo [B.dtbo ...]     every file must be a complete overlay
       python3 tools/check_overlay.py --same A.dtbo B.dtbo    both complete, and with the same meaning
--same ignores phandle numbers, the order of nodes, properties and fragments, and the layout of the file. It compares the
targets, every property, __symbols__, __fixups__ and __local_fixups__.
"""
import re
import struct
import sys
from pathlib import Path

TABLES = ("__symbols__", "__fixups__", "__local_fixups__")


class Bad(Exception):
    pass


def need(ok, why):
    if not ok:
        raise Bad(why)


def parse(data):
    """Root node as (properties, children); both are dicts."""
    need(len(data) >= 40, "not a device-tree blob")
    magic, total, off, names, _, version, _, _, names_size, size = struct.unpack(">10I", data[:40])
    need(magic == 0xD00DFEED and version >= 17 and total <= len(data) and off + size <= total and names + names_size <= total, "not a complete device-tree blob")
    names, p, stack, root = data[names:names + names_size], off, [], None
    while True:
        token, p = struct.unpack(">I", data[p:p + 4])[0], p + 4
        if token == 1:
            end = data.index(b"\0", p)
            name, node, p = data[p:end].decode("ascii"), ({}, {}), (end + 4) & ~3
            need(stack or root is None, "two root nodes")
            if stack:
                need(name not in stack[-1][1], "node twice: " + name)
                stack[-1][1][name] = node
            else:
                root = node
            stack.append(node)
        elif token == 2:
            stack.pop()
        elif token == 3:
            size, name = struct.unpack(">II", data[p:p + 8])
            name = names[name:names.index(b"\0", name)].decode("ascii")
            need(name not in stack[-1][0] and p + 8 + size <= total, "bad property: " + name)
            stack[-1][0][name], p = data[p + 8:p + 8 + size], (p + 11 + size) & ~3
        elif token == 9:
            need(root is not None and not stack, "unclosed node")
            return root
        else:
            need(token == 4, "bad token")


def walk(node, path=""):
    yield path, node
    for name, child in node[1].items():
        yield from walk(child, path + "/" + name)


def cell(data, at):
    need(at % 4 == 0 and at + 4 <= len(data), "reference outside of its property")
    return struct.unpack(">I", data[at:at + 4])[0]


def meaning(data):
    """{path: value} without phandle numbers and fragment numbers. Raises Bad when the overlay is not complete."""
    root = parse(data)
    props, nodes = root
    loose = [n for n in nodes if n not in TABLES and not re.fullmatch(r"fragment@[0-9a-f]+", n)]
    need(not props and not loose, "outside of a fragment, the kernel would ignore it: " + ", ".join(list(props) + loose))
    all_nodes = dict(walk(root))
    fragments = {n: f for n, f in nodes.items() if n not in TABLES}
    need(fragments, "no fragment")

    refs = {}  # (node path, property) -> {offset: what it points to}
    for label, places in nodes.get("__fixups__", ({}, {}))[0].items():
        need(places.endswith(b"\0"), "bad __fixups__: " + label)
        for place in places[:-1].decode("ascii").split("\0"):
            path, prop, at = place.rsplit(":", 2)
            need(path in all_nodes and cell(all_nodes[path][0].get(prop, b""), int(at)) == 0xFFFFFFFF, "bad __fixups__: " + place)
            need(int(at) not in refs.setdefault((path, prop), {}), "two references at " + place)
            refs[path, prop][int(at)] = "&" + label
    handles = {}
    for path, (p, _) in all_nodes.items():
        if "phandle" in p:
            need(cell(p["phandle"], 0) not in handles, "phandle twice: " + path)
            handles[cell(p["phandle"], 0)] = path
    for path, (p, _) in walk(nodes.get("__local_fixups__", ({}, {}))):
        for prop, places in p.items():
            for i in range(0, len(places), 4):
                at = cell(places, i)
                number = cell(all_nodes.get(path, ({},))[0].get(prop, b""), at)
                need(number in handles, "reference to nothing: %s:%s" % (path, prop))
                need(at not in refs.setdefault((path, prop), {}), "two references at %s:%s" % (path, prop))
                refs[path, prop][at] = handles[number]

    place = {}  # fragment -> its target
    for name, (p, children) in fragments.items():
        path = "/" + name
        need(set(children) == {"__overlay__"} and len(p) == 1, "not a target and an __overlay__: " + path)
        if "target-path" in p:
            place[path] = p["target-path"].rstrip(b"\0").decode("ascii")
        else:
            need("target" in p and len(p["target"]) == 4 and (path, "target") in refs, "no target: " + path)
            place[path] = refs[path, "target"][0]
        need(place[path][:1] in "&/" and list(place.values()).count(place[path]) == 1, "target twice or not found: " + place[path])

    def final(path):
        if path.startswith("&"):
            return path
        _, fragment, *rest = path.split("/")
        need("/" + fragment in place, "not in a fragment: " + path)
        return " ".join([place["/" + fragment]] + ["/".join(rest)])

    out = {}
    for path, (p, _) in all_nodes.items():
        if not path or path.split("/")[1] in TABLES:
            continue
        out[final(path)] = "node"
        for prop, value in p.items():
            if prop == "phandle" or path in place:
                continue
            parts, last = [], 0
            for at, to in sorted(refs.get((path, prop), {}).items()):
                parts, last = parts + [value[last:at].hex(), "<%s>" % final(to)], at + 4
            out["%s:%s" % (final(path), prop)] = " ".join(parts + [value[last:].hex()])
    for label, value in nodes.get("__symbols__", ({}, {}))[0].items():
        path = value.rstrip(b"\0").decode("ascii")
        need(path in all_nodes, "label of nothing: " + label)
        out["label " + label] = final(path)
    return out


def main(args):
    same = args[:1] == ["--same"]
    files = args[1:] if same else args
    if not files or (same and len(files) != 2):
        print(__doc__, file=sys.stderr)
        return 2
    found, bad = [], False
    for f in files:
        try:
            found.append(meaning(Path(f).read_bytes()))
            print("OVERLAY_CHECK=PASS %s" % f)
        except (Bad, OSError, ValueError, IndexError, struct.error) as e:
            print("OVERLAY_CHECK=FAIL %s: %s" % (f, e))
            bad = True
    if same and not bad:
        a, b = found
        for key in sorted(set(a) | set(b)):
            if a.get(key) != b.get(key):
                print("different: %s\n  %s\n  %s" % (key, a.get(key, "(absent)"), b.get(key, "(absent)")))
                bad = True
        print("OVERLAY_COMPARE=" + ("DIFFERENT" if bad else "SAME"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

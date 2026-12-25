#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Test of check_overlay.py with real dtc output. Needs no dtc and contacts no board.

COMPILED holds both overlays of this folder, compiled by scripts/dtc/dtc 1.6.0-gcbca977e of the board's kernel source (dtc 1.7.2
gives the same bytes). After a change of a .dts file, compile it again and replace its entry.
"--fake-dtc IN.dts OUT.dtbo" is the dtc of the fake board in test_readme_steps.py.
"""
import base64
import copy
import struct
import subprocess
import sys
import tempfile
import zlib
from hashlib import sha256
from pathlib import Path

import check_overlay

ROOT = Path(__file__).resolve().parent.parent
CONFIRMED = "dt-oneshot/overlay/arducam64mp-rzboard-gpio-confirmed.dts"
AF = "af/overlay/arducam64mp-rzboard-gpio-af.dts"
COMPILED = {  # source: (its SHA-256, zlib and base85 of the .dtbo)
    CONFIRMED: (
        "25839b975c79a481ed79ec231608d517ba3dd998751b673218f6f096113c5830",
        "c-p;I&2H2%5T0yXR8T7c5<-Gw1ww*!yIZKx9#D%~Atc}e>V<>lCho4ajvZoWwabM&55X&xH{iw@@c=vk5?78CJ8?En_Lm-rWX1N(H#43Yf62Ga"
        "KfeI3+yj8e0PCOi+sv=&aTT)18|wWbOg>)mK22~pB3$k7Wa||@8fMb8a)iWyBn*!b%GNju(*Q^Q0CVgoq?<CVL^8%2zZ>Ii|CA0%SjaZ@xM}go"
        ";B5>>wxP$}bN!UDXZz;4Z|7@zJQ007a^$Oe9NCx~mH0y1^}{rZMi+=pV;vv!{H{#;4cW#0hHOc{tInAll{&U6x-"
        "V@`>vf!Ff6`X_!nV9vBuZA}eq;NtSO>1I(|<-"
        "L3K`*HEGSpC97t!quEz&!yW#ZBM@Rn2Y~0>%xHise@f_K6G^UI)C%a4MWbT=Zn(sY~;{6tO`(eY%9vE5e+$Jx#7WBs#8&je4br`UIP3OClE3^J"
        "#=f(P`eY?52RMhG})n={c-<wq%gybkX5loi3H}v(pS(01RsZVnOhZ(*(Ux=OL7mf3-FUC#q!?woVDRJ!zF1ts~{Dw5E317+i-"
        "g{JHcc=NR_t>7sJY5o#d9L}jIoCXv#x~_+yRZK(=bdg$MQ5ix&kb$kZE2&`Q8?)mRj7=0kdv=jI-zsMX*!xIJ-TEbIsp?wUykuM2YM5;Y9=Q6b"
        "K)E7aHGq8v+mPbji2Z7(yZ@wy$1>ofEoutjRRoGJ3lYRVqDH^;Kx|?AP|v$(-TIZ{4{bL5il(Qgkvr8aiHjc_&wU~fmB$f65<}_p+@D#U<-"
        "#~LZtKq!kC0DN#7GY*LEQ*o6j&O5<;x7o#xwI@IY`yc`CGFMtR>qO~|{H@PHD7kAx!r_{4b&6j&XqgyVx(2fj?>n2q50@cFZHe)yu8>+H9XiN*"
        "cBKsg1tUw*q4NZLk}BP#;8fRzOjse+jDKqU-<B+ZaO+rf?wv5&}5A+1Uh41WQ&BMTk"),
    AF: (
        "84666b3fdff9848ef2b8aa58871c5d9f822d22dcfe2e827bdad8acc43c33a62a",
        "c-p;IPjAyO6nDA}nCK*sn2_K&2~A>I*A0zPB(zCI2=V8Hc0#f|$8DoJc8HyB-"
        "35sQLU7>|z(?3efHNof0DJ%r9JvB^>NHNWHf0AQS+V`z@4e^uUVhHkrQbgRxCj9NI{++xR_|3cE~{|~B#-"
        "k^?Y{x#$4TFv2z3L(<nBhYo>QZyCk-QqkPk>i(GbF9jUq3`C~yaeAvYr3m?FueF;@GnkGI{9e?+`gwxq^YgNGV#V$ia>8aMu^CyPDV*UwEeUr^"
        "&7@1vn5pI76)iMf`G&-"
        "1&k7YD)c46!M!<zt%Pxw2o6p53oUXY@O7ow=5)V>74w#N@PC$J6YWZEc>}mJ{+wihSJ9Oy8wzZ0lP6r)4~q5$1*5XR?q3VXZHy@zU6?S$*@?l7"
        "G+}*Vk*djgvw=I<Mync`fH;Yv!CxJ+pUsXQz1^n$mCI3c_7%o#~418IQB>A?Ivur0foGP|Q)iqE|jyIZ4mBQ0Q5hcyA)RC+kMGrey`2+V8arzh"
        "6vVQk`!{nDz@g-wUz*F!OZ%%e>9naf~hdEa%hy`A_|FuHfI9)GrW<VQ|2y$ofH1s#9-dgxj!srcuGGiUXbHN^F_)G;XyTSK_R7g}a;KHgmY-"
        "+ir}$+D1O%8tW?TqYS&1!&daYy1$&~ldu!|bz5Ql88J!Jg_upf6fei2Dc9KU@xRrp)eU{#+Q`nctZcl>Y&2UEMO`9Om9friE7y~B-dSfnO-"
        "C`m^M1xWv@qqkFUEM21GR~0J`?5pp!82*alOsulfK21!hJK1XG^{+`X}W)P{DC2|9}GjfCB%30{?&+`DWS~)3G?Jp&KIE1DFTu?H^DAvR?&;0s"
        "?eP0m6_Hxd=;tK-`|+?ExW?j0FgLh<OS%G6q(V=S4&a7ZXYaSP}j)F>_@XBxQFgVnhHBNo1y@ZN?eqO!_S5$}sg=-|a-"
        "?MNAm>iN*(95_f#!{dU_GaTwC!2tPKXq84C(@9ADD-"
        "fusAkj>kV(>WzfxE+p_H&vr1)DhZ0VQ@rB_WzOD!ouH#K1=%m*ky+Lp0qdeQXWeX`V7m60vyGODd2D74HbSLk|PO~Dv1#I3v4Jtc>"),
}
# AF as it was published first: "/ { ... }" instead of "&{/} { ... }", so the regulators are outside of the fragments
BROKEN = (
        "c-p;I&u-H&7<alqY_LfnfrJJUhg~=<%UYqa^};4q0wjbujT4GI$L*pzc8HyB-"
        "2pB<0X)JUfg=((?(hIS00$&4Tmd_^8`o{xY6mQRitX?J=g&Xq>-"
        "wLc09^e90N4Xy^}hTnx*_R0D2Dd|fR$fhe0b&yvnWR}@q3U$Kf|4zK*6$tw_xlHxBYf}h9kpUmvl|*he}`DRJ=7w8-"
        "L{}V=4C4xToh!k{YZF`xbvu(!QjcrZT=L?)XujB>hXoCUq?z)BG-"
        "s`;Exu{YGR?zl+9iJA<7BQ*p2}B6Fx~>4hQd;f%n37*^S>joGSS+Lo8HOz_copXmNE>zB5y6E`wEOrw;=R5-"
        "cY=dvP+Yuh!eU*1^!_iE$LcFneN;l!irxop*;HnAp+xoa{t=je2Qul_L9N51<YNe_^f(@iyr810-gMz;pSeh(#Xjn-"
        "!L$VaOtCdVbGSHr@49ooGJG;d4s9GlAT#tgrobzO|imor4Vj?6bFw(ojw)<5*utbc1;b}m;;|NN(ZS$6z;Rs9l%yq_F1!pnZRt;B<B;MC{ttp="
        "09%kb|8lR-xDw<SLa$_pG=eHj#YG8o*pV6;$5*O$7FO5MhY?u>qw?}zuIO1GlVcBRg%IdzJtotSl<C64B)E^}d5z7rm;sB^QE#;jRl%`GY0D`V"
        "Jc3Yc}U&=RH0xmD9DnYUIhlVl{Cdhh1Uw}}WtT|U&;xynsQMl&AAYZr@bEVi+>>aJWk@4+-"
        "29P>4!PYfo385m^n0XX;o9DD!{K7cv#U|NobRuM~5DB@#+t!JCU1OwGY08=PgK13q!VgDrVoB%GM$T>()AdRHfpb5YxjG_#4?juYH2b(-"
        "T$9gX9g5s!s0x9Mof&%L4V4E_E7!@(inKVpd+V$HRew|~AVyyHNCa^!u@~GAFd7h@EKhPhVkx_GSbol(xu#Z|#AD8piGczZca=*=x^d`@x9;yi"
        "KAEI!8H}=1Z-a<TXgfTT|5A352)!SunjB;5nKpImdG6GPR7p6emKsz%0ZivrBC`EAw!9Qjs5r+")


def unpack(text):
    return zlib.decompress(base64.b85decode(text))


def compiled(source):
    digest, text = COMPILED[source]
    assert sha256((ROOT / source).read_bytes().replace(b"\r\n", b"\n")).hexdigest() == digest, source + " changed: compile it again and update COMPILED"
    return unpack(text)


def build(root):
    """A blob from the tree of check_overlay.parse()."""
    names, body = {}, b""

    def pad(b):
        return b + bytes(-len(b) % 4)

    def add(name, node):
        nonlocal body
        body += struct.pack(">I", 1) + pad(name.encode() + b"\0")
        for prop, value in node[0].items():
            at = names.setdefault(prop, sum(len(n) + 1 for n in names))
            body += struct.pack(">3I", 3, len(value), at) + pad(value)
        for child in node[1].items():
            add(*child)
        body += struct.pack(">I", 2)

    add("", root)
    body += struct.pack(">I", 9)
    text = b"".join(n.encode() + b"\0" for n in names)
    return struct.pack(">10I", 0xD00DFEED, 56 + len(body) + len(text), 56, 56 + len(body), 40, 17, 16, 0, len(text), len(body)) + bytes(16) + body + text


def main():
    af, confirmed = compiled(AF), compiled(CONFIRMED)
    tree = check_overlay.parse(af)
    assert sorted(check_overlay.TABLES) == sorted(n for n in tree[1] if n.startswith("__"))
    cases = [("unchanged", af, True), ("rebuilt", build(tree), True), ("published first", unpack(BROKEN), False), ("without focus", confirmed, False),
             ("cut off", af[:-100], False), ("empty", b"", False)]

    def case(name, same, edit):
        t = copy.deepcopy(tree)
        edit(t, lambda path: check_node(t, path))
        cases.append((name, build(t), same))

    def check_node(t, path):
        for part in path.split("/"):
            t = t[1][part]
        return t

    def swap_numbers(t, at):  # another numbering of phandle 2 and 3
        for path, prop in (("fragment@0/__overlay__/arducam-vana-regulator", "phandle"), ("fragment@0/__overlay__/arducam-vdig-dummy", "phandle"), ("fragment@3/__overlay__/dw9817_arducam64mp@c", "VDD-supply"),
                           ("fragment@3/__overlay__/arducam_64mp@1a", "VANA-supply"), ("fragment@3/__overlay__/arducam_64mp@1a", "VDIG-supply")):
            p = at(path)[0]
            p[prop] = {2: struct.pack(">I", 3), 3: struct.pack(">I", 2)}[struct.unpack(">I", p[prop])[0]]

    def other_order(t, at):
        for _, (props, nodes) in list(check_overlay.walk(t)):
            for d in (props, nodes):
                items = list(d.items())[::-1]
                d.clear()
                d.update(items)

    def exchange_fragments(t, at):  # cru and csi2 fragments in the other order
        for table in t[1]["__symbols__"][0], t[1]["__fixups__"][0]:
            for k, v in table.items():
                table[k] = v.replace(b"fragment@1", b"fragment@X").replace(b"fragment@2", b"fragment@1").replace(b"fragment@X", b"fragment@2")
        for nodes in t[1], t[1]["__local_fixups__"][1]:
            a, b = nodes.pop("fragment@1", None), nodes.pop("fragment@2", None)
            nodes.update({n: f for n, f in (("fragment@1", b), ("fragment@2", a)) if f})

    sensor = "fragment@3/__overlay__/arducam_64mp@1a"
    vana = "fragment@0/__overlay__/arducam-vana-regulator"
    case("phandle numbers", True, swap_numbers)
    case("order", True, other_order)
    case("fragment numbers", True, exchange_fragments)
    case("other pin", False, lambda t, at: at(vana)[0].update(gpio=at(vana)[0]["gpio"][:4] + struct.pack(">II", 0x11, 0)))
    case("property gone", False, lambda t, at: at(vana)[0].pop("enable-active-high"))
    case("property added", False, lambda t, at: at(vana)[0].update({"regulator-always-on": b""}))
    case("node gone", False, lambda t, at: at(sensor)[1].pop("port"))
    case("node added", False, lambda t, at: at(sensor)[1].update(x=({}, {})))
    case("other supply", False, lambda t, at: at(sensor)[0].update({"VDIG-supply": at(sensor)[0]["VDDL-supply"]}))
    case("dangling supply", False, lambda t, at: at(sensor)[0].update({"VDIG-supply": struct.pack(">I", 99)}))
    case("local fixup gone", False, lambda t, at: at("__local_fixups__/" + sensor)[0].pop("VANA-supply"))
    case("fixup gone", False, lambda t, at: at("__fixups__")[0].pop("clk_ext_camera"))
    case("target gone", False, lambda t, at: at("__fixups__")[0].pop("cru"))
    case("other target", False, lambda t, at: at("__fixups__")[0].update(i2c1=at("__fixups__")[0].pop("i2c0")))
    case("other target path", False, lambda t, at: at("fragment@0")[0].update({"target-path": b"/soc\0"}))
    case("symbol gone", False, lambda t, at: at("__symbols__")[0].pop("cam1_reg"))
    case("symbol moved", False, lambda t, at: at("__symbols__")[0].update(cam1_reg=at("__symbols__")[0]["arducam_vdig_dummy"]))
    case("node outside", False, lambda t, at: t[1].update({"extra": ({}, {})}))
    case("property outside", False, lambda t, at: t[0].update(compatible=b"x\0"))
    with tempfile.TemporaryDirectory() as td:
        ref, other = Path(td) / "ref.dtbo", Path(td) / "other.dtbo"
        ref.write_bytes(af)
        for name, blob, same in cases:
            other.write_bytes(blob)
            assert (check_overlay.main(["--same", str(ref), str(other)]) == 0) == same, name
        for blob, rc in ((af, 0), (confirmed, 0), (unpack(BROKEN), 1)):  # the check in README step 1
            other.write_bytes(blob)
            assert subprocess.run([sys.executable, str(ROOT / "tools/check_overlay.py"), str(ref), str(other)], stdout=subprocess.DEVNULL).returncode == rc
    print("CHECK_OVERLAY_TESTS=PASS (%d cases)" % len(cases))
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fake-dtc"]:
        source = next(s for s in COMPILED if Path(s).name == Path(sys.argv[2]).name)
        assert sha256(Path(sys.argv[2]).read_bytes().replace(b"\r\n", b"\n")).hexdigest() == COMPILED[source][0], "changed source"
        Path(sys.argv[3]).write_bytes(compiled(source))
        sys.exit(0)
    sys.exit(main())

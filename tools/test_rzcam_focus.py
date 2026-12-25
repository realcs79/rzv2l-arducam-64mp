#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Offline focus tests for rzcam-still (Windows PC with WSL; no board).

Runs the real rzcam-still, rzcam-common.sh, capture_tiles.py and af-rzcam code in WSL against a fake
/sys, device tree, media-ctl, v4l2-ctl and insmod. Only the focus search itself and the JPG encoder are stubbed.
Usage: python tools/test_rzcam_focus.py [case ...]
"""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TILES_KO = ROOT / "retrieved/build-tiles/mod/arducam_64mp.ko"
BASE_KO = ROOT / "retrieved/build-L0/mod/arducam_64mp.ko"  # stands in for the baseline KO (hash passed via env)
VCM_KO = ROOT / "retrieved/build-vcm/mod/dw9807-vcm.ko"

FAKE_TOOL = r'''
import array, glob, json, os, re, signal, struct, sys, time
F = "@F@"; tool = os.path.basename(sys.argv[0]); a = sys.argv[1:]; line = " ".join(a)
SP = F + "/state.json"
st = json.load(open(SP))
def save(): json.dump(st, open(SP, "w"))
def log(t): open(F + "/calls.log", "a").write(t + "\n")
def lens_open():
    for p in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            if os.readlink(p) == F + "/dev/v4l-subdev2": return 1
        except OSError: pass
    return 0
if tool == "insmod":
    log("insmod " + os.path.basename(a[0]))
    sys.path.insert(0, F + "/tiles"); import capture_tiles as c
    name = "dw9807_vcm" if "dw9807" in a[0] else "arducam_64mp"
    m = F + "/sys/module/" + name
    os.makedirs(m + "/notes"); open(m + "/notes/.note.gnu.build-id", "wb").write(c.read_elf64_le_build_id_note(a[0])[0])
    os.makedirs(F + "/sys/bus/i2c/devices/" + ("0-000c" if "dw" in name else "0-001a") + "/driver")
    if name == "arducam_64mp":
        if "tiles" in a[0]:
            os.makedirs(m + "/parameters"); open(m + "/parameters/fullres_tiles_mode", "w").write("1\n")
        for n in ("media0", "video0"): open(F + "/dev/" + n, "w").close()
    else: open(F + "/dev/v4l-subdev2", "w").close()
elif tool == "media-ctl":
    log("media-ctl " + line)
    if "-l" in a: st["link"] = "[1]" in line
    m = re.search(r"crop:(\(\d+,\d+\)/\d+x\d+)", line)
    if m: st["crop"] = m.group(1)
    m = re.search(r"SRGGB10_1X10/(\d+)x(\d+)", line)
    if m: st["w"], st["h"] = int(m.group(1)), int(m.group(2))
    save()
    fmt = "[fmt:SRGGB10_1X10/%dx%d field:none]" % (st["w"], st["h"])
    if "-e" in a: print(F + ("/dev/video0" if a[-1] == "CRU output" else "/dev/v4l-subdev1"))
    elif "--get-v4l2" in a: print(fmt)
    elif "-p" in a:
        print("- entity 1: rzg2l_csi2 10830400.csi2 (5 pads, 5 links)\n\tpad0: Sink\n\t\t%s\n\tpad1: Source\n\t\t%s" % (fmt, fmt))
        for i in range(4): print('\t\t-> "CRU output":0 [%s]' % ("ENABLED" if st["link"] and i == 0 else ""))
        print("- entity 2: arducam_64mp 0-001a (1 pad, 1 link)\n             type V4L2 subdev subtype Sensor flags 0\n"
              "             device node name @F@/dev/v4l-subdev1\n\tpad0: Source\n\t\t%s crop:%s" % (fmt, st["crop"]))
        if os.path.isdir(F + "/sys/module/dw9807_vcm"):
            print("- entity 3: dw9807 0-000c (0 pad, 0 link)\n             type V4L2 subdev subtype Lens flags 0\n"
                  "             device node name @F@/dev/v4l-subdev2")
elif tool == "v4l2-ctl":
    c = st["ctrl"]
    opt = {x.split("=", 1)[0]: x.split("=", 1)[1] for x in a if "=" in x}
    if "--stream-to" in opt:
        log("STREAM lens_open=%d focus=%s" % (lens_open(), c.get("focus_absolute")))
        def term(*_):
            log("STREAM_TERMINATED lens_open=%d" % lens_open()); sys.exit(1)
        signal.signal(signal.SIGTERM, term)
        if os.path.exists(F + "/slow"): time.sleep(30)
        n = int(opt["--stream-skip"]) + 1; size = st["w"] * st["h"] * 2; npix = size // 2
        words = (npix + 5) // 6; ramp = sum((100 + 50 * i) << (10 * i) for i in range(6))
        buf = struct.pack("<Q", ramp) * words
        open(opt["--stream-to"], "wb").write(buf + bytes(size - len(buf)))
        t = 1000.0 + st["t"]; st["t"] += 10; save()
        open(F + "/dmesg", "a").write("[ %.6f] arducam_64mp 0-001a: TILES_READBACK_OK left=%s top=%s width=%s height=%s frame=7030 line=46770 bin=00/11/0a\n"
            % ((t,) + tuple(re.findall(r"\d+", st["crop"]))))
        k = int(open(F + "/interrupts").read().split()[1]) + n
        open(F + "/interrupts", "w").write("77: %d GICv3 rzg2l_cru\n" % k)
        print("VIDIOC_REQBUFS returned 0 (Success)\n" + "VIDIOC_QUERYBUF returned 0 (Success)\n" * 8, end="")
        for i in range(n): print("cap dqbuf: 0 seq: %d bytesused: %d ts: %.6f" % (i, size, t + 0.4 + i * 0.365))
        sys.exit(0)
    log("v4l2-ctl " + line)
    if "--set-ctrl" in opt:
        for kv in opt["--set-ctrl"].split(","):
            k, v = kv.split("="); c[k] = int(v)
        save()
    if "--set-fmt-video" in opt: st["fourcc"] = re.search(r"pixelformat=(\w+)", line).group(1); save()
    if "--get-ctrl" in opt:
        hb = {2312: 10840, 1920: 8803, 1280: 6340}.get(st["w"], 46770 - st["w"])
        for k in opt["--get-ctrl"].split(","): print("%s: %d" % (k, {"horizontal_blanking": hb, "pixel_rate": 182400000}.get(k, c.get(k, 0))))
    if "--get-fmt-video" in a:
        print("\tWidth/Height      : %d/%d\n\tPixel Format      : '%s' (x)\n\tField             : None\n\tBytes per Line    : %d\n\tSize Image        : %d"
              % (st["w"], st["h"], st["fourcc"], st["w"] * 2, st["w"] * st["h"] * 2))
elif tool == "dmesg": sys.stdout.write(open(F + "/dmesg").read())
elif tool == "uname": print("5.10.175-cip29-gc197622df5")
elif tool == "python3":  # no numpy/cv2 here: accept the import check and stub the JPG encoder
    if a[:1] == ["-c"] and "import numpy" in a[1]: sys.exit(0)
    if a[1:2] == ["yuyv2img"]: open(a[3], "w").write("jpg"); print("{}"); sys.exit(0)
    if a[1:2] == ["raw-meta"]: open(a[3], "w").write("meta"); log("RAW_META focus=" + a[a.index("--focus") + 1]); print("{}"); sys.exit(0)
    os.execv("/usr/bin/python3", ["python3"] + a)
'''

AF_STUB = r'''
def board_autofocus(**kw):
    open("@F@/calls.log", "a").write("AUTOFOCUS %dx%d exp=%d gain=%d\n" % (kw["width"], kw["height"], kw["exposure"], kw["gain"]))
    ok = not os.path.exists("@F@/af-fail")
    res = {"ok": ok, "best_position": 448, "norm_ratio": 5.0, "raw_ratio": 5.0, "num_evaluations": 15, "reason": "FLAT"}
    write_text_lf(kw["json_out"], json.dumps(res))
    return res


'''


def wslp(p):
    p = Path(p).resolve().as_posix()
    return "/mnt/%s%s" % (p[0].lower(), p[2:])


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def run_case(args, af=True, pre="", post="", rzcam=ROOT / "rzcam", tool="rzcam-still"):
    """Run TOOL ARGS on the fake board. Returns (rc, stdout, stderr, calls, {file: text} of the tile dir)."""
    with tempfile.TemporaryDirectory(prefix="rzfocus-", ignore_cleanup_errors=True) as td:
        w = Path(td)
        F = "/var/tmp/" + w.name
        (w / "tool.py").write_bytes(("#!/usr/bin/python3" + FAKE_TOOL).replace("@F@", F).encode())
        (w / "stub.py").write_bytes(AF_STUB.replace("@F@", F).encode())
        (w / "state.json").write_text(json.dumps({"link": False, "crop": "(0,0)/2312x1736", "w": 1280, "h": 720, "fourcc": "RG10", "ctrl": {}, "t": 0}))
        lens = "printf '\\0\\0\\0\\11' > $S/lens-focus; V=$D/soc/i2c@10058000/dw9817_arducam64mp@c; mkdir $V; printf 'dongwoon,dw9817-vcm\\0' > $V/compatible; printf '\\0\\0\\0\\14' > $V/reg; printf '\\0\\0\\0\\1' > $V/VDD-supply; printf '\\0\\0\\0\\11' > $V/phandle"
        sh = r'''set -eu
F=%(F)s; mkdir -p $F/bin $F/dev $F/sys/module $F/sys/kernel/debug $F/tiles $F/tmp; cd $F
cp %(w)s/state.json .; : > calls.log; echo base > dmesg; echo '77: 5 GICv3 rzg2l_cru' > interrupts
printf 'MemAvailable: 900000 kB\nCmaTotal: 262144 kB\nCmaFree: 250000 kB\n' > meminfo
echo ' gpio-136 (P2_0 |cam1_reg) out lo' > sys/kernel/debug/gpio
for t in insmod media-ctl v4l2-ctl dmesg uname python3; do cp %(w)s/tool.py bin/$t; done; chmod +x bin/*
cp -r %(rz)s rzcam; cp %(root)s/fullres/trial-tiles/capture_tiles.py tiles/; mkdir af ko-tiles
cp %(root)s/af-rzcam/af_*.py af/; cp %(vcm)s af/; cp %(tko)s ko-tiles/; mkdir base; cp %(bko)s base/
python3 - af/af_focus_search.py %(w)s/stub.py <<'PY'
import sys
s = open(sys.argv[1]).read(); stub = open(sys.argv[2]).read()
i = s.index("if __name__ ==")
open(sys.argv[1], "w").write(s[:i] + stub + s[i:])
PY
sed -i "s#/proc/device-tree#$F/dt#g; s#/sys/#$F/sys/#g; s#/proc$F/sys/#/proc/sys/#g; s#/dev/\(media0\|video0\|v4l-subdev\)#$F/dev/\1#g; s#\[ -c #[ -e #g; s#/tmp/rzcam.lock#$F/lock#g; s#/tmp/rzcam-#$F/tmp/rzcam-#g; s#/proc/meminfo#$F/meminfo#g; s#/proc/interrupts#$F/interrupts#g; s#^KERNEL_RELEASE = .*#KERNEL_RELEASE = os.uname().release#; s#^import numpy as np#np = None#" rzcam/* af/*.py tiles/*.py
D=$F/dt; S=$D/soc/i2c@10058000/arducam_64mp@1a; C=$D/soc/csi2@10830400/ports/port@0/endpoint
mkdir -p $S/port/endpoint $C $D/soc/pinctrl@11030000; printf '\0\0\0\7' > $D/soc/pinctrl@11030000/phandle; n=1
for r in arducam-vana-regulator:VANA arducam-vdig-dummy:VDIG arducam-vddl-dummy:VDDL; do
  mkdir $D/${r%%:*}; printf 'regulator-fixed\0' > $D/${r%%:*}/compatible; printf "\\0\\0\\0\\$n" > $D/${r%%:*}/phandle; cp $D/${r%%:*}/phandle $S/${r#*:}-supply; n=$((n+1)); done
printf '\0\0\0\7\0\0\0\20\0\0\0\0' > $D/arducam-vana-regulator/gpio; : > $D/arducam-vana-regulator/enable-active-high
for e in $S/port/endpoint $C; do printf '\0\0\0\1\0\0\0\2' > $e/data-lanes; printf '\0\0\0\0\33\56\2\0' > $e/link-frequencies; done
%(lens)s
export PATH=$F/bin:/usr/sbin:/usr/bin:/bin TMPDIR=$F/tmp RZCAM_AF_TOOLS_DIR=$F/af RZCAM_TILES_TOOLS_DIR=$F/tiles
export RZCAM_KO=$F/base/arducam_64mp.ko RZCAM_KO_SHA=%(bsha)s RZCAM_TILES_KO=$F/ko-tiles/arducam_64mp.ko RZCAM_TILES_KO_SHA=%(tsha)s
%(pre)s
RC=0; %(run)s
%(post)s
echo $RC > rc; rm -rf %(w)s/res; mkdir %(w)s/res; cp out.txt err.txt calls.log rc %(w)s/res/
[ ! -d t ] || (cd t && find . -type f ! -name '*.raw' -exec cp {} %(w)s/res/ \;)
''' % {
            "F": F, "w": wslp(w), "rz": wslp(rzcam), "root": wslp(ROOT), "vcm": wslp(VCM_KO), "tko": wslp(TILES_KO), "bko": wslp(BASE_KO),
            "bsha": sha(BASE_KO), "tsha": sha(TILES_KO), "lens": lens if af else ":", "pre": pre, "post": post,
            "run": "sh rzcam/%s %s > out.txt 2> err.txt %s" % (tool, args.replace("@F@", F), "&" if post else "|| RC=$?"),
        }
        (w / "case.sh").write_bytes(sh.encode())
        r = subprocess.run(["wsl", "-e", "unshare", "-r", "sh", wslp(w / "case.sh")], capture_output=True)
        subprocess.run(["wsl", "-e", "sh", "-c", "rm -rf " + F])
        res = w / "res"
        assert (res / "rc").is_file(), (r.stdout + r.stderr).decode("utf-8", "replace")
        g = {p.name: p.read_text(encoding="utf-8").replace(F, "@F@") for p in res.iterdir()}
        return int(g["rc"]), g["out.txt"], g["err.txt"], g["calls.log"].splitlines(), g


def streams(calls):
    return [c for c in calls if c.startswith("STREAM")]


def insmods(calls):
    return [c for c in calls if c.startswith("insmod")]


def tiles_autofocus():
    rc, out, err, calls, g = run_case("--tiles auto --tiles-dir @F@/t --autofocus")
    assert rc == 0, (out, err)
    assert insmods(calls) == ["insmod dw9807-vcm.ko", "insmod arducam_64mp.ko"], insmods(calls)
    assert [c for c in calls if c.startswith("AUTOFOCUS")] == ["AUTOFOCUS 2312x1736 exp=1200 gain=640"], calls
    assert streams(calls) == ["STREAM lens_open=1 focus=448"] * 8, streams(calls)
    assert sum("--set-ctrl=focus_absolute" in c for c in calls) == 1, "target must be set once for all tiles"
    assert calls.index("AUTOFOCUS 2312x1736 exp=1200 gain=640") < calls.index("STREAM lens_open=1 focus=448")
    man = json.loads(g["manifest.json"])
    metas = [json.loads(g[n]) for n in man["tiles"]] + [man, json.loads(g["capture-summary.json"])]
    assert len(metas) == 10 and all((m["lens_position"], m["focus_source"]) == (448, "autofocus") for m in metas), metas
    assert "autofocus.json" in g["SHA256SUMS"] and out.count("RZCAM_LENS_POSITION=448 focus=autofocus") == 1, out
    assert re.search(r"^RZCAM_OK=1 .* stitch_host=pc focus=autofocus lens_position=448$", out, re.M), out


def tiles_column_first():
    """Shots go down each column; the manifest keeps the layout order. Same on both overlays."""
    for af in (False, True):
        rc, out, err, _, g = run_case("--tiles auto --tiles-dir @F@/t", af=af)
        shots = re.findall(r"^TILES_ACQUIRED=(tile_0\d)\S* rect=\((\d+),(\d+)\)", out, re.M)
        assert rc == 0 and [s[0][-1] for s in shots] == list("04152637"), (out, err)
        man = [json.loads(g[n]) for n in json.loads(g["manifest.json"])["tiles"]]
        assert [m["tile_id"][:7] for m in man] == ["tile_0%d" % i for i in range(8)], man
        assert sorted((m["tile_id"][:7], str(m["x"]), str(m["y"])) for m in man) == sorted(shots), (man, shots)
        assert [t["tile_id"][:7] for t in json.loads(g["capture-summary.json"])["tiles"]] == ["tile_0%d" % i for i in range(8)]


def af_overlay_without_focus():
    """AF overlay boot, no focus option: VCM KO first, lens never opened, and the output says so."""
    note, both = "vcm_driver_loaded_lens_not_held", ["insmod dw9807-vcm.ko", "insmod arducam_64mp.ko"]
    for tool, args, n in (("rzcam-still", "-o @F@/a.jpg", 1), ("rzcam-raw", "-o @F@/a.raw", 1), ("rzcam-still", "--tiles auto --tiles-dir @F@/t", 8)):
        rc, out, err, calls, g = run_case(args, tool=tool)
        assert rc == 0 and insmods(calls) == both, (tool, args, out, err, calls)
        assert streams(calls) == ["STREAM lens_open=0 focus=None"] * n and not any("focus_absolute" in c for c in calls), calls
        assert re.search(r"^RZCAM_OK=1 .* focus=%s$" % note, out, re.M), out
        if tool == "rzcam-raw":
            assert "RAW_META focus=" + note in calls, calls
        if n == 8:
            man = json.loads(g["manifest.json"])
            metas = [json.loads(g[t]) for t in man["tiles"]] + [man, json.loads(g["capture-summary.json"])]
            assert len(metas) == 10 and all(m["focus"] == note and "lens_position" not in m for m in metas), metas


def baseline_position():
    rc, out, err, calls, _ = run_case("-o @F@/a.jpg --lens-position 432")
    assert rc == 0 and streams(calls) == ["STREAM lens_open=1 focus=432"], (out, err, calls)
    assert not any(c.startswith("AUTOFOCUS") for c in calls) and re.search(r"^RZCAM_OK=1 .* focus=manual lens_position=432$", out, re.M), out


def baseline_autofocus():
    rc, out, err, calls, _ = run_case("-o @F@/a.jpg --mode 1080p --autofocus")
    assert rc == 0 and "AUTOFOCUS 1920x1080 exp=1200 gain=896" in calls, (out, err, calls)
    assert streams(calls) == ["STREAM lens_open=1 focus=448"], calls


def no_focus():
    for args, n in (("-o @F@/a.jpg", 1), ("--tiles auto --tiles-dir @F@/t", 8)):
        rc, out, err, calls, g = run_case(args, af=False)
        assert rc == 0 and streams(calls) == ["STREAM lens_open=0 focus=None"] * n, (out, err, calls)
        assert insmods(calls) == ["insmod arducam_64mp.ko"] and "focus" not in out, (calls, out)
        if n == 8:
            assert "lens_position" not in g["manifest.json"] + g["capture-summary.json"]
            assert json.loads(g[json.loads(g["manifest.json"])["tiles"][0]])["focus"] == "fixed_uncontrolled_no_vcm_driver"


def stops_before_capture():
    F1, T1 = "-o @F@/a.jpg --lens-position 448", "--tiles auto --tiles-dir @F@/t --autofocus"
    cases = [(a, {"af": False}, "focus_options_require_af_overlay_boot", 0) for a in (F1, T1)]
    cases += [
        (F1, {"pre": "rm af/dw9807-vcm.ko"}, "missing_af_tools:", 0),
        (T1, {"pre": "echo x >> af/dw9807-vcm.ko"}, "vcm_ko_sha256_mismatch", 0),
        (F1, {"pre": "mkdir -p sys/module/arducam_64mp"}, "sensor_loaded_without_vcm_reboot_required", 0),
        (F1, {"pre": "echo ' gpio-136 (P2_0) out hi' > sys/kernel/debug/gpio"}, "af_preflight_failed", 2),
        (F1.replace("--lens-position 448", "--autofocus"), {"pre": ": > af-fail"}, "autofocus_failed_rc_1_nothing_captured", 2),
        (T1, {"pre": ": > af-fail"}, "autofocus_failed_rc_1_nothing_captured", 2),
        # Without focus options on an AF overlay boot
        ("-o @F@/a.jpg", {"pre": "rm af/dw9807-vcm.ko"}, "missing_af_tools:", 0),
        ("-o @F@/a.jpg", {"pre": "mkdir -p sys/module/arducam_64mp"}, "sensor_loaded_without_vcm_reboot_required", 0),
        ("-o @F@/a.jpg --rmmod", {}, "roi-l0_and_--rmmod_not_supported_on_af_overlay_boot", 0),
        ("-o @F@/a.jpg", {"pre": "printf 'other,vcm\\0' > $V/compatible"}, "unknown_af_overlay_nothing_loaded", 0),
        ("--tiles auto --tiles-dir @F@/t", {"pre": "printf '\\0\\0\\0\\12' > $S/lens-focus"}, "unknown_af_overlay_nothing_loaded", 0),
    ]
    with ThreadPoolExecutor(5) as ex:
        for (a, kw, want, n), f in [(c, ex.submit(run_case, c[0], **c[1])) for c in cases]:
            rc, out, err, calls, _ = f.result()
            assert rc == 1 and want in err and "RZCAM_OK" not in out, (a, kw, want, out, err)
            assert not streams(calls) and len(insmods(calls)) == n, (a, want, calls)


def interrupt():
    """SIGTERM while streaming: the stream stops while the lens is still held, then the link is off and nothing is left running."""
    post = ("i=0; while ! grep -q STREAM calls.log && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done; kill -TERM $!; wait $! || RC=$?\n"
            "echo \"LEFT=$(ps ax | grep -c \"[-]-stream-to=$F\")\" >> calls.log; [ ! -e lock ] || echo LOCK_LEFT >> calls.log")
    rc, out, err, calls, _ = run_case("-o @F@/a.jpg --lens-position 448", pre=": > slow", post=post)
    assert rc == 143 and streams(calls) == ["STREAM lens_open=1 focus=448", "STREAM_TERMINATED lens_open=1"], (rc, calls, err)
    links = [c for c in calls if " -l " in c]
    assert links[-1].endswith("[0]") and "LEFT=0" in calls and "LOCK_LEFT" not in calls, calls


CASES = [tiles_autofocus, baseline_position, baseline_autofocus, no_focus, tiles_column_first, af_overlay_without_focus, stops_before_capture, interrupt]


def main():
    todo = [c for c in CASES if not sys.argv[1:] or c.__name__ in sys.argv[1:]]
    failed = 0
    with ThreadPoolExecutor(3) as ex:
        for c, f in [(c, ex.submit(c)) for c in todo]:
            try:
                f.result()
                print("[PASS] " + c.__name__, flush=True)
            except Exception as e:  # report every case, then fail
                failed += 1
                print("[FAIL] %s %s: %s" % (c.__name__, type(e).__name__, str(e)[-3000:]), flush=True)
    print("RZCAM_FOCUS_TESTS=%s" % ("FAIL" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

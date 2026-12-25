#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Offline connection-loss tests for run-rzcam-tiles-auto.ps1 (Windows PC with WSL; no board).

Fake ssh/scp run the real remote commands in a WSL mount namespace with private /tmp and /home.
Only rzcam-still (camera) and the PC verify/stitch steps are mocked.
Usage: python tools/test_rzcam_tiles_auto.py [scenario ...]
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOCUS_PS1 = ROOT / "tools/test-rzcam-focus-board.ps1"
REVERIFY_PS1 = ROOT / "tools/reverify-tiles-4x2.ps1"
PS1 = Path(os.environ.get("RZCAM_TILES_PS1", ROOT / "tools/run-rzcam-tiles-auto.ps1"))

MOCK_STILL = r'''#!/bin/sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$SCRIPT_DIR/rzcam-common.sh"
rzcam_install_traps
rzcam_acquire_lock
echo run >> /tmp/mock-runs
D=$(mktemp -d /tmp/rzcam-tiles.XXXXXX)
echo "RZCAM_TILES_DIR=$D"
J='{}'
case " $* " in
*" --autofocus "*)
    (cd /home/root/rzcam/af-tools && sha256sum -c SHA256SUMS && [ "$(ls | wc -l)" = 5 ])
    J='{"lens_position": 448, "focus_source": "autofocus"}'
    echo '{"best_position": 448}' > "$D/autofocus.json" ;;
*) (cd /home/root/rzcam/af-tools && sha256sum -c SHA256SUMS) ;;
esac
for i in 0 1 2 3 4 5 6 7; do echo "raw$i" > "$D/tile_0$i.raw"; echo "TILE_CAPTURED=$i"; echo "TILES_ACQUIRED=tile_0$i"; sleep 0.5; done
for i in 0 1 2 3 4 5 6 7; do echo "$J" > "$D/tile_0$i.json"; echo "TILE_POST=$i"; sleep 0.5; done
[ ! -e /tmp/mock-fail ] || rzcam_die mocked_capture_failure
T=$(cd "$D" && ls tile_*.json | sed 's/.*/"&"/' | tr '\n' ',')
if [ "$J" = '{}' ]; then echo "$J" > "$D/manifest.json"; else echo "${J%?}, \"tiles\": [${T%,}]}" > "$D/manifest.json"; fi
(cd "$D" && find . -type f ! -name 'SHA256SUMS*' | LC_ALL=C sort | xargs sha256sum > /tmp/sums.$$ && mv /tmp/sums.$$ SHA256SUMS)
echo RZCAM_OK=1
'''


def wslp(p):
    p = Path(p).resolve().as_posix()
    return "/mnt/%s%s" % (p[0].lower(), p[2:])


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def board_argv(work, cmd):
    """argv running `cmd` as fake root with the sandbox mounted at /tmp and /home."""
    work = Path(work)
    cfg = json.loads((work / "cfg.json").read_text())
    f = work / ("cmd-%d.sh" % time.time_ns())
    path_line = "PATH=%s/bin; export PATH\n" % cfg["sb"] if cfg.get("no_setsid") else ""
    f.write_bytes(("%s%s\n" % (path_line, cmd)).encode())
    outer = work / (f.stem + "-outer.sh")
    outer.write_bytes(("mount --bind %s/home /home\nmount --bind %s/tmp /tmp\nexec sh %s\n"
                       % (cfg["sb"], cfg["sb"], wslp(f))).encode())
    return ["wsl", "-e", "unshare", "-rm", "sh", wslp(outer)]


def shim(work, tool, args):
    work = Path(work)
    cfg = json.loads((work / "cfg.json").read_text())
    if tool == "python":
        name = Path(args[0]).name
        if name == "verify_tiles.py":
            Path(args[args.index("--report") + 1]).write_text('{"overall_verdict": "INCONCLUSIVE_1D_TEXTURE"}')
            return 0
        if name == "stitch_4x2.py":
            out = Path(args[args.index("--out-dir") + 1])
            rc, status = cfg.get("stitch", [0, "COORDINATE_STITCH_WITH_UNVERIFIED_SEAMS"])
            if status:
                (out / "stitch-summary.json").write_text(json.dumps({"stitch_status": status}))
            return rc
        return subprocess.run([sys.executable] + args).returncode
    with (work / "calls.txt").open("a") as fh:
        fh.write(tool + (" up" if tool == "scp" and ":" in args[-1][2:] else "") + "\n")
    calls = (work / "calls.txt").read_text().splitlines()
    subst = work / "subst.json"
    if tool == "scp":
        src, dst = args[-2], args[-1]
        if ":" in dst[2:]:  # upload: swap in the mock camera and refresh the hashes
            staged = work / "staged"
            shutil.copytree(src, staged)
            old = {"rz": sha(staged / "rzcam/SHA256SUMS")}
            (staged / "rzcam/rzcam-still").write_bytes(MOCK_STILL.encode())
            names = [x.split("  ", 1)[1] for x in (staged / "rzcam/SHA256SUMS").read_text().splitlines()]
            (staged / "rzcam/SHA256SUMS").write_bytes(
                "".join("%s  %s\n" % (sha(staged / "rzcam" / n), n) for n in names).encode())
            m = {old["rz"]: sha(staged / "rzcam/SHA256SUMS")}
            job = staged / "job.sh"
            if job.exists():
                old_job = sha(job)
                assert b"\r" not in job.read_bytes() and old["rz"].encode() in job.read_bytes()
                job.write_bytes(job.read_bytes().replace(old["rz"].encode(), m[old["rz"]].encode()))
                m[old_job] = sha(job)
            subst.write_text(json.dumps(m))
            return subprocess.run(board_argv(work, "cp -r '%s' '%s'" % (wslp(staged), dst.split(":", 1)[1]))).returncode
        rsrc = src.split(":", 1)[1]
        if cfg.get("scp_drop") and calls.count("scp") == 1:
            leaf = Path(dst) / rsrc.split("/")[-1]
            leaf.mkdir(parents=True)
            subprocess.run(board_argv(work, "cp %s/tile_00.raw %s/tile_01.raw '%s/'" % (rsrc, rsrc, wslp(leaf))))
            print("client_loop: send disconnect: Connection reset", file=sys.stderr)
            return 255
        return subprocess.run(board_argv(work, "cp -r '%s' '%s/'" % (rsrc, wslp(dst)))).returncode
    cmd = args[-1]
    assert '"' not in cmd
    for a, b in json.loads(subst.read_text()).items():
        cmd = cmd.replace(a, b)
    drops = cfg.get("drops", [])
    n = calls.count("ssh") - 1
    trig = drops[n] if n < len(drops) else ""
    if trig == "CONNECT":
        print("ssh: connect to host: Connection timed out", file=sys.stderr)
        return 255
    proc = subprocess.Popen(board_argv(work, cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for line in proc.stdout:
        sys.stdout.write(line.decode())
        sys.stdout.flush()
        if trig and trig in line.decode():
            if cfg.get("kill_job"):
                subprocess.run(board_argv(work, "kill -9 -$(cat /tmp/rzcam-tiles-stage.*/run/pid)"))
                trig = ""
                continue
            proc.kill()
            proc.wait()
            print("client_loop: send disconnect: Connection reset", file=sys.stderr)
            return 255
    return proc.wait()


def text(b):
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp949", "replace")


STITCH_ERRORS = {
    "registration_failed": [2, "ABORTED_REGISTRATION_FAIL"],
    "save_error": [1, "ABORTED_SAVE_ERROR"],
    "save_error_no_summary": [1, None],  # disk full: not even the summary could be written
}


def check_stop(name, rc, out):
    """A save error must not be reported as a registration failure."""
    o = re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m|\r?\n *\|? *", " ", out))
    failed, save = "registration failed]" in o, "stitch/save error, not a registration result]" in o
    assert rc == 1 and (failed, save) == ((True, False) if name == "registration_failed" else (False, True)), out


def reverify_messages(ps, name):
    with tempfile.TemporaryDirectory(prefix="rzta-") as td:
        work = Path(td)
        (work / "cfg.json").write_text(json.dumps({"stitch": STITCH_ERRORS[name]}))
        (work / "python.cmd").write_text('@"%s" "%s" --shim "%s" python %%*\r\n' % (sys.executable, Path(__file__).resolve(), work))
        cap = work / "capture"
        cap.mkdir()
        (cap / "manifest.json").write_text("{}")
        (cap / "SHA256SUMS").write_text("%s  manifest.json\n" % sha(cap / "manifest.json"))
        (work / "calib.json").write_text('{"overall_verdict": "PASS_ALL_SEAMS_EXACT_1TO1", "module_build_id": "x"}')
        r = subprocess.run(
            [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(REVERIFY_PS1), "-CaptureDir", str(cap), "-CalibReport", str(work / "calib.json")],
            capture_output=True, stdin=subprocess.DEVNULL, env=dict(os.environ, PATH=str(work) + os.pathsep + os.environ["PATH"]))
        check_stop(name, r.returncode, text(r.stdout) + text(r.stderr))
    return "reverify_%s [%s]" % (name, Path(ps).stem)


def scenario(ps, name):
    cfgs = {
        "normal": {},
        "focus_board_test": {},
        "drop_connect": {"drops": ["CONNECT"]},
        "drop_capture": {"drops": ["TILE_CAPTURED=3"]},
        "drop_post": {"drops": ["TILE_POST=2"]},
        "drop_post_no_setsid": {"drops": ["TILE_POST=2"], "no_setsid": True},
        "drop_retrieve": {"scp_drop": True},
        "lost_then_resume": {"drops": ["TILE_POST=2", "CONNECT"]},
        "lost_then_reboot": {"drops": ["TILE_CAPTURED=3", "CONNECT"]},
        "capture_failed": {"pre": "touch /tmp/mock-fail"},
        "job_killed": {"drops": ["TILE_POST=2"], "kill_job": True},
        "other_capture": {"pre": "mkdir /tmp/rzcam.lock; setsid sleep 60 </dev/null >/dev/null 2>&1 & echo $! > /tmp/rzcam.lock/pid; sleep 1"},
        **{n: {"stitch": v} for n, v in STITCH_ERRORS.items()},
    }
    cfg = cfgs[name]
    with tempfile.TemporaryDirectory(prefix="rzta-", ignore_cleanup_errors=True) as td:
        work = Path(td)
        sb = "/var/tmp/%s" % work.name
        cfg["sb"] = sb
        (work / "cfg.json").write_text(json.dumps(cfg))
        subprocess.run(["wsl", "-e", "mkdir", "-p", sb + "/tmp", sb + "/home/root", sb + "/bin"], check=True)
        if cfg.get("no_setsid"):
            mk = work / "mk.sh"
            mk.write_bytes(b'for f in /usr/bin/*; do case "$f" in */setsid) ;; *) ln -s "$f" "$1/bin/";; esac; done\n')
            subprocess.run(["wsl", "-e", "sh", wslp(mk), sb], check=True)
        try:
            if cfg.get("pre"):
                subprocess.run(board_argv(work, cfg["pre"]), check=True)
            fake = work / "bin"
            fake.mkdir()
            for tool in ("ssh", "scp", "python"):
                (fake / (tool + ".cmd")).write_text('@"%s" "%s" --shim "%s" %s %%*\r\n' % (sys.executable, Path(__file__).resolve(), work, tool))
            env = dict(os.environ, PATH=str(fake) + os.pathsep + os.environ["PATH"])
            out_base = work / "out dir"
            opts = ["-Board", "192.0.2.10", "-OutBase", str(out_base)]
            if name.startswith("lost_"):
                opts += ["-ReconnectMinutes", "0"]
            script = FOCUS_PS1 if name == "focus_board_test" else PS1
            r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)] + opts, capture_output=True, stdin=subprocess.DEVNULL, env=env)
            out = text(r.stdout) + text(r.stderr)

            def runs():
                p = subprocess.run(board_argv(work, "cat /tmp/mock-runs 2>/dev/null | wc -l"), capture_output=True, text=True)
                return int(p.stdout)

            def resume():
                cmd = re.search(r"^RESUME_COMMAND: (.+)$", out, re.M).group(1).strip()
                assert cmd.startswith("powershell ")
                rr = subprocess.run('"%s" %s' % (ps, cmd[len("powershell "):]), capture_output=True, env=env)
                return rr.returncode, text(rr.stdout) + text(rr.stderr)

            def complete(o):
                d = list(out_base.glob("rzcam-tiles.*"))
                assert "CAPTURE_STATUS=COMPLETE" in o and "17/17 OK" in o, o
                assert len(d) == 1 and (d[0] / "stitch-summary.json").is_file(), o

            assert (work / "calls.txt").is_file(), out
            calls = (work / "calls.txt").read_text().splitlines()
            if name in ("normal", "drop_connect", "drop_capture", "drop_post", "drop_post_no_setsid"):
                assert r.returncode == 0, out
                complete(out)
                assert "RETRIEVE_STATUS" not in out and runs() == 1, out
                assert calls.count("ssh") == (1 if name == "normal" else 2), calls
            elif name in STITCH_ERRORS:
                check_stop(name, r.returncode, out)
                assert "CAPTURE_STATUS=COMPLETE" in out and runs() == 1, out
            elif name == "focus_board_test":  # the test script itself kills the ssh process after tile_02
                assert r.returncode == 0 and "FOCUS_RECONNECT_TEST=PASS lens_position=448" in out, out
                assert "일부러 끊습니다" in out and "18/18 OK" in out and runs() == 1, out
                assert calls.count("ssh") == 2 and calls.count("scp up") == 1, calls
            elif name == "drop_retrieve":
                assert r.returncode == 1 and "CAPTURE_STATUS=COMPLETE" in out and "RETRIEVE_STATUS=FAILED" in out, out
                assert "회수만 실패" in out and "촬영 미완료" not in out, out
                rc, o2 = resume()
                assert rc == 0 and runs() == 1, o2
                complete(o2)
                assert (work / "calls.txt").read_text().splitlines().count("scp up") == 1
            elif name.startswith("lost_"):
                assert r.returncode == 1 and "CAPTURE_STATUS=UNKNOWN" in out and "상태 미확인" in out, out
                if name == "lost_then_reboot":
                    subprocess.run(board_argv(work, "kill -9 -$(cat /tmp/rzcam-tiles-stage.*/run/pid); rm -rf /tmp/*"))
                rc, o2 = resume()
                if name == "lost_then_reboot":
                    assert rc == 1 and "CAPTURE_STATUS=INCOMPLETE" in o2 and "JOB_FILES_MISSING" in o2, o2
                else:
                    assert rc == 0 and runs() == 1, o2
                    complete(o2)
            else:
                why = {"capture_failed": "mocked_capture_failure", "job_killed": "JOB_DIED", "other_capture": "ANOTHER_CAPTURE_RUNNING"}[name]
                assert r.returncode == 1 and "CAPTURE_STATUS=INCOMPLETE" in out and "촬영 미완료" in out and why in out, out
                assert ("재부팅하지 말고" in out) == (name == "other_capture"), out
                assert ("재부팅한 뒤" in out) == (name != "other_capture"), out
                assert "RETRIEVE_STATUS" not in out and runs() == (0 if name == "other_capture" else 1), out
        finally:
            subprocess.run(["wsl", "-e", "sh", "-c", "kill $(cat %s/tmp/rzcam.lock/pid) 2>/dev/null; rm -rf %s" % (sb, sb)], capture_output=True)
    return "%s [%s]" % (name, Path(ps).stem)


def focus_args(ps):
    """Bad focus options stop before any upload."""
    for opts, want in ((["-LensPosition", "1024"], "-LensPosition out of range"), (["-LensPosition", "-1"], "-LensPosition out of range"),
                       (["-LensPosition", "448", "-Autofocus"], "use one of -LensPosition or -Autofocus")):
        r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1), "-Board", "192.0.2.10"] + opts, capture_output=True, stdin=subprocess.DEVNULL)
        o = re.sub(r"\s+", " ", text(r.stdout) + text(r.stderr))
        assert r.returncode == 1 and want in o and "[1/6]" not in o, o
    # Without -OutBase (PowerShell 5.1 has no $PSScriptRoot in param defaults); the bad board name stops it before any ssh.
    r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(FOCUS_PS1), "-Board", "bad;host"], capture_output=True, stdin=subprocess.DEVNULL)
    o = text(r.stdout) + text(r.stderr)
    assert r.returncode == 1 and "RUNNER_ERROR=STOP [preflight]: invalid characters in -Board" in o, o
    return "focus_args [%s]" % Path(ps).stem


def package_checks():
    """L3: --tiles-dir accepts only a new/empty directory. L4: uninstall never deletes through a symlink."""
    with tempfile.TemporaryDirectory(prefix="rzta-") as td:
        work = Path(td)
        sb = "/var/tmp/%s" % work.name
        (work / "cfg.json").write_text(json.dumps({"sb": sb}))
        subprocess.run(["wsl", "-e", "mkdir", "-p", sb + "/tmp", sb + "/home/root"], check=True)
        cmd = (
            "set -eu; R='%s'; I=/home/root/rzcam; mkdir -p /tmp/full /tmp/empty /tmp/mine; echo keep > /tmp/full/SHA256SUMS\n"
            "sh $R/install.sh >/dev/null; mkdir $I/tiles-tools $I/af-tools; echo x > $I/tiles-tools/capture_tiles.py; echo x > $I/af-tools/dw9807-vcm.ko\n"
            "for d in full empty new; do echo \"$d: $($I/rzcam-still --tiles auto --tiles-dir /tmp/$d 2>&1 || true)\"; done\n"
            "cat /tmp/full/SHA256SUMS; echo mine > /tmp/mine/arducam_64mp.ko; ln -s /tmp/mine $I/ko-tiles\n"
            "sh $I/uninstall.sh; cat /tmp/mine/arducam_64mp.ko; [ ! -e $I/tiles-tools ] && [ ! -e $I/af-tools ] && echo TOOLS_REMOVED\n" % wslp(ROOT / "rzcam")
        )
        r = subprocess.run(board_argv(work, cmd), capture_output=True, text=True)
        subprocess.run(["wsl", "-e", "rm", "-rf", sb])
        o = r.stdout + r.stderr
        assert "full: rzcam: ERROR: tiles_dir_must_be_new_or_empty:/tmp/full" in o and "\nkeep\n" in o, o
        assert "empty: rzcam: ERROR: kernel_mismatch" in o and "new: rzcam: ERROR: kernel_mismatch" in o, o
        assert "\nmine\n" in o and "TOOLS_REMOVED" in o, o
    return "package_checks L3/L4"


def main():
    names = sys.argv[1:] or [
        "normal", "focus_board_test", "drop_connect", "drop_capture", "drop_post", "drop_post_no_setsid", "drop_retrieve",
        "lost_then_resume", "lost_then_reboot", "capture_failed", "job_killed", "other_capture",
        *STITCH_ERRORS,
    ]
    shells = [s for s in (shutil.which("powershell"), shutil.which("pwsh")) if s]
    assert len(shells) == 2, "need Windows PowerShell 5.1 and PowerShell 7"
    keep = subprocess.Popen(["wsl", "-e", "sleep", "900"], stdin=subprocess.DEVNULL)  # keep WSL alive while no fake ssh is connected
    subprocess.run(["wsl", "-e", "true"], check=True)  # finish a cold WSL start before the parallel runs
    failed = 0
    try:
        with ThreadPoolExecutor(6) as ex:
            futs = [(n, s, ex.submit(scenario, s, n)) for n in names for s in shells] + [("package_checks", "", ex.submit(package_checks))] + [("focus_args", s, ex.submit(focus_args, s)) for s in shells]
            futs += [("reverify_" + n, s, ex.submit(reverify_messages, s, n)) for n in STITCH_ERRORS for s in shells]
            for n, s, f in futs:
                try:
                    print("[PASS] " + f.result(), flush=True)
                except Exception as e:  # report every scenario, then fail
                    failed += 1
                    print("[FAIL] %s [%s] %s: %s" % (n, Path(s).stem, type(e).__name__, str(e)[-3000:]), flush=True)
    finally:
        keep.kill()
    print("RZCAM_TILES_AUTO_CONNECTION_TESTS=%s" % ("FAIL" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--shim"]:
        sys.exit(shim(sys.argv[2], sys.argv[3], sys.argv[4:]))
    sys.exit(main())

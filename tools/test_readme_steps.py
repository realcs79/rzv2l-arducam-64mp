#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Run every install command of both READMEs in the written order against a fake board. Contacts no board.

The board is a WSL sandbox with its own /boot, /home, /tmp and /lib/modules. The kernel tree, dtc, modinfo, reboot (empties
/tmp), the camera and the PC capture scripts are fake; build-modules.sh, update_manifests.py, prepare_upload.py and
install.sh are real.
Usage: python tools/test_readme_steps.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KERNEL = "5.10.175-cip29-gc197622df5"
UENV = "enable_overlay_disp=hdmi\n#fdt_extra_overlays=example.dtbo\nbootdelay=2\n"
# Arguments: new kernel folder, folder for the fake programs, build-modules.sh. Like the board's folder, the kernel is not
# prepared: Kbuild and the three sources it names are absent, their headers and scripts/module.lds are there already, the other
# generated files appear only through prepare0, and a module does not compile without asm/unaligned.h. modules_prepare would
# also make vdso-offsets.h again.
# A test can add after.sh to the kernel folder to spoil the prepared tree.
FAKE_KERNEL = r"""set -e; K=$1; mkdir -p $K $2; cd $K
eval "$(sed -n '/^SOURCES="/,/"$/p; /^GENERATED="/,/)"$/p' "$3")"
for f in $SOURCES $GENERATED; do mkdir -p $(dirname $f); done
for f in $SOURCES; do echo x > $f; done
rm -f Kbuild kernel/bounds.c kernel/time/timeconst.bc arch/arm64/kernel/asm-offsets.c
for f in bounds timeconst asm-offsets vdso-offsets; do echo "/* original $f */" > include/generated/$f.h; done
for f in scripts/module.lds include/config/auto.conf include/config/kernel.release include/generated/autoconf.h include/generated/utsrelease.h; do echo old > $f; done
for f in $GENERATED; do [ -e $f ] || echo $f; done > generated.list
printf 'CONFIG_CC_VERSION_TEXT="aarch64-poky-linux-gcc (GCC) 9.3.0"\nCONFIG_GCC_PLUGINS=y\n# CONFIG_GCC_PLUGIN_RANDSTRUCT is not set\nCONFIG_SMP=y\n' > .config
cat > dtc.fake <<E
#!/bin/sh
[ "\$1 \$2 \$3 \$4 \$5 \$6" = "-@ -I dts -O dtb -o" ] && python3 -B '$(dirname "$3")/test_check_overlay.py' --fake-dtc "\$8" "\$7"
E
cat > Makefile <<'E'
R = 5.10.175-cip29-gc197622df5
modules_prepare: prepare0
	echo new > include/generated/vdso-offsets.h
prepare0:
	for f in $$(cat generated.list); do echo x > $$f; done
	cp dtc.fake scripts/dtc/dtc; chmod +x scripts/dtc/dtc
	echo $(R) > include/config/kernel.release; echo '#define UTS_RELEASE "$(R)"' > include/generated/utsrelease.h
	printf 'CONFIG_CC_VERSION_TEXT="gcc (GCC) 9.3.0"\nCONFIG_CC_CAN_LINK=y\nCONFIG_SMP=y\n' > .config
	[ ! -e after.sh ] || sh after.sh
modules:
	@test -f arch/arm64/include/generated/asm/unaligned.h || { echo 'fatal error: asm/unaligned.h: No such file or directory'; exit 1; }
	for f in $(M)/*.c; do cp $$f $${f%%.c}.ko; done
E
printf '#!/bin/sh\n[ -f "$3" ] && echo "5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64"\n' > $2/modinfo
for t in flex bison m4 bc; do printf '#!/bin/sh\n' > $2/$t; done
chmod +x $2/*
"""
SETUP = r"""set -e; S=%(sb)s; K=$S/modules/%(kernel)s/build; mkdir -p $S/boot/overlays $S/home/root $S/tmp
sh -s $K $S/bin '%(tools)s/build-modules.sh' <<'FAKE_KERNEL'
%(fake_kernel)sFAKE_KERNEL
printf '%(uenv)s' > $S/boot/uEnv.txt
printf '#!/bin/sh\necho %(kernel)s\n' > $S/bin/uname
printf '#!/bin/sh\nrm -rf /tmp/*\necho REBOOTED\n' > $S/bin/reboot
chmod +x $S/bin/*"""
STILL = r"""#!/bin/sh
[ "$(sha256sum "$RZCAM_KO" | cut -d ' ' -f1)" = "$RZCAM_KO_SHA" ] && echo PHOTO > "$2"
"""


def wslp(p):
    p = str(p).replace("\\", "/")
    return "/mnt/%s%s" % (p[0].lower(), p[2:]) if p[1:2] == ":" else p


def setup_script(sb, uenv):
    return SETUP % {"sb": sb, "kernel": KERNEL, "uenv": uenv.replace("\n", "\\n"), "tools": wslp(ROOT / "tools"), "fake_kernel": FAKE_KERNEL}


def board(work, script):
    """Run a script as fake root with the sandbox mounted over the board folders."""
    sb = json.loads((work / "cfg.json").read_text())["sb"]
    fd, name = tempfile.mkstemp(suffix=".sh", dir=work)
    with os.fdopen(fd, "wb") as f:
        f.write(script.encode("utf-8"))
    mounts = "".join("mount --bind %s/%s %s; " % (sb, a, b) for a, b in (("boot", "/boot"), ("home", "/home"), ("modules", "/lib/modules"), ("tmp", "/tmp")))
    cmd = "set -e; %scd /home/root; export HOME=/home/root PATH=%s/bin:/usr/bin:/bin; exec sh -e %s" % (mounts, sb, wslp(name))
    r = subprocess.run(["wsl", "-e", "unshare", "-rm", "sh", "-c", cmd], capture_output=True, stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")


def shim(work, tool, args):
    if tool == "powershell":  # the capture scripts have their own tests; here: right order, overlay and files
        script = args[args.index("-File") + 1]
        assert Path(script).is_file(), script
        want = "gpio-af.dtbo" if "-Autofocus" in args else "gpio-confirmed.dtbo"
        rc, out = board(work, "grep '^fdt_extra_overlays=.*%s$' /boot/uEnv.txt; [ -z \"$(ls /tmp)\" ]; cd /home/root/rzcam/af-tools; sha256sum -c --quiet SHA256SUMS" % want)
        print("RAN %s %s\n%s" % (Path(script).name, want, out))
        return rc
    remote = [a for a in args if a.startswith("root@192.0.2.10")]
    assert len(remote) == 1, args
    if tool == "ssh":
        rc, out = board(work, args[1])
    else:
        paths = [a.split(":", 1)[1] if a in remote else "'%s'" % wslp(Path(a).resolve()) + ("/" if a.endswith("/") else "") for a in args if a != "-r"]
        rc, out = board(work, "cp %s %s" % ("-r" if "-r" in args else "", " ".join(paths)))
    print(out, end="")
    return rc


def blocks(readme):
    """[(language, code)] of the restore block and of the install section."""
    text = (ROOT / readme).read_text(encoding="utf-8")
    body = text[re.search(r"(?m)^### (If the board does not boot|부팅되지 않을 때)$", text).start():re.search(r"(?m)^### RAW ", text).start()]
    return [(m[2], re.sub("(?m)^" + m[1], "", m[3])) for m in re.finditer(r"(?ms)^( *)```(sh|powershell)\n(.*?)^ *```$", body)]


def walk(readme, ps):
    (_, restore), *steps = blocks(readme)
    with tempfile.TemporaryDirectory(prefix="rzread-", ignore_cleanup_errors=True) as td:
        work = Path(td)
        sb = "/var/tmp/" + work.name
        (work / "cfg.json").write_text(json.dumps({"sb": sb}))
        repo = work / "rzv2l-arducam-64mp"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns("retrieved", "__pycache__", ".git"))
        (work / "bin").mkdir()
        for tool in ("ssh", "scp", "powershell"):
            (work / "bin" / (tool + ".cmd")).write_text('@"%s" "%s" --shim "%s" %s %%*\r\n' % (sys.executable, Path(__file__).resolve(), work, tool))
        env = dict(os.environ, PATH=str(work / "bin") + os.pathsep + os.environ["PATH"], PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        setup = work / "setup.sh"
        setup.write_bytes(setup_script(sb, UENV).encode())

        def run(lang, code):
            if lang == "sh":
                rc, out = board(work, re.sub(r"(?m)^(diff [^#\n]*).*$", r"\1 || [ $? = 1 ]", code))
            else:
                login = "" if "$env:RZBOARD_IP =" in code else "\n".join(steps[0][1].splitlines()[:2]) + "\n"
                stop = "$ErrorActionPreference = 'Stop'\n" + re.sub(r"(?m)^((?:ssh|scp|python|powershell) .*)$", r"\1" + "\nif ($LASTEXITCODE) { exit 9 }", login + code)
                (work / "step.ps1").write_text(stop, encoding="utf-8-sig")
                r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(work / "step.ps1")], cwd=repo, env=env, capture_output=True, stdin=subprocess.DEVNULL)
                rc, out = r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
            assert rc == 0, "%s rc=%d\n%s\n%s" % (readme, rc, code, out)
            return out

        def uenv(name="uEnv.txt"):
            return board(work, "cat /boot/" + name)[1]

        try:
            subprocess.run(["wsl", "-e", "sh", wslp(setup)], check=True)
            log, seen = "", []
            for lang, code in steps:
                if "rzcam-still" in code:
                    (work / "still").write_bytes(STILL.encode())
                    board(work, "cp %s /home/root/rzcam/rzcam-still" % wslp(work / "still"))
                if "/boot/uEnv.bak ] ||" in code:
                    backup = code
                    run("sh", "printf partial > /boot/uEnv.tmp")  # left by an earlier power cut
                log += run(lang, code)
                if "mv /boot/uEnv.new" in code:
                    seen.append(uenv())
                    for old in (backup.splitlines()[0], backup.splitlines()[1]):  # repeated after the change
                        log += run("sh", old)
                    assert uenv("uEnv.bak") == UENV, "backup changed"
            assert seen == [UENV + "fdt_extra_overlays=arducam64mp-rzboard-gpio-%s.dtbo\n" % n for n in ("confirmed", "af")], seen
            assert log.count("BUILD=OK") == 4 and "AF_TOOLS=staged" in log and log.count("BACKUP=OK") == 3 and "BACKUP=STOP" not in log, log
            assert log.count("REBOOTED") == 3 and re.findall(r"RAN (\S+)", log) == ["run-tiles-calib-h3504.ps1", "run-rzcam-tiles-auto.ps1"], log
            assert (repo / "retrieved/uEnv.bak").read_bytes().decode() == UENV and "PHOTO" in board(work, "cat photo.jpg")[1]
            run("sh", restore)
            assert uenv() == UENV, "restore differs"
            # Pasted without a look at the errors: a missing or cut overlay file must leave uEnv.txt as it is
            use = [(steps[i - 1][1], code) for i, (_, code) in enumerate(steps) if "mv /boot/uEnv.new" in code]
            assert len(use) == 2, use
            F, C = ("/boot/overlays/arducam64mp-rzboard-gpio-%s.dtbo" % n for n in ("af", "confirmed"))
            for (prepare, change), damage in ((use[1], "mv %s /home/root/keep" % F), (use[1], "echo cut > " + F), (use[0], "echo cut > " + C), (use[0], "rm " + C)):
                run("sh", "set +e\n%s\n%s\n%s" % (prepare, damage, change))
                assert uenv() == UENV, "uEnv.txt changed after: " + damage
            # Steps done in the wrong order: without a backup uEnv.txt must stay as it is
            change = next(code for _, code in steps if "mv /boot/uEnv.new" in code)
            run("sh", "rm /boot/uEnv.bak; echo broken > /boot/uEnv.new\n" + change)
            assert uenv() == UENV, "uEnv.txt replaced without a backup"
            for bad in ("printf 'fdt_extra_overlays=x.dtbo\\n'", "printf ''"):
                assert "BACKUP=STOP" in run("sh", bad + " > /boot/uEnv.bak\n" + "\n".join(backup.splitlines()[:2]))
        finally:
            subprocess.run(["wsl", "-e", "rm", "-rf", sb])
    return "[PASS] %s: %d steps in order, backup kept, restored [%s]" % (readme, len(steps), ps)


def main():
    en, ko = ([(lang, re.sub(r"(?m) *#.*$", "", code)) for lang, code in blocks(f)] for f in ("README.md", "README.ko.md"))
    assert en == ko and len(en) > 10, "the two READMEs have different commands"
    subprocess.run(["wsl", "-e", "true"], check=True)
    with ThreadPoolExecutor(2) as ex:
        for line in ex.map(walk, ("README.md", "README.ko.md"), ("powershell", "pwsh")):
            print(line)
    print("README_STEPS=PASS")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--shim"]:
        sys.exit(shim(Path(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    sys.exit(main())

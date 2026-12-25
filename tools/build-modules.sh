#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
# Prepare a COPY of the kernel build folder (make prepare0), then build the four modules out of tree.
# Loads and installs nothing. Stops if the preparation changes the kernel release, Module.symvers, the configuration or a header
# that the kernel build left in the folder.
# Usage: sh tools/build-modules.sh <copy-of-kernel-build-dir> <new-output-dir>   (paths without spaces)
# Cross build: export ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- first.
set -eu
RELEASE=5.10.175-cip29-gc197622df5
VERMAGIC="$RELEASE SMP preempt mod_unload aarch64"
TOOLS="make gcc ld flex bison m4 bc awk sed cmp diff sha256sum modinfo"
SOURCES="Makefile Kconfig .config Module.symvers scripts/Makefile.build scripts/Makefile.asm-generic scripts/setlocalversion
scripts/basic/fixdep.c scripts/kconfig/conf.c scripts/mod/modpost.c scripts/dtc/dtc.c arch/arm64/Makefile
arch/arm64/include/asm/Kbuild"
# The top Kbuild file makes the first three of these from the three sources. The board's folder has the headers but neither Kbuild
# nor the sources; prepare0 then leaves the headers alone. It never touches vdso-offsets.h, which modules_prepare makes again.
KBUILD_SOURCES="kernel/bounds.c kernel/time/timeconst.bc arch/arm64/kernel/asm-offsets.c"
KERNEL_HEADERS="include/generated/bounds.h include/generated/timeconst.h include/generated/asm-offsets.h include/generated/vdso-offsets.h"
# What must exist after the preparation: the headers our driver includes, and the programs the module and overlay builds run
GENERATED="scripts/basic/fixdep scripts/mod/modpost scripts/dtc/dtc scripts/module.lds
include/config/auto.conf include/config/kernel.release
include/generated/autoconf.h include/generated/utsrelease.h include/generated/bounds.h include/generated/timeconst.h
include/generated/asm-offsets.h
$(for h in delay div64 early_ioremap kmap_types local local64 mmiowb qrwlock qspinlock rwonce trace_clock unaligned user; do
    echo "arch/arm64/include/generated/asm/$h.h"; done)
$(for h in errno ioctl ipcbuf poll resource sembuf shmbuf siginfo socket sockios stat swab types; do
    echo "arch/arm64/include/generated/uapi/asm/$h.h"; done)"
# Lines that only describe the compiler. They change when the kernel was cross-built and the modules are built on the board.
COMPILER='^(CONFIG_CC_VERSION_TEXT=.*|CONFIG_CC_CAN_LINK(_STATIC)?=y|CONFIG_GCC_PLUGINS=y|# CONFIG_GCC_PLUGIN[A-Z_]* is not set)$'

[ "$#" = 2 ] || { echo "usage: build-modules.sh <copy-of-kernel-build-dir> <new-output-dir>" >&2; exit 2; }
KDIR=$(CDPATH= cd -- "$1" && pwd -P)
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
case "$KDIR/" in
    /lib/modules/*|/usr/lib/modules/*|/usr/src/*) echo "STOP: $KDIR is the original. Copy it and give the copy." >&2; exit 1;;
esac
[ ! -e "$2" ] || { echo "STOP: $2 already exists. Remove it or give a new folder." >&2; exit 1; }

missing() { for f in $1; do [ -s "$KDIR/$f" ] || echo "MISSING=$f"; done; }
links() { printf '%s\nint main(void) { return 0; }\n' "$1" | gcc -x c - -o "$KDIR/.linktest" $2 2>/dev/null && rm "$KDIR/.linktest"; }
options() { grep -E '^(CONFIG_|# CONFIG_.* is not set)' "$1" | grep -Ev "$COMPILER" | sort; }
same_kernel() {
    bad=
    [ "$(cat "$KDIR/include/config/kernel.release")" = "$RELEASE" ] && grep -qF "\"$RELEASE\"" "$KDIR/include/generated/utsrelease.h" ||
        bad="$bad kernel.release=$(cat "$KDIR/include/config/kernel.release")(need:$RELEASE)"
    [ "$(sha256sum < "$KDIR/Module.symvers")" = "$SYMVERS" ] || bad="$bad Module.symvers"
    [ "$(options "$KDIR/.config")" = "$(options "$KDIR/.config.unprepared")" ] || bad="$bad .config"
    for f in $KERNEL_HEADERS; do
        [ ! -e "$KDIR/.headers.unprepared/$f" ] || diff "$KDIR/.headers.unprepared/$f" "$KDIR/$f" >&2 || bad="$bad $f"
    done
    [ -z "$bad" ] || { diff "$KDIR/.config.unprepared" "$KDIR/.config" >&2 || :; echo "KERNEL=CHANGED:$bad" >&2; exit 1; }
}

# 1. Everything the preparation needs, all missing items at once
need=$(
    for t in $TOOLS; do command -v "$t" >/dev/null || echo "MISSING=tool:$t"; done
    missing "$SOURCES"
    if [ -e "$KDIR/Kbuild" ]; then missing "$KBUILD_SOURCES"; else missing "$KERNEL_HEADERS scripts/module.lds"; fi
    links '#include <stdio.h>' '' || echo "MISSING=C library headers for gcc"
    if grep -qsE '^CONFIG_(SYSTEM_TRUSTED_KEYRING|MODULE_SIG_FORMAT)=y' "$KDIR/.config"; then
        links '#include <openssl/engine.h>' -lcrypto || echo "MISSING=OpenSSL headers and libcrypto for gcc"
    fi
)
[ -z "$need" ] || { echo "$need" >&2; echo "PREPARE=FAIL:the items above are needed first" >&2; exit 1; }

# 2. Prepare, then check every generated file at once
[ -e "$KDIR/.config.unprepared" ] || cp -p "$KDIR/.config" "$KDIR/.config.unprepared"
if [ ! -e "$KDIR/.headers.unprepared" ]; then
    mkdir -p "$KDIR/.headers.unprepared/include/generated"
    for f in $KERNEL_HEADERS; do [ ! -e "$KDIR/$f" ] || cp -p "$KDIR/$f" "$KDIR/.headers.unprepared/$f"; done
fi
SYMVERS=$(sha256sum < "$KDIR/Module.symvers")
echo "Generated files missing before the preparation: $(missing "$GENERATED" | wc -l)"
target=prepare0
[ -s "$KDIR/scripts/module.lds" ] || target=modules_prepare   # a full source tree that was never built
rc=0
make -k -C "$KDIR" $target > "$KDIR/prepare.log" 2>&1 < /dev/null || rc=$?
need=$(missing "$GENERATED")
[ "$rc" = 0 ] && [ -z "$need" ] || { cat "$KDIR/prepare.log" >&2; echo "$need" >&2; echo "PREPARE=FAIL:make rc=$rc" >&2; exit 1; }
same_kernel
echo "Compiler lines changed in the copy's .config:"
diff "$KDIR/.config.unprepared" "$KDIR/.config" | grep -E '^[<>] (# )?CONFIG_' || echo "none"
echo "PREPARE=OK:$RELEASE ($target)"

# 3. Build
mkdir "$2"
OUT=$(CDPATH= cd -- "$2" && pwd)
failed=0
build() {
    d=$OUT/$1
    mkdir -p "$d/mod"
    cp "$ROOT/$2/$3.c" "$d/mod/"
    echo "obj-m += $3.o" > "$d/mod/Makefile"
    rc=0
    make -C "$KDIR" M="$d/mod" modules > "$d/build.log" 2>&1 || rc=$?
    echo "$rc" > "$d/build.rc"
    [ "$rc" = 0 ] && [ -f "$d/mod/$3.ko" ] || { cat "$d/build.log" >&2; echo "BUILD=FAIL:$1" >&2; failed=1; return 0; }
    vm=$(modinfo -F vermagic "$d/mod/$3.ko" | sed 's/ *$//')
    [ "$vm" = "$VERMAGIC" ] || { echo "BUILD=FAIL:$1 vermagic=$vm (need: $VERMAGIC)" >&2; rm "$d/mod/$3.ko"; failed=1; return 0; }
    (cd "$d" && sha256sum "mod/$3.c" "mod/$3.ko" mod/Makefile build.log build.rc > SHA256SUMS)
    echo "BUILD=OK:$1"
}

build build-base drivers/media/i2c arducam_64mp
build build-L0 fullres/trial-L0 arducam_64mp
build build-tiles fullres/trial-tiles arducam_64mp
build build-vcm drivers/media/i2c dw9807-vcm
same_kernel
exit "$failed"

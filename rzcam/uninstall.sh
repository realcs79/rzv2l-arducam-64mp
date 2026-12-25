#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# Uninstall rzcam from /home/root/rzcam ONLY.
# Removes only known rzcam package files; preserves any user photos in the folder
# and never modifies /usr, /etc, /boot, or /home/root/rzdt-arducam64mp/.
set -eu

INSTALL_DIR='/home/root/rzcam'
DRY_RUN=0
DO_RMMOD=0

usage() {
    cat <<'EOF'
Usage:
  sh uninstall.sh [--dry-run] [--rmmod] [-h|--help]

Removes installed rzcam files under /home/root/rzcam only.
  --dry-run   Print files that would be removed without deleting them
  --rmmod     Also unload arducam_64mp via I2C unbind+rmmod if idle
              (no /tmp/rzcam.lock, link disabled, refcnt<=1); reboot required before next capture
EOF
}

die() {
    echo "rzcam-uninstall: ERROR: $*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --rmmod) DO_RMMOD=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown_option:$1" ;;
    esac
done

if [ "$DRY_RUN" = 0 ]; then
    [ "$(id -u)" = 0 ] || die not_root
fi

if [ -L "$INSTALL_DIR" ]; then
    die "refusing_symlink:$INSTALL_DIR"
fi

if [ "$DRY_RUN" = 0 ] && [ "$DO_RMMOD" = 1 ] && [ -d /sys/module/arducam_64mp ]; then
    # Check lock/link/refcnt and unload BEFORE removing files or returning ALREADY_ABSENT.
    # Never auto-delete an existing /tmp/rzcam.lock; refuse safely and print check/recovery guidance.
    _lock_held=0
    _unbound_pending=0
    cleanup_rmmod() {
        trap '' INT TERM HUP
        if [ "$_unbound_pending" = 1 ]; then
            _unbound_pending=0
            if [ -d /sys/module/arducam_64mp ]; then
                if [ -w /sys/bus/i2c/drivers/arducam_64mp/bind ] &&
                   printf '0-001a' > /sys/bus/i2c/drivers/arducam_64mp/bind 2>/dev/null; then
                    echo "RZCAM_UNINSTALL_RMMOD=REBOUND_REBOOT_REQUIRED" >&2
                else
                    echo "RZCAM_UNINSTALL_RMMOD=REBIND_FAILED_REBOOT_REQUIRED" >&2
                fi
            fi
        fi
        if [ "$_lock_held" = 1 ]; then
            rm -rf /tmp/rzcam.lock 2>/dev/null || true
            _lock_held=0
        fi
    }
    if ! mkdir /tmp/rzcam.lock 2>/dev/null; then
        echo "RZCAM_UNINSTALL_RMMOD=REFUSED_CAPTURE_LOCK_ACTIVE (/tmp/rzcam.lock; check 'cat /tmp/rzcam.lock/pid' and 'ps'; if no capture is running, reboot or remove stale lock after confirming PID is gone)" >&2
        exit 1
    fi
    _lock_held=1
    trap cleanup_rmmod 0
    trap 'cleanup_rmmod; exit 130' INT
    trap 'cleanup_rmmod; exit 143' TERM
    trap 'cleanup_rmmod; exit 129' HUP
    printf '%s\n' "$$" > /tmp/rzcam.lock/pid

    if [ -c /dev/media0 ]; then
        command -v media-ctl >/dev/null 2>&1 || {
            echo "RZCAM_UNINSTALL_RMMOD=REFUSED_MEDIA_CTL_MISSING_REBOOT_REQUIRED" >&2
            exit 1
        }
        _m_out=$(media-ctl -d /dev/media0 -p 2>/dev/null) || {
            echo "RZCAM_UNINSTALL_RMMOD=REFUSED_MEDIA_CTL_FAILED_REBOOT_REQUIRED" >&2
            exit 1
        }
        if printf '%s\n' "$_m_out" | grep -q -- '-> "CRU output":0 \[ENABLED\]'; then
            echo "RZCAM_UNINSTALL_RMMOD=REFUSED_MEDIA_LINK_ACTIVE_REBOOT_REQUIRED" >&2
            exit 1
        fi
    fi
    _refcnt=$(cat /sys/module/arducam_64mp/refcnt 2>/dev/null || echo 'UNKNOWN')
    _refcnt=$(printf '%s' "$_refcnt" | tr -d '[:space:]')
    [ -n "$_refcnt" ] || _refcnt='UNKNOWN'
    if [ "$_refcnt" = '0' ]; then
        if rmmod arducam_64mp 2>/dev/null; then
            echo "RZCAM_UNINSTALL_RMMOD=OK_REBOOT_REQUIRED_BEFORE_NEXT_CAPTURE"
        else
            echo "RZCAM_UNINSTALL_RMMOD=FAILED_REBOOT_REQUIRED (refcnt=0)" >&2
            exit 1
        fi
    elif [ "$_refcnt" = '1' ]; then
        if [ -e /sys/bus/i2c/drivers/arducam_64mp/0-001a ] && [ -w /sys/bus/i2c/drivers/arducam_64mp/unbind ]; then
            # Arm pending flag BEFORE unbind write so a signal arriving during write still triggers rebind.
            _unbound_pending=1
            if ! printf '0-001a' > /sys/bus/i2c/drivers/arducam_64mp/unbind 2>/dev/null; then
                _unbound_pending=0
            fi
        fi
        _refcnt_after=$(cat /sys/module/arducam_64mp/refcnt 2>/dev/null || echo 'UNKNOWN')
        _refcnt_after=$(printf '%s' "$_refcnt_after" | tr -d '[:space:]')
        [ -n "$_refcnt_after" ] || _refcnt_after='UNKNOWN'
        if [ "$_refcnt_after" = '0' ] && rmmod arducam_64mp 2>/dev/null; then
            _unbound_pending=0
            echo "RZCAM_UNINSTALL_RMMOD=OK_UNBOUND_REBOOT_REQUIRED_BEFORE_NEXT_CAPTURE"
        else
            echo "RZCAM_UNINSTALL_RMMOD=FAILED_REBOOT_REQUIRED (refcnt=${_refcnt_after})" >&2
            exit 1
        fi
    else
        echo "RZCAM_UNINSTALL_RMMOD=REFUSED_IN_USE_REBOOT_REQUIRED (refcnt=${_refcnt})" >&2
        exit 1
    fi
    cleanup_rmmod
    trap - 0 INT TERM HUP
fi

if [ ! -d "$INSTALL_DIR" ]; then
    echo "RZCAM_UNINSTALL=ALREADY_ABSENT dir=${INSTALL_DIR}"
    exit 0
fi

KNOWN_FILES="rzcam-still rzcam-raw rzcam-list rzcam-selftest rzcam-fulltest rzcam-common.sh rzcam_convert.py install.sh uninstall.sh prepare_upload.py README.md LICENSE .gitattributes SHA256SUMS"
OPTIONAL_SUBFILES="tiles-tools/capture_tiles.py ko-tiles/arducam_64mp.ko ko-tiles/arducam_64mp.ko.sha256 af-tools/af_focus_search.py af-tools/af_metrics.py af-tools/af_vcm.py af-tools/dw9807-vcm.ko af-tools/SHA256SUMS"

REMOVED=0
for f in $KNOWN_FILES $OPTIONAL_SUBFILES; do
    target="$INSTALL_DIR/$f"
    # Never delete through a symlinked subdirectory (its target is not ours).
    if [ "${f%/*}" != "$f" ] && [ -L "${target%/*}" ]; then continue; fi
    if [ -e "$target" ] || [ -L "$target" ]; then
        if [ "$DRY_RUN" = 1 ]; then
            echo "DRY_RUN_REMOVE=$target"
        else
            rm -f "$target"
        fi
        REMOVED=$((REMOVED + 1))
    fi
done

if [ "$DRY_RUN" = 0 ]; then
    rmdir "$INSTALL_DIR/tiles-tools" 2>/dev/null || true
    rmdir "$INSTALL_DIR/ko-tiles" 2>/dev/null || true
    rmdir "$INSTALL_DIR/af-tools" 2>/dev/null || true
fi

if [ "$DRY_RUN" = 1 ]; then
    echo "RZCAM_UNINSTALL_DRY_RUN=OK dir=${INSTALL_DIR} matched=${REMOVED}"
    exit 0
fi

if rmdir "$INSTALL_DIR" 2>/dev/null; then
    echo "RZCAM_UNINSTALL=OK dir_removed=${INSTALL_DIR} files_removed=${REMOVED}"
else
    echo "RZCAM_UNINSTALL=OK dir_kept_extra_user_files_remain=${INSTALL_DIR} files_removed=${REMOVED}"
fi

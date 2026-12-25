#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# Clean-boot user runner for Arducam 64MP multi-ROI tile capture.
# Verifies KO SHA256, vermagic, fullres_tiles_mode marker, and ELF
# .note.gnu.build-id (plus srcversion when present on both sides).
# Never mixes with baseline KO (b065dbb1) or live-replaces a loaded module.
set -eu
umask 077
export PYTHONDONTWRITEBYTECODE=1

STOP_EMITTED=0
CAPTURE_OK=0
INSMOD_ATTEMPTED=0
SIGNAL_HANDLED=0
FINISH_DONE=0
CHILD=''
BUILD_ID_STATUS='not_checked'

stop() {
    STOP_EMITTED=1
    echo "TILES_RESULT=STOP:$*"
    exit 1
}

if [ "$#" -lt 2 ] || [ "$#" -gt 6 ]; then
    stop "usage: run-tiles-capture.sh <ko_path> <ko_sha256> [layout=probe-bottom|probe-h3504|calib-3|4x2|4x2-doc|4x4] [exposure=936] [gain=0] [skip=3]"
fi

KO_PATH="$1"
KO_SHA="$2"
LAYOUT="${3:-4x2}"
EXPOSURE="${4:-936}"
GAIN="${5:-0}"
SKIP="${6:-3}"

[ "$(id -u)" = 0 ] || stop not_root
[ "$(uname -r)" = '5.10.175-cip29-gc197622df5' ] || stop kernel_mismatch

case "$LAYOUT" in
    probe-bottom|probe-h3504|calib-3|4x2|4x2-doc|4x4) ;;
    *) stop "unsupported_layout:$LAYOUT" ;;
esac

for _pair in "exposure:$EXPOSURE" "gain:$GAIN" "skip:$SKIP"; do
    _k=${_pair%%:*}; _v=${_pair#*:}
    case "$_v" in
        ''|*[!0-9]*|0?*) stop "invalid_${_k}:${_v}" ;;
    esac
done

[ ! -d /sys/module/arducam_64mp ] || stop clean_boot_unloaded_module_required
[ ! -e /dev/video0 ] || stop preexisting_video_node

for tool in python3 insmod modinfo media-ctl v4l2-ctl timeout sha256sum mktemp awk rm mv cat dmesg grep tr; do
    command -v "$tool" >/dev/null 2>&1 || stop "missing:$tool"
done

[ -f "$KO_PATH" ] || stop ko_missing
ACTUAL_SHA=$(sha256sum "$KO_PATH") || stop ko_hash_cmd
[ "${ACTUAL_SHA%% *}" = "$KO_SHA" ] || stop ko_sha256_mismatch

VERMAGIC=$(modinfo -F vermagic "$KO_PATH") || stop modinfo_vermagic
[ "$VERMAGIC" = '5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64' ] || stop vermagic_mismatch

modinfo -F parm "$KO_PATH" | grep -q 'fullres_tiles_mode:' || stop ko_missing_fullres_tiles_mode_marker

D=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || stop script_dir
[ -f "$D/capture_tiles.py" ] || stop capture_tiles_missing

# Extract ELF .note.gnu.build-id (this kernel tree omits srcversion)
KO_BUILD_ID=$(python3 "$D/capture_tiles.py" show-build-id "$KO_PATH") || stop ko_missing_gnu_build_id
[ -n "$KO_BUILD_ID" ] || stop ko_missing_gnu_build_id
KO_SRCV=$(modinfo -F srcversion "$KO_PATH" 2>/dev/null | tr -d '[:space:]' || true)

python3 "$D/capture_tiles.py" preflight --layout "$LAYOUT" || stop preflight_failed

T=$(mktemp -d /tmp/fullres-tiles.XXXXXX) || stop mktemp
echo "TILES_DIR=$T"

hash_evidence() {
    (
        cd "$T" || return 1
        rm -f SHA256SUMS SHA256SUMS.tmp || return 1
        count=0
        for f in * .[!.]* ..?*; do
            [ -e "$f" ] || [ -L "$f" ] || continue
            case "$f" in SHA256SUMS|SHA256SUMS.tmp) continue ;; esac
            [ -f "$f" ] && [ ! -L "$f" ] || return 1
            sha256sum "./$f" >> SHA256SUMS.tmp || return 1
            count=$((count + 1))
        done
        [ "$count" -gt 0 ] || return 1
        lines=$(awk 'END {print NR}' SHA256SUMS.tmp) || return 1
        [ "$lines" = "$count" ] || return 1
        mv SHA256SUMS.tmp SHA256SUMS || return 1
        sha256sum -c SHA256SUMS >/dev/null || return 1
    ) || {
        [ -d "$T" ] && rm -f "$T/SHA256SUMS.tmp" "$T/SHA256SUMS" 2>/dev/null || true
        return 1
    }
}

finish() {
    rc=$?
    trap - 0
    trap '' INT TERM HUP
    if [ "$FINISH_DONE" = 1 ]; then return 0; fi
    FINISH_DONE=1
    set +e
    evidence_ok=1
    hash_ok=0
    capture_outcome=''

    if [ -d "$T" ] && [ ! -s "$T/dmesg-on-exit.txt" ] && [ ! -s "$T/manifest.json" ]; then
        dmesg > "$T/dmesg-on-exit.txt" 2>&1 || true
    fi

    if [ "$rc" = 0 ] && [ "$CAPTURE_OK" = 1 ]; then
        for req in loaded-ko.txt dmesg-pre-insmod.txt dmesg-post-insmod.txt build-id-check.log run.log media-before.txt media-after.txt manifest.json capture-summary.json capture-outcome.txt; do
            if [ ! -f "$T/$req" ] || [ -L "$T/$req" ] || [ ! -s "$T/$req" ]; then
                evidence_ok=0
                echo "TILES_EVIDENCE_MISSING=$req"
            fi
        done
        if [ "$evidence_ok" = 1 ]; then
            capture_outcome=$(cat "$T/capture-outcome.txt" 2>/dev/null || true)
            case "$capture_outcome" in
                clean_capture|retried_but_captured|captured_after_retry_exhausted) ;;
                *) evidence_ok=0; echo "TILES_INVALID_OUTCOME=$capture_outcome" ;;
            esac
        fi
        if [ "$evidence_ok" != 1 ]; then
            rc=1
            STOP_EMITTED=1
            echo "TILES_RESULT=STOP:missing_required_evidence_retain_directory:$T"
        fi
    fi

    if hash_evidence; then
        hash_ok=1
        if [ "$rc" = 0 ] && [ "$CAPTURE_OK" = 1 ] && [ "$evidence_ok" = 1 ]; then
            echo TILES_EVIDENCE_HASH=OK
        else
            echo TILES_EVIDENCE_HASH=PARTIAL_EVIDENCE_HASHED
        fi
    else
        echo TILES_EVIDENCE_HASH=FAILED_RETAIN_DIRECTORY
        if [ "$rc" = 0 ]; then rc=1; fi
        STOP_EMITTED=1
        echo "TILES_RESULT=STOP:evidence_hash_failed_retain_directory:$T"
    fi

    if [ "$rc" = 0 ] && [ "$CAPTURE_OK" = 1 ] && [ "$evidence_ok" = 1 ] && [ "$hash_ok" = 1 ]; then
        echo "TILES_BUILD_ID_VERIFICATION=$BUILD_ID_STATUS"
        if [ "$capture_outcome" = captured_after_retry_exhausted ]; then
            echo TILES_RESULT=CAPTURED_AFTER_CRU_RETRY_EXHAUSTED_USER_DECISION_REQUIRED
        elif [ "$capture_outcome" = retried_but_captured ]; then
            echo TILES_RESULT=CAPTURED_AFTER_CRU_RETRY_VERIFY_REGISTRATION_REQUIRED
        else
            echo TILES_RESULT=CAPTURED_VERIFY_REGISTRATION_REQUIRED
        fi
        echo TILES_CLEANUP=MODULE_AND_FORMATS_RETAINED_USER_REBOOT_REQUIRED
    else
        if [ "$rc" = 0 ]; then rc=1; fi
        if [ "$STOP_EMITTED" = 0 ]; then
            echo "TILES_RESULT=STOP:capture_incomplete_collect_logs_then_user_reboot:$T"
        fi
        if [ "$INSMOD_ATTEMPTED" = 1 ]; then
            echo TILES_CLEANUP=USER_REBOOT_REQUIRED_NO_LIVE_UNBIND_RMMOD_RETRY
        else
            echo TILES_CLEANUP=PRE_INSMOD_NO_MODULE_LOADED
        fi
    fi
    exit "$rc"
}

on_signal() {
    sig_rc=$1
    trap '' INT TERM HUP
    if [ "$SIGNAL_HANDLED" = 1 ]; then return 0; fi
    SIGNAL_HANDLED=1
    if [ -n "$CHILD" ]; then
        kill -TERM "$CHILD" 2>/dev/null || true
        wait "$CHILD" 2>/dev/null || true
        CHILD=''
    fi
    exit "$sig_rc"
}

trap finish 0
trap 'on_signal 130' INT
trap 'on_signal 143' TERM
trap 'on_signal 129' HUP

printf '%s\n' \
    "KO=$KO_PATH" \
    "KO_SHA256=$KO_SHA" \
    "KO_BUILD_ID=$KO_BUILD_ID" \
    "KO_SRCVERSION=${KO_SRCV:-none}" \
    "LAYOUT=$LAYOUT" \
    "EXPOSURE=$EXPOSURE" \
    "GAIN=$GAIN" \
    "SKIP=$SKIP" > "$T/loaded-ko.txt"

dmesg > "$T/dmesg-pre-insmod.txt" || stop "dmesg_pre_insmod_failed:$T"
INSMOD_ATTEMPTED=1
insmod_rc=0
insmod "$KO_PATH" > "$T/insmod.log" 2>&1 || insmod_rc=$?
dmesg > "$T/dmesg-post-insmod.txt" 2>&1 || true
if [ "$insmod_rc" != 0 ]; then
    cat "$T/insmod.log" || true
    stop "insmod_failed_no_live_retry:$T"
fi

# Confirm loaded module identity via fullres_tiles_mode marker + ELF .note.gnu.build-id
[ "$(cat /sys/module/arducam_64mp/parameters/fullres_tiles_mode 2>/dev/null || true)" = 1 ] || stop "loaded_marker_mismatch:$T"
bid_rc=0
python3 "$D/capture_tiles.py" check-build-id \
    "$KO_PATH" /sys/module/arducam_64mp/notes/.note.gnu.build-id > "$T/build-id-check.log" 2>&1 || bid_rc=$?
ALLOW_MISSING_SYSFS_FLAG=''
if [ "$bid_rc" -eq 0 ]; then
    BUILD_ID_STATUS='verified_sysfs_note'
elif [ "$bid_rc" -eq 1 ]; then
    cat "$T/build-id-check.log" || true
    stop "loaded_build_id_mismatch_rc_1:$T"
elif [ "$bid_rc" -eq 2 ]; then
    BUILD_ID_STATUS='unverified_sysfs_notes_unavailable'
    ALLOW_MISSING_SYSFS_FLAG='--allow-missing-sysfs-build-id'
    printf 'WARNING: sysfs .note.gnu.build-id unavailable; continuing based on clean-boot insmod SHA256 + fullres_tiles_mode=1 (build-id unverified)\n' >> "$T/build-id-check.log"
    echo "TILES_BUILD_ID_VERIFICATION=UNVERIFIED_SYSFS_NOTES_UNAVAILABLE"
else
    cat "$T/build-id-check.log" || true
    stop "loaded_build_id_check_failed_rc_${bid_rc}:$T"
fi

# Optional extra check if srcversion exists on both KO and sysfs
if [ -n "$KO_SRCV" ] && [ -r /sys/module/arducam_64mp/srcversion ]; then
    LIVE_SRCV=$(tr -d '[:space:]' < /sys/module/arducam_64mp/srcversion 2>/dev/null || true)
    if [ -n "$LIVE_SRCV" ] && [ "$LIVE_SRCV" != "$KO_SRCV" ]; then
        stop "loaded_srcversion_mismatch:live=${LIVE_SRCV}_expected=${KO_SRCV}:$T"
    fi
fi

child_rc=0
# shellcheck disable=SC2086
python3 "$D/capture_tiles.py" capture "$T" \
    --layout "$LAYOUT" \
    --exposure "$EXPOSURE" \
    --gain "$GAIN" \
    --skip "$SKIP" \
    --ko-path "$KO_PATH" \
    --ko-build-id "$KO_BUILD_ID" \
    --ko-srcversion "$KO_SRCV" \
    $ALLOW_MISSING_SYSFS_FLAG > "$T/run.log" 2>&1 &
CHILD=$!
wait "$CHILD" || child_rc=$?
CHILD=''
cat "$T/run.log" || true
if [ "$child_rc" != 0 ]; then
    stop "tile_capture_failed_collect_logs_then_user_reboot:$T"
fi
CAPTURE_OK=1

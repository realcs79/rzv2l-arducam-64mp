#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# Shared library for rzcam-still and rzcam-raw on Avnet RZBoard V2L.
# POSIX sh only (BusyBox/ash/dash compatible). Sourced by rzcam-still / rzcam-raw.
#
# Verified hardware/driver baseline (no kernel/DT/KO modifications):
#   - Kernel    : 5.10.175-cip29-gc197622df5
#   - Overlay   : arducam64mp-rzboard-gpio-confirmed.dtbo (f66a9e86)
#   - Sensor KO : /home/root/rzdt-arducam64mp/ko-d4b5c6ad/arducam_64mp.ko (b065dbb1)
#                 (public users with a self-built KO may set both RZCAM_KO and RZCAM_KO_SHA)
#   - CRU limits: max_width=2800, max_height=4096 (rzg2l-core.c:633-637, rzg2l-v4l2.c:205-206)
#   - CRU retry : ~500 ms no-signal startup retry (rzg2l-dma.c:1278-1317); frame period capped at 350 ms
#   - Sensor    : arducam_64mp.c:51,69-96,1160-1270,1505-1545,1765-1878

RZCAM_KERNEL_REL='5.10.175-cip29-gc197622df5'
RZCAM_DEFAULT_KO='/home/root/rzdt-arducam64mp/ko-d4b5c6ad/arducam_64mp.ko'
RZCAM_DEFAULT_KO_SHA='b065dbb168e8a68f9a844233c6612ad90fc298e92b9aa47842420bdff181bb20'
RZCAM_DEFAULT_L0_KO_SHA='51a9f9c37e7e1f63049bf1d6d8a7e3e0a064b085b35a83bc78d2163fda23c7b8'
RZCAM_DEFAULT_TILES_KO='/home/root/rzcam/ko-tiles/arducam_64mp.ko'
RZCAM_KO_VERMAGIC='5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64'
RZCAM_REQUIRES_KO='baseline'
RZCAM_DEFAULT_VCM_KO_SHA='908376bf691ecf37ec59e6ed48ae2464d3c854854086f5c92431a967b3586ec9'
# Focus (rzcam-still --lens-position / --autofocus only)
RZCAM_FOCUS=''
RZCAM_NEED_VCM=''
RZCAM_LENS_NOTE=''
RZCAM_LENS_POSITION=''
AF_TOOLS=''

if [ -n "${RZCAM_KO:-}" ]; then
    if [ -z "${RZCAM_KO_SHA:-}" ]; then
        echo "rzcam: ERROR: custom_RZCAM_KO_requires_explicit_64hex_RZCAM_KO_SHA" >&2
        exit 1
    fi
else
    RZCAM_KO="$RZCAM_DEFAULT_KO"
    RZCAM_KO_SHA="${RZCAM_KO_SHA:-$RZCAM_DEFAULT_KO_SHA}"
fi

RZCAM_CRU_MAX_W=2800
RZCAM_CRU_MAX_H=4096
RZCAM_MAX_FRAME_MS=350
RZCAM_HW_SLOTS=4
RZCAM_MMAP_BUFS=8

RZCAM_DEFAULT_EXPOSURE=1200
RZCAM_DEFAULT_GAIN=896
RZCAM_DEFAULT_TILES_EXPOSURE=1200
RZCAM_DEFAULT_TILES_GAIN=640
RZCAM_DEFAULT_SKIP=3
RZCAM_DEFAULT_LMX='-14,-15,-13,2064,1088,1746'
RZCAM_DEFAULT_QUALITY=92
RZCAM_DEFAULT_GAMMA='2.2'

RZCAM_EXPOSURE_MIN=9
RZCAM_EXPOSURE_OFFSET=48
RZCAM_FRAME_LENGTH_MAX=65535
RZCAM_AGAIN_MAX=1008
RZCAM_DGAIN_DEFAULT=256
RZCAM_PIXEL_RATE_BUS=182400000
RZCAM_SENSOR_CLK_HZ=900000000

RZCAM_LOCK_DIR='/tmp/rzcam.lock'
RZCAM_LOCK_HELD=0
RZCAM_LINK_ENABLED=0
RZCAM_UNBOUND_PENDING=0
RZCAM_WORK=''
RZCAM_CHILD=''
RZCAM_FINISH_DONE=0
RZCAM_SIGNAL_HANDLED=0
RZCAM_LOADED_HERE=0
RZCAM_VID_DEV=''
RZCAM_SENS_DEV=''

rzcam_die() {
    echo "rzcam: ERROR: $*" >&2
    exit 1
}

rzcam_sha() {
    sha256sum "$1" | cut -d ' ' -f1
}

rzcam_prop_hex() {
    od -An -tx1 "$1" | tr -d '[:space:]'
}

rzcam_check_uint() {
    case "$2" in
        ''|*[!0-9]*|0?*) rzcam_die "invalid_${1}:$2" ;;
    esac
}

rzcam_check_sint() {
    case "$2" in
        ''|'-') rzcam_die "invalid_${1}:$2" ;;
        -*)
            _rest=${2#-}
            case "$_rest" in
                ''|*[!0-9]*|0?*) rzcam_die "invalid_${1}:$2" ;;
            esac
            ;;
        0?*|*[!0-9]*) rzcam_die "invalid_${1}:$2" ;;
    esac
}

rzcam_check_output_path() {
    _label="$1"
    _path="$2"
    [ -n "$_path" ] || rzcam_die "${_label}_path_empty"
    case "$_path" in
        */) rzcam_die "${_label}_path_is_directory:${_path}" ;;
    esac
    [ ! -d "$_path" ] || rzcam_die "${_label}_path_is_directory:${_path}"
    _parent=$(dirname -- "$_path")
    [ -d "$_parent" ] || rzcam_die "${_label}_parent_dir_missing:${_parent}"
}

rzcam_check_gamma() {
    _g="$1"
    # Validate positive finite decimal float before touching hardware or insmod.
    awk -v g="$_g" 'BEGIN {
        if (g !~ /^[0-9]+(\.[0-9]+)?$/) exit 1;
        if ((g + 0) <= 0 || (g + 0) > 10) exit 1;
        exit 0;
    }' || rzcam_die "invalid_gamma_must_be_in_0_to_10:${_g}"
}

rzcam_check_ko_sha_format() {
    case "$RZCAM_KO_SHA" in
        *[!0-9a-f]*) rzcam_die "invalid_RZCAM_KO_SHA_format" ;;
    esac
    if [ "${#RZCAM_KO_SHA}" -ne 64 ]; then
        rzcam_die "invalid_RZCAM_KO_SHA_length"
    fi
}

# Resolve mode/width/height strictly against arducam_64mp.c:1160-1270 & CRU max_width=2800.
# Sets: RZCAM_MODE_ID, RZCAM_W, RZCAM_H, RZCAM_LLP, RZCAM_VBLANK_MIN, RZCAM_HBLANK, RZCAM_MODE_STATUS
rzcam_resolve_mode() {
    _mode="$1"
    _w="$2"
    _h="$3"

    if [ -n "$_mode" ] && { [ -n "$_w" ] || [ -n "$_h" ]; }; then
        rzcam_die "use_either_mode_or_width_height_not_both"
    fi
    if [ -n "$_w" ] && [ -z "$_h" ]; then
        rzcam_die "width_requires_height"
    fi
    if [ -z "$_w" ] && [ -n "$_h" ]; then
        rzcam_die "height_requires_width"
    fi

    if [ -n "$_w" ]; then
        rzcam_check_uint width "$_w"
        rzcam_check_uint height "$_h"
        _key="${_w}x${_h}"
    elif [ -n "$_mode" ]; then
        _key=$(printf '%s' "$_mode" | tr '[:upper:]' '[:lower:]')
    else
        _key='full4x4'
    fi

    case "$_key" in
        full4x4|4mp|full|2312x1736)
            RZCAM_MODE_ID='full4x4'
            RZCAM_W=2312
            RZCAM_H=1736
            RZCAM_LLP=13152
            RZCAM_VBLANK_MIN=545
            RZCAM_HBLANK=10840
            RZCAM_MODE_STATUS='verified'
            ;;
        1080p|fhd|1920x1080)
            RZCAM_MODE_ID='1080p'
            RZCAM_W=1920
            RZCAM_H=1080
            RZCAM_LLP=10723
            RZCAM_VBLANK_MIN=318
            RZCAM_HBLANK=8803
            RZCAM_MODE_STATUS='verified'
            ;;
        720p|hd|1280x720)
            RZCAM_MODE_ID='720p'
            RZCAM_W=1280
            RZCAM_H=720
            RZCAM_LLP=7620
            RZCAM_VBLANK_MIN=264
            RZCAM_HBLANK=6340
            RZCAM_MODE_STATUS='verified'
            RZCAM_REQUIRES_KO='baseline'
            ;;
        roi-l0|l0|2288x1736)
            # Experimental unbinned 1:1 crop (left=0, top=0) on separate clean-boot L0 KO (51a9f9c3).
            # Measured RAW10 4 frames @ 2.7375 fps (365.3 ms) on the board.
            RZCAM_MODE_ID='roi-l0'
            RZCAM_W=2288
            RZCAM_H=1736
            RZCAM_LLP=46770
            RZCAM_VBLANK_MIN=5294
            RZCAM_HBLANK=44482
            RZCAM_MODE_STATUS='experimental_separate_ko_l0_raw10_measured_spatial_unvalidated'
            RZCAM_REQUIRES_KO='l0'
            ;;
        64mp|9152x6944|9248x6944|16mp|4624x3472|4k|uhd|3840x2160)
            rzcam_die "unsupported_mode_${_key}:exceeds_cru_max_width_${RZCAM_CRU_MAX_W}_see_rzcam-list"
            ;;
        *)
            if [ -n "$_w" ] && [ "$_w" -gt "$RZCAM_CRU_MAX_W" ]; then
                rzcam_die "width_${_w}_exceeds_cru_max_width_${RZCAM_CRU_MAX_W}_see_rzcam-list"
            fi
            rzcam_die "unsupported_resolution_or_mode:${_key}_supported_2312x1736_1920x1080_1280x720_see_rzcam-list"
            ;;
    esac

    RZCAM_BPL=$((RZCAM_W * 2))
    RZCAM_SIZEIMAGE=$((RZCAM_BPL * RZCAM_H))
}

# Validate exposure, gain, skip, vblank and enforce <=350 ms frame period (below CRU ~500 ms retry).
# Sets: RZCAM_VBLANK, RZCAM_FRAME_MS, RZCAM_CAP_TIMEOUT
rzcam_resolve_timing() {
    _exp="$1"
    _gain="$2"
    _skip="$3"
    _vblank_in="$4"

    rzcam_check_uint exposure "$_exp"
    if [ "$RZCAM_REQUIRES_KO" = 'l0' ]; then
        # L0 KO fixes frame_length=7030 (vblank=5294, ~365.3 ms measured on the board).
        _exp_safe_max=$((RZCAM_H + RZCAM_VBLANK_MIN - RZCAM_EXPOSURE_OFFSET))
        _vb_safe_max="$RZCAM_VBLANK_MIN"
    else
        # Max VMAX for 350 ms frame period: floor(350 * 900000 / LLP), capped at 65535 (0xffff).
        _vmax_350=$(( (RZCAM_MAX_FRAME_MS * 900000) / RZCAM_LLP ))
        if [ "$_vmax_350" -gt "$RZCAM_FRAME_LENGTH_MAX" ]; then
            _vmax_350="$RZCAM_FRAME_LENGTH_MAX"
        fi
        _exp_safe_max=$((_vmax_350 - RZCAM_EXPOSURE_OFFSET))
        _vb_safe_max=$((_vmax_350 - RZCAM_H))
    fi

    if [ "$_exp" -lt "$RZCAM_EXPOSURE_MIN" ] || [ "$_exp" -gt "$_exp_safe_max" ]; then
        rzcam_die "exposure_out_of_range_${RZCAM_EXPOSURE_MIN}_to_${_exp_safe_max}_for_${RZCAM_W}x${RZCAM_H}_cru_350ms_guard:${_exp}"
    fi

    rzcam_check_uint gain "$_gain"
    if [ "$_gain" -lt 0 ] || [ "$_gain" -gt "$RZCAM_AGAIN_MAX" ]; then
        rzcam_die "gain_out_of_range_0_to_${RZCAM_AGAIN_MAX}:${_gain}"
    fi

    rzcam_check_uint skip "$_skip"
    if [ "$_skip" -lt 0 ] || [ "$_skip" -gt 30 ]; then
        rzcam_die "skip_out_of_range_0_to_30:${_skip}"
    fi

    _vb_req=$((_exp + RZCAM_EXPOSURE_OFFSET - RZCAM_H))
    if [ "$_vb_req" -lt "$RZCAM_VBLANK_MIN" ]; then
        _vb_req="$RZCAM_VBLANK_MIN"
    fi

    if [ -n "$_vblank_in" ]; then
        rzcam_check_uint vblank "$_vblank_in"
        if [ "$_vblank_in" -lt "$RZCAM_VBLANK_MIN" ] || [ "$_vblank_in" -gt "$_vb_safe_max" ]; then
            rzcam_die "vblank_out_of_range_${RZCAM_VBLANK_MIN}_to_${_vb_safe_max}_for_${RZCAM_W}x${RZCAM_H}_cru_350ms_guard:${_vblank_in}"
        fi
        _exp_max_for_vb=$((RZCAM_H + _vblank_in - RZCAM_EXPOSURE_OFFSET))
        if [ "$_exp" -gt "$_exp_max_for_vb" ]; then
            rzcam_die "exposure_${_exp}_exceeds_max_${_exp_max_for_vb}_for_vblank_${_vblank_in}_need_vblank_ge_${_vb_req}"
        fi
        RZCAM_VBLANK="$_vblank_in"
    else
        RZCAM_VBLANK="$_vb_req"
    fi

    _vmax=$((RZCAM_H + RZCAM_VBLANK))
    # 900 MHz internal timing clock -> 900,000 cycles per ms (arducam_64mp.c:51)
    RZCAM_FRAME_MS=$(( (RZCAM_LLP * _vmax + 899999) / 900000 ))
    if [ "$RZCAM_FRAME_MS" -lt 1 ]; then RZCAM_FRAME_MS=1; fi
    RZCAM_CAP_TIMEOUT=$(( ((_skip + 4) * RZCAM_FRAME_MS) / 1000 + 25 ))
    if [ "$RZCAM_CAP_TIMEOUT" -lt 25 ]; then RZCAM_CAP_TIMEOUT=25; fi
    if [ "$RZCAM_CAP_TIMEOUT" -gt 120 ]; then RZCAM_CAP_TIMEOUT=120; fi
}

# Parse LMX spec ROF,GOF,BOF,RR,GG,BB
rzcam_parse_lmx() {
    _spec="$1"
    _old_ifs="$IFS"
    IFS=','
    set -- $_spec
    IFS="$_old_ifs"
    [ "$#" -eq 6 ] || rzcam_die "lmx_requires_6_values_ROF,GOF,BOF,RR,GG,BB:${_spec}"
    RZCAM_LMX_ROF="$1"
    RZCAM_LMX_GOF="$2"
    RZCAM_LMX_BOF="$3"
    RZCAM_LMX_RR="$4"
    RZCAM_LMX_GG="$5"
    RZCAM_LMX_BB="$6"
    for _p in "rof:$RZCAM_LMX_ROF" "gof:$RZCAM_LMX_GOF" "bof:$RZCAM_LMX_BOF"; do
        _k=${_p%%:*}; _v=${_p#*:}
        rzcam_check_sint "$_k" "$_v"
        [ "$_v" -ge -128 ] && [ "$_v" -le 127 ] || rzcam_die "lmx_${_k}_out_of_range_-128_to_127:${_v}"
    done
    for _p in "rr:$RZCAM_LMX_RR" "gg:$RZCAM_LMX_GG" "bb:$RZCAM_LMX_BB"; do
        _k=${_p%%:*}; _v=${_p#*:}
        rzcam_check_sint "$_k" "$_v"
        [ "$_v" -ge -4096 ] && [ "$_v" -le 4095 ] || rzcam_die "lmx_${_k}_out_of_range_-4096_to_4095:${_v}"
    done
}

rzcam_acquire_lock() {
    if mkdir "$RZCAM_LOCK_DIR" 2>/dev/null; then
        printf '%s\n' "$$" > "$RZCAM_LOCK_DIR/pid"
        RZCAM_LOCK_HELD=1
        return 0
    fi
    # Grace wait once in case a concurrent creator just ran mkdir and is writing pid.
    if [ ! -f "$RZCAM_LOCK_DIR/pid" ]; then
        sleep 1
    fi
    if [ -f "$RZCAM_LOCK_DIR/pid" ]; then
        _old_pid=$(cat "$RZCAM_LOCK_DIR/pid" 2>/dev/null || true)
        case "$_old_pid" in
            ''|*[!0-9]*) ;;
            *)
                if kill -0 "$_old_pid" 2>/dev/null; then
                    rzcam_die "another_rzcam_process_is_running_pid:${_old_pid}"
                fi
                ;;
        esac
    fi
    # Stale lock (dead PID or abandoned empty dir after grace period): recover once.
    rm -rf "$RZCAM_LOCK_DIR" 2>/dev/null || true
    if mkdir "$RZCAM_LOCK_DIR" 2>/dev/null; then
        printf '%s\n' "$$" > "$RZCAM_LOCK_DIR/pid"
        RZCAM_LOCK_HELD=1
        return 0
    fi
    rzcam_die "cannot_acquire_lock:${RZCAM_LOCK_DIR}"
}

rzcam_release_lock() {
    if [ "$RZCAM_LOCK_HELD" = 1 ]; then
        rm -rf "$RZCAM_LOCK_DIR" 2>/dev/null || true
        RZCAM_LOCK_HELD=0
    fi
}

rzcam_disable_link() {
    if [ "$RZCAM_LINK_ENABLED" = 1 ]; then
        media-ctl -d /dev/media0 -l \
            "'rzg2l_csi2 10830400.csi2':1 -> 'CRU output':0 [0]" >/dev/null 2>&1 || return 1
        RZCAM_LINK_ENABLED=0
        if [ -n "$RZCAM_WORK" ] && [ -d "$RZCAM_WORK" ]; then
            media-ctl -d /dev/media0 -p > "$RZCAM_WORK/media-after.txt" 2>&1 || return 1
            grep -q -- '-> "CRU output":0 \[ENABLED\]' "$RZCAM_WORK/media-after.txt" && return 1
        fi
    fi
    return 0
}

rzcam_rebind_if_needed() {
    if [ "$RZCAM_UNBOUND_PENDING" = 1 ]; then
        RZCAM_UNBOUND_PENDING=0
        if [ -d /sys/module/arducam_64mp ]; then
            if [ -w /sys/bus/i2c/drivers/arducam_64mp/bind ] &&
               printf '0-001a' > /sys/bus/i2c/drivers/arducam_64mp/bind 2>/dev/null; then
                echo "rzcam: WARNING: re-bound 0-001a after interrupted/failed rmmod; reboot required before next capture" >&2
            else
                echo "rzcam: WARNING: sensor 0-001a could not be re-bound; reboot required to recover" >&2
            fi
        fi
    fi
}

rzcam_cleanup() {
    _rc=$?
    trap - 0
    trap '' INT TERM HUP
    if [ "$RZCAM_FINISH_DONE" = 1 ]; then
        return 0
    fi
    RZCAM_FINISH_DONE=1
    set +e
    if [ -n "$RZCAM_CHILD" ]; then
        kill -TERM "$RZCAM_CHILD" 2>/dev/null || true
        wait "$RZCAM_CHILD" 2>/dev/null || true
        RZCAM_CHILD=''
    fi
    rzcam_rebind_if_needed
    if ! rzcam_disable_link; then
        echo "rzcam: WARNING: failed to disable media link" >&2
        if [ "$_rc" = 0 ]; then _rc=1; fi
    fi
    if [ -n "$RZCAM_WORK" ] && [ -d "$RZCAM_WORK" ]; then
        if [ "$_rc" = 0 ]; then
            rm -rf "$RZCAM_WORK" 2>/dev/null || true
        else
            echo "rzcam: diagnostics preserved at $RZCAM_WORK" >&2
        fi
    fi
    rzcam_release_lock
    exit "$_rc"
}

rzcam_on_signal() {
    _sig_rc=$1
    trap '' INT TERM HUP
    if [ "$RZCAM_SIGNAL_HANDLED" = 1 ]; then
        return 0
    fi
    RZCAM_SIGNAL_HANDLED=1
    if [ -n "$RZCAM_CHILD" ]; then
        kill -TERM "$RZCAM_CHILD" 2>/dev/null || true
        wait "$RZCAM_CHILD" 2>/dev/null || true
        RZCAM_CHILD=''
    fi
    exit "$_sig_rc"
}

rzcam_install_traps() {
    trap rzcam_cleanup 0
    trap 'rzcam_on_signal 130' INT
    trap 'rzcam_on_signal 143' TERM
    trap 'rzcam_on_signal 129' HUP
}

rzcam_check_overlay() {
    _dt=/proc/device-tree
    [ -d "$_dt" ] || rzcam_die device_tree_unavailable
    if [ -n "$RZCAM_FOCUS" ] && [ ! -e "$_dt/soc/i2c@10058000/arducam_64mp@1a/lens-focus" ]; then
        rzcam_die focus_options_require_af_overlay_boot
    fi
    _vana="$_dt/arducam-vana-regulator"
    [ -e "$_vana/compatible" ] &&
        [ "$(tr -d '\000' < "$_vana/compatible")" = regulator-fixed ] ||
        rzcam_die confirmed_overlay_f66a9e86_not_active
    for _n in arducam-vdig-dummy arducam-vddl-dummy; do
        [ -e "$_dt/$_n/compatible" ] &&
            [ "$(tr -d '\000' < "$_dt/$_n/compatible")" = regulator-fixed ] ||
            rzcam_die confirmed_overlay_f66a9e86_not_active
    done
    _sensor="$_dt/soc/i2c@10058000/arducam_64mp@1a"
    [ -e "$_sensor/VANA-supply" ] && [ -e "$_sensor/VDIG-supply" ] &&
        [ -e "$_sensor/VDDL-supply" ] || rzcam_die confirmed_overlay_f66a9e86_not_active
    if [ -e "$_sensor/lens-focus" ]; then
        # With lens-focus the sensor driver waits for the VCM driver, so load that first even without focus options.
        RZCAM_NEED_VCM=1
        [ -n "$RZCAM_FOCUS" ] || RZCAM_LENS_NOTE=vcm_driver_loaded_lens_not_held
    fi

    _pinctrl_ph=$(rzcam_prop_hex "$_dt/soc/pinctrl@11030000/phandle") || rzcam_die pinctrl_phandle_unreadable
    _gpio_hex=$(rzcam_prop_hex "$_vana/gpio") || rzcam_die vana_gpio_unreadable
    case "$_gpio_hex" in
        "${_pinctrl_ph}0000001000000000") ;;
        *) rzcam_die confirmed_overlay_gpio_value_mismatch ;;
    esac
    [ -e "$_vana/enable-active-high" ] || rzcam_die confirmed_overlay_polarity_mismatch
    for _pair in "VANA-supply:$_vana" \
                 "VDIG-supply:$_dt/arducam-vdig-dummy" \
                 "VDDL-supply:$_dt/arducam-vddl-dummy"; do
        _pname=${_pair%%:*}
        _ptgt=${_pair#*:}
        [ "$(rzcam_prop_hex "$_sensor/$_pname")" = "$(rzcam_prop_hex "$_ptgt/phandle")" ] ||
            rzcam_die "confirmed_overlay_${_pname}_phandle_mismatch"
    done
    [ ! -e "$_vana/regulator-min-microvolt" ] &&
        [ ! -e "$_vana/regulator-max-microvolt" ] ||
        rzcam_die unexpected_regulator_voltage_claim
}

# Locate the af-rzcam tools and verify the VCM KO file. No hardware access.
rzcam_find_af_tools() {
    AF_TOOLS="${RZCAM_AF_TOOLS_DIR:-}"
    if [ -z "$AF_TOOLS" ]; then
        AF_TOOLS="$SCRIPT_DIR/af-tools"
        if [ ! -d "$AF_TOOLS" ] && [ -d "$SCRIPT_DIR/../af-rzcam" ]; then
            AF_TOOLS="$SCRIPT_DIR/../af-rzcam"
        fi
    fi
    RZCAM_VCM_KO="${RZCAM_VCM_KO:-$AF_TOOLS/dw9807-vcm.ko}"
    for _f in "$AF_TOOLS/af_focus_search.py" "$AF_TOOLS/af_metrics.py" "$AF_TOOLS/af_vcm.py" "$RZCAM_VCM_KO"; do
        [ -f "$_f" ] || rzcam_die "missing_af_tools:$_f"
    done
    [ "$(rzcam_sha "$RZCAM_VCM_KO")" = "${RZCAM_VCM_KO_SHA:-$RZCAM_DEFAULT_VCM_KO_SHA}" ] || rzcam_die vcm_ko_sha256_mismatch
    [ "$(modinfo -F vermagic "$RZCAM_VCM_KO")" = "$RZCAM_KO_VERMAGIC" ] || rzcam_die vcm_ko_vermagic_mismatch
    python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import af_vcm; af_vcm.check_af_overlay_dt()' "$AF_TOOLS" ||
        rzcam_die unknown_af_overlay_nothing_loaded
}

# Load the VCM driver BEFORE the sensor (the only board-tested order; the sensor waits for its lens-focus subdev).
rzcam_ensure_vcm() {
    if [ ! -d /sys/module/dw9807_vcm ]; then
        [ ! -d /sys/module/arducam_64mp ] || rzcam_die sensor_loaded_without_vcm_reboot_required
        insmod "$RZCAM_VCM_KO" > "$RZCAM_WORK/insmod-vcm.log" 2>&1 || {
            cat "$RZCAM_WORK/insmod-vcm.log" >&2 || true
            rzcam_die vcm_insmod_failed
        }
    fi
    python3 "$SCRIPT_DIR/rzcam_convert.py" check-build-id \
        "$RZCAM_VCM_KO" /sys/module/dw9807_vcm/notes/.note.gnu.build-id > "$RZCAM_WORK/vcm-build-id.log" 2>&1 || {
        cat "$RZCAM_WORK/vcm-build-id.log" >&2 || true
        rzcam_die loaded_vcm_build_id_check_failed_reboot_required
    }
    [ -e /sys/bus/i2c/devices/0-000c/driver ] || rzcam_die vcm_i2c_probe_not_bound
}

# Check the lens DT nodes and that the shared P2_0 rail is off before any capture.
rzcam_af_preflight() {
    python3 "$AF_TOOLS/af_focus_search.py" preflight > "$RZCAM_WORK/af-preflight.log" 2>&1 || {
        cat "$RZCAM_WORK/af-preflight.log" >&2 || true
        rzcam_die af_preflight_failed
    }
}

# Search focus once; sets RZCAM_LENS_POSITION. $1: directory for autofocus.json/.log; rest: autofocus args.
rzcam_autofocus() {
    _af_dir="$1"
    shift
    echo "RZCAM_AUTOFOCUS=RUNNING"
    _af_rc=0
    RZCAM_LINK_ENABLED=1
    python3 "$AF_TOOLS/af_focus_search.py" autofocus "$@" \
        --json-out "$_af_dir/autofocus.json" > "$_af_dir/autofocus.log" 2>&1 &
    RZCAM_CHILD=$!
    wait "$RZCAM_CHILD" || _af_rc=$?
    RZCAM_CHILD=''
    rzcam_disable_link || rzcam_die link_disable_failed_after_autofocus
    RZCAM_LENS_POSITION=$(sed -n 's/^AF_SEARCH=OK best_position=\([0-9][0-9]*\) .*/\1/p' "$_af_dir/autofocus.log")
    if [ "$_af_rc" -ne 0 ] || [ -z "$RZCAM_LENS_POSITION" ]; then
        cat "$_af_dir/autofocus.log" >&2 || true
        rzcam_die "autofocus_failed_rc_${_af_rc}_nothing_captured"
    fi
}

# Verify clean boot (or already-loaded matching multi-ROI tiles KO) before --tiles auto.
# Uses ELF .note.gnu.build-id (this kernel tree omits srcversion) + fullres_tiles_mode=1.
# Strictly refuses to mix with baseline KO (b065dbb1) or single-ROI L0/L1144 KOs.
# Default tiles KO lives ONLY inside /home/root/rzcam/ko-tiles/ (never touches /boot or /lib/modules).
rzcam_ensure_tiles_ready() {
    [ "$(id -u)" = 0 ] || rzcam_die not_root
    [ "$(uname -r)" = "$RZCAM_KERNEL_REL" ] || rzcam_die "kernel_mismatch:$(uname -r)"
    for _tool in insmod modinfo media-ctl v4l2-ctl timeout mktemp grep awk python3 od tr df sha256sum cut rm mv cat mkdir; do
        command -v "$_tool" >/dev/null 2>&1 || rzcam_die "missing_tool:$_tool"
    done
    [ -f "$SCRIPT_DIR/rzcam_convert.py" ] || rzcam_die "missing_helper:$SCRIPT_DIR/rzcam_convert.py"
    [ -n "${TILES_TOOLS:-}" ] && [ -f "$TILES_TOOLS/capture_tiles.py" ] || rzcam_die "missing_tiles_tools:${TILES_TOOLS:-unset}"

    _tko="${RZCAM_TILES_KO:-$RZCAM_DEFAULT_TILES_KO}"
    _tsha="${RZCAM_TILES_KO_SHA:-}"
    if [ -z "$_tsha" ] && [ -r "${_tko}.sha256" ]; then
        _tsha=$(awk '{print $1; exit}' "${_tko}.sha256" | tr -d '[:space:]')
    fi
    [ -n "$_tko" ] && [ -n "$_tsha" ] || \
        rzcam_die "tiles_auto_requires_tiles_ko_and_sha256:install_under_/home/root/rzcam/ko-tiles/_or_set_RZCAM_TILES_KO_and_RZCAM_TILES_KO_SHA"
    RZCAM_KO="$_tko"
    RZCAM_KO_SHA="$_tsha"
    rzcam_check_ko_sha_format
    rzcam_check_overlay
    if [ -n "$RZCAM_NEED_VCM" ]; then rzcam_find_af_tools; fi

    # Pre-check board /tmp (>=256 MiB), MemAvailable (>=256 MiB), and CmaFree (>=160 MiB)
    # 8x 4x2 tiles = 125 MiB in /tmp (tmpfs) + 140.5 MiB CMA during capture.
    _tmp_free_kb=$(df -Pk /tmp | awk 'END {print $4}')
    [ "${_tmp_free_kb:-0}" -ge 262144 ] || rzcam_die "tmp_free_below_256_mib:${_tmp_free_kb:-0}kB"
    _mem_avail_kb=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
    [ "${_mem_avail_kb:-0}" -ge 262144 ] || rzcam_die "mem_available_below_256_mib:${_mem_avail_kb:-0}kB"
    _cma_tot_kb=$(awk '/^CmaTotal:/ {print $2}' /proc/meminfo)
    _cma_free_kb=$(awk '/^CmaFree:/ {print $2}' /proc/meminfo)
    if [ "${_cma_tot_kb:-0}" -gt 0 ] && [ "${_cma_free_kb:-0}" -lt 163840 ]; then
        rzcam_die "cma_free_below_160_mib:${_cma_free_kb:-0}kB"
    fi

    [ -f "$RZCAM_KO" ] || rzcam_die "ko_missing:$RZCAM_KO"
    [ "$(rzcam_sha "$RZCAM_KO")" = "$RZCAM_KO_SHA" ] || rzcam_die ko_sha256_mismatch
    [ "$(modinfo -F vermagic "$RZCAM_KO")" = "$RZCAM_KO_VERMAGIC" ] || rzcam_die ko_vermagic_mismatch
    modinfo -F parm "$RZCAM_KO" | grep -q 'fullres_tiles_mode:' || rzcam_die ko_not_multi_roi_tiles_driver
    RZCAM_TILES_KO_BUILD_ID=$(python3 "$TILES_TOOLS/capture_tiles.py" show-build-id "$RZCAM_KO" 2>/dev/null || true)
    [ -n "$RZCAM_TILES_KO_BUILD_ID" ] || rzcam_die ko_missing_gnu_build_id
    RZCAM_TILES_KO_SRCV=$(modinfo -F srcversion "$RZCAM_KO" 2>/dev/null | tr -d '[:space:]' || true)

    rzcam_acquire_lock
    RZCAM_WORK=$(mktemp -d /tmp/rzcam-tiles-work.XXXXXX) || rzcam_die mktemp_failed
    if [ -n "$RZCAM_NEED_VCM" ]; then rzcam_ensure_vcm; fi

    if [ ! -d /sys/module/arducam_64mp ]; then
        [ ! -e /dev/video0 ] || rzcam_die preexisting_video0_without_arducam_64mp
        insmod "$RZCAM_KO" > "$RZCAM_WORK/insmod.log" 2>&1 || {
            cat "$RZCAM_WORK/insmod.log" >&2 || true
            rzcam_die insmod_failed
        }
        RZCAM_LOADED_HERE=1
    fi

    # Strict identity check: fullres_tiles_mode=1 + ELF .note.gnu.build-id match (never mix with baseline KO)
    if [ ! -r /sys/module/arducam_64mp/parameters/fullres_tiles_mode ] || \
       [ "$(tr -d '[:space:]' < /sys/module/arducam_64mp/parameters/fullres_tiles_mode)" != '1' ]; then
        rzcam_die "loaded_module_is_not_multi_roi_tiles_ko_reboot_required"
    fi
    _bid_rc=0
    python3 "$TILES_TOOLS/capture_tiles.py" check-build-id \
        "$RZCAM_KO" /sys/module/arducam_64mp/notes/.note.gnu.build-id > "$RZCAM_WORK/build-id.log" 2>&1 || _bid_rc=$?
    if [ "$_bid_rc" -ne 0 ]; then
        cat "$RZCAM_WORK/build-id.log" >&2 || true
        rzcam_die "loaded_module_build_id_check_failed_rc_${_bid_rc}_reboot_required"
    fi
    if [ -n "$RZCAM_TILES_KO_SRCV" ] && [ -r /sys/module/arducam_64mp/srcversion ]; then
        _live_srcv=$(tr -d '[:space:]' < /sys/module/arducam_64mp/srcversion)
        if [ -n "$_live_srcv" ] && [ "$_live_srcv" != "$RZCAM_TILES_KO_SRCV" ]; then
            rzcam_die "loaded_module_srcversion_mismatch:live=${_live_srcv}_expected=${RZCAM_TILES_KO_SRCV}_reboot_required"
        fi
    fi

    [ -e /sys/bus/i2c/devices/0-001a/driver ] || rzcam_die i2c_probe_not_bound
    [ -c /dev/media0 ] && [ -c /dev/video0 ] || rzcam_die media_or_video_node_missing
    media-ctl -d /dev/media0 -p > "$RZCAM_WORK/media-before.txt" || rzcam_die media_graph_read_failed
    _total_links=$(grep -c -- '-> "CRU output":0 \[' "$RZCAM_WORK/media-before.txt" || true)
    if [ "$_total_links" -ne 4 ]; then
        rzcam_die "unexpected_cru_link_count:${_total_links}_expected_4_reboot_required"
    fi
}

# Preflight checks, Python deps check, KO verification (including srcversion when loaded), insmod, media graph check.
rzcam_ensure_ready() {
    _need_rmmod="$1"
    _need_cv2="$2"

    [ "$(id -u)" = 0 ] || rzcam_die not_root
    [ "$(uname -r)" = "$RZCAM_KERNEL_REL" ] || rzcam_die "kernel_mismatch:$(uname -r)"

    for _tool in insmod modinfo media-ctl v4l2-ctl timeout mktemp grep sed awk python3 od tr df sha256sum cut rm mv cat sleep mkdir wc; do
        command -v "$_tool" >/dev/null 2>&1 || rzcam_die "missing_tool:$_tool"
    done
    if [ "$_need_rmmod" = 1 ]; then
        command -v rmmod >/dev/null 2>&1 || rzcam_die "missing_tool:rmmod"
    fi

    # Verify Python dependencies BEFORE insmod or capture
    if [ "$_need_cv2" = 1 ]; then
        python3 -c 'import numpy, cv2' >/dev/null 2>&1 || rzcam_die missing_python_numpy_or_cv2
    else
        python3 -c 'import numpy' >/dev/null 2>&1 || rzcam_die missing_python_numpy
    fi

    if [ "$RZCAM_REQUIRES_KO" = 'l0' ]; then
        [ -n "${RZCAM_L0_KO:-}" ] || rzcam_die "mode_roi-l0_requires_RZCAM_L0_KO_env_pointing_to_clean_boot_L0_ko_51a9f9c3"
        RZCAM_KO="$RZCAM_L0_KO"
        RZCAM_KO_SHA="${RZCAM_L0_KO_SHA:-$RZCAM_DEFAULT_L0_KO_SHA}"
    fi

    rzcam_check_ko_sha_format
    rzcam_check_overlay
    if [ -n "$RZCAM_NEED_VCM" ] && { [ "$RZCAM_REQUIRES_KO" != baseline ] || [ "$_need_rmmod" = 1 ]; }; then
        rzcam_die "roi-l0_and_--rmmod_not_supported_on_af_overlay_boot"
    fi
    if [ -n "$RZCAM_NEED_VCM" ]; then rzcam_find_af_tools; fi

    _tmp_free_kb=$(df -Pk /tmp | awk 'END {print $4}')
    [ "$_tmp_free_kb" -ge 32768 ] || rzcam_die "tmp_free_below_32_mib:${_tmp_free_kb}kB"
    _mem_avail_kb=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
    [ "$_mem_avail_kb" -ge 131072 ] || rzcam_die "mem_available_below_128_mib:${_mem_avail_kb}kB"

    # Verify KO file hash & vermagic in both unloaded and already-loaded cases
    [ -f "$RZCAM_KO" ] || rzcam_die "ko_missing:$RZCAM_KO"
    [ "$(rzcam_sha "$RZCAM_KO")" = "$RZCAM_KO_SHA" ] || rzcam_die ko_sha256_mismatch
    [ "$(modinfo -F vermagic "$RZCAM_KO")" = "$RZCAM_KO_VERMAGIC" ] || rzcam_die ko_vermagic_mismatch

    rzcam_acquire_lock
    RZCAM_WORK=$(mktemp -d /tmp/rzcam-work.XXXXXX) || rzcam_die mktemp_failed
    if [ -n "$RZCAM_NEED_VCM" ]; then rzcam_ensure_vcm; fi

    if [ ! -d /sys/module/arducam_64mp ]; then
        [ ! -e /dev/video0 ] || rzcam_die preexisting_video0_without_arducam_64mp
        insmod "$RZCAM_KO" > "$RZCAM_WORK/insmod.log" 2>&1 || {
            cat "$RZCAM_WORK/insmod.log" >&2 || true
            rzcam_die insmod_failed
        }
        RZCAM_LOADED_HERE=1
    else
        # Refuse to run baseline capture if multi-ROI tiles KO is currently loaded (never mix drivers; reboot required).
        if [ "$RZCAM_REQUIRES_KO" = 'baseline' ] && [ -e /sys/module/arducam_64mp/parameters/fullres_tiles_mode ]; then
            rzcam_die "loaded_module_is_multi_roi_tiles_ko_reboot_required_for_baseline_capture"
        fi
        # Verify already-loaded module matches expected KO via srcversion and/or GNU build-id note.
        _id_verified=0
        if [ -r /sys/module/arducam_64mp/srcversion ]; then
            _live_srcv=$(tr -d '[:space:]' < /sys/module/arducam_64mp/srcversion)
            _ko_srcv=$(modinfo -F srcversion "$RZCAM_KO" 2>/dev/null | tr -d '[:space:]' || true)
            if [ -n "$_live_srcv" ] && [ -n "$_ko_srcv" ]; then
                if [ "$_live_srcv" != "$_ko_srcv" ]; then
                    rzcam_die "loaded_module_srcversion_mismatch:live=${_live_srcv}_expected=${_ko_srcv}_reboot_required"
                fi
                _id_verified=1
            fi
        fi
        if [ -r /sys/module/arducam_64mp/notes/.note.gnu.build-id ] && [ -f "$SCRIPT_DIR/rzcam_convert.py" ]; then
            _bid_rc=0
            python3 "$SCRIPT_DIR/rzcam_convert.py" check-build-id \
                "$RZCAM_KO" /sys/module/arducam_64mp/notes/.note.gnu.build-id > "$RZCAM_WORK/build-id.log" 2>&1 || _bid_rc=$?
            if [ "$_bid_rc" -eq 0 ]; then
                _id_verified=1
            elif [ "$_bid_rc" -eq 1 ]; then
                cat "$RZCAM_WORK/build-id.log" >&2 || true
                rzcam_die "loaded_module_build_id_mismatch_reboot_required"
            fi
        fi
        if [ "$_id_verified" = 0 ]; then
            echo "rzcam: WARNING: loaded module identity (srcversion/build-id) unavailable; cannot verify loaded arducam_64mp matches $RZCAM_KO" >&2
        fi
    fi

    [ -d /sys/module/arducam_64mp ] || rzcam_die module_not_loaded
    [ -e /sys/bus/i2c/devices/0-001a/driver ] || rzcam_die i2c_probe_not_bound
    [ -c /dev/media0 ] && [ -c /dev/video0 ] || rzcam_die media_or_video_node_missing

    media-ctl -d /dev/media0 -p > "$RZCAM_WORK/media-before.txt" || rzcam_die media_graph_read_failed
    _total_links=$(grep -c -- '-> "CRU output":0 \[' "$RZCAM_WORK/media-before.txt" || true)
    if [ "$_total_links" -ne 4 ]; then
        rzcam_die "unexpected_cru_link_count:${_total_links}_expected_4_reboot_required"
    fi

    RZCAM_VID_DEV=$(media-ctl -d /dev/media0 -e "CRU output") || rzcam_die cru_entity_missing
    RZCAM_SENS_DEV=$(media-ctl -d /dev/media0 -e "arducam_64mp 0-001a") || rzcam_die sensor_entity_missing
    [ "$RZCAM_VID_DEV" = /dev/video0 ] || rzcam_die "video_node_mismatch:$RZCAM_VID_DEV"

    # Clear any stale enabled CRU link from an interrupted prior run (avoids -EMLINK at rzg2l-core.c:65-67).
    if grep -q -- '-> "CRU output":0 \[ENABLED\]' "$RZCAM_WORK/media-before.txt"; then
        for _pad in 1 2 3 4; do
            media-ctl -d /dev/media0 -l \
                "'rzg2l_csi2 10830400.csi2':${_pad} -> 'CRU output':0 [0]" >/dev/null 2>&1 || true
        done
    fi
}

# Configure media link, sensor format, CSI-2 pads, sensor controls, and CRU format/controls in strict order:
#   1) Link enable (STOPPED, rzg2l-core.c:49-75)
#   2) Sensor pad0 format FIRST (arducam_64mp.c:1833-1878 resets vblank/exposure ranges)
#   3) CSI-2 pad0 + pad1 formats (rzg2l-csi2.c:480-498; validated at STREAMON by rzg2l-dma.c:493-496)
#   4a) Sensor vertical_blanking in its OWN v4l2-ctl call (raises exposure_max before exposure is sent;
#       exposure is class 0x0098 while vertical_blanking is class 0x009e, so one combined call can send exposure first)
#   4b) Remaining sensor controls (test_pattern, analogue_gain, digital_gain, exposure)
#   5) CRU /dev/video0 format + HW_SLOTS=4 + LMX coefficients BEFORE enable (rzg2l-v4l2.c:289-306, rzg2l-dma.c:997-1017)
#   6) Exact whole-line (grep -Fxq) readback verification before STREAMON
rzcam_configure_pipeline() {
    _fourcc="$1"
    _exp="$2"
    _gain="$3"
    _lmx_enable="$4"

    # 1. Link enable
    media-ctl -d /dev/media0 -l \
        "'rzg2l_csi2 10830400.csi2':1 -> 'CRU output':0 [1]" || rzcam_die link_enable_failed
    RZCAM_LINK_ENABLED=1

    # 2. Sensor format first
    media-ctl -d /dev/media0 -V \
        "'arducam_64mp 0-001a':0 [fmt:SRGGB10_1X10/${RZCAM_W}x${RZCAM_H} field:none]" ||
        rzcam_die sensor_fmt_failed

    # 3. CSI-2 sink pad0 and source pad1
    media-ctl -d /dev/media0 -V \
        "'rzg2l_csi2 10830400.csi2':0 [fmt:SRGGB10_1X10/${RZCAM_W}x${RZCAM_H} field:none]" ||
        rzcam_die csi2_pad0_fmt_failed
    media-ctl -d /dev/media0 -V \
        "'rzg2l_csi2 10830400.csi2':1 [fmt:SRGGB10_1X10/${RZCAM_W}x${RZCAM_H} field:none]" ||
        rzcam_die csi2_pad1_fmt_failed

    # 4a. Set vertical_blanking FIRST in a dedicated call so exposure_max updates before exposure is written
    v4l2-ctl -d "$RZCAM_SENS_DEV" \
        --set-ctrl="vertical_blanking=${RZCAM_VBLANK}" ||
        rzcam_die sensor_vblank_set_failed

    # 4b. Set remaining sensor controls including exposure
    v4l2-ctl -d "$RZCAM_SENS_DEV" \
        --set-ctrl="test_pattern=0,analogue_gain=${_gain},digital_gain=${RZCAM_DGAIN_DEFAULT},exposure=${_exp}" ||
        rzcam_die sensor_controls_set_failed

    # 5. CRU format and controls (STOPPED)
    v4l2-ctl -d "$RZCAM_VID_DEV" \
        --set-fmt-video="width=${RZCAM_W},height=${RZCAM_H},pixelformat=${_fourcc},field=none" ||
        rzcam_die "cru_set_fmt_failed:${_fourcc}_${RZCAM_W}x${RZCAM_H}"

    v4l2-ctl -d "$RZCAM_VID_DEV" \
        --set-ctrl="min_number_of_capture_buffers=${RZCAM_HW_SLOTS}" ||
        rzcam_die cru_set_min_bufs_failed

    if [ "$_lmx_enable" = 1 ]; then
        v4l2-ctl -d "$RZCAM_VID_DEV" \
            --set-ctrl="linear_matrix_r_offset=${RZCAM_LMX_ROF},linear_matrix_g_offset=${RZCAM_LMX_GOF},linear_matrix_b_offset=${RZCAM_LMX_BOF},linear_matrix_rr_coefficient=${RZCAM_LMX_RR},linear_matrix_rg_coefficient=0,linear_matrix_rb_coefficient=0,linear_matrix_gr_coefficient=0,linear_matrix_gg_coefficient=${RZCAM_LMX_GG},linear_matrix_gb_coefficient=0,linear_matrix_br_coefficient=0,linear_matrix_bg_coefficient=0,linear_matrix_bb_coefficient=${RZCAM_LMX_BB},linear_matrix_processing_enable=1" ||
            rzcam_die cru_set_linear_matrix_failed
    else
        v4l2-ctl -d "$RZCAM_VID_DEV" \
            --set-ctrl="linear_matrix_processing_enable=0" ||
            rzcam_die cru_disable_linear_matrix_failed
    fi

    # 6. Exact readback verification before STREAMON
    media-ctl -d /dev/media0 -p > "$RZCAM_WORK/media-configured.txt" || rzcam_die media_readback_failed
    for _pad in 'pad0: Sink' 'pad1: Source'; do
        grep -F -A2 "$_pad" "$RZCAM_WORK/media-configured.txt" |
            grep -q "SRGGB10_1X10/${RZCAM_W}x${RZCAM_H} field:none" ||
            rzcam_die "csi2_pad_format_mismatch:${RZCAM_W}x${RZCAM_H}"
    done
    grep -A4 'arducam_64mp 0-001a' "$RZCAM_WORK/media-configured.txt" |
        grep -q "SRGGB10_1X10/${RZCAM_W}x${RZCAM_H} field:none" ||
        rzcam_die "sensor_pad_format_mismatch:${RZCAM_W}x${RZCAM_H}"

    v4l2-ctl -d "$RZCAM_VID_DEV" --get-fmt-video > "$RZCAM_WORK/cru-format.txt" 2>&1 || rzcam_die cru_fmt_readback_failed
    grep -q "Width/Height.*: ${RZCAM_W}/${RZCAM_H}\$" "$RZCAM_WORK/cru-format.txt" || rzcam_die cru_dimensions_mismatch
    grep -q "Bytes per Line.*: ${RZCAM_BPL}\$" "$RZCAM_WORK/cru-format.txt" || rzcam_die cru_stride_mismatch
    grep -q "Size Image.*: ${RZCAM_SIZEIMAGE}\$" "$RZCAM_WORK/cru-format.txt" || rzcam_die cru_sizeimage_mismatch
    grep -q "Pixel Format.*'${_fourcc}'" "$RZCAM_WORK/cru-format.txt" || rzcam_die cru_fourcc_mismatch
    grep -q 'Field.*: None$' "$RZCAM_WORK/cru-format.txt" || rzcam_die cru_field_mismatch

    v4l2-ctl -d "$RZCAM_SENS_DEV" \
        --get-ctrl=test_pattern,exposure,analogue_gain,digital_gain,vertical_blanking,horizontal_blanking,pixel_rate > "$RZCAM_WORK/sensor-ctrls.txt" 2>&1 ||
        rzcam_die sensor_ctrls_readback_failed
    grep -Fxq "test_pattern: 0" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die sensor_test_pattern_readback_mismatch
    grep -Fxq "exposure: ${_exp}" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die sensor_exposure_readback_mismatch
    grep -Fxq "analogue_gain: ${_gain}" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die sensor_gain_readback_mismatch
    grep -Fxq "digital_gain: ${RZCAM_DGAIN_DEFAULT}" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die sensor_dgain_readback_mismatch
    grep -Fxq "vertical_blanking: ${RZCAM_VBLANK}" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die sensor_vblank_readback_mismatch
    grep -Fxq "horizontal_blanking: ${RZCAM_HBLANK}" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die sensor_hblank_readback_mismatch
    grep -Fxq "pixel_rate: ${RZCAM_PIXEL_RATE_BUS}" "$RZCAM_WORK/sensor-ctrls.txt" || rzcam_die pixel_rate_readback_mismatch

    v4l2-ctl -d "$RZCAM_VID_DEV" \
        --get-ctrl=min_number_of_capture_buffers,linear_matrix_processing_enable,linear_matrix_r_offset,linear_matrix_g_offset,linear_matrix_b_offset,linear_matrix_rr_coefficient,linear_matrix_gg_coefficient,linear_matrix_bb_coefficient > "$RZCAM_WORK/cru-ctrls.txt" 2>&1 ||
        rzcam_die cru_ctrls_readback_failed
    grep -Fxq "min_number_of_capture_buffers: ${RZCAM_HW_SLOTS}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_min_bufs_readback_mismatch
    grep -Fxq "linear_matrix_processing_enable: ${_lmx_enable}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_enable_readback_mismatch
    if [ "$_lmx_enable" = 1 ]; then
        grep -Fxq "linear_matrix_r_offset: ${RZCAM_LMX_ROF}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_rof_readback_mismatch
        grep -Fxq "linear_matrix_g_offset: ${RZCAM_LMX_GOF}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_gof_readback_mismatch
        grep -Fxq "linear_matrix_b_offset: ${RZCAM_LMX_BOF}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_bof_readback_mismatch
        grep -Fxq "linear_matrix_rr_coefficient: ${RZCAM_LMX_RR}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_rr_readback_mismatch
        grep -Fxq "linear_matrix_gg_coefficient: ${RZCAM_LMX_GG}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_gg_readback_mismatch
        grep -Fxq "linear_matrix_bb_coefficient: ${RZCAM_LMX_BB}" "$RZCAM_WORK/cru-ctrls.txt" || rzcam_die cru_lmx_bb_readback_mismatch
    fi
}

# Capture 1 frame after skipping warmup frames, then immediately disable media link.
rzcam_capture_one() {
    _skip="$1"
    _dest_file="$2"

    # With a lens position, run the same capture command while af-rzcam holds the lens.
    set --
    if [ -n "$RZCAM_LENS_POSITION" ]; then
        set -- python3 "$AF_TOOLS/af_focus_search.py" hold --position "$RZCAM_LENS_POSITION" --
    fi
    _cap_rc=0
    "$@" timeout -k 5 "$RZCAM_CAP_TIMEOUT" v4l2-ctl -d "$RZCAM_VID_DEV" \
        --stream-mmap="$RZCAM_MMAP_BUFS" \
        --stream-skip="$_skip" \
        --stream-count=1 \
        --stream-to="$_dest_file" > "$RZCAM_WORK/capture.log" 2>&1 &
    RZCAM_CHILD=$!
    wait "$RZCAM_CHILD" || _cap_rc=$?
    RZCAM_CHILD=''

    # Always disable link right after streaming finishes
    if ! rzcam_disable_link; then
        rzcam_die link_disable_failed_after_capture
    fi

    if [ "$_cap_rc" -ne 0 ]; then
        cat "$RZCAM_WORK/capture.log" >&2 || true
        rzcam_die "capture_failed_rc:${_cap_rc}"
    fi

    [ -f "$_dest_file" ] || rzcam_die captured_frame_missing
    _actual=$(wc -c < "$_dest_file" | tr -d '[:space:]')
    if [ "$_actual" != "$RZCAM_SIZEIMAGE" ]; then
        rzcam_die "captured_size_mismatch:${_actual}_expected_${RZCAM_SIZEIMAGE}"
    fi
}

rzcam_maybe_rmmod() {
    _do_rmmod="$1"
    if [ "$_do_rmmod" != 1 ]; then
        return 0
    fi
    if [ ! -d /sys/module/arducam_64mp ]; then
        echo "RZCAM_MODULE=ALREADY_UNLOADED"
        return 0
    fi
    _refcnt=$(cat /sys/module/arducam_64mp/refcnt 2>/dev/null || echo 'UNKNOWN')
    _refcnt=$(printf '%s' "$_refcnt" | tr -d '[:space:]')
    [ -n "$_refcnt" ] || _refcnt='UNKNOWN'
    if [ "$_refcnt" = '0' ]; then
        if rmmod arducam_64mp 2>"$RZCAM_WORK/rmmod.log"; then
            echo "RZCAM_MODULE=UNLOADED_REBOOT_REQUIRED_BEFORE_NEXT_CAPTURE"
            return 0
        fi
        [ -f "$RZCAM_WORK/rmmod.log" ] && cat "$RZCAM_WORK/rmmod.log" >&2 || true
        rzcam_die "rmmod_failed_refcnt_0_reboot_required_to_unload_cleanly"
    fi
    # On RZ/V2L 5.10.175, an idle bound I2C sensor holds module refcnt=1.
    # Never unbind when refcnt != 1 (e.g. >1 active users) or when any CRU link is still ENABLED.
    if [ "$_refcnt" != '1' ]; then
        rzcam_die "rmmod_refused_in_use_refcnt_${_refcnt}_reboot_required_to_unload_cleanly"
    fi
    if ! media-ctl -d /dev/media0 -p > "$RZCAM_WORK/rmmod-media.txt" 2>&1 ||
       grep -q -- '-> "CRU output":0 \[ENABLED\]' "$RZCAM_WORK/rmmod-media.txt"; then
        rzcam_die "rmmod_refused_media_link_active_reboot_required_to_unload_cleanly"
    fi
    if [ -e /sys/bus/i2c/drivers/arducam_64mp/0-001a ] && [ -w /sys/bus/i2c/drivers/arducam_64mp/unbind ]; then
        # Arm pending flag BEFORE unbind write so a signal arriving during write still triggers rebind.
        RZCAM_UNBOUND_PENDING=1
        if ! printf '0-001a' > /sys/bus/i2c/drivers/arducam_64mp/unbind 2>"$RZCAM_WORK/rmmod.log"; then
            RZCAM_UNBOUND_PENDING=0
        fi
    fi
    _refcnt_after=$(cat /sys/module/arducam_64mp/refcnt 2>/dev/null || echo 'UNKNOWN')
    _refcnt_after=$(printf '%s' "$_refcnt_after" | tr -d '[:space:]')
    [ -n "$_refcnt_after" ] || _refcnt_after='UNKNOWN'
    if [ "$_refcnt_after" = '0' ] && rmmod arducam_64mp 2>>"$RZCAM_WORK/rmmod.log"; then
        RZCAM_UNBOUND_PENDING=0
        echo "RZCAM_MODULE=UNBOUND_AND_UNLOADED_REBOOT_REQUIRED_BEFORE_NEXT_CAPTURE"
        return 0
    fi
    # Roll back bind if unbind did not drop refcnt to 0 or rmmod still failed
    rzcam_rebind_if_needed
    [ -f "$RZCAM_WORK/rmmod.log" ] && cat "$RZCAM_WORK/rmmod.log" >&2 || true
    rzcam_die "rmmod_failed_refcnt_${_refcnt_after}_reboot_required_to_unload_cleanly"
}

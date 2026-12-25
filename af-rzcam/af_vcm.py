# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""VCM focus control and P2_0 power-gating helpers for RZBoard V2L (Python 3.8 stdlib).

Hardware / driver behavior (verified against af/drivers/media/i2c/dw9807-vcm.c and
board logs):
- A sensor whose P2_0 (cam1_reg) rail stays powered on fails on 2nd STREAMON even
  when common_regs_written stays true (it succeeded 3/3
  only when P2_0 actually powered off between captures). Therefore Option A always
  closes /dev/v4l-subdev<vcm> after each capture and enforces P2_0 == out lo
  (arducam_vana use_count == 0) before the next STREAMON.
- Uniform approach path:
  In dw9807-vcm.c:214-232, 275-315, opening /dev/v4l-subdev<vcm> ramps from
  idle_pos=512 to the previously stored `current_val` in 16-step (1 ms/step)
  increments, whereas `v4l2-ctl --set-ctrl=focus_absolute=P` while open jumps in
  one step from old `current_val` to P. Note that `v4l2-ctl --set-ctrl` on a
  closed subdev ALSO opens and closes the device (turning VDD ON/OFF).
  To guarantee identical monotonic 512 -> P approach on Tile 0, Tiles 1..7, and
  every AF search probe:
  1. `prepare_vcm_target(vcm_dev, P)` runs `v4l2-ctl --set-ctrl=focus_absolute=P`
     once, waits `discharge_seconds` (0.35 s), and verifies `P2_0 out lo`.
     Now kernel `current_val == P` while lens rests at `idle_pos=512` (VDD OFF).
  2. `VcmFocusHold(vcm_dev, P, already_primed=True)` opens `/dev/v4l-subdev<vcm>`
     so `dw9807_vcm_resume()` smoothly ramps `512 -> P` (16-step/1 ms, max 32 ms),
     reads back `focus_absolute == P` (zero jump!), waits `settle_seconds` (0.20 s),
     yields for capture, and on exit (including BaseException / KeyboardInterrupt)
     closes fd, waits `discharge_seconds` (0.35 s), and verifies `P2_0 out lo`.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

VCM_MIN_POS = 0
VCM_MAX_POS = 1023
# Max ramp 512->0 or 512->1023 is 32 steps x 1 ms = 32 ms inside dw9807_vcm_resume(),
# followed by 200 ms settle inherited from af_sweep_adapter.py:497.
# This is a trial setting, not a measured mechanical settling-time bound.
DEFAULT_SETTLE_SECONDS = 0.20
# 350 ms inherited from af_sweep_adapter.py:513-514; actual rail discharge
# duration has not been measured. Each capture must also verify rail OFF.
DEFAULT_DISCHARGE_SECONDS = 0.35


def validate_lens_position(value: object) -> int:
    """Parse and validate integer focus_absolute in [0, 1023]."""
    if isinstance(value, bool):
        raise ValueError('lens position must be integer 0..1023, not bool')
    try:
        pos = int(str(value).strip(), 10)
    except (ValueError, TypeError) as e:
        raise ValueError('invalid lens position %r (expected integer 0..1023)' % (value,)) from e
    if pos < VCM_MIN_POS or pos > VCM_MAX_POS:
        raise ValueError('lens position %d out of range [%d..%d]' % (pos, VCM_MIN_POS, VCM_MAX_POS))
    return pos


def find_vcm_entity(graph: str) -> Tuple[str, str]:
    """Locate the single V4L2 Lens subdev entity bound to I2C 0-000c."""
    matches = []  # type: List[Tuple[str, str]]
    blocks = re.split(r'\n(?=- entity )', graph)
    for blk in blocks:
        m_name = re.search(r'^- entity \d+:\s+([^\n(]+?)\s+\(', blk)
        m_sub = re.search(r'subtype\s+(\S+)', blk)
        m_dev = re.search(r'device node name\s+(\S+)', blk)
        if m_name and m_dev:
            name = m_name.group(1).strip()
            subtype = m_sub.group(1).strip() if m_sub else ''
            if '0-000c' in name and subtype == 'Lens':
                matches.append((name, m_dev.group(1).strip()))
    if len(matches) != 1:
        raise ValueError('expected 1 Lens entity on 0-000c, found %r' % (matches,))
    return matches[0]


def check_af_overlay_dt(dt_root: Path = Path('/proc/device-tree')) -> None:
    """Verify arducam64mp-rzboard-gpio-af.dtbo nodes/phandles in /proc/device-tree."""
    vana = dt_root / 'arducam-vana-regulator'
    for name in ('arducam-vana-regulator', 'arducam-vdig-dummy', 'arducam-vddl-dummy'):
        p = dt_root / name / 'compatible'
        if not p.exists() or p.read_bytes().rstrip(b'\0') != b'regulator-fixed':
            raise ValueError('overlay regulator missing: ' + name)
    pin = (dt_root / 'soc/pinctrl@11030000/phandle').read_bytes()
    if (vana / 'gpio').read_bytes() != pin + bytes.fromhex('0000001000000000') or not (vana / 'enable-active-high').exists():
        raise ValueError('overlay GPIO/polarity mismatch')
    vcm = dt_root / 'soc/i2c@10058000/dw9817_arducam64mp@c'
    if not vcm.is_dir():
        raise ValueError('AF overlay not active: missing dw9817_arducam64mp@c node')
    vcm_compat = (vcm / 'compatible').read_bytes().rstrip(b'\0')
    if vcm_compat != b'dongwoon,dw9817-vcm':
        raise ValueError('unexpected VCM compatible: %r' % (vcm_compat,))
    if (vcm / 'reg').read_bytes() != bytes.fromhex('0000000c'):
        raise ValueError('VCM reg != 0x0c')
    if (vcm / 'VDD-supply').read_bytes() != (vana / 'phandle').read_bytes():
        raise ValueError('VCM VDD-supply phandle != arducam-vana-regulator')
    sens = dt_root / 'soc/i2c@10058000/arducam_64mp@1a'
    if not (sens / 'lens-focus').exists():
        raise ValueError('sensor lens-focus property missing')
    if (sens / 'lens-focus').read_bytes() != (vcm / 'phandle').read_bytes():
        raise ValueError('sensor lens-focus phandle != dw9817_arducam64mp@c')


def read_gpio_and_reg_state(
    debugfs_gpio: Path = Path('/sys/kernel/debug/gpio'),
    debugfs_reg: Path = Path('/sys/kernel/debug/regulator/regulator_summary'),
    sysfs_reg_root: Path = Path('/sys/class/regulator'),
) -> Dict[str, object]:
    """Read P2_0 GPIO and arducam_vana regulator state from debugfs and/or sysfs."""
    info = {}  # type: Dict[str, object]
    if debugfs_gpio.exists():
        lines = [
            l.strip()
            for l in debugfs_gpio.read_text(errors='replace').splitlines()
            if 'P2_0' in l or 'gpio-136' in l
        ]
        info['gpio_p2_0'] = lines
    if debugfs_reg.exists():
        lines = [
            l.strip()
            for l in debugfs_reg.read_text(errors='replace').splitlines()
            if 'arducam_vana' in l or '0-001a-VANA' in l or '0-000c-VDD' in l
        ]
        info['regulator_vana'] = lines
    if sysfs_reg_root.is_dir():
        for reg_dir in sorted(sysfs_reg_root.glob('regulator.*')):
            name_p = reg_dir / 'name'
            if not name_p.is_file():
                continue
            try:
                name = name_p.read_text(errors='replace').strip()
            except OSError:
                continue
            if name == 'arducam_vana':
                state = (
                    (reg_dir / 'state').read_text(errors='replace').strip()
                    if (reg_dir / 'state').is_file()
                    else 'unknown'
                )
                num_users = (
                    (reg_dir / 'num_users').read_text(errors='replace').strip()
                    if (reg_dir / 'num_users').is_file()
                    else 'unknown'
                )
                info['sysfs_regulator_vana'] = {
                    'node': reg_dir.name,
                    'state': state,
                    'num_users': int(num_users) if num_users.isdecimal() else num_users,
                }
                break
    return info


def assert_power_off(state: Dict[str, object], context: str) -> None:
    """Enforce that shared cam1_reg (P2_0) returned to OFF (never silently skips)."""
    verified = False
    gpio_lines = state.get('gpio_p2_0', [])
    if isinstance(gpio_lines, list) and gpio_lines:
        if not any('out lo' in str(line) for line in gpio_lines):
            raise ValueError('%s: P2_0 did not return to out lo: %r' % (context, gpio_lines))
        verified = True
    reg_lines = state.get('regulator_vana', [])
    if isinstance(reg_lines, list):
        for line in reg_lines:
            sline = str(line)
            if sline.startswith('arducam_vana'):
                parts = sline.split()
                if len(parts) >= 2 and parts[1].isdecimal():
                    if int(parts[1]) != 0:
                        raise ValueError('%s: arducam_vana use_count != 0: %s' % (context, sline))
                    verified = True
    sysfs_reg = state.get('sysfs_regulator_vana')
    if isinstance(sysfs_reg, dict):
        if sysfs_reg.get('state') != 'disabled' or sysfs_reg.get('num_users') != 0:
            raise ValueError('%s: sysfs arducam_vana not disabled/0: %r' % (context, sysfs_reg))
        verified = True
    if not verified:
        raise ValueError('%s: no debugfs gpio or sysfs regulator state source available' % context)


def prepare_vcm_target(
    vcm_dev: str,
    position: int,
    discharge_seconds: float = DEFAULT_DISCHARGE_SECONDS,
    verify_power: bool = True,
) -> int:
    """Prime kernel `dw9807_dev->current_val = position` and return VCM to idle_pos=512 (VDD OFF).

    After this call returns, the next `open(vcm_dev)` enters `dw9807_vcm_resume()`
    and moves monotonically 512 -> position in 16-step increments with zero jump,
    guaranteeing identical approach path for Tile 0, Tiles 1..7, and every AF probe.
    """
    pos = validate_lens_position(position)
    if verify_power:
        assert_power_off(read_gpio_and_reg_state(), 'vcm_prepare_before_pos%d' % pos)
    subprocess.run(
        ['v4l2-ctl', '-d', vcm_dev, '--set-ctrl=focus_absolute=%d' % pos],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )
    if discharge_seconds > 0:
        time.sleep(float(discharge_seconds))
    if verify_power:
        assert_power_off(read_gpio_and_reg_state(), 'vcm_prepare_after_pos%d' % pos)
    return pos


class VcmFocusHold:
    """Context manager holding /dev/v4l-subdev<vcm> open at a target focus_absolute.

    With `already_primed=False` (default), primes kernel `current_val = position`
    via `prepare_vcm_target()` first so `os.open()` approaches strictly via the
    uniform 512 -> position 16-step ramp. For consecutive captures at
    the SAME position (e.g. Tiles 0..7 after one `prepare_vcm_target()`), pass
    `already_primed=True` to avoid redundant priming while keeping identical
    512 -> position ramp on all 8 tiles.
    """

    def __init__(
        self,
        vcm_dev: str,
        position: int,
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
        discharge_seconds: float = DEFAULT_DISCHARGE_SECONDS,
        verify_power: bool = True,
        already_primed: bool = False,
    ) -> None:
        self.vcm_dev = vcm_dev
        self.position = validate_lens_position(position)
        self.settle_seconds = float(settle_seconds)
        self.discharge_seconds = float(discharge_seconds)
        self.verify_power = verify_power
        self.already_primed = bool(already_primed)
        self._fd = None  # type: Optional[int]

    def __enter__(self) -> 'VcmFocusHold':
        if not self.already_primed:
            prepare_vcm_target(
                self.vcm_dev,
                self.position,
                discharge_seconds=self.discharge_seconds,
                verify_power=self.verify_power,
            )
        elif self.verify_power:
            assert_power_off(read_gpio_and_reg_state(), 'vcm_before_open_pos%d' % self.position)

        self._fd = os.open(self.vcm_dev, os.O_RDWR)
        try:
            # Verify kernel resumed directly to target position (zero mid-open jump)
            rb = subprocess.run(
                ['v4l2-ctl', '-d', self.vcm_dev, '--get-ctrl=focus_absolute'],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=10,
                universal_newlines=True,
            ).stdout
            if not re.search(r'^focus_absolute:\s*%d\s*$' % self.position, rb, re.M):
                raise ValueError(
                    'focus_absolute mismatch after uniform 512->%d ramp: %s'
                    % (self.position, rb.strip())
                )
            if self.settle_seconds > 0:
                time.sleep(self.settle_seconds)
        except BaseException:
            self._close_and_discharge()
            raise
        return self

    def _close_and_discharge(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
        if self.discharge_seconds > 0:
            time.sleep(self.discharge_seconds)
        if self.verify_power:
            assert_power_off(read_gpio_and_reg_state(), 'vcm_after_close_pos%d' % self.position)

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._close_and_discharge()

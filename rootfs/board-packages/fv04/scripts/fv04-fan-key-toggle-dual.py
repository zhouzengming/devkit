#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Dual-kernel-safe FV04 Simultaneous Volume+ & Volume- Fan Off / Auto Toggle Service.

- Compatible with both factory 5.15 ("pmic_resin") and mainline 7.x ("pm8941_resin").
- On mainline 7.x (where pwm-fan exposes `pwm1_enable`), ALWAYS keeps `cpuss1-thermal`
  mode = `enabled` (preserving passive CPU thermal protection and avoiding TSENS v2
  disabled-zone IRQ storms) and uses `pwm1_enable=0` (`pwm_off_reg_off`, cutting GPIO43
  `vreg_fan` power + 0% PWM) vs `pwm1_enable=2` (`auto` thermal cooling).
- On factory 5.15.*, delegates directly to `/usr/local/sbin/fv04-fan-key-toggle` so
  factory behavior is 100% unchanged.
"""

import errno
import glob
import os
import selectors
import signal
import struct
import sys
import time

if os.uname().release.startswith("5.15.") and os.path.exists("/usr/local/sbin/fv04-fan-key-toggle"):
    os.execv("/usr/local/sbin/fv04-fan-key-toggle", ["/usr/local/sbin/fv04-fan-key-toggle"] + sys.argv[1:])

EV_KEY = 0x01
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115
EVENT_STRUCT = struct.Struct("llHHi")
DEBOUNCE_SEC = 0.6

STATE_DIR = "/var/lib/fv04-fan"
STATE_FILE = os.path.join(STATE_DIR, "state")
VOL_UP_NAMES = {"gpio-keys"}
VOL_DN_NAMES = {"pm8941_resin", "pmic_resin"}


def log(msg: str) -> None:
    print(f"fv04-fan-key-toggle: {msg}", flush=True)


def read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return default


def write_text(path: str, val: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(val)


def find_pwmfan_hwmon() -> str:
    for h in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        if read_text(os.path.join(h, "name")) == "pwmfan":
            return h
    raise FileNotFoundError("pwmfan hwmon node not found")


def find_fan_thermal_mode() -> str:
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        if read_text(os.path.join(tz, "type")) in ("cpuss1-thermal", "cpuss-1"):
            m = os.path.join(tz, "mode")
            if os.path.exists(m):
                return m
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        for cdev in glob.glob(os.path.join(tz, "cdev*[0-9]")):
            if read_text(os.path.join(cdev, "type")) == "pwm-fan":
                m = os.path.join(tz, "mode")
                if os.path.exists(m):
                    return m
    raise FileNotFoundError("pwm-fan thermal_zone mode node not found")


def wait_for_fan_sysfs(timeout_sec: float = 15.0):
    deadline = time.monotonic() + timeout_sec
    last_err = None
    while time.monotonic() < deadline:
        try:
            hwmon = find_pwmfan_hwmon()
            mode_path = find_fan_thermal_mode()
            return hwmon, mode_path
        except FileNotFoundError as exc:
            last_err = exc
            time.sleep(0.5)
    raise FileNotFoundError(f"Timed out waiting for fan sysfs: {last_err}")


def save_state(state: str) -> None:
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    tmp_path = f"{STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{state}\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, STATE_FILE)


def load_state() -> str:
    val = read_text(STATE_FILE).lower()
    return val if val in ("auto", "off") else "auto"


def current_hw_state() -> str:
    hwmon, _mode_path = wait_for_fan_sysfs()
    en_path = os.path.join(hwmon, "pwm1_enable")
    if os.path.exists(en_path):
        return "off" if read_text(en_path) == "0" else "auto"
    return load_state()


def ensure_active_fan_trips(mode_path: str) -> None:
    tz_dir = os.path.dirname(mode_path)
    active_temps = []
    for tp_type in sorted(glob.glob(os.path.join(tz_dir, "trip_point_*_type"))):
        if read_text(tp_type) == "active":
            tp_temp = tp_type[:-5] + "_temp"
            if os.path.exists(tp_temp):
                active_temps.append(tp_temp)
    # If booted with an older 3-trip DTB (72/80/88 C), align first active trip to 35 C
    # so AUTO mode spins the fan at normal operating temperatures just like factory 5.15.
    if len(active_temps) == 3 and int(read_text(active_temps[0], "0") or "0") > 40000:
        for path, target in zip(active_temps, ("35000\n", "60000\n", "80000\n")):
            try:
                write_text(path, target)
            except OSError:
                pass


def resync_pwm_fan_cooling_state(mode_path: str) -> None:
    """Resync pwm-fan cooling_device cur_state with cpuss1-thermal after pwm1_enable 0 -> 2.

    Mainline drivers/hwmon/pwm-fan.c resets duty_cycle=0 and pwm_fan_state=0 on
    pwm1_enable=0 -> 2 without notifying thermal_core, while step_wise keeps its
    cached instance->target and will not call set_cur_state() again until temp
    crosses another trip boundary. Writing the active trip target to cur_state
    spins the fan immediately at the exact thermal level.
    """
    tz_dir = os.path.dirname(mode_path)
    try:
        cur_temp = int(read_text(os.path.join(tz_dir, "temp"), "0") or "0")
    except ValueError:
        return

    active_trip_temps = []
    for tp_type in sorted(glob.glob(os.path.join(tz_dir, "trip_point_*_type"))):
        if read_text(tp_type) == "active":
            tp_temp = tp_type[:-5] + "_temp"
            try:
                active_trip_temps.append(int(read_text(tp_temp, "0") or "0"))
            except ValueError:
                pass
    active_trip_temps.sort()
    target_state = sum(1 for t in active_trip_temps if cur_temp >= t)

    for cdev in sorted(glob.glob("/sys/class/thermal/cooling_device*")):
        if read_text(os.path.join(cdev, "type")) == "pwm-fan":
            try:
                max_st = int(read_text(os.path.join(cdev, "max_state"), "0") or "0")
                if max_st > 0:
                    st = min(target_state, max_st)
                    write_text(os.path.join(cdev, "cur_state"), f"{st}\n")
            except (OSError, ValueError):
                pass
            break


def apply_state(state: str, reason: str = "APPLY") -> None:
    hwmon, mode_path = wait_for_fan_sysfs()
    pwm1_path = os.path.join(hwmon, "pwm1")
    en_path = os.path.join(hwmon, "pwm1_enable")

    ensure_active_fan_trips(mode_path)
    if read_text(mode_path) != "enabled":
        write_text(mode_path, "enabled\n")

    if state == "off":
        if os.path.exists(en_path):
            write_text(en_path, "0\n")
        else:
            write_text(pwm1_path, "0\n")
        save_state("off")
    else:
        if os.path.exists(en_path):
            write_text(en_path, "2\n")
            resync_pwm_fan_cooling_state(mode_path)
        save_state("auto")

    log(
        f"[{reason} -> {state.upper()}] tz_mode={read_text(mode_path)} "
        f"pwm1_enable={read_text(en_path, 'n/a')} pwm1={read_text(pwm1_path, '0')}"
    )


def find_input_pair():
    up_node = ""
    dn_node = ""
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        dev_name = read_text(name_path)
        ev = name_path.split("/")[4]
        dev_node = f"/dev/input/{ev}"
        if not os.path.exists(dev_node):
            continue
        if dev_name in VOL_UP_NAMES and not up_node:
            up_node = dev_node
        elif dev_name in VOL_DN_NAMES and not dn_node:
            dn_node = dev_node
    return up_node, dn_node


def run_daemon() -> int:
    apply_state(load_state(), reason="RESTORE")

    up_node, dn_node = "", ""
    for _ in range(30):
        up_node, dn_node = find_input_pair()
        if up_node and dn_node:
            break
        time.sleep(0.5)
    if not (up_node and dn_node):
        log(f"missing input devices: up={up_node!r} dn={dn_node!r}")
        return 1

    fd_up = os.open(up_node, os.O_RDONLY | os.O_NONBLOCK)
    fd_dn = os.open(dn_node, os.O_RDONLY | os.O_NONBLOCK)
    sel = selectors.DefaultSelector()
    sel.register(fd_up, selectors.EVENT_READ)
    sel.register(fd_dn, selectors.EVENT_READ)
    log(f"listening on up={up_node} dn={dn_node}")

    running = True

    def _stop(_sig, _frm):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    up_pressed = False
    dn_pressed = False
    combo_latched = False
    last_toggle_ts = 0.0

    try:
        while running:
            for key, _ in sel.select(timeout=5.0):
                while True:
                    try:
                        raw = os.read(key.fileobj, EVENT_STRUCT.size * 16)
                    except OSError as e:
                        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                            break
                        raise
                    if not raw:
                        break
                    for off in range(0, len(raw) - (len(raw) % EVENT_STRUCT.size), EVENT_STRUCT.size):
                        _, _, ev_type, ev_code, ev_val = EVENT_STRUCT.unpack_from(raw, off)
                        if ev_type != EV_KEY or ev_val not in (0, 1, 2):
                            continue
                        if ev_code == KEY_VOLUMEUP:
                            up_pressed = ev_val in (1, 2)
                        elif ev_code == KEY_VOLUMEDOWN:
                            dn_pressed = ev_val in (1, 2)
                        if not up_pressed and not dn_pressed:
                            combo_latched = False
                        elif up_pressed and dn_pressed and not combo_latched:
                            now = time.monotonic()
                            combo_latched = True
                            if now - last_toggle_ts >= DEBOUNCE_SEC:
                                last_toggle_ts = now
                                nxt = "off" if current_hw_state() == "auto" else "auto"
                                apply_state(nxt, reason="TOGGLE")
    finally:
        sel.close()
        os.close(fd_up)
        os.close(fd_dn)
    return 0


def main() -> int:
    cmd = sys.argv[1].lower() if len(sys.argv) > 1 else "daemon"
    if cmd == "daemon":
        return run_daemon()
    if cmd in ("off", "auto"):
        apply_state(cmd, reason="CLI")
        return 0
    if cmd == "toggle":
        apply_state("off" if current_hw_state() == "auto" else "auto", reason="CLI_TOGGLE")
        return 0
    if cmd == "status":
        hwmon, mode_path = wait_for_fan_sysfs()
        log(
            f"saved={load_state()} hw={current_hw_state()} mode={read_text(mode_path)} "
            f"pwm1_enable={read_text(os.path.join(hwmon, 'pwm1_enable'), 'n/a')} "
            f"pwm1={read_text(os.path.join(hwmon, 'pwm1'), '0')}"
        )
        return 0
    sys.stderr.write(f"Usage: {sys.argv[0]} [daemon|status|off|auto|toggle]\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

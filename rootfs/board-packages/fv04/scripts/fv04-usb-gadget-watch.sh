#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""FV04 Type-C USB Gadget UDC Binder, usb0 Link Keeper, and Bounded Soft-Rebind Watcher.

Event-driven implementation using NETLINK_KOBJECT_UEVENT + NETLINK_ROUTE with zero
subprocess forks in steady state (<1 ms reaction to USB/Type-C/usb0 events).
No-ops cleanly on factory 5.15.* kernels.
"""

import fcntl
import glob
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time

if os.uname().release.startswith("5.15."):
    raise SystemExit(0)

GADGET_DIR = "/sys/kernel/config/usb_gadget/g1"
GADGET_UDC = f"{GADGET_DIR}/UDC"
GADGET_MAX_SPEED = f"{GADGET_DIR}/max_speed"
USB0_IP = "172.16.42.1"
USB0_CIDR = f"{USB0_IP}/24"

MAX_RECOVERY_ATTEMPTS = 1
STALL_TIMEOUT_SEC = 25.0
BOOT_PHY_WAIT_SEC = 5.0
STEADY_HEARTBEAT_SEC = 15.0
ACTIVE_POLL_SEC = 1.0

SIOCGIFADDR = 0x8915
IFF_UP = 0x1
NETLINK_KOBJECT_UEVENT = 15
RTMGRP_LINK = 0x1
RTMGRP_IPV4_IFADDR = 0x10
RELEVANT_SUBSYSTEMS = {"udc", "typec", "usb_role", "extcon", "usb"}

_running = True


def _handle_stop(_signum, _frame):
    global _running
    _running = False


def log(msg: str) -> None:
    sys.stderr.write(f"FV04 usb-gadget-watch: {msg}\n")
    sys.stderr.flush()


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""


def write_text(path: str, value: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(value)
        return True
    except OSError:
        return False


def get_iface_ipv4(ifname: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifreq = struct.pack("256s", ifname.encode("ascii")[:15])
        res = fcntl.ioctl(s.fileno(), SIOCGIFADDR, ifreq)
        return socket.inet_ntoa(res[20:24])
    except OSError:
        return ""
    finally:
        s.close()


def discover_udc():
    for path in sorted(glob.glob("/sys/class/udc/*")):
        state_path = os.path.join(path, "state")
        if os.path.exists(state_path):
            return os.path.basename(path), state_path
    return "", ""


def detect_pwm_fan_cpu(policy0_cpus: list[str]) -> str:
    try:
        cur_cpu = ""
        with open("/proc/timer_list", "r", encoding="utf-8", errors="ignore") as fh:
            for ln in fh:
                if ln.startswith("cpu: "):
                    parts = ln.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        cur_cpu = parts[1]
                elif "pwm_gpio_timer" in ln and cur_cpu:
                    return cur_cpu
    except OSError:
        pass
    return policy0_cpus[-1] if policy0_cpus else "2"


def steer_dwc3_irq_off_pwm_cpu() -> None:
    """Keep dwc3 USB3 Gen2 IRQs off the pinned 25 kHz pwm-gpio little core (and boot CPU0 when possible)."""
    p0 = [
        tok
        for tok in read_text("/sys/devices/system/cpu/cpufreq/policy0/related_cpus").split()
        if tok.isdigit()
    ]
    if not p0:
        p0 = [str(c) for c in (0, 1, 2) if os.path.isdir(f"/sys/devices/system/cpu/cpu{c}")]
    if len(p0) < 2:
        return
    pwm_cpu = detect_pwm_fan_cpu(p0)
    sibs = [c for c in p0 if c != pwm_cpu and c != "0"]
    if not sibs:
        sibs = [c for c in p0 if c != pwm_cpu]
    if not sibs:
        return
    target_spec = ",".join(sibs)
    for act_dir in glob.glob("/proc/irq/*/dwc3"):
        irq_dir = os.path.dirname(act_dir)
        eff = read_text(os.path.join(irq_dir, "effective_affinity_list"))
        cur = read_text(os.path.join(irq_dir, "smp_affinity_list"))
        if eff in (pwm_cpu, "0") or cur != target_spec:
            write_text(os.path.join(irq_dir, "smp_affinity_list"), f"{target_spec}\n")


def read_active_usb_role(udc_name: str = "") -> str:
    if udc_name:
        cand = f"/sys/class/usb_role/{udc_name}-role-switch/role"
        if os.path.exists(cand):
            return read_text(cand)
    for path in sorted(glob.glob("/sys/class/usb_role/*/role")):
        role = read_text(path)
        if role:
            return role
    return ""


def run_quiet(cmd) -> bool:
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


class UsbGadgetWatcher:
    def __init__(self) -> None:
        self.udc_name = ""
        self.state_path = ""
        self.cached_adbd_pid = 0
        self.boot_phy_reinit_done = False
        self.recovery_attempts = 0
        self.recovery_exhausted = False
        self.stall_since = None
        self.not_attached_since = None

    def ensure_usb0_ip(self, force: bool = False) -> None:
        if not os.path.isdir("/sys/class/net/usb0"):
            return
        flags_raw = read_text("/sys/class/net/usb0/flags")
        try:
            is_up = bool(int(flags_raw, 16) & IFF_UP)
        except ValueError:
            is_up = False
        cur_ip = get_iface_ipv4("usb0") if not force else ""
        if cur_ip != USB0_IP:
            run_quiet(["ip", "addr", "replace", USB0_CIDR, "dev", "usb0"])
        if not is_up or force:
            run_quiet(["ip", "link", "set", "dev", "usb0", "up"])

    def find_adbd_pid(self) -> int:
        if self.cached_adbd_pid > 0:
            if read_text(f"/proc/{self.cached_adbd_pid}/comm") == "adbd":
                return self.cached_adbd_pid
            self.cached_adbd_pid = 0
        try:
            with os.scandir("/proc") as it:
                for entry in it:
                    if not entry.name.isdigit():
                        continue
                    if read_text(f"/proc/{entry.name}/comm") == "adbd":
                        self.cached_adbd_pid = int(entry.name)
                        return self.cached_adbd_pid
        except OSError:
            pass
        return 0

    def wait_ffs_ready(self) -> bool:
        deadline = time.monotonic() + 10.0
        while _running and time.monotonic() < deadline:
            if os.path.exists("/dev/usb-ffs/adb/ep1"):
                return True
            time.sleep(0.25)
        return os.path.exists("/dev/usb-ffs/adb/ep1")

    def bind_gadget_clean(self) -> bool:
        if not self.udc_name:
            return False
        max_spd_src = f"/sys/class/udc/{self.udc_name}/maximum_speed"
        if os.access(GADGET_MAX_SPEED, os.W_OK) and os.access(max_spd_src, os.R_OK):
            udc_max = read_text(max_spd_src) or "high-speed"
            write_text(GADGET_MAX_SPEED, f"{udc_max}\n")
        ok = write_text(GADGET_UDC, f"{self.udc_name}\n")
        if ok:
            # dwc3_gadget_start() requests its IRQ during GADGET_UDC bind; steer it off the pwm-gpio core immediately.
            steer_dwc3_irq_off_pwm_cpu()
        return ok

    def wait_configured(self) -> bool:
        deadline = time.monotonic() + 7.0
        while _running and time.monotonic() < deadline:
            if self.state_path and read_text(self.state_path) == "configured":
                self.ensure_usb0_ip(force=True)
                return True
            time.sleep(0.5)
        return False

    def reset_recovery_latch(self) -> None:
        self.stall_since = None
        self.recovery_attempts = 0
        self.recovery_exhausted = False

    def step(self, net_usb0_event: bool = False) -> float:
        now = time.monotonic()
        self.ensure_usb0_ip(force=net_usb0_event)

        cur_role = read_active_usb_role(self.udc_name)
        udc = read_text(GADGET_UDC)

        if cur_role == "host":
            self.reset_recovery_latch()
            self.udc_name = ""
            self.state_path = ""
            if udc:
                log(f"Type-C role is host; unbinding gadget UDC ({udc}) and pausing adbd")
                write_text(GADGET_UDC, "\n")
            if self.find_adbd_pid() > 0:
                log("Type-C role is host; stopping adbd.service")
                run_quiet(["systemctl", "stop", "adbd.service"])
                self.cached_adbd_pid = 0
            return STEADY_HEARTBEAT_SEC

        if not self.state_path or not os.path.exists(self.state_path):
            self.udc_name, self.state_path = discover_udc()
        if not self.state_path:
            self.stall_since = None
            return ACTIVE_POLL_SEC

        state = read_text(self.state_path)

        if self.find_adbd_pid() == 0:
            log("USB role is not host; starting adbd.service")
            run_quiet(["systemctl", "start", "adbd.service"])
            self.cached_adbd_pid = 0

        if not udc:
            self.stall_since = None
            if self.wait_ffs_ready() and self.bind_gadget_clean():
                log(f"bound UDC ({self.udc_name}) after FunctionFS ADB ready")
                self.wait_configured()
            return ACTIVE_POLL_SEC

        if state == "configured":
            steer_dwc3_irq_off_pwm_cpu()
            self.reset_recovery_latch()
            self.not_attached_since = None
            self.boot_phy_reinit_done = True
            return STEADY_HEARTBEAT_SEC

        if state in ("not attached", "suspended", "powered"):
            self.stall_since = None
            if state == "not attached":
                self.recovery_attempts = 0
                self.recovery_exhausted = False
                if (
                    not self.boot_phy_reinit_done
                    and self.udc_name
                    and not os.path.isdir("/sys/class/typec/port0")
                ):
                    if self.not_attached_since is None:
                        self.not_attached_since = now
                        return ACTIVE_POLL_SEC
                    if now - self.not_attached_since >= BOOT_PHY_WAIT_SEC:
                        self.boot_phy_reinit_done = True
                        target_udc = self.udc_name
                        unbind_path = "/sys/bus/platform/drivers/dwc3-qcom/unbind"
                        bind_path = "/sys/bus/platform/drivers/dwc3-qcom/bind"
                        if os.access(unbind_path, os.W_OK) and os.path.exists(f"/sys/bus/platform/drivers/dwc3-qcom/{target_udc}"):
                            log(f"one-shot post-boot dwc3-qcom PHY re-init ({target_udc})")
                            write_text(GADGET_UDC, "\n")
                            time.sleep(0.4)
                            write_text(unbind_path, f"{target_udc}\n")
                            time.sleep(0.3)
                            write_text(bind_path, f"{target_udc}\n")
                            deadline = time.monotonic() + 2.5
                            while _running and time.monotonic() < deadline:
                                if os.path.exists(f"/sys/class/udc/{target_udc}/state"):
                                    break
                                time.sleep(0.1)
                            self.udc_name, self.state_path = discover_udc()
                            if self.wait_ffs_ready() and self.bind_gadget_clean():
                                self.wait_configured()
                        return ACTIVE_POLL_SEC
                    return ACTIVE_POLL_SEC
            return STEADY_HEARTBEAT_SEC

        if state in ("default", "addressed"):
            if not self.recovery_exhausted:
                if self.stall_since is None:
                    self.stall_since = now
                    return ACTIVE_POLL_SEC
                elapsed = now - self.stall_since
                if elapsed >= STALL_TIMEOUT_SEC:
                    if self.recovery_attempts < MAX_RECOVERY_ATTEMPTS:
                        self.recovery_attempts += 1
                        log(
                            f"UDC ({self.udc_name}) stalled in state='{state}' for {int(elapsed)}s; "
                            f"clean soft-rebind attempt {self.recovery_attempts}/{MAX_RECOVERY_ATTEMPTS}"
                        )
                        write_text(GADGET_UDC, "\n")
                        time.sleep(1.5)
                        run_quiet(["systemctl", "restart", "adbd.service"])
                        self.cached_adbd_pid = 0
                        if self.wait_ffs_ready() and self.bind_gadget_clean():
                            if self.wait_configured():
                                log(f"soft-rebind succeeded: UDC ({self.udc_name}) configured")
                                self.reset_recovery_latch()
                                return STEADY_HEARTBEAT_SEC
                    else:
                        log(
                            f"UDC ({self.udc_name}) still in state='{state}' after {MAX_RECOVERY_ATTEMPTS} "
                            "soft-rebind(s); stopping retries"
                        )
                        self.recovery_exhausted = True
                    self.stall_since = None
                return ACTIVE_POLL_SEC
            return STEADY_HEARTBEAT_SEC

        self.stall_since = None
        return STEADY_HEARTBEAT_SEC


def open_uevent_socket():
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_KOBJECT_UEVENT)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
    sock.bind((os.getpid(), 1))
    sock.setblocking(False)
    return sock


def open_rtnl_socket():
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 131072)
    sock.bind((0, RTMGRP_LINK | RTMGRP_IPV4_IFADDR))
    sock.setblocking(False)
    return sock


def drain_rtnl_usb0(sock) -> bool:
    got = False
    while True:
        try:
            raw = sock.recv(8192)
        except (BlockingIOError, OSError):
            break
        if not raw:
            break
        got = True
    if not got or not os.path.isdir("/sys/class/net/usb0"):
        return False
    flags_raw = read_text("/sys/class/net/usb0/flags")
    try:
        is_up = bool(int(flags_raw, 16) & IFF_UP)
    except ValueError:
        is_up = False
    return (not is_up) or (get_iface_ipv4("usb0") != USB0_IP)


def drain_relevant_uevents(sock):
    any_relevant = False
    usb0_net = False
    while True:
        try:
            raw = sock.recv(8192)
        except (BlockingIOError, OSError):
            break
        if not raw:
            break
        parts = raw.split(b"\x00")
        kv = {}
        for item in parts[1:]:
            if b"=" in item:
                k, v = item.split(b"=", 1)
                kv[k] = v
        subsys = kv.get(b"SUBSYSTEM", b"").decode("ascii", errors="ignore")
        if subsys in RELEVANT_SUBSYSTEMS:
            any_relevant = True
        elif subsys == "net" and kv.get(b"INTERFACE") == b"usb0":
            any_relevant = True
            usb0_net = True
        elif subsys == "platform" and b".usb" in raw:
            any_relevant = True
    return any_relevant, usb0_net


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    watcher = UsbGadgetWatcher()
    watcher.udc_name, watcher.state_path = discover_udc()
    steer_dwc3_irq_off_pwm_cpu()
    watcher.ensure_usb0_ip()

    uevent_sock = None
    rtnl_sock = None
    try:
        uevent_sock = open_uevent_socket()
    except OSError as e:
        log(f"warn: NETLINK_KOBJECT_UEVENT unavailable ({e}); falling back to adaptive polling")
    try:
        rtnl_sock = open_rtnl_socket()
    except OSError as e:
        log(f"warn: NETLINK_ROUTE unavailable ({e})")

    watch_fds = [s for s in (uevent_sock, rtnl_sock) if s is not None]

    timeout = watcher.step()
    next_deadline = time.monotonic() + timeout
    while _running:
        if not watch_fds:
            time.sleep(timeout)
            if _running:
                timeout = watcher.step()
            continue

        wait_sec = max(0.05, next_deadline - time.monotonic())
        try:
            rlist, _, _ = select.select(watch_fds, [], [], wait_sec)
        except InterruptedError:
            continue

        if not _running:
            break

        if rlist:
            relevant = False
            usb0_net = False
            if uevent_sock in rlist:
                r1, u1 = drain_relevant_uevents(uevent_sock)
                relevant = relevant or r1
                usb0_net = usb0_net or u1
            if rtnl_sock in rlist:
                if drain_rtnl_usb0(rtnl_sock):
                    relevant = True
                    usb0_net = True
            if not relevant:
                if time.monotonic() >= next_deadline:
                    timeout = watcher.step()
                    next_deadline = time.monotonic() + timeout
                continue
            time.sleep(0.05)
            if uevent_sock is not None:
                _, u2 = drain_relevant_uevents(uevent_sock)
                usb0_net = usb0_net or u2
            if rtnl_sock is not None:
                if drain_rtnl_usb0(rtnl_sock):
                    usb0_net = True
            timeout = watcher.step(net_usb0_event=usb0_net)
            next_deadline = time.monotonic() + timeout
        else:
            timeout = watcher.step()
            next_deadline = time.monotonic() + timeout

    for s in watch_fds:
        s.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

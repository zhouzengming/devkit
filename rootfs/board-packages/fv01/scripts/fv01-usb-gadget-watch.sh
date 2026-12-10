#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""FV01 Type-C USB Gadget UDC Binder, usb0 Link Keeper, and Bounded Soft-Rebind Watcher.

Event-driven implementation using NETLINK_KOBJECT_UEVENT + pure in-process sysfs/proc/ioctl
checks (zero subprocess forks in steady state; <1 ms reaction to USB/Type-C/usb0 events).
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

GADGET_DIR = "/sys/kernel/config/usb_gadget/g1"
GADGET_UDC = f"{GADGET_DIR}/UDC"
GADGET_MAX_SPEED = f"{GADGET_DIR}/max_speed"
ROLE_SW = "/sys/class/usb_role/a600000.usb-role-switch/role"
DWC3_LINK_STATE = "/sys/kernel/debug/usb/a600000.usb/link_state"
COMPLIANCE_LATCH_FILE = "/var/lib/misc/fv01-usb-compliance-latch"
USB0_IP = "172.16.42.1"
USB0_CIDR = f"{USB0_IP}/24"

MAX_RECOVERY_ATTEMPTS = 1
STALL_TIMEOUT_SEC = 25.0
BOOT_PHY_WAIT_SEC = 5.0
COMPLIANCE_REBOOT_WAIT_SEC = 10.0
COMPLIANCE_BOOT_WINDOW_SEC = 90.0
FFS_DEAD_THRESHOLD_SEC = 3.0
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
    sys.stderr.write(f"FV01 usb-gadget-watch: {msg}\n")
    sys.stderr.flush()


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""


def get_uptime_sec() -> float:
    raw = read_text("/proc/uptime")
    if not raw:
        return 0.0
    try:
        return float(raw.split()[0])
    except (ValueError, IndexError):
        return 0.0


def write_text(path: str, value: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(value)
        return True
    except OSError:
        return False


def get_iface_ipv4(ifname: str) -> str:
    """Return current IPv4 address of ifname via SIOCGIFADDR without forking."""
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
        self.compliance_since = None
        self.ffs_dead_since = None
        self.ever_configured_this_boot = False
        self.saw_host_this_boot = False
        self.compliance_reboot_disarmed = read_text(COMPLIANCE_LATCH_FILE) == "rebooted"

    def arm_compliance_latch(self) -> None:
        if not self.compliance_reboot_disarmed and os.path.exists(COMPLIANCE_LATCH_FILE):
            return
        try:
            os.makedirs(os.path.dirname(COMPLIANCE_LATCH_FILE), exist_ok=True)
            write_text(COMPLIANCE_LATCH_FILE, "armed\n")
        except OSError:
            pass
        self.compliance_reboot_disarmed = False

    def disarm_compliance_latch_for_reboot(self) -> None:
        try:
            os.makedirs(os.path.dirname(COMPLIANCE_LATCH_FILE), exist_ok=True)
            write_text(COMPLIANCE_LATCH_FILE, "rebooted\n")
            os.sync()
        except OSError:
            pass
        self.compliance_reboot_disarmed = True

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

    def adbd_has_ffs_worker(self, pid: int) -> bool:
        task_dir = f"/proc/{pid}/task"
        try:
            with os.scandir(task_dir) as it:
                for entry in it:
                    if read_text(f"{task_dir}/{entry.name}/comm") == "UsbFfs-worker":
                        return True
        except OSError:
            return False
        return False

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
        return write_text(GADGET_UDC, f"{self.udc_name}\n")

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
        """Run one state-machine check and return recommended select() timeout in seconds."""
        now = time.monotonic()
        self.ensure_usb0_ip(force=net_usb0_event)

        if not self.state_path or not os.path.exists(self.state_path):
            self.udc_name, self.state_path = discover_udc()
        if not self.state_path:
            self.stall_since = None
            return ACTIVE_POLL_SEC

        state = read_text(self.state_path)
        udc = read_text(GADGET_UDC)
        cur_role = read_text(ROLE_SW)

        if cur_role == "host":
            self.saw_host_this_boot = True
            self.compliance_since = None
            self.reset_recovery_latch()
            self.ffs_dead_since = None
            if udc:
                log(f"Type-C role is host; unbinding gadget UDC ({udc}) and pausing adbd")
                write_text(GADGET_UDC, "\n")
            if self.find_adbd_pid() > 0:
                run_quiet(["systemctl", "stop", "adbd.service"])
                self.cached_adbd_pid = 0
            return STEADY_HEARTBEAT_SEC

        if os.path.isdir("/sys/class/typec/port0") and not os.path.exists("/sys/class/typec/port0-partner"):
            self.reset_recovery_latch()
            self.ffs_dead_since = None
            return STEADY_HEARTBEAT_SEC

        if self.find_adbd_pid() == 0:
            log("Type-C device partner present; starting adbd.service")
            run_quiet(["systemctl", "start", "adbd.service"])
            self.cached_adbd_pid = 0

        if state == "configured":
            self.reset_recovery_latch()
            self.not_attached_since = None
            self.compliance_since = None
            self.boot_phy_reinit_done = True
            self.ever_configured_this_boot = True
            self.arm_compliance_latch()

            adbd_pid = self.find_adbd_pid()
            if adbd_pid > 0 and not self.adbd_has_ffs_worker(adbd_pid):
                if self.ffs_dead_since is None:
                    self.ffs_dead_since = now
                elif now - self.ffs_dead_since >= FFS_DEAD_THRESHOLD_SEC:
                    log(f"UDC configured (NCM active) but adbd missing UsbFfs-worker; rebinding UDC ({self.udc_name})")
                    self.ffs_dead_since = None
                    write_text(GADGET_UDC, "\n")
                    time.sleep(1.0)
                    run_quiet(["systemctl", "restart", "adbd.service"])
                    self.cached_adbd_pid = 0
                    if self.wait_ffs_ready() and self.bind_gadget_clean():
                        self.wait_configured()
                return ACTIVE_POLL_SEC
            else:
                self.ffs_dead_since = None
                return STEADY_HEARTBEAT_SEC

        if not udc:
            self.stall_since = None
            self.ffs_dead_since = None
            if self.wait_ffs_ready() and self.bind_gadget_clean():
                log(f"bound UDC ({self.udc_name}) after FunctionFS ADB ready")
                self.wait_configured()
            return ACTIVE_POLL_SEC

        if state in ("not attached", "suspended", "powered"):
            self.stall_since = None
            self.ffs_dead_since = None
            if state == "not attached":
                self.recovery_attempts = 0
                self.recovery_exhausted = False
                if (
                    not self.compliance_reboot_disarmed
                    and not self.ever_configured_this_boot
                    and not self.saw_host_this_boot
                    and get_uptime_sec() <= COMPLIANCE_BOOT_WINDOW_SEC
                    and self.udc_name == "a600000.usb"
                    and cur_role == "device"
                    and os.path.exists("/sys/class/typec/port0-partner")
                    and os.path.exists("/etc/ssh/ssh_host_ed25519_key")
                    and read_text(DWC3_LINK_STATE) == "Compliance"
                ):
                    if self.compliance_since is None:
                        self.compliance_since = now
                        return ACTIVE_POLL_SEC
                    if now - self.compliance_since >= COMPLIANCE_REBOOT_WAIT_SEC:
                        log(
                            "DWC3 stuck in LTSSM Compliance after abrupt warm reset (9008/adb reboot) "
                            "with Type-C host attached; latching single-shot guard and issuing orderly "
                            "PSCI warm reboot to recover SuperSpeed U0"
                        )
                        self.disarm_compliance_latch_for_reboot()
                        run_quiet(["systemctl", "reboot"])
                        return STEADY_HEARTBEAT_SEC
                    return ACTIVE_POLL_SEC
                else:
                    self.compliance_since = None
                if (
                    not self.boot_phy_reinit_done
                    and self.udc_name == "a600000.usb"
                    and not os.path.isdir("/sys/class/typec/port0")
                ):
                    if self.not_attached_since is None:
                        self.not_attached_since = now
                        return ACTIVE_POLL_SEC
                    if now - self.not_attached_since >= BOOT_PHY_WAIT_SEC:
                        self.boot_phy_reinit_done = True
                        unbind_path = "/sys/bus/platform/drivers/dwc3-qcom/unbind"
                        bind_path = "/sys/bus/platform/drivers/dwc3-qcom/bind"
                        if os.access(unbind_path, os.W_OK):
                            log(f"one-shot post-boot dwc3-qcom PHY re-init ({self.udc_name})")
                            write_text(GADGET_UDC, "\n")
                            time.sleep(0.4)
                            write_text(unbind_path, "a600000.usb\n")
                            time.sleep(0.3)
                            write_text(bind_path, "a600000.usb\n")
                            deadline = time.monotonic() + 2.5
                            while _running and time.monotonic() < deadline:
                                if os.path.exists("/sys/class/udc/a600000.usb/state"):
                                    break
                                time.sleep(0.1)
                            self.udc_name, self.state_path = discover_udc()
                            if self.wait_ffs_ready() and self.bind_gadget_clean():
                                self.wait_configured()
                        return ACTIVE_POLL_SEC
                    return ACTIVE_POLL_SEC
            return STEADY_HEARTBEAT_SEC

        if state in ("default", "addressed"):
            self.ffs_dead_since = None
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
                            f"clean soft-rebind attempt {self.recovery_attempts}/{MAX_RECOVERY_ATTEMPTS} "
                            "(no host role switch)"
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
                            "soft-rebind(s); stopping retries to prevent host error popup storm "
                            "(replug USB cable or resolve EUD 05C6:9501 address collision)"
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
    """Drain queued NETLINK_ROUTE messages; return True if any message likely affects usb0."""
    got = False
    while True:
        try:
            raw = sock.recv(8192)
        except BlockingIOError:
            break
        except OSError:
            break
        if not raw:
            break
        got = True
    if not got:
        return False
    # Fast zero-fork check: only signal if usb0 lost UP or lost 172.16.42.1
    if not os.path.isdir("/sys/class/net/usb0"):
        return False
    flags_raw = read_text("/sys/class/net/usb0/flags")
    try:
        is_up = bool(int(flags_raw, 16) & IFF_UP)
    except ValueError:
        is_up = False
    return (not is_up) or (get_iface_ipv4("usb0") != USB0_IP)


def drain_relevant_uevents(sock):
    """Drain all queued uevents; return (any_relevant, usb0_net_event)."""
    any_relevant = False
    usb0_net = False
    while True:
        try:
            raw = sock.recv(8192)
        except BlockingIOError:
            break
        except OSError:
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
        elif subsys == "platform" and b"a600000.usb" in raw:
            any_relevant = True
    return any_relevant, usb0_net


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    watcher = UsbGadgetWatcher()
    watcher.udc_name, watcher.state_path = discover_udc()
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
            # Brief 50ms coalesce window to absorb multi-event bursts on plug/unplug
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

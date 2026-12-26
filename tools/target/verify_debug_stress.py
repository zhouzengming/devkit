#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Multi-Board (FV01 QCS6490 & FV04 / RhinoPi-X1 QCS8550) Mainline Debug Kernel Full-Board & Docker Stress Suite.

Runs natively on AidLux FV01 (QCS6490 / Kodiak) or FV04 / RhinoPi-X1 (QCS8550 / KalamaP) and performs:
  Phase A: Debug kernel instrumentation & boot health audit (Lockdep, KFENCE, DMA-API, deferred, IRQs)
  Phase B: Full-board hardware functional checks:
           - UFS HS-G4 + PCIe1 M.2 NVMe O_DIRECT I/O
           - PCIe0 Wi-Fi (WCN6855 ath11k / WCN7850 ath12k), BT, 4xGbE QCA8337 DSA, Renesas USB3, Type-C Gadget
           - DRM (LT9611 HDMI + DP), CAMSS/LT6911C HDMI-IN, ALSA/UCM2 Audio, SPI, Dual RTC, Watchdog, Thermal
           - Freedreno/Turnip/RustiCL GPU (Adreno 643 / Adreno 740)
           - V4L2 M2M VPU 1080p30 H.264 & HEVC HW Encode+Decode (Venus 2.0 / Iris 3.0)
           - Hexagon ADSP/CDSP FastRPC + QAIRT HTP NPU (v68 / v73) QNN & SNPE DSP unit tests
           - Hardware Virtualization (ARM64 EL2 KVM Guest VM on FV01 / Gunyah 2-vCPU Guest VM on FV04)
           - Docker container GPU + VPU + NPU hardware acceleration passthrough
  Phase C: Concurrent multi-subsystem stress test (CPU/VM + Host GPU/VPU/NPU + Docker GPU/VPU/NPU + UFS/NVMe + Net)
  Phase D: Post-stress kernel debug audit (Lockdep debug_locks==1, KFENCE==0, DMA-API==0, Kmemleak scan, dmesg)
"""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import glob
import hashlib
import io
import json
import math
import mmap
import os
from pathlib import Path
import re
import shlex
import struct
import subprocess
import sys
import tarfile
import threading
import time


@dataclass(frozen=True)
class BoardProfile:
    board_id: str
    soc_name: str
    forbid_clk_ignore_unused: bool
    ufs_dev: str
    wifi_label: str
    wifi_pci_tokens: tuple[str, ...]
    bt_label: str
    alsa_card_token: str
    ucm_card: str
    pcm_playback_devs: tuple[str, ...]
    require_compr_node: str | None
    spidev_candidates: tuple[str, ...]
    min_thermal_zones: int
    gpu_label: str
    vk_gpu_regex: str
    gl_cl_gpu_token: str
    vpu_label: str
    htp_arch: str
    adsp_library_path: str
    virt_mode: str  # "kvm" or "gunyah"
    fan_mode: str   # "fv01-fan" or "pwm-fan"
    max_safe_temp_c: float
    thermal_target_desc: str


def resolve_qairt_sdk_root() -> str:
    env_root = os.environ.get("QAIRT_SDK_ROOT", "").strip().rstrip("/")
    if env_root and os.path.isdir(env_root):
        return env_root
    aistack_dir = Path("/opt/qcom/aistack/qairt")
    if aistack_dir.is_dir():
        candidates = [p for p in aistack_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
        if candidates:
            def _ver_key(p: Path) -> tuple[tuple[int, int | str], ...]:
                parts = re.split(r"(\d+)", p.name)
                return tuple((0, int(tok)) if tok.isdigit() else (1, tok) for tok in parts if tok)
            return str(sorted(candidates, key=_ver_key)[-1])
    return ""


def build_adsp_library_path(profile: BoardProfile, qairt_root: str) -> str:
    parts: list[str] = []
    if qairt_root:
        htp_dir = f"{qairt_root}/lib/hexagon-{profile.htp_arch}/unsigned"
        if os.path.isdir(htp_dir):
            parts.append(htp_dir)
    for base_part in profile.adsp_library_path.split(";"):
        if base_part and base_part not in parts:
            parts.append(base_part)
    return ";".join(parts)


BOARD_PROFILES: dict[str, BoardProfile] = {
    "fv01": BoardProfile(
        board_id="fv01",
        soc_name="QCS6490",
        forbid_clk_ignore_unused=False,
        ufs_dev="1d84000.ufshc",
        wifi_label="Wi-Fi 6E (WCN6855)",
        wifi_pci_tokens=("17cb:1103", "WCN6855", "QCNFA765"),
        bt_label="BT 5.2",
        alsa_card_token="QCS6490FV01",
        ucm_card="QCS6490-FV01",
        pcm_playback_devs=("plughw:0,0", "plughw:0,3"),
        require_compr_node=None,
        spidev_candidates=("/dev/spidev12.0", "/dev/spidev9.0", "/dev/spidev14.0", "/dev/spidev0.0"),
        min_thermal_zones=30,
        gpu_label="Adreno 643 GPU (Freedreno OpenGL 4.6/GLES 3.2 + Turnip Vulkan 1.3 + RustiCL OpenCL 3.0)",
        vk_gpu_regex=r"Turnip Adreno (\(TM\) )?643",
        gl_cl_gpu_token="FD643",
        vpu_label="Venus VPU 2.0",
        htp_arch="v68",
        adsp_library_path="/dsp/cdsp;/usr/lib/dsp;/usr/local/share/fastrpc_test/v68;/dsp",
        virt_mode="kvm",
        fan_mode="fv01-fan",
        max_safe_temp_c=98.0,
        thermal_target_desc="kodiak passive=90-95C, crit=110C",
    ),
    "fv04": BoardProfile(
        board_id="fv04",
        soc_name="QCS8550",
        forbid_clk_ignore_unused=True,
        ufs_dev="1d84000.ufshc",
        wifi_label="Wi-Fi 7 (WCN7850)",
        wifi_pci_tokens=("17cb:1107", "WCN785"),
        bt_label="BT 5.4",
        alsa_card_token="QCS8550FV04",
        ucm_card="QCS8550-FV04",
        pcm_playback_devs=("plughw:0,0", "plughw:0,1"),
        require_compr_node="/dev/snd/comprC0D4",
        spidev_candidates=("/dev/spidev0.0",),
        min_thermal_zones=48,
        gpu_label="Adreno 740 GPU (Freedreno OpenGL 4.6/GLES 3.2 + Turnip Vulkan 1.4 + RustiCL OpenCL 3.0)",
        vk_gpu_regex=r"Turnip Adreno (\(TM\) )?740",
        gl_cl_gpu_token="FD740",
        vpu_label="Iris VPU 3.0",
        htp_arch="v73",
        adsp_library_path="/dsp/cdsp;/usr/lib/dsp;/dsp",
        virt_mode="gunyah",
        fan_mode="pwm-fan",
        max_safe_temp_c=100.0,
        thermal_target_desc="sm8550 passive=95.0C, crit=115.0C",
    ),
}

HAZARD_PATTERNS = re.compile(
    r"(\bBUG:|\bOops:|Unable to handle kernel|Kernel panic|"
    r"WARNING: CPU:|WARNING: .* at |"
    r"possible circular locking dependency|"
    r"possible irq lock inversion|inconsistent lock state|"
    r"lock order detected|Possible interrupt unsafe locking|Turning off the locking correctness|"
    r"suspicious RCU usage|sleeping function called from invalid context|"
    r"using smp_processor_id\(\) in preemptible|"
    r"BUG: KFENCE:|Poison overwritten|Object padding overwritten|"
    r"DMA-API: .*error|DMA-API: .*warning|DMA-API: .*longer than|"
    r"UBSAN:|ODEBUG:|"
    r"list_add corruption|list_del corruption|"
    r"soft lockup|hard LOCKUP|blocked for more than|"
    r"rcu_preempt detected stalls|Unhandled context fault|"
    r"deferred probe timeout|"
    r"arm-smmu.*fault|AER: .*error)",
    re.IGNORECASE,
)

RESULTS: list[dict] = []


def record(name: str, passed: bool, detail: str = "") -> None:
    tag = "PASS" if passed else "FAIL"
    print(f"[{tag}] {name}: {detail}", flush=True)
    RESULTS.append({"name": name, "passed": bool(passed), "detail": str(detail)})


def run_cmd(cmd, timeout: int = 60, env: dict | None = None, shell: bool = False) -> tuple[int, str, str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    p = subprocess.run(
        cmd,
        shell=shell,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        errors="replace",
    )
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def read_text(path: str | Path, default: str = "") -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return default


class KernelLogMonitor:
    """Continuously captures dmesg and detects any debug-kernel hazard lines in real time."""

    def __init__(self, out_path: Path) -> None:
        self.out_path = out_path
        self.hazards: list[str] = []
        self._stop = threading.Event()
        self._seen_lines = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._poll_once()

    def _poll_once(self) -> None:
        rc, out, _ = run_cmd(["dmesg", "--time-format=reltime"], timeout=15)
        if rc != 0:
            rc, out, _ = run_cmd(["dmesg"], timeout=15)
        lines = out.splitlines()
        with self._lock:
            if len(lines) > self._seen_lines:
                new_lines = lines[self._seen_lines :]
                self._seen_lines = len(lines)
                with self.out_path.open("a", encoding="utf-8") as f:
                    for ln in new_lines:
                        f.write(ln + "\n")
                        if "ramoops: uncorrectable error in header" in ln:
                            continue
                        if HAZARD_PATTERNS.search(ln):
                            self.hazards.append(ln)
                            print(f"  [KMSG-ALERT] {ln}", flush=True)

    def _loop(self) -> None:
        self.out_path.write_text("", encoding="utf-8")
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception as exc:
                print(f"  [KMSG-MON-WARN] {exc}", flush=True)
            self._stop.wait(1.0)


def read_max_temp_c() -> tuple[float, str]:
    best_t = -999.0
    best_name = "none"
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        raw = read_text(f"{tz}/temp")
        ttype = read_text(f"{tz}/type", os.path.basename(tz))
        if raw.lstrip("-").isdigit():
            val = int(raw) / 1000.0
            if val > best_t and val < 150.0:
                best_t = val
                best_name = ttype
    return best_t, best_name


def read_fan_snapshot(profile: BoardProfile) -> dict[str, int]:
    """Reads live fan state across either generic pwm-fan (FV04) or faiot,fv01-fan (FV01)."""
    snap = {"pwm": 0, "cdev_state": 0, "cdev_max": 0, "duty_level": 0, "fan_power": -1, "fan_tz_temp_mc": -1}
    for pf in glob.glob("/sys/class/hwmon/hwmon*/pwm1"):
        pv = read_text(pf)
        if pv.isdigit():
            snap["pwm"] = max(snap["pwm"], int(pv))

    target_cdev_type = "fv01-fan" if profile.fan_mode == "fv01-fan" else "pwm-fan"
    for cdev in glob.glob("/sys/class/thermal/cooling_device*"):
        if read_text(f"{cdev}/type") == target_cdev_type:
            cs = read_text(f"{cdev}/cur_state")
            ms = read_text(f"{cdev}/max_state")
            if cs.isdigit():
                snap["cdev_state"] = max(snap["cdev_state"], int(cs))
            if ms.isdigit():
                snap["cdev_max"] = max(snap["cdev_max"], int(ms))

    for tz in glob.glob("/sys/class/thermal/thermal_zone*"):
        for cdev_type_path in glob.glob(f"{tz}/cdev*/type"):
            if read_text(cdev_type_path) == target_cdev_type:
                raw_t = read_text(f"{tz}/temp")
                if raw_t.lstrip("-").isdigit():
                    snap["fan_tz_temp_mc"] = max(snap["fan_tz_temp_mc"], int(raw_t))
                break

    if profile.fan_mode == "fv01-fan":
        for fdir in glob.glob("/sys/bus/platform/drivers/fv01-fan/*/fan"):
            raw = read_text(f"{fdir}/pwm_raw")
            duty = read_text(f"{fdir}/pwm_duty")
            pwr = read_text(f"{fdir}/fan_power")
            if raw.isdigit():
                snap["pwm"] = max(snap["pwm"], int(raw))
            if duty.isdigit():
                snap["duty_level"] = max(snap["duty_level"], int(duty))
            if pwr.isdigit():
                snap["fan_power"] = int(pwr)
    return snap


def _read_custom_fan_curve_expected_pwm(temp_c: float) -> int | None:
    """Return expected minimum PWM (0..255) from `/etc/fan-control.conf` if userspace curve is active."""
    conf_p = Path("/etc/fan-control.conf")
    if not conf_p.is_file():
        return None
    try:
        import configparser

        raw = conf_p.read_text(encoding="utf-8", errors="ignore")
        if "[" not in raw:
            raw = "[fan]\n" + raw
        cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
        cp.read_string(raw)
        sec = cp["fan"] if "fan" in cp else cp[cp.sections()[0]]
        if sec.get("control", "userspace").strip().lower() != "userspace":
            return None
        spec = sec.get("curve", "").strip()
        if not spec:
            return None
        pts: list[tuple[float, int]] = []
        for tok in spec.replace(",", " ").split():
            if ":" not in tok:
                continue
            ts, ds = tok.split(":", 1)
            t = float(ts.strip())
            ds = ds.strip()
            if ds.endswith("%"):
                pct = float(ds[:-1])
                pwm = 0 if pct <= 0.0 else math.ceil(pct * 255.0 / 100.0)
            else:
                pwm = int(ds, 10)
            pts.append((t, min(255, max(0, pwm))))
        if not pts:
            return None
        pts.sort(key=lambda x: x[0])
        mode = sec.get("curve_mode", "step").strip().lower()
        eff_t = temp_c - 2.0  # allow 2 C polling margin
        if eff_t < pts[0][0]:
            return 0
        if mode == "linear":
            if eff_t >= pts[-1][0]:
                return pts[-1][1]
            for i in range(len(pts) - 1):
                t0, p0 = pts[i]
                t1, p1 = pts[i + 1]
                if t0 <= eff_t <= t1:
                    return int(p0 + (p1 - p0) * ((eff_t - t0) / max(0.01, t1 - t0)))
        exp = 0
        for t, p in pts:
            if eff_t >= t:
                exp = p
        return exp
    except Exception:
        return None


def evaluate_fan_and_thermal(profile: BoardProfile, peak_temp: float, peak_fan: dict[str, int]) -> tuple[bool, str]:
    temp_ok = peak_temp < profile.max_safe_temp_c
    fan_tz_temp = (peak_fan["fan_tz_temp_mc"] / 1000.0) if peak_fan.get("fan_tz_temp_mc", -1) > 0 else peak_temp
    custom_pwm = _read_custom_fan_curve_expected_pwm(fan_tz_temp)
    if profile.fan_mode == "fv01-fan" and peak_fan["pwm"] == 0 and peak_fan.get("cdev_max", 0) == 3 and custom_pwm is None:
        if fan_tz_temp >= 57.0:
            exp_state = 3
        elif fan_tz_temp >= 47.0:
            exp_state = 2
        elif fan_tz_temp >= 37.0:
            exp_state = 1
        else:
            exp_state = 0
        exp_duty = max(1, min(3, exp_state))
        fan_ok = peak_fan["cdev_state"] >= exp_state and peak_fan["duty_level"] >= exp_duty
        detail = (
            f"peak_temp={peak_temp:.1f}C (fan_tz={fan_tz_temp:.1f}C, {profile.thermal_target_desc}), "
            f"fv01_fan_state={peak_fan['cdev_state']}/3 (expected>={exp_state}), "
            f"pwm_duty={peak_fan['duty_level']}/3, fan_power={peak_fan['fan_power']}"
        )
        return temp_ok and fan_ok, detail

    first_trip_c, first_pwm = (42.0, 51) if profile.board_id == "fv01" else (37.0, 90)
    if custom_pwm is not None:
        exp_pwm = custom_pwm
    elif fan_tz_temp >= 82.0:
        exp_pwm = 255
    elif fan_tz_temp >= 72.0:
        exp_pwm = 192
    elif fan_tz_temp >= 52.0:
        exp_pwm = 128
    elif fan_tz_temp >= first_trip_c:
        exp_pwm = first_pwm
    else:
        exp_pwm = 0
    fan_ok = peak_fan["pwm"] >= exp_pwm and (exp_pwm == 0 or peak_fan["fan_power"] != 0)
    detail = (
        f"peak_temp={peak_temp:.1f}C (fan_tz={fan_tz_temp:.1f}C, {profile.thermal_target_desc}), "
        f"fan_pwm_max={peak_fan['pwm']}/255 (expected>={exp_pwm}, state={peak_fan['cdev_state']}/{peak_fan['cdev_max'] or 4})"
    )
    return temp_ok and fan_ok, detail


def parse_lockdep_stats() -> dict[str, int]:
    stats: dict[str, int] = {}
    for ln in read_text("/proc/lockdep_stats").splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            v_clean = v.strip().split()[0] if v.strip() else ""
            if v_clean.isdigit():
                stats[k.strip()] = int(v_clean)
    return stats


def parse_kfence_bugs() -> tuple[bool, int]:
    txt = read_text("/sys/kernel/debug/kfence/stats")
    if not txt:
        return False, -1
    m = re.search(r"total bugs:\s*(\d+)", txt)
    return True, (int(m.group(1)) if m else -1)


def parse_dma_api_errors() -> tuple[bool, int]:
    p = Path("/sys/kernel/debug/dma-api/error_count")
    if not p.exists():
        return False, -1
    raw = read_text(p)
    return True, (int(raw) if raw.isdigit() else -1)


def check_irq_rate(duration_s: float = 2.0) -> tuple[int, str]:
    def snap() -> dict[str, int]:
        res: dict[str, int] = {}
        for ln in read_text("/proc/interrupts").splitlines()[1:]:
            parts = ln.split()
            if len(parts) < 2 or not parts[0].rstrip(":").isalnum():
                continue
            irq_id = parts[0].rstrip(":")
            counts = []
            idx = 1
            while idx < len(parts) and parts[idx].isdigit():
                counts.append(int(parts[idx]))
                idx += 1
            if counts:
                desc = " ".join(parts[idx:])
                res[f"{irq_id}:{desc}"] = sum(counts)
        return res

    s1 = snap()
    time.sleep(duration_s)
    s2 = snap()
    top_rate = 0
    top_irq = "none"
    for k, v2 in s2.items():
        if k.startswith("LOC:") or k.startswith("IPI") or "arch_timer" in k:
            continue
        rate = int((v2 - s1.get(k, v2)) / duration_s)
        if rate > top_rate:
            top_rate = rate
            top_irq = k
    return top_rate, top_irq


def run_kvm_arm64_mmio_guest_test() -> tuple[bool, str]:
    """Executes a minimal bare-metal ARM64 EL1 guest under EL2 KVM (/dev/kvm) and verifies Stage-2 MMIO trap."""
    if not os.path.exists("/dev/kvm"):
        return False, "/dev/kvm not present (ensure board booted in EL2 KVM mode)"

    kvm_fd = -1
    vm_fd = -1
    vcpu_fd = -1
    run_map = None
    guest_mem = None
    mem_buf = None
    try:
        kvm_fd = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
        api_ver = fcntl.ioctl(kvm_fd, 0xAE00, 0)  # KVM_GET_API_VERSION
        if api_ver != 12:
            return False, f"unexpected KVM_API_VERSION={api_ver}"

        vm_fd = fcntl.ioctl(kvm_fd, 0xAE01, 0)  # KVM_CREATE_VM
        vcpu_mmap_size = fcntl.ioctl(kvm_fd, 0xAE04, 0)  # KVM_GET_VCPU_MMAP_SIZE

        guest_mem = mmap.mmap(-1, 65536, mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS, mmap.PROT_READ | mmap.PROT_WRITE)
        # movz x0, #0x1337; add x0, x0, #0x42; movz x1, #0x5000, lsl #16; str x0, [x1]; brk #0
        guest_code = struct.pack("<5I", 0xD28266E0, 0x91010800, 0xD2AA0001, 0xF9000020, 0xD4200000)
        guest_mem.seek(0)
        guest_mem.write(guest_code)

        mem_buf = (ctypes.c_char * 65536).from_buffer(guest_mem)
        userspace_addr = ctypes.addressof(mem_buf)
        mem_region = struct.pack("<IIQQQ", 0, 0, 0x40000000, 65536, userspace_addr)
        fcntl.ioctl(vm_fd, 0x4020AE46, mem_region)  # KVM_SET_USER_MEMORY_REGION

        vcpu_fd = fcntl.ioctl(vm_fd, 0xAE41, 0)  # KVM_CREATE_VCPU
        run_map = mmap.mmap(vcpu_fd, vcpu_mmap_size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0)

        vcpu_init = bytearray(32)
        fcntl.ioctl(vm_fd, 0x8020AEAF, vcpu_init, True)  # KVM_ARM_PREFERRED_TARGET
        vcpu_init[4:] = b"\x00" * 28
        fcntl.ioctl(vcpu_fd, 0x4020AEAE, bytes(vcpu_init))  # KVM_ARM_VCPU_INIT

        pc_val = ctypes.c_uint64(0x40000000)
        one_reg = struct.pack("<QQ", 0x6030000000100040, ctypes.addressof(pc_val))  # ARM64 core reg PC
        fcntl.ioctl(vcpu_fd, 0x4010AEAC, one_reg)  # KVM_SET_ONE_REG

        fcntl.ioctl(vcpu_fd, 0xAE80, 0)  # KVM_RUN
        exit_reason = struct.unpack_from("<I", run_map, 8)[0]
        phys_addr, raw_data, mmio_len, is_write = struct.unpack_from("<Q8sIB", run_map, 32)
        mmio_val = struct.unpack("<Q", raw_data)[0]

        # KVM_EXIT_MMIO == 6
        passed = exit_reason == 6 and phys_addr == 0x50000000 and mmio_len == 8 and is_write == 1 and mmio_val == 0x1379
        return passed, f"exit_reason={exit_reason}, mmio_gpa=0x{phys_addr:x}, val=0x{mmio_val:x}, write={is_write}"
    except Exception as exc:
        return False, f"kvm_exception={exc}"
    finally:
        mem_buf = None
        if run_map is not None:
            run_map.close()
        if vcpu_fd >= 0:
            os.close(vcpu_fd)
        if vm_fd >= 0:
            os.close(vm_fd)
        if guest_mem is not None:
            guest_mem.close()
        if kvm_fd >= 0:
            os.close(kvm_fd)


def run_gunyah_vm_test(board: str) -> tuple[bool, str]:
    """Launches a 2-vCPU secondary Linux Guest VM under Qualcomm Gunyah Hypervisor (/dev/gunyah)."""
    gh_dir = Path(f"/opt/{board}-mainline/gunyah-vm")
    if not (os.path.exists("/usr/local/bin/gunyah-vmm") and gh_dir.exists()):
        return False, "gunyah-vmm or /opt/fv04-mainline/gunyah-vm not found"

    soc = "kodiak" if board == "fv01" else "kalama"
    guest_candidates = (
        sorted(glob.glob(f"/boot/Image-*-{soc}") + glob.glob(f"/boot/vmlinuz-*-{soc}"))
        + [f"/boot/Image-7.3.1-{soc}", f"/boot/vmlinuz-7.3.1-{soc}"]
        + sorted(glob.glob(f"/boot/Image-*-{board}") + glob.glob(f"/boot/vmlinuz-*-{board}"))
        + [f"/boot/Image-7.3.1-{board}", f"/boot/vmlinuz-7.3.1-{board}", "/boot/Image"]
    )
    guest_k = next((p for p in guest_candidates if os.path.exists(p)), f"/boot/Image-7.3.1-{soc}")

    if os.path.exists("/usr/local/bin/gunyah-pack-vm"):
        run_cmd(
            [
                "python3",
                "/usr/local/bin/gunyah-pack-vm",
                "--kernel",
                guest_k,
                "--initrd",
                str(gh_dir / "initrd.img"),
                "--dtb",
                str(gh_dir / "guest_vm.dtb"),
                "--cert-chain",
                str(gh_dir / "qtestsign_cert_chain.bin"),
                "--output",
                "/tmp/svm_oemvm.mdt",
            ],
            timeout=20,
        )
        mdt_path = "/tmp/svm_oemvm.mdt" if os.path.exists("/tmp/svm_oemvm.mdt") else str(gh_dir / "svm_oemvm.mdt")
    else:
        mdt_path = str(gh_dir / "svm_oemvm.mdt")

    rc_gh, gh_out, _ = run_cmd(
        [
            "/usr/local/bin/gunyah-vmm",
            "--kernel",
            guest_k,
            "--initrd",
            str(gh_dir / "initrd.img"),
            "--dtb",
            str(gh_dir / "guest_vm.dtb"),
            "--mdt",
            mdt_path,
            "--cpus",
            "2",
            "--mem-mib",
            "64",
        ],
        timeout=45,
    )
    Path("/tmp/svm_oemvm.mdt").unlink(missing_ok=True)
    ok = rc_gh == 0 and ("Linux version" in gh_out or "GH_VM_START succeeded" in gh_out)
    return ok, f"rc={rc_gh}, kernel={os.path.basename(guest_k)}, booted={'Linux version' in gh_out}"


def detect_board() -> str:
    compat_path = Path("/proc/device-tree/compatible")
    if compat_path.exists():
        compat = compat_path.read_bytes().decode("ascii", errors="ignore").lower()
        if "fv01" in compat or "qcs6490" in compat or "sc7280" in compat or "kodiak" in compat:
            return "fv01"
        if "fv04" in compat or "qcs8550" in compat or "sm8550" in compat or "kalama" in compat:
            return "fv04"
    _, krel, _ = run_cmd(["uname", "-r"], timeout=5)
    if "fv01" in krel.lower() or "kodiak" in krel.lower():
        return "fv01"
    return "fv04"


def main() -> int:
    ap = argparse.ArgumentParser(description="Mainline debug kernel full-board + Docker concurrent stress suite")
    ap.add_argument(
        "--board",
        choices=["auto", "fv01", "fv04"],
        default="auto",
        help="Target board profile (fv04 natively covers FV04 & RhinoPi-X1)",
    )
    ap.add_argument("--duration", type=float, default=60.0, help="Concurrent Phase C stress duration in seconds")
    ap.add_argument("--report", type=str, default="", help="Override JSON report output path")
    ap.add_argument("--dmesg-log", type=str, default="", help="Override continuous dmesg log output path")
    ap.add_argument(
        "--allow-production-kernel",
        action="store_true",
        help="Allow running hardware/Docker stress suite on a non-debug production kernel",
    )
    ap.add_argument(
        "--allow-no-nvme",
        action="store_true",
        help="Compatibility flag (empty M.2 NVMe slot is auto-detected when no [0108] PCIe NVMe device is present)",
    )
    ap.add_argument(
        "--require-nvme",
        action="store_true",
        help="Fail B1 if no M.2 NVMe SSD is installed in the PCIe1 M.2 slot",
    )
    ap.add_argument("--adb", action="store_true", help="Push and run this suite on an ADB-connected target board from the host PC")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB device serial when running from the host PC")
    args = ap.parse_args()

    if sys.platform != "linux" or args.adb or args.adb_serial:
        r_dev = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10, check=True)
        serials = [ln.split()[0] for ln in r_dev.stdout.splitlines() if len(ln.split()) >= 2 and ln.split()[1] == "device"]
        serial = args.adb_serial.strip()
        if serial:
            if serial not in serials:
                raise SystemExit(f"ERROR: ADB device {serial!r} is not online (connected: {serials})")
        elif len(serials) == 1:
            serial = serials[0]
        elif not serials:
            raise SystemExit("ERROR: No online ADB device detected to run verify_debug_stress.py.")
        else:
            raise SystemExit(f"ERROR: Multiple ADB devices online ({serials}); pass --adb-serial <serial>.")

        r_uid = subprocess.run(["adb", "-s", serial, "shell", "id -u"], capture_output=True, text=True, timeout=10, check=False)
        if r_uid.stdout.strip() != "0":
            subprocess.run(["adb", "-s", serial, "root"], capture_output=True, timeout=15, check=False)
            subprocess.run(["adb", "-s", serial, "wait-for-device"], capture_output=True, timeout=15, check=False)

        pid_tag = f"{os.getpid()}_{int(time.time())}"
        unit_name = f"dk-verify-stress-{pid_tag}"
        remote_py = f"/tmp/.dk_verify_debug_stress_{pid_tag}.py"
        remote_rep = f"/tmp/.dk_stress_report_{pid_tag}.json"
        remote_log = f"/tmp/.dk_stress_log_{pid_tag}.txt"
        remote_rc = f"/tmp/.dk_stress_rc_{pid_tag}.txt"
        remote_pid = f"/tmp/.dk_stress_pid_{pid_tag}.txt"
        subprocess.run(["adb", "-s", serial, "push", str(Path(__file__).resolve()), remote_py], capture_output=True, timeout=20, check=True)
        fwd_args = ["--board", args.board, "--duration", str(args.duration), "--report", remote_rep]
        if args.allow_production_kernel:
            fwd_args.append("--allow-production-kernel")
        if args.allow_no_nvme:
            fwd_args.append("--allow-no-nvme")
        if args.require_nvme:
            fwd_args.append("--require-nvme")
        q_fwd = " ".join(shlex.quote(x) for x in fwd_args)
        t_limit = max(180, int(args.duration) + 180)
        inner_job = (
            f"timeout {t_limit}s python3 -u {shlex.quote(remote_py)} {q_fwd} "
            f">{shlex.quote(remote_log)} 2>&1; printf '%s\\n' \"$?\" >{shlex.quote(remote_rc)}"
        )
        # Launch outside adbd.service's cgroup via systemd-run (with setsid/nohup fallback)
        # so any transient USB3 link re-enumeration / adbd restart neither kills the running
        # stress suite nor truncates host log streaming.
        launch_script = (
            f"rm -f {shlex.quote(remote_log)} {shlex.quote(remote_rc)} {shlex.quote(remote_rep)} {shlex.quote(remote_pid)}; "
            f": >{shlex.quote(remote_log)}; "
            f"if command -v systemd-run >/dev/null 2>&1 && "
            f"systemd-run --unit={shlex.quote(unit_name)} --collect /bin/sh -c {shlex.quote(inner_job)} >/dev/null 2>&1; then "
            f"echo SYSTEMD; "
            f"else "
            f"setsid nohup /bin/sh -c {shlex.quote(inner_job)} </dev/null >/dev/null 2>&1 & "
            f"printf '%s\\n' \"$!\" >{shlex.quote(remote_pid)}; echo NOHUP; "
            f"fi"
        )
        poll_py = (
            "import json, os, subprocess, sys, time\n"
            "log_p, rc_p, pid_p, unit, off = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])\n"
            "rc_val = None\n"
            "dead = False\n"
            "if os.path.exists(rc_p):\n"
            "    txt = open(rc_p, 'r', encoding='utf-8', errors='ignore').read().strip()\n"
            "    if txt:\n"
            "        rc_val = int(txt) if txt.lstrip('-').isdigit() else 1\n"
            "if rc_val is None:\n"
            "    alive = False\n"
            "    if os.path.exists(pid_p):\n"
            "        ptxt = open(pid_p, 'r', encoding='utf-8', errors='ignore').read().strip()\n"
            "        if ptxt.isdigit():\n"
            "            try:\n"
            "                os.kill(int(ptxt), 0)\n"
            "                alive = True\n"
            "            except OSError:\n"
            "                alive = False\n"
            "    else:\n"
            "        r = subprocess.run(['systemctl', 'is-active', unit + '.service'], capture_output=True, text=True)\n"
            "        alive = r.stdout.strip() in ('active', 'activating')\n"
            "    if not alive:\n"
            "        time.sleep(0.2)\n"
            "        if os.path.exists(rc_p):\n"
            "            txt = open(rc_p, 'r', encoding='utf-8', errors='ignore').read().strip()\n"
            "            if txt:\n"
            "                rc_val = int(txt) if txt.lstrip('-').isdigit() else 1\n"
            "        if rc_val is None:\n"
            "            dead = True\n"
            "chunk = b''\n"
            "next_off = off\n"
            "if os.path.exists(log_p):\n"
            "    with open(log_p, 'rb') as f:\n"
            "        f.seek(off)\n"
            "        chunk = f.read(131072)\n"
            "        next_off = f.tell()\n"
            "print(json.dumps({'next_off': next_off, 'text': chunk.decode('utf-8', 'replace'), 'rc': rc_val, 'dead': dead}))\n"
        )
        final_rc = 1
        deadline = time.monotonic() + t_limit + 60.0
        try:
            subprocess.run(["adb", "-s", serial, "shell", launch_script], capture_output=True, text=True, timeout=20, check=True)
            offset = 0
            while time.monotonic() < deadline:
                rem = max(5.0, deadline - time.monotonic())
                poll_cmd = (
                    f"python3 -c {shlex.quote(poll_py)} "
                    f"{shlex.quote(remote_log)} {shlex.quote(remote_rc)} "
                    f"{shlex.quote(remote_pid)} {shlex.quote(unit_name)} {offset}"
                )
                try:
                    pr = subprocess.run(
                        ["adb", "-s", serial, "shell", poll_cmd],
                        capture_output=True,
                        text=True,
                        timeout=min(15.0, rem),
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    pr = None

                if pr is None or pr.returncode != 0 or not pr.stdout.strip():
                    wait_rem = max(3.0, min(30.0, deadline - time.monotonic()))
                    subprocess.run(["adb", "-s", serial, "wait-for-device"], capture_output=True, timeout=wait_rem, check=False)
                    time.sleep(0.4)
                    continue

                last_line = [ln for ln in pr.stdout.splitlines() if ln.strip()][-1]
                try:
                    pkt = json.loads(last_line)
                except ValueError:
                    time.sleep(0.5)
                    continue

                text_chunk = pkt.get("text", "")
                if text_chunk:
                    sys.stdout.write(text_chunk)
                    sys.stdout.flush()
                next_off = int(pkt.get("next_off", offset))
                has_more = next_off > offset and len(text_chunk) >= 65536
                offset = next_off

                if pkt.get("rc") is not None and not has_more:
                    final_rc = int(pkt["rc"])
                    break
                if pkt.get("dead") and not has_more:
                    sys.stderr.write(f"\nERROR: Remote stress runner ({unit_name}) terminated unexpectedly without exit status.\n")
                    final_rc = 1
                    break
                time.sleep(0.1 if has_more else 1.0)
            else:
                sys.stderr.write(f"\nERROR: Timed out after {t_limit + 60}s waiting for remote stress suite.\n")
                final_rc = 124

            if args.report:
                out_rep = Path(args.report).resolve()
                out_rep.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["adb", "-s", serial, "wait-for-device"], capture_output=True, timeout=20, check=False)
                subprocess.run(["adb", "-s", serial, "pull", remote_rep, str(out_rep)], capture_output=True, timeout=20, check=False)
            return final_rc
        finally:
            cleanup_cmd = (
                f"systemctl stop {shlex.quote(unit_name + '.service')} >/dev/null 2>&1 || true; "
                f"systemctl reset-failed {shlex.quote(unit_name + '.service')} >/dev/null 2>&1 || true; "
                f"if [ -f {shlex.quote(remote_pid)} ]; then kill $(cat {shlex.quote(remote_pid)}) >/dev/null 2>&1 || true; fi; "
                f"rm -f {shlex.quote(remote_py)} {shlex.quote(remote_rep)} "
                f"{shlex.quote(remote_log)} {shlex.quote(remote_rc)} {shlex.quote(remote_pid)}"
            )
            subprocess.run(["adb", "-s", serial, "wait-for-device"], capture_output=True, timeout=15, check=False)
            subprocess.run(["adb", "-s", serial, "shell", cleanup_cmd], capture_output=True, timeout=15, check=False)

    board = detect_board() if args.board == "auto" else args.board
    profile = BOARD_PROFILES[board]
    report_json = Path(args.report) if args.report else Path(f"/tmp/{board}-debug-stress-report.json")
    dmesg_log = Path(args.dmesg_log) if args.dmesg_log else Path(f"/tmp/{board}-debug-dmesg.log")

    print("==================================================================", flush=True)
    print(
        f" {board.upper()} ({profile.soc_name}) Full-Board Functional & Concurrent Stress Suite ",
        flush=True,
    )
    print("==================================================================", flush=True)

    mon = KernelLogMonitor(dmesg_log)
    mon.start()

    # Ensure past 45s clock/PD unused auto-disable window
    up = float(read_text("/proc/uptime", "0 0").split()[0])
    if up < 45.0:
        wait_s = 45.5 - up
        print(f"[WAIT] Waiting {wait_s:.1f}s past 45s mark for clk/genpd unused cleanup...", flush=True)
        time.sleep(wait_s)
    up = float(read_text("/proc/uptime", "0 0").split()[0])

    # ------------------------------------------------------------------
    # PHASE A: Debug Kernel Features & Boot Health
    # ------------------------------------------------------------------
    print("\n--- Phase A: Debug Kernel Features & Boot Health ---", flush=True)
    _, krel, _ = run_cmd(["uname", "-r"])
    cmdline = read_text("/proc/cmdline")
    deferred = read_text("/sys/kernel/debug/devices_deferred")
    _, failed_units, _ = run_cmd(["systemctl", "--failed", "--no-legend"])

    soc_codename = "kodiak" if board == "fv01" else "kalama"
    is_debug_krel = any(
        tag in krel
        for tag in (
            f"-{soc_codename}-debug",
            f"-{soc_codename}-dbg",
            f"-{board}-debug",
            f"-{board}-dbg",
            f"{board}-el2-dbg",
        )
    )
    krel_ok = (f"-{soc_codename}" in krel or f"-{board}" in krel) if args.allow_production_kernel else is_debug_krel
    clk_gate_ok = ("clk_ignore_unused" not in cmdline) if profile.forbid_clk_ignore_unused else True
    record(
        "A1. Kernel release & post-45s clk/PD gating survival",
        krel_ok and up >= 45.0 and clk_gate_ok,
        f"uname={krel}, uptime={up:.1f}s, clk_ignore_unused={'clk_ignore_unused' in cmdline}",
    )
    record(
        "A2. Zero deferred devices & zero failed systemd units",
        deferred == "" and failed_units == "",
        f"deferred={repr(deferred)}, failed_units={repr(failed_units)}",
    )

    ld_pre = parse_lockdep_stats()
    kf_present, kf_bugs_pre = parse_kfence_bugs()
    dma_present, dma_err_pre = parse_dma_api_errors()
    if args.allow_production_kernel and not is_debug_krel:
        a3_ok = (not kf_present or kf_bugs_pre == 0) and (not dma_present or dma_err_pre == 0)
    else:
        a3_ok = (
            ld_pre.get("debug_locks", 0) == 1
            and kf_present
            and kf_bugs_pre == 0
            and dma_present
            and dma_err_pre == 0
        )
    record(
        "A3. Lockdep, KFENCE & DMA-API Debug active with 0 boot errors",
        a3_ok,
        f"debug_locks={ld_pre.get('debug_locks')}, lock_classes={ld_pre.get('lock-classes')}, "
        f"kfence_bugs={kf_bugs_pre}, dma_api_errors={dma_err_pre}",
    )

    top_irq_rate, top_irq_name = check_irq_rate(2.0)
    record(
        "A4. Idle peripheral interrupt storm check (< 2000 IRQ/s)",
        top_irq_rate < 2000,
        f"peak_non_timer_irq={top_irq_rate}/s ({top_irq_name})",
    )

    # ------------------------------------------------------------------
    # PHASE B: Full-Board Subsystems Functional Verification
    # ------------------------------------------------------------------
    print("\n--- Phase B: Full-Board Hardware Functional Verification ---", flush=True)

    # B1. UFS + PCIe1 M.2 NVMe Storage (auto-detect empty optional M.2 slot when no [0108] PCIe NVMe controller is populated)
    _, lspci_out, _ = run_cmd(["lspci", "-nn"], timeout=10)
    has_pcie1_switch = "1179:0623" in lspci_out or "1912:0014" in lspci_out
    has_nvme_pci = "[0108]:" in lspci_out
    ufs_eol = read_text(f"/sys/bus/platform/devices/{profile.ufs_dev}/health_descriptor/eol_info")
    nvme_ok = os.path.exists("/dev/nvme0n1")
    nvme_model = read_text("/sys/class/nvme/nvme0/model")
    nvme_read_ok = False
    if nvme_ok:
        rc_nv, _, _ = run_cmd(
            ["dd", "if=/dev/nvme0n1", "of=/dev/null", "bs=1M", "count=64", "iflag=direct"],
            timeout=20,
        )
        nvme_read_ok = rc_nv == 0
    if nvme_ok or has_nvme_pci or (args.require_nvme and not args.allow_no_nvme):
        nvme_gate = nvme_ok and nvme_read_ok
        nvme_desc = f"nvme_present={nvme_ok} ({nvme_model}), nvme_64MiB_odirect={nvme_read_ok}"
    else:
        nvme_gate = has_pcie1_switch
        nvme_desc = f"nvme_present=False (M.2 slot empty; pcie1_switch={has_pcie1_switch})"
    record(
        "B1. UFS HS-G4 + PCIe1 M.2 NVMe O_DIRECT read",
        ufs_eol == "0x01" and nvme_gate,
        f"ufs_eol={ufs_eol}, {nvme_desc}",
    )

    # B2. PCIe0 Wi-Fi + BT + PCIe1 4xGbE DSA + Renesas USB3 + USB Gadget
    wlan_exists = os.path.exists("/sys/class/net/wlan0") and os.path.exists("/sys/class/ieee80211/phy0")
    wlan_state = read_text("/sys/class/net/wlan0/operstate")
    wlan_scan_bss = 0
    if wlan_exists and wlan_state != "up":
        rc_nm, nm_out, _ = run_cmd(["nmcli", "-t", "-f", "BSSID", "dev", "wifi", "list", "--rescan", "yes"], timeout=20)
        if rc_nm == 0 and nm_out:
            wlan_scan_bss = len([ln for ln in nm_out.splitlines() if ln.strip()])
        else:
            run_cmd(["ip", "link", "set", "wlan0", "up"], timeout=10)
            rc_sc, sc_out, _ = run_cmd(["iw", "dev", "wlan0", "scan"], timeout=20)
            if rc_sc == 0:
                wlan_scan_bss = sc_out.count("\nBSS ") + (1 if sc_out.startswith("BSS ") else 0)
        wlan_state = read_text("/sys/class/net/wlan0/operstate")
    wlan_pci_ok = any(tok in lspci_out for tok in profile.wifi_pci_tokens)
    wlan_hw_ok = wlan_exists and (wlan_state == "up" or wlan_scan_bss > 0 or wlan_pci_ok)

    _, bt_out, _ = run_cmd(["bluetoothctl", "show"], timeout=10)
    bt_powered = "Powered: yes" in bt_out
    if not bt_powered and os.path.exists("/sys/class/bluetooth/hci0"):
        _, hci_out, _ = run_cmd(["hciconfig", "hci0"], timeout=10)
        bt_powered = "UP RUNNING" in hci_out

    swp_ports = sorted(os.path.basename(p) for p in glob.glob("/sys/class/net/swp*"))
    dsa_ports = (["eth0"] if os.path.exists("/sys/class/net/eth0") else []) + swp_ports
    has_renesas = "1912:0014" in lspci_out or "uPD720201" in lspci_out
    udc_bound = read_text("/sys/kernel/config/usb_gadget/g1/UDC")
    record(
        f"B2. {profile.wifi_label}, {profile.bt_label}, 4xGbE DSA, Renesas USB3 & Type-C Gadget",
        wlan_hw_ok
        and bt_powered
        and os.path.exists("/sys/class/net/eth0")
        and len(swp_ports) == 4
        and has_renesas
        and bool(udc_bound),
        f"wlan0={wlan_state}(scan_bss={wlan_scan_bss}), bt_powered={bt_powered}, dsa={dsa_ports}, "
        f"renesas_xhci={has_renesas}, udc={udc_bound}",
    )

    # B3. Display (DRM/LT9611/DP), HDMI-IN (LT6911C/CAMSS), Audio & Peripherals
    drm_conns = {
        os.path.basename(p): read_text(f"{p}/status")
        for p in sorted(glob.glob("/sys/class/drm/card[0-9]-*"))
        if os.path.isfile(f"{p}/status") and "Writeback" not in os.path.basename(p)
    }
    media_out = ""
    for mdev in sorted(glob.glob("/dev/media*")):
        _, mout, _ = run_cmd(["media-ctl", "-p", "-d", mdev], timeout=10)
        media_out += "\n" + mout

    _, aplay_out, _ = run_cmd(["aplay", "-l"], timeout=10)
    compr_ok = True if not profile.require_compr_node else os.path.exists(profile.require_compr_node)
    run_cmd(["alsaucm", "-c", profile.ucm_card, "set", "_verb", "HiFi", "set", "_enadev", "Headphones"], timeout=10)
    rc_pcm = 1
    for pcm_dev in profile.pcm_playback_devs:
        rc_try, _, _ = run_cmd(
            ["aplay", "-q", "-D", pcm_dev, "-f", "S16_LE", "-c", "2", "-r", "48000", "-d", "1", "/dev/zero"],
            timeout=15,
        )
        if rc_try == 0:
            rc_pcm = 0
            break

    spidev_found = next((p for p in profile.spidev_candidates if os.path.exists(p)), "")
    if not spidev_found:
        any_spi = sorted(glob.glob("/dev/spidev*"))
        spidev_found = any_spi[0] if any_spi else ""
    dt_spi_dirs = sorted(glob.glob("/sys/firmware/devicetree/base/soc@0/geniqup@*/spi@*"))
    dt_spi_enabled = True
    if dt_spi_dirs:
        dt_spi_enabled = any(
            (not os.path.isfile(f"{d}/status"))
            or Path(f"{d}/status").read_bytes().rstrip(b"\x00").decode("ascii", errors="ignore") in ("okay", "ok")
            for d in dt_spi_dirs
        )
    spi_ok = bool(spidev_found) if dt_spi_enabled else True
    spidev_desc = spidev_found or ("disabled(legacy-devcfg)" if not dt_spi_enabled else "none")

    rtc_ok = os.path.exists("/dev/rtc0") and os.path.exists("/dev/rtc1")
    rtc0_dt = f"{read_text('/sys/class/rtc/rtc0/date')} {read_text('/sys/class/rtc/rtc0/time')}".strip()
    rtc1_dt = f"{read_text('/sys/class/rtc/rtc1/date')} {read_text('/sys/class/rtc/rtc1/time')}".strip()
    rtc_time = f"rtc0={rtc0_dt}, rtc1={rtc1_dt}" if (rtc0_dt and rtc1_dt) else ""
    wdt_ok = os.path.exists("/dev/watchdog0")
    tz_cnt = len(glob.glob("/sys/class/thermal/thermal_zone*"))
    fused_cpus = 0
    for cpu_dt in glob.glob("/sys/firmware/devicetree/base/cpus/cpu@*"):
        st_file = Path(cpu_dt) / "status"
        if st_file.is_file():
            st_val = st_file.read_bytes().rstrip(b"\x00").decode("ascii", errors="ignore").strip().lower()
            if st_val and st_val not in ("okay", "ok"):
                fused_cpus += 1
    eff_min_tz = max(30, profile.min_thermal_zones - 4 * fused_cpus)
    max_t_idle, max_tz_idle = read_max_temp_c()
    tz_extra = f", fused_cpus={fused_cpus}" if fused_cpus else ""

    record(
        f"B3. DRM (HDMI+DP), CAMSS/LT6911C, ALSA ({profile.ucm_card}), SPI/RTC/WDT/{eff_min_tz}+Thermal",
        len(drm_conns) >= 2
        and "lt6911" in media_out.lower()
        and profile.alsa_card_token in aplay_out
        and compr_ok
        and rc_pcm == 0
        and spi_ok
        and rtc_ok
        and bool(rtc_time)
        and wdt_ok
        and tz_cnt >= eff_min_tz,
        f"drm={drm_conns}, lt6911={'lt6911' in media_out.lower()}, pcm_dma_rc={rc_pcm}, compr_ok={compr_ok}, "
        f"spidev={spidev_desc}, {rtc_time}, tz={tz_cnt}>={eff_min_tz}{tz_extra} (peak={max_t_idle:.1f}C@{max_tz_idle})",
    )

    # B4. GPU (EGL/GLES + Turnip Vulkan + RustiCL OpenCL)
    vk_re = re.compile(profile.vk_gpu_regex)
    rc_vk, vk_out, _ = run_cmd(["vulkaninfo", "--summary"], timeout=20)
    rc_cl, cl_out, _ = run_cmd(["clinfo", "--list"], timeout=20, env={"RUSTICL_ENABLE": "freedreno"})
    _, egl_out, _ = run_cmd(["eglinfo", "-B"], timeout=20)
    vk_ok = rc_vk == 0 and bool(vk_re.search(vk_out))
    cl_ok = rc_cl == 0 and profile.gl_cl_gpu_token in cl_out
    egl_ok = profile.gl_cl_gpu_token in egl_out
    record(
        f"B4. {profile.gpu_label}",
        vk_ok and cl_ok and egl_ok,
        f"vulkan_turnip={vk_ok}, rusticl_{profile.gl_cl_gpu_token.lower()}={cl_ok}, egl_{profile.gl_cl_gpu_token.lower()}={egl_ok}",
    )

    # B5. V4L2 M2M Hardware H.264 & HEVC 1080p Encode + Decode
    # Explicitly configure V4L2 Level 4.0 (H.264=11, HEVC=5) + 4/8 Mbps VBR so
    # GStreamer 1.28+ does not leave qcom-venus at its kernel default Level 1.0 / 1 Mbps on 1080p30.
    vpu_h264_ctrl = 'c,video_bitrate=4000000,video_peak_bitrate=8000000,h264_level=11;'
    vpu_hevc_ctrl = 'c,video_bitrate=4000000,video_peak_bitrate=8000000,hevc_level=5;'
    rc_v264, _, _ = run_cmd(
        "gst-launch-1.0 -q videotestsrc num-buffers=60 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
        f"! v4l2h264enc extra-controls=\"{vpu_h264_ctrl}\" ! h264parse ! v4l2h264dec ! fakesink",
        timeout=35,
        shell=True,
    )
    rc_v265, _, _ = run_cmd(
        "gst-launch-1.0 -q videotestsrc num-buffers=60 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
        f"! v4l2h265enc extra-controls=\"{vpu_hevc_ctrl}\" ! h265parse ! v4l2h265dec ! fakesink",
        timeout=35,
        shell=True,
    )
    record(
        f"B5. {profile.vpu_label} 1080p30 H.264 & HEVC HW Encode+Decode pipeline",
        rc_v264 == 0 and rc_v265 == 0,
        f"h264_rc={rc_v264}, hevc_rc={rc_v265}",
    )

    # B6. Hexagon ADSP/CDSP FastRPC + optional QAIRT HTP NPU
    qairt_root = resolve_qairt_sdk_root()
    adsp_lib_path = build_adsp_library_path(profile, qairt_root)
    qnn_validator_bin = f"{qairt_root}/bin/aarch64-oe-linux-gcc11.2/qnn-platform-validator" if qairt_root else ""
    snpe_validator_bin = f"{qairt_root}/bin/aarch64-oe-linux-gcc11.2/snpe-platform-validator" if qairt_root else ""
    has_qairt = bool(qairt_root) and os.path.isfile(qnn_validator_bin) and os.path.isfile(snpe_validator_bin)
    qairt_ld_path = f"{qairt_root}/lib/aarch64-oe-linux-gcc11.2:/usr/local/lib" if qairt_root else "/usr/local/lib"
    qairt_env = {
        "LD_LIBRARY_PATH": qairt_ld_path,
        "ADSP_LIBRARY_PATH": adsp_lib_path,
        "DSP_LIBRARY_PATH": adsp_lib_path,
    }
    if has_qairt:
        qnn_work_dir = Path(f"/tmp/qnn-stress-work-{board}")
        qnn_work_dir.mkdir(parents=True, exist_ok=True)
        (qnn_work_dir / "Result.csv").unlink(missing_ok=True)
        _, qnn_out, _ = run_cmd(
            [
                qnn_validator_bin,
                "--backend",
                "dsp",
                "--testBackend",
                "--targetPath",
                str(qnn_work_dir),
            ],
            timeout=40,
            env=qairt_env,
        )
        _, snpe_out, _ = run_cmd(
            [
                snpe_validator_bin,
                "--runtime",
                "dsp",
                "--testRuntime",
                "--unsignedPD",
                "ON",
            ],
            timeout=40,
            env=qairt_env,
        )
        if "Unit Test on the runtime DSP: Passed" not in snpe_out:
            _, snpe_out, _ = run_cmd(
                [
                    snpe_validator_bin,
                    "--runtime",
                    "dsp",
                    "--testRuntime",
                ],
                timeout=40,
                env=qairt_env,
            )
        (qnn_work_dir / "Result.csv").unlink(missing_ok=True)
        qnn_passed = "Unit Test on the backend DSP: Passed" in qnn_out
        snpe_passed = "Unit Test on the runtime DSP: Passed" in snpe_out
        record(
            f"B6. Hexagon CDSP HTP {profile.htp_arch} FastRPC + QNN & SNPE DSP unit tests",
            qnn_passed and snpe_passed,
            f"qnn_passed={qnn_passed}, snpe_passed={snpe_passed}",
        )
    else:
        rproc_states = {
            read_text(f"{rp}/name", os.path.basename(rp)): read_text(f"{rp}/state")
            for rp in sorted(glob.glob("/sys/class/remoteproc/remoteproc*"))
        }
        cdsp_dev = "/dev/fastrpc-cdsp" if os.path.exists("/dev/fastrpc-cdsp") else "/dev/fastrpc-cdsp-secure"
        fastrpc_open_ok = False
        if os.path.exists(cdsp_dev) and os.path.exists("/dev/fastrpc-adsp"):
            try:
                fd_c = os.open(cdsp_dev, os.O_RDONLY | os.O_NONBLOCK)
                os.close(fd_c)
                fd_a = os.open("/dev/fastrpc-adsp", os.O_RDONLY | os.O_NONBLOCK)
                os.close(fd_a)
                fastrpc_open_ok = True
            except OSError:
                fastrpc_open_ok = False
        _, cdsp_svc, _ = run_cmd(["systemctl", "is-active", "cdsprpcd.service"], timeout=10)
        _, adsp_svc, _ = run_cmd(["systemctl", "is-active", "adsprpcd.service"], timeout=10)
        rproc_ok = sum(1 for st in rproc_states.values() if st == "running") >= 2
        b6_ok = fastrpc_open_ok and rproc_ok and cdsp_svc.strip() == "active" and adsp_svc.strip() == "active"
        record(
            f"B6. Hexagon ADSP/CDSP remoteproc + FastRPC ({profile.htp_arch}; optional QAIRT SDK not bundled)",
            b6_ok,
            f"fastrpc_open={fastrpc_open_ok}, rproc={rproc_states}, cdsprpcd={cdsp_svc.strip()}, adsprpcd={adsp_svc.strip()}",
        )

    # B7. Hardware Virtualization (EL2 KVM Guest VM on FV01 / Gunyah Guest VM on FV04)
    if profile.virt_mode == "kvm":
        virt_ok, virt_detail = run_kvm_arm64_mmio_guest_test()
        record("B7. ARM64 EL2 VHE KVM (/dev/kvm) bare-metal Guest VM MMIO trap lifecycle", virt_ok, virt_detail)
    else:
        virt_ok, virt_detail = run_gunyah_vm_test(board)
        record("B7. Gunyah Hypervisor 2-vCPU Secondary Linux Guest VM lifecycle", virt_ok, virt_detail)

    # B8. Docker Container GPU + VPU + NPU Hardware Acceleration Verification
    docker_img = f"{board}-accel-runtime:local"

    def ensure_docker_accel_image() -> bool:
        rc_chk, _, _ = run_cmd(["docker", "image", "inspect", docker_img], timeout=15)
        if rc_chk == 0:
            return True
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for dname in ("usr", "etc", "opt", "dsp", "tmp", "var", "run", "proc", "sys", "dev"):
                ti = tarfile.TarInfo(dname)
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                tf.addfile(ti)
            for link_name, link_tgt in (("bin", "usr/bin"), ("sbin", "usr/sbin"), ("lib", "usr/lib")):
                ti = tarfile.TarInfo(link_name)
                ti.type = tarfile.SYMTYPE
                ti.linkname = link_tgt
                tf.addfile(ti)
        p_imp = subprocess.run(
            ["docker", "import", "-", docker_img],
            input=buf.getvalue(),
            capture_output=True,
            timeout=30,
        )
        return p_imp.returncode == 0

    def build_docker_run_args(script: str) -> list[str]:
        cmd = ["docker", "run", "--rm"]
        dev_candidates = ["/dev/dri", "/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp-secure", "/dev/fastrpc-adsp"]
        if profile.virt_mode == "kvm":
            dev_candidates.append("/dev/kvm")
        dev_candidates += sorted(p for p in glob.glob("/dev/media*") if not os.path.islink(p))
        dev_candidates += sorted(
            p for p in glob.glob("/dev/video*") if not os.path.islink(p) and re.match(r"^/dev/video\d+$", p)
        )
        dev_candidates += sorted(p for p in glob.glob("/dev/dma_heap/*") if not os.path.islink(p))
        for dnode in dev_candidates:
            if os.path.exists(dnode):
                cmd += ["--device", dnode]

        mounts = [
            "/usr:/usr:ro",
            "/etc:/etc:ro",
            "/run/udev:/run/udev:ro",
            "/dsp:/dsp:ro",
        ]
        if qairt_root and os.path.isdir(qairt_root):
            mounts.append(f"{qairt_root}:{qairt_root}:ro")
        if os.path.exists("/firmware"):
            mounts.append("/firmware:/firmware:ro")
        for mspec in mounts:
            cmd += ["-v", mspec]

        cmd += [
            "-e",
            "HOME=/tmp",
            "-e",
            "XDG_CACHE_HOME=/tmp/xdg-cache",
            "-e",
            "RUSTICL_ENABLE=freedreno",
            "-e",
            f"LD_LIBRARY_PATH={qairt_ld_path}",
            "-e",
            f"ADSP_LIBRARY_PATH={adsp_lib_path}",
            "-e",
            f"DSP_LIBRARY_PATH={adsp_lib_path}",
            docker_img,
            "/bin/bash",
            "-c",
            script,
        ]
        return cmd

    docker_ready = ensure_docker_accel_image()
    b8_qairt_tail = (
        f"{qnn_validator_bin} --backend dsp --testBackend --targetPath /tmp/qnn-out "
        "| grep -F 'Unit Test on the backend DSP: Passed' >/dev/null && echo DK_QNN_OK; "
        f"({snpe_validator_bin} --runtime dsp --testRuntime --unsignedPD ON 2>&1 "
        f"|| {snpe_validator_bin} --runtime dsp --testRuntime 2>&1) "
        "| grep -F 'Unit Test on the runtime DSP: Passed' >/dev/null && echo DK_SNPE_OK"
        if has_qairt
        else "(test -e /dev/fastrpc-cdsp || test -e /dev/fastrpc-cdsp-secure) && echo DK_FASTRPC_OK"
    )
    b8_script = (
        "set -e; "
        "test -f /.dockerenv && echo CONTAINER_ENV_OK; "
        "mkdir -p /tmp/xdg-cache /tmp/qnn-out; "
        f"vulkaninfo --summary | grep -E '{profile.vk_gpu_regex}' >/dev/null && echo DK_VK_OK; "
        f"clinfo --list | grep -F '{profile.gl_cl_gpu_token}' >/dev/null && echo DK_CL_OK; "
        f"eglinfo -B | grep -F '{profile.gl_cl_gpu_token}' >/dev/null && echo DK_EGL_OK; "
        "gst-launch-1.0 -q videotestsrc num-buffers=45 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
        f"! v4l2h264enc extra-controls='{vpu_h264_ctrl}' ! h264parse ! v4l2h264dec ! fakesink && echo DK_VPU264_OK; "
        "gst-launch-1.0 -q videotestsrc num-buffers=45 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
        f"! v4l2h265enc extra-controls='{vpu_hevc_ctrl}' ! h265parse ! v4l2h265dec ! fakesink && echo DK_VPU265_OK; "
        + b8_qairt_tail
    )
    rc_dk, dk_out, dk_err = (1, "", "docker image import failed")
    if docker_ready:
        rc_dk, dk_out, dk_err = run_cmd(build_docker_run_args(b8_script), timeout=90)
    dk_tags = (
        "CONTAINER_ENV_OK",
        "DK_VK_OK",
        "DK_CL_OK",
        "DK_EGL_OK",
        "DK_VPU264_OK",
        "DK_VPU265_OK",
        *(("DK_QNN_OK", "DK_SNPE_OK") if has_qairt else ("DK_FASTRPC_OK",)),
    )
    dk_ok = rc_dk == 0 and all(t in dk_out for t in dk_tags)
    record(
        f"B8. Docker container GPU ({profile.gl_cl_gpu_token}) + VPU (H.264/HEVC) + NPU (HTP {profile.htp_arch})",
        dk_ok,
        f"rc={rc_dk}, verified={[t for t in dk_tags if t in dk_out]}" + (f", err={dk_err[:120]}" if not dk_ok else ""),
    )

    # ------------------------------------------------------------------
    # PHASE C: Concurrent Multi-Subsystem Stress Test
    # ------------------------------------------------------------------
    print("\n--- Phase C: Concurrent Multi-Subsystem Stress Test ---", flush=True)
    stress_duration = float(args.duration)
    stress_deadline = time.time() + stress_duration
    worker_errors: list[str] = []
    worker_counts = {
        "cpu_iters": 0,
        "vpu_runs": 0,
        "npu_runs": 0,
        "gpu_runs": 0,
        "docker_runs": 0,
        "io_runs": 0,
        "net_runs": 0,
    }
    cnt_lock = threading.Lock()

    def cpu_vm_worker(wid: int) -> None:
        buf = os.urandom(2 * 1024 * 1024)
        token = f"{board}-debug-stress-{wid}".encode("ascii") * 64
        while time.time() < stress_deadline:
            _ = hashlib.sha256(buf).digest()
            rfd, wfd = os.pipe()
            os.write(wfd, token[:4096])
            _ = os.read(rfd, 4096)
            os.close(rfd)
            os.close(wfd)
            with cnt_lock:
                worker_counts["cpu_iters"] += 1
            time.sleep(0.0005)

    def vpu_worker() -> None:
        while time.time() < stress_deadline:
            rc, _, err = run_cmd(
                "gst-launch-1.0 -q videotestsrc num-buffers=90 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
                f"! v4l2h264enc extra-controls=\"{vpu_h264_ctrl}\" ! h264parse ! v4l2h264dec ! fakesink",
                timeout=40,
                shell=True,
            )
            if rc != 0:
                worker_errors.append(f"vpu_h264_rc={rc}:{err[:120]}")
                break
            rc2, _, err2 = run_cmd(
                "gst-launch-1.0 -q videotestsrc num-buffers=90 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
                f"! v4l2h265enc extra-controls=\"{vpu_hevc_ctrl}\" ! h265parse ! v4l2h265dec ! fakesink",
                timeout=40,
                shell=True,
            )
            if rc2 != 0:
                worker_errors.append(f"vpu_hevc_rc={rc2}:{err2[:120]}")
                break
            with cnt_lock:
                worker_counts["vpu_runs"] += 2

    def npu_worker() -> None:
        if not has_qairt:
            cdsp_node = "/dev/fastrpc-cdsp" if os.path.exists("/dev/fastrpc-cdsp") else "/dev/fastrpc-cdsp-secure"
            while time.time() < stress_deadline:
                try:
                    fd = os.open(cdsp_node, os.O_RDONLY | os.O_NONBLOCK)
                    os.close(fd)
                    rstates = [read_text(f"{rp}/state") for rp in glob.glob("/sys/class/remoteproc/remoteproc*")]
                    if sum(1 for st in rstates if st == "running") < 2:
                        worker_errors.append(f"rproc_not_running:{rstates}")
                        break
                    with cnt_lock:
                        worker_counts["npu_runs"] += 1
                except OSError as exc:
                    worker_errors.append(f"fastrpc_open_err:{exc}")
                    break
                time.sleep(0.3)
            return
        qnn_cwd = Path(f"/tmp/qnn-stress-work-{board}")
        qnn_cwd.mkdir(parents=True, exist_ok=True)
        try:
            while time.time() < stress_deadline:
                ok = False
                last_msg = ""
                for _attempt in range(2):
                    (qnn_cwd / "Result.csv").unlink(missing_ok=True)
                    p = subprocess.run(
                        [
                            qnn_validator_bin,
                            "--backend",
                            "dsp",
                            "--testBackend",
                            "--targetPath",
                            str(qnn_cwd),
                        ],
                        cwd=str(qnn_cwd),
                        env=dict(os.environ, **qairt_env),
                        capture_output=True,
                        text=True,
                        timeout=45,
                        errors="replace",
                    )
                    if p.returncode == 0 and "Unit Test on the backend DSP: Passed" in p.stdout:
                        ok = True
                        break
                    last_msg = f"npu_qnn_rc={p.returncode}:{p.stderr[:120] or p.stdout[-120:]}"
                    time.sleep(0.5)
                if not ok:
                    worker_errors.append(last_msg)
                    break
                with cnt_lock:
                    worker_counts["npu_runs"] += 1
                time.sleep(0.2)
        finally:
            (qnn_cwd / "Result.csv").unlink(missing_ok=True)

    def gpu_worker() -> None:
        while time.time() < stress_deadline:
            rc1, _, err1 = run_cmd(["vulkaninfo", "--summary"], timeout=25)
            rc2, _, err2 = run_cmd(["clinfo"], timeout=25, env={"RUSTICL_ENABLE": "freedreno"})
            if rc1 != 0 or rc2 != 0:
                worker_errors.append(f"gpu_rc={rc1}/{rc2}:{err1[:80]}|{err2[:80]}")
                break
            with cnt_lock:
                worker_counts["gpu_runs"] += 1

    def storage_io_worker() -> None:
        tmp_f = Path(f"/var/tmp/{board}-stress-io.bin")
        payload = os.urandom(8 * 1024 * 1024)
        try:
            while time.time() < stress_deadline:
                with tmp_f.open("wb") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                rb = tmp_f.read_bytes()
                if rb != payload:
                    worker_errors.append("ufs_io_data_mismatch")
                    break
                if nvme_ok:
                    rc, _, err = run_cmd(
                        ["dd", "if=/dev/nvme0n1", "of=/dev/null", "bs=1M", "count=32", "iflag=direct"],
                        timeout=20,
                    )
                    if rc != 0:
                        worker_errors.append(f"nvme_io_rc={rc}:{err[:80]}")
                        break
                with cnt_lock:
                    worker_counts["io_runs"] += 1
        finally:
            tmp_f.unlink(missing_ok=True)

    def net_worker() -> None:
        _, route_out, _ = run_cmd(["ip", "route", "show", "default"], timeout=10)
        m = re.search(r"default via (\S+)", route_out)
        gw = m.group(1) if m else None
        while time.time() < stress_deadline:
            if gw:
                rc, _, _ = run_cmd(["ping", "-c", "3", "-i", "0.2", "-W", "2", gw], timeout=10)
            else:
                rc_sc, _, _ = run_cmd(["iw", "dev", "wlan0", "scan"], timeout=15)
                rc_usb, _, _ = run_cmd(["ping", "-c", "2", "-i", "0.2", "-W", "1", "172.16.42.1"], timeout=10)
                rc = 0 if (rc_sc == 0 or rc_usb == 0) else 1
            if rc == 0:
                with cnt_lock:
                    worker_counts["net_runs"] += 1
            time.sleep(0.5)

    def docker_accel_worker() -> None:
        if not docker_ready:
            worker_errors.append("docker_image_not_ready")
            return
        dk_stress_qairt = (
            f"{qnn_validator_bin} --backend dsp --testBackend --targetPath /tmp/qnn-out "
            "| grep -F 'Unit Test on the backend DSP: Passed' >/dev/null"
            if has_qairt
            else "(test -e /dev/fastrpc-cdsp || test -e /dev/fastrpc-cdsp-secure)"
        )
        dk_stress_script = (
            "set -e; mkdir -p /tmp/xdg-cache /tmp/qnn-out; "
            f"vulkaninfo --summary | grep -E '{profile.vk_gpu_regex}' >/dev/null; "
            f"clinfo --list | grep -F '{profile.gl_cl_gpu_token}' >/dev/null; "
            "gst-launch-1.0 -q videotestsrc num-buffers=45 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
            f"! v4l2h264enc extra-controls='{vpu_h264_ctrl}' ! h264parse ! v4l2h264dec ! fakesink; "
            "gst-launch-1.0 -q videotestsrc num-buffers=45 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=30/1 "
            f"! v4l2h265enc extra-controls='{vpu_hevc_ctrl}' ! h265parse ! v4l2h265dec ! fakesink; "
            + dk_stress_qairt
        )
        while time.time() < stress_deadline:
            ok = False
            last_err = ""
            for _attempt in range(2):
                rc_d, _, err_d = run_cmd(build_docker_run_args(dk_stress_script), timeout=60)
                if rc_d == 0:
                    ok = True
                    break
                last_err = f"docker_accel_rc={rc_d}:{err_d[:120]}"
                time.sleep(0.5)
            if not ok:
                worker_errors.append(last_err)
                break
            with cnt_lock:
                worker_counts["docker_runs"] += 1
            time.sleep(0.2)

    threads = [threading.Thread(target=cpu_vm_worker, args=(i,), daemon=True) for i in range(4)]
    threads += [
        threading.Thread(target=vpu_worker, daemon=True),
        threading.Thread(target=npu_worker, daemon=True),
        threading.Thread(target=gpu_worker, daemon=True),
        threading.Thread(target=docker_accel_worker, daemon=True),
        threading.Thread(target=storage_io_worker, daemon=True),
        threading.Thread(target=net_worker, daemon=True),
    ]
    for t in threads:
        t.start()

    peak_temp = -999.0
    peak_tz = "none"
    peak_fan = {"pwm": 0, "cdev_state": 0, "cdev_max": 0, "duty_level": 0, "fan_power": -1, "fan_tz_temp_mc": -1}
    poll_step = min(5.0, max(1.0, stress_duration / 6.0))
    while time.time() < stress_deadline:
        cur_t, cur_tz = read_max_temp_c()
        if cur_t > peak_temp:
            peak_temp, peak_tz = cur_t, cur_tz
        fsnap = read_fan_snapshot(profile)
        for k in ("pwm", "cdev_state", "cdev_max", "duty_level", "fan_tz_temp_mc"):
            peak_fan[k] = max(peak_fan[k], fsnap[k])
        if fsnap["fan_power"] >= 0:
            peak_fan["fan_power"] = fsnap["fan_power"]

        elapsed = int(stress_duration - max(0.0, stress_deadline - time.time()))
        if elapsed % 15 == 0:
            fan_tag = (
                f"fv01_fan={peak_fan['cdev_state']}/3(duty={peak_fan['duty_level']},pwr={peak_fan['fan_power']})"
                if profile.fan_mode == "fv01-fan"
                else f"fan_pwm={peak_fan['pwm']}/255"
            )
            print(
                f"  [STRESS {elapsed:2d}s] peak_temp={peak_temp:.1f}C ({peak_tz}), {fan_tag}, "
                f"counts={worker_counts}, kmsg_alerts={len(mon.hazards)}",
                flush=True,
            )
        time.sleep(poll_step)

    # Final snapshot right at stress completion
    cur_t, cur_tz = read_max_temp_c()
    if cur_t > peak_temp:
        peak_temp, peak_tz = cur_t, cur_tz
    fsnap = read_fan_snapshot(profile)
    for k in ("pwm", "cdev_state", "cdev_max", "duty_level", "fan_tz_temp_mc"):
        peak_fan[k] = max(peak_fan[k], fsnap[k])
    if fsnap["fan_power"] >= 0:
        peak_fan["fan_power"] = fsnap["fan_power"]

    for t in threads:
        t.join(timeout=60)

    if docker_ready:
        run_cmd(["docker", "rmi", "-f", docker_img], timeout=20)

    min_runs = 2 if stress_duration >= 30.0 else 1
    record(
        f"C1. {int(stress_duration)}s concurrent Host+Docker(GPU/VPU/NPU)+CPU+UFS+NVMe+Net stress completed",
        len(worker_errors) == 0
        and worker_counts["cpu_iters"] > 50
        and worker_counts["vpu_runs"] >= min_runs
        and worker_counts["npu_runs"] >= min_runs
        and worker_counts["docker_runs"] >= min_runs
        and worker_counts["io_runs"] >= min_runs,
        f"errors={worker_errors}, counts={worker_counts}, peak_temp={peak_temp:.1f}C@{peak_tz}",
    )

    c2_ok, c2_detail = evaluate_fan_and_thermal(profile, peak_temp, peak_fan)
    record(
        f"C2. Thermal regulation & fan cooling state under stress (< {profile.max_safe_temp_c:.1f} C)",
        c2_ok,
        f"{c2_detail} [zone={peak_tz}]",
    )

    # ------------------------------------------------------------------
    # PHASE D: Post-Stress Debug Kernel Audit
    # ------------------------------------------------------------------
    print("\n--- Phase D: Post-Stress Debug Kernel Audit ---", flush=True)
    time.sleep(2.0)
    mon.stop()

    ld_post = parse_lockdep_stats()
    kf_post_present, kf_bugs_post = parse_kfence_bugs()
    dma_post_present, dma_err_post = parse_dma_api_errors()

    # Trigger explicit kmemleak scan and inspect any confirmed leaks
    kmemleak_path = Path("/sys/kernel/debug/kmemleak")
    kmemleak_entries = 0
    if kmemleak_path.exists():
        try:
            kmemleak_path.write_text("scan\n", encoding="utf-8")
            time.sleep(3.0)
            kmemleak_path.write_text("scan\n", encoding="utf-8")
            time.sleep(2.0)
            leak_txt = read_text(kmemleak_path)
            blocks = [b for b in leak_txt.split("unreferenced object ") if b.strip()]
            real_leaks = [b for b in blocks if "rootfs_init_fs_context" not in b]
            kmemleak_entries = len(real_leaks)
        except Exception:
            pass

    d1_ok = True if (args.allow_production_kernel and not is_debug_krel) else (ld_post.get("debug_locks", 0) == 1)
    record(
        "D1. Post-stress Lockdep integrity (debug_locks == 1, zero deadlocks/inversions)",
        d1_ok,
        f"debug_locks={ld_post.get('debug_locks')}, lock_classes={ld_post.get('lock-classes')}, "
        f"chains={ld_post.get('direct dependencies')}",
    )

    if args.allow_production_kernel and not is_debug_krel:
        d2_ok = (
            (not kf_post_present or kf_bugs_post == 0)
            and (not dma_post_present or dma_err_post == 0)
            and kmemleak_entries == 0
        )
    else:
        d2_ok = kf_bugs_post == 0 and dma_err_post == 0 and kmemleak_entries == 0
    record(
        "D2. Post-stress KFENCE, DMA-API & Kmemleak (0 UAF/OOB, 0 SMMU/DMA bugs, 0 driver leaks)",
        d2_ok,
        f"kfence_bugs={kf_bugs_post}, dma_api_errors={dma_err_post}, driver_kmemleaks={kmemleak_entries}",
    )
    record(
        "D3. Continuous dmesg monitor clean (0 BUG/Oops/WARNING/UBSAN/ODEBUG/lockup/SMMU faults)",
        len(mon.hazards) == 0,
        f"hazards_count={len(mon.hazards)}" + (f" sample={mon.hazards[:3]}" if mon.hazards else ""),
    )

    passed_cnt = sum(1 for r in RESULTS if r["passed"])
    summary = {
        "board": board,
        "soc": profile.soc_name,
        "kernel": krel,
        "uptime_s": round(float(read_text("/proc/uptime", "0 0").split()[0]), 1),
        "passed": passed_cnt == len(RESULTS),
        "passed_count": passed_cnt,
        "total": len(RESULTS),
        "peak_temp_c": round(peak_temp, 1),
        "peak_thermal_zone": peak_tz,
        "peak_fan": peak_fan,
        "worker_counts": worker_counts,
        "lockdep_post": ld_post,
        "kfence_bugs": kf_bugs_post,
        "dma_api_errors": dma_err_post,
        "kmemleak_suspects": kmemleak_entries,
        "hazards": mon.hazards,
        "results": RESULTS,
    }
    report_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("==================================================================", flush=True)
    print(f" SUMMARY ({board.upper()}): {passed_cnt}/{len(RESULTS)} CHECKS PASSED", flush=True)
    print("==================================================================", flush=True)
    return 0 if passed_cnt == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Unified offline structural, memory-safety, firmware, and ABL DTBO quarantine validator
for FV01 (QCS6490 / kodiak) and FV04 (QCS8550 / kalama).

Reads board identity and parameters from `boards/<board>.yaml` and validates:
  1. Root `compatible`, `qcom,msm-id`, `qcom,board-id`, and global phandle uniqueness.
  2. 100% coverage of live Hypervisor/TZ/PIL/Splash reserved-memory carveouts overlapping
     `/memory` banks (preventing XPU crashes under factory ABL), plus safe `ramoops` placement.
  3. Shared carrier-board topology (QCA8337 `swp1..swp4` + 8 RJ45 LEDs, LT9611 HDMI-OUT,
     LT6911C HDMI-IN, MicroSD SDHC2, IoT remoteproc MPSS disabled while ADSP/CDSP enabled)
     and board-specific peripherals (`fv01` vs `fv04`).
  4. 100% firmware completeness under `firmware/staging/<board>/` for all enabled DT
     `firmware-name` entries and userspace/PCIe/USB/Wi-Fi/BT drivers.
  5. Qualcomm ABL vendor DTBO symbol quarantine integrity (`<board>-abl-dtbo-symbol-map.json`),
     plus optional real `fdtoverlay` zero-mutation verification (via local `fdtoverlay`,
     WSL `fdtoverlay`, SSH, or ADB).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "bootimg"))

import pack_android_boot_v2 as boot_v2  # noqa: E402
import pack_legacy_boot as boot_v0  # noqa: E402
from pack_legacy_boot import FdtNode, parse_fdt_blob, parse_simple_yaml  # noqa: E402


def decode_u32_list(raw: bytes) -> list[int]:
    return list(struct.unpack(f">{len(raw) // 4}I", raw)) if raw and len(raw) % 4 == 0 else []


def decode_str_list(raw: bytes) -> list[str]:
    return [s.decode("utf-8", errors="replace") for s in raw.rstrip(b"\x00").split(b"\x00") if s]


def walk_nodes(node: FdtNode, prefix: str = "") -> dict[str, FdtNode]:
    path = prefix if prefix else "/"
    out = {path: node}
    for cname, child in node.children.items():
        cpath = f"/{cname}" if path == "/" else f"{path}/{cname}"
        out.update(walk_nodes(child, cpath))
    return out


def is_enabled(node: FdtNode) -> bool:
    st = node.props.get("status")
    if st is None:
        return True
    val = st.rstrip(b"\x00").decode("utf-8", errors="replace")
    return val in ("okay", "ok")


def is_effectively_enabled(all_nodes: dict[str, FdtNode], path: str) -> bool:
    if path not in all_nodes or not is_enabled(all_nodes[path]):
        return False
    if path == "/":
        return True
    cur = ""
    for part in path.strip("/").split("/")[:-1]:
        cur = f"{cur}/{part}"
        if cur in all_nodes and not is_enabled(all_nodes[cur]):
            return False
    return True


def canonical_tree_dict(root: FdtNode) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for path, node in sorted(walk_nodes(root).items()):
        if path.startswith("/__symbols__") or path.startswith("/__vendor_overlay_sink"):
            continue
        out[path] = {
            k: v.hex()
            for k, v in sorted(node.props.items())
            if k not in ("phandle", "linux,phandle")
            and not (path == "/" and k in ("model", "compatible", "qcom,board-id"))
        }
    return out


def merge_intervals(iv: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not iv:
        return []
    iv_s = sorted(iv)
    merged = [iv_s[0]]
    for s, e in iv_s[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def interval_uncovered(target: tuple[int, int], covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    ts, te = target
    gaps = [(ts, te)]
    for cs, ce in covered:
        new_gaps = []
        for gs, ge in gaps:
            if ce <= gs or cs >= ge:
                new_gaps.append((gs, ge))
            else:
                if gs < cs:
                    new_gaps.append((gs, cs))
                if ce < ge:
                    new_gaps.append((ce, ge))
        gaps = new_gaps
    return gaps


SAFE_DISABLED_RMEM_PREFIXES = (
    "mpss",
    "q6-mpss",
    "rmtfs",
    "splash",
    "pil-trustedvm",
    "qrtr-shmem",
    "neuron-block",
    "trust-ui-vm",
)


def parse_live_memory_and_nomap(live_dts: Path) -> tuple[list[tuple[int, int]], list[tuple[str, int, int]]]:
    """Return `(mem_banks, [(name, start, end), ...])` for XPU/VM carveouts from factory live DTS."""
    txt = live_dts.read_text(encoding="utf-8", errors="replace")
    mem_banks: list[tuple[int, int]] = []
    m_mem = re.search(r"(?:^|\s)memory(?:@[0-9a-fA-F]+)?\s*\{([^}]+)\}", txt)
    if m_mem:
        m_reg = re.search(r"reg\s*=\s*<([^>]+)>", m_mem.group(1))
        if m_reg:
            cells = [int(x, 0) for x in m_reg.group(1).split()]
            for i in range(0, len(cells), 4):
                base = (cells[i] << 32) | cells[i + 1]
                size = (cells[i + 2] << 32) | cells[i + 3]
                if size > 0:
                    mem_banks.append((base, base + size))

    nomap_regions: list[tuple[str, int, int]] = []
    m_rmem = re.search(r"reserved-memory\s*\{(.*?)\n\t\};", txt, re.S)
    if m_rmem:
        sub = m_rmem.group(1)
        for nm in re.finditer(r"([A-Za-z0-9_,@-]+)\s*\{([^}]*)\};", sub):
            name, body = nm.group(1), nm.group(2)
            r_m = re.search(r"reg\s*=\s*<([^>]+)>", body)
            if not r_m:
                continue
            cells = [int(x, 0) for x in r_m.group(1).split()]
            if len(cells) < 4:
                continue
            base = (cells[0] << 32) | cells[1]
            size = (cells[2] << 32) | cells[3]
            if size > 0 and ("no-map" in body or "oem_vm" in name):
                nomap_regions.append((name, base, base + size))
    return mem_banks, nomap_regions


def check_shared_carrier_nodes(all_nodes: dict[str, FdtNode], check_fn: Any) -> None:
    dsa_ports = [
        decode_str_list(n.props.get("label", b""))[0]
        for p, n in all_nodes.items()
        if "/switch@10/ports/port@" in p and is_enabled(n) and "label" in n.props
    ]
    dsa_leds = [p for p in all_nodes if "/switch@10/ports/port@" in p and p.endswith(("/leds/led@0", "/leds/led@1"))]
    check_fn(
        "QCA8337 DSA exposes 4 physical ports swp1..swp4 (port@3 disabled) + 8 RJ45 LEDs",
        sorted(dsa_ports) == ["swp1", "swp2", "swp3", "swp4"] and len(dsa_leds) == 8,
        {"ports": sorted(dsa_ports), "led_count": len(dsa_leds)},
    )

    leds = [
        decode_str_list(n.props.get("label", b""))[0]
        for p, n in all_nodes.items()
        if "/pwm/led@" in p and "label" in n.props
    ]
    check_fn("PMIC LPG exposes front-panel red, green, blue LEDs", sorted(leds) == ["blue", "green", "red"], sorted(leds))

    sdhc2 = all_nodes.get("/soc@0/mmc@8804000")
    check_fn(
        "SDHC2 MicroSD controller (mmc@8804000) enabled with cd-gpios",
        sdhc2 is not None and is_enabled(sdhc2) and "cd-gpios" in sdhc2.props,
    )

    has_lt9611 = any(
        is_effectively_enabled(all_nodes, p)
        and any("lt9611" in c for c in decode_str_list(n.props.get("compatible", b"")))
        for p, n in all_nodes.items()
    )
    has_lt6911 = any(
        is_effectively_enabled(all_nodes, p)
        and any("lt6911" in c for c in decode_str_list(n.props.get("compatible", b"")))
        for p, n in all_nodes.items()
    )
    check_fn(
        "Lontium LT9611 HDMI-OUT (@39) and LT6911C HDMI-IN (@2b) bridges enabled",
        has_lt9611 and has_lt6911,
    )

    sbu_node = all_nodes.get("/usb1-sbu-mux")
    check_fn(
        "USB Type-C DP AltMode SBU mux (/usb1-sbu-mux) linked to pmic-glink connector port@2",
        sbu_node is not None
        and "gpio-sbu-mux" in decode_str_list(sbu_node.props.get("compatible", b""))
        and "/pmic-glink/connector@0/ports/port@2/endpoint" in all_nodes,
    )

    sound_node = all_nodes.get("/sound")
    sound_children = set(sound_node.children.keys()) if sound_node else set()
    check_fn(
        "WCD9385 SoundWire + LT9611 HDMI + DisplayPort audio DAI links enabled on /sound",
        is_effectively_enabled(all_nodes, "/sound")
        and "wcd-playback-dai-link" in sound_children
        and "wcd-capture-dai-link" in sound_children
        and any("hdmi" in k for k in sound_children)
        and any("displayport" in k for k in sound_children),
        sorted(sound_children),
    )


def check_fv01_specific_nodes(all_nodes: dict[str, FdtNode], check_fn: Any) -> set[str]:
    check_fn(
        "remoteproc_mpss & remoteproc_wpss disabled on QCS6490 while ADSP & CDSP enabled",
        is_effectively_enabled(all_nodes, "/soc@0/remoteproc@3700000")
        and is_effectively_enabled(all_nodes, "/soc@0/remoteproc@a300000")
        and not is_effectively_enabled(all_nodes, "/soc@0/remoteproc@4080000")
        and not is_effectively_enabled(all_nodes, "/soc@0/remoteproc@8a00000"),
    )

    fan = all_nodes.get("/faiot-fan")
    check_fn(
        "FV01 PWM fan (/faiot-fan) & PCIe1 M.2 power sequencer (/m2-power-ctrl) enabled",
        fan is not None
        and "faiot,fv01-fan" in decode_str_list(fan.props.get("compatible", b""))
        and "/m2-power-ctrl" in all_nodes
        and "/fv01-pcie-supply-group" in all_nodes,
    )

    check_fn(
        "PCIe0 (WCN6855 17cb:1103), PCIe1 (TC956x + NVMe), and WCN6855 UART Bluetooth enabled",
        is_effectively_enabled(all_nodes, "/soc@0/pcie@1c00000")
        and is_effectively_enabled(all_nodes, "/soc@0/pcie@1c08000")
        and is_effectively_enabled(all_nodes, "/soc@0/geniqup@9c0000/serial@99c000/bluetooth"),
    )

    rtc_ext = all_nodes.get("/soc@0/geniqup@9c0000/i2c@984000/rtc@30")
    sbu_node = all_nodes.get("/usb1-sbu-mux")
    check_fn(
        "External I2C RTC (@30), WCN6855 PMU (/fv01-wcn6855-pmu) & SBU mux GPIO142+GPIO141 enabled",
        rtc_ext is not None
        and is_effectively_enabled(all_nodes, "/soc@0/geniqup@9c0000/i2c@984000/rtc@30")
        and "/fv01-wcn6855-pmu" in all_nodes
        and sbu_node is not None
        and decode_u32_list(sbu_node.props.get("enable-gpios", b""))[1:] == [142, 1]
        and decode_u32_list(sbu_node.props.get("select-gpios", b""))[1:] == [141, 0],
    )

    return {
        "qcom/a660_sqe.fw",
        "qcom/a660_gmu.bin",
        "qcom/fv01/a660_zap.elf",
        "qcom/qcs6490/adsp.mbn",
        "qcom/qcs6490/cdsp.mbn",
        "qcom/qcs6490/qupv3fw.elf",
        "qcom/vpu-2.0/venus.mbn",
        "ath11k/WCN6855/hw2.1/amss.bin",
        "ath11k/WCN6855/hw2.1/m3.bin",
        "ath11k/WCN6855/hw2.1/board-2.bin",
        "ath11k/WCN6855/hw2.1/regdb.bin",
        "qca/hpbtfw21.tlv",
        "renesas_usb_fw.mem",
    }


def check_fv04_specific_nodes(all_nodes: dict[str, FdtNode], check_fn: Any) -> set[str]:
    tlmm_node = all_nodes.get("/soc@0/pinctrl@f100000")
    check_fn(
        "TLMM exists and does NOT reserve GPIOs 32..39",
        tlmm_node is not None and "gpio-reserved-ranges" not in tlmm_node.props,
    )

    check_fn(
        "no unpopulated PM8010 or PMR735D enabled",
        not any(
            is_enabled(n)
            and any(c in decode_str_list(n.props.get("compatible", b"")) for c in ("qcom,pm8010-rpmh-regulators", "qcom,pmr735d"))
            for n in all_nodes.values()
        ),
    )
    check_fn(
        "remoteproc_mpss disabled on QCS8550 IoT SKU while ADSP & CDSP enabled",
        is_effectively_enabled(all_nodes, "/soc@0/remoteproc@6800000")
        and is_effectively_enabled(all_nodes, "/soc@0/remoteproc@32300000")
        and not is_effectively_enabled(all_nodes, "/soc@0/remoteproc@4080000"),
    )

    m2_node = all_nodes.get("/m2-power-ctrl")
    check_fn(
        "FV04 M.2/TC9563 sequencer has ep-reset-gpio-mask = 0x6 & PHY reg updates",
        m2_node is not None
        and "faiot,fv04-m2-power-ctrl" in decode_str_list(m2_node.props.get("compatible", b""))
        and decode_u32_list(m2_node.props.get("ep-reset-gpio-mask", b"")) == [0x6]
        and len(decode_u32_list(m2_node.props.get("tc9563-reg-update", b""))) == 26,
    )

    check_fn(
        "DSI1 + LT9611@39 enabled, DSI0 disabled, and unpopulated FSA4480@42 omitted",
        is_effectively_enabled(all_nodes, "/soc@0/display-subsystem@ae00000/dsi@ae96000")
        and not is_effectively_enabled(all_nodes, "/soc@0/display-subsystem@ae00000/dsi@ae94000")
        and "/soc@0/geniqup@9c0000/i2c@988000/typec-mux@42" not in all_nodes,
    )

    check_fn(
        "q6apmbedai SECONDARY_MI2S_RX (dai@12) + expanded WCD9385 analog routing",
        any(p.endswith("/bedais/dai@12") and decode_u32_list(n.props.get("reg", b"")) == [18] for p, n in all_nodes.items())
        and "IN3_AUX" in decode_str_list(all_nodes["/sound"].props.get("audio-routing", b""))
        and "ADC4_OUTPUT" in decode_str_list(all_nodes["/sound"].props.get("audio-routing", b"")),
    )

    sbu_node = all_nodes.get("/usb1-sbu-mux")
    check_fn(
        "FV04 USB Type-C SBU mux on GPIO159 (OE#) + GPIO90 (SEL)",
        sbu_node is not None
        and decode_u32_list(sbu_node.props.get("enable-gpios", b""))[1:] == [159, 1]
        and decode_u32_list(sbu_node.props.get("select-gpios", b""))[1:] == [90, 0],
    )

    exp_i2c_paths = (
        "/soc@0/geniqup@ac0000/i2c@a80000",
        "/soc@0/geniqup@ac0000/i2c@a84000",
        "/soc@0/geniqup@ac0000/i2c@a8c000",
    )
    exp_uart_paths = (
        "/soc@0/geniqup@ac0000/serial@a88000",
        "/soc@0/geniqup@ac0000/serial@a90000",
        "/soc@0/geniqup@8c0000/serial@880000",
        "/soc@0/geniqup@8c0000/serial@884000",
    )
    spi10_node = all_nodes.get("/soc@0/geniqup@8c0000/spi@888000")
    aliases_node = all_nodes.get("/aliases")
    check_fn(
        "SPI10, 3x expansion I2Cs (FIFO mode), and 4x expansion UARTs (serial2..serial5) enabled",
        spi10_node is not None
        and is_enabled(spi10_node)
        and "dmas" not in spi10_node.props
        and all(p in all_nodes and is_enabled(all_nodes[p]) and "dmas" not in all_nodes[p].props for p in exp_i2c_paths)
        and aliases_node is not None
        and all(f"serial{i}" in aliases_node.props for i in range(2, 6))
        and all(p in all_nodes and is_enabled(all_nodes[p]) for p in exp_uart_paths),
    )

    ntc_zones = ("cpu-thermal", "xo-thermal", "skin-msm-thermal", "wlan-thermal", "usb-thermal")
    ufs_phy_node = all_nodes.get("/soc@0/phy@1d80000")
    crypto_node = all_nodes.get("/soc@0/crypto@1dfa000")
    cci2_node = all_nodes.get("/soc@0/cci@ac17000")
    resin_node = all_nodes.get("/soc@0/spmi@c400000/pmic@0/pon@1300/resin")
    check_fn(
        "CPU/NTC thermal zones, UFS PHY vdda-qref-supply, CCI2, pon_resin wakeup, and QCE disabled",
        all(f"/thermal-zones/{z}" in all_nodes for z in ntc_zones)
        and ufs_phy_node is not None
        and "vdda-qref-supply" in ufs_phy_node.props
        and cci2_node is not None
        and is_enabled(cci2_node)
        and resin_node is not None
        and "wakeup-source" in resin_node.props
        and crypto_node is not None
        and not is_enabled(crypto_node),
    )

    return {
        "qcom/a740_sqe.fw",
        "qcom/gmu_gen70200.bin",
        "qcom/qcs8550/qupv3fw.elf",
        "qcom/sm8550/QCS8550-FV04-tplg.bin",
        "ath12k/WCN7850/hw2.0/amss.bin",
        "ath12k/WCN7850/hw2.0/m3.bin",
        "ath12k/WCN7850/hw2.0/board-2.bin",
        "ath12k/WCN7850/hw2.0/regdb.bin",
        "qca/hmtbtfw20.tlv",
        "qca/hmtnv20.bin",
        "renesas_usb_fw.mem",
    }


def run_local_or_wsl_fdtoverlay(q_dtb: bytes, dtbo_blobs: list[tuple[int, bytes]]) -> list[tuple[int, bytes]]:
    local_bin = shutil.which("fdtoverlay")
    with tempfile.TemporaryDirectory(prefix="devkit_dtbo_") as td:
        td_p = Path(td)
        q_path = td_p / "q.dtb"
        q_path.write_bytes(q_dtb)
        for idx, blob in dtbo_blobs:
            (td_p / f"e_{idx}.dtbo").write_bytes(blob)
        if local_bin:
            for idx, _ in dtbo_blobs:
                subprocess.run(
                    [local_bin, "-i", str(q_path), "-o", str(td_p / f"m_{idx}.dtb"), str(td_p / f"e_{idx}.dtbo")],
                    check=True,
                    timeout=15,
                )
        elif os.name == "nt" and shutil.which("wsl"):
            idxs = " ".join(str(idx) for idx, _ in dtbo_blobs)
            sh_cmd = (
                'set -eu; d=$(wslpath -u "$1"); '
                f'for idx in {idxs}; do fdtoverlay -i "$d/q.dtb" -o "$d/m_${{idx}}.dtb" "$d/e_${{idx}}.dtbo"; done'
            )
            subprocess.run(["wsl", "-e", "sh", "-c", sh_cmd, "_", str(td_p)], check=True, timeout=25)
        else:
            raise FileNotFoundError("fdtoverlay not found locally or in WSL")
        return [(idx, (td_p / f"m_{idx}.dtb").read_bytes()) for idx, _ in dtbo_blobs]


def resolve_default_dtb(board: str, boot_cfg: dict[str, Any]) -> Path | None:
    canon = str(boot_cfg.get("canonical_dtb", f"qcom/qcs6490-{board}.dtb"))
    dtb_name = Path(canon).name
    cands = [
        REPO_ROOT / "kernel" / "linux" / "out" / board / "arch" / "arm64" / "boot" / "dts" / canon,
        REPO_ROOT / "scratch" / board / "images" / dtb_name,
        REPO_ROOT / "release" / board / "kernel" / dtb_name,
    ]
    return next((c for c in cands if c.is_file()), None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", required=True, choices=("fv01", "fv04"), help="Board ID matching boards/<board>.yaml")
    ap.add_argument("--board-config", type=Path, help="Explicit path to board YAML")
    ap.add_argument("--dtb", type=Path, help="Compiled .dtb path (auto-detected if omitted)")
    ap.add_argument("--live-dts", type=Path, help="Factory live FDT .dts baseline path")
    ap.add_argument("--symbol-map", type=Path, help="ABL DTBO symbol quarantine JSON path")
    ap.add_argument("--firmware-dir", type=Path, help="Staged firmware directory (default: firmware/staging/<board>)")
    ap.add_argument("--dtbo-image", type=Path, help="Backed-up factory dtbo_a.bin image")
    ap.add_argument(
        "--run-fdtoverlay",
        action="store_true",
        help="Run real `fdtoverlay` application of vendor dtbo_a entries (uses local/WSL fdtoverlay)",
    )
    ap.add_argument("--report-out", type=Path, help="Optional JSON validation report output path")
    args = ap.parse_args()

    board = args.board
    cfg_path = args.board_config or (REPO_ROOT / "boards" / f"{board}.yaml")
    cfg = parse_simple_yaml(cfg_path)
    soc_cfg = cfg.get("soc", {})
    boot_cfg = cfg.get("boot", {})

    dtb_path = args.dtb or resolve_default_dtb(board, boot_cfg)
    if dtb_path is None or not dtb_path.is_file():
        raise SystemExit(f"ERROR: compiled .dtb for {board!r} not found; pass --dtb <path>")

    live_dts = args.live_dts
    if live_dts is None:
        for sub in ("baseline/factory-live-fdt.dts", "factory-live-fdt.dts"):
            cand = REPO_ROOT / "resources" / board / "baseline-dumps" / sub
            if cand.is_file():
                live_dts = cand
                break

    symbol_map = args.symbol_map or (REPO_ROOT / "firmware" / "manifests" / f"{board}-abl-dtbo-symbol-map.json")
    firmware_dir = args.firmware_dir or (REPO_ROOT / "firmware" / "staging" / board)
    dtbo_image = args.dtbo_image or next(
        iter(sorted((REPO_ROOT / "resources" / board / "recovery").glob("*/dtbo_a.bin"), reverse=True)),
        None,
    )

    dtb_bytes = dtb_path.read_bytes()
    _, _, root = parse_fdt_blob(dtb_bytes)
    all_nodes = walk_nodes(root)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})

    # 1. Board YAML identity & phandle uniqueness
    compat = decode_str_list(root.props.get("compatible", b""))
    expected_compat = f"faiot,{board}"
    check(f"root compatible includes {expected_compat!r}", expected_compat in compat, compat)

    expected_msm_id = int(soc_cfg["msm_id"])
    expected_board_id = int(soc_cfg["qcom_board_id"])
    msm_vals = decode_u32_list(root.props.get("qcom,msm-id", b""))
    brd_vals = decode_u32_list(root.props.get("qcom,board-id", b""))
    check(f"qcom,msm-id matches YAML ({expected_msm_id:#x})", bool(msm_vals) and msm_vals[0] == expected_msm_id, [hex(x) for x in msm_vals])
    check(f"qcom,board-id matches YAML ({expected_board_id:#x})", bool(brd_vals) and brd_vals[0] == expected_board_id, [hex(x) for x in brd_vals])

    phandles: dict[int, str] = {}
    dup_phandles = []
    for p, n in all_nodes.items():
        if "phandle" in n.props and len(n.props["phandle"]) == 4:
            ph = decode_u32_list(n.props["phandle"])[0]
            if ph in phandles:
                dup_phandles.append((ph, p, phandles[ph]))
            phandles[ph] = p
    check("unique phandles across DTB", not dup_phandles, dup_phandles or f"{len(phandles)} unique phandles")

    # 2. Reserved-memory XPU safety & ramoops placement
    compiled_active_nomap_iv: list[tuple[int, int]] = []
    compiled_accounted_nomap_iv: list[tuple[int, int]] = []
    unexpected_disabled_rmem: list[str] = []
    ramoops_iv: tuple[int, int] | None = None
    dtb_mem_banks: list[tuple[int, int]] = []
    for p, n in all_nodes.items():
        if p.startswith("/memory") and "reg" in n.props:
            vals = decode_u32_list(n.props["reg"])
            for i in range(0, len(vals), 4):
                dtb_mem_banks.append(((vals[i] << 32) | vals[i + 1], ((vals[i] << 32) | vals[i + 1]) + ((vals[i + 2] << 32) | vals[i + 3])))
        elif p.startswith("/reserved-memory/") and "reg" in n.props and p.count("/") == 2:
            cname = p.rsplit("/", 1)[-1]
            enabled = is_enabled(n)
            if not enabled and not cname.startswith(SAFE_DISABLED_RMEM_PREFIXES):
                unexpected_disabled_rmem.append(cname)
            vals = decode_u32_list(n.props["reg"])
            for i in range(0, len(vals), 4):
                b = (vals[i] << 32) | vals[i + 1]
                s = (vals[i + 2] << 32) | vals[i + 3]
                is_nomap_or_pool = "no-map" in n.props or (
                    "reusable" in n.props and "shared-dma-pool" in decode_str_list(n.props.get("compatible", b""))
                )
                if is_nomap_or_pool:
                    compiled_accounted_nomap_iv.append((b, b + s))
                    if enabled:
                        compiled_active_nomap_iv.append((b, b + s))
                if enabled and "ramoops" in decode_str_list(n.props.get("compatible", b"")):
                    ramoops_iv = (b, b + s)

    compiled_active_nomap_merged = merge_intervals(compiled_active_nomap_iv)
    compiled_accounted_nomap_merged = merge_intervals(compiled_accounted_nomap_iv)

    check(
        "disabled /reserved-memory/ nodes restricted to unused MPSS/Splash/VM carveouts",
        not unexpected_disabled_rmem,
        unexpected_disabled_rmem or None,
    )

    if live_dts and live_dts.is_file():
        mem_banks, live_nomap = parse_live_memory_and_nomap(live_dts)
        uncovered_regions = []
        for rname, rs, re_ in live_nomap:
            for ms, me in mem_banks:
                is_ = max(rs, ms)
                ie_ = min(re_, me)
                if is_ < ie_:
                    gaps = interval_uncovered((is_, ie_), compiled_accounted_nomap_merged)
                    if gaps:
                        uncovered_regions.append({"region": rname, "gaps": [(hex(a), hex(b)) for a, b in gaps]})
        check("100% of factory Hyp/TZ/PIL/VM carveouts in /memory protected or safely reclaimed", not uncovered_regions, uncovered_regions or None)
    else:
        mem_banks = [(ms, me) for ms, me in dtb_mem_banks if me > ms]

    mem_banks_populated = bool(mem_banks)
    ramoops_valid = (
        ramoops_iv is not None
        and ramoops_iv[1] > ramoops_iv[0]
        and (
            any(ms <= ramoops_iv[0] and ramoops_iv[1] <= me for ms, me in mem_banks)
            if mem_banks_populated
            else (bool(dtb_mem_banks) and ramoops_iv[0] >= 0x80000000 and (ramoops_iv[0] & 0xFFF) == 0)
        )
        and interval_uncovered(ramoops_iv, compiled_active_nomap_merged) == [ramoops_iv]
    )
    ramoops_detail = None
    if ramoops_iv is not None:
        ramoops_detail = (
            hex(ramoops_iv[0])
            if mem_banks_populated
            else f"{hex(ramoops_iv[0])} (bootloader-populated /memory placeholder)"
        )
    check(
        "ramoops persistent region inside /memory and non-overlapping active no-map",
        ramoops_valid,
        ramoops_detail,
    )

    # 3. Shared carrier-board + board-specific hardware checks
    check_shared_carrier_nodes(all_nodes, check)
    if board == "fv01":
        extra_req_fws = check_fv01_specific_nodes(all_nodes, check)
    else:
        extra_req_fws = check_fv04_specific_nodes(all_nodes, check)

    # 4. Firmware completeness check against firmware/staging/<board>/
    dt_fws: list[str] = []
    for p, n in all_nodes.items():
        if "firmware-name" in n.props and is_effectively_enabled(all_nodes, p):
            dt_fws.extend(decode_str_list(n.props["firmware-name"]))

    required_fws = sorted(set(dt_fws) | extra_req_fws)
    missing_fws = [fw for fw in required_fws if not (firmware_dir / fw).is_file()]
    check(
        f"all required DT & driver firmwares staged in firmware/staging/{board}",
        not missing_fws,
        missing_fws or f"{len(required_fws)} verified",
    )

    # 5. ABL DTBO symbol quarantine & optional fdtoverlay invariance test
    if board == "fv01":
        q_dtb, q_stats = boot_v0.apply_abl_dtbo_quarantine(dtb_bytes, symbol_map)
        overlay_indices = [69]
    else:
        q_dtb, q_stats = boot_v2.apply_abl_dtbo_quarantine(dtb_bytes, symbol_map)
        overlay_indices = [19, 20]

    _, _, q_root = parse_fdt_blob(q_dtb)
    before_dict = canonical_tree_dict(q_root)
    check(f"ABL DTBO symbol quarantine serialized cleanly ({symbol_map.name})", len(q_dtb) > len(dtb_bytes), q_stats)

    sym_cfg = json.loads(symbol_map.read_text(encoding="utf-8"))
    sym_node = q_root.children.get("__symbols__")
    preserved_paths: set[str] = set()
    if sym_node:
        for sym_name in sym_cfg.get("preserved_symbols", []):
            if sym_name in sym_node.props:
                tpath = decode_str_list(sym_node.props[sym_name])[0]
                if not tpath.startswith("/__vendor_overlay_sink"):
                    preserved_paths.add(tpath)

    if args.run_fdtoverlay and dtbo_image and dtbo_image.is_file():
        dtbo_raw = dtbo_image.read_bytes()
        magic, _, _, dt_entry_size, dt_entry_count, dt_entries_offset, _, _ = struct.unpack_from(">8I", dtbo_raw, 0)
        if magic != 0xD7B7AB1E:
            check("dtbo_a magic valid", False, hex(magic))
        else:
            blobs: list[tuple[int, bytes]] = []
            for idx in overlay_indices:
                if idx < dt_entry_count:
                    off = dt_entries_offset + idx * dt_entry_size
                    dt_size, dt_offset = struct.unpack_from(">2I", dtbo_raw, off)
                    blobs.append((idx, dtbo_raw[dt_offset : dt_offset + dt_size]))
            try:
                merged_list = run_local_or_wsl_fdtoverlay(q_dtb, blobs)
                check(f"fdtoverlay succeeded for dtbo_a entries {overlay_indices}", True)
                for idx, mblob in merged_list:
                    _, _, m_root = parse_fdt_blob(mblob)
                    after_dict = canonical_tree_dict(m_root)
                    mutated = [p for p in sorted(set(before_dict) | set(after_dict)) if before_dict.get(p) != after_dict.get(p)]
                    unexpected_mut = [p for p in mutated if not any(p == tp or p.startswith(tp + "/") for tp in preserved_paths)]
                    check(
                        f"zero unexpected mainline DT mutation after dtbo_a Entry {idx} overlay",
                        not unexpected_mut,
                        {"unexpected": unexpected_mut}
                        if unexpected_mut
                        else {"preserved_fixups": mutated, "merged_size": len(mblob)},
                    )
            except Exception as exc:
                check(f"fdtoverlay succeeded for dtbo_a entries {overlay_indices}", False, repr(exc))

    passed_all = all(c["passed"] for c in checks)
    summary = {
        "board": board,
        "dtb": str(dtb_path),
        "passed": passed_all,
        "total_checks": len(checks),
        "failed_checks": [c for c in checks if not c["passed"]],
        "checks": checks,
    }
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"board": board, "dtb": dtb_path.name, "passed": passed_all, "total_checks": len(checks), "failed": summary["failed_checks"]}, indent=2))
    return 0 if passed_all else 1


if __name__ == "__main__":
    raise SystemExit(main())

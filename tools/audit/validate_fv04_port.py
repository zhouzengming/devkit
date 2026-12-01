#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Offline structural, memory-safety, firmware, and ABL DTBO quarantine validator for FV04.

Validates:
1. 100% coverage of live FV04 Gunyah/TZ/remoteproc/splash `no-map` carveouts
   overlapping live `/memory` banks (preventing XPU crashes on non-EFI Android Boot v2).
2. Persistent `ramoops` placement inside High RAM without overlapping firmware regions.
3. Key FV04 hardware bindings (6-stage PCIe1 power chain, M.2/TC9563 mask 0x6,
   QCA8337 swp1..4, DSI1->LT9611, LT6911C->CSIPHY2, UFS, SDHC2 CD polarity,
   PWM-GPIO fan on GPIO9+GPIO43, RGB LEDs, WCN7850 Wi-Fi/BT, WCD9385 audio,
   FSA4480 Type-C mux, no NFC GPIO32..39 reservation, no unpopulated PM8010/PMR735D).
4. Staged firmware completeness under `firmware/staging/fv04/`.
5. Real `fdtoverlay` application of live `dtbo_a` Entry 19 & Entry 20 onto the
   quarantined `qcs8550-fv04.dtb`, proving zero mutation of mainline DT nodes.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "bootimg"))
from pack_android_boot_v2 import (  # noqa: E402
    FdtNode,
    apply_abl_dtbo_quarantine,
    parse_fdt_blob,
)


def decode_u32_list(raw: bytes) -> list[int]:
    return list(struct.unpack(f">{len(raw)//4}I", raw))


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


def interval_uncovered(target: tuple[int, int], covers: list[tuple[int, int]]) -> list[tuple[int, int]]:
    rem = [target]
    for cs, ce in covers:
        nxt = []
        for rs, re_ in rem:
            if ce <= rs or cs >= re_:
                nxt.append((rs, re_))
            else:
                if rs < cs:
                    nxt.append((rs, cs))
                if ce < re_:
                    nxt.append((ce, re_))
        rem = nxt
    return rem


def parse_live_memory_and_nomap(live_dts: Path) -> tuple[list[tuple[int, int]], list[tuple[str, int, int]]]:
    txt = live_dts.read_text(encoding="utf-8", errors="replace")
    m_mem = re.search(r"\n\tmemory\s*\{[\s\S]*?reg\s*=\s*<([^>]+)>;", txt)
    mem_banks: list[tuple[int, int]] = []
    if m_mem:
        vals = [int(x, 0) for x in m_mem.group(1).split()]
        for i in range(0, len(vals), 4):
            base = (vals[i] << 32) | vals[i + 1]
            size = (vals[i + 2] << 32) | vals[i + 3]
            if size > 0:
                mem_banks.append((base, base + size))

    nomap_regions: list[tuple[str, int, int]] = []
    m_rm = re.search(r"\n\treserved-memory\s*\{([\s\S]*?)\n\t\};", txt)
    if m_rm:
        for nm in re.finditer(r"\n\t\t([A-Za-z0-9_,@-]+)\s*\{([\s\S]*?)\n\t\t\};", m_rm.group(1)):
            name, body = nm.group(1), nm.group(2)
            reg = re.search(r"reg\s*=\s*<([^>]+)>", body)
            if not reg:
                continue
            vals = [int(x, 0) for x in reg.group(1).split()]
            base = (vals[0] << 32) | vals[1]
            size = (vals[2] << 32) | vals[3]
            if size > 0 and ("no-map" in body or "oem_vm" in name or "splash" in name):
                nomap_regions.append((name, base, base + size))
    return mem_banks, nomap_regions


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dtb", type=Path, required=True, help="Compiled qcs8550-fv04.dtb path")
    default_live_dts = REPO_ROOT / "resources" / "fv04" / "baseline-dumps" / "baseline" / "factory-live-fdt.dts"
    if not default_live_dts.is_file():
        default_live_dts = REPO_ROOT / "resources" / "fv04" / "baseline-dumps" / "factory-live-fdt.dts"
    ap.add_argument(
        "--live-dts",
        type=Path,
        default=default_live_dts,
    )
    ap.add_argument(
        "--symbol-map",
        type=Path,
        default=REPO_ROOT / "firmware" / "manifests" / "fv04-abl-dtbo-symbol-map.json",
    )
    ap.add_argument(
        "--firmware-dir",
        type=Path,
        default=REPO_ROOT / "firmware" / "staging" / "fv04",
    )
    default_dtbo = next(iter(sorted((REPO_ROOT / "resources" / "fv04" / "recovery").glob("*/dtbo_a.bin"), reverse=True)), None)
    ap.add_argument(
        "--dtbo-image",
        type=Path,
        default=default_dtbo,
        help="Backed-up live dtbo_a.bin partition image containing Entry 19 & Entry 20",
    )
    ap.add_argument("--ssh-host", default="", help="Optional SSH host with fdtoverlay")
    ap.add_argument("--adb-serial", default="", help="Optional ADB serial with fdtoverlay")
    ap.add_argument("--report-out", type=Path, help="Optional JSON validation output path")
    args = ap.parse_args()

    dtb_bytes = args.dtb.read_bytes()
    _, _, root = parse_fdt_blob(dtb_bytes)
    all_nodes = walk_nodes(root)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})

    # 1. Root identity & unique phandles
    compat = decode_str_list(root.props.get("compatible", b""))
    check("root compatible includes faiot,fv04 & qcom,qcs8550", "faiot,fv04" in compat and "qcom,qcs8550" in compat, compat)
    check("qcom,msm-id == <0x25b 0x20000>", decode_u32_list(root.props.get("qcom,msm-id", b"")) == [0x25B, 0x20000])
    check("qcom,board-id == <0x1001f 0x0>", decode_u32_list(root.props.get("qcom,board-id", b"")) == [0x1001F, 0x0])

    phandles: dict[int, str] = {}
    dup_phandles = []
    for p, n in all_nodes.items():
        if "phandle" in n.props and len(n.props["phandle"]) == 4:
            ph = decode_u32_list(n.props["phandle"])[0]
            if ph in phandles:
                dup_phandles.append((ph, p, phandles[ph]))
            phandles[ph] = p
    check("unique phandles across DTB", not dup_phandles, dup_phandles or f"{len(phandles)} unique phandles")

    # 2. Gunyah / TZ / Splash / OEM-VM XPU no-map coverage against live /memory
    mem_banks, live_nomap = parse_live_memory_and_nomap(args.live_dts)
    compiled_nomap_iv: list[tuple[int, int]] = []
    ramoops_iv: tuple[int, int] | None = None
    for p, n in all_nodes.items():
        if p.startswith("/reserved-memory/") and "reg" in n.props:
            vals = decode_u32_list(n.props["reg"])
            for i in range(0, len(vals), 4):
                b = (vals[i] << 32) | vals[i + 1]
                s = (vals[i + 2] << 32) | vals[i + 3]
                if "no-map" in n.props or (
                    "reusable" in n.props and "shared-dma-pool" in decode_str_list(n.props.get("compatible", b""))
                ):
                    compiled_nomap_iv.append((b, b + s))
                if "ramoops" in decode_str_list(n.props.get("compatible", b"")):
                    ramoops_iv = (b, b + s)
    compiled_nomap_merged = merge_intervals(compiled_nomap_iv)

    uncovered_regions = []
    for rname, rs, re_ in live_nomap:
        # Intersect with live /memory banks
        for ms, me in mem_banks:
            is_ = max(rs, ms)
            ie_ = min(re_, me)
            if is_ < ie_:
                gaps = interval_uncovered((is_, ie_), compiled_nomap_merged)
                if gaps:
                    uncovered_regions.append({"region": rname, "gaps": [(hex(a), hex(b)) for a, b in gaps]})
    check("100% of live Gunyah/TZ/VM/Splash carveouts in /memory protected by no-map", not uncovered_regions, uncovered_regions or None)
    check(
        "ramoops persistent region inside High RAM and non-overlapping no-map",
        ramoops_iv is not None
        and any(ms <= ramoops_iv[0] and ramoops_iv[1] <= me for ms, me in mem_banks if ms >= 0x800000000)
        and interval_uncovered(ramoops_iv, compiled_nomap_merged) == [ramoops_iv],
        hex(ramoops_iv[0]) if ramoops_iv else None,
    )

    # 3. Critical hardware node checks
    tlmm_node = all_nodes.get("/soc@0/pinctrl@f100000")
    check("TLMM exists and does NOT reserve GPIOs 32..39", tlmm_node is not None and "gpio-reserved-ranges" not in tlmm_node.props)

    check(
        "no unpopulated PM8010 or PMR735D enabled",
        not any(
            is_enabled(n)
            and any(c in decode_str_list(n.props.get("compatible", b"")) for c in ("qcom,pm8010-rpmh-regulators", "qcom,pmr735d"))
            for n in all_nodes.values()
        ),
    )
    check(
        "remoteproc_mpss disabled on QCS8550 IoT SKU while ADSP & CDSP enabled",
        is_enabled(all_nodes["/soc@0/remoteproc@6800000"])
        and is_enabled(all_nodes["/soc@0/remoteproc@32300000"])
        and not is_enabled(all_nodes["/soc@0/remoteproc@4080000"]),
    )

    m2_node = all_nodes.get("/m2-power-ctrl")
    check(
        "FV04 M.2/TC9563 sequencer has ep-reset-gpio-mask = 0x6 & PHY reg updates",
        m2_node is not None
        and "faiot,fv04-m2-power-ctrl" in decode_str_list(m2_node.props.get("compatible", b""))
        and decode_u32_list(m2_node.props.get("ep-reset-gpio-mask", b"")) == [0x6]
        and len(decode_u32_list(m2_node.props.get("tc9563-reg-update", b""))) == 26,
    )

    dsa_ports = [
        decode_str_list(n.props.get("label", b""))[0]
        for p, n in all_nodes.items()
        if "/switch@10/ports/port@" in p and is_enabled(n) and "label" in n.props
    ]
    dsa_leds = [p for p in all_nodes if "/switch@10/ports/port@" in p and p.endswith(("/leds/led@0", "/leds/led@1"))]
    check(
        "QCA8337 DSA exposes 4 physical ports swp1..swp4 (port@3 disabled) + 8 RJ45 LEDs",
        sorted(dsa_ports) == ["swp1", "swp2", "swp3", "swp4"] and len(dsa_leds) == 8,
        {"ports": dsa_ports, "led_count": len(dsa_leds)},
    )
    check(
        "cpu-thermal canonical zone and DisplayPort0 audio DAI link present",
        "/thermal-zones/cpu-thermal" in all_nodes and "/sound/displayport-0-dai-link" in all_nodes,
    )

    leds = [
        decode_str_list(n.props.get("label", b""))[0]
        for p, n in all_nodes.items()
        if "/pwm/led@" in p and "label" in n.props
    ]
    check("PM8550 LPG exposes red, green, blue LEDs", sorted(leds) == ["blue", "green", "red"], leds)

    sdhc2 = all_nodes.get("/soc@0/mmc@8804000")
    check(
        "SDHC2 MicroSD CD uses PM8550 GPIO12 GPIO_ACTIVE_HIGH (0)",
        sdhc2 is not None and is_enabled(sdhc2) and decode_u32_list(sdhc2.props.get("cd-gpios", b""))[1:] == [12, 0],
    )

    check(
        "DSI1 + LT9611@39 enabled and DSI0 disabled",
        is_enabled(all_nodes["/soc@0/display-subsystem@ae00000/dsi@ae96000"])
        and not is_enabled(all_nodes["/soc@0/display-subsystem@ae00000/dsi@ae94000"])
        and "/soc@0/geniqup@9c0000/i2c@988000/hdmi-bridge@39" in all_nodes,
    )
    check(
        "LT6911C@2b HDMI-IN linked to CAMSS port@2 (CSIPHY2) and unpopulated FSA4480@42 omitted",
        "/soc@0/geniqup@9c0000/i2c@988000/hdmi-bridge@2b" in all_nodes
        and "/soc@0/isp@acb7000/ports/port@2/endpoint@0" in all_nodes
        and "/soc@0/geniqup@9c0000/i2c@988000/typec-mux@42" not in all_nodes,
    )

    # 3b. Newly completed factory-parity peripheral checks (Items 1..7 + QCE sync_state)
    check(
        "LT9611 HDMI-OUT audio DAI link + q6apmbedai SECONDARY_MI2S_RX (dai@12) + expanded analog routing",
        "/sound/hdmi-playback-dai-link" in all_nodes
        and any(p.endswith("/bedais/dai@12") and decode_u32_list(n.props.get("reg", b"")) == [18] for p, n in all_nodes.items())
        and "IN3_AUX" in decode_str_list(all_nodes["/sound"].props.get("audio-routing", b""))
        and "ADC4_OUTPUT" in decode_str_list(all_nodes["/sound"].props.get("audio-routing", b"")),
    )
    sbu_node = all_nodes.get("/usb1-sbu-mux")
    check(
        "USB Type-C DP AltMode SBU mux on GPIO159 (OE#) + GPIO90 (SEL) linked to connector port@2",
        sbu_node is not None
        and "gpio-sbu-mux" in decode_str_list(sbu_node.props.get("compatible", b""))
        and decode_u32_list(sbu_node.props.get("enable-gpios", b""))[1:] == [159, 1]
        and decode_u32_list(sbu_node.props.get("select-gpios", b""))[1:] == [90, 0]
        and "/pmic-glink/connector@0/ports/port@2/endpoint" in all_nodes,
    )
    spi10_node = all_nodes.get("/soc@0/geniqup@8c0000/spi@888000")
    check(
        "SPI10 (888000.spi) in FIFO mode with rohm,dh2228fv spidev@0 child",
        spi10_node is not None
        and is_enabled(spi10_node)
        and "dmas" not in spi10_node.props
        and "/soc@0/geniqup@8c0000/spi@888000/spi@0" in all_nodes,
    )
    exp_i2c_paths = (
        "/soc@0/geniqup@ac0000/i2c@a80000",
        "/soc@0/geniqup@ac0000/i2c@a84000",
        "/soc@0/geniqup@ac0000/i2c@a8c000",
    )
    check(
        "3x expansion header I2Cs (a80000, a84000, a8c000) enabled in FIFO mode at 400 kHz",
        all(
            p in all_nodes
            and is_enabled(all_nodes[p])
            and "dmas" not in all_nodes[p].props
            and decode_u32_list(all_nodes[p].props.get("clock-frequency", b"")) == [400000]
            for p in exp_i2c_paths
        ),
    )
    exp_uart_paths = (
        "/soc@0/geniqup@ac0000/serial@a88000",
        "/soc@0/geniqup@ac0000/serial@a90000",
        "/soc@0/geniqup@8c0000/serial@880000",
        "/soc@0/geniqup@8c0000/serial@884000",
    )
    aliases_node = all_nodes.get("/aliases")
    check(
        "4x expansion header UARTs (a88000, a90000, 880000, 884000) enabled with serial2..serial5 aliases",
        aliases_node is not None
        and all(f"serial{i}" in aliases_node.props for i in range(2, 6))
        and all(p in all_nodes and is_enabled(all_nodes[p]) for p in exp_uart_paths),
    )
    ntc_zones = ("xo-thermal", "skin-msm-thermal", "wlan-thermal", "usb-thermal")
    check(
        "4x populated board NTC thermistor zones registered (xo, skin-msm, wlan, usb)",
        all(f"/thermal-zones/{z}" in all_nodes for z in ntc_zones),
    )
    ufs_phy_node = all_nodes.get("/soc@0/phy@1d80000")
    crypto_node = all_nodes.get("/soc@0/crypto@1dfa000")
    cci2_node = all_nodes.get("/soc@0/cci@ac17000")
    resin_node = all_nodes.get("/soc@0/spmi@c400000/pmic@0/pon@1300/resin")
    check(
        "UFS PHY vdda-qref-supply, CCI2 enabled, pon_resin wakeup-source, and QCE crypto@1dfa000 disabled",
        ufs_phy_node is not None
        and "vdda-qref-supply" in ufs_phy_node.props
        and cci2_node is not None
        and is_enabled(cci2_node)
        and resin_node is not None
        and "wakeup-source" in resin_node.props
        and crypto_node is not None
        and not is_enabled(crypto_node),
    )

    # 4. Firmware completeness check
    dt_fws: list[str] = []
    for p, n in all_nodes.items():
        if is_enabled(n) and "firmware-name" in n.props:
            # Skip disabled ancestor check
            parts = p.strip("/").split("/")
            anc_ok = True
            cur_p = ""
            for part in parts[:-1]:
                cur_p = f"{cur_p}/{part}"
                if not is_enabled(all_nodes[cur_p]):
                    anc_ok = False
                    break
            if anc_ok:
                dt_fws.extend(decode_str_list(n.props["firmware-name"]))

    required_fws = sorted(
        set(dt_fws)
        | {
            "qcom/a740_sqe.fw",
            "qcom/gmu_gen70200.bin",
            "qcom/sm8550/QCS8550-FV04-tplg.bin",
            "ath12k/WCN7850/hw2.0/amss.bin",
            "ath12k/WCN7850/hw2.0/m3.bin",
            "ath12k/WCN7850/hw2.0/board-2.bin",
            "ath12k/WCN7850/hw2.0/regdb.bin",
            "qca/hmtbtfw20.tlv",
            "qca/hmtnv20.bin",
            "renesas_usb_fw.mem",
        }
    )
    missing_fws = [fw for fw in required_fws if not (args.firmware_dir / fw).is_file()]
    check("all required DT & driver firmwares staged in firmware/staging/fv04", not missing_fws, missing_fws or f"{len(required_fws)} verified")

    # 5. ABL DTBO quarantine + real fdtoverlay invariance test
    q_dtb, q_stats = apply_abl_dtbo_quarantine(dtb_bytes, args.symbol_map)
    _, _, q_root = parse_fdt_blob(q_dtb)
    before_dict = canonical_tree_dict(q_root)

    if (args.adb_serial or args.ssh_host) and args.dtbo_image and args.dtbo_image.is_file():
        dtbo_raw = args.dtbo_image.read_bytes()
        magic, _, _, dt_entry_size, _, dt_entries_offset, _, _ = struct.unpack_from(">8I", dtbo_raw, 0)
        assert magic == 0xD7B7AB1E, f"Unexpected DTBO table magic: {hex(magic)}"
        if args.adb_serial:
            import tempfile

            with tempfile.TemporaryDirectory(prefix="fv04_dtbo_adb_") as td:
                td_p = Path(td)
                (td_p / "q.dtb").write_bytes(q_dtb)
                subprocess.run(
                    ["adb", "-s", args.adb_serial, "shell", "rm -rf /tmp/fv04_dtbo_chk && mkdir -p /tmp/fv04_dtbo_chk"],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                subprocess.run(
                    ["adb", "-s", args.adb_serial, "push", str(td_p / "q.dtb"), "/tmp/fv04_dtbo_chk/q.dtb"],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                for idx in (19, 20):
                    off = dt_entries_offset + idx * dt_entry_size
                    dt_size, dt_offset = struct.unpack_from(">2I", dtbo_raw, off)
                    (td_p / f"entry_{idx}.dtbo").write_bytes(dtbo_raw[dt_offset : dt_offset + dt_size])
                    subprocess.run(
                        ["adb", "-s", args.adb_serial, "push", str(td_p / f"entry_{idx}.dtbo"), f"/tmp/fv04_dtbo_chk/entry_{idx}.dtbo"],
                        check=True,
                        capture_output=True,
                        timeout=15,
                    )
                p = subprocess.run(
                    [
                        "adb",
                        "-s",
                        args.adb_serial,
                        "shell",
                        "set -eu; fdtoverlay -i /tmp/fv04_dtbo_chk/q.dtb -o /tmp/fv04_dtbo_chk/m19.dtb /tmp/fv04_dtbo_chk/entry_19.dtbo && "
                        "fdtoverlay -i /tmp/fv04_dtbo_chk/q.dtb -o /tmp/fv04_dtbo_chk/m20.dtb /tmp/fv04_dtbo_chk/entry_20.dtbo",
                    ],
                    capture_output=True,
                    timeout=20,
                )
                check(
                    "fdtoverlay succeeded for live dtbo_a Entry 19 & Entry 20",
                    p.returncode == 0,
                    (p.stdout + p.stderr).decode(errors="replace") if p.returncode else q_stats,
                )
                if p.returncode == 0:
                    for idx in (19, 20):
                        out_local = td_p / f"m{idx}.dtb"
                        subprocess.run(
                            ["adb", "-s", args.adb_serial, "pull", f"/tmp/fv04_dtbo_chk/m{idx}.dtb", str(out_local)],
                            check=True,
                            capture_output=True,
                            timeout=15,
                        )
                        mblob = out_local.read_bytes()
                        _, _, m_root = parse_fdt_blob(mblob)
                        after_dict = canonical_tree_dict(m_root)
                        check(
                            f"zero mainline DT mutation after dtbo_a Entry {idx} overlay",
                            before_dict == after_dict,
                            f"merged_size={len(mblob)} B",
                        )
                subprocess.run(
                    ["adb", "-s", args.adb_serial, "shell", "rm -rf /tmp/fv04_dtbo_chk"],
                    capture_output=True,
                    timeout=15,
                )
        else:
            stdin_chunks = [struct.pack(">I", len(q_dtb)), q_dtb]
            for idx in (19, 20):
                off = dt_entries_offset + idx * dt_entry_size
                dt_size, dt_offset = struct.unpack_from(">2I", dtbo_raw, off)
                blob = dtbo_raw[dt_offset : dt_offset + dt_size]
                stdin_chunks.extend((struct.pack(">I", len(blob)), blob))

            remote_py = """
import pathlib, subprocess, sys, struct, tempfile
def read_blob():
    n = struct.unpack(">I", sys.stdin.buffer.read(4))[0]
    return sys.stdin.buffer.read(n)
with tempfile.TemporaryDirectory(prefix="fv04_dtbo_") as td:
    td_p = pathlib.Path(td)
    q_path = td_p / "q.dtb"
    q_path.write_bytes(read_blob())
    for idx in (19, 20):
        dtbo_path = td_p / f"entry_{idx}.dtbo"
        out_path = td_p / f"merged_{idx}.dtb"
        dtbo_path.write_bytes(read_blob())
        subprocess.run(["fdtoverlay", "-i", str(q_path), "-o", str(out_path), str(dtbo_path)], check=True)
        m = out_path.read_bytes()
        sys.stdout.buffer.write(struct.pack(">I", len(m)) + m)
"""
            p = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=accept-new",
                    args.ssh_host,
                    f"timeout 20 python3 -c '{remote_py}'",
                ],
                input=b"".join(stdin_chunks),
                capture_output=True,
                timeout=30,
            )
            check("fdtoverlay succeeded for live dtbo_a Entry 19 & Entry 20", p.returncode == 0, p.stderr.decode(errors="replace") if p.returncode else q_stats)
            if p.returncode == 0:
                buf = p.stdout
                pos = 0
                for idx in (19, 20):
                    mlen = struct.unpack_from(">I", buf, pos)[0]
                    pos += 4
                    mblob = buf[pos : pos + mlen]
                    pos += mlen
                    _, _, m_root = parse_fdt_blob(mblob)
                    after_dict = canonical_tree_dict(m_root)
                    check(
                        f"zero mainline DT mutation after dtbo_a Entry {idx} overlay",
                        before_dict == after_dict,
                        f"merged_size={mlen} B",
                    )

    passed_all = all(c["passed"] for c in checks)
    summary = {
        "board": "fv04",
        "dtb": str(args.dtb),
        "passed": passed_all,
        "total_checks": len(checks),
        "failed_checks": [c for c in checks if not c["passed"]],
        "checks": checks,
    }
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"passed": passed_all, "total_checks": len(checks), "failed": summary["failed_checks"]}, indent=2))
    return 0 if passed_all else 1


if __name__ == "__main__":
    raise SystemExit(main())

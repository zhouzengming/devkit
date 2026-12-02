#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Pack an Android Boot Image v2 (uncompressed ARM64 Image + optional ramdisk + v2 DTB slot).

Reads board parameters from boards/<board>.yaml (page_size, kernel_addr, ramdisk_addr,
tags_addr, dtb_addr) and applies the board's Qualcomm ABL vendor DTBO symbol quarantine
map (firmware/manifests/<board>-abl-dtbo-symbol-map.json) onto the embedded DTB copy
while leaving the canonical compiled .dtb untouched.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ANDROID_MAGIC = b"ANDROID!"
BOOT_HEADER_V2_SIZE = 1660
FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9

REPO_ROOT = Path(__file__).resolve().parents[2]


def align(value: int, boundary: int) -> int:
    return (value + boundary - 1) // boundary * boundary


def parse_simple_yaml(path: Path) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, sep, val = line.strip().partition(":")
        if not sep:
            continue
        val = val.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if not val:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                parsed: Any = val[1:-1].replace('\\"', '"')
            elif val.lower() in ("null", "~"):
                parsed = None
            elif val.lower() in ("true", "false"):
                parsed = val.lower() == "true"
            else:
                try:
                    parsed = int(val, 0)
                except ValueError:
                    try:
                        parsed = float(val)
                    except ValueError:
                        parsed = val
            parent[key] = parsed
    return root


@dataclass
class FdtNode:
    name: str
    props: dict[str, bytes] = field(default_factory=dict)
    children: dict[str, FdtNode] = field(default_factory=dict)

    def find_path(self, path: str) -> FdtNode | None:
        if path == "/":
            return self
        cur: FdtNode = self
        for part in path.strip("/").split("/"):
            nxt = cur.children.get(part)
            if nxt is None:
                return None
            cur = nxt
        return cur


def parse_fdt_blob(blob: bytes) -> tuple[int, list[tuple[int, int]], FdtNode]:
    (
        magic,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        off_mem_rsvmap,
        version,
        _last_comp_version,
        boot_cpuid_phys,
        size_dt_strings,
        size_dt_struct,
    ) = struct.unpack_from(">10I", blob, 0)
    if magic != FDT_MAGIC:
        raise ValueError(f"invalid FDT magic: {magic:#x}")
    if version < 16 or totalsize > len(blob):
        raise ValueError(f"unsupported FDT version={version} totalsize={totalsize}")

    rsvmap: list[tuple[int, int]] = []
    roff = off_mem_rsvmap
    while roff + 16 <= totalsize:
        addr, size = struct.unpack_from(">QQ", blob, roff)
        roff += 16
        if addr == 0 and size == 0:
            break
        rsvmap.append((addr, size))

    strings = blob[off_dt_strings : off_dt_strings + size_dt_strings]

    def get_str(noff: int) -> str:
        end = strings.index(b"\x00", noff)
        return strings[noff:end].decode("utf-8")

    pos = off_dt_struct
    end_struct = off_dt_struct + size_dt_struct
    stack: list[FdtNode] = []
    root: FdtNode | None = None

    while pos < end_struct:
        token = struct.unpack_from(">I", blob, pos)[0]
        pos += 4
        if token == FDT_BEGIN_NODE:
            nul = blob.index(b"\x00", pos)
            name = blob[pos:nul].decode("utf-8")
            pos = align(nul + 1, 4)
            node = FdtNode(name=name)
            if not stack:
                root = node
            else:
                stack[-1].children[name] = node
            stack.append(node)
        elif token == FDT_END_NODE:
            stack.pop()
        elif token == FDT_PROP:
            plen, nameoff = struct.unpack_from(">II", blob, pos)
            pos += 8
            pval = blob[pos : pos + plen]
            pos = align(pos + plen, 4)
            stack[-1].props[get_str(nameoff)] = pval
        elif token == FDT_NOP:
            continue
        elif token == FDT_END:
            break
        else:
            raise ValueError(f"unknown FDT token {token} at offset {pos - 4:#x}")

    if root is None or stack:
        raise ValueError("malformed FDT node hierarchy")
    return boot_cpuid_phys, rsvmap, root


def serialize_fdt_blob(
    boot_cpuid_phys: int, rsvmap: list[tuple[int, int]], root: FdtNode
) -> bytes:
    str_offsets: dict[str, int] = {}
    str_buf = bytearray()

    def intern_str(name: str) -> int:
        off = str_offsets.get(name)
        if off is None:
            off = len(str_buf)
            str_offsets[name] = off
            str_buf.extend(name.encode("utf-8") + b"\x00")
        return off

    struct_buf = bytearray()

    def emit_node(node: FdtNode) -> None:
        struct_buf.extend(struct.pack(">I", FDT_BEGIN_NODE))
        nb = node.name.encode("utf-8") + b"\x00"
        struct_buf.extend(nb)
        struct_buf.extend(b"\x00" * (align(len(nb), 4) - len(nb)))
        for pname, pval in node.props.items():
            noff = intern_str(pname)
            struct_buf.extend(struct.pack(">III", FDT_PROP, len(pval), noff))
            struct_buf.extend(pval)
            struct_buf.extend(b"\x00" * (align(len(pval), 4) - len(pval)))
        for child in node.children.values():
            emit_node(child)
        struct_buf.extend(struct.pack(">I", FDT_END_NODE))

    emit_node(root)
    struct_buf.extend(struct.pack(">I", FDT_END))

    rsv_buf = bytearray()
    for addr, size in rsvmap:
        rsv_buf.extend(struct.pack(">QQ", addr, size))
    rsv_buf.extend(struct.pack(">QQ", 0, 0))

    off_mem_rsvmap = align(40, 8)
    off_dt_struct = align(off_mem_rsvmap + len(rsv_buf), 4)
    off_dt_strings = off_dt_struct + len(struct_buf)
    totalsize = off_dt_strings + len(str_buf)

    hdr = struct.pack(
        ">10I",
        FDT_MAGIC,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        off_mem_rsvmap,
        17,
        16,
        boot_cpuid_phys,
        len(str_buf),
        len(struct_buf),
    )
    out = bytearray(hdr)
    out.extend(b"\x00" * (off_mem_rsvmap - len(out)))
    out.extend(rsv_buf)
    out.extend(b"\x00" * (off_dt_struct - len(out)))
    out.extend(struct_buf)
    out.extend(str_buf)
    return bytes(out)


def collect_phandles(node: FdtNode, used: set[int]) -> None:
    for key in ("phandle", "linux,phandle"):
        raw = node.props.get(key)
        if raw and len(raw) == 4:
            used.add(struct.unpack(">I", raw)[0])
    for child in node.children.values():
        collect_phandles(child, used)


def apply_abl_dtbo_quarantine(dtb_bytes: bytes, map_path: Path) -> tuple[bytes, dict[str, int]]:
    spec = json.loads(map_path.read_text(encoding="utf-8"))
    sink_mode: str = spec.get("sink_mode", "single_node")
    sink_symbols: list[str] = spec["sink_symbols"]
    preserved_symbols: dict[str, str] = spec.get("preserved_symbols", {})
    override_board_id: list[int] | None = spec.get("override_board_id")
    rename_rmem: dict[str, str] = spec.get("rename_reserved_memory", {})

    boot_cpu, rsvmap, root = parse_fdt_blob(dtb_bytes)
    if override_board_id is not None and len(override_board_id) == 2:
        root.props["qcom,board-id"] = struct.pack(">2I", override_board_id[0], override_board_id[1])

    rm_node = root.children.get("reserved-memory")
    if rm_node:
        for old_name, new_name in rename_rmem.items():
            if old_name in rm_node.children:
                moved = rm_node.children.pop(old_name)
                moved.name = new_name
                rm_node.children[new_name] = moved
        # Under factory Qualcomm UEFI + ABL (DisplayDxe splash scanout + Hyp VM XPU),
        # keep all /reserved-memory/* carveouts active so Linux does not reclaim pages
        # still locked by factory UEFI/Hyp (headless U-Boot uses --no-abl-quarantine).
        if spec.get("enable_disabled_rmem_for_abl", True):
            for rm_child in rm_node.children.values():
                if rm_child.props.get("status", b"").rstrip(b"\x00") == b"disabled":
                    rm_child.props.pop("status", None)

    # Disable unpopulated 40-pin header QUPv3 SEs that lack HLOS FIFO QUPAC entries
    # in legacy factory devcfg.mbn revisions (e.g. public 2025-07-25 Ubuntu 2025112013),
    # preventing Gunyah Stage-2 XPU Synchronous External Aborts during ABL fastboot boot.
    for dis_path in spec.get("disable_nodes_for_abl", []):
        dis_node = root.find_path(dis_path)
        if dis_node is not None:
            dis_node.props["status"] = b"disabled\x00"

    used_phandles: set[int] = set()
    collect_phandles(root, used_phandles)
    next_phandle = 1

    def ensure_phandle(target_node: FdtNode) -> None:
        nonlocal next_phandle
        if "phandle" in target_node.props:
            return
        while next_phandle in used_phandles or next_phandle >= 0x7FFF:
            next_phandle += 1
        used_phandles.add(next_phandle)
        target_node.props["phandle"] = struct.pack(">I", next_phandle)
        next_phandle += 1

    sym_node = root.children.setdefault("__symbols__", FdtNode(name="__symbols__"))
    orig_symbols = dict(sym_node.props)
    sym_node.props.clear()

    preserved_added = 0
    for sym, path in preserved_symbols.items():
        target = root.find_path(path)
        if target is None:
            raise ValueError(f"preserved symbol {sym!r} target {path!r} missing from DTB")
        ensure_phandle(target)
        encoded = path.encode("utf-8") + b"\x00"
        if sym not in orig_symbols:
            preserved_added += 1
        sym_node.props[sym] = encoded

    overwritten = 0
    if sink_mode == "per_symbol":
        sink_container_path: str = spec.get("sink_container", "/__vendor_overlay_sink")
        sink_container_name = sink_container_path.strip("/")
        sink_base_phandle = int(spec.get("sink_phandle_base", "0x4000"), 0)
        sink_container = FdtNode(name=sink_container_name)
        sink_container.props["status"] = b"disabled\x00"
        sink_container.props["#address-cells"] = struct.pack(">I", 2)
        sink_container.props["#size-cells"] = struct.pack(">I", 2)
        root.children[sink_container_name] = sink_container

        cur_ph = sink_base_phandle
        for sym in sink_symbols:
            if sym in preserved_symbols:
                continue
            while cur_ph in used_phandles:
                cur_ph += 1
            used_phandles.add(cur_ph)
            child = FdtNode(name=sym)
            child.props["phandle"] = struct.pack(">I", cur_ph)
            child.props["status"] = b"disabled\x00"
            sink_container.children[sym] = child
            sink_encoded = f"/{sink_container_name}/{sym}".encode("utf-8") + b"\x00"
            if sym in orig_symbols and orig_symbols[sym] != sink_encoded:
                overwritten += 1
            sym_node.props[sym] = sink_encoded
            cur_ph += 1
        sink_root_name = sink_container_name
    else:
        sink_target: str = spec["sink_target"]
        sink_phandle = int(spec["sink_phandle"], 0)
        if sink_phandle in used_phandles:
            raise ValueError(f"sink phandle {sink_phandle:#x} collides with existing DTB phandle")
        used_phandles.add(sink_phandle)
        sink_parts = sink_target.strip("/").split("/")
        cur = root
        for idx, part in enumerate(sink_parts):
            cur = cur.children.setdefault(part, FdtNode(name=part))
            if idx == 0:
                cur.props["status"] = b"disabled\x00"
        cur.props = {
            "phandle": struct.pack(">I", sink_phandle),
            "status": b"disabled\x00",
            "#clock-cells": struct.pack(">I", 0),
            "#reset-cells": struct.pack(">I", 1),
            "#power-domain-cells": struct.pack(">I", 1),
            "#interconnect-cells": struct.pack(">I", 2),
            "#gpio-cells": struct.pack(">I", 2),
            "#pwm-cells": struct.pack(">I", 2),
            "gpio-controller": b"",
        }
        sink_encoded = sink_target.encode("utf-8") + b"\x00"
        for sym in sink_symbols:
            if sym in orig_symbols and orig_symbols[sym] != sink_encoded:
                overwritten += 1
            sym_node.props[sym] = sink_encoded
        sink_root_name = sink_parts[0]

    for tail_name in ("__symbols__", sink_root_name):
        if tail_name in root.children:
            root.children[tail_name] = root.children.pop(tail_name)

    new_dtb = serialize_fdt_blob(boot_cpu, rsvmap, root)
    stats = {
        "total_symbols": len(sym_node.props),
        "preserved_added": preserved_added,
        "sink_symbols_applied": len(sink_symbols),
        "mainline_symbols_quarantined": overwritten,
        "quarantined_dtb_bytes": len(new_dtb),
    }
    return new_dtb, stats


def load_arm64_raw_image(kernel_path: Path) -> tuple[bytes, dict[str, Any]]:
    blob = kernel_path.read_bytes()
    if blob.startswith(b"\x1f\x8b\x08"):
        dec = zlib.decompressobj(31)
        raw = dec.decompress(blob) + dec.flush()
    else:
        raw = blob

    if len(raw) < 64 or raw[56:60] != b"ARM\x64":
        raise ValueError(f"{kernel_path} does not contain a valid ARM64 Linux Image header")
    text_offset, image_size, flags = struct.unpack_from("<QQQ", raw, 8)
    info = {
        "uncompressed_bytes": len(raw),
        "text_offset": hex(text_offset),
        "image_size": image_size,
        "image_size_hex": hex(image_size),
        "image_size_mib": round(image_size / (1024 * 1024), 3),
        "flags": hex(flags),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return raw, info


def pack_v2_bootimg(
    kernel: bytes,
    ramdisk: bytes,
    dtb: bytes,
    cmdline: str,
    page_size: int = 4096,
    kernel_addr: int = 0x80008000,
    ramdisk_addr: int = 0x80000000,
    second_addr: int = 0x0,
    tags_addr: int = 0x80000100,
    dtb_addr: int = 0x81F00000,
    os_version: int = 0,
    board_name: str = "",
) -> tuple[bytes, str]:
    cmd_bytes = cmdline.encode("ascii")
    if len(cmd_bytes) > 1535:
        raise ValueError(f"cmdline length {len(cmd_bytes)} B exceeds v2 1535 B limit")
    primary_cmd = cmd_bytes[:511]
    extra_cmd = cmd_bytes[511:1535]
    name_bytes = board_name.encode("ascii")[:15]

    sha1 = hashlib.sha1()
    for section in (kernel, ramdisk, b"", b"", dtb):
        sha1.update(section)
        sha1.update(struct.pack("<I", len(section)))
    digest = sha1.digest()
    header_id = digest + b"\x00" * (32 - len(digest))

    header = bytearray(page_size)
    struct.pack_into(
        "<8s10I16s512s32s1024sIQIIQ",
        header,
        0,
        ANDROID_MAGIC,
        len(kernel),
        kernel_addr,
        len(ramdisk),
        ramdisk_addr,
        0,
        second_addr,
        tags_addr,
        page_size,
        2,  # header_version = 2
        os_version,
        name_bytes.ljust(16, b"\x00"),
        primary_cmd.ljust(512, b"\x00"),
        header_id,
        extra_cmd.ljust(1024, b"\x00"),
        0,  # recovery_dtbo_size
        0,  # recovery_dtbo_offset
        BOOT_HEADER_V2_SIZE,
        len(dtb),
        dtb_addr,
    )

    out = bytearray(header)
    for section in (kernel, ramdisk, dtb):
        if section:
            out.extend(section)
            pad = align(len(section), page_size) - len(section)
            if pad:
                out.extend(b"\x00" * pad)

    return bytes(out), digest.hex()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="fv04", help="Board ID matching boards/<board>.yaml")
    ap.add_argument("--board-config", type=Path, help="Explicit path to board YAML")
    ap.add_argument("--kernel", type=Path, required=True, help="Path to ARM64 Image or Image.gz")
    ap.add_argument("--dtb", type=Path, required=True, help="Path to canonical compiled .dtb")
    ap.add_argument("--ramdisk", type=Path, help="Optional initramfs archive (default: empty for skip_initramfs)")
    ap.add_argument("--inherit-ramdisk", action="store_true", help="Copy ramdisk from --base-boot")
    ap.add_argument("--cmdline", help="Kernel command line string")
    ap.add_argument("--base-boot", type=Path, help="Existing v2 boot.img to inherit addresses/cmdline from")
    ap.add_argument("--abl-symbol-map", type=Path, help="JSON map for ABL vendor DTBO quarantine")
    ap.add_argument("--no-abl-quarantine", action="store_true", help="Embed unmodified DTB without ABL quarantine")
    ap.add_argument(
        "--gzip-kernel",
        action="store_true",
        help="Compress ARM64 Image with gzip inside the v2 kernel slot (required for U-Boot fastboot boot 2 MiB alignment)",
    )
    ap.add_argument("--output", type=Path, required=True, help="Output boot.img path")
    ap.add_argument("--manifest", type=Path, help="Optional JSON build manifest output path")
    args = ap.parse_args()

    cfg_path = args.board_config or (REPO_ROOT / "boards" / f"{args.board}.yaml")
    cfg = parse_simple_yaml(cfg_path)
    boot_cfg = cfg.get("boot", {})
    if boot_cfg.get("format") != "android_boot_v2":
        raise SystemExit(f"board {args.board!r} uses boot format {boot_cfg.get('format')!r}, not android_boot_v2")

    page_size = int(boot_cfg.get("page_size", 4096))
    kernel_addr = int(boot_cfg.get("kernel_addr", 0x80008000))
    ramdisk_addr = int(boot_cfg.get("ramdisk_addr", 0x80000000))
    tags_addr = int(boot_cfg.get("tags_addr", 0x80000100))
    dtb_addr = int(boot_cfg.get("dtb_addr", 0x81F00000))
    second_addr = 0
    os_version = 0
    cmdline: str | None = args.cmdline
    ramdisk_bytes = b""

    if args.base_boot:
        bdata = args.base_boot.read_bytes()
        if not bdata.startswith(ANDROID_MAGIC):
            raise SystemExit(f"{args.base_boot} is not an ANDROID! boot image")
        k_sz, kernel_addr, r_sz, ramdisk_addr, _, second_addr, tags_addr, page_size, hv, os_version = (
            struct.unpack_from("<10I", bdata, 8)
        )
        if hv != 2:
            raise SystemExit(f"expected boot header v2 in {args.base_boot}, got v{hv}")
        _, dtb_addr = struct.unpack_from("<IQ", bdata, 1648)
        if cmdline is None:
            p_cmd = bdata[64:576].split(b"\x00", 1)[0]
            e_cmd = bdata[608:1632].split(b"\x00", 1)[0]
            cmdline = (p_cmd + e_cmd).decode("ascii")
        if args.inherit_ramdisk and r_sz > 0:
            r_off = page_size + align(k_sz, page_size)
            ramdisk_bytes = bdata[r_off : r_off + r_sz]

    if args.ramdisk:
        ramdisk_bytes = args.ramdisk.read_bytes()

    if cmdline is None:
        cfg_cmd = boot_cfg.get("default_cmdline")
        if cfg_cmd:
            cmdline = str(cfg_cmd)
        else:
            uart_addr = int(boot_cfg.get("debug_uart_addr", 0x00A9C000))
            cmdline = (
                f"printk.devkmsg=on console=tty0 console=ttyMSM0,115200n8 "
                f"earlycon=qcom_geni,{uart_addr:#010x} "
                f"clk_ignore_unused pd_ignore_unused scsi_mod.scan=sync "
                f"net.ifnames=0 panic=5"
            )

    raw_img, kinfo = load_arm64_raw_image(args.kernel)
    if args.gzip_kernel:
        kernel_payload = gzip.compress(raw_img, compresslevel=6, mtime=0)
        kinfo["kernel_slot_compression"] = "gzip"
    else:
        kernel_payload = raw_img
        kinfo["kernel_slot_compression"] = "none"
    kinfo["kernel_slot_bytes"] = len(kernel_payload)
    raw_dtb = args.dtb.read_bytes()

    quarantine_stats: dict[str, int] | None = None
    map_path = args.abl_symbol_map
    if map_path is None and not args.no_abl_quarantine:
        default_map = REPO_ROOT / "firmware" / "manifests" / f"{args.board}-abl-dtbo-symbol-map.json"
        if default_map.exists():
            map_path = default_map

    if map_path and not args.no_abl_quarantine:
        embedded_dtb, quarantine_stats = apply_abl_dtbo_quarantine(raw_dtb, map_path)
    else:
        embedded_dtb = raw_dtb

    boot_bytes, sha1_id = pack_v2_bootimg(
        kernel=kernel_payload,
        ramdisk=ramdisk_bytes,
        dtb=embedded_dtb,
        cmdline=cmdline,
        page_size=page_size,
        kernel_addr=kernel_addr,
        ramdisk_addr=ramdisk_addr,
        second_addr=second_addr,
        tags_addr=tags_addr,
        dtb_addr=dtb_addr,
        os_version=os_version,
    )

    if len(boot_bytes) > 96 * 1024 * 1024:
        raise SystemExit(f"ERROR: boot.img size {len(boot_bytes)} B exceeds 96 MiB boot_a partition")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(boot_bytes)

    manifest = {
        "board": args.board,
        "format": "android_boot_v2",
        "header_version": 2,
        "header_size": BOOT_HEADER_V2_SIZE,
        "output": str(args.output),
        "output_bytes": len(boot_bytes),
        "output_sha256": hashlib.sha256(boot_bytes).hexdigest(),
        "mkbootimg_sha1_id": sha1_id,
        "page_size": page_size,
        "addresses": {
            "kernel_addr": hex(kernel_addr),
            "ramdisk_addr": hex(ramdisk_addr),
            "tags_addr": hex(tags_addr),
            "dtb_addr": hex(dtb_addr),
        },
        "cmdline": cmdline,
        "cmdline_bytes": len(cmdline.encode("ascii")),
        "ramdisk_bytes": len(ramdisk_bytes),
        "kernel": kinfo,
        "canonical_dtb": str(args.dtb),
        "canonical_dtb_bytes": len(raw_dtb),
        "canonical_dtb_sha256": hashlib.sha256(raw_dtb).hexdigest(),
        "embedded_dtb_bytes": len(embedded_dtb),
        "embedded_dtb_sha256": hashlib.sha256(embedded_dtb).hexdigest(),
        "abl_quarantine": quarantine_stats,
    }
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

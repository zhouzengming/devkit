#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Pack an Android Legacy v0 boot.img (gzip Image + appended DTB) from mainline build outputs.

Reads board constraints from boards/<board>.yaml (cmdline byte limit, uncompressed
ARM64 Image ceiling) and optionally applies an in-memory Qualcomm ABL vendor DTBO
symbol quarantine map onto the embedded DTB copy while leaving the canonical
kernel/linux .dtb artifact untouched.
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
    """Parse 2-level key/value YAML files (such as boards/*.yaml) using stdlib only."""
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
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                parsed: Any = val[1:-1]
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


def serialize_fdt_blob(boot_cpuid_phys: int, rsvmap: list[tuple[int, int]], root: FdtNode) -> bytes:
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
    sink_target: str = spec["sink_target"]
    sink_phandle = int(spec["sink_phandle"], 0)
    sink_symbols: list[str] = spec["sink_symbols"]
    preserved_symbols: dict[str, str] = spec.get("preserved_symbols", {})

    boot_cpu, rsvmap, root = parse_fdt_blob(dtb_bytes)
    used_phandles: set[int] = set()
    collect_phandles(root, used_phandles)
    if sink_phandle in used_phandles:
        raise ValueError(f"sink phandle {sink_phandle:#x} collides with existing DTB phandle")
    used_phandles.add(sink_phandle)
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

    # Create /__vendor_overlay_sink/__vendor_overlay_placeholder
    sink_parts = sink_target.strip("/").split("/")
    cur = root
    for part in sink_parts:
        cur = cur.children.setdefault(part, FdtNode(name=part))
    cur.props = {
        "phandle": struct.pack(">I", sink_phandle),
        "#clock-cells": struct.pack(">I", 0),
        "#reset-cells": struct.pack(">I", 1),
        "#power-domain-cells": struct.pack(">I", 1),
        "#interconnect-cells": struct.pack(">I", 2),
        "#gpio-cells": struct.pack(">I", 2),
        "#pwm-cells": struct.pack(">I", 2),
        "gpio-controller": b"",
    }

    sym_node = root.children.setdefault("__symbols__", FdtNode(name="__symbols__"))
    orig_symbols = dict(sym_node.props)
    # Retain only explicitly preserved + overlay-referenced symbols and sink symbols
    # so the post-overlay FDT stays well within Qualcomm ABL's DTB buffer budget.
    sym_node.props.clear()
    for extra_sym in ("mdss_dsi", "cci2_default", "cci2_sleep"):
        if extra_sym in orig_symbols:
            sym_node.props[extra_sym] = orig_symbols[extra_sym]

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

    sink_encoded = sink_target.encode("utf-8") + b"\x00"
    overwritten = 0
    for sym in sink_symbols:
        if sym in orig_symbols and orig_symbols[sym] != sink_encoded:
            overwritten += 1
        sym_node.props[sym] = sink_encoded

    # Move __symbols__ and __vendor_overlay_sink to end of root children for cleanliness
    for tail_name in ("__symbols__", sink_parts[0]):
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


def load_arm64_kernel(kernel_path: Path) -> tuple[bytes, bytes, dict[str, Any]]:
    blob = kernel_path.read_bytes()
    if blob.startswith(b"\x1f\x8b\x08"):
        dec = zlib.decompressobj(31)
        raw = dec.decompress(blob) + dec.flush()
        if not dec.eof or dec.unused_data:
            raise ValueError(f"{kernel_path} is not a clean single-stream Image.gz")
        gz = blob
    else:
        raw = blob
        gz = gzip.compress(raw, compresslevel=9, mtime=0)

    if len(raw) < 64 or raw[56:60] != b"ARM\x64":
        raise ValueError(f"{kernel_path} does not contain a valid ARM64 Linux Image header")
    text_offset, image_size, flags = struct.unpack_from("<QQQ", raw, 8)
    info = {
        "uncompressed_bytes": len(raw),
        "gzip_bytes": len(gz),
        "text_offset": hex(text_offset),
        "image_size": image_size,
        "image_size_hex": hex(image_size),
        "image_size_mib": round(image_size / (1024 * 1024), 3),
        "flags": hex(flags),
        "uncompressed_sha256": hashlib.sha256(raw).hexdigest(),
    }
    return raw, gz, info


def scan_trailing_fdt_sizes(blob: bytes) -> list[int]:
    """Return contiguous FDT totals from the beginning of *blob*."""
    sizes: list[int] = []
    off = 0
    while off < len(blob):
        magic = struct.unpack_from(">I", blob, off)[0] if off + 8 <= len(blob) else 0
        if magic != FDT_MAGIC:
            raise ValueError(f"non-FDT byte at trailing payload offset {off}")
        total = struct.unpack_from(">I", blob, off + 4)[0]
        if total < 40 or off + total > len(blob):
            raise ValueError(f"invalid FDT total size {total} at offset {off}")
        sizes.append(total)
        off += total
    return sizes


def split_base_gzip_and_dtbs(payload: bytes) -> tuple[int, bytes, list[int]]:
    dec = zlib.decompressobj(31)
    dec.decompress(payload)
    dec.flush()
    if not dec.eof:
        raise ValueError("base boot kernel payload is not a complete gzip stream")
    consumed = len(payload) - len(dec.unused_data)
    trailing = payload[consumed:]
    sizes = scan_trailing_fdt_sizes(trailing) if trailing else []
    return consumed, trailing, sizes


def pack_v0_bootimg(
    kernel_payload: bytes,
    cmdline: str,
    page_size: int = 4096,
    kernel_addr: int = 0x80008000,
    ramdisk_addr: int = 0x80008000,
    second_addr: int = 0x80F00000,
    tags_addr: int = 0x80000100,
    os_version: int = 0,
    board_name: str = "",
    explicit_header_id: bytes | None = None,
) -> tuple[bytes, str]:
    cmd_bytes = cmdline.encode("ascii")
    if len(cmd_bytes) > 511:
        raise ValueError(f"primary cmdline length {len(cmd_bytes)} B exceeds 511 B limit")
    name_bytes = board_name.encode("ascii")[:15]

    sha1 = hashlib.sha1()
    sha1.update(kernel_payload)
    sha1.update(struct.pack("<I", len(kernel_payload)))
    sha1.update(b"")
    sha1.update(struct.pack("<I", 0))
    sha1.update(b"")
    sha1.update(struct.pack("<I", 0))
    digest = sha1.digest()
    if explicit_header_id is not None:
        if len(explicit_header_id) != 32:
            raise ValueError("explicit_header_id must be 32 bytes")
        header_id = explicit_header_id
    else:
        header_id = digest + b"\x00" * (32 - len(digest))

    header = bytearray(page_size)
    struct.pack_into(
        "<8s10I16s512s32s",
        header,
        0,
        ANDROID_MAGIC,
        len(kernel_payload),
        kernel_addr,
        0,
        ramdisk_addr,
        0,
        second_addr,
        tags_addr,
        page_size,
        0,
        os_version,
        name_bytes.ljust(16, b"\x00"),
        cmd_bytes.ljust(512, b"\x00"),
        header_id,
    )

    k_padded = align(len(kernel_payload), page_size)
    out = bytearray(header)
    out.extend(kernel_payload)
    out.extend(b"\x00" * (k_padded - len(kernel_payload)))
    return bytes(out), digest.hex()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="fv01", help="Board ID matching boards/<board>.yaml")
    ap.add_argument("--board-config", type=Path, help="Explicit path to board YAML")
    ap.add_argument("--kernel", type=Path, required=True, help="Path to ARM64 Image, UEFI FD w/ Linux header, or Image.gz")
    ap.add_argument("--dtb", type=Path, help="Path to canonical compiled .dtb (omit with --preserve-base-dtbs)")
    ap.add_argument("--cmdline", help="Kernel command line string")
    ap.add_argument("--cmdline-file", type=Path, help="File containing kernel command line")
    ap.add_argument("--base-boot", type=Path, help="Existing v0 boot.img to inherit cmdline/addresses/DTBs from")
    ap.add_argument(
        "--preserve-base-dtbs",
        action="store_true",
        help="Append the trailing vendor base DTBs from --base-boot instead of a single --dtb (used for Project Mu UEFI)",
    )
    ap.add_argument(
        "--preserve-header-id",
        action="store_true",
        help="Preserve the 32-byte header ID from --base-boot instead of recomputing mkbootimg SHA-1",
    )
    ap.add_argument("--abl-symbol-map", type=Path, help="JSON map for ABL vendor DTBO quarantine")
    ap.add_argument("--no-abl-quarantine", action="store_true", help="Embed unmodified DTB without ABL quarantine")
    ap.add_argument("--output", type=Path, required=True, help="Output boot.img path")
    ap.add_argument("--manifest", type=Path, help="Optional JSON build manifest output path")
    args = ap.parse_args()

    if args.preserve_base_dtbs and not args.base_boot:
        raise SystemExit("ERROR: --preserve-base-dtbs requires --base-boot")
    if not args.preserve_base_dtbs and not args.dtb:
        raise SystemExit("ERROR: must specify --dtb (or --base-boot with --preserve-base-dtbs)")

    cfg_path = args.board_config or (REPO_ROOT / "boards" / f"{args.board}.yaml")
    cfg = parse_simple_yaml(cfg_path)
    boot_cfg = cfg.get("boot", {})
    if boot_cfg.get("format") != "android_legacy_v0":
        raise SystemExit(f"board {args.board!r} uses boot format {boot_cfg.get('format')!r}, not android_legacy_v0")

    max_cmd_bytes = int(boot_cfg.get("max_primary_cmdline_bytes", 511))
    max_img_mib = float(boot_cfg.get("max_uncompressed_image_mib", 45.5))
    load_addr = int(boot_cfg.get("abl_kernel_load_addr", 0x83800000))
    xpu_ceil = int(boot_cfg.get("abl_xpu_ceiling_addr", 0x86200000))

    page_size = int(boot_cfg.get("page_size", 4096))
    kernel_addr = int(boot_cfg.get("kernel_addr", 0x80008000))
    ramdisk_addr = int(boot_cfg.get("ramdisk_addr", 0x80008000))
    second_addr = 0x80F00000
    tags_addr = int(boot_cfg.get("tags_addr", 0x80000100))
    os_version = 0
    cmdline: str | None = args.cmdline
    base_header_id: bytes | None = None
    base_trailing_dtbs: bytes = b""
    base_dtb_sizes: list[int] = []

    if args.base_boot:
        bdata = args.base_boot.read_bytes()
        if not bdata.startswith(ANDROID_MAGIC):
            raise SystemExit(f"{args.base_boot} is not an ANDROID! boot image")
        base_ksize, kernel_addr, _, ramdisk_addr, _, second_addr, tags_addr, page_size, hv, os_version = struct.unpack_from(
            "<10I", bdata, 8
        )
        if hv != 0:
            raise SystemExit(f"expected legacy header v0 in {args.base_boot}, got v{hv}")
        if cmdline is None and not args.cmdline_file:
            cmdline = bdata[64:576].split(b"\x00", 1)[0].decode("ascii")
        if args.preserve_header_id:
            base_header_id = bdata[576:608]
        if args.preserve_base_dtbs:
            old_payload = bdata[page_size : page_size + base_ksize]
            _, base_trailing_dtbs, base_dtb_sizes = split_base_gzip_and_dtbs(old_payload)

    if args.cmdline_file:
        cmdline = args.cmdline_file.read_text(encoding="utf-8").strip()
    if cmdline is None and boot_cfg.get("default_cmdline"):
        cmdline = str(boot_cfg["default_cmdline"])
    if not cmdline:
        raise SystemExit("must provide --cmdline, --cmdline-file, --base-boot, or boot.default_cmdline in YAML")

    cmdline_len = len(cmdline.encode("ascii"))
    if max_cmd_bytes > 0 and cmdline_len > max_cmd_bytes:
        raise SystemExit(
            f"ERROR: cmdline is {cmdline_len} B, exceeding ABL primary cmdline limit ({max_cmd_bytes} B)"
        )

    _raw_img, gz_img, kinfo = load_arm64_kernel(args.kernel)
    max_img_bytes = int(max_img_mib * 1024 * 1024)
    if max_img_bytes > 0 and kinfo["image_size"] > max_img_bytes:
        raise SystemExit(
            f"ERROR: ARM64 image_size {kinfo['image_size_mib']} MiB exceeds limit {max_img_mib} MiB"
        )

    quarantine_stats: dict[str, int] | None = None
    raw_dtb: bytes = b""
    if args.preserve_base_dtbs:
        embedded_dtb = base_trailing_dtbs
    else:
        assert args.dtb is not None
        raw_dtb = args.dtb.read_bytes()
        map_path = args.abl_symbol_map
        if map_path is None and not args.no_abl_quarantine:
            default_map = REPO_ROOT / "firmware" / "manifests" / f"{args.board}-abl-dtbo-symbol-map.json"
            if default_map.exists():
                map_path = default_map

        if map_path and not args.no_abl_quarantine:
            embedded_dtb, quarantine_stats = apply_abl_dtbo_quarantine(raw_dtb, map_path)
        else:
            embedded_dtb = raw_dtb

    payload = gz_img + embedded_dtb
    boot_bytes, sha1_id = pack_v0_bootimg(
        payload,
        cmdline=cmdline,
        page_size=page_size,
        kernel_addr=kernel_addr,
        ramdisk_addr=ramdisk_addr,
        second_addr=second_addr,
        tags_addr=tags_addr,
        os_version=os_version,
        explicit_header_id=base_header_id,
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(boot_bytes)

    xpu_span = xpu_ceil - load_addr
    manifest: dict[str, Any] = {
        "board": args.board,
        "output": str(args.output),
        "output_bytes": len(boot_bytes),
        "output_sha256": hashlib.sha256(boot_bytes).hexdigest(),
        "mkbootimg_sha1_id": sha1_id,
        "header_id_hex": (base_header_id.hex() if base_header_id else sha1_id),
        "page_size": page_size,
        "cmdline": cmdline,
        "cmdline_bytes": cmdline_len,
        "cmdline_headroom_bytes": max_cmd_bytes - cmdline_len,
        "kernel": kinfo,
        "abl_xpu_window_mib": round(xpu_span / (1024 * 1024), 3),
        "abl_xpu_headroom_mib": round((xpu_span - kinfo["image_size"]) / (1024 * 1024), 3),
        "canonical_dtb": str(args.dtb) if args.dtb else None,
        "canonical_dtb_bytes": len(raw_dtb) if args.dtb else None,
        "canonical_dtb_sha256": hashlib.sha256(raw_dtb).hexdigest() if args.dtb else None,
        "preserved_base_dtb_count": len(base_dtb_sizes) if args.preserve_base_dtbs else 0,
        "preserved_base_dtb_bytes": len(base_trailing_dtbs) if args.preserve_base_dtbs else 0,
        "abl_quarantine": quarantine_stats,
    }
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

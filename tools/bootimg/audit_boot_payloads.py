#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Inspect Android boot.img (v0..v4), vendor_boot.img, ARM64 Image, and embedded FDT blobs."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import zlib
from pathlib import Path
from typing import Any

from pack_legacy_boot import FdtNode, parse_fdt_blob

MAGIC = b"\xd0\x0d\xfe\xed"


def decode_str_list(raw: bytes | None) -> list[str] | None:
    if not raw:
        return None
    return [s.decode("utf-8", errors="replace") for s in raw.rstrip(b"\x00").split(b"\x00") if s]


def count_nodes(node: FdtNode) -> int:
    return 1 + sum(count_nodes(c) for c in node.children.values())


def scan_fdt(data: bytes) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    offset = 0
    while (offset := data.find(MAGIC, offset)) >= 0:
        if offset + 40 <= len(data):
            total = struct.unpack_from(">I", data, offset + 4)[0]
            if 40 <= total <= len(data) - offset:
                blob = data[offset : offset + total]
                try:
                    _, _, root = parse_fdt_blob(blob)
                    result.append(
                        {
                            "offset": offset,
                            "size": total,
                            "sha256": hashlib.sha256(blob).hexdigest(),
                            "model": decode_str_list(root.props.get("model")),
                            "compatible": decode_str_list(root.props.get("compatible")),
                            "nodes": count_nodes(root),
                        }
                    )
                    offset += total
                    continue
                except (ValueError, IndexError, struct.error):
                    pass
        offset += 4
    return result


def audit_image(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    row: dict[str, Any] = {
        "file": str(path),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if data.startswith(b"ANDROID!"):
        version = struct.unpack_from("<I", data, 40)[0]
        row["header_version"] = version
        if version < 3:
            size, address, ramdisk, raddr, second, saddr, tags, page = struct.unpack_from("<8I", data, 8)
            row.update(
                kernel_size=size,
                page_size=page,
                ramdisk_size=ramdisk,
                second_size=second,
                kernel_addr=hex(address),
                ramdisk_addr=hex(raddr),
                second_addr=hex(saddr),
                tags_addr=hex(tags),
                header_id=data[576:608].hex(),
                cmdline=(data[64:576].split(b"\x00", 1)[0] + data[608:1632].split(b"\x00", 1)[0]).decode(
                    "utf-8", errors="replace"
                ),
            )
            if version == 2 and len(data) >= 1660:
                dtb_size, dtb_addr = struct.unpack_from("<IQ", data, 1648)
                row["v2_dtb_size"] = dtb_size
                row["v2_dtb_addr"] = hex(dtb_addr)
            payload = data[page : page + size]
            row["outer_fdt"] = scan_fdt(data[page + size :])
        else:
            size, ramdisk, _osver, hsize = struct.unpack_from("<4I", data, 8)
            row.update(kernel_size=size, page_size=4096, ramdisk_size=ramdisk, header_size=hsize)
            payload = data[4096 : 4096 + size]
    elif data.startswith(b"VNDRBOOT"):
        version, page, _kaddr, _raddr, rsize = struct.unpack_from("<5I", data, 8)
        hsize, dtbsize, dtbaddr = struct.unpack_from("<IIQ", data, 2096)
        offset = ((hsize + page - 1) // page + (rsize + page - 1) // page) * page
        row.update(
            header_version=version,
            page_size=page,
            ramdisk_size=rsize,
            dtb_size=dtbsize,
            dtb_addr=hex(dtbaddr),
            dtb_offset=offset,
            dtbs=scan_fdt(data[offset : offset + dtbsize]),
        )
        return row
    else:
        payload = data

    row["payload_fdt"] = scan_fdt(payload)
    if payload.startswith(b"\x1f\x8b\x08"):
        decoder = zlib.decompressobj(31)
        raw = decoder.decompress(payload) + decoder.flush()
        row.update(
            gzip_eof=decoder.eof,
            gzip_consumed=len(payload) - len(decoder.unused_data),
            gzip_unused=len(decoder.unused_data),
            uncompressed_size=len(raw),
            uncompressed_sha256=hashlib.sha256(raw).hexdigest(),
            uncompressed_fdt=scan_fdt(raw),
            trailing_fdt=scan_fdt(decoder.unused_data),
        )
    else:
        raw = payload

    if len(raw) >= 64 and raw[56:60] == b"ARM\x64":
        text, image_size, flags = struct.unpack_from("<QQQ", raw, 8)
        row["arm64_header"] = {
            "text_offset": hex(text),
            "image_size": image_size,
            "image_size_mib": round(image_size / (1024 * 1024), 3),
            "flags": hex(flags),
        }
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("images", nargs="+", type=Path, help="Boot image(s), vendor_boot.img, Image, or .dtb files")
    ap.add_argument("--output", type=Path, help="Optional JSON output report path")
    args = ap.parse_args()

    results = [audit_image(p) for p in args.images]
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Extract Firehose programmers from Qualcomm ROM archives and verify rawprogram XML vs GPT backups."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import struct
from typing import Any
import xml.etree.ElementTree as ET
import zipfile
import zlib

REPO_ROOT = Path(__file__).resolve().parents[2]
PROGRAMMER_PATTERNS = re.compile(r"^(?:prog_firehose_.*\.(?:elf|melf)|xbl_s_devprg_.*\.(?:elf|melf))$", re.I)
KEY_LABELS = {"boot_a", "boot_b", "dtbo_a", "dtbo_b", "vbmeta_a", "vbmeta_b", "uefi_a", "uefi_b", "abl_a", "abl_b"}


def parse_gpt_head(gpt_bytes: bytes, sector_size: int = 4096) -> dict[str, dict[str, int]]:
    if gpt_bytes[sector_size : sector_size + 8] != b"EFI PART":
        raise ValueError(f"no EFI PART signature at sector_size={sector_size}")
    header_size, header_crc = struct.unpack_from("<II", gpt_bytes, sector_size + 12)
    header = bytearray(gpt_bytes[sector_size : sector_size + header_size])
    header[16:20] = b"\x00" * 4
    if (zlib.crc32(header) & 0xFFFFFFFF) != header_crc:
        raise ValueError("GPT header CRC32 mismatch")
    table_lba, count, entry_size, table_crc = struct.unpack_from("<QIII", gpt_bytes, sector_size + 72)
    table = gpt_bytes[table_lba * sector_size : table_lba * sector_size + count * entry_size]
    if len(table) != count * entry_size or (zlib.crc32(table) & 0xFFFFFFFF) != table_crc:
        raise ValueError("GPT partition array CRC32 mismatch")
    parts: dict[str, dict[str, int]] = {}
    for offset in range(0, len(table), entry_size):
        entry = table[offset : offset + entry_size]
        if entry[:16] == b"\x00" * 16:
            continue
        start, end = struct.unpack_from("<QQ", entry, 32)
        label = entry[56:128].decode("utf-16-le").split("\x00", 1)[0]
        parts[label] = {"start_sector": start, "num_partition_sectors": end - start + 1}
    return parts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="fv01", help="Board ID (fv01 or fv04)")
    ap.add_argument("--rom-zip", nargs="*", type=Path, help="Explicit Qualcomm ROM .zip archive(s) to scan")
    ap.add_argument(
        "--backup-dir",
        type=Path,
        help="Optional backup directory containing verified-manifest.json / backup-manifest.json for GPT cross-check",
    )
    ap.add_argument("--out-dir", type=Path, help="Output directory for extracted programmers")
    ap.add_argument("--report", type=Path, help="Optional JSON report path")
    args = ap.parse_args()

    rom_zips = args.rom_zip or sorted((REPO_ROOT / "resources" / args.board / "roms").rglob("*.zip"))
    if not rom_zips:
        raise SystemExit(f"no ROM .zip archives found for board {args.board!r}")

    prog_root = args.out_dir or (REPO_ROOT / "resources" / args.board / "recovery" / "programmers")
    gpt_by_lun: dict[int, dict[str, dict[str, int]]] = {}
    if args.backup_dir and args.backup_dir.is_dir():
        for lun, dev in enumerate(("sda", "sdb", "sdc", "sdd", "sde", "sdf", "sdg", "sdh")):
            cand = args.backup_dir / f"{dev}-gpt-head.bin"
            if cand.is_file():
                gpt_by_lun[lun] = parse_gpt_head(cand.read_bytes())

    packages_report: list[dict[str, Any]] = []
    for pkg in rom_zips:
        with zipfile.ZipFile(pkg) as zf:
            members = [n for n in zf.namelist() if PROGRAMMER_PATTERNS.match(PurePosixPath(n).name)]
            extracted: list[dict[str, Any]] = []
            for m in members:
                data = zf.read(m)
                if data[:4] != b"\x7fELF":
                    continue
                fname = PurePosixPath(m).name
                target = prog_root / pkg.stem / fname
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
                    raise RuntimeError(f"write verification failed for {target}")
                extracted.append(
                    {
                        "member": m,
                        "saved_to": str(target),
                        "bytes": len(data),
                        "sha256": sha,
                        "elf_machine": struct.unpack_from("<H", data, 18)[0],
                    }
                )

            partitions: list[dict[str, Any]] = []
            for n in zf.namelist():
                if not re.fullmatch(r"rawprogram(?:_unsparse)?\d+\.xml", PurePosixPath(n).name):
                    continue
                xml_bytes = zf.read(n)
                for node in ET.fromstring(xml_bytes).iter("program"):
                    attrs = dict(node.attrib)
                    label = attrs.get("label", "")
                    if label not in KEY_LABELS:
                        continue
                    lun = int(attrs.get("physical_partition_number", -1))
                    item: dict[str, Any] = {"xml": n, "label": label, "lun": lun, "attributes": attrs}
                    if lun in gpt_by_lun and label in gpt_by_lun[lun]:
                        geom = gpt_by_lun[lun][label]
                        item["gpt_match"] = (
                            geom["start_sector"] == int(attrs["start_sector"])
                            and geom["num_partition_sectors"] == int(attrs["num_partition_sectors"])
                        )
                    partitions.append(item)

            packages_report.append(
                {
                    "package": str(pkg),
                    "programmers": extracted,
                    "recovery_partitions": partitions,
                }
            )

    summary = {
        "board": args.board,
        "device_access": "none",
        "packages": packages_report,
    }
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

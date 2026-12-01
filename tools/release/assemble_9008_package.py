#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Assemble and offline-verify a calibration-safe 6-LUN Qualcomm 9008 Firehose flash package
for FV01 (QCS6490) or FV04 (QCS8550) from pure-text manifests (`firmware/manifests/9008/<board>/`),
a sanitized Ubuntu ext4 rootfs image, and local bootloader / firmware payloads.

Capabilities:
  1. Synthesize canonical UEFI `gpt_main0..5.bin`, `gpt_backup0..5.bin`, and `gpt_both0..5.bin`
     directly from `firmware/manifests/9008/<board>/gpt-layout.json` (zero tracked binary GPT blobs).
  2. Read ext4 block-allocation bitmaps (supporting 64-bit descriptors, FLEX_BG, and UNINIT block groups)
     in pure Python, export allocated 4 KiB block runs into `<= --max-chunk-mib` `system_1..N.ext4`
     files, and populate `rawprogram_unsparse0.xml` while keeping all single-board calibration/identity
     partitions (`persist`, `factory`, `cdt`, `ddr`, `modemst1/2`, `fsg`, `secdata`, ...) empty (`filename=""`).
  3. Stage Firehose programmer, OpenFW bootloaders, kernel boot image (FV04), and underlying SoC boot/modem
     binaries from `release/<board>/` and `--firmware-source` directories, copy `flash_9008.py`, generate
     LF `SHA256SUMS.txt`, and run an offline Firehose `<patch>` + GPT CRC32 + partition-boundary audit
     (also available standalone via `--verify-only <pkg_dir>`).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import sys
from typing import Any, BinaryIO
import uuid
import xml.etree.ElementTree as ET
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]

SECTOR_SIZE = 4096
EXT4_SUPER_MAGIC = 0xEF53
EXT4_FEATURE_INCOMPAT_META_BG = 0x0010
EXT4_FEATURE_INCOMPAT_64BIT = 0x0080
EXT4_BG_BLOCK_UNINIT = 0x0002

# Map package payload filenames -> candidate relative paths inside `release/<board>/`
RELEASE_ARTIFACT_CANDIDATES: dict[str, dict[str, tuple[str, ...]]] = {
    "fv01": {
        "bl2.mbn": ("bootloader/bl2.mbn",),
        "fip.elf": ("bootloader/fip.elf",),
    },
    "fv04": {
        "u-boot-fv04-uefi.mbn": ("bootloader/u-boot-fv04-uefi.mbn",),
        "boot.img": ("kernel/boot-fv04-7.3.1-ufs.img", "kernel/boot.img"),
    },
}


@dataclass(frozen=True)
class BlockRun:
    start_block: int
    num_blocks: int


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_gpt_blobs(lun_spec: dict[str, Any]) -> tuple[bytes, bytes, bytes]:
    """Synthesize (`gpt_main`, `gpt_backup`, `gpt_both`) from a `gpt-layout.json` LUN specification."""
    mbr = bytearray(SECTOR_SIZE)
    mbr[448] = 0x01
    mbr[450] = 0xEE
    mbr[451:454] = b"\xff\xff\xff"
    mbr[454:458] = (1).to_bytes(4, "little")
    mbr[458:462] = b"\xff\xff\xff\xff"
    mbr[510:512] = b"\x55\xaa"

    num_e = int(lun_spec["num_entries"])
    if num_e * 128 > 4 * SECTOR_SIZE:
        raise ValueError(f"LUN {lun_spec['lun']} num_entries={num_e} exceeds 4-sector (16 KiB) GPT array")

    pe_bytes = bytearray(4 * SECTOR_SIZE)
    for part in lun_spec["partitions"]:
        slot = int(part["index"]) - 1
        if not (0 <= slot < num_e):
            raise ValueError(f"Partition index {part['index']} out of range 1..{num_e}")
        tg = uuid.UUID(part["type_guid"]).bytes_le
        ug = uuid.UUID(part["unique_guid"]).bytes_le
        flba = int(part["first_lba"])
        llba = int(part["last_lba"])
        attrs = int(part["attrs_hex"], 16)
        name_u16 = str(part["name"]).encode("utf-16le")
        if len(name_u16) > 72:
            raise ValueError(f"Partition name too long for GPT UTF-16LE slot: {part['name']!r}")
        ent = struct.pack("<16s16sQQQ", tg, ug, flba, llba, attrs) + name_u16.ljust(72, b"\x00")
        pe_bytes[slot * 128 : (slot + 1) * 128] = ent

    pe_active = bytes(pe_bytes[: num_e * 128])
    pe_crc = zlib.crc32(pe_active) & 0xFFFFFFFF
    rev = int(lun_spec["revision_hex"], 16)
    total_sec = int(lun_spec["total_sectors"])
    bak_lba = total_sec - 1
    first_u = int(lun_spec["first_usable_lba"])
    last_u = int(lun_spec["last_usable_lba"])
    dguid = uuid.UUID(lun_spec["disk_guid"]).bytes_le

    def pack_hdr(my_lba: int, alt_lba: int, array_lba: int) -> bytes:
        h0 = struct.pack(
            "<8sIIIIQQQQ16sQIII",
            b"EFI PART",
            rev,
            92,
            0,
            0,
            my_lba,
            alt_lba,
            first_u,
            last_u,
            dguid,
            array_lba,
            num_e,
            128,
            pe_crc,
        )
        hcrc = zlib.crc32(h0) & 0xFFFFFFFF
        h1 = struct.pack(
            "<8sIIIIQQQQ16sQIII",
            b"EFI PART",
            rev,
            92,
            hcrc,
            0,
            my_lba,
            alt_lba,
            first_u,
            last_u,
            dguid,
            array_lba,
            num_e,
            128,
            pe_crc,
        )
        return h1.ljust(SECTOR_SIZE, b"\x00")

    pri_hdr = pack_hdr(1, bak_lba, 2)
    bak_hdr = pack_hdr(bak_lba, 1, total_sec - 5)
    gpt_main = bytes(mbr) + pri_hdr + bytes(pe_bytes)
    gpt_backup = bytes(pe_bytes) + bak_hdr
    gpt_both = gpt_main + gpt_backup
    return gpt_main, gpt_backup, gpt_both


def _has_ext4_super(group: int, ro_compat: int, sb_backup_bgs: tuple[int, int]) -> bool:
    if group == 0:
        return True
    # EXT4_FEATURE_RO_COMPAT_SPARSE_SUPER2 = 0x0200
    if ro_compat & 0x0200:
        return group in sb_backup_bgs and group != 0
    # EXT4_FEATURE_RO_COMPAT_SPARSE_SUPER = 0x0001
    if not (ro_compat & 0x0001):
        return True
    if group == 1:
        return True
    for p in (3, 5, 7):
        n = group
        while n % p == 0:
            n //= p
        if n == 1:
            return True
    return False


def extract_ext4_allocated_runs(fh: BinaryIO, max_chunk_blocks: int) -> tuple[list[BlockRun], dict[str, int]]:
    """Parse an unsparse 4 KiB-block ext4 image and return chunked allocated `BlockRun`s."""
    fh.seek(1024)
    sb = fh.read(1024)
    if len(sb) < 1024:
        raise ValueError("Input rootfs image is smaller than 2 KiB")

    magic = struct.unpack_from("<H", sb, 0x38)[0]
    if magic != EXT4_SUPER_MAGIC:
        raise ValueError(
            f"Input rootfs image does not have a raw ext4 superblock (magic=0x{magic:04x}); "
            "if it is Android sparse, convert with simg2img first."
        )

    log_block_size = struct.unpack_from("<I", sb, 0x18)[0]
    block_size = 1024 << log_block_size
    if block_size != SECTOR_SIZE:
        raise ValueError(f"Expected 4096-byte ext4 block size to match UFS 4K sectors, got {block_size}")

    incompat = struct.unpack_from("<I", sb, 0x60)[0]
    ro_compat = struct.unpack_from("<I", sb, 0x64)[0]
    is_64bit = bool(incompat & EXT4_FEATURE_INCOMPAT_64BIT)
    desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if is_64bit else 32
    if desc_size < 32:
        desc_size = 32

    blocks_lo = struct.unpack_from("<I", sb, 0x04)[0]
    blocks_hi = struct.unpack_from("<I", sb, 0x150)[0] if is_64bit else 0
    total_blocks = (blocks_hi << 32) | blocks_lo

    free_lo = struct.unpack_from("<I", sb, 0x0C)[0]
    free_hi = struct.unpack_from("<I", sb, 0x158)[0] if is_64bit else 0
    sb_free_blocks = (free_hi << 32) | free_lo

    first_data_block = struct.unpack_from("<I", sb, 0x14)[0]
    blocks_per_group = struct.unpack_from("<I", sb, 0x20)[0]
    first_meta_bg = struct.unpack_from("<I", sb, 0xFC)[0]
    bgs_bup = struct.unpack_from("<II", sb, 0x25C)

    ngroups = (total_blocks - first_data_block + blocks_per_group - 1) // blocks_per_group
    descs_per_block = block_size // desc_size

    def read_group_desc(g: int) -> bytes:
        gdp_block_idx = g // descs_per_block
        in_blk_off = (g % descs_per_block) * desc_size
        if (incompat & EXT4_FEATURE_INCOMPAT_META_BG) and gdp_block_idx >= first_meta_bg:
            meta_first_group = gdp_block_idx * descs_per_block
            grp_blk = first_data_block + meta_first_group * blocks_per_group
            if _has_ext4_super(meta_first_group, ro_compat, bgs_bup):
                grp_blk += 1
            fh.seek(grp_blk * block_size + in_blk_off)
        else:
            fh.seek((first_data_block + 1 + gdp_block_idx) * block_size + in_blk_off)
        raw = fh.read(desc_size)
        if len(raw) != desc_size:
            raise ValueError(f"Truncated ext4 group descriptor for group {g}")
        return raw

    raw_runs: list[tuple[int, int]] = []
    counted_allocated = 0

    for g in range(ngroups):
        grp_start = first_data_block + g * blocks_per_group
        grp_blocks = min(blocks_per_group, total_blocks - grp_start)
        gd = read_group_desc(g)

        bmap_lo = struct.unpack_from("<I", gd, 0x00)[0]
        bmap_hi = struct.unpack_from("<I", gd, 0x20)[0] if desc_size >= 64 else 0
        bmap_block = (bmap_hi << 32) | bmap_lo

        g_free_lo = struct.unpack_from("<H", gd, 0x0C)[0]
        g_free_hi = struct.unpack_from("<H", gd, 0x2C)[0] if desc_size >= 64 else 0
        g_free = (g_free_hi << 16) | g_free_lo
        bg_flags = struct.unpack_from("<H", gd, 0x12)[0]

        if bg_flags & EXT4_BG_BLOCK_UNINIT:
            used_in_grp = grp_blocks - g_free
            if used_in_grp < 0 or used_in_grp > grp_blocks:
                raise ValueError(f"Invalid free block count {g_free} in UNINIT group {g} (grp_blocks={grp_blocks})")
            if used_in_grp > 0:
                counted_allocated += used_in_grp
                if raw_runs and raw_runs[-1][0] + raw_runs[-1][1] == grp_start:
                    raw_runs[-1] = (raw_runs[-1][0], raw_runs[-1][1] + used_in_grp)
                else:
                    raw_runs.append((grp_start, used_in_grp))
            continue

        if g_free == grp_blocks:
            continue

        fh.seek(bmap_block * block_size)
        bmap = fh.read(block_size)
        if len(bmap) != block_size:
            raise ValueError(f"Truncated block bitmap at block {bmap_block} for group {g}")

        full_bytes = grp_blocks // 8
        rem_bits = grp_blocks % 8
        idx = 0
        grp_counted = 0

        # Fast scan across 0x00 and 0xFF byte runs inside the 4 KiB bitmap
        b_idx = 0
        while b_idx < full_bytes:
            byte_val = bmap[b_idx]
            if byte_val == 0x00:
                b_idx += 1
                continue
            if byte_val == 0xFF:
                run_start = grp_start + b_idx * 8
                b_end = b_idx + 1
                while b_end < full_bytes and bmap[b_end] == 0xFF:
                    b_end += 1
                run_len = (b_end - b_idx) * 8
                grp_counted += run_len
                if raw_runs and raw_runs[-1][0] + raw_runs[-1][1] == run_start:
                    raw_runs[-1] = (raw_runs[-1][0], raw_runs[-1][1] + run_len)
                else:
                    raw_runs.append((run_start, run_len))
                b_idx = b_end
                continue

            for bit in range(8):
                if byte_val & (1 << bit):
                    abs_blk = grp_start + b_idx * 8 + bit
                    grp_counted += 1
                    if raw_runs and raw_runs[-1][0] + raw_runs[-1][1] == abs_blk:
                        raw_runs[-1] = (raw_runs[-1][0], raw_runs[-1][1] + 1)
                    else:
                        raw_runs.append((abs_blk, 1))
            b_idx += 1

        if rem_bits:
            byte_val = bmap[full_bytes]
            for bit in range(rem_bits):
                if byte_val & (1 << bit):
                    abs_blk = grp_start + full_bytes * 8 + bit
                    grp_counted += 1
                    if raw_runs and raw_runs[-1][0] + raw_runs[-1][1] == abs_blk:
                        raw_runs[-1] = (raw_runs[-1][0], raw_runs[-1][1] + 1)
                    else:
                        raw_runs.append((abs_blk, 1))

        expected_grp_used = grp_blocks - g_free
        if grp_counted != expected_grp_used:
            raise ValueError(
                f"Ext4 group {g} bitmap popcount ({grp_counted}) != descriptor used count ({expected_grp_used}); "
                "run `e2fsck -fy` on the rootfs image before packaging."
            )
        counted_allocated += grp_counted

    expected_total_used = total_blocks - sb_free_blocks
    if counted_allocated != expected_total_used:
        raise ValueError(
            f"Ext4 allocated block sum ({counted_allocated}) != superblock used blocks ({expected_total_used}); "
            "ensure the rootfs image is cleanly unmounted and passes `e2fsck -fn`."
        )

    chunked: list[BlockRun] = []
    for start_blk, length in raw_runs:
        pos = start_blk
        rem = length
        while rem > 0:
            take = min(rem, max_chunk_blocks)
            chunked.append(BlockRun(start_block=pos, num_blocks=take))
            pos += take
            rem -= take

    return chunked, {
        "total_blocks": total_blocks,
        "allocated_blocks": counted_allocated,
        "contiguous_runs": len(raw_runs),
        "chunks": len(chunked),
    }


def _eval_firehose_num(expr: str, num_disk_sectors: int) -> int:
    s = expr.strip()
    if s.endswith("."):
        s = s[:-1]
    s = s.replace("NUM_DISK_SECTORS", str(num_disk_sectors))
    m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", s)
    if m:
        return int(m.group(1)) - int(m.group(2))
    return int(s, 0)


def simulate_gpt_patches_and_verify(pkg_dir: Path, layout: dict[str, Any], extra_sectors: int = 0) -> None:
    """Simulate Firehose Primary/Backup GPT placement + `patch0..5.xml` and verify UEFI GPT CRC32s."""
    for lun_spec in layout["luns"]:
        lun = int(lun_spec["lun"])
        total_sectors = int(lun_spec["total_sectors"]) + extra_sectors
        gm_bytes = (pkg_dir / f"gpt_main{lun}.bin").read_bytes()
        gb_bytes = (pkg_dir / f"gpt_backup{lun}.bin").read_bytes()
        if len(gm_bytes) != 6 * SECTOR_SIZE or len(gb_bytes) != 5 * SECTOR_SIZE:
            raise ValueError(f"Unexpected GPT binary size on LUN {lun}")

        # Sparse sector map representing on-disk sectors touched by GPT + patch<lun>.xml
        disk_sectors: dict[int, bytearray] = {}
        for i in range(6):
            disk_sectors[i] = bytearray(gm_bytes[i * SECTOR_SIZE : (i + 1) * SECTOR_SIZE])
        for i in range(5):
            disk_sectors[total_sectors - 5 + i] = bytearray(gb_bytes[i * SECTOR_SIZE : (i + 1) * SECTOR_SIZE])

        patches_root = ET.parse(pkg_dir / f"patch{lun}.xml").getroot()
        for p_el in patches_root.findall("patch"):
            if p_el.attrib.get("filename") != "DISK":
                continue
            target_sec = _eval_firehose_num(p_el.attrib["start_sector"], total_sectors)
            byte_off = int(p_el.attrib["byte_offset"])
            sz = int(p_el.attrib["size_in_bytes"])
            val_expr = p_el.attrib["value"].strip()

            m_crc = re.fullmatch(r"CRC32\(([^,]+),(\d+)\)", val_expr)
            if m_crc:
                crc_start_sec = _eval_firehose_num(m_crc.group(1), total_sectors)
                crc_len = int(m_crc.group(2))
                buf = bytearray()
                sec_cursor = crc_start_sec
                while len(buf) < crc_len:
                    buf.extend(disk_sectors[sec_cursor])
                    sec_cursor += 1
                num_val = zlib.crc32(bytes(buf[:crc_len])) & 0xFFFFFFFF
            else:
                num_val = _eval_firehose_num(val_expr, total_sectors)

            disk_sectors[target_sec][byte_off : byte_off + sz] = num_val.to_bytes(sz, "little")

        num_e = int(lun_spec["num_entries"])
        pri_hdr = bytes(disk_sectors[1][:92])
        bak_hdr = bytes(disk_sectors[total_sectors - 1][:92])
        pri_pe = b"".join(bytes(disk_sectors[2 + i]) for i in range(4))[: num_e * 128]
        bak_pe = b"".join(bytes(disk_sectors[total_sectors - 5 + i]) for i in range(4))[: num_e * 128]
        if pri_pe != bak_pe:
            raise ValueError(f"LUN {lun} primary vs backup partition array mismatch after patch{lun}.xml")

        exp_pe_crc = zlib.crc32(pri_pe) & 0xFFFFFFFF
        for tag, hdr_bytes, exp_my, exp_alt, exp_pe_lba in (
            ("primary", pri_hdr, 1, total_sectors - 1, 2),
            ("backup", bak_hdr, total_sectors - 1, 1, total_sectors - 5),
        ):
            magic, _rev, hsize, hcrc, _res, my_lba, alt_lba, _fu, lu, _dg, pe_lba, hdr_ne, sz_e, pe_crc = struct.unpack(
                "<8sIIIIQQQQ16sQIII", hdr_bytes
            )
            zeroed = bytearray(hdr_bytes)
            zeroed[16:20] = b"\x00\x00\x00\x00"
            calc_hcrc = zlib.crc32(bytes(zeroed)) & 0xFFFFFFFF
            if magic != b"EFI PART" or hsize != 92 or sz_e != 128 or hdr_ne != num_e:
                raise ValueError(f"LUN {lun} {tag} GPT header malformed")
            if hcrc != calc_hcrc:
                raise ValueError(f"LUN {lun} {tag} GPT HeaderCRC32 mismatch (0x{hcrc:08x} != 0x{calc_hcrc:08x})")
            if pe_crc != exp_pe_crc:
                raise ValueError(f"LUN {lun} {tag} GPT PartitionArrayCRC32 mismatch (0x{pe_crc:08x} != 0x{exp_pe_crc:08x})")
            if (my_lba, alt_lba, pe_lba, lu) != (exp_my, exp_alt, exp_pe_lba, total_sectors - 6):
                raise ValueError(
                    f"LUN {lun} {tag} LBA pointers mismatch after patch{lun}.xml: "
                    f"got {(my_lba, alt_lba, pe_lba, lu)}"
                )


def verify_package(pkg_dir: Path, board: str) -> dict[str, Any]:
    """Perform full offline safety, boundary, and GPT/patch simulation audit on a 9008 package directory."""
    manifest_dir = REPO_ROOT / "firmware" / "manifests" / "9008" / board
    layout = json.loads((manifest_dir / "gpt-layout.json").read_text(encoding="utf-8"))
    programmer = str(layout["programmer"])
    protected_set = set(layout["protected_empty_partitions"])

    if not (pkg_dir / programmer).is_file():
        raise FileNotFoundError(f"Missing programmer {programmer} in {pkg_dir}")
    if not (pkg_dir / "provision_ufs31.xml").is_file():
        raise FileNotFoundError(f"Missing provision_ufs31.xml in {pkg_dir}")

    total_tasks = 0
    empty_protected_seen: set[str] = set()
    xml_list = ["rawprogram_unsparse0.xml", *(f"rawprogram{i}.xml" for i in range(1, 6))]

    for xml_name in xml_list:
        xml_path = pkg_dir / xml_name
        if not xml_path.is_file():
            raise FileNotFoundError(f"Missing {xml_name} in {pkg_dir}")
        root = ET.parse(xml_path).getroot()
        intervals: list[tuple[int, int, str]] = []
        for el in root.findall("program"):
            lbl = el.attrib.get("label", "")
            fn = el.attrib.get("filename", "").strip()
            s_str = el.attrib.get("start_sector", "")
            n_sec = int(el.attrib["num_partition_sectors"])

            if lbl in protected_set:
                if fn != "":
                    raise ValueError(
                        f"SAFETY VIOLATION: Protected calibration/identity partition {lbl!r} "
                        f"in {xml_name} has non-empty filename={fn!r}!"
                    )
                empty_protected_seen.add(lbl)

            if s_str.isdigit():
                s_sec = int(s_str)
                intervals.append((s_sec, s_sec + n_sec - 1, lbl))

            if fn:
                total_tasks += 1
                fpath = pkg_dir / fn
                if not fpath.is_file():
                    raise FileNotFoundError(f"{xml_name} references missing file {fpath}")
                fsize = fpath.stat().st_size
                cap = n_sec * SECTOR_SIZE
                if fsize > cap:
                    raise ValueError(f"{fn} ({fsize} B) exceeds {lbl} capacity ({cap} B) in {xml_name}")

        intervals.sort(key=lambda x: x[0])
        for idx in range(1, len(intervals)):
            prev_s, prev_e, prev_l = intervals[idx - 1]
            cur_s, cur_e, cur_l = intervals[idx]
            if cur_s <= prev_e:
                raise ValueError(
                    f"Overlapping sector ranges in {xml_name}: {prev_l} [{prev_s}..{prev_e}] vs {cur_l} [{cur_s}..{cur_e}]"
                )

    missing_prot = protected_set - empty_protected_seen
    if missing_prot:
        raise ValueError(f"Protected partition labels missing from rawprogram XMLs: {sorted(missing_prot)}")

    # Verify Firehose GPT patching both at nominal UFS LUN size and at +1024 grown sectors
    simulate_gpt_patches_and_verify(pkg_dir, layout, extra_sectors=0)
    simulate_gpt_patches_and_verify(pkg_dir, layout, extra_sectors=1024)

    return {
        "board": board,
        "pkg_dir": str(pkg_dir),
        "programmer": programmer,
        "protected_partitions_verified": len(empty_protected_seen),
        "program_tasks_verified": total_tasks,
        "gpt_patch_simulation": "PASS (6 LUNs nominal + grown +1024 sectors)",
    }


def resolve_payload_source(
    filename: str,
    board: str,
    release_dir: Path,
    firmware_sources: list[Path],
    explicit_overrides: dict[str, Path | None],
) -> Path:
    override = explicit_overrides.get(filename)
    if override:
        if not override.is_file():
            raise FileNotFoundError(f"Explicit override for {filename} does not exist: {override}")
        return override

    for rel_cand in RELEASE_ARTIFACT_CANDIDATES.get(board, {}).get(filename, ()):
        cand = release_dir / rel_cand
        if cand.is_file():
            return cand

    for src_dir in firmware_sources:
        direct = src_dir / filename
        if direct.is_file():
            return direct
        matches = [p for p in src_dir.rglob(filename) if p.is_file()]
        if matches:
            return matches[0]

    raise FileNotFoundError(
        f"Could not locate payload binary {filename!r} in release_dir={release_dir} or --firmware-source={firmware_sources}"
    )


def render_rawprogram0(template_path: Path, sys_part_start: int, sys_part_sectors: int, runs: list[BlockRun]) -> str:
    tpl_root = ET.parse(template_path).getroot()
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<data>",
        "  <!--NOTE: Generated by tools/release/assemble_9008_package.py; calibration partitions retain filename=\"\"-->",
        "  <!--NOTE: Sector size is 4096bytes-->",
    ]
    replaced = False
    for el in tpl_root.findall("program"):
        if el.attrib.get("label") == "system" and el.attrib.get("filename", "") == "":
            for idx, run in enumerate(runs, start=1):
                if run.start_block + run.num_blocks > sys_part_sectors:
                    raise ValueError(
                        f"Rootfs allocated block run [{run.start_block}..{run.start_block + run.num_blocks - 1}] "
                        f"exceeds LUN 0 system partition size ({sys_part_sectors} sectors)"
                    )
                abs_sector = sys_part_start + run.start_block
                size_kb = f"{run.num_blocks * 4.0:.1f}"
                start_hex = hex(abs_sector * SECTOR_SIZE)
                fn = f"system_{idx}.ext4"
                lines.append(
                    f'  <program SECTOR_SIZE_IN_BYTES="4096" file_sector_offset="0" filename="{fn}" label="system" '
                    f'num_partition_sectors="{run.num_blocks}" partofsingleimage="false" physical_partition_number="0" '
                    f'readbackverify="false" size_in_KB="{size_kb}" sparse="false" start_byte_hex="{start_hex}" '
                    f'start_sector="{abs_sector}"/>'
                )
            replaced = True
            continue
        attrs_str = " ".join(f'{k}="{el.attrib[k]}"' for k in sorted(el.attrib.keys()))
        lines.append(f"  <program {attrs_str}/>")

    if not replaced:
        raise ValueError(f"Did not find placeholder label='system' entry in {template_path}")
    lines.append("</data>\n")
    return "\n".join(lines)


def write_package_sha256sums(pkg_dir: Path) -> int:
    sums_path = pkg_dir / "SHA256SUMS.txt"
    lines: list[str] = []
    for p in sorted(pkg_dir.iterdir(), key=lambda x: x.name):
        if not p.is_file() or p.name == "SHA256SUMS.txt" or p.name.startswith("."):
            continue
        lines.append(f"{sha256_file(p)}  {p.name}")
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return len(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--board", required=True, choices=("fv01", "fv04"), help="Board ID matching firmware/manifests/9008/<board>/")
    ap.add_argument(
        "--verify-only",
        type=Path,
        metavar="PKG_DIR",
        help="Audit an existing 9008 package directory (calibration safety, boundaries, GPT/patch CRC32 simulation) and exit",
    )
    ap.add_argument("--rootfs-img", type=Path, help="Sanitized raw (unsparse) 4 KiB-block ext4 rootfs image to chunk into system_1..N.ext4")
    ap.add_argument("--out-dir", type=Path, help="Output directory for the assembled 9008 package")
    ap.add_argument(
        "--release-dir",
        type=Path,
        help="Board release directory (defaults to release/<board>/) for OpenFW bootloaders and kernel boot.img",
    )
    ap.add_argument(
        "--firmware-source",
        type=Path,
        nargs="*",
        default=[],
        help="One or more local vendor ROM / baseline directories providing programmer and SoC boot/modem binaries",
    )
    ap.add_argument("--programmer", type=Path, help="Explicit override path for Firehose programmer (.elf / .melf)")
    ap.add_argument("--boot-img", type=Path, help="Explicit override path for boot.img (FV04)")
    ap.add_argument("--max-chunk-mib", type=int, default=64, help="Maximum size per system_*.ext4 chunk in MiB (default: 64)")
    ap.add_argument("--no-flasher", action="store_true", help="Do not copy standalone flash_9008.py into the output package")
    args = ap.parse_args()

    if args.verify_only:
        res = verify_package(args.verify_only.resolve(), args.board)
        print(json.dumps(res, indent=2))
        return 0

    if not args.rootfs_img or not args.out_dir:
        sys.exit("ERROR: --rootfs-img and --out-dir are required unless running --verify-only <pkg_dir>.")
    if args.max_chunk_mib < 4:
        sys.exit("ERROR: --max-chunk-mib must be >= 4.")

    manifest_dir = REPO_ROOT / "firmware" / "manifests" / "9008" / args.board
    layout = json.loads((manifest_dir / "gpt-layout.json").read_text(encoding="utf-8"))
    programmer_name = str(layout["programmer"])
    sys_info = layout["system_partition"]
    sys_start = int(sys_info["start_sector"])
    sys_sectors = int(sys_info["num_partition_sectors"])
    release_dir = (args.release_dir or (REPO_ROOT / "release" / args.board)).resolve()
    fw_sources = [p.resolve() for p in args.firmware_source]
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Remove any stale system_*.ext4 chunks from a previous build in out_dir
    for old_chunk in out_dir.glob("system_*.ext4"):
        old_chunk.unlink()

    # 1. Synthesize GPT binaries for LUN 0..5
    for lun_spec in layout["luns"]:
        lun = int(lun_spec["lun"])
        gm, gb, gboth = build_gpt_blobs(lun_spec)
        (out_dir / f"gpt_main{lun}.bin").write_bytes(gm)
        (out_dir / f"gpt_backup{lun}.bin").write_bytes(gb)
        (out_dir / f"gpt_both{lun}.bin").write_bytes(gboth)

    # 2. Copy static pure-text XMLs (provision_ufs31.xml, rawprogram1..5.xml, patch0..5.xml)
    for xml_name in (
        "provision_ufs31.xml",
        *(f"rawprogram{i}.xml" for i in range(1, 6)),
        *(f"patch{i}.xml" for i in range(6)),
    ):
        shutil.copyfile(manifest_dir / xml_name, out_dir / xml_name)

    # 3. Collect & copy programmer + non-GPT payload binaries referenced by rawprogram1..5.xml
    needed_binaries: list[str] = [programmer_name]
    for i in range(1, 6):
        r = ET.parse(manifest_dir / f"rawprogram{i}.xml").getroot()
        for el in r.findall("program"):
            fn = el.attrib.get("filename", "").strip()
            if fn and not fn.startswith(("gpt_main", "gpt_backup", "gpt_both")) and fn not in needed_binaries:
                needed_binaries.append(fn)

    overrides: dict[str, Path | None] = {
        programmer_name: args.programmer.resolve() if args.programmer else None,
        "boot.img": args.boot_img.resolve() if args.boot_img else None,
    }
    for fn in needed_binaries:
        src = resolve_payload_source(fn, args.board, release_dir, fw_sources, overrides)
        dst = out_dir / fn
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)

    # 4. Chunk allocated blocks of --rootfs-img and render rawprogram_unsparse0.xml
    max_chunk_blocks = (args.max_chunk_mib * 1024 * 1024) // SECTOR_SIZE
    with args.rootfs_img.open("rb") as rfh:
        runs, ext4_stats = extract_ext4_allocated_runs(rfh, max_chunk_blocks=max_chunk_blocks)
        for idx, run in enumerate(runs, start=1):
            chunk_path = out_dir / f"system_{idx}.ext4"
            rfh.seek(run.start_block * SECTOR_SIZE)
            rem_bytes = run.num_blocks * SECTOR_SIZE
            with chunk_path.open("wb") as cfh:
                while rem_bytes > 0:
                    buf = rfh.read(min(rem_bytes, 4 * 1024 * 1024))
                    if not buf:
                        raise ValueError(f"Unexpected EOF reading {args.rootfs_img} at block {run.start_block}")
                    cfh.write(buf)
                    rem_bytes -= len(buf)

    rp0_xml = render_rawprogram0(manifest_dir / "rawprogram0-template.xml", sys_start, sys_sectors, runs)
    (out_dir / "rawprogram_unsparse0.xml").write_text(rp0_xml, encoding="utf-8", newline="\n")

    # 5. Optionally bundle standalone flash_9008.py
    if not args.no_flasher:
        shutil.copyfile(SCRIPT_DIR / "flash_9008.py", out_dir / "flash_9008.py")

    # 6. Run full offline audit + write SHA256SUMS.txt
    audit = verify_package(out_dir, args.board)
    hashed_files = write_package_sha256sums(out_dir)
    audit["ext4_stats"] = ext4_stats
    audit["sha256sums_entries"] = hashed_files
    print(json.dumps(audit, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

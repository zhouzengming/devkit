#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Assemble and offline-verify a calibration-safe 6-LUN Qualcomm 9008 Firehose flash package
for FV01 (QCS6490) or FV04 / RhinoPi-X1 (QCS8550) from pure-text manifests (`firmware/manifests/9008/<board>/`),
a sanitized Ubuntu ext4 rootfs image, and local bootloader / firmware payloads.

Capabilities:
  1. Synthesize canonical UEFI `gpt_main0..5.bin`, `gpt_backup0..5.bin`, and `gpt_both0..5.bin`
     directly from `firmware/manifests/9008/<board>/gpt-layout.json` (zero tracked binary GPT blobs).
  2. Read ext4 block-allocation bitmaps (supporting 64-bit descriptors, FLEX_BG, and UNINIT block groups)
     in pure Python, export allocated 4 KiB block runs into `<= --max-chunk-mib` `system_1..N.ext4`
     files, and populate `rawprogram_unsparse0.xml` while keeping all single-board calibration/identity
     partitions (`persist`, `factory`, `cdt`, `ddr`, `modemst1/2`, `fsg`, `secdata`, ...) empty (`filename=""`).
  3. Stage Firehose programmer (auto-resolved from `release/shared/`, `--firmware-source`, or GitHub Releases
     with SHA-256 verification), OpenFW bootloaders, kernel boot image (FV04), and underlying SoC boot/modem
     binaries from `release/<board>/` and `--firmware-source` directories, copy `flash_9008.py`, generate
     LF `SHA256SUMS.txt`, and run an offline Firehose `<patch>` + GPT CRC32 + partition-boundary audit
     (also available standalone via `--verify-only <pkg_dir>`).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import sys
import tarfile
from typing import Any, BinaryIO
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

from setup_env import download_url_verified, normalize_proxy_url, verify_proxy_reachable  # noqa: E402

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
        "xbl.elf": ("bootloader/xbl.elf",),
        "xbl_config_kvm.elf": ("bootloader/xbl_config_kvm.elf",),
        "aop.mbn": ("bootloader/aop.mbn",),
        "devcfg.mbn": ("bootloader/devcfg.mbn",),
        "qupv3fw.elf": ("bootloader/qupv3fw.elf",),
        "uefi_sec.mbn": ("bootloader/uefi_sec.mbn",),
        "imagefv.elf": ("bootloader/imagefv.elf",),
        "shrm.elf": ("bootloader/shrm.elf",),
        "multi_image.mbn": ("bootloader/multi_image.mbn",),
        "cpucp.elf": ("bootloader/cpucp.elf",),
        "tools.fv": ("bootloader/tools.fv",),
        "XblRamdump.elf": ("bootloader/XblRamdump.elf",),
    },
    "fv04": {
        "u-boot-fv04-uefi.mbn": ("bootloader/u-boot-fv04-uefi.mbn",),
        "boot.img": ("kernel/boot-fv04-7.3.1-ufs.img", "kernel/boot.img"),
    },
}

# Fallback raw partition dump filenames inside `resources/<board>/recovery/device-backup-*/`
PARTITION_BACKUP_CANDIDATES: dict[str, dict[str, tuple[str, ...]]] = {
    "fv01": {
        "xbl.elf": ("xbl_a.bin",),
        "xbl_config_kvm.elf": ("xbl_config_a.bin",),
        "aop.mbn": ("aop_a.bin",),
        "NON-HLOS.bin": ("modem_a.bin",),
        "BTFM.bin": ("bluetooth_a.bin",),
        "dspso.bin": ("dsp_a.bin",),
        "km41.mbn": ("keymaster_a.bin",),
        "devcfg.mbn": ("devcfg_a.bin",),
        "qupv3fw.elf": ("qupfw_a.bin",),
        "uefi_sec.mbn": ("uefisecapp_a.bin",),
        "imagefv.elf": ("imagefv_a.bin",),
        "shrm.elf": ("shrm_a.bin",),
        "multi_image.mbn": ("multiimgoem_a.bin",),
        "cpucp.elf": ("cpucp_a.bin",),
        "featenabler.mbn": ("featenabler_a.bin",),
        "qweslicstore.bin": ("qweslicstore_a.bin",),
        "apdp.mbn": ("apdp.bin",),
        "tools.fv": ("toolsfv.bin",),
        "storsec.mbn": ("storsec.bin",),
        "rtice.mbn": ("rtice.bin",),
        "XblRamdump.elf": ("xbl_ramdump_a.bin",),
        "logfs_ufs_8mb.bin": ("logfs.bin",),
    },
    "fv04": {
        "xbl_s.melf": ("xbl_a.bin",),
        "xbl_config.elf": ("xbl_config_a.bin",),
        "multi_image_qti.mbn": ("multiimgqti_a.bin",),
        "multi_image.mbn": ("multiimgoem_a.bin",),
        "aop.mbn": ("aop_a.bin",),
        "aop_devcfg.mbn": ("aop_config_a.bin",),
        "tz.mbn": ("tz_a.bin",),
        "hypvm.mbn": ("hyp_a.bin",),
        "NON-HLOS.bin": ("modem_a.bin",),
        "BTFM.bin": ("bluetooth_a.bin",),
        "abl.elf": ("abl_a.bin",),
        "dspso.bin": ("dsp_a.bin",),
        "km41.mbn": ("keymaster_a.bin",),
        "devcfg.mbn": ("devcfg_a.bin",),
        "qupv3fw.elf": ("qupfw_a.bin",),
        "dtbo.img": ("dtbo_a.bin",),
        "uefi_sec.mbn": ("uefisecapp_a.bin",),
        "imagefv.elf": ("imagefv_a.bin",),
        "shrm.elf": ("shrm_a.bin",),
        "cpucp.elf": ("cpucp_a.bin",),
        "featenabler.mbn": ("featenabler_a.bin",),
        "XblRamdump.elf": ("xbl_ramdump_a.bin",),
        "tools.fv": ("toolsfv.bin",),
        "storsec.mbn": ("storsec.bin",),
        "logfs_ufs_8mb.bin": ("logfs.bin",),
    },
}


@dataclass(frozen=True)
class BlockRun:
    start_block: int
    num_blocks: int


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_fv01_openfw_el2_manifest() -> dict[str, Any]:
    manifest = REPO_ROOT / "firmware" / "manifests" / "9008" / "fv01" / "openfw-el2-bootchain.json"
    if not manifest.is_file():
        return {}
    return dict(json.loads(manifest.read_text(encoding="utf-8")))


def load_fv01_pinned_el2_payloads() -> dict[str, dict[str, Any]]:
    return dict(load_fv01_openfw_el2_manifest().get("pinned_9008_payloads", {}))


def ensure_fv01_openfw_el2_bootchain(*, proxy: str = "") -> Path:
    """Resolve and SHA-256 verify the 12 closed-source FV01 OpenFW EL2 base bootbinaries (plus optional qtiseclib fallback)."""
    spec = load_fv01_openfw_el2_manifest()
    all_files: dict[str, dict[str, Any]] = {}
    all_files.update(spec.get("pinned_9008_payloads", {}))
    qspec = spec.get("qtiseclib")
    if isinstance(qspec, dict) and qspec.get("filename") and qspec.get("include_in_archive", True):
        all_files[str(qspec["filename"])] = {"bytes": int(qspec["bytes"]), "sha256": str(qspec["sha256"])}
    if not all_files:
        raise FileNotFoundError("Missing firmware/manifests/9008/fv01/openfw-el2-bootchain.json")

    extract_dir = REPO_ROOT / "scratch" / "shared" / "fv01-openfw-el2-bootchain"
    if extract_dir.is_dir():
        all_ok = True
        for fname, fspec in all_files.items():
            fp = extract_dir / fname
            if not fp.is_file() or fp.stat().st_size != int(fspec["bytes"]) or sha256_file(fp) != str(fspec["sha256"]).lower():
                all_ok = False
                break
        if all_ok:
            return extract_dir

    archive_name = str(spec.get("archive_name") or "fv01-openfw-el2-bootchain.tar.gz")
    archive_sha = str(spec.get("archive_sha256") or "").lower()
    archive_url = str(
        spec.get("archive_release_url")
        or f"https://github.com/zhouzengming/devkit/releases/latest/download/{archive_name}"
    ).strip()

    tar_path: Path | None = None
    for cand in (
        REPO_ROOT / "release" / "shared" / archive_name,
        REPO_ROOT / "resources" / "shared" / archive_name,
        REPO_ROOT / "scratch" / "shared" / archive_name,
    ):
        if cand.is_file() and (not archive_sha or sha256_file(cand) == archive_sha):
            tar_path = cand
            break

    if tar_path is None and archive_url:
        tar_path = download_url_verified(
            archive_url,
            REPO_ROOT / "scratch" / "shared" / archive_name,
            expected_sha256=archive_sha,
            min_bytes=65536,
            allow_404=True,
            timeout_s=180,
            proxy=proxy,
        )

    if tar_path is None or not tar_path.is_file():
        raise FileNotFoundError(
            f"Missing FV01 OpenFW EL2 bootchain archive {archive_name!r}: not found in release/shared/ "
            f"and could not download from {archive_url}."
        )

    shutil.rmtree(extract_dir, ignore_errors=True)
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            mname = PurePosixPath(member.name).name
            if member.isfile() and mname in all_files:
                src_f = tf.extractfile(member)
                if src_f is not None:
                    (extract_dir / mname).write_bytes(src_f.read())

    for fname, fspec in sorted(all_files.items()):
        fp = extract_dir / fname
        if not fp.is_file():
            raise FileNotFoundError(f"FV01 OpenFW EL2 archive {tar_path.name} missing {fname}")
        actual_sha = sha256_file(fp)
        exp_sha = str(fspec["sha256"]).lower()
        if fp.stat().st_size != int(fspec["bytes"]) or actual_sha != exp_sha:
            raise ValueError(
                f"FV01 OpenFW EL2 archive integrity mismatch on {fname}: "
                f"got {fp.stat().st_size}B/{actual_sha[:16]}..., expected {fspec['bytes']}B/{exp_sha[:16]}..."
            )
    return extract_dir


def ensure_fv01_qtiseclib(*, proxy: str = "") -> Path:
    """Resolve and SHA-256 verify Qualcomm's public Kodiak/SC7280 `libqtisec.a` link library for TF-A BL31."""
    spec = load_fv01_openfw_el2_manifest()
    qspec = spec.get("qtiseclib") or {}
    fname = str(qspec.get("filename") or "libqtisec.a")
    exp_bytes = int(qspec.get("bytes") or 607578)
    exp_sha = str(qspec.get("sha256") or "6860dda0701c8709530608cc0e5a61b76484ae16cb673ba9a23510cf4b3d57bf").lower()
    up_url = str(
        qspec.get("upstream_url")
        or "https://raw.githubusercontent.com/coreboot/qc_blobs/master/sc7280/qtiseclib/libqtisec.a"
    ).strip()

    dst = REPO_ROOT / "scratch" / "shared" / fname
    for cand in (
        dst,
        REPO_ROOT / "release" / "shared" / fname,
        REPO_ROOT / "resources" / "shared" / fname,
        REPO_ROOT / "scratch" / "shared" / "fv01-openfw-el2-bootchain" / fname,
    ):
        if cand.is_file() and cand.stat().st_size == exp_bytes and sha256_file(cand) == exp_sha:
            if cand != dst:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cand, dst)
            return dst

    archive_name = str(spec.get("archive_name") or "fv01-openfw-el2-bootchain.tar.gz")
    has_local_bootchain_tar = any(
        (REPO_ROOT / sub / archive_name).is_file()
        for sub in ("release/shared", "resources/shared", "scratch/shared")
    )
    if has_local_bootchain_tar:
        el2_dir = ensure_fv01_openfw_el2_bootchain(proxy=proxy)
        fallback = el2_dir / fname
        if fallback.is_file() and fallback.stat().st_size == exp_bytes and sha256_file(fallback) == exp_sha:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fallback, dst)
            return dst

    if up_url:
        try:
            dl = download_url_verified(
                up_url,
                dst,
                expected_sha256=exp_sha,
                min_bytes=exp_bytes,
                allow_404=True,
                timeout_s=120,
                proxy=proxy,
            )
            if dl is not None and dl.is_file():
                return dl
        except Exception as exc:
            print(f"[qtiseclib] Upstream {up_url} unavailable ({exc}); falling back to bootchain archive...", flush=True)

    el2_dir = ensure_fv01_openfw_el2_bootchain(proxy=proxy)
    fallback = el2_dir / fname
    if fallback.is_file() and fallback.stat().st_size == exp_bytes and sha256_file(fallback) == exp_sha:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fallback, dst)
        return dst

    raise FileNotFoundError(
        f"Missing Kodiak/SC7280 QTISECLIB {fname!r} (sha256={exp_sha[:16]}...): could not download from {up_url}."
    )


def inspect_fv01_bl2_mbn(bl2_mbn_path: Path) -> dict[str, Any]:
    """Validate that FV01 `bl2.mbn` is a 64-bit MBNv6 ELF64 wrapping ARM TF-A BL2 at 0x1c00e000."""
    raw = bl2_mbn_path.read_bytes()
    if len(raw) < 0x3000 or raw[:4] != b"\x7fELF" or raw[4] != 2 or raw[5] != 1:
        raise ValueError(f"{bl2_mbn_path.name} is not a valid 64-bit little-endian MBN ELF")
    e_machine = struct.unpack_from("<H", raw, 18)[0]
    e_entry, e_phoff = struct.unpack_from("<QQ", raw, 24)
    e_phentsize, e_phnum = struct.unpack_from("<HH", raw, 54)
    if e_machine != 183 or e_entry != 0x1C00E000 or e_phnum < 4:
        raise ValueError(
            f"{bl2_mbn_path.name} unexpected ELF64 header (machine={e_machine}, entry={e_entry:#x}, phnum={e_phnum}); "
            "expected TF-A BL2 @ 0x1c00e000"
        )
    hash_ver = 0
    bl2_code = b""
    for idx in range(e_phnum):
        p_type, p_flags, p_off, _p_va, p_pa, p_fsz, _p_msz, _p_align = struct.unpack_from(
            "<IIQQQQQQ", raw, e_phoff + idx * e_phentsize
        )
        if p_type == 0 and (p_flags & 0x07000000) == 0x02000000 and p_fsz >= 48:
            hash_ver = struct.unpack_from("<I", raw, p_off + 4)[0]
        elif p_type == 1 and p_pa == 0x1C00E000 and p_fsz > 0:
            bl2_code = raw[p_off : p_off + p_fsz]
    if hash_ver != 6:
        raise ValueError(f"{bl2_mbn_path.name} expected MBNv6 hash segment (version=6), got version={hash_ver}")
    if b"BL2:" not in bl2_code:
        raise ValueError(f"{bl2_mbn_path.name} PT_LOAD @ 0x1c00e000 lacks ARM TF-A BL2 signature (OEM TZ binary detected!)")
    return {"entry": hex(e_entry), "mbn_version": hash_ver, "bl2_mbn_bytes": len(raw)}


def inspect_fv01_fip_elf(fip_elf_path: Path) -> dict[str, Any]:
    """Validate that FV01 `fip.elf` is a 64-bit MBNv6 ELF embedding an ARM TF-A FIP with BL31 + BL32 + BL33."""
    raw = fip_elf_path.read_bytes()
    if len(raw) < 0x3000 or raw[:4] != b"\x7fELF" or raw[4] != 2 or raw[5] != 1:
        raise ValueError(f"{fip_elf_path.name} is not a valid 64-bit little-endian MBN ELF")
    e_phoff = struct.unpack_from("<Q", raw, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", raw, 54)
    if e_phnum < 3:
        raise ValueError(f"{fip_elf_path.name} expected >= 3 ELF PHDRs, found {e_phnum}")
    load_blob = b""
    for idx in range(e_phnum):
        p_type, _p_flags, p_off, _p_va, p_pa, p_fsz, _p_msz, _p_align = struct.unpack_from(
            "<IIQQQQQQ", raw, e_phoff + idx * e_phentsize
        )
        if p_type == 1 and p_fsz > 0:
            if p_pa != 0x9FC00000:
                raise ValueError(f"{fip_elf_path.name} PT_LOAD paddr={p_pa:#x} != expected 0x9fc00000")
            load_blob = raw[p_off : p_off + p_fsz]
            break
    if len(load_blob) < 176:
        raise ValueError(f"{fip_elf_path.name} has no valid FIP PT_LOAD payload")
    toc_magic, toc_serial, _ = struct.unpack_from("<IIQ", load_blob, 0)
    if toc_magic != 0xAA640001:
        raise ValueError(f"{fip_elf_path.name} embedded payload lacks ARM TF-A FIP magic 0xaa640001 (got {toc_magic:#x})")
    seen_uuids: set[str] = set()
    off = 16
    while off + 40 <= len(load_blob):
        u_raw = load_blob[off : off + 16]
        e_off, e_sz, _ = struct.unpack_from("<QQQ", load_blob, off + 16)
        off += 40
        if u_raw == b"\x00" * 16 and e_sz == 0:
            break
        if e_off + e_sz > len(load_blob):
            raise ValueError(f"{fip_elf_path.name} FIP entry exceeds payload bounds ({e_off} + {e_sz} > {len(load_blob)})")
        seen_uuids.add(u_raw.hex())
    req_uuids = {
        "47d4086d4cfe98469b952950cbbd5a00": "BL31 (SOC_FW)",
        "05d0e18953dc13478d2b500a4b7a3e38": "BL32 (OP-TEE)",
        "d6d0eea7fcead54b97829934f234b6e4": "BL33 (U-Boot)",
    }
    missing = [label for u_hex, label in req_uuids.items() if u_hex not in seen_uuids]
    if missing:
        raise ValueError(f"{fip_elf_path.name} FIP ToC missing required image(s): {missing}")
    return {"fip_toc_serial": hex(toc_serial), "fip_images": ["BL31", "BL32", "BL33"], "fip_elf_bytes": len(raw)}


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


def extract_ext4_allocated_runs(
    fh: BinaryIO,
    max_chunk_blocks: int,
    coalesce_gap_blocks: int = 256,
) -> tuple[list[BlockRun], list[tuple[int, int]], dict[str, int]]:
    """Parse an unsparse 4 KiB-block ext4 image and return chunked `BlockRun`s plus raw allocated runs."""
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

    coalesced_runs: list[tuple[int, int]] = []
    coalesced_gap_blocks = 0
    for start_blk, length in raw_runs:
        if coalesced_runs and coalesce_gap_blocks > 0:
            prev_start, prev_len = coalesced_runs[-1]
            gap = start_blk - (prev_start + prev_len)
            if gap <= coalesce_gap_blocks:
                coalesced_runs[-1] = (prev_start, (start_blk + length) - prev_start)
                coalesced_gap_blocks += gap
                continue
        coalesced_runs.append((start_blk, length))

    chunked: list[BlockRun] = []
    for start_blk, length in coalesced_runs:
        pos = start_blk
        rem = length
        while rem > 0:
            take = min(rem, max_chunk_blocks)
            chunked.append(BlockRun(start_block=pos, num_blocks=take))
            pos += take
            rem -= take

    return chunked, raw_runs, {
        "total_blocks": total_blocks,
        "allocated_blocks": counted_allocated,
        "coalesced_gap_blocks": coalesced_gap_blocks,
        "contiguous_runs": len(raw_runs),
        "coalesced_runs": len(coalesced_runs),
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


def inspect_fv04_devcfg_qupac(devcfg_path: Path) -> dict[str, Any]:
    """Inspect FV04 Gunyah Hyp DevCfg (`/dev/buses/qupac/31` & `/31/02/01/00`) HLOS FIFO QUPAC entries.

    Early public FV04 factory ROMs (e.g. `2025-07-25` signed `A8550BF1-Ubuntu-2025112013.zip` / `LE_0730`)
    shipped uncustomized KalamaP HDK QUPAC tables where several 40-pin expansion QUPv3 SEs lack HLOS
    FIFO mappings, causing a Gunyah Stage-2 XPU Synchronous External Abort when mainline
    `qcs8550-fv04.dtb` probes those buses unless they are disabled in the runtime DTB.
    """
    data = devcfg_path.read_bytes()
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2:
        raise ValueError(f"Invalid ELF64 devcfg.mbn: {devcfg_path}")

    e_phoff = struct.unpack_from("<Q", data, 32)[0]
    phentsize, phnum = struct.unpack_from("<HH", data, 54)
    hyp_seg: bytes | None = None
    hyp_base = 0
    for i in range(phnum):
        pt, _, poff, _, pp, pfsz, _, _ = struct.unpack_from("<IIQQQQQQ", data, e_phoff + i * phentsize)
        if pt == 1 and pp == 0x801FD000 and pfsz >= 0x200:
            hyp_seg = data[poff : poff + pfsz]
            hyp_base = pp
            break
    if hyp_seg is None:
        raise ValueError(f"Could not find Gunyah Hyp DALConfig segment (@ 0x801fd000) in {devcfg_path}")

    p_bin, p_structs, n_sdev, p_sdevs = struct.unpack_from("<QQQQ", hyp_seg, 0x40)
    pdir = hyp_seg[p_bin - hyp_base :]
    name_sec = struct.unpack_from("<I", pdir, 4)[0]
    sdev_off = p_sdevs - hyp_base
    structs_off = p_structs - hyp_base

    qupac_tables: dict[str, dict[str, int]] = {}
    target_names = ("/dev/buses/qupac/31", "/dev/buses/qupac/31/02/01/00")
    for i in range(n_sdev):
        psz, _, prop_off = struct.unpack_from("<QII", hyp_seg, sdev_off + i * 40)
        dname = hyp_seg[psz - hyp_base : hyp_seg.index(b"\x00", psz - hyp_base)].decode("ascii", "replace")
        if dname in target_names:
            pos = prop_off
            props: dict[str, int] = {}
            while pos + 4 <= len(pdir):
                w0 = struct.unpack_from("<I", pdir, pos)[0]
                if w0 == 0xFF00FF00:
                    break
                ptype = (w0 >> 24) & 0x7F
                noff = w0 & 0x7FFFFF
                val = struct.unpack_from("<I", pdir, pos + 4)[0]
                pos += 8
                pname = pdir[name_sec + noff : pdir.index(b"\x00", name_sec + noff)].decode("ascii", "replace")
                if ptype == 0x12:
                    sptr = struct.unpack_from("<Q", hyp_seg, structs_off + val * 16 + 8)[0]
                    props[pname] = sptr - hyp_base
            qupac_tables[dname] = props

    required = {
        0x08: (3, "i2c0", "/soc@0/geniqup@ac0000/i2c@a80000"),
        0x09: (3, "i2c1", "/soc@0/geniqup@ac0000/i2c@a84000"),
        0x0A: (2, "uart2", "/soc@0/geniqup@ac0000/serial@a88000"),
        0x0B: (3, "i2c3", "/soc@0/geniqup@ac0000/i2c@a8c000"),
        0x0C: (2, "uart4", "/soc@0/geniqup@ac0000/serial@a90000"),
        0x0E: (1, "spi6", "/soc@0/geniqup@ac0000/spi@a98000"),
        0x11: (2, "uart9", "/soc@0/geniqup@8c0000/serial@884000"),
        0x12: (1, "spi10", "/soc@0/geniqup@8c0000/spi@888000"),
    }
    bad: list[str] = []
    disable_dt_nodes: list[str] = []
    seen_dt: set[str] = set()
    for tname in target_names:
        tprops = qupac_tables.get(tname)
        if not tprops or "qupv3_perms" not in tprops or "qupv3_perms_size" not in tprops:
            bad.append(f"{tname}=MISSING")
            continue
        perms_off = tprops["qupv3_perms"]
        perms_cnt = struct.unpack_from("<I", hyp_seg, tprops["qupv3_perms_size"])[0]
        se_map: dict[int, tuple[int, int, int, int]] = {}
        for j in range(perms_cnt):
            se, proto, mode, ac, flags = struct.unpack_from("<5I", hyp_seg, perms_off + j * 20)
            se_map[se] = (proto, mode, ac, flags)

        short_tbl = tname.rsplit("qupac", 1)[-1]
        for se_id, (exp_proto, bus_label, dt_path) in required.items():
            ent = se_map.get(se_id)
            ok = ent is not None and ent[0] == exp_proto and ent[2] == 3 and (ent[3] & 0x1) != 0
            if not ok:
                if ent is None:
                    bad.append(f"{short_tbl}:SE 0x{se_id:02x}({bus_label})=UNMAPPED")
                else:
                    bad.append(f"{short_tbl}:SE 0x{se_id:02x}({bus_label})=(proto={ent[0]},ac={ent[2]},flags=0x{ent[3]:x})")
                if dt_path not in seen_dt:
                    seen_dt.add(dt_path)
                    disable_dt_nodes.append(dt_path)

    return {
        "compatible_full_40pin": len(bad) == 0,
        "bad_entries": bad,
        "disable_dt_nodes": disable_dt_nodes,
        "summary": (
            "PASS (FV04 /dev/buses/qupac/31 + /31/02/01/00 HLOS FIFO verified for i2c0/i2c1/uart2/i2c3/uart4/spi6/uart9/spi10)"
            if not bad
            else f"LEGACY_PRE_2025_12 ({', '.join(bad)})"
        ),
    }


def _import_boot_v2_fdt():
    bootimg_dir = str(REPO_ROOT / "tools" / "bootimg")
    if bootimg_dir not in sys.path:
        sys.path.insert(0, bootimg_dir)
    from pack_android_boot_v2 import parse_fdt_blob, serialize_fdt_blob  # type: ignore[import-not-found]

    return parse_fdt_blob, serialize_fdt_blob


def disable_fdt_nodes(dtb_bytes: bytes, dt_paths: list[str]) -> tuple[bytes, list[str]]:
    """Return updated FDT blob with each existing node in `dt_paths` marked `status = \"disabled\"`."""
    parse_fdt_blob, serialize_fdt_blob = _import_boot_v2_fdt()
    boot_cpu, rsvmap, root = parse_fdt_blob(dtb_bytes)
    disabled_now: list[str] = []
    for p in dt_paths:
        node = root.find_path(p)
        if node is not None:
            cur_st = node.props.get("status", b"").rstrip(b"\x00")
            if cur_st != b"disabled":
                node.props["status"] = b"disabled\x00"
                disabled_now.append(p)
    return serialize_fdt_blob(boot_cpu, rsvmap, root), disabled_now


def find_enabled_fdt_nodes(dtb_bytes: bytes, dt_paths: list[str]) -> list[str]:
    """Return subset of `dt_paths` present in `dtb_bytes` whose status is not explicitly `disabled`."""
    parse_fdt_blob, _ = _import_boot_v2_fdt()
    _, _, root = parse_fdt_blob(dtb_bytes)
    still_enabled: list[str] = []
    for p in dt_paths:
        node = root.find_path(p)
        if node is not None and node.props.get("status", b"okay\x00").rstrip(b"\x00") != b"disabled":
            still_enabled.append(p)
    return still_enabled


def extract_dtb_from_android_boot(boot_img: Path) -> bytes | None:
    """Extract embedded DTB bytes from an Android Boot Image v2 file (`ANDROID!`)."""
    data = boot_img.read_bytes()
    if len(data) < 1660 or not data.startswith(b"ANDROID!"):
        return None
    k_sz, _, r_sz, _, s_sz, _, _, page_size, hv, _ = struct.unpack_from("<10I", data, 8)
    if hv != 2 or page_size == 0:
        return None
    rec_dtbo_sz = struct.unpack_from("<I", data, 1632)[0]
    dtb_sz = struct.unpack_from("<I", data, 1648)[0]
    if dtb_sz == 0:
        return None

    def _align(v: int) -> int:
        return ((v + page_size - 1) // page_size) * page_size

    off = page_size + _align(k_sz) + _align(r_sz) + _align(s_sz) + _align(rec_dtbo_sz)
    if off + dtb_sz > len(data):
        return None
    return data[off : off + dtb_sz]


def verify_fv04_devcfg_qupac(devcfg_path: Path) -> str:
    """Verify FV04 Gunyah Hyp DevCfg (`/dev/buses/qupac/31`) grants HLOS FIFO access to 40-pin QUPv3 SEs."""
    info = inspect_fv04_devcfg_qupac(devcfg_path)
    if not info["compatible_full_40pin"]:
        raise ValueError(
            f"FV04 {devcfg_path.name} contains legacy pre-2025-12 QUPAC permissions ({', '.join(info['bad_entries'])}), "
            "which triggers a Gunyah Stage-2 XPU Synchronous External Abort when mainline qcs8550-fv04.dtb "
            "probes 40-pin QUPv3 buses! Pass your board's 2025-12-12+ backup directory "
            "(e.g. resources/fv04/recovery/device-backup-*) FIRST in --firmware-source, or build via "
            "`tools/release/build_9008_bundle.py` to auto-disable incompatible 40-pin nodes in staged DTB & boot.img."
        )
    return str(info["summary"])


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

    result: dict[str, Any] = {
        "board": board,
        "pkg_dir": str(pkg_dir),
        "programmer": programmer,
        "protected_partitions_verified": len(empty_protected_seen),
        "program_tasks_verified": total_tasks,
        "gpt_patch_simulation": "PASS (6 LUNs nominal + grown +1024 sectors)",
    }
    if board == "fv01":
        pinned_el2 = load_fv01_pinned_el2_payloads()
        for fname, spec in sorted(pinned_el2.items()):
            p = pkg_dir / fname
            if not p.is_file():
                raise FileNotFoundError(f"FV01 OpenFW EL2 bootchain missing {fname} in {pkg_dir}")
            actual_sha = sha256_file(p)
            expected_sha = str(spec["sha256"]).lower()
            if actual_sha != expected_sha:
                raise ValueError(
                    f"FV01 OpenFW EL2 bootchain mismatch on {fname}: got {p.stat().st_size}B/{actual_sha[:16]}..., "
                    f"expected {spec['bytes']}B/{expected_sha[:16]}... (OEM EL1/non-KVM boot binary detected!)"
                )
        bl2_info = inspect_fv01_bl2_mbn(pkg_dir / "bl2.mbn")
        fip_info = inspect_fv01_fip_elf(pkg_dir / "fip.elf")
        result["fv01_el2_bootchain_audit"] = (
            f"PASS ({len(pinned_el2)} pinned QCM6490_00150 binaries + MBNv6 TF-A BL2 {bl2_info['bl2_mbn_bytes']}B "
            f"+ MBNv6 FIP BL31/BL32/BL33 {fip_info['fip_elf_bytes']}B)"
        )
    if board == "fv04" and (pkg_dir / "devcfg.mbn").is_file():
        qup = inspect_fv04_devcfg_qupac(pkg_dir / "devcfg.mbn")
        if qup["compatible_full_40pin"]:
            result["fv04_qupac_audit"] = qup["summary"]
        else:
            boot_dtb = extract_dtb_from_android_boot(pkg_dir / "boot.img") if (pkg_dir / "boot.img").is_file() else None
            still_bad = find_enabled_fdt_nodes(boot_dtb, qup["disable_dt_nodes"]) if boot_dtb else qup["disable_dt_nodes"]
            if boot_dtb is not None and not still_bad:
                result["fv04_qupac_audit"] = (
                    "PASS (legacy pre-2025-12 devcfg compat: incompatible 40-pin QUPv3 nodes disabled in boot.img DTB)"
                )
            else:
                raise ValueError(
                    f"FV04 devcfg.mbn contains legacy pre-2025-12 QUPAC permissions ({', '.join(qup['bad_entries'])}), "
                    f"and boot.img DTB still enables {still_bad}, which triggers a Gunyah Stage-2 XPU Synchronous External Abort!"
                )
    return result


def _synthesize_empty_logfs_fat12() -> bytes:
    """Synthesize a clean 16 KiB header (boot sector + 2 FAT12 tables + root dir) for an 8 MiB 4K-sector LOGFS partition."""
    buf = bytearray(4 * SECTOR_SIZE)
    buf[0:3] = b"\xeb\x3c\x90"
    buf[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHBHHBHHHII", buf, 11, SECTOR_SIZE, 1, 1, 2, 512, 2048, 0xF8, 1, 32, 64, 0, 0)
    buf[36] = 0x80
    buf[38] = 0x29
    struct.pack_into("<I", buf, 39, 0x26049008)
    buf[43:54] = b"LOGFS      "
    buf[54:62] = b"FAT12   "
    buf[510:512] = b"\x55\xaa"
    buf[SECTOR_SIZE : SECTOR_SIZE + 3] = b"\xf8\xff\xff"
    buf[2 * SECTOR_SIZE : 2 * SECTOR_SIZE + 3] = b"\xf8\xff\xff"
    return bytes(buf)


def _trim_partition_backup_bytes(data: bytes, target_filename: str) -> bytes:
    """Trim trailing zero-padded sectors from a raw UFS partition dump (`*_a.bin`) to its exact payload length."""
    if target_filename == "dspso.bin":
        return data

    # Android DTBO table (dt_table_header magic 0xD7B7AB1E, big-endian total_size at +4)
    if len(data) >= 8 and struct.unpack_from(">I", data, 0)[0] == 0xD7B7AB1E:
        dtbo_len = struct.unpack_from(">I", data, 4)[0]
        if 0 < dtbo_len <= len(data):
            return data[:dtbo_len]

    # UEFI Firmware Volume (tools.fv)
    if len(data) >= 0x48 and data[0x28:0x2C] == b"_FVH":
        fv_len = struct.unpack_from("<Q", data, 0x20)[0]
        if 0 < fv_len <= len(data):
            return data[:fv_len]

    if target_filename == "logfs_ufs_8mb.bin":
        zero_sec = b"\x00" * SECTOR_SIZE
        nz_end = len(data)
        while nz_end > 4 * SECTOR_SIZE and data[nz_end - SECTOR_SIZE : nz_end] == zero_sec:
            nz_end -= SECTOR_SIZE
        trimmed = data[:nz_end]
        if all(b == 0 for b in trimmed):
            return _synthesize_empty_logfs_fat12()
        return trimmed

    # Single or Multi-ELF (.elf / .mbn / .melf, including xbl_s.melf, shrm.elf, imagefv.elf)
    elf_end = 0
    if data[:4] == b"\x7fELF":
        pos = 0
        while pos + 64 <= len(data) and data[pos : pos + 4] == b"\x7fELF":
            cls = data[pos + 4]
            if cls == 1:
                phoff = struct.unpack_from("<I", data, pos + 28)[0]
                phent, phnum = struct.unpack_from("<HH", data, pos + 42)
                cur_end = pos + 52
                for i in range(phnum):
                    _, off, _, _, fsz, _, _, _ = struct.unpack_from("<8I", data, pos + phoff + i * phent)
                    cur_end = max(cur_end, pos + off + fsz)
            else:
                phoff = struct.unpack_from("<Q", data, pos + 32)[0]
                phent, phnum = struct.unpack_from("<HH", data, pos + 54)
                cur_end = pos + 64
                for i in range(phnum):
                    _, _, off, _, _, fsz, _, _ = struct.unpack_from("<IIQQQQQQ", data, pos + phoff + i * phent)
                    cur_end = max(cur_end, pos + off + fsz)
            elf_end = cur_end
            pos = cur_end

    if target_filename in ("BTFM.bin", "NON-HLOS.bin"):
        zero_sec = b"\x00" * SECTOR_SIZE
        nz_end = len(data)
        while nz_end > SECTOR_SIZE and data[nz_end - SECTOR_SIZE : nz_end] == zero_sec:
            nz_end -= SECTOR_SIZE
        return data[: max(elf_end, nz_end)]

    if 0 < elf_end <= len(data):
        return data[:elf_end]
    return data


def stage_payload_binary(
    filename: str,
    dst: Path,
    board: str,
    programmer_name: str,
    programmer_sha256: str,
    programmer_release_url: str,
    release_dir: Path,
    firmware_sources: list[Path],
    explicit_overrides: dict[str, Path | None],
    *,
    proxy: str = "",
) -> None:
    override = explicit_overrides.get(filename)
    if override:
        if not override.is_file():
            raise FileNotFoundError(f"Explicit override for {filename} does not exist: {override}")
        if override.resolve() != dst.resolve():
            shutil.copy2(override, dst)
        return

    if filename == programmer_name:
        for shared_cand in (
            REPO_ROOT / "release" / "shared" / programmer_name,
            REPO_ROOT / "resources" / "shared" / programmer_name,
            REPO_ROOT / "scratch" / "shared" / programmer_name,
        ):
            if shared_cand.is_file():
                if not programmer_sha256 or sha256_file(shared_cand) == programmer_sha256.lower():
                    if shared_cand.resolve() != dst.resolve():
                        shutil.copy2(shared_cand, dst)
                    return

    fv01_pinned = load_fv01_pinned_el2_payloads() if board == "fv01" else {}
    expected_el2_sha = str(fv01_pinned.get(filename, {}).get("sha256", "")).lower()

    def _matches_expected_el2_file(cand_path: Path) -> bool:
        if not expected_el2_sha:
            return True
        return sha256_file(cand_path) == expected_el2_sha

    def _matches_expected_el2_bytes(blob: bytes) -> bool:
        if not expected_el2_sha:
            return True
        return sha256_bytes(blob) == expected_el2_sha

    for rel_cand in RELEASE_ARTIFACT_CANDIDATES.get(board, {}).get(filename, ()):
        cand = release_dir / rel_cand
        if cand.is_file() and _matches_expected_el2_file(cand):
            if cand.resolve() != dst.resolve():
                shutil.copy2(cand, dst)
            return

    backup_aliases = PARTITION_BACKUP_CANDIDATES.get(board, {}).get(filename, ())
    for src_item in firmware_sources:
        if src_item.is_file():
            if src_item.name == filename and _matches_expected_el2_file(src_item):
                if src_item.resolve() != dst.resolve():
                    shutil.copy2(src_item, dst)
                return
            if src_item.name in backup_aliases:
                trimmed = _trim_partition_backup_bytes(src_item.read_bytes(), filename)
                if _matches_expected_el2_bytes(trimmed):
                    dst.write_bytes(trimmed)
                    return
            if src_item.suffix.lower() == ".zip":
                with zipfile.ZipFile(src_item) as zf:
                    for member in zf.namelist():
                        mname = PurePosixPath(member).name
                        if mname == filename and not member.endswith("/"):
                            if expected_el2_sha:
                                mbytes = zf.read(member)
                                if not _matches_expected_el2_bytes(mbytes):
                                    continue
                                dst.write_bytes(mbytes)
                                return
                            with zf.open(member) as zfh, dst.open("wb") as out_fh:
                                shutil.copyfileobj(zfh, out_fh, length=1024 * 1024)
                            return
                continue

        if src_item.is_dir():
            direct = src_item / filename
            if direct.is_file() and _matches_expected_el2_file(direct):
                if direct.resolve() != dst.resolve():
                    shutil.copy2(direct, dst)
                return
            matches = [p for p in src_item.rglob(filename) if p.is_file() and _matches_expected_el2_file(p)]
            if matches:
                if matches[0].resolve() != dst.resolve():
                    shutil.copy2(matches[0], dst)
                return
            for alias in backup_aliases:
                bkp_direct = src_item / alias
                if bkp_direct.is_file():
                    trimmed = _trim_partition_backup_bytes(bkp_direct.read_bytes(), filename)
                    if _matches_expected_el2_bytes(trimmed):
                        dst.write_bytes(trimmed)
                        return

    if filename == "logfs_ufs_8mb.bin":
        dst.write_bytes(_synthesize_empty_logfs_fat12())
        return

    if board == "fv01" and expected_el2_sha:
        el2_dir = ensure_fv01_openfw_el2_bootchain(proxy=proxy)
        el2_cand = el2_dir / filename
        if el2_cand.is_file() and _matches_expected_el2_file(el2_cand):
            shutil.copy2(el2_cand, dst)
            return

    if filename == programmer_name:
        if programmer_release_url:
            dl = download_url_verified(
                programmer_release_url,
                REPO_ROOT / "scratch" / "shared" / programmer_name,
                expected_sha256=programmer_sha256,
                min_bytes=65536,
                allow_404=True,
                timeout_s=180,
                proxy=proxy,
            )
            if dl is not None and dl.is_file():
                shutil.copy2(dl, dst)
                return
        raise FileNotFoundError(
            f"Missing Firehose 9008 programmer {programmer_name!r}: could not find it locally or download from "
            f"{programmer_release_url or 'GitHub Releases'}. Place {programmer_name!r} under release/shared/ or "
            f"resources/{board}/recovery/programmers/, or pass --programmer <path>."
        )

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
    ap.add_argument(
        "--programmer",
        type=Path,
        help="Optional override path for Firehose programmer (.elf / .melf; auto-resolves from release/shared/ or GitHub Releases if omitted)",
    )
    ap.add_argument("--boot-img", type=Path, help="Explicit override path for boot.img (FV04)")
    ap.add_argument("--max-chunk-mib", type=int, default=64, help="Maximum size per system_*.ext4 chunk in MiB (default: 64)")
    ap.add_argument(
        "--coalesce-gap-blocks",
        type=int,
        default=256,
        help="Merge unallocated 4 KiB gaps <= N blocks (zero-filled) between allocated runs to avoid thousands of tiny chunks (default: 256 = 1 MiB; 0 disables)",
    )
    ap.add_argument("--no-flasher", action="store_true", help="Do not copy standalone flash_9008.py into the output package")
    ap.add_argument(
        "--proxy",
        default="",
        help="Host network proxy (<port>, <host>:<port>, <scheme>://<host>:<port>, or 'none' for direct) when downloading Firehose programmer from GitHub Releases",
    )
    args = ap.parse_args()

    try:
        host_proxy = normalize_proxy_url(args.proxy)
        if host_proxy and not args.verify_only:
            verify_proxy_reachable(host_proxy)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"ERROR: {exc}") from exc

    if args.verify_only:
        res = verify_package(args.verify_only.resolve(), args.board)
        print(json.dumps(res, indent=2))
        return 0

    if not args.rootfs_img or not args.out_dir:
        sys.exit("ERROR: --rootfs-img and --out-dir are required unless running --verify-only <pkg_dir>.")
    if args.max_chunk_mib < 4:
        sys.exit("ERROR: --max-chunk-mib must be >= 4.")
    if args.coalesce_gap_blocks < 0:
        sys.exit("ERROR: --coalesce-gap-blocks must be >= 0.")

    manifest_dir = REPO_ROOT / "firmware" / "manifests" / "9008" / args.board
    layout = json.loads((manifest_dir / "gpt-layout.json").read_text(encoding="utf-8"))
    programmer_name = str(layout["programmer"])
    programmer_sha256 = str(layout.get("programmer_sha256", "")).strip()
    programmer_release_url = str(layout.get("programmer_release_url", "")).strip()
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
        stage_payload_binary(
            fn,
            out_dir / fn,
            args.board,
            programmer_name,
            programmer_sha256,
            programmer_release_url,
            release_dir,
            fw_sources,
            overrides,
            proxy=host_proxy,
        )

    # 4. Chunk allocated blocks of --rootfs-img and render rawprogram_unsparse0.xml
    max_chunk_blocks = (args.max_chunk_mib * 1024 * 1024) // SECTOR_SIZE
    zero_buf = b"\x00" * (4 * 1024 * 1024)

    def _write_zeros(dst_fh: BinaryIO, nbytes: int) -> None:
        rem = nbytes
        mv = memoryview(zero_buf)
        while rem > 0:
            step = min(rem, len(zero_buf))
            dst_fh.write(mv[:step])
            rem -= step

    with args.rootfs_img.open("rb") as rfh:
        runs, raw_runs, ext4_stats = extract_ext4_allocated_runs(
            rfh,
            max_chunk_blocks=max_chunk_blocks,
            coalesce_gap_blocks=args.coalesce_gap_blocks,
        )
        raw_idx = 0
        for idx, run in enumerate(runs, start=1):
            chunk_path = out_dir / f"system_{idx}.ext4"
            c_start = run.start_block
            c_end = c_start + run.num_blocks
            while raw_idx < len(raw_runs) and raw_runs[raw_idx][0] + raw_runs[raw_idx][1] <= c_start:
                raw_idx += 1
            with chunk_path.open("wb") as cfh:
                cursor = c_start
                scan_idx = raw_idx
                while scan_idx < len(raw_runs):
                    r_start, r_len = raw_runs[scan_idx]
                    if r_start >= c_end:
                        break
                    r_end = r_start + r_len
                    seg_start = max(c_start, r_start)
                    seg_end = min(c_end, r_end)
                    if seg_start > cursor:
                        _write_zeros(cfh, (seg_start - cursor) * SECTOR_SIZE)
                    rfh.seek(seg_start * SECTOR_SIZE)
                    rem_bytes = (seg_end - seg_start) * SECTOR_SIZE
                    while rem_bytes > 0:
                        buf = rfh.read(min(rem_bytes, 4 * 1024 * 1024))
                        if not buf:
                            raise ValueError(f"Unexpected EOF reading {args.rootfs_img} at block {seg_start}")
                        cfh.write(buf)
                        rem_bytes -= len(buf)
                    cursor = seg_end
                    if r_end <= c_end:
                        raw_idx = scan_idx + 1
                    scan_idx += 1
                if cursor < c_end:
                    _write_zeros(cfh, (c_end - cursor) * SECTOR_SIZE)
                if cfh.tell() != run.num_blocks * SECTOR_SIZE:
                    raise AssertionError(
                        f"Chunk {chunk_path.name} byte length mismatch ({cfh.tell()} != {run.num_blocks * SECTOR_SIZE})"
                    )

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

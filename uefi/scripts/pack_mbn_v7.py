#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""
Standalone Qualcomm MBNv7 (Hash Table Segment v7) ELF64 packager.

Takes a linked AArch64 ELF64 image (e.g., qcs8550-el2-stub.elf @ 0x80000000)
and produces a standards-compliant MBNv7 signed ELF64 image with:
  - PHDR[0]: PT_NULL (flags 0x07000000) covering ELF header + PHDR table
  - PHDR[1]: PT_NULL (flags 0x02200000) Hash Table Segment v7 (SHA-384)
  - PHDR[2..N]: PT_LOAD segments aligned to 4 KiB

NOTE ON QCS8550 (KALAMA) SILICON ROOT OF TRUST (TME-L):
  On production QCS8550 silicon, TME-L (`ImageAuthPblUtils.cpp` @ 0x20440158)
  mandates Qualcomm SRoT Root CA 6 signature (`qti_sig` / `multiimgqti_a`) on
  `sw_id = 0x15` (`hyp_a`), even when OEM Secure Boot is disabled. Images
  packed without Qualcomm's private SRoT key are for offline audit, emulation,
  or unfused/debug silicon only.
"""

import argparse
import hashlib
import struct
from pathlib import Path

ELF_HDR_SIZE = 64
ELF_PHENT_SIZE = 56

PT_NULL = 0
PT_LOAD = 1

MI_PBT_ELF_PHDR_SEGMENT = 0x07000000
MI_PBT_HASH_SEGMENT = 0x02200000


def align_up(val: int, align: int) -> int:
    return (val + align - 1) & ~(align - 1)


def parse_elf64_load_segments(data: bytes):
    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        raise ValueError("Input is not a 64-bit little-endian ELF")
    (
        e_type,
        e_machine,
        e_version,
        e_entry,
        e_phoff,
        _e_shoff,
        e_flags,
        _e_ehsize,
        e_phentsize,
        e_phnum,
        _e_shentsize,
        _e_shnum,
        _e_shstrndx,
    ) = struct.unpack_from("<HHIQQQIHHHHHH", data, 16)

    loads = []
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align = (
            struct.unpack_from("<IIQQQQQQ", data, off)
        )
        if p_type == PT_LOAD and p_memsz > 0:
            seg_bytes = data[p_offset : p_offset + p_filesz]
            loads.append(
                {
                    "flags": p_flags,
                    "vaddr": p_vaddr,
                    "paddr": p_paddr,
                    "filesz": p_filesz,
                    "memsz": p_memsz,
                    "align": max(p_align, 0x1000),
                    "data": seg_bytes,
                }
            )
    if not loads:
        raise ValueError("No PT_LOAD segments found in ELF")
    return e_type, e_machine, e_version, e_entry, e_flags, loads


def build_mbn_v7(
    elf_bytes: bytes,
    sw_id: int,
    oem_id: int = 0,
    model_id: int = 0,
    secondary_sw_id: int = 0,
) -> bytes:
    e_type, e_machine, e_version, e_entry, e_flags, loads = parse_elf64_load_segments(
        elf_bytes
    )

    total_phdrs = 2 + len(loads)
    ehdr_and_phdrs_sz = ELF_HDR_SIZE + total_phdrs * ELF_PHENT_SIZE
    if ehdr_and_phdrs_sz > 0x1000:
        raise ValueError("Too many PHDRs to fit in first 4 KiB page")

    # MBNv7 Hash Table Segment layout (matching Qualcomm MBNv7 spec):
    #   - Header (60 bytes = 15 x uint32):
    #       [0] reserved = 0
    #       [1] version = 7
    #       [2] common_metadata_size = 0x18 (24 bytes)
    #       [3] qti_metadata_size = 0x0
    #       [4] oem_metadata_size = 0xe0 (224 bytes)
    #       [5] hash_table_size = total_phdrs * 48 (SHA-384 = 48 bytes/entry)
    #       [6] qti_sig_size = 0
    #       [7] qti_cert_chain_size = 0
    #       [8] oem_sig_size = 0
    #       [9] oem_cert_chain_size = 0
    common_meta_sz = 0x18
    qti_meta_sz = 0x0
    oem_meta_sz = 0xE0
    hash_entry_sz = 48  # SHA-384
    hash_tbl_sz = total_phdrs * hash_entry_sz
    hash_seg_filesz = 60 + common_meta_sz + qti_meta_sz + oem_meta_sz + hash_tbl_sz
    hash_seg_memsz = align_up(hash_seg_filesz, 0x1000)

    # Place hash segment right after the highest PT_LOAD segment in PA space
    max_load_end = max( align_up(seg["paddr"] + seg["memsz"], 0x1000) for seg in loads )
    hash_seg_pa = max_load_end
    hash_seg_off = 0x1000

    # Compute file offsets for PT_LOAD segments starting at 0x2000 (4 KiB aligned)
    cur_off = align_up(hash_seg_off + hash_seg_filesz, 0x1000)
    for seg in loads:
        seg["offset"] = cur_off
        cur_off = align_up(cur_off + seg["filesz"], 0x1000)

    # Assemble ELF64 Header + PHDRs (e_ident = 16 bytes + 48 bytes = 64 bytes)
    e_ident = struct.pack("<4sBBBBB7s", b"\x7fELF", 2, 1, 1, 0, 0, b"\x00" * 7)
    ehdr = e_ident + struct.pack(
        "<HHIQQQIHHHHHH",
        e_type,
        e_machine,
        e_version,
        e_entry,
        ELF_HDR_SIZE,
        0,
        e_flags,
        ELF_HDR_SIZE,
        ELF_PHENT_SIZE,
        total_phdrs,
        0,
        0,
        0,
    )

    phdrs = bytearray()
    # PHDR[0]: ELF + PHDR table descriptor
    phdrs += struct.pack(
        "<IIQQQQQQ",
        PT_NULL,
        MI_PBT_ELF_PHDR_SEGMENT,
        0,
        0,
        0,
        ehdr_and_phdrs_sz,
        0,
        0,
    )
    # PHDR[1]: Hash Table Segment v7
    phdrs += struct.pack(
        "<IIQQQQQQ",
        PT_NULL,
        MI_PBT_HASH_SEGMENT,
        hash_seg_off,
        hash_seg_pa,
        hash_seg_pa,
        hash_seg_filesz,
        hash_seg_memsz,
        0x1000,
    )
    # PHDR[2..]: PT_LOAD segments
    for seg in loads:
        phdrs += struct.pack(
            "<IIQQQQQQ",
            PT_LOAD,
            seg["flags"],
            seg["offset"],
            seg["vaddr"],
            seg["paddr"],
            seg["filesz"],
            seg["memsz"],
            seg["align"],
        )

    phdr0_bytes = ehdr + bytes(phdrs)
    assert len(phdr0_bytes) == ehdr_and_phdrs_sz

    # Build Hash Table Segment v7 header + metadata
    hash_hdr = struct.pack(
        "<15I",
        0,               # reserved
        7,               # header_vsn_num = 7 (MBNv7)
        common_meta_sz,  # common_metadata_size = 0x18
        qti_meta_sz,     # qti_metadata_size = 0
        oem_meta_sz,     # oem_metadata_size = 0xe0
        hash_tbl_sz,     # hash_table_size
        0,               # qti_signature_size
        0,               # qti_cert_chain_size
        0,               # oem_signature_size
        0,               # oem_cert_chain_size
        0, 0, 0, 0, 0,
    )
    # Common metadata v0.0: major=0, minor=0, hash_algo=3 (SHA-384), measurement_reg=0
    common_meta = struct.pack("<6I", 0, 0, 3, 0, 0, 0)

    # OEM metadata v0.0 (224 bytes): major=0, minor=0, sw_id, secondary_sw_id, oem_id, model_id...
    oem_meta = bytearray(oem_meta_sz)
    struct.pack_into("<6I", oem_meta, 0, 0, 0, sw_id, secondary_sw_id, oem_id, model_id)

    # Compute SHA-384 per PHDR:
    #   - PHDR[0]: SHA-384(ehdr + phdrs)
    #   - PHDR[1]: 48 zero bytes (hash segment itself)
    #   - PHDR[2..]: SHA-384(seg["data"])
    hashes = bytearray()
    hashes += hashlib.sha384(phdr0_bytes).digest()
    hashes += b"\x00" * hash_entry_sz
    for seg in loads:
        hashes += hashlib.sha384(seg["data"]).digest()

    hash_seg_bytes = hash_hdr + common_meta + bytes(oem_meta) + bytes(hashes)
    assert len(hash_seg_bytes) == hash_seg_filesz

    # Assemble final MBNv7 file image
    out = bytearray(cur_off)
    out[0:ehdr_and_phdrs_sz] = phdr0_bytes
    out[hash_seg_off : hash_seg_off + hash_seg_filesz] = hash_seg_bytes
    for seg in loads:
        off = seg["offset"]
        out[off : off + seg["filesz"]] = seg["data"]

    return bytes(out)


def main():
    parser = argparse.ArgumentParser(description="Pack ELF64 into Qualcomm MBNv7 image")
    parser.add_argument("--input", "-i", required=True, type=Path, help="Input ELF64 file")
    parser.add_argument("--output", "-o", required=True, type=Path, help="Output MBNv7 file")
    parser.add_argument(
        "--sw-id",
        type=lambda x: int(x, 0),
        default=0x15,
        help="Qualcomm software_id (default: 0x15 for QHEE/hyp_a; 0x09 for APPSBL/uefi_a)",
    )
    parser.add_argument("--oem-id", type=lambda x: int(x, 0), default=0x0)
    parser.add_argument("--model-id", type=lambda x: int(x, 0), default=0x0)
    args = parser.parse_args()

    elf_bytes = args.input.read_bytes()
    mbn_bytes = build_mbn_v7(
        elf_bytes,
        sw_id=args.sw_id,
        oem_id=args.oem_id,
        model_id=args.model_id,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(mbn_bytes)
    sha256 = hashlib.sha256(mbn_bytes).hexdigest()
    print(
        f"Packed MBNv7: {args.output} ({len(mbn_bytes)} bytes, sw_id=0x{args.sw_id:x}, sha256={sha256})"
    )


if __name__ == "__main__":
    main()

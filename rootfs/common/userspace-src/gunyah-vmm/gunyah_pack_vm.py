#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Pack an ARM64 Linux Guest (Image + optional initrd + guest.dtb) into a
Qualcomm PIL ELF32 + MBNv7 metadata header (.mdt) for Gunyah QTVM authentication.

Each PT_LOAD segment sets p_filesz == p_memsz (1 MiB aligned) and computes
SHA-384 over the zero-padded [0 .. p_memsz) buffer so TZ PIL authentication
succeeds over Gunyah's read-only SHM Bridge without triggering in-place BSS
zeroing writes.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import pathlib
import struct
import zlib

# Public X.509 DER test certificate chain (qtestsign root/attestation, zero private keys)
DEFAULT_QTESTSIGN_CERT_CHAIN_Z85 = (
    "eNozaGI2M2hiklvAzMTIxMTIaMDLxqnV5tH2nZeRkZuVwUDTUN1AlY05lIWZR66wJLW4pDgzPU8h"
    "KD+/RMHZUUFXwc8/RCHY1Tk0yNVAQZzXyNjAEAjBIEqC3xIIDI2MgcjU0tQyysDAUM9AB2KYKsIw"
    "xxIQM7EkMz8Pw8wmRiVkFzGyMjA3MfIzAMW5mJoYGRkuP+7PbKnMTU6b6tB9y7/5SsOV3QdsZs+r"
    "uGp9nldCzr/3q1Rkf+0CEwWLTalVNlPDlvjdZvyou5Rn4+45C9+K57G0qnE9l/q468S3x57lHbVx"
    "KTcvub122SHGuyw9Yp7nsne2Qd3MvvfXiR3wS5J3fhpsFNrdsLWw0Naia1Xiy6jkKskbE9+K2pzu"
    "ffPYyu0Qn5DQnd630nv2SfSaicvP+DHj17riby79P39FzJu6UXe3swYf67ZFUgvfPG9Rd9JTKGJS"
    "CMoU/Luz7MC+nN9797rIXNofGFnDl1ByPk8g90XDxnPc2Ut+B+etPJ7y74phea39rZfhO3c1T3r/"
    "3LR3osesD7yrc1eeaZqmwMvEzMjAuDjBIM6ABxiussKMjP9ZmAwYDPhAPH4Qj4WZib3BQBbE52MR"
    "YxHZYRj5ZM3tPk2VaWnMWxWnrwvIWPTTQB4krcwiYSDWIPJv4bw2PtfqBAXF6de77yjkvytbuxQt"
    "VTCDgr4wfxmjfn+VdMYME5aQCusPp3xcfRmzrAKqwt6pRz34URt9tOGQdejPdVqt4RPWqTC7BZ1b"
    "0c1/0KFCKS/5ddztZ53hO6dq7e6b1+33I8cwIIe/cOHSBSEt/z74Vz189sjBO+rBqYfPn+fuXneP"
    "7dyOy8ff79xe5e185kBihdvhw1ceyzmXPyjcFOV+6nlDnh1n4xZGQ9tXL5uWTtTQ27rpzZ0l4lv2"
    "CFsIuokdFnuXvexWonbQEffXTy9dMDdym9J3Y4rxx+AgixxOpz2G3+WnXTfa175WiJczzHQRN5ed"
    "V8uEO88/mwXf/HtdaFJVS4qvY4d5ZO8D1psxTJNyarub9no1hSbwhbO8+CXVZ9DELAJMh3/oknNI"
    "MIxQllmctrCenUMhuSXHOf6Dx+XTAktYXJ7Vdn+ve6N6k+ul2DL5SRqV+a/nrujgqvPjOSHJIs4X"
    "1vBrqUasx8vmpMmzupfWcrxuPOfkoWl1gtc0XNhxpbypWtfJ48eav3D5iUaxuEVOa50ueEf+9MaY"
    "uXs7DEQup6z0qK7X2XBaN/KaxpOHOp2hK03Dxe9ONLmXH6P9hEd5n7yZ3fZAx8/riy66zwwSXnlZ"
    "ZuIV57s61acP6p+aILGEVSnK07fxxtqqq0d7Tom+rJnu82HihPricye1Y/4tmvtgk/eekBo3/oRb"
    "UfkWmWU/Db90m9kFdDKH37ziErkxXap59uHUtZfkTro/WVH76zT7srMi0yN+QrKMq4GzgRA8y3AY"
    "sAEpJka0jMPEgpRxiM0XrfwqBzO3h6Qe5T75lNXe8fm/FfLWrP8/vU42W8w+8emRy08UzyswbmS8"
    "53xft0FDu+XTL7X2Q5dSPoZEbqnNv/y7xnzm5QXiG7+77jHbmJDTXsFy+Fzzgt/eaxNPbo2Tv/z3"
    "mee/qV/OJhdHHr/4cn3Fjez4tMzQT2dSw2oXyvq9eHiU3bvYf94Zz9vTvBRmlKdobFm/h5NvOoOo"
    "2bt97lqGT/qfMtdfV5rWEl/d8f2auNSFvBsvIwIWpje+fFh0uXGa1BQdrUf/FrX7a19Pk1/YwfK1"
    "SiR7E6cce9AnBy4x7utHZSSLU9xTvvOpzNC8PM9+d9Gs5+7aovnrlmy+npsy/cornflu6697nZXy"
    "/o8CAI63jwQ="
)

KERNEL_OFFSET = 0x00000000
INITRD_OFFSET = 0x02400000
DTB_OFFSET = 0x02800000
DTB_MEMSZ = 0x00100000
PIL_ALIGN = 0x00100000

PT_NULL = 0
PT_LOAD = 1

PHDR_FLAGS_HDR = 0x07000000
PHDR_FLAGS_HASH = 0x02200000
QCOM_MDT_RELOCATABLE = 0x08000000
PF_X = 0x1
PF_W = 0x2
PF_R = 0x4


def align_up(v: int, a: int) -> int:
    return (v + a - 1) & ~(a - 1)


def sha384_zero_padded(data: bytes, padded_len: int) -> bytes:
    if len(data) > padded_len:
        raise ValueError(f"Payload length 0x{len(data):x} > padded_len 0x{padded_len:x}")
    h = hashlib.sha384()
    h.update(data)
    rem = padded_len - len(data)
    if rem:
        zero_chunk = b"\x00" * min(rem, 0x100000)
        while rem > 0:
            step = min(rem, len(zero_chunk))
            h.update(memoryview(zero_chunk)[:step])
            rem -= step
    return h.digest()


def build_svm_mdt(
    img_bytes: bytes,
    initrd_bytes: bytes,
    dtb_bytes: bytes,
    cert_chain: bytes,
    sw_id: int,
) -> bytes:
    if len(img_bytes) < 64 or img_bytes[56:60] != b"ARM\x64":
        raise ValueError("Kernel file does not have a valid ARM64 Image header")
    arm64_img_sz = struct.unpack_from("<Q", img_bytes, 16)[0]
    img_memsz = align_up(max(len(img_bytes), arm64_img_sz), PIL_ALIGN)
    if KERNEL_OFFSET + img_memsz > INITRD_OFFSET:
        raise ValueError(f"Kernel memsz 0x{img_memsz:x} overlaps INITRD_OFFSET")

    initrd_memsz = align_up(max(len(initrd_bytes), 1), PIL_ALIGN)
    if INITRD_OFFSET + initrd_memsz > DTB_OFFSET:
        raise ValueError("Initrd memsz overlaps DTB_OFFSET")

    if dtb_bytes[:4] != b"\xd0\x0d\xfe\xed":
        raise ValueError("DTB does not start with FDT magic 0xd00dfeed")
    if len(dtb_bytes) > DTB_MEMSZ:
        raise ValueError("DTB exceeds DTB_MEMSZ")

    num_phdrs = 5
    ehdr_sz = 52 + num_phdrs * 32  # 212 bytes

    oem_meta = b"\x00" * 224
    sig = b"\xff" * 256
    hash_tbl_sz = num_phdrs * 48  # SHA-384
    total_after_40 = 224 + hash_tbl_sz + len(sig) + len(cert_chain)
    hash_seg_filesz = 64 + total_after_40
    hash_seg_memsz = align_up(hash_seg_filesz, 0x1000)
    hash_addr = align_up(DTB_OFFSET + DTB_MEMSZ, 0x1000)

    off_hash = 0x1000
    off_kernel = align_up(off_hash + hash_seg_filesz, 0x1000)
    off_initrd = align_up(off_kernel + img_memsz, 0x1000)
    off_dtb = align_up(off_initrd + initrd_memsz, 0x1000)

    e_ident = b"\x7fELF\x01\x01\x01\x00\x00" + b"\x00" * 7
    ehdr = e_ident + struct.pack(
        "<HHIIIIIHHHHHH",
        2,              # ET_EXEC
        183,            # EM_AARCH64
        1,
        KERNEL_OFFSET,
        52,
        0,
        0,
        52,
        32,
        num_phdrs,
        0,
        0,
        0,
    )

    phdrs = b"".join([
        struct.pack("<8I", PT_NULL, 0, 0, 0, ehdr_sz, 0, PHDR_FLAGS_HDR, 0),
        struct.pack("<8I", PT_NULL, off_hash, hash_addr, hash_addr,
                    hash_seg_filesz, hash_seg_memsz, PHDR_FLAGS_HASH, 0x1000),
        struct.pack("<8I", PT_LOAD, off_kernel, KERNEL_OFFSET, KERNEL_OFFSET,
                    img_memsz, img_memsz,
                    QCOM_MDT_RELOCATABLE | PF_R | PF_W | PF_X, PIL_ALIGN),
        struct.pack("<8I", PT_LOAD, off_initrd, INITRD_OFFSET, INITRD_OFFSET,
                    initrd_memsz, initrd_memsz,
                    QCOM_MDT_RELOCATABLE | PF_R | PF_W, PIL_ALIGN),
        struct.pack("<8I", PT_LOAD, off_dtb, DTB_OFFSET, DTB_OFFSET,
                    DTB_MEMSZ, DTB_MEMSZ,
                    QCOM_MDT_RELOCATABLE | PF_R | PF_W, PIL_ALIGN),
    ])
    ehdr_and_phdrs = ehdr + phdrs
    assert len(ehdr_and_phdrs) == ehdr_sz

    hashes = [
        hashlib.sha384(ehdr_and_phdrs).digest(),
        b"\x00" * 48,
        sha384_zero_padded(img_bytes, img_memsz),
        sha384_zero_padded(initrd_bytes, initrd_memsz),
        sha384_zero_padded(dtb_bytes, DTB_MEMSZ),
    ]

    mbn_hdr16 = struct.pack(
        "<16I",
        0,                  # image_id
        7,                  # version = MBNv7
        24,                 # common_metadata_size
        0,                  # qti_metadata_size
        len(oem_meta),      # oem_metadata_size = 224
        hash_tbl_sz,        # hash_table_size = 240
        0,                  # qti_sig_size
        0,                  # qti_cert_chain_size
        len(sig),           # oem_sig_size = 256
        len(cert_chain),    # oem_cert_chain_size
        0,                  # common_metadata_major_version
        0,                  # common_metadata_minor_version
        sw_id,              # software_id (0x4c = OEM-VM, 0x2f = MLVM)
        0,                  # secondary_software_id
        3,                  # hash_table_algorithm = SHA384
        0,                  # measurement_register_target
    )

    hash_seg = mbn_hdr16 + oem_meta + b"".join(hashes) + sig + cert_chain
    assert len(hash_seg) == hash_seg_filesz

    mdt = ehdr_and_phdrs + hash_seg
    pad = align_up(len(mdt), 0x1000) - len(mdt)
    return mdt + (b"\x00" * pad)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dump-cert-chain", type=pathlib.Path, help="Write built-in public DER cert chain to path and exit")
    ap.add_argument("--kernel", type=pathlib.Path, help="ARM64 Image path")
    ap.add_argument("--initrd", type=pathlib.Path, help="Guest initramfs path")
    ap.add_argument("--dtb", type=pathlib.Path, help="Compiled Guest DTB path")
    ap.add_argument("--cert-chain", type=pathlib.Path, help="OEM/test DER cert chain blob (optional)")
    ap.add_argument("--sw-id", type=lambda x: int(x, 0), default=0x4C, help="MBNv7 software_id (default: 0x4c)")
    ap.add_argument("-o", "--output", type=pathlib.Path, help="Output .mdt metadata file")
    args = ap.parse_args()

    default_cert = zlib.decompress(base64.b64decode(DEFAULT_QTESTSIGN_CERT_CHAIN_Z85))
    if args.dump_cert_chain:
        args.dump_cert_chain.parent.mkdir(parents=True, exist_ok=True)
        args.dump_cert_chain.write_bytes(default_cert)
        return 0
    if not (args.kernel and args.initrd and args.dtb and args.output):
        ap.error("--kernel, --initrd, --dtb, and --output are required unless --dump-cert-chain is used")

    cert_bytes = args.cert_chain.read_bytes() if (args.cert_chain and args.cert_chain.exists()) else default_cert
    mdt = build_svm_mdt(
        args.kernel.read_bytes(),
        args.initrd.read_bytes(),
        args.dtb.read_bytes(),
        cert_bytes,
        args.sw_id,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(mdt)
    print(f"Generated {args.output}: {len(mdt)} bytes (sw_id=0x{args.sw_id:x})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

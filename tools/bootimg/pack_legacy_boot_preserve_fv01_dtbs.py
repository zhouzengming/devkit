#!/usr/bin/env python3
"""Build a *candidate* legacy Android boot image without touching a device.

FV01's Ubuntu boot partition uses an Android v0 header whose kernel payload is
the gzip-compressed arm64 Image followed by fourteen base DTBs.  This helper
replaces only the gzip stream, preserves the vendor DTB selection payload,
keeps the original cmdline/header fields, and pads to the original partition
size. The optional raw form pads the Image to its declared runtime image_size
before appending DTBs. It deliberately does not access a device.

The vendor header ID is preserved.  The source image uses a non-standard ID
that does not equal the usual mkbootimg SHA-1 calculation, so recomputing it
would be less conservative until the ABL verification behavior is known.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import struct
import zlib
from pathlib import Path


ANDROID_MAGIC = b"ANDROID!"
FDT_MAGIC = b"\xd0\x0d\xfe\xed"


def align(value: int, page: int) -> int:
    return (value + page - 1) // page * page


def scan_fdt_sizes(blob: bytes) -> list[int]:
    """Return contiguous FDT totals from the beginning of *blob*."""
    sizes: list[int] = []
    off = 0
    while off < len(blob):
        if blob[off : off + 4] != FDT_MAGIC:
            raise ValueError(f"non-FDT byte at trailing payload offset {off}")
        if off + 8 > len(blob):
            raise ValueError("truncated FDT header")
        total = struct.unpack_from(">I", blob, off + 4)[0]
        if total < 40 or off + total > len(blob):
            raise ValueError(f"invalid FDT total size {total} at offset {off}")
        sizes.append(total)
        off += total
    return sizes


def gzip_boundary(payload: bytes) -> int:
    dec = zlib.decompressobj(31)
    dec.decompress(payload)
    dec.flush()
    if not dec.eof:
        raise ValueError("source kernel payload is not a complete gzip stream")
    return len(payload) - len(dec.unused_data)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-boot", type=Path, required=True)
    ap.add_argument("--image", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--manifest", type=Path)
    ap.add_argument("--format", choices=("gzip", "raw"), default="gzip",
                    help="raw is an ABL load-offset diagnostic, not a full port")
    args = ap.parse_args()

    base = args.base_boot.read_bytes()
    if not base.startswith(ANDROID_MAGIC):
        raise SystemExit("base image is not an Android legacy boot image")

    kernel_size, kernel_addr, ramdisk_size, ramdisk_addr, second_size, second_addr, tags_addr, page = struct.unpack_from(
        "<8I", base, 8
    )
    if page == 0 or page > 1 << 20:
        raise SystemExit(f"unsupported page size {page}")
    if len(base) < page + kernel_size:
        raise SystemExit("base image is shorter than its kernel_size")

    old_payload = base[page : page + kernel_size]
    consumed = gzip_boundary(old_payload)
    trailing = old_payload[consumed:]
    dtb_sizes = scan_fdt_sizes(trailing)

    image = args.image.read_bytes()
    if image[56:60] != b"ARM\x64":
        raise SystemExit("replacement is not an arm64 Image")
    text_offset, image_size, flags = struct.unpack_from("<QQQ", image, 8)
    if not image_size or image_size < len(image):
        raise SystemExit("unsupported arm64 Image size")
    encoded = (gzip.compress(image, compresslevel=9, mtime=0) if args.format == "gzip"
               else image.ljust(image_size, b"\0"))
    new_kernel_size = len(encoded) + len(trailing)
    kernel_padded = align(new_kernel_size, page)
    ramdisk_padded = align(ramdisk_size, page)
    second_padded = align(second_size, page)
    used = page + kernel_padded + ramdisk_padded + second_padded
    if used > len(base):
        raise SystemExit(f"candidate exceeds source partition: {used} > {len(base)}")

    header = bytearray(base[:page])
    struct.pack_into("<I", header, 8, new_kernel_size)
    # Preserve all other header fields, including the vendor ID and cmdline.
    output = bytearray()
    output += header
    output += encoded + trailing
    output += b"\0" * (kernel_padded - new_kernel_size)
    ramdisk_off = page + align(kernel_size, page)
    if ramdisk_size:
        output += base[ramdisk_off : ramdisk_off + ramdisk_size]
        output += b"\0" * (ramdisk_padded - ramdisk_size)
    second_off = ramdisk_off + ramdisk_padded
    if second_size:
        output += base[second_off : second_off + second_size]
        output += b"\0" * (second_padded - second_size)
    output += b"\0" * (len(base) - len(output))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(output)

    manifest = {
        "base_boot": str(args.base_boot),
        "base_sha256": hashlib.sha256(base).hexdigest(),
        "image": str(args.image),
        "image_sha256": hashlib.sha256(image).hexdigest(),
        "output": str(args.output),
        "output_sha256": hashlib.sha256(output).hexdigest(),
        "partition_size": len(base),
        "page_size": page,
        "old_kernel_size": kernel_size,
        "new_kernel_size": new_kernel_size,
        "old_gzip_size": consumed,
        "format": args.format,
        "new_gzip_size": len(encoded) if args.format == "gzip" else None,
        "new_image_payload_size": len(encoded),
        "raw_image_padding": len(encoded) - len(image) if args.format == "raw" else 0,
        "arm64_header": {"text_offset": hex(text_offset), "image_size": image_size,
                         "flags": hex(flags)},
        "legacy_header_addresses": {"kernel": hex(kernel_addr), "ramdisk": hex(ramdisk_addr),
                                    "second": hex(second_addr), "tags": hex(tags_addr)},
        "preserved_trailing_dtb_bytes": len(trailing),
        "preserved_dtb_count": len(dtb_sizes),
        "preserved_dtb_sizes": dtb_sizes,
        "header_id_preserved": base[576:608].hex(),
        "status": "CANDIDATE_ONLY_DO_NOT_BOOT_OR_FLASH",
    }
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

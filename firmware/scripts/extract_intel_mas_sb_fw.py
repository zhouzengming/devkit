#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Extract signed Intel Optane Stony Beach (M10 / 800P / Memory) firmware images
from Intel MAS CLI Linux (.deb) or Windows (.dll) packages.

Verified against Intel MAS CLI 2.5.0:
  - firmware_module_sb.so / firmware_module_sb.dll
  - Lookup function @ 0x4c0c0 in firmware_module_sb.so:
      * K3110310          : file 0x4b1020, size 0x84000 (540,672 bytes)
      * K4110440_005_1Die : file 0x422020, size 0x8f000 (585,728 bytes)
      * K5110440_003_1Die : file 0x393020, size 0x8f000 (585,728 bytes)
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import pathlib
import struct
import tarfile
import zipfile

BLOBS = (
    {
        "key": "K4110440_005_1Die",
        "filename": "INTEL_Optane_M10_K4110440-005_1Die.bin",
        "fw_rev": "K4110440",
        "efli_tag": b"K4110440-005",
        "size": 0x8F000,
        "expected_sha256": "daa7a49e37930aebcda20311b08537d13fa1a1a1937c30d30c5e715cc73339d2",
    },
    {
        "key": "K5110440_003_1Die",
        "filename": "INTEL_Optane_800P_K5110440-003_1Die.bin",
        "fw_rev": "K5110440",
        "efli_tag": b"K5110440-003",
        "size": 0x8F000,
        "expected_sha256": "96d868398d0fe35d20095e032c82cac785adc81a1de92f4b4206e5ca2d0ead90",
    },
    {
        "key": "K3110310",
        "filename": "INTEL_Optane_Mem_K3110310-000.bin",
        "fw_rev": "K3110310",
        "efli_tag": b"K3110310-000",
        "size": 0x84000,
        "expected_sha256": "833c327a3a966267a303350905dfa885780bbbbe9a3eb9a3dadd1c1c699014ff",
    },
)


def load_sb_module_from_deb_bytes(deb_bytes: bytes) -> bytes:
    if deb_bytes[:8] != b"!<arch>\n":
        raise ValueError("Invalid .deb (ar) header")
    pos = 8
    while pos < len(deb_bytes):
        hdr = deb_bytes[pos : pos + 60]
        if len(hdr) < 60:
            break
        name = hdr[:16].decode("ascii", "ignore").strip().rstrip("/")
        size = int(hdr[48:58].decode("ascii").strip())
        body = deb_bytes[pos + 60 : pos + 60 + size]
        if name.startswith("data.tar"):
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as tf:
                for member in tf.getmembers():
                    if member.name.endswith("firmware_module_sb.so"):
                        f = tf.extractfile(member)
                        if f is None:
                            raise RuntimeError("Cannot read firmware_module_sb.so")
                        return f.read()
        pos += 60 + size + (size % 2)
    raise FileNotFoundError("firmware_module_sb.so not found in .deb")


def load_sb_module(input_path: pathlib.Path) -> bytes:
    suffix = input_path.suffix.lower()
    if suffix in (".so", ".dll"):
        return input_path.read_bytes()
    if suffix == ".deb":
        return load_sb_module_from_deb_bytes(input_path.read_bytes())
    if suffix == ".zip":
        with zipfile.ZipFile(input_path) as zf:
            for name in zf.namelist():
                if name.endswith("_amd64.deb") or name.endswith(".deb"):
                    return load_sb_module_from_deb_bytes(zf.read(name))
    raise ValueError(f"Unsupported input format: {input_path}")


def extract_blobs(module_bytes: bytes, out_dir: pathlib.Path) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for spec in BLOBS:
        tag_pos = module_bytes.find(spec["efli_tag"])
        if tag_pos < 0:
            raise RuntimeError(f"EFLI tag {spec['efli_tag']!r} not found")
        # EFLI tag sits at +0x298 from start of Intel CSS type-6 signed header
        css_start = tag_pos - 0x298
        hdr_type, hdr_len, hdr_ver, _, vendor = struct.unpack_from("<IIIII", module_bytes, css_start)
        if (hdr_type, hdr_len, hdr_ver, vendor) != (6, 0xA1, 0x10000, 0x8086):
            raise RuntimeError(f"Unexpected CSS header at 0x{css_start:x}")
        blob = module_bytes[css_start : css_start + spec["size"]]
        sha256 = hashlib.sha256(blob).hexdigest()
        if sha256 != spec["expected_sha256"]:
            raise RuntimeError(
                f"SHA-256 mismatch for {spec['key']}: got {sha256}, expected {spec['expected_sha256']}"
            )
        out_file = out_dir / spec["filename"]
        out_file.write_bytes(blob)
        results.append(
            {
                "key": spec["key"],
                "file": spec["filename"],
                "fw_rev": spec["fw_rev"],
                "size_bytes": spec["size"],
                "sha256": sha256,
            }
        )
    (out_dir / "SHA256SUMS.txt").write_text(
        "".join(f"{r['sha256']}  {r['file']}\n" for r in results), encoding="utf-8"
    )
    (out_dir / "manifest.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", type=pathlib.Path, help="Path to Intel_MAS_CLI_Tool_Linux_*.zip, .deb, or firmware_module_sb.{so,dll}")
    ap.add_argument(
        "-o",
        "--output-dir",
        type=pathlib.Path,
        default=pathlib.Path("firmware/staging/fv04/optane"),
        help="Destination directory for extracted firmware binaries",
    )
    args = ap.parse_args()
    mod = load_sb_module(args.input)
    res = extract_blobs(mod, args.output_dir)
    for r in res:
        print(f"{r['file']}: {r['size_bytes']} bytes, sha256={r['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

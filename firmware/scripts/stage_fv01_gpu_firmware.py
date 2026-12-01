#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Stage FV01 (QCS6490 / Adreno 643) GPU firmwares and verify ELF32 PT_LOAD segments.

Supports pulling read-only from a live FV01 board over SSH (--host) or ADB (--adb),
or staging from a local firmware directory (--source-dir /lib/firmware) into
firmware/staging/fv01/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
GPU_FILES = [
    ("a660_sqe.fw", "qcom/a660_sqe.fw"),
    ("a660_gmu.bin", "qcom/a660_gmu.bin"),
    ("a660_zap.elf", "qcom/fv01/a660_zap.elf"),
]


def fetch_remote_file_ssh(host: str, user: str, remote_path: str, timeout: int) -> bytes:
    target = f"{user}@{host}" if user else host
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, f"cat {remote_path}"],
        capture_output=True,
        timeout=timeout,
        check=True,
    )
    return proc.stdout


def fetch_remote_file_adb(adb_bin: str, serial: str, remote_path: str, dst: Path, timeout: int) -> bytes:
    cmd = [adb_bin]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["pull", remote_path, str(dst)])
    subprocess.run(cmd, capture_output=True, timeout=timeout, check=True)
    return dst.read_bytes()


def verify_zap_elf32(data: bytes) -> list[dict[str, int]]:
    if data[:4] != b"\x7fELF" or data[4] != 1 or data[5] != 1:
        raise ValueError("a660_zap.elf is not a little-endian ELF32 image")
    phoff = struct.unpack_from("<I", data, 28)[0]
    phentsize, phnum = struct.unpack_from("<HH", data, 42)
    segments: list[dict[str, int]] = []
    for index in range(phnum):
        ptype, offset, _vaddr, paddr, filesz, memsz, flags, _align = struct.unpack_from(
            "<8I", data, phoff + index * phentsize
        )
        if ptype == 1:
            if offset + filesz > len(data):
                raise ValueError("ZAP ELF references external split .bXX segments; squash into .mbn/.elf first")
            segments.append({"paddr": paddr, "filesz": filesz, "memsz": memsz, "flags": flags})
    return segments


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", help="SSH host/IP of live FV01 board")
    ap.add_argument("--user", default="ubuntu", help="SSH user (default: ubuntu)")
    ap.add_argument("--adb", action="store_true", help="Pull over ADB instead of SSH/local")
    ap.add_argument("--serial", default="", help="Optional ADB device serial")
    ap.add_argument(
        "--source-dir",
        type=Path,
        default=Path("/lib/firmware"),
        help="Source firmware directory on board or extracted rootfs (default: /lib/firmware)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=REPO_ROOT / "firmware" / "staging" / "fv01",
        help="Output staging directory (default: firmware/staging/fv01)",
    )
    ap.add_argument(
        "--manifest",
        type=Path,
        help="Optional output path for JSON staging manifest",
    )
    ap.add_argument("--timeout", type=int, default=30, help="Per-file transfer timeout in seconds")
    args = ap.parse_args()

    out_dir: Path = args.out_dir
    records: list[dict[str, Any]] = []
    adb_bin = shutil.which("adb") or "adb"

    for name, relative in GPU_FILES:
        remote_candidates = [
            f"{args.source_dir.as_posix().rstrip('/')}/{name}",
            f"{args.source_dir.as_posix().rstrip('/')}/qcom/{name}",
            f"{args.source_dir.as_posix().rstrip('/')}/{relative}",
        ]
        target = out_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data: bytes | None = None
        used_src = ""

        if args.host:
            for cand in remote_candidates:
                try:
                    data = fetch_remote_file_ssh(args.host, args.user, cand, args.timeout)
                    used_src = f"{args.user}@{args.host}:{cand}"
                    break
                except subprocess.SubprocessError:
                    continue
        elif args.adb:
            for cand in remote_candidates:
                try:
                    data = fetch_remote_file_adb(adb_bin, args.serial, cand, target, args.timeout)
                    used_src = f"adb:{cand}"
                    break
                except subprocess.SubprocessError:
                    continue
        else:
            for cand in remote_candidates:
                p = Path(cand)
                if p.is_file():
                    data = p.read_bytes()
                    used_src = str(p)
                    break

        if data is None:
            raise SystemExit(f"ERROR: firmware {name!r} not found in {remote_candidates}")

        digest = hashlib.sha256(data).hexdigest()
        target.write_bytes(data)
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"SHA-256 verification failed after writing {target}")
        records.append(
            {
                "source": used_src,
                "staged": relative,
                "bytes": len(data),
                "sha256": digest,
            }
        )

    zap_data = (out_dir / "qcom/fv01/a660_zap.elf").read_bytes()
    segments = verify_zap_elf32(zap_data)
    manifest = {
        "board": "fv01",
        "staging_dir": str(out_dir),
        "files": records,
        "zap_elf32_load_segments": segments,
    }
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

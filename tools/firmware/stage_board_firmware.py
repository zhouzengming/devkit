#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Unified proprietary & board-tailored firmware stager for FV01 (QCS6490) and FV04 / RhinoPi-X1 (QCS8550).

Produces a clean, deterministic `/lib/firmware/` drop-in overlay under
`firmware/staging/<board>/` and a matching SHA-256 manifest at
`firmware/manifests/<board>-firmware-staging.json`.

Supported extraction modes:
  1. Live SSH mode (`--host <board-ip> [--user <user>]`):
     Streams raw firmwares read-only from a running factory board (`/firmware/image`,
     `/bt_firmware/image`, `/lib/firmware`, and `qupfw_a`) over a single tar pipe.
  2. Offline backup mode (`--from-backup [--backup-dir <dir>]`):
     Extracts firmwares directly from read-only partition backups in
     `resources/<board>/recovery/` (parsing FAT16 `modem_a.bin` / `bluetooth_a.bin`,
     `qupfw_a.bin`, and baseline rootfs firmware archives).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
from typing import Any
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

from setup_env import fetch_bytes_with_proxy, normalize_proxy_url, verify_proxy_reachable  # noqa: E402

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_END = 9

ATH_BOARD_MAGIC_11K = b"QCA-ATH11K-BOARD\x00\x00\x00\x00"
ATH_BOARD_MAGIC_12K = b"QCA-ATH12K-BOARD\x00\x00\x00\x00"
ATH_BD_IE_BOARD = 0
ATH_BD_IE_BOARD_NAME = 0
ATH_BD_IE_BOARD_DATA = 1

LINUX_FIRMWARE_PLAIN = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain"


def align(val: int, boundary: int) -> int:
    return (val + boundary - 1) // boundary * boundary


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch_upstream_or_cached(rel_url: str, local_candidates: list[Path], *, proxy: str = "") -> tuple[bytes, str]:
    for cand in local_candidates:
        if cand.is_file():
            return cand.read_bytes(), f"cached:{cand.relative_to(REPO_ROOT).as_posix() if cand.is_relative_to(REPO_ROOT) else cand}"
    url = f"{LINUX_FIRMWARE_PLAIN}/{rel_url}"
    return fetch_bytes_with_proxy(url, proxy=proxy, timeout=180.0), url


# ---------------------------------------------------------------------------
# Pure-Python ELF / PIL (.mdt + .bXX -> .mbn) Helpers
# ---------------------------------------------------------------------------


def parse_elf_phdrs(blob: bytes) -> list[dict[str, int]]:
    if blob[:4] != b"\x7fELF":
        raise ValueError("not an ELF header")
    ei_class = blob[4]
    segs: list[dict[str, int]] = []
    if ei_class == 1:
        e_phoff = struct.unpack_from("<I", blob, 28)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", blob, 42)
        for i in range(e_phnum):
            p_type, p_offset, _vaddr, p_paddr, p_filesz, p_memsz, p_flags, _align = struct.unpack_from(
                "<8I", blob, e_phoff + i * e_phentsize
            )
            segs.append(
                {
                    "index": i,
                    "type": p_type,
                    "offset": p_offset,
                    "paddr": p_paddr,
                    "filesz": p_filesz,
                    "memsz": p_memsz,
                    "flags": p_flags,
                }
            )
    elif ei_class == 2:
        e_phoff = struct.unpack_from("<Q", blob, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", blob, 54)
        for i in range(e_phnum):
            p_type, p_flags, p_offset, _vaddr, p_paddr, p_filesz, p_memsz, _align = struct.unpack_from(
                "<IIQQQQQQ", blob, e_phoff + i * e_phentsize
            )
            segs.append(
                {
                    "index": i,
                    "type": p_type,
                    "offset": p_offset,
                    "paddr": p_paddr,
                    "filesz": p_filesz,
                    "memsz": p_memsz,
                    "flags": p_flags,
                }
            )
    else:
        raise ValueError(f"unsupported ELF class {ei_class}")
    return segs


def squash_mdt(mdt: bytes, b_segments: dict[int, bytes]) -> bytes:
    segs = parse_elf_phdrs(mdt)
    total_len = max((s["offset"] + s["filesz"] for s in segs), default=len(mdt))
    out = bytearray(total_len)
    mdt_off = 0
    for s in segs:
        idx = s["index"]
        fsz = s["filesz"]
        if fsz == 0:
            continue
        payload = b_segments[idx] if idx in b_segments else mdt[mdt_off : mdt_off + fsz]
        if len(payload) != fsz:
            raise ValueError(f"PIL segment {idx} size mismatch: got {len(payload)}, expected {fsz}")
        out[s["offset"] : s["offset"] + fsz] = payload
        mdt_off += fsz
    return bytes(out)


def verify_single_file_elf(blob: bytes) -> bool:
    segs = parse_elf_phdrs(blob)
    for s in segs:
        if s["filesz"] > 0 and s["offset"] + s["filesz"] > len(blob):
            raise ValueError(f"ELF segment {s['index']} extends past EOF ({s['offset'] + s['filesz']} > {len(blob)})")
    return True


def trim_partition_elf(part_bytes: bytes) -> bytes:
    segs = parse_elf_phdrs(part_bytes)
    elf_end = max(s["offset"] + s["filesz"] for s in segs)
    trimmed = part_bytes[:elf_end]
    verify_single_file_elf(trimmed)
    return trimmed


# ---------------------------------------------------------------------------
# Pure-Python Read-Only FAT16 Image Reader (for modem_a.bin / bluetooth_a.bin)
# ---------------------------------------------------------------------------


def read_fat16_image(img_path: Path) -> dict[str, bytes]:
    data = img_path.read_bytes()
    bps, spc, rsvd, nfats, root_ent, _tot16, _media, spf16 = struct.unpack_from("<HBHBHHBH", data, 11)
    if spf16 == 0 or root_ent == 0:
        raise ValueError(f"{img_path} is not a FAT16 filesystem image")
    fat_off = rsvd * bps
    fat_bytes = spf16 * bps
    fat = struct.unpack_from(f"<{fat_bytes // 2}H", data, fat_off)
    root_off = fat_off + nfats * fat_bytes
    root_bytes = root_ent * 32
    data_off = root_off + root_bytes
    cluster_size = spc * bps

    def read_chain(start_cluster: int, size: int | None = None) -> bytes:
        if start_cluster < 2:
            return b""
        out = bytearray()
        cur = start_cluster
        visited: set[int] = set()
        while 2 <= cur < 0xFFF8:
            if cur in visited:
                raise ValueError(f"FAT cluster loop in {img_path}")
            visited.add(cur)
            off = data_off + (cur - 2) * cluster_size
            out.extend(data[off : off + cluster_size])
            if size is not None and len(out) >= size:
                return bytes(out[:size])
            cur = fat[cur]
        return bytes(out[:size] if size is not None else out)

    files: dict[str, bytes] = {}

    def parse_dir(dir_bytes: bytes, prefix: str) -> None:
        lfn_parts: list[tuple[int, str]] = []
        for off in range(0, len(dir_bytes), 32):
            ent = dir_bytes[off : off + 32]
            if len(ent) < 32 or ent[0] == 0x00:
                break
            if ent[0] == 0xE5:
                lfn_parts.clear()
                continue
            attr = ent[11]
            if attr == 0x0F:
                seq = ent[0] & 0x1F
                raw_chars = ent[1:11] + ent[14:26] + ent[28:32]
                chars = raw_chars.decode("utf-16-le", errors="replace").split("\x00", 1)[0].split("\uffff", 1)[0]
                lfn_parts.append((seq, chars))
                continue
            if attr & 0x08:
                lfn_parts.clear()
                continue
            if lfn_parts:
                name = "".join(part for _, part in sorted(lfn_parts, key=lambda x: x[0]))
                lfn_parts.clear()
            else:
                stem = ent[0:8].decode("ascii", errors="replace").rstrip(" ")
                ext = ent[8:11].decode("ascii", errors="replace").rstrip(" ")
                nt_res = ent[12]
                if nt_res & 0x08:
                    stem = stem.lower()
                if nt_res & 0x10:
                    ext = ext.lower()
                name = f"{stem}.{ext}" if ext else stem
            if name in (".", ".."):
                continue
            clus = struct.unpack_from("<H", ent, 26)[0]
            fsize = struct.unpack_from("<I", ent, 28)[0]
            full_path = f"{prefix}/{name}" if prefix else name
            if attr & 0x10:
                parse_dir(read_chain(clus), full_path)
            else:
                files[full_path] = read_chain(clus, fsize)

    parse_dir(data[root_off : root_off + root_bytes], "")
    return files


# ---------------------------------------------------------------------------
# Qualcomm ath12k board-2.bin Parser & Builder
# ---------------------------------------------------------------------------


def parse_ath_board2(blob: bytes, magic: bytes) -> tuple[dict[str, bytes], list[tuple[int, bytes]]]:
    if not blob.startswith(magic[:16]):
        raise ValueError("invalid ath11k/ath12k board-2.bin magic")
    pos = len(magic)
    board_entries: dict[str, bytes] = {}
    other_ies: list[tuple[int, bytes]] = []
    while pos + 8 <= len(blob):
        ie_id, ie_len = struct.unpack_from("<II", blob, pos)
        pos += 8
        ie_payload = blob[pos : pos + ie_len]
        pos = align(pos + ie_len, 4)
        if ie_id == ATH_BD_IE_BOARD:
            sub = 0
            cur_name: str | None = None
            cur_data: bytes | None = None
            while sub + 8 <= len(ie_payload):
                sid, slen = struct.unpack_from("<II", ie_payload, sub)
                sub += 8
                sval = ie_payload[sub : sub + slen]
                sub = align(sub + slen, 4)
                if sid == ATH_BD_IE_BOARD_NAME:
                    cur_name = sval.rstrip(b"\x00").decode("ascii", errors="replace")
                elif sid == ATH_BD_IE_BOARD_DATA:
                    cur_data = sval
                    if cur_name is not None:
                        board_entries[cur_name] = cur_data
                        cur_name = None
                        cur_data = None
        else:
            other_ies.append((ie_id, ie_payload))
    return board_entries, other_ies


def build_ath_board2(entries: dict[str, bytes], other_ies: list[tuple[int, bytes]], magic: bytes) -> bytes:
    board_buf = bytearray()
    for name in sorted(entries):
        nb = name.encode("ascii")
        data = entries[name]
        board_buf.extend(struct.pack("<II", ATH_BD_IE_BOARD_NAME, len(nb)))
        board_buf.extend(nb)
        board_buf.extend(b"\x00" * (align(len(nb), 4) - len(nb)))
        board_buf.extend(struct.pack("<II", ATH_BD_IE_BOARD_DATA, len(data)))
        board_buf.extend(data)
        board_buf.extend(b"\x00" * (align(len(data), 4) - len(data)))

    out = bytearray(magic)
    out.extend(struct.pack("<II", ATH_BD_IE_BOARD, len(board_buf)))
    out.extend(board_buf)
    out.extend(b"\x00" * (align(len(board_buf), 4) - len(board_buf)))
    for ie_id, ie_payload in other_ies:
        out.extend(struct.pack("<II", ie_id, len(ie_payload)))
        out.extend(ie_payload)
        out.extend(b"\x00" * (align(len(ie_payload), 4) - len(ie_payload)))
    return bytes(out)


# ---------------------------------------------------------------------------
# SSH Tar Stream Helper
# ---------------------------------------------------------------------------


def _tar_bytes_to_mem_fs(raw_tar: bytes) -> dict[str, bytes]:
    mem_fs: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
        for member in tf.getmembers():
            if member.isfile():
                fobj = tf.extractfile(member)
                if fobj is not None:
                    mem_fs["/" + member.name.lstrip("./")] = fobj.read()
    return mem_fs


def pull_ssh_tar_to_mem(host: str, user: str, ssh_key: str | None, remote_script: str, timeout: int = 180) -> dict[str, bytes]:
    ssh_cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "ConnectTimeout=10",
    ]
    if ssh_key:
        ssh_cmd.extend(["-i", ssh_key])
    target = f"{user}@{host}" if user else host
    ssh_cmd.extend([target, f"timeout {timeout}s bash -s"])

    proc = subprocess.run(
        ssh_cmd,
        input=remote_script.encode("utf-8"),
        capture_output=True,
        timeout=timeout + 20,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SSH firmware tar failed: {proc.stderr.decode('utf-8', errors='replace')}")
    return _tar_bytes_to_mem_fs(proc.stdout)


def pull_adb_tar_to_mem(adb_serial: str, sudo_pass: str, remote_script: str, timeout: int = 180) -> dict[str, bytes]:
    import base64
    import shlex
    import tempfile

    r_dev = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10, check=True)
    serials = [
        ln.split()[0]
        for ln in r_dev.stdout.splitlines()
        if len(ln.split()) >= 2 and ln.split()[1] == "device"
    ]
    if adb_serial:
        if adb_serial not in serials:
            raise RuntimeError(f"ADB device {adb_serial!r} is not online (connected: {serials})")
        serial = adb_serial
    elif not serials:
        raise RuntimeError("No online ADB device detected for --adb firmware extraction.")
    elif len(serials) > 1:
        raise RuntimeError(f"Multiple ADB devices attached ({serials}); pass --adb-serial <serial> explicitly.")
    else:
        serial = serials[0]

    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from setup_env import ensure_adb_root

    ensure_adb_root(serial)

    # Use ADB SYNC (`adb pull`) rather than `adb exec-out` because Debian/Ubuntu adbd allocates a PTY on shell channels.
    b64 = base64.b64encode(remote_script.encode("utf-8")).decode("ascii")
    qpass = shlex.quote(sudo_pass)
    build_tar_cmd = (
        f"timeout {timeout}s sh -c '"
        f"printf %s {b64} | base64 -d > /tmp/.dk_fw_stage.sh && chmod 0700 /tmp/.dk_fw_stage.sh && "
        "rm -f /tmp/.dk_fw_stage.tar; "
        "if [ \"$(id -u)\" = \"0\" ]; then bash /tmp/.dk_fw_stage.sh > /tmp/.dk_fw_stage.tar; "
        f"else (sudo -n true 2>/dev/null || printf \"%s\\n\" {qpass} | sudo -S -p \"\" -v >/dev/null 2>&1); "
        "sudo -n bash /tmp/.dk_fw_stage.sh > /tmp/.dk_fw_stage.tar && sudo -n chmod 0644 /tmp/.dk_fw_stage.tar; fi; "
        "rm -f /tmp/.dk_fw_stage.sh'"
    )
    proc = subprocess.run(["adb", "-s", serial, "shell", build_tar_cmd], capture_output=True, text=True, timeout=timeout + 20, check=False)
    if proc.returncode != 0:
        subprocess.run(["adb", "-s", serial, "shell", "rm -f /tmp/.dk_fw_stage.sh /tmp/.dk_fw_stage.tar"], capture_output=True, timeout=10, check=False)
        raise RuntimeError(f"ADB firmware archive build failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")

    with tempfile.TemporaryDirectory(prefix="dk-adb-fw-") as tmp_dir:
        local_tar = Path(tmp_dir) / "fw.tar"
        try:
            r_pull = subprocess.run(
                ["adb", "-s", serial, "pull", "/tmp/.dk_fw_stage.tar", str(local_tar)],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if r_pull.returncode != 0 or not local_tar.is_file():
                raise RuntimeError(f"`adb pull` failed: {r_pull.stdout}\n{r_pull.stderr}")
            raw_bytes = local_tar.read_bytes()
        finally:
            subprocess.run(["adb", "-s", serial, "shell", "rm -f /tmp/.dk_fw_stage.tar"], capture_output=True, timeout=15, check=False)
    return _tar_bytes_to_mem_fs(raw_bytes)


# ---------------------------------------------------------------------------
# Board Staging Pipelines: FV01 (QCS6490) & FV04 (QCS8550)
# ---------------------------------------------------------------------------

FV01_REMOTE_TAR_SCRIPT = r"""
set -eu
cleanup_mounts=""
trap 'for m in $cleanup_mounts; do umount "$m" 2>/dev/null || true; done; rm -f /tmp/qupfw_a.bin' EXIT
if [ ! -d /firmware/image ] && [ -e /dev/disk/by-partlabel/modem_a ]; then
  mkdir -p /firmware
  mount -o ro /dev/disk/by-partlabel/modem_a /firmware
  cleanup_mounts="$cleanup_mounts /firmware"
fi
if [ ! -d /bt_firmware/image ] && [ -e /dev/disk/by-partlabel/bluetooth_a ]; then
  mkdir -p /bt_firmware
  mount -o ro /dev/disk/by-partlabel/bluetooth_a /bt_firmware
  cleanup_mounts="$cleanup_mounts /bt_firmware"
fi
if [ -e /dev/disk/by-partlabel/qupfw_a ]; then
  dd if=/dev/disk/by-partlabel/qupfw_a of=/tmp/qupfw_a.bin bs=4096 >/dev/null 2>&1
fi
set --
for p in \
  /lib/firmware/a660_sqe.fw /lib/firmware/qcom/a660_sqe.fw \
  /lib/firmware/a660_gmu.bin /lib/firmware/qcom/a660_gmu.bin \
  /lib/firmware/a660_zap.elf /lib/firmware/qcom/fv01/a660_zap.elf \
  /lib/firmware/a660_zap.mdt /lib/firmware/a660_zap.b00 /lib/firmware/a660_zap.b01 /lib/firmware/a660_zap.b02 \
  /lib/firmware/K2026090.mem /lib/firmware/renesas_usb_fw.mem \
  /lib/firmware/qcom/vpu-2.0/venus.mbn /lib/firmware/vpu20_1v.mbn \
  /lib/firmware/adsp.mdt /lib/firmware/adsp.b* /lib/firmware/qcom/qcs6490/adsp.mbn \
  /lib/firmware/cdsp.mdt /lib/firmware/cdsp.b* /lib/firmware/qcom/qcs6490/cdsp.mbn \
  /firmware/image/adsp.mdt /firmware/image/adsp.b* \
  /firmware/image/cdsp.mdt /firmware/image/cdsp.b* \
  /firmware/image/adspr.jsn /firmware/image/adsps.jsn /firmware/image/adspua.jsn /firmware/image/battmgr.jsn /firmware/image/cdspr.jsn \
  /firmware/image/amss20.bin /firmware/image/m3.bin /firmware/image/regdb.bin \
  /firmware/image/bdwlan.elf /firmware/image/bdwlan.e* \
  /firmware/image/bdwlang.elf /firmware/image/bdwlang.e* \
  /bt_firmware/image \
  /tmp/qupfw_a.bin; do
  [ -e "$p" ] && set -- "$@" "$p"
done
if [ "$#" -eq 0 ]; then
  echo "ERROR: No FV01 firmware files found on target board" >&2
  exit 1
fi
tar -cf - "$@"
"""

FV04_REMOTE_TAR_SCRIPT = r"""
set -eu
cleanup_mounts=""
trap 'for m in $cleanup_mounts; do umount "$m" 2>/dev/null || true; done; rm -f /tmp/qupfw_a.bin' EXIT
if [ ! -d /firmware/image ] && [ -e /dev/disk/by-partlabel/modem_a ]; then
  mkdir -p /firmware
  mount -o ro /dev/disk/by-partlabel/modem_a /firmware
  cleanup_mounts="$cleanup_mounts /firmware"
fi
if [ ! -d /bt_firmware/image ] && [ -e /dev/disk/by-partlabel/bluetooth_a ]; then
  mkdir -p /bt_firmware
  mount -o ro /dev/disk/by-partlabel/bluetooth_a /bt_firmware
  cleanup_mounts="$cleanup_mounts /bt_firmware"
fi
if [ -e /dev/disk/by-partlabel/qupfw_a ]; then
  dd if=/dev/disk/by-partlabel/qupfw_a of=/tmp/qupfw_a.bin bs=4096 >/dev/null 2>&1
fi
set --
for p in \
  /lib/firmware/a740_sqe.fw /lib/firmware/qcom/a740_sqe.fw \
  /lib/firmware/gmu_gen70200.bin /lib/firmware/qcom/gmu_gen70200.bin \
  /lib/firmware/a740_zap.mbn /lib/firmware/qcom/qcs8550/a740_zap.mbn \
  /lib/firmware/a740_zap.mdt /lib/firmware/a740_zap.b00 /lib/firmware/a740_zap.b01 /lib/firmware/a740_zap.b02 \
  /lib/firmware/renesas_usb_fw.mem \
  /lib/firmware/vpu30_4v.mbn /lib/firmware/qcom/qcs8550/vpu30_4v.mbn \
  /firmware/image/adsp.mdt /firmware/image/adsp.b* \
  /firmware/image/adsp_dtb.mdt /firmware/image/adsp_dtb.b* \
  /firmware/image/adspr.jsn /firmware/image/adsps.jsn /firmware/image/adspua.jsn /firmware/image/battmgr.jsn \
  /firmware/image/cdsp.mdt /firmware/image/cdsp.b* \
  /firmware/image/cdsp_dtb.mdt /firmware/image/cdsp_dtb.b* \
  /firmware/image/cdspr.jsn \
  /firmware/image/ipa_fws.mdt /firmware/image/ipa_fws.b* \
  /firmware/image/kiwi \
  /bt_firmware/image \
  /tmp/qupfw_a.bin; do
  [ -e "$p" ] && set -- "$@" "$p"
done
if [ "$#" -eq 0 ]; then
  echo "ERROR: No FV04 firmware files found on target board" >&2
  exit 1
fi
tar -cf - "$@"
"""


def pick_first(mem_fs: dict[str, bytes], keys: list[str]) -> tuple[bytes, str]:
    for k in keys:
        if k in mem_fs:
            return mem_fs[k], k
    raise KeyError(f"none of {keys} found in source firmware set")


def load_fv01_sources_from_backup(backup_dir: Path, prev_stage: Path) -> tuple[dict[str, bytes], list[Path]]:
    mem_fs: dict[str, bytes] = {}
    tar_path = backup_dir / "firmware-userspace-baseline.tar.gz"
    if not tar_path.is_file():
        raise FileNotFoundError(f"FV01 baseline archive not found: {tar_path}")
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile():
                fobj = tf.extractfile(m)
                if fobj is not None:
                    mem_fs["/" + m.name.lstrip("./")] = fobj.read()

    modem_img = backup_dir / "modem_a.bin"
    if not modem_img.is_file():
        modem_img = backup_dir / "NON-HLOS.bin"
    if modem_img.is_file():
        for rel, data in read_fat16_image(modem_img).items():
            mem_fs.setdefault(f"/firmware/{rel}", data)

    bt_img = backup_dir / "bluetooth_a.bin"
    if not bt_img.is_file():
        bt_img = backup_dir / "BTFM.bin"
    if bt_img.is_file():
        for rel, data in read_fat16_image(bt_img).items():
            mem_fs[f"/bt_firmware/{rel}"] = data

    qup_img = backup_dir / "qupfw_a.bin"
    if not qup_img.is_file():
        qup_img = backup_dir / "qupv3fw.elf"
    if qup_img.is_file():
        mem_fs["/tmp/qupfw_a.bin"] = qup_img.read_bytes()

    # Cache any previously fetched upstream blobs before cleaning stage dir
    cache_Venus: list[Path] = []
    for cand in (prev_stage / "qcom/vpu-2.0/venus.mbn", prev_stage / "venus-mainline-vpu-2.0.mbn"):
        if cand.is_file():
            mem_fs["/cached/venus.mbn"] = cand.read_bytes()
            break
    b2_cand = prev_stage / "ath11k/WCN6855/hw2.1/board-2.bin"
    if b2_cand.is_file():
        mem_fs["/cached/wcn6855-board-2.bin"] = b2_cand.read_bytes()
    return mem_fs, cache_Venus


def load_fv04_sources_from_backup(backup_dir: Path, prev_stage: Path, rootfs_fw_dir: Path | None) -> dict[str, bytes]:
    mem_fs: dict[str, bytes] = {}
    modem_img = backup_dir / "modem_a.bin" if (backup_dir / "modem_a.bin").is_file() else (backup_dir / "NON-HLOS.bin")
    bt_img = backup_dir / "bluetooth_a.bin" if (backup_dir / "bluetooth_a.bin").is_file() else (backup_dir / "BTFM.bin")
    qup_img = backup_dir / "qupfw_a.bin" if (backup_dir / "qupfw_a.bin").is_file() else (backup_dir / "qupv3fw.elf")
    if not modem_img.is_file() or not bt_img.is_file():
        raise FileNotFoundError(
            f"FV04 backup images (modem_a.bin/NON-HLOS.bin and bluetooth_a.bin/BTFM.bin) missing in {backup_dir}"
        )

    for rel, data in read_fat16_image(modem_img).items():
        mem_fs[f"/firmware/{rel}"] = data
    for rel, data in read_fat16_image(bt_img).items():
        mem_fs[f"/bt_firmware/{rel}"] = data
    if qup_img.is_file():
        mem_fs["/tmp/qupfw_a.bin"] = qup_img.read_bytes()

    # Load rootfs /lib/firmware GPU/VPU/USB3 blobs from explicit --rootfs-fw-dir or existing staging tree
    search_roots = [p for p in (rootfs_fw_dir, prev_stage) if p is not None and p.is_dir()]
    rootfs_map = {
        "/lib/firmware/a740_sqe.fw": ["a740_sqe.fw", "qcom/a740_sqe.fw"],
        "/lib/firmware/gmu_gen70200.bin": ["gmu_gen70200.bin", "qcom/gmu_gen70200.bin"],
        "/lib/firmware/a740_zap.mbn": ["a740_zap.mbn", "qcom/qcs8550/a740_zap.mbn", "qcom/sm8550/a740_zap.mbn"],
        "/lib/firmware/vpu30_4v.mbn": ["vpu30_4v.mbn", "qcom/qcs8550/vpu30_4v.mbn", "qcom/vpu/vpu30_p4.mbn"],
        "/lib/firmware/renesas_usb_fw.mem": ["renesas_usb_fw.mem"],
    }
    for key, rel_cands in rootfs_map.items():
        for sr in search_roots:
            found = next((sr / rc for rc in rel_cands if (sr / rc).is_file()), None)
            if found is not None:
                mem_fs[key] = found.read_bytes()
                break

    # Cache upstream base amss.bin / m3.bin if already present locally
    for fn in ("amss.bin", "m3.bin"):
        cand = prev_stage / f"ath12k/WCN7850/hw2.0/{fn}"
        if cand.is_file():
            mem_fs[f"/cached/wcn7850-{fn}"] = cand.read_bytes()

    return mem_fs


def stage_fv01(
    mem_fs: dict[str, bytes],
    stage_root: Path,
    *,
    prev_stage: Path | None = None,
    proxy: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}

    def put(rel_path: str, data: bytes, source_desc: str) -> None:
        dst = stage_root / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        records[rel_path] = {
            "staged": rel_path,
            "source": source_desc,
            "bytes": len(data),
            "sha256": sha256_bytes(data),
        }

    # 1. PIL squash self-test & ADSP / CDSP single-file .mbn + .mdt compatibility
    zap_elf, zap_src = pick_first(mem_fs, ["/lib/firmware/a660_zap.elf", "/lib/firmware/qcom/fv01/a660_zap.elf"])
    verify_single_file_elf(zap_elf)
    pil_verified = True
    if "/lib/firmware/a660_zap.mdt" in mem_fs:
        zap_sq = squash_mdt(
            mem_fs["/lib/firmware/a660_zap.mdt"],
            {i: mem_fs[f"/lib/firmware/a660_zap.b{i:02d}"] for i in range(3)},
        )
        verify_single_file_elf(zap_sq)
        # Verify every PT_LOAD segment byte matches canonical a660_zap.elf
        for seg in parse_elf_phdrs(zap_sq):
            if seg["type"] == 1 and seg["filesz"] > 0:
                s_bytes = zap_sq[seg["offset"] : seg["offset"] + seg["filesz"]]
                # Match corresponding paddr segment in zap_elf
                e_seg = next(es for es in parse_elf_phdrs(zap_elf) if es["type"] == 1 and es["paddr"] == seg["paddr"])
                e_bytes = zap_elf[e_seg["offset"] : e_seg["offset"] + e_seg["filesz"]]
                if s_bytes != e_bytes:
                    raise RuntimeError("FV01 squash_mdt PT_LOAD verification against a660_zap.elf failed")

    for stem in ("adsp", "cdsp"):
        if f"/firmware/image/{stem}.mdt" in mem_fs:
            mdt = mem_fs[f"/firmware/image/{stem}.mdt"]
            segs = parse_elf_phdrs(mdt)
            b_map = {s["index"]: mem_fs[f"/firmware/image/{stem}.b{s['index']:02d}"] for s in segs if s["filesz"] > 0}
            mbn = squash_mdt(mdt, b_map)
            src = f"pil-squash:/firmware/image/{stem}.mdt+.bXX"
        else:
            mbn, src = pick_first(mem_fs, [f"/lib/firmware/qcom/qcs6490/{stem}.mbn", f"/lib/firmware/{stem}.mdt"])
        verify_single_file_elf(mbn)
        put(f"qcom/qcs6490/{stem}.mbn", mbn, src)
        # Compatible single-file entry for qcs6490-fv01.dts `firmware-name = "adsp.mdt" / "cdsp.mdt"`
        put(f"{stem}.mdt", mbn, f"{src} (single-file qcom_mdt_load compatible)")

    for jsn in ("adspr.jsn", "adsps.jsn", "adspua.jsn", "battmgr.jsn", "cdspr.jsn"):
        if f"/firmware/image/{jsn}" in mem_fs:
            put(f"qcom/qcs6490/{jsn}", mem_fs[f"/firmware/image/{jsn}"], f"/firmware/image/{jsn}")

    # 2. Adreno 643 GPU, Venus VPU 2.0, QUPv3, Renesas USB3
    sqe, sqe_src = pick_first(mem_fs, ["/lib/firmware/a660_sqe.fw", "/lib/firmware/qcom/a660_sqe.fw"])
    gmu, gmu_src = pick_first(mem_fs, ["/lib/firmware/a660_gmu.bin", "/lib/firmware/qcom/a660_gmu.bin"])
    put("qcom/a660_sqe.fw", sqe, sqe_src)
    put("qcom/a660_gmu.bin", gmu, gmu_src)
    put("qcom/fv01/a660_zap.elf", zap_elf, zap_src)

    venus_local_cands = (
        [prev_stage / "qcom/vpu-2.0/venus.mbn", prev_stage / "venus-mainline-vpu-2.0.mbn"]
        if prev_stage is not None
        else []
    )
    if "/lib/firmware/qcom/vpu-2.0/venus.mbn" in mem_fs:
        venus_mbn = mem_fs["/lib/firmware/qcom/vpu-2.0/venus.mbn"]
        venus_src = "/lib/firmware/qcom/vpu-2.0/venus.mbn"
    elif "/cached/venus.mbn" in mem_fs:
        venus_mbn = mem_fs["/cached/venus.mbn"]
        venus_src = "cached:firmware/staging/fv01/qcom/vpu-2.0/venus.mbn"
    else:
        try:
            # Upstream linux-firmware WHENCE maps qcom/vpu-2.0/venus.mbn -> qcom/vpu/vpu20_p1.mbn
            venus_mbn, venus_src = fetch_upstream_or_cached("qcom/vpu/vpu20_p1.mbn", venus_local_cands, proxy=proxy)
        except Exception:
            if "/lib/firmware/vpu20_1v.mbn" in mem_fs:
                venus_mbn = mem_fs["/lib/firmware/vpu20_1v.mbn"]
                venus_src = "/lib/firmware/vpu20_1v.mbn"
            else:
                raise
    verify_single_file_elf(venus_mbn)
    put("qcom/vpu-2.0/venus.mbn", venus_mbn, venus_src)

    if "/tmp/qupfw_a.bin" in mem_fs:
        qup_elf = trim_partition_elf(mem_fs["/tmp/qupfw_a.bin"])
        put("qcom/qcs6490/qupv3fw.elf", qup_elf, "qupfw_a[:elf_end]")

    ren_fw, ren_src = pick_first(mem_fs, ["/lib/firmware/K2026090.mem", "/lib/firmware/renesas_usb_fw.mem"])
    put("renesas_usb_fw.mem", ren_fw, ren_src)

    # 3. WCN6855 Bluetooth (from bluetooth_a /bt_firmware/image/* -> qca/*) & Wi-Fi 6E (ath11k/WCN6855/hw2.1/)
    for k, v in sorted(mem_fs.items()):
        if k.startswith("/bt_firmware/image/"):
            fn = k.rsplit("/", 1)[1]
            put(f"qca/{fn}", v, k)

    if "/firmware/image/amss20.bin" in mem_fs:
        put("ath11k/WCN6855/hw2.1/amss.bin", mem_fs["/firmware/image/amss20.bin"], "/firmware/image/amss20.bin")
    if "/firmware/image/m3.bin" in mem_fs:
        put("ath11k/WCN6855/hw2.1/m3.bin", mem_fs["/firmware/image/m3.bin"], "/firmware/image/m3.bin")
    if "/firmware/image/regdb.bin" in mem_fs:
        put("ath11k/WCN6855/hw2.1/regdb.bin", mem_fs["/firmware/image/regdb.bin"], "/firmware/image/regdb.bin")
    if "/cached/wcn6855-board-2.bin" in mem_fs:
        up_11k_b2 = mem_fs["/cached/wcn6855-board-2.bin"]
        up_11k_src = "cached:firmware/staging/fv01/ath11k/WCN6855/hw2.1/board-2.bin"
    else:
        b2_local_cands = (
            [prev_stage / "ath11k/WCN6855/hw2.0/board-2.bin", prev_stage / "ath11k/WCN6855/hw2.1/board-2.bin"]
            if prev_stage is not None
            else []
        )
        up_11k_b2, up_11k_src = fetch_upstream_or_cached("ath11k/WCN6855/hw2.0/board-2.bin", b2_local_cands, proxy=proxy)

    b2_entries_11k, b2_other_11k = parse_ath_board2(up_11k_b2, ATH_BOARD_MAGIC_11K)
    fv01_pci_prefix = "bus=pci,vendor=17cb,device=1103,subsystem-vendor=17cb,subsystem-device=0108"
    added_wcn6855 = 0

    # Inject OEM-calibrated board-id=255 ELF BDFs for both GF (chip-id=18, bdwlang.elf)
    # and non-GF (chip-id=2, bdwlan.elf) WCN6855 hw2.1 silicon, matching DT variant
    # `FAIOT_FV01` as well as non-variant PCI and bus-only fallbacks.
    for bdf_path, chip_id in (("/firmware/image/bdwlang.elf", 18), ("/firmware/image/bdwlan.elf", 2)):
        if bdf_path in mem_fs:
            bdf_blob = mem_fs[bdf_path]
            verify_single_file_elf(bdf_blob)
            b2_entries_11k[f"{fv01_pci_prefix},qmi-chip-id={chip_id},qmi-board-id=255,variant=FAIOT_FV01"] = bdf_blob
            b2_entries_11k[f"{fv01_pci_prefix},qmi-chip-id={chip_id},qmi-board-id=255"] = bdf_blob
            b2_entries_11k[f"bus=pci,qmi-chip-id={chip_id},qmi-board-id=255"] = bdf_blob
            added_wcn6855 += 3

    for k, v in sorted(mem_fs.items()):
        if k.startswith("/firmware/image/bdwlang.e") and not k.endswith(".elf"):
            chip_id = 18
            ext = k.rsplit(".e", 1)[1]
        elif k.startswith("/firmware/image/bdwlan.e") and not k.endswith(".elf"):
            chip_id = 2
            ext = k.rsplit(".e", 1)[1]
        else:
            continue
        try:
            bid = int(ext, 16)
        except ValueError:
            continue
        b2_entries_11k[f"{fv01_pci_prefix},qmi-chip-id={chip_id},qmi-board-id={bid},variant=FAIOT_FV01"] = v
        b2_entries_11k[f"{fv01_pci_prefix},qmi-chip-id={chip_id},qmi-board-id={bid}"] = v
        b2_entries_11k[f"bus=pci,qmi-chip-id={chip_id},qmi-board-id={bid}"] = v
        added_wcn6855 += 3

    if "/firmware/image/bdwlang.elf" not in mem_fs:
        raise RuntimeError("Missing OEM GF WCN6855 BDF /firmware/image/bdwlang.elf in FV01 firmware source")

    wcn6855_b2 = build_ath_board2(b2_entries_11k, b2_other_11k, ATH_BOARD_MAGIC_11K)
    wcn6855_b2_src = (
        f"{LINUX_FIRMWARE_PLAIN}/ath11k/WCN6855/hw2.0/board-2.bin + {added_wcn6855} FV01 bdwlang/bdwlan multi-SKU entries"
    )
    put("ath11k/WCN6855/hw2.1/board-2.bin", wcn6855_b2, wcn6855_b2_src)
    # Wildcard bd_api=1 fallback for WCN6855 batches with unknown PCI subsystem or OTP board-id
    put("ath11k/WCN6855/hw2.1/board.bin", mem_fs["/firmware/image/bdwlang.elf"], "/firmware/image/bdwlang.elf (wildcard fallback)")

    sorted_list = [records[k] for k in sorted(records)]
    meta = {
        "soc": "QCS6490",
        "pil_squash_verified": pil_verified,
        "ath11k_board2_added_fv01_entries": added_wcn6855,
    }
    return sorted_list, meta


def stage_fv04(
    mem_fs: dict[str, bytes],
    stage_root: Path,
    *,
    prev_stage: Path | None = None,
    proxy: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from build_audioreach_tplg import UPSTREAM_HDK_TPLG_SHA256, build_audioreach_secondary_mi2s_tplg

    records: dict[str, dict[str, Any]] = {}

    def put(rel_path: str, data: bytes, source_desc: str) -> None:
        dst = stage_root / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        records[rel_path] = {
            "staged": rel_path,
            "source": source_desc,
            "bytes": len(data),
            "sha256": sha256_bytes(data),
        }

    # 1. PIL squash self-test & ADSP / CDSP / IPA single-file .mbn
    zap_mbn, zap_src = pick_first(mem_fs, ["/lib/firmware/a740_zap.mbn", "/lib/firmware/qcom/qcs8550/a740_zap.mbn"])
    verify_single_file_elf(zap_mbn)
    if "/lib/firmware/a740_zap.mdt" in mem_fs:
        zap_sq = squash_mdt(
            mem_fs["/lib/firmware/a740_zap.mdt"],
            {i: mem_fs[f"/lib/firmware/a740_zap.b{i:02d}"] for i in range(3)},
        )
        if zap_sq != zap_mbn:
            raise RuntimeError("FV04 squash_mdt self-test against a740_zap.mbn failed")

    for stem in ("adsp", "adsp_dtb", "cdsp", "cdsp_dtb", "ipa_fws"):
        mdt = mem_fs[f"/firmware/image/{stem}.mdt"]
        segs = parse_elf_phdrs(mdt)
        b_map = {s["index"]: mem_fs[f"/firmware/image/{stem}.b{s['index']:02d}"] for s in segs if s["filesz"] > 0}
        mbn = squash_mdt(mdt, b_map)
        verify_single_file_elf(mbn)
        src = f"pil-squash:/firmware/image/{stem}.mdt+.bXX"
        put(f"qcom/qcs8550/{stem}.mbn", mbn, src)
        if stem == "ipa_fws":
            # sm8550.dtsi &ipa inherits `firmware-name = "qcom/sm8550/ipa_fws.mbn"`
            put("qcom/sm8550/ipa_fws.mbn", mbn, src)

    for jsn in ("adspr.jsn", "adsps.jsn", "adspua.jsn", "battmgr.jsn", "cdspr.jsn"):
        jdata = mem_fs[f"/firmware/image/{jsn}"]
        put(f"qcom/qcs8550/{jsn}", jdata, f"/firmware/image/{jsn}")
        put(f"qcom/sm8550/{jsn}", jdata, f"/firmware/image/{jsn}")

    # 2. Adreno 740 GPU, Iris VPU 3.0, AudioReach Topology, QUPv3, Renesas USB3
    sqe, sqe_src = pick_first(mem_fs, ["/lib/firmware/a740_sqe.fw", "/lib/firmware/qcom/a740_sqe.fw"])
    gmu, gmu_src = pick_first(mem_fs, ["/lib/firmware/gmu_gen70200.bin", "/lib/firmware/qcom/gmu_gen70200.bin"])
    vpu, vpu_src = pick_first(mem_fs, ["/lib/firmware/vpu30_4v.mbn", "/lib/firmware/qcom/qcs8550/vpu30_4v.mbn"])
    ren, ren_src = pick_first(mem_fs, ["/lib/firmware/renesas_usb_fw.mem"])

    put("qcom/a740_sqe.fw", sqe, sqe_src)
    put("qcom/gmu_gen70200.bin", gmu, gmu_src)
    put("qcom/qcs8550/a740_zap.mbn", zap_mbn, zap_src)
    put("qcom/qcs8550/vpu30_4v.mbn", vpu, vpu_src)
    put("qcom/vpu/vpu30_p4.mbn", vpu, vpu_src)
    put("renesas_usb_fw.mem", ren, ren_src)

    if "/tmp/qupfw_a.bin" in mem_fs:
        qup_elf = trim_partition_elf(mem_fs["/tmp/qupfw_a.bin"])
        put("qcom/qcs8550/qupv3fw.elf", qup_elf, "qupfw_a[:elf_end]")

    tplg_src = f"{LINUX_FIRMWARE_PLAIN}/qcom/sm8550/SM8550-HDK-tplg.bin + tools/firmware/build_audioreach_tplg.py (+SECONDARY_MI2S_RX DAI 18)"
    cached_tplg = (
        prev_stage / "qcom/sm8550/QCS8550-FV04-tplg.bin"
        if prev_stage is not None and (prev_stage / "qcom/sm8550/QCS8550-FV04-tplg.bin").is_file()
        else None
    )
    try:
        base_tplg, _ = fetch_upstream_or_cached("qcom/sm8550/SM8550-HDK-tplg.bin", [], proxy=proxy)
        if sha256_bytes(base_tplg) != UPSTREAM_HDK_TPLG_SHA256:
            raise RuntimeError("Upstream SM8550-HDK-tplg.bin SHA-256 mismatch")
        tplg_bytes = build_audioreach_secondary_mi2s_tplg(base_tplg)
    except Exception:
        if cached_tplg is None:
            raise
        tplg_bytes = cached_tplg.read_bytes()
    put("qcom/sm8550/QCS8550-FV04-tplg.bin", tplg_bytes, tplg_src)
    put("qcom/qcs8550/QCS8550-FV04-tplg.bin", tplg_bytes, tplg_src)

    # 3. WCN7850 Bluetooth (from bluetooth_a /bt_firmware/image/* -> qca/*) & Wi-Fi 7 (ath12k/WCN7850/hw2.0/)
    for k, v in sorted(mem_fs.items()):
        if k.startswith("/bt_firmware/image/"):
            fn = k.rsplit("/", 1)[1]
            put(f"qca/{fn}", v, k)

    amss_cands = [prev_stage / "ath12k/WCN7850/hw2.0/amss.bin"] if prev_stage is not None else []
    m3_cands = [prev_stage / "ath12k/WCN7850/hw2.0/m3.bin"] if prev_stage is not None else []
    b2_cands = [prev_stage / "ath12k/WCN7850/hw2.0/board-2.bin"] if prev_stage is not None else []

    if "/cached/wcn7850-amss.bin" in mem_fs:
        amss_bin = mem_fs["/cached/wcn7850-amss.bin"]
    else:
        amss_bin, _ = fetch_upstream_or_cached("ath12k/WCN7850/hw2.0/amss.bin", amss_cands, proxy=proxy)
    if "/cached/wcn7850-m3.bin" in mem_fs:
        m3_bin = mem_fs["/cached/wcn7850-m3.bin"]
    else:
        m3_bin, _ = fetch_upstream_or_cached("ath12k/WCN7850/hw2.0/m3.bin", m3_cands, proxy=proxy)
    up_b2, _ = fetch_upstream_or_cached("ath12k/WCN7850/hw2.0/board-2.bin", b2_cands, proxy=proxy)

    b2_entries, b2_other_ies = parse_ath_board2(up_b2, ATH_BOARD_MAGIC_12K)
    pci_prefix = "bus=pci,vendor=17cb,device=1107,subsystem-vendor=17cb,subsystem-device=1107"
    fv04_fem_ref_key = (
        "bus=pci,vendor=17cb,device=1107,subsystem-vendor=17cb,subsystem-device=3378,qmi-chip-id=2,qmi-board-id=262"
    )
    if fv04_fem_ref_key not in b2_entries:
        raise RuntimeError(f"Missing expected reference entry {fv04_fem_ref_key} in upstream WCN7850 board-2.bin")
    default_bdf = b2_entries[fv04_fem_ref_key]
    upstream_1107_ids = {(2, 44), (2, 82), (2, 513), (2, 514)}
    added_kiwi = 0

    # Register board-id=255 (unprogrammed OTP) for both chip-id=2 and chip-id=0 across
    # ATH12K_BDF_SEARCH_BUS_AND_BOARD (with and without DT variant) and bus-only modes.
    for chip_id in (2, 0):
        for key in (
            f"{pci_prefix},qmi-chip-id={chip_id},qmi-board-id=255",
            f"{pci_prefix},qmi-chip-id={chip_id},qmi-board-id=255,variant=FAIOT_FV04",
            f"bus=pci,qmi-chip-id={chip_id},qmi-board-id=255",
        ):
            b2_entries[key] = default_bdf
            added_kiwi += 1

    if "/firmware/image/kiwi/bdwlan.elf" in mem_fs:
        oem_elf_bdf = mem_fs["/firmware/image/kiwi/bdwlan.elf"]
        verify_single_file_elf(oem_elf_bdf)
        b2_entries[f"{pci_prefix},qmi-chip-id=2,qmi-board-id=255,variant=RHINOPI_X1"] = oem_elf_bdf
        added_kiwi += 1

    # Register all 50+ OEM /firmware/image/kiwi/bdwlan.eXX board-ID calibration files
    # under full PCI 17cb:1107 ATH12K_BDF_SEARCH_BUS_AND_BOARD keys + bus-only keys.
    for k, v in sorted(mem_fs.items()):
        if k.startswith("/firmware/image/kiwi/bdwlan.e") and not k.endswith(".elf"):
            ext = k.rsplit(".e", 1)[1]
            try:
                bid = int(ext, 16)
            except ValueError:
                continue
            for chip_id in (2, 0):
                var_key = f"{pci_prefix},qmi-chip-id={chip_id},qmi-board-id={bid},variant=FAIOT_FV04"
                b2_entries[var_key] = v
                added_kiwi += 1

                pci_key = f"{pci_prefix},qmi-chip-id={chip_id},qmi-board-id={bid}"
                if (chip_id, bid) not in upstream_1107_ids:
                    b2_entries[pci_key] = v
                    added_kiwi += 1

                bus_key = f"bus=pci,qmi-chip-id={chip_id},qmi-board-id={bid}"
                b2_entries[bus_key] = v
                added_kiwi += 1

    merged_b2 = build_ath_board2(b2_entries, b2_other_ies, ATH_BOARD_MAGIC_12K)
    put("ath12k/WCN7850/hw2.0/amss.bin", amss_bin, f"{LINUX_FIRMWARE_PLAIN}/ath12k/WCN7850/hw2.0/amss.bin")
    put("ath12k/WCN7850/hw2.0/m3.bin", m3_bin, f"{LINUX_FIRMWARE_PLAIN}/ath12k/WCN7850/hw2.0/m3.bin")
    put(
        "ath12k/WCN7850/hw2.0/board-2.bin",
        merged_b2,
        f"{LINUX_FIRMWARE_PLAIN}/ath12k/WCN7850/hw2.0/board-2.bin + {added_kiwi} FV04 kiwi bdwlan multi-SKU entries",
    )
    # Wildcard bd_api=1 fallback for WCN7850 batches with unknown PCI subsystem or OTP board-id
    put(
        "ath12k/WCN7850/hw2.0/board.bin",
        default_bdf,
        f"{fv04_fem_ref_key} (wildcard fallback)",
    )
    put("ath12k/WCN7850/hw2.0/regdb.bin", mem_fs["/firmware/image/kiwi/regdb.bin"], "/firmware/image/kiwi/regdb.bin")

    sorted_list = [records[k] for k in sorted(records)]
    meta = {
        "soc": "QCS8550",
        "pil_squash_verified": True,
        "ath12k_board2_added_fv04_entries": added_kiwi,
    }
    return sorted_list, meta


def default_backup_dir(board: str) -> Path:
    rec = REPO_ROOT / "resources" / board / "recovery"
    for sub in ("device-backup", "device-backup-20261119", "device-backup-20261101"):
        if (rec / sub).is_dir():
            return rec / sub
    return rec / "device-backup"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--board",
        required=True,
        choices=("fv01", "fv04"),
        help="Target board ID (fv01: FV01 QCS6490; fv04: FV04 / RhinoPi-X1 QCS8550)",
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--host", help="SSH host/IP of live board for read-only streaming extraction")
    mode.add_argument("--adb", action="store_true", help="Stream read-only from live board over USB ADB (`adb exec-out`)")
    mode.add_argument(
        "--from-backup",
        action="store_true",
        help="Reconstruct staging tree offline from local resources/<board>/recovery/ backups",
    )
    ap.add_argument("--user", default="ubuntu", help="SSH user when using --host (default: ubuntu)")
    ap.add_argument("--ssh-key", help="Optional SSH private key path")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB serial when using --adb with multiple boards")
    ap.add_argument("--sudo-pass", default="password", help="Sudo password when --adb connects as non-root (default: password)")
    ap.add_argument("--backup-dir", type=Path, help="Explicit backup directory override for --from-backup")
    ap.add_argument(
        "--rootfs-fw-dir",
        type=Path,
        help="Optional local /lib/firmware directory for --from-backup on FV04",
    )
    ap.add_argument("--out-dir", type=Path, help="Output staging directory (default: firmware/staging/<board>)")
    ap.add_argument("--manifest", type=Path, help="Output JSON manifest (default: firmware/manifests/<board>-firmware-staging.json)")
    ap.add_argument(
        "--proxy",
        default="",
        help="Host network proxy (<port>, <host>:<port>, <scheme>://<host>:<port>, or 'none' for direct) when fetching upstream linux-firmware blobs",
    )
    args = ap.parse_args()

    try:
        host_proxy = normalize_proxy_url(args.proxy)
        if host_proxy:
            verify_proxy_reachable(host_proxy)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"ERROR: {exc}") from exc

    stage_root = (args.out_dir.resolve() if args.out_dir else (REPO_ROOT / "firmware" / "staging" / args.board))
    manifest_path = (args.manifest.resolve() if args.manifest else (REPO_ROOT / "firmware" / "manifests" / f"{args.board}-firmware-staging.json"))

    if args.host:
        extraction_mode = "ssh"
        script = FV01_REMOTE_TAR_SCRIPT if args.board == "fv01" else FV04_REMOTE_TAR_SCRIPT
        mem_fs = pull_ssh_tar_to_mem(args.host, args.user, args.ssh_key, script)
    elif args.adb:
        extraction_mode = "adb"
        script = FV01_REMOTE_TAR_SCRIPT if args.board == "fv01" else FV04_REMOTE_TAR_SCRIPT
        mem_fs = pull_adb_tar_to_mem(args.adb_serial, args.sudo_pass, script)
    else:
        extraction_mode = "backup"
        bdir = args.backup_dir or default_backup_dir(args.board)
        if args.board == "fv01":
            mem_fs, _ = load_fv01_sources_from_backup(bdir, stage_root)
        else:
            mem_fs = load_fv04_sources_from_backup(bdir, stage_root, args.rootfs_fw_dir)

    # Build into an atomic staging temp dir, then swap cleanly so zero stale clutter remains
    tmp_stage = stage_root.parent / f".{args.board}-staging-tmp"
    if tmp_stage.exists():
        shutil.rmtree(tmp_stage)
    tmp_stage.mkdir(parents=True, exist_ok=True)

    try:
        if args.board == "fv01":
            files_list, extra_meta = stage_fv01(mem_fs, tmp_stage, prev_stage=stage_root, proxy=host_proxy)
        else:
            files_list, extra_meta = stage_fv04(mem_fs, tmp_stage, prev_stage=stage_root, proxy=host_proxy)
    except Exception:
        shutil.rmtree(tmp_stage, ignore_errors=True)
        raise

    if stage_root.exists():
        shutil.rmtree(stage_root)
    tmp_stage.rename(stage_root)

    total_bytes = sum(item["bytes"] for item in files_list)
    manifest: dict[str, Any] = {
        "board": args.board,
        **extra_meta,
        "staging_dir": f"firmware/staging/{args.board}",
        "extraction_mode": extraction_mode,
        "file_count": len(files_list),
        "total_bytes": total_bytes,
        "files": files_list,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(
        f"[{args.board}] Staged {len(files_list)} files ({total_bytes / 1048576:.2f} MiB) -> {stage_root} "
        f"(manifest: {manifest_path.relative_to(REPO_ROOT).as_posix()})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

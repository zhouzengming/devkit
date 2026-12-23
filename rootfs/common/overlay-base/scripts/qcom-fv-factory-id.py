#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read single-board factory calibration data (MACs & serials) strictly read-only.

Priority order for each identifier (LAN0, LAN1, Wi-Fi, Bluetooth, Board SN):
  1. Direct userspace O_RDONLY ext4 parser on the `factory` GPT partition
     (locates `/dev/disk/by-partlabel/factory` or `/sys/class/block/*/uevent`
     `PARTNAME=factory` without calling `mount(2)`, so it works inside
     `systemd-udevd`'s PrivateMounts sandbox with zero superblock mutation)
  2. Kernel Device Tree properties injected by U-Boot (`local-mac-address`,
     `local-bd-address`, `/chosen/qcom,board-serial`)
  3. Deterministic SHA-256 IEEE locally-administered unicast MAC derived from
     Qualcomm SMEM `/sys/devices/soc0/{soc_id,serial_number}` using the exact
     same seed structure as U-Boot `qcom_derive_chip_mac()`.
"""

from __future__ import annotations

import fcntl
import glob
import hashlib
import json
import os
import pathlib
import shlex
import struct
import subprocess
import sys

QCOM_HW_UUID_NS = bytes([
    0x6B, 0xA7, 0xB8, 0x10, 0x9D, 0xAD, 0x11, 0xD1,
    0x80, 0xB4, 0x00, 0xC0, 0x4F, 0xD4, 0x30, 0xC8,
])

CACHE_DIR = pathlib.Path("/run/qcom-fv")
CACHE_JSON = CACHE_DIR / "factory.json"
LOCK_FILE = CACHE_DIR / "factory.lock"

GENERIC_PLACEHOLDER_PREFIXES = (
    "00:03:7f:",  # Qualcomm Atheros generic BDF placeholder MAC
    "ec:21:e5:",  # Toshiba TC956x upstream static driver array MAC
    "00:00:00:",  # Unprogrammed NVM placeholder
)


def is_legacy_vendor_kernel() -> bool:
    rel = os.uname().release
    return rel.startswith("5.15.") or rel.startswith("5.4.")


def parse_mac_bytes(raw: str | bytes) -> bytes | None:
    if isinstance(raw, bytes):
        if len(raw) == 6:
            if any(raw) and raw != b"\xff\xff\xff\xff\xff\xff" and (raw[0] & 0x01) == 0:
                return raw
        try:
            raw = raw.decode("ascii", errors="ignore")
        except Exception:
            return None
    hex_chars: list[str] = []
    for ch in raw.strip():
        if ch in ":- \t\r\n\0":
            continue
        if ch in "0123456789abcdefABCDEF":
            hex_chars.append(ch)
            if len(hex_chars) == 12:
                break
        else:
            break
    if len(hex_chars) != 12:
        return None
    b = bytes.fromhex("".join(hex_chars))
    if not any(b) or b == b"\xff\xff\xff\xff\xff\xff" or (b[0] & 0x01) != 0:
        return None
    return b


def fmt_mac(b: bytes, upper: bool = False) -> str:
    s = ":".join(f"{x:02x}" for x in b)
    return s.upper() if upper else s


def sanitize_token(raw: str) -> str:
    out: list[str] = []
    non_zero = False
    for ch in raw:
        o = ord(ch)
        if ch in "\0\r\n" or ch.isspace():
            if out:
                break
            continue
        if o < 0x21 or o > 0x7E:
            return ""
        if ch != "0":
            non_zero = True
        out.append(ch)
        if len(out) >= 63:
            break
    return "".join(out) if (non_zero and len(out) >= 4) else ""


def derive_chip_mac(role: str) -> bytes:
    soc_id = 0
    serial_num = 0
    try:
        sid_txt = pathlib.Path("/sys/devices/soc0/soc_id").read_text(errors="ignore").strip()
        if sid_txt.isdigit():
            soc_id = int(sid_txt) & 0xFFFFFFFF
    except OSError:
        pass
    try:
        sn_txt = pathlib.Path("/sys/devices/soc0/serial_number").read_text(errors="ignore").strip()
        if sn_txt.isdigit():
            serial_num = int(sn_txt) & 0xFFFFFFFF
    except OSError:
        pass
    role_bytes = role.encode("ascii", errors="ignore")[:7].ljust(8, b"\x00")
    seed = QCOM_HW_UUID_NS + struct.pack("<II", soc_id, serial_num) + role_bytes
    digest = bytearray(hashlib.sha256(seed).digest()[:6])
    digest[0] = (digest[0] & 0xFE) | 0x02
    return bytes(digest)


def find_factory_block_dev() -> pathlib.Path | None:
    by_label = pathlib.Path("/dev/disk/by-partlabel/factory")
    if by_label.exists():
        return by_label
    for uev in glob.glob("/sys/class/block/*/uevent"):
        try:
            txt = pathlib.Path(uev).read_text(errors="ignore")
        except OSError:
            continue
        devname = ""
        partname = ""
        for ln in txt.splitlines():
            if ln.startswith("DEVNAME="):
                devname = ln[8:].strip()
            elif ln.startswith("PARTNAME="):
                partname = ln[9:].strip()
        if partname == "factory" and devname:
            cand = pathlib.Path("/dev") / devname
            if cand.exists():
                return cand
    return None


def _ext4_read_inode_bytes(fd: int, sb_info: tuple[int, int, int, int, bool], ino: int, max_bytes: int = 65536) -> bytes:
    block_size, inodes_per_group, inode_size, desc_size, is_64bit = sb_info
    grp = (ino - 1) // inodes_per_group
    idx = (ino - 1) % inodes_per_group
    gdt_off = block_size if block_size > 1024 else 2048
    gd = os.pread(fd, desc_size, gdt_off + grp * desc_size)
    it_lo = struct.unpack_from("<I", gd, 8)[0]
    it_hi = struct.unpack_from("<I", gd, 40)[0] if (is_64bit and desc_size >= 64) else 0
    inode_table_blk = it_lo | (it_hi << 32)
    inode_off = inode_table_blk * block_size + idx * inode_size
    inode = os.pread(fd, inode_size, inode_off)

    size_lo = struct.unpack_from("<I", inode, 4)[0]
    flags = struct.unpack_from("<I", inode, 32)[0]
    size_hi = struct.unpack_from("<I", inode, 108)[0]
    file_size = min(size_lo | (size_hi << 32), max_bytes)
    if file_size <= 0:
        return b""

    iblock = inode[40:100]
    out = bytearray()
    EXT4_EXTENTS_FL = 0x80000
    if flags & EXT4_EXTENTS_FL:
        eh_magic, eh_entries, _eh_max, eh_depth = struct.unpack_from("<HHHH", iblock, 0)
        if eh_magic != 0xF30A or eh_depth != 0:
            return b""
        spans = []
        for i in range(min(eh_entries, 4)):
            ee_block, ee_len, ee_start_hi, ee_start_lo = struct.unpack_from("<IHHI", iblock, 12 + i * 12)
            if ee_len > 0x8000:
                continue  # uninitialized extent
            pblk = ee_start_lo | (ee_start_hi << 32)
            spans.append((ee_block, ee_len, pblk))
        spans.sort(key=lambda x: x[0])
        for ee_block, ee_len, pblk in spans:
            byte_start = ee_block * block_size
            if byte_start >= file_size:
                break
            if byte_start > len(out):
                out.extend(b"\x00" * (byte_start - len(out)))
            to_read = min(ee_len * block_size, file_size - len(out))
            out.extend(os.pread(fd, to_read, pblk * block_size))
    else:
        for i in range(12):
            if len(out) >= file_size:
                break
            pblk = struct.unpack_from("<I", iblock, i * 4)[0]
            to_read = min(block_size, file_size - len(out))
            if pblk == 0:
                out.extend(b"\x00" * to_read)
            else:
                out.extend(os.pread(fd, to_read, pblk * block_size))
    return bytes(out[:file_size])


def read_ext4_root_files_ro(dev_path: pathlib.Path, want: dict[str, str]) -> dict[str, str]:
    """Read small files from the root directory of an ext4 partition via O_RDONLY pread()."""
    res: dict[str, str] = {}
    fd = os.open(str(dev_path), os.O_RDONLY)
    try:
        sb = os.pread(fd, 1024, 1024)
        magic = struct.unpack_from("<H", sb, 0x38)[0]
        if magic != 0xEF53:
            return res
        log_blk = struct.unpack_from("<I", sb, 0x18)[0]
        block_size = 1024 << log_blk
        inodes_per_group = struct.unpack_from("<I", sb, 0x28)[0]
        rev_level = struct.unpack_from("<I", sb, 0x4C)[0]
        inode_size = struct.unpack_from("<H", sb, 0x58)[0] if rev_level >= 1 else 128
        incompat = struct.unpack_from("<I", sb, 0x60)[0]
        is_64bit = bool(incompat & 0x80)
        desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if is_64bit else 32
        if desc_size < 32:
            desc_size = 64 if is_64bit else 32
        sb_info = (block_size, inodes_per_group, inode_size, desc_size, is_64bit)

        root_dir = _ext4_read_inode_bytes(fd, sb_info, 2, max_bytes=65536)
        entries: dict[str, int] = {}
        pos = 0
        while pos + 8 <= len(root_dir):
            ino, rec_len, name_len, _ftype = struct.unpack_from("<IHBB", root_dir, pos)
            if rec_len < 8:
                break
            if ino != 0 and name_len > 0 and pos + 8 + name_len <= len(root_dir):
                fname = root_dir[pos + 8 : pos + 8 + name_len].decode("utf-8", errors="ignore")
                entries[fname] = ino
            pos += rec_len

        for key, fname in want.items():
            ino = entries.get(fname)
            if ino:
                raw = _ext4_read_inode_bytes(fd, sb_info, ino, max_bytes=512)
                if raw:
                    res[key] = raw.decode("utf-8", errors="ignore")
    finally:
        os.close(fd)
    return res


def read_factory_partition_ro() -> tuple[bool, dict[str, str]]:
    part = find_factory_block_dev()
    if part is None:
        return False, {}
    want = {
        "board_sn": "sn.txt",
        "phone_sn": "phoneSN.txt",
        "lan_mac": "lanmac.txt",
        "wifi_mac": "wifimac.txt",
        "bt_mac": "btmac.txt",
    }
    try:
        return True, read_ext4_root_files_ro(part, want)
    except OSError:
        return False, {}


def read_dt_fallbacks() -> dict[str, bytes | str]:
    out: dict[str, bytes | str] = {}
    chosen = pathlib.Path("/proc/device-tree/chosen")
    for key, prop in (("board_sn", "qcom,board-serial"), ("phone_sn", "qcom,device-serial")):
        p = chosen / prop
        if p.is_file():
            try:
                out[key] = sanitize_token(p.read_bytes().decode("ascii", errors="ignore"))
            except OSError:
                pass
    for pat, key, rev in (
        ("/proc/device-tree/soc@0/pcie@*/pcie@0/pcie@0,0/pcie@3,0/ethernet@0,0/local-mac-address", "lan_mac", False),
        ("/proc/device-tree/soc@0/pcie@*/pcie@0/wifi@0/local-mac-address", "wifi_mac", False),
        ("/proc/device-tree/soc@0/*/*/bluetooth/local-bd-address", "bt_mac", True),
    ):
        for hit in glob.glob(pat):
            try:
                raw = pathlib.Path(hit).read_bytes()
                if len(raw) == 6:
                    b = raw[::-1] if rev else raw
                    if parse_mac_bytes(b):
                        out[key] = b
                        break
            except OSError:
                pass
    return out


def load_identity() -> dict[str, str]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if CACHE_JSON.is_file():
        try:
            cached = json.loads(CACHE_JSON.read_text(encoding="utf-8"))
            if cached.get("FACTORY_CHECKED") == "1":
                return cached
        except Exception:
            pass

    with open(LOCK_FILE, "w", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        if CACHE_JSON.is_file():
            try:
                cached = json.loads(CACHE_JSON.read_text(encoding="utf-8"))
                if cached.get("FACTORY_CHECKED") == "1":
                    return cached
            except Exception:
                pass

        factory_checked, fraw = read_factory_partition_ro()
        dtfb = read_dt_fallbacks()

        board_sn = sanitize_token(fraw.get("board_sn", "")) or str(dtfb.get("board_sn", ""))
        phone_sn = sanitize_token(fraw.get("phone_sn", "")) or str(dtfb.get("phone_sn", ""))

        lan_b = parse_mac_bytes(fraw.get("lan_mac", ""))
        lan_src = "factory" if lan_b else ""
        if not lan_b and isinstance(dtfb.get("lan_mac"), bytes):
            lan_b = parse_mac_bytes(dtfb["lan_mac"])
            lan_src = "dt" if lan_b else ""
        if not lan_b:
            lan_b = derive_chip_mac("lan0")
            lan_src = "soc-efuse"

        lan1_b = derive_chip_mac("lan1")

        wifi_b = parse_mac_bytes(fraw.get("wifi_mac", ""))
        wifi_src = "factory" if wifi_b else ""
        if not wifi_b and isinstance(dtfb.get("wifi_mac"), bytes):
            wifi_b = parse_mac_bytes(dtfb["wifi_mac"])
            wifi_src = "dt" if wifi_b else ""
        if not wifi_b:
            wifi_b = derive_chip_mac("wifi")
            wifi_src = "soc-efuse"

        bt_b = parse_mac_bytes(fraw.get("bt_mac", ""))
        bt_src = "factory" if bt_b else ""
        if not bt_b and isinstance(dtfb.get("bt_mac"), bytes):
            bt_b = parse_mac_bytes(dtfb["bt_mac"])
            bt_src = "dt" if bt_b else ""
        if not bt_b:
            bt_b = derive_chip_mac("bt")
            bt_src = "soc-efuse"

        data = {
            "FACTORY_CHECKED": "1" if factory_checked else "0",
            "BOARD_SN": board_sn,
            "PHONE_SN": phone_sn,
            "LAN_MAC": fmt_mac(lan_b),
            "LAN1_MAC": fmt_mac(lan1_b),
            "WIFI_MAC": fmt_mac(wifi_b),
            "BT_MAC": fmt_mac(bt_b, upper=True),
            "LAN_SOURCE": lan_src,
            "WIFI_SOURCE": wifi_src,
            "BT_SOURCE": bt_src,
        }
        if factory_checked:
            tmp = CACHE_DIR / "factory.json.tmp"
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, CACHE_JSON)
        return data


def apply_net_mac(ifname: str) -> int:
    if is_legacy_vendor_kernel():
        return 0
    net_dir = pathlib.Path("/sys/class/net") / ifname
    if not net_dir.is_dir():
        return 0

    ident = load_identity()
    if ifname.startswith(("wlan", "wl")):
        target_mac = ident["WIFI_MAC"]
        target_src = ident["WIFI_SOURCE"]
    elif ifname == "eth0" or ifname.startswith("swp"):
        target_mac = ident["LAN_MAC"]
        target_src = ident["LAN_SOURCE"]
    else:
        return 0

    try:
        cur_mac = (net_dir / "address").read_text(errors="ignore").strip().lower()
    except OSError:
        return 0
    try:
        assign_type = int((net_dir / "addr_assign_type").read_text(errors="ignore").strip())
    except (OSError, ValueError):
        assign_type = 0

    if cur_mac == target_mac.lower():
        return 0

    is_placeholder = cur_mac.startswith(GENERIC_PLACEHOLDER_PREFIXES) or assign_type == 1
    if not is_placeholder and target_src not in ("factory", "dt"):
        return 0

    try:
        flags = int((net_dir / "flags").read_text(errors="ignore").strip(), 16)
    except (OSError, ValueError):
        flags = 0
    was_up = bool(flags & 0x1)
    if was_up:
        subprocess.run(["ip", "link", "set", "dev", ifname, "down"], capture_output=True, timeout=5)
    subprocess.run(["ip", "link", "set", "dev", ifname, "address", target_mac], capture_output=True, timeout=5)
    if was_up:
        subprocess.run(["ip", "link", "set", "dev", ifname, "up"], capture_output=True, timeout=5)
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "env"
    if cmd == "apply-net" and len(sys.argv) >= 3:
        return apply_net_mac(sys.argv[2])
    ident = load_identity()
    if cmd == "json":
        sys.stdout.write(json.dumps(ident, indent=2) + "\n")
    elif cmd in ("LAN_MAC", "WIFI_MAC", "BT_MAC", "BOARD_SN", "PHONE_SN"):
        sys.stdout.write(ident.get(cmd, "") + "\n")
    else:
        for k, v in ident.items():
            sys.stdout.write(f"{k}={shlex.quote(v)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

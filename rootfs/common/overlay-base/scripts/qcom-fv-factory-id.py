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


def _read_soc_identity() -> tuple[int, int]:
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
    return soc_id, serial_num


def derive_chip_mac(role: str) -> bytes:
    soc_id, serial_num = _read_soc_identity()
    role_bytes = role.encode("ascii", errors="ignore")[:7].ljust(8, b"\x00")
    seed = QCOM_HW_UUID_NS + struct.pack("<II", soc_id, serial_num) + role_bytes
    digest = bytearray(hashlib.sha256(seed).digest()[:6])
    digest[0] = (digest[0] & 0xFE) | 0x02
    return bytes(digest)


def derive_dsa_port_mac(lan_mac: bytes, port_name: str, used: set[bytes] | None = None) -> bytes:
    """Derive a permanent, board- and port-unique IEEE locally-administered unicast MAC for swp2..N."""
    soc_id, serial_num = _read_soc_identity()
    port_bytes = port_name.strip().lower().encode("ascii", errors="ignore")[:16]
    seed = QCOM_HW_UUID_NS + struct.pack("<II", soc_id, serial_num) + lan_mac + port_bytes
    digest = bytearray(hashlib.sha256(seed).digest()[:6])
    digest[0] = (digest[0] & 0xFE) | 0x02
    if not any(digest[1:]):
        digest[5] = 0x01
    if used is not None:
        while bytes(digest) in used:
            digest[5] = (digest[5] + 1) & 0xFF
            if not any(digest[1:]):
                digest[5] = 0x01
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


def sanitize_line(raw: str, min_len: int = 2) -> str:
    s = ""
    for line in raw.replace("\r", "\n").split("\n"):
        cand = " ".join(line.replace("\x00", "").split())
        if cand:
            s = cand
            break
    if len(s) < min_len or not all(0x20 <= ord(c) <= 0x7E for c in s):
        return ""
    if all(c in "0 " for c in s):
        return ""
    return s


def read_factory_partition_ro() -> tuple[bool, dict[str, str]]:
    part = find_factory_block_dev()
    if part is None:
        return False, {}
    want = {
        "board_sn": "sn.txt",
        "phone_sn": "phoneSN.txt",
        "lan_mac": "lanmac.txt",
        "lan1_mac": "lan1mac.txt",
        "wifi_mac": "wifimac.txt",
        "bt_mac": "btmac.txt",
        "board_txt": "board.txt",
        "model_txt": "model.txt",
        "vendor_txt": "vendor.txt",
    }
    try:
        return True, read_ext4_root_files_ro(part, want)
    except OSError:
        return False, {}


def _dt_node_compat_tokens(node_dir: pathlib.Path) -> list[str]:
    cp = node_dir / "compatible"
    if not cp.is_file():
        return []
    try:
        raw = cp.read_bytes()
    except OSError:
        return []
    return [t.decode("ascii", errors="ignore").lower() for t in raw.split(b"\x00") if t]


def read_dt_fallbacks() -> dict[str, bytes | str]:
    out: dict[str, bytes | str] = {}
    dt_root = pathlib.Path("/proc/device-tree")
    chosen = dt_root / "chosen"

    if (dt_root / "model").is_file():
        try:
            out["dt_model"] = sanitize_line((dt_root / "model").read_bytes().decode("ascii", errors="ignore"))
        except OSError:
            pass

    for key, prop, line_mode in (
        ("board_sn", "qcom,board-serial", False),
        ("phone_sn", "qcom,device-serial", False),
        ("board_variant", "qcom,board-variant", True),
    ):
        p = chosen / prop
        if p.is_file():
            try:
                txt = p.read_bytes().decode("ascii", errors="ignore")
                out[key] = sanitize_line(txt) if line_mode else sanitize_token(txt)
            except OSError:
                pass

    for key, prop, fmt_hex in (
        ("soc_id", "qcom,msm-id", False),
        ("board_id", "qcom,board-id", True),
    ):
        p = chosen / prop
        if p.is_file():
            try:
                raw = p.read_bytes()
                if len(raw) >= 4:
                    val = struct.unpack(">I", raw[:4])[0]
                    out[key] = f"0x{val:06x}" if fmt_hex else str(val)
            except OSError:
                pass

    if dt_root.is_dir():
        for dirpath, _dirnames, filenames in os.walk(dt_root):
            has_mac = "local-mac-address" in filenames
            has_bd = "local-bd-address" in filenames
            if not has_mac and not has_bd:
                continue
            nd = pathlib.Path(dirpath)
            nname = nd.name.lower()
            compats = _dt_node_compat_tokens(nd)

            if has_mac:
                try:
                    raw = (nd / "local-mac-address").read_bytes()
                except OSError:
                    raw = b""
                mb = parse_mac_bytes(raw) if len(raw) == 6 else None
                if mb:
                    is_wifi = nname.startswith("wifi") or any(
                        "17cb,1107" in c or "17cb,1103" in c or "ath11k" in c or "ath12k" in c
                        for c in compats
                    )
                    is_eth = nname.startswith("ethernet") or any(
                        "1179,0220" in c or "ethernet" in c for c in compats
                    )
                    if is_wifi and "wifi_mac" not in out:
                        out["wifi_mac"] = mb
                    elif is_eth:
                        if nname.endswith("@0,1") or nname.endswith(",1"):
                            out.setdefault("lan1_mac", mb)
                        else:
                            out.setdefault("lan_mac", mb)

            if has_bd and "bt_mac" not in out:
                is_bt = nname.startswith("bluetooth") or any(
                    "wcn7850-bt" in c or "wcn6855-bt" in c or "-bt" in c for c in compats
                )
                if is_bt:
                    try:
                        raw = (nd / "local-bd-address").read_bytes()
                        if len(raw) == 6:
                            mb = parse_mac_bytes(raw[::-1])
                            if mb:
                                out["bt_mac"] = mb
                    except OSError:
                        pass

    return out


def _cache_is_complete(cached: dict[str, str]) -> bool:
    return cached.get("FACTORY_CHECKED") == "1" and all(
        k in cached for k in ("SWP1_MAC", "SWP2_MAC", "SWP3_MAC", "SWP4_MAC")
    )


def load_identity() -> dict[str, str]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if CACHE_JSON.is_file():
        try:
            cached = json.loads(CACHE_JSON.read_text(encoding="utf-8"))
            if _cache_is_complete(cached):
                return cached
        except Exception:
            pass

    with open(LOCK_FILE, "w", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        if CACHE_JSON.is_file():
            try:
                cached = json.loads(CACHE_JSON.read_text(encoding="utf-8"))
                if _cache_is_complete(cached):
                    return cached
            except Exception:
                pass

        factory_checked, fraw = read_factory_partition_ro()
        dtfb = read_dt_fallbacks()

        board_sn = sanitize_token(fraw.get("board_sn", "")) or str(dtfb.get("board_sn", ""))
        phone_sn = sanitize_token(fraw.get("phone_sn", "")) or str(dtfb.get("phone_sn", ""))
        board_variant = (
            sanitize_line(fraw.get("board_txt", ""))
            or sanitize_line(fraw.get("model_txt", ""))
            or str(dtfb.get("board_variant", ""))
        )
        board_model = (
            sanitize_line(fraw.get("model_txt", ""))
            or str(dtfb.get("dt_model", ""))
            or board_variant
        )
        board_vendor = sanitize_line(fraw.get("vendor_txt", ""))

        lan_b = parse_mac_bytes(fraw.get("lan_mac", ""))
        lan_src = "factory" if lan_b else ""
        if not lan_b and isinstance(dtfb.get("lan_mac"), bytes):
            lan_b = parse_mac_bytes(dtfb["lan_mac"])
            lan_src = "dt" if lan_b else ""
        if not lan_b:
            lan_b = derive_chip_mac("lan0")
            lan_src = "soc-efuse"

        lan1_b = parse_mac_bytes(fraw.get("lan1_mac", ""))
        lan1_src = "factory" if lan1_b else ""
        if not lan1_b and isinstance(dtfb.get("lan1_mac"), bytes):
            lan1_b = parse_mac_bytes(dtfb["lan1_mac"])
            lan1_src = "dt" if lan1_b else ""
        if not lan1_b:
            lan1_b = derive_chip_mac("lan1")
            lan1_src = "soc-efuse"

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

        used_macs: set[bytes] = {lan_b, lan1_b, wifi_b, bt_b}
        swp_macs: dict[str, str] = {"SWP1_MAC": fmt_mac(lan_b)}
        for idx in (2, 3, 4):
            pname = f"swp{idx}"
            sb = derive_dsa_port_mac(lan_b, pname, used=used_macs)
            used_macs.add(sb)
            swp_macs[f"SWP{idx}_MAC"] = fmt_mac(sb)

        data = {
            "FACTORY_CHECKED": "1" if factory_checked else "0",
            "BOARD_SN": board_sn,
            "PHONE_SN": phone_sn,
            "BOARD_MODEL": board_model,
            "BOARD_VENDOR": board_vendor,
            "BOARD_VARIANT": board_variant,
            "BOARD_ID": str(dtfb.get("board_id", "")),
            "SOC_ID": str(dtfb.get("soc_id", "")),
            "LAN_MAC": fmt_mac(lan_b),
            "LAN1_MAC": fmt_mac(lan1_b),
            **swp_macs,
            "WIFI_MAC": fmt_mac(wifi_b),
            "BT_MAC": fmt_mac(bt_b, upper=True),
            "LAN_SOURCE": lan_src,
            "LAN1_SOURCE": lan1_src,
            "WIFI_SOURCE": wifi_src,
            "BT_SOURCE": bt_src,
        }
        if factory_checked:
            tmp = CACHE_DIR / "factory.json.tmp"
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, CACHE_JSON)
        return data


def _is_secondary_lan_iface(ifname: str, net_dir: pathlib.Path) -> bool:
    dev_link = net_dir / "device"
    if dev_link.exists():
        try:
            dev_name = dev_link.resolve().name.lower()
            if dev_name.endswith(".1"):
                return True
            if dev_name.endswith(".0"):
                return False
        except OSError:
            pass
    return ifname in ("eth1", "eno1", "enp1s0") or ifname.endswith("f1")


def apply_net_mac(ifname: str) -> int:
    if is_legacy_vendor_kernel():
        return 0
    if ifname.startswith("usb"):
        return 0
    net_dir = pathlib.Path("/sys/class/net") / ifname
    if not net_dir.is_dir():
        return 0
    try:
        dev_real = str((net_dir / "device").resolve())
        if "/usb" in dev_real:
            return 0
    except OSError:
        pass

    ident = load_identity()
    if ifname.startswith(("wlan", "wl")):
        target_mac = ident["WIFI_MAC"]
        target_src = ident["WIFI_SOURCE"]
    elif ifname == "swp1":
        target_mac = ident.get("SWP1_MAC", ident["LAN_MAC"])
        target_src = ident["LAN_SOURCE"]
    elif ifname.startswith("swp"):
        key = f"{ifname.upper()}_MAC"
        if key in ident:
            target_mac = ident[key]
        else:
            base_b = parse_mac_bytes(ident["LAN_MAC"]) or derive_chip_mac("lan0")
            target_mac = fmt_mac(derive_dsa_port_mac(base_b, ifname))
        target_src = "dsa-derived"
    elif ifname.startswith(("eth", "en")):
        if _is_secondary_lan_iface(ifname, net_dir):
            target_mac = ident.get("LAN1_MAC", ident["LAN_MAC"])
            target_src = ident.get("LAN1_SOURCE", ident["LAN_SOURCE"])
        else:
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
    if target_src != "dsa-derived" and not is_placeholder and target_src not in ("factory", "dt"):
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
    elif cmd in (
        "LAN_MAC",
        "LAN1_MAC",
        "SWP1_MAC",
        "SWP2_MAC",
        "SWP3_MAC",
        "SWP4_MAC",
        "WIFI_MAC",
        "BT_MAC",
        "BOARD_SN",
        "PHONE_SN",
        "BOARD_MODEL",
        "BOARD_VENDOR",
        "BOARD_VARIANT",
        "BOARD_ID",
        "SOC_ID",
    ):
        sys.stdout.write(ident.get(cmd, "") + "\n")
    else:
        for k, v in ident.items():
            sys.stdout.write(f"{k}={shlex.quote(v)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

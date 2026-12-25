#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Configure Qualcomm WCN7850/WCN6855 Bluetooth public BD_ADDR and power on hci0.

Reads single-board calibrated BD_ADDR from `/dev/disk/by-partlabel/factory`
(`btmac.txt`, read-only via `qcom-fv-factory-id`), falling back to DT
`local-bd-address` or deterministic 32-bit SoC eFuse serial derivation.
"""

import fcntl
import os
import pathlib
import socket
import struct
import subprocess
import sys
import time

if os.uname().release.startswith(("5.15.", "5.4.")):
    raise SystemExit(0)

HCI_DEV_NONE = 0xFFFF
HCI_CHANNEL_RAW = 0
HCI_CHANNEL_CONTROL = 3
HCIDEVDOWN = 0x400448CA  # _IOW('H', 202, int)

MGMT_EV_CMD_COMPLETE = 0x0001
MGMT_EV_CMD_STATUS = 0x0002

MGMT_OP_READ_INFO = 0x0004
MGMT_OP_SET_POWERED = 0x0005
MGMT_OP_SET_PUBLIC_ADDRESS = 0x0039
MGMT_OP_READ_EXT_INDEX_LIST = 0x003C


def resolve_target_bdaddr() -> tuple[bytes, str]:
    helper = pathlib.Path("/usr/local/sbin/qcom-fv-factory-id")
    if helper.is_file():
        try:
            r = subprocess.run(
                [sys.executable, str(helper), "json"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if r.returncode == 0:
                import json

                d = json.loads(r.stdout)
                mac_s = d.get("BT_MAC", "")
                hx = "".join(c for c in mac_s if c in "0123456789abcdefABCDEF")
                if len(hx) == 12:
                    return bytes.fromhex(hx), d.get("BT_SOURCE", "factory")
        except Exception:
            pass

    model = ""
    dt_model = pathlib.Path("/sys/firmware/devicetree/base/model")
    if dt_model.is_file():
        model = dt_model.read_text(encoding="utf-8", errors="ignore").lower()
    oui1 = 0x64 if ("6490" in model or "fv01" in model) else 0x85
    oui2 = 0x90 if oui1 == 0x64 else 0x50

    soc_sn = pathlib.Path("/sys/devices/soc0/serial_number")
    if soc_sn.is_file():
        raw = soc_sn.read_text(encoding="utf-8", errors="ignore").strip()
        if raw.isdigit():
            val = int(raw) & 0xFFFFFFFF
            return bytes([0x02, oui1]) + val.to_bytes(4, "big"), "soc-efuse"
    return bytes([0x02, oui1, oui2, 0x00, 0x00, 0x01]), "fallback"


def hci_dev_down(idx: int) -> None:
    raw_sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        fcntl.ioctl(raw_sock.fileno(), HCIDEVDOWN, idx)
    except OSError:
        pass
    finally:
        raw_sock.close()


def mgmt_cmd(sock: socket.socket, opcode: int, index: int, payload: bytes = b"") -> tuple[int, bytes]:
    hdr = struct.pack("<HHH", opcode, index, len(payload))
    sock.sendall(hdr + payload)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        pkt = sock.recv(1024)
        if len(pkt) < 9:
            continue
        ev, _ev_idx, plen = struct.unpack_from("<HHH", pkt, 0)
        body = pkt[6 : 6 + plen]
        if ev == MGMT_EV_CMD_COMPLETE and len(body) >= 3:
            rp_op, status = struct.unpack_from("<HB", body, 0)
            if rp_op == opcode:
                return status, body[3:]
        elif ev == MGMT_EV_CMD_STATUS and len(body) >= 3:
            rp_op, status = struct.unpack_from("<HB", body, 0)
            if rp_op == opcode:
                return status, b""
    return 0x08, b""


def read_ext_list(sock: socket.socket) -> list[tuple[int, int]]:
    status, rp = mgmt_cmd(sock, MGMT_OP_READ_EXT_INDEX_LIST, HCI_DEV_NONE)
    if status != 0 or len(rp) < 2:
        return []
    (count,) = struct.unpack_from("<H", rp, 0)
    res = []
    offset = 2
    for _ in range(count):
        if offset + 4 > len(rp):
            break
        idx, ctrl_type, _bus = struct.unpack_from("<HBB", rp, offset)
        offset += 4
        res.append((idx, ctrl_type))
    return res


def read_current_bdaddr(sock: socket.socket, idx: int) -> bytes | None:
    status, rp = mgmt_cmd(sock, MGMT_OP_READ_INFO, idx)
    if status != 0 or len(rp) < 6:
        return None
    return rp[:6][::-1]


def main() -> int:
    subprocess.run(["rfkill", "unblock", "bluetooth"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)

    for _ in range(15):
        if pathlib.Path("/sys/class/bluetooth/hci0").is_dir():
            break
        time.sleep(1.0)
    else:
        return 0

    target_be, target_src = resolve_target_bdaddr()
    target_str = ":".join(f"{b:02X}" for b in target_be)
    target_le = target_be[::-1]

    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    sock.settimeout(10.0)
    try:
        sock.bind((HCI_DEV_NONE, HCI_CHANNEL_CONTROL))
        entries = []
        wait_deadline = time.monotonic() + 15.0
        while time.monotonic() < wait_deadline:
            entries = read_ext_list(sock)
            if entries:
                break
            time.sleep(0.5)

        need_wait_configured = False
        for idx, ctrl_type in entries:
            need_set_addr = False
            if ctrl_type == 0x01:
                need_set_addr = True
            elif ctrl_type == 0x00:
                cur_be = read_current_bdaddr(sock, idx)
                if cur_be and cur_be != target_be:
                    if cur_be[:3] == b"\x00\x00\x00" or target_src == "factory":
                        need_set_addr = True

            if need_set_addr:
                if ctrl_type == 0x00:
                    mgmt_cmd(sock, MGMT_OP_SET_POWERED, idx, b"\x00")
                hci_dev_down(idx)
                time.sleep(0.1)
                st_addr, _ = mgmt_cmd(sock, MGMT_OP_SET_PUBLIC_ADDRESS, idx, target_le)
                sys.stderr.write(
                    f"qcom-fv-bt-ready: hci{idx} set BD_ADDR {target_str} [{target_src}] (status=0x{st_addr:02x})\n"
                )
                if st_addr == 0:
                    need_wait_configured = True

        if need_wait_configured:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                entries = read_ext_list(sock)
                if any(ctrl_type == 0x00 for _idx, ctrl_type in entries):
                    break
                time.sleep(0.4)
        else:
            entries = read_ext_list(sock)

        for idx, ctrl_type in entries:
            if ctrl_type == 0x00:
                st_pwr, _ = mgmt_cmd(sock, MGMT_OP_SET_POWERED, idx, b"\x01")
                sys.stderr.write(f"qcom-fv-bt-ready: hci{idx} powered on (status=0x{st_pwr:02x})\n")
    finally:
        sock.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

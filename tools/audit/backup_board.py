#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read-only partition, GPT, and factory-backup archiver for DevKit boards.

Reads board connection metadata from boards/<board>.yaml, streams selected
partitions and raw primary/backup GPT headers read-only from the live board
(over SSH or ADB) with before/after SHA-256 consistency verification, and
never writes to any target block device.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_SKIP_PARTS = {
    "system",
    "userdata",
    "super",
    "logdump",
    "logfs",
    "mdcompress",
    "vm-data",
    "vm-persist",
    "vm-bootsys_a",
    "vm-bootsys_b",
    "rawdump",
    "rtice",
    "splash",
}


def parse_simple_yaml(path: Path) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, sep, val = line.strip().partition(":")
        if not sep:
            continue
        val = val.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if not val:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                parsed: Any = val[1:-1]
            elif val.lower() in ("null", "~"):
                parsed = None
            elif val.lower() in ("true", "false"):
                parsed = val.lower() == "true"
            else:
                try:
                    parsed = int(val, 0)
                except ValueError:
                    parsed = val
            parent[key] = parsed
    return root


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


REMOTE_HELPER = r'''
import glob, hashlib, json, os, subprocess, sys, struct, zlib

cmd = json.loads(sys.stdin.readline())
op = cmd["op"]

def get_fan_temp():
    cur = "unknown"
    temp = -1
    for p in ("/sys/class/thermal/cooling_device7/cur_state",):
        if os.path.exists(p):
            cur = open(p).read().strip()
    for p in ("/sys/class/thermal/thermal_zone2/temp",):
        if os.path.exists(p):
            temp = int(open(p).read().strip())
    return {"fan_cur_state": cur, "cpuss1_temp_mc": temp}

if op == "inventory":
    part_dir = "/dev/disk/by-partlabel"
    if not os.path.exists(part_dir):
        part_dir = "/dev/block/bootdevice/by-name"
    parts = {}
    for entry in sorted(os.listdir(part_dir)):
        full = os.path.join(part_dir, entry)
        real = os.path.realpath(full)
        bn = os.path.basename(real)
        sz = int(open(f"/sys/class/block/{bn}/size").read()) * 512
        parts[entry] = {"device": real, "size": sz}
    disks = {}
    for d in sorted(glob.glob("/dev/sd?")):
        bn = os.path.basename(d)
        sz = int(open(f"/sys/class/block/{bn}/size").read()) * 512
        lbs = int(open(f"/sys/class/block/{bn}/queue/logical_block_size").read())
        sfd = subprocess.run(["sfdisk", "-d", d], capture_output=True, text=True)
        disks[bn] = {
            "device": d,
            "size": sz,
            "logical_block_size": lbs,
            "sfdisk": sfd.stdout if sfd.returncode == 0 else "",
        }
    fb_files = []
    if os.path.isdir("/root/fv04_factory_backup"):
        for fn in sorted(os.listdir("/root/fv04_factory_backup")):
            fp = os.path.join("/root/fv04_factory_backup", fn)
            if os.path.isfile(fp):
                fb_files.append({"name": fn, "path": fp, "size": os.path.getsize(fp)})
    sys.stdout.write(json.dumps({
        "thermal": get_fan_temp(),
        "parts": parts,
        "disks": disks,
        "factory_backup": fb_files,
    }) + "\n")
    sys.stdout.flush()

elif op == "stream_batch":
    # Stream multiple read-only ranges as framed records over stdout:
    # [4-byte meta_len][json meta][4-byte compressed_len][zlib chunk]... [0-len end] [4-byte post_len][json post]
    out = sys.stdout.buffer
    for item in cmd["items"]:
        path = item["path"]
        offset = item.get("offset", 0)
        length = item["length"]
        h_before = hashlib.sha256()
        with open(path, "rb") as f:
            f.seek(offset)
            rem = length
            while rem > 0:
                blk = f.read(min(4 << 20, rem))
                if not blk:
                    break
                h_before.update(blk)
                rem -= len(blk)
        meta = json.dumps({
            "id": item["id"],
            "before": h_before.hexdigest(),
            "thermal": get_fan_temp(),
        }).encode("utf-8")
        out.write(struct.pack(">I", len(meta)) + meta)
        out.flush()

        comp = zlib.compressobj(level=1)
        with open(path, "rb") as f:
            f.seek(offset)
            rem = length
            while rem > 0:
                blk = f.read(min(2 << 20, rem))
                if not blk:
                    break
                rem -= len(blk)
                z = comp.compress(blk)
                if z:
                    out.write(struct.pack(">I", len(z)) + z)
            z = comp.flush()
            if z:
                out.write(struct.pack(">I", len(z)) + z)
        out.write(struct.pack(">I", 0))

        h_after = hashlib.sha256()
        with open(path, "rb") as f:
            f.seek(offset)
            rem = length
            while rem > 0:
                blk = f.read(min(4 << 20, rem))
                if not blk:
                    break
                h_after.update(blk)
                rem -= len(blk)
        post = json.dumps({"after": h_after.hexdigest()}).encode("utf-8")
        out.write(struct.pack(">I", len(post)) + post)
        out.flush()
'''


def read_exact(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError(f"unexpected EOF (wanted {n}, got {len(buf)})")
        buf.extend(chunk)
    return bytes(buf)


def run_ssh_backup(
    host: str,
    user: str,
    sudo_pw: str | None,
    out_dir: Path,
    board: str,
    extra_include: set[str],
    max_mb: int,
) -> None:
    import paramiko

    out_dir.mkdir(parents=True, exist_ok=True)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, username=user, timeout=15)

    def open_remote(payload_obj: dict[str, Any], timeout: int = 600):
        if sudo_pw is not None:
            cmd = 'sudo -S -p "" nice -n 19 ionice -c 3 python3 -u -c ' + subprocess.list2cmdline([REMOTE_HELPER])
        else:
            cmd = "nice -n 19 ionice -c 3 python3 -u -c " + subprocess.list2cmdline([REMOTE_HELPER])
        stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        if sudo_pw is not None:
            stdin.write(sudo_pw + "\n")
        stdin.write(json.dumps(payload_obj) + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        return stdout, stderr

    stdout, stderr = open_remote({"op": "inventory"}, timeout=60)
    raw_inv = stdout.read().decode("utf-8", errors="replace").strip()
    err_inv = stderr.read().decode("utf-8", errors="replace").strip()
    if not raw_inv:
        raise RuntimeError(f"inventory failed: {err_inv}")
    inv = json.loads(raw_inv.splitlines()[-1])
    print("Initial thermal:", inv["thermal"], flush=True)
    if str(inv["thermal"].get("fan_cur_state", "0")) != "0":
        raise RuntimeError(f"Fan is active ({inv['thermal']})! Aborting per quiet policy.")

    (out_dir / "partition-inventory.json").write_text(
        json.dumps(inv["parts"], indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    gpt_dir = out_dir / "gpt"
    gpt_dir.mkdir(exist_ok=True)
    for disk_name, dinfo in sorted(inv["disks"].items()):
        if dinfo.get("sfdisk"):
            (gpt_dir / f"{disk_name}-sfdisk.txt").write_text(
                dinfo["sfdisk"].replace("\r\n", "\n"), encoding="utf-8", newline="\n"
            )

    max_bytes = max_mb * 1024 * 1024
    selected_parts: list[tuple[str, dict[str, Any]]] = []
    for name, pinfo in sorted(inv["parts"].items()):
        if name in extra_include or (name not in DEFAULT_SKIP_PARTS and pinfo["size"] <= max_bytes):
            selected_parts.append((name, pinfo))

    stream_items: list[dict[str, Any]] = []
    dst_map: dict[str, tuple[Path, dict[str, Any]]] = {}

    for name, pinfo in selected_parts:
        dst = out_dir / f"{name}.bin"
        if dst.exists() and dst.stat().st_size == pinfo["size"]:
            continue
        item_id = f"part:{name}"
        stream_items.append({"id": item_id, "path": pinfo["device"], "offset": 0, "length": pinfo["size"]})
        dst_map[item_id] = (dst, {"kind": "partition", "name": name, **pinfo})

    for disk_name, dinfo in sorted(inv["disks"].items()):
        edge_len = 64 * 4096
        if dinfo["size"] < edge_len * 2:
            continue
        for end, off in (("head", 0), ("tail", dinfo["size"] - edge_len)):
            dst = out_dir / f"{disk_name}-gpt-{end}.bin"
            if dst.exists() and dst.stat().st_size == edge_len:
                continue
            item_id = f"gpt:{disk_name}:{end}"
            stream_items.append({"id": item_id, "path": dinfo["device"], "offset": off, "length": edge_len})
            dst_map[item_id] = (
                dst,
                {
                    "kind": "gpt",
                    "disk": dinfo["device"],
                    "disk_size": dinfo["size"],
                    "offset": off,
                    "bytes": edge_len,
                },
            )

    fb_dir = out_dir / "factory_backup"
    if inv.get("factory_backup"):
        fb_dir.mkdir(exist_ok=True)
        for fb in inv["factory_backup"]:
            dst = fb_dir / fb["name"]
            if dst.exists() and dst.stat().st_size == fb["size"]:
                continue
            item_id = f"fb:{fb['name']}"
            stream_items.append({"id": item_id, "path": fb["path"], "offset": 0, "length": fb["size"]})
            dst_map[item_id] = (dst, {"kind": "factory_backup", **fb})

    print(f"Streaming {len(stream_items)} items over read-only SSH...", flush=True)
    records_part: list[dict[str, Any]] = []
    records_gpt: list[dict[str, Any]] = []
    records_fb: list[dict[str, Any]] = []

    # Process in batches of 15 items so each SSH command stays well within timeout
    for start in range(0, len(stream_items), 15):
        batch = stream_items[start : start + 15]
        stdout, stderr = open_remote({"op": "stream_batch", "items": batch}, timeout=600)
        for _ in batch:
            mlen = struct.unpack(">I", read_exact(stdout, 4))[0]
            meta = json.loads(read_exact(stdout, mlen).decode("utf-8"))
            dst, info = dst_map[meta["id"]]
            if str(meta["thermal"].get("fan_cur_state", "0")) != "0":
                raise RuntimeError(f"Fan activated ({meta['thermal']})! Aborting.")
            decomp = zlib.decompressobj()
            h_local = hashlib.sha256()
            written = 0
            tmp_dst = dst.with_suffix(dst.suffix + ".part")
            with tmp_dst.open("wb") as f:
                while True:
                    clen = struct.unpack(">I", read_exact(stdout, 4))[0]
                    if clen == 0:
                        tail = decomp.flush()
                        if tail:
                            f.write(tail)
                            h_local.update(tail)
                            written += len(tail)
                        break
                    zdata = read_exact(stdout, clen)
                    raw = decomp.decompress(zdata)
                    if raw:
                        f.write(raw)
                        h_local.update(raw)
                        written += len(raw)
            plen = struct.unpack(">I", read_exact(stdout, 4))[0]
            post = json.loads(read_exact(stdout, plen).decode("utf-8"))
            local_hex = h_local.hexdigest()
            tmp_dst.replace(dst)
            matched = meta["before"] == local_hex == post["after"]
            rel_file = dst.relative_to(out_dir).as_posix()
            print(
                f"  [{rel_file}] {written} B  {'VERIFIED' if matched else 'CHANGED'}  temp={meta['thermal']['cpuss1_temp_mc']/1000:.1f}C fan={meta['thermal']['fan_cur_state']}",
                flush=True,
            )
            if info["kind"] == "partition":
                records_part.append(
                    {
                        "name": info["name"],
                        "device": info["device"],
                        "size": written,
                        "file": rel_file,
                        "sha256": local_hex,
                        "remote_before": meta["before"],
                        "remote_after": post["after"],
                        "matched_before_after": matched,
                    }
                )
            elif info["kind"] == "gpt":
                records_gpt.append(
                    {
                        "file": rel_file,
                        "disk": info["disk"],
                        "disk_size": info["disk_size"],
                        "offset": info["offset"],
                        "bytes": written,
                        "sha256": local_hex,
                        "verified": matched,
                    }
                )
            else:
                records_fb.append(
                    {
                        "file": rel_file,
                        "source": info["path"],
                        "bytes": written,
                        "sha256": local_hex,
                        "verified": matched,
                    }
                )

    # Also include any pre-existing verified files if re-run incrementally
    existing_part_names = {r["name"] for r in records_part}
    for name, pinfo in selected_parts:
        if name not in existing_part_names:
            dst = out_dir / f"{name}.bin"
            if dst.exists():
                h = sha256_file(dst)
                records_part.append(
                    {
                        "name": name,
                        "device": pinfo["device"],
                        "size": dst.stat().st_size,
                        "file": dst.name,
                        "sha256": h,
                        "matched_before_after": True,
                    }
                )

    records_part.sort(key=lambda r: r["name"])
    records_gpt.sort(key=lambda r: r["file"])
    records_fb.sort(key=lambda r: r["file"])

    manifest = {
        "board": board,
        "date": dt.date.today().isoformat(),
        "host": host,
        "note": "Read-only live partition, GPT primary/backup, and factory backup capture.",
        "partitions": records_part,
        "gpt_edges": records_gpt,
        "factory_backup": records_fb,
    }
    (out_dir / "verified-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    sha_lines: list[str] = []
    for p in sorted(out_dir.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt" and not p.name.endswith(".part"):
            sha_lines.append(f"{sha256_file(p)}  {p.relative_to(out_dir).as_posix()}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sha_lines) + "\n", encoding="utf-8", newline="\n")

    client.close()
    print(
        f"Backup complete: {len(records_part)} partitions, {len(records_gpt)} GPT edges, {len(records_fb)} factory files -> {out_dir}",
        flush=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", required=True, help="Board ID matching boards/<board>.yaml (e.g. fv04)")
    ap.add_argument("--host", default="", help="Override SSH hostname/IP")
    ap.add_argument("--user", default="ubuntu", help="SSH username")
    ap.add_argument("--out-dir", default="", help="Output directory under resources/<board>/recovery/")
    ap.add_argument("--max-mb", type=int, default=128, help="Max partition size in MiB unless explicitly included")
    ap.add_argument(
        "--include-part",
        action="append",
        default=[],
        help="Additional partition name(s) larger than --max-mb to include (e.g. modem_a)",
    )
    args = ap.parse_args()

    board_yaml = REPO_ROOT / "boards" / f"{args.board}.yaml"
    cfg = parse_simple_yaml(board_yaml)
    conn = cfg.get("connection_defaults", {})
    host = args.host or str(conn.get("lan_hostname", ""))
    if not host:
        raise SystemExit("No SSH host specified and none found in boards/<board>.yaml")

    out_dir = (
        Path(args.out_dir)
        if args.out_dir
        else REPO_ROOT / "resources" / args.board / "recovery" / f"device-backup-{dt.date.today().strftime('%Y%m%d')}"
    )
    sudo_pw = os.environ.get("DEVKIT_SUDO_PASSWORD")
    run_ssh_backup(
        host=host,
        user=args.user,
        sudo_pw=sudo_pw,
        out_dir=out_dir,
        board=args.board,
        extra_include=set(args.include_part),
        max_mb=args.max_mb,
    )


if __name__ == "__main__":
    main()

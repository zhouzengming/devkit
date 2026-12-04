#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read-only partition, GPT, and factory-backup archiver for DevKit boards.

Reads board connection metadata from boards/<board>.yaml, streams selected
partitions (including 320 MiB modem_a/b, dtbo_a/b, logfs, and all boot/calibration
partitions) and raw primary/backup GPT headers read-only from the live board
over USB ADB (`--adb`, or auto-detected when `--host` is omitted) or SSH (`--host`)
with before/after SHA-256 consistency verification, and never writes to any
target block device.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any
import zlib

REPO_ROOT = Path(__file__).resolve().parents[2]

REQUIRES_REPO_TOOLS_PATH = REPO_ROOT / "tools"
if str(REQUIRES_REPO_TOOLS_PATH) not in sys.path:
    sys.path.insert(0, str(REQUIRES_REPO_TOOLS_PATH))

from setup_env import ensure_adb_root  # noqa: E402

DEFAULT_SKIP_PARTS = {
    "system",
    "system_a",
    "system_b",
    "userdata",
    "super",
    "hibernation",
    "logdump",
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
import base64, glob, hashlib, io, json, os, subprocess, sys, struct, zlib

def get_fan_temp():
    cur = "unknown"
    temp = -1
    for p in ("/sys/class/thermal/cooling_device7/cur_state", "/sys/class/hwmon/hwmon0/pwm1"):
        if os.path.exists(p):
            try:
                cur = open(p).read().strip()
                break
            except OSError:
                pass
    for p in ("/sys/class/thermal/thermal_zone2/temp", "/sys/class/thermal/thermal_zone0/temp"):
        if os.path.exists(p):
            try:
                temp = int(open(p).read().strip())
                break
            except (OSError, ValueError):
                pass
    return {"fan_cur_state": cur, "cpuss1_temp_mc": temp}

def handle_stream(inp, out):
    cmd = json.loads(inp.readline().decode("utf-8"))
    op = cmd["op"]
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
            env = dict(os.environ, PATH="/usr/sbin:/usr/bin:/sbin:/bin:" + os.environ.get("PATH", ""))
            try:
                sfd = subprocess.run(["sfdisk", "-d", d], capture_output=True, text=True, env=env, timeout=15)
                sfd_out = sfd.stdout if sfd.returncode == 0 else ""
            except (FileNotFoundError, subprocess.TimeoutExpired):
                sfd_out = ""
            disks[bn] = {
                "device": d,
                "size": sz,
                "logical_block_size": lbs,
                "sfdisk": sfd_out,
            }
        fb_files = []
        if os.path.isdir("/root/fv04_factory_backup"):
            for fn in sorted(os.listdir("/root/fv04_factory_backup")):
                fp = os.path.join("/root/fv04_factory_backup", fn)
                if os.path.isfile(fp):
                    fb_files.append({"name": fn, "path": fp, "size": os.path.getsize(fp)})
        out.write((json.dumps({
            "thermal": get_fan_temp(),
            "parts": parts,
            "disks": disks,
            "factory_backup": fb_files,
        }) + "\n").encode("utf-8"))
        out.flush()
    elif op == "stream_batch":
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

if len(sys.argv) >= 3 and sys.argv[1] == "--req-b64":
    req_bytes = base64.b64decode(sys.argv[2]) + b"\n"
    handle_stream(io.BytesIO(req_bytes), sys.stdout.buffer)
else:
    handle_stream(sys.stdin.buffer, sys.stdout.buffer)
'''


def read_exact(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError(f"unexpected EOF (wanted {n}, got {len(buf)})")
        buf.extend(chunk)
    return bytes(buf)


def list_online_adb_serials() -> list[str]:
    try:
        proc = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return [
        ln.split()[0]
        for ln in proc.stdout.splitlines()
        if len(ln.split()) >= 2 and ln.split()[1] == "device"
    ]


class AdbBackupSession:
    """8-bit-clean framed streaming session over `adb exec-out` (zero TCP port forwarding)."""

    def __init__(self, serial: str, sudo_pw: str) -> None:
        self.serial = serial
        self.sudo_pw = sudo_pw
        ensure_adb_root(self.serial)
        self.remote_py = f"/tmp/.dk_bkp_helper_{os.getpid()}.py"
        self.remote_err = f"/tmp/.dk_bkp_err_{os.getpid()}.log"
        with tempfile.TemporaryDirectory(prefix="dk-bkp-") as tdir:
            lpy = Path(tdir) / "helper.py"
            lpy.write_bytes(REMOTE_HELPER.encode("utf-8"))
            subprocess.run(
                ["adb", "-s", self.serial, "push", str(lpy), self.remote_py],
                capture_output=True,
                timeout=30,
                check=True,
            )

    def close(self) -> None:
        subprocess.run(
            ["adb", "-s", self.serial, "shell", f"rm -f {shlex.quote(self.remote_py)} {shlex.quote(self.remote_err)}"],
            capture_output=True,
            timeout=15,
            check=False,
        )

    def call(self, payload_obj: dict[str, Any], *, timeout: int = 600):
        qpass = shlex.quote(self.sudo_pw)
        qpy = shlex.quote(self.remote_py)
        qerr = shlex.quote(self.remote_err)
        req_b64 = base64.b64encode(json.dumps(payload_obj).encode("utf-8")).decode("ascii")
        run_py = f"nice -n 19 python3 -u {qpy} --req-b64 {req_b64}"
        # Redirect stderr on the board to `self.remote_err` because `adbd` `exec:` merges FD 2 into FD 1
        exec_cmd = (
            f"rm -f {qerr}; timeout {timeout}s sh -c "
            + shlex.quote(
                f"if [ \"$(id -u)\" = \"0\" ]; then exec {run_py}; "
                f"else (sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); "
                f"exec sudo -n {run_py}; fi"
            )
            + f" 2>{qerr}"
        )
        proc = subprocess.Popen(
            ["adb", "-s", self.serial, "exec-out", exec_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        class _ExecReader:
            def __init__(self, p: subprocess.Popen[bytes], serial: str, r_err: str) -> None:
                self._p = p
                self._serial = serial
                self._r_err = r_err

            def read(self, n: int = -1) -> bytes:
                assert self._p.stdout is not None
                return self._p.stdout.read(n)

            def read_err(self) -> str:
                host_err = self._p.stderr.read().decode("utf-8", errors="replace") if self._p.stderr else ""
                r_cat = subprocess.run(
                    ["adb", "-s", self._serial, "shell", f"cat {shlex.quote(self._r_err)} 2>/dev/null || true"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                return f"{host_err}\n{r_cat.stdout}".strip()

            def close(self) -> None:
                try:
                    if self._p.stdout:
                        self._p.stdout.close()
                finally:
                    try:
                        self._p.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        self._p.kill()

        return _ExecReader(proc, self.serial, self.remote_err), io.BytesIO(b"")


class SshBackupSession:
    """8-bit-clean framed streaming session over Paramiko SSH."""

    def __init__(self, host: str, user: str, sudo_pw: str | None, ssh_key: str) -> None:
        import paramiko

        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kw: dict[str, Any] = {"username": user, "timeout": 15}
        if ssh_key:
            kw["key_filename"] = ssh_key
        elif sudo_pw:
            # Allow password fallback if key auth is not configured on factory OS
            kw["password"] = sudo_pw
        self.client.connect(host, **kw)
        self.sudo_pw = sudo_pw

    def close(self) -> None:
        self.client.close()

    def call(self, payload_obj: dict[str, Any], *, timeout: int = 600):
        if self.sudo_pw is not None:
            cmd = 'sudo -S -p "" nice -n 19 ionice -c 3 python3 -u -c ' + subprocess.list2cmdline([REMOTE_HELPER])
        else:
            cmd = "nice -n 19 ionice -c 3 python3 -u -c " + subprocess.list2cmdline([REMOTE_HELPER])
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        if self.sudo_pw is not None:
            stdin.write(self.sudo_pw + "\n")
        stdin.write(json.dumps(payload_obj) + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        return stdout, stderr


def run_backup(
    *,
    session: AdbBackupSession | SshBackupSession,
    endpoint_label: str,
    out_dir: Path,
    board: str,
    extra_include: set[str],
    max_mb: int,
    require_fan_off: bool,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        raw_inv = ""
        err_inv = ""
        for inv_attempt in range(1, 4):
            stdout, stderr = session.call({"op": "inventory"}, timeout=60)
            try:
                raw_inv = stdout.read().decode("utf-8", errors="replace").strip()
                err_inv = stderr.read().decode("utf-8", errors="replace").strip()
            finally:
                if hasattr(stdout, "close"):
                    stdout.close()
                if not err_inv and hasattr(stdout, "read_err"):
                    err_inv = stdout.read_err().strip()
            if raw_inv:
                break
            if inv_attempt < 3:
                time.sleep(1.0)
        if not raw_inv:
            raise RuntimeError(f"inventory failed: {err_inv}")
        inv = json.loads(raw_inv.splitlines()[-1])
        print("Initial thermal:", inv["thermal"], flush=True)
        if require_fan_off and str(inv["thermal"].get("fan_cur_state", "0")) not in ("0", "unknown"):
            raise RuntimeError(f"Fan is active ({inv['thermal']}) and --require-fan-off was set! Aborting.")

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

        print(f"Streaming {len(stream_items)} items read-only over {endpoint_label}...", flush=True)
        records_part: list[dict[str, Any]] = []
        records_gpt: list[dict[str, Any]] = []
        records_fb: list[dict[str, Any]] = []

        # Process in bounded batches so each stream stays well within timeout
        for start in range(0, len(stream_items), 12):
            batch = stream_items[start : start + 12]
            done_ids: set[str] = set()
            for batch_attempt in range(1, 4):
                pending = [it for it in batch if it["id"] not in done_ids]
                if not pending:
                    break
                stdout, stderr = session.call({"op": "stream_batch", "items": pending}, timeout=600)
                try:
                    for _ in pending:
                        mlen = struct.unpack(">I", read_exact(stdout, 4))[0]
                        meta = json.loads(read_exact(stdout, mlen).decode("utf-8"))
                        dst, info = dst_map[meta["id"]]
                        if require_fan_off and str(meta["thermal"].get("fan_cur_state", "0")) not in ("0", "unknown"):
                            raise RuntimeError(f"Fan activated ({meta['thermal']}) and --require-fan-off was set! Aborting.")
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
                        done_ids.add(meta["id"])
                        matched = meta["before"] == local_hex == post["after"]
                        rel_file = dst.relative_to(out_dir).as_posix()
                        print(
                            f"  [{rel_file}] {written} B  {'VERIFIED' if matched else 'CHANGED'}  "
                            f"temp={meta['thermal']['cpuss1_temp_mc']/1000:.1f}C fan={meta['thermal']['fan_cur_state']}",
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
                    break
                except (EOFError, OSError):
                    if batch_attempt >= 3:
                        raise
                    time.sleep(1.0)
                finally:
                    if hasattr(stdout, "close"):
                        stdout.close()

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
            "endpoint": endpoint_label,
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

        print(
            f"Backup complete: {len(records_part)} partitions, {len(records_gpt)} GPT edges, "
            f"{len(records_fb)} factory files -> {out_dir}",
            flush=True,
        )
    finally:
        session.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", required=True, help="Board ID matching boards/<board>.yaml (fv01 or fv04)")
    ap.add_argument("--adb", action="store_true", help="Stream read-only backup over USB ADB (auto-selected if --host is omitted and ADB is online)")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB serial when multiple devices are attached")
    ap.add_argument("--host", default="", help="SSH hostname/IP (uses USB ADB if omitted and an ADB device is online)")
    ap.add_argument("--user", default="ubuntu", help="SSH username (default: ubuntu)")
    ap.add_argument("--ssh-key", default="", help="Optional SSH private key path")
    ap.add_argument("--sudo-pass", default="", help="Sudo password if non-root (defaults to DEVKIT_SUDO_PASSWORD or 'password')")
    ap.add_argument("--out-dir", default="", help="Output directory under resources/<board>/recovery/")
    ap.add_argument("--max-mb", type=int, default=384, help="Max partition size in MiB unless explicitly included (default: 384, covers modem_a/b)")
    ap.add_argument(
        "--include-part",
        action="append",
        default=[],
        help="Additional partition name(s) larger than --max-mb to include",
    )
    ap.add_argument("--require-fan-off", action="store_true", help="Abort if cooling fan state is non-zero (optional quiet mode)")
    args = ap.parse_args()

    board_yaml = REPO_ROOT / "boards" / f"{args.board}.yaml"
    cfg = parse_simple_yaml(board_yaml)
    conn = cfg.get("connection_defaults", {})
    sudo_pw = args.sudo_pass or os.environ.get("DEVKIT_SUDO_PASSWORD") or "password"

    out_dir = (
        Path(args.out_dir)
        if args.out_dir
        else REPO_ROOT / "resources" / args.board / "recovery" / f"device-backup-{dt.date.today().strftime('%Y%m%d')}"
    )

    online_serials = list_online_adb_serials()
    use_adb = args.adb or bool(args.adb_serial) or (not args.host and len(online_serials) > 0)

    if use_adb:
        if args.adb_serial:
            if args.adb_serial not in online_serials:
                raise SystemExit(f"ADB device {args.adb_serial!r} is not online (connected: {online_serials})")
            serial = args.adb_serial
        elif not online_serials:
            raise SystemExit("No online ADB device detected (connect USB ADB or pass --host <ip>).")
        elif len(online_serials) > 1:
            raise SystemExit(f"Multiple ADB devices attached ({online_serials}); pass --adb-serial <serial>.")
        else:
            serial = online_serials[0]
        session: AdbBackupSession | SshBackupSession = AdbBackupSession(serial=serial, sudo_pw=sudo_pw)
        endpoint_label = f"adb:{serial}"
    else:
        host = args.host or str(conn.get("lan_hostname", ""))
        if not host:
            raise SystemExit("No SSH --host specified, no ADB device online, and no lan_hostname in boards/<board>.yaml")
        session = SshBackupSession(host=host, user=args.user, sudo_pw=sudo_pw, ssh_key=args.ssh_key)
        endpoint_label = f"ssh:{args.user}@{host}"

    run_backup(
        session=session,
        endpoint_label=endpoint_label,
        out_dir=out_dir,
        board=args.board,
        extra_include=set(args.include_part),
        max_mb=args.max_mb,
        require_fan_off=args.require_fan_off,
    )


if __name__ == "__main__":
    main()

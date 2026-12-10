#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""End-to-end 6-LUN 9008 flash bundle builder for FV01 (QCS6490) and FV04 (QCS8550).

Orchestrates the complete build pipeline from clean sources to an offline-verified
Qualcomm Firehose 9008 package while executing all ARM64 compilation and chroot
provisioning inside a persistent isolated Ubuntu 26.04 chroot (`/var/tmp/devkit-buildroot`)
on an online development board (over USB ADB or SSH), leaving the board's host OS
packages, `apt`/`dpkg` database, and system libraries completely untouched:

  Stage 1: Proprietary firmware extraction (`tools/firmware/stage_board_firmware.py`)
  Stage 2: Isolated ARM64 mainline Linux kernel + DTB/DTBO + modules build in buildroot
  Stage 3: Isolated ARM64 open-source U-Boot 2026.10 build in buildroot (`build_uboot.sh`)
  Stage 4: Clean Ubuntu 26.04 LTS ext4 rootfs provisioning + OEM sanitization (`SEEK_DATA` sparse pull)
  Stage 5: Golden artifact staging (`tools/release/stage_board_release.py` -> `release/<board>/`)
  Stage 6: Calibration-safe 6-LUN 9008 package assembly & verification (`assemble_9008_package.py`)

Individual stages may be skipped (`--skip-firmware`, `--skip-kernel`, `--skip-uboot`,
`--skip-rootfs` / `--rootfs-img`) to iterate quickly or reuse existing staged artifacts.
Pass `--dry-run` to validate inputs and print the resolved 6-stage plan without touching hardware.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any
import urllib.parse
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

from setup_env import (  # noqa: E402
    DEFAULT_BOARD_BUILDROOT,
    FASTRPC_PUBLIC_COMMIT,
    FASTRPC_PUBLIC_REPO,
    QCOM_VA_DRIVER_REPO,
    buildroot_shell_functions,
    download_url_verified,
    ensure_adb_root,
    ensure_host_git_repo,
    fetch_ubuntu_base_on_host,
    normalize_proxy_url,
    parse_simple_yaml,
    resolve_board_buildroot_dir,
    verify_proxy_reachable,
)

RELEASE_DIR_PATH = str(SCRIPT_DIR)
if RELEASE_DIR_PATH not in sys.path:
    sys.path.insert(0, RELEASE_DIR_PATH)

from assemble_9008_package import (  # noqa: E402
    disable_fdt_nodes,
    inspect_fv04_devcfg_qupac,
    stage_payload_binary,
)

UBUNTU_BASE_INDEX_URL = "https://cdimage.ubuntu.com/ubuntu-base/releases/26.04/release/"
GOOGLE_CHROME_ARM64_DEB_URL = "https://dl.google.com/linux/direct/google-chrome-stable_current_arm64.deb"

SPARSE_RECEIVER_MAGIC = b"DKSP0001"

DIRECT_MIRROR_SUFFIXES = (
    ".cn",
    "aliyun.com",
    "aliyuncs.com",
    "tsinghua.edu.cn",
    "ustc.edu.cn",
    "bfsu.edu.cn",
    "tencent.com",
    "huaweicloud.com",
)


class AdbHttpProxyBridge:
    """Ephemeral host HTTP/CONNECT proxy exposed to a USB-only board via `adb reverse`.

    Activates ONLY when transport is USB ADB and the target board has no direct outbound
    network route (e.g. a freshly flashed factory board connected solely over USB).
    Domestic Ubuntu mirrors connect directly from the host PC; overseas hosts chain via
    `upstream_proxy` if configured.
    """

    def __init__(self, serial: str, upstream_proxy: str = "", remote_port: int = 18080) -> None:
        self.serial = serial
        self.upstream_proxy = upstream_proxy if upstream_proxy != "direct" else ""
        self.remote_port = remote_port
        self.local_port = 0
        self._srv: socket.socket | None = None
        self._stop = False
        self._up_host = ""
        self._up_port = 0
        if self.upstream_proxy:
            parsed = urllib.parse.urlsplit(self.upstream_proxy)
            if parsed.hostname and parsed.port:
                self._up_host = parsed.hostname
                self._up_port = parsed.port

    @property
    def board_proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.remote_port}"

    def start(self) -> str:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        self._srv = srv
        self.local_port = srv.getsockname()[1]
        t = threading.Thread(target=self._accept_loop, name="dk-adb-http-proxy", daemon=True)
        t.start()
        self.ensure_reverse()
        return self.board_proxy_url

    def ensure_reverse(self) -> None:
        if self.local_port > 0:
            subprocess.run(
                ["adb", "-s", self.serial, "reverse", f"tcp:{self.remote_port}", f"tcp:{self.local_port}"],
                capture_output=True,
                timeout=15,
                check=True,
            )

    def close(self) -> None:
        self._stop = True
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        if self.local_port > 0:
            subprocess.run(
                ["adb", "-s", self.serial, "reverse", "--remove", f"tcp:{self.remote_port}"],
                capture_output=True,
                timeout=10,
                check=False,
            )

    def _accept_loop(self) -> None:
        assert self._srv is not None
        while not self._stop:
            try:
                cli, _ = self._srv.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(cli,), daemon=True).start()

    def _use_upstream_for(self, host: str) -> bool:
        if not (self._up_host and self._up_port):
            return False
        low = host.lower().strip(".")
        return not any(low == s.lstrip(".") or low.endswith(s) for s in DIRECT_MIRROR_SUFFIXES)

    def _open_backend(self, target_host: str, target_port: int, is_connect: bool) -> tuple[socket.socket, bool]:
        if self._use_upstream_for(target_host):
            up = socket.create_connection((self._up_host, self._up_port), timeout=20.0)
            if is_connect:
                req = f"CONNECT {target_host}:{target_port} HTTP/1.1\r\nHost: {target_host}:{target_port}\r\n\r\n".encode("ascii")
                up.sendall(req)
                resp = b""
                while b"\r\n\r\n" not in resp and len(resp) < 16384:
                    chunk = up.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
                first_line = resp.split(b"\r\n", 1)[0]
                if b" 200 " not in first_line:
                    up.close()
                    raise OSError(f"Upstream CONNECT failed: {first_line!r}")
                return up, False
            return up, True
        return socket.create_connection((target_host, target_port), timeout=20.0), False

    @staticmethod
    def _pump_bidirectional(a: socket.socket, b: socket.socket) -> None:
        sockets = [a, b]
        while True:
            rlist, _, _ = select.select(sockets, [], [], 120.0)
            if not rlist:
                break
            for src in rlist:
                dst = b if src is a else a
                data = src.recv(65536)
                if not data:
                    return
                dst.sendall(data)

    def _handle_client(self, cli: socket.socket) -> None:
        up: socket.socket | None = None
        try:
            cli.settimeout(30.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = cli.recv(8192)
                if not chunk:
                    return
                buf += chunk
            hdr_raw, rest = buf.split(b"\r\n\r\n", 1)
            lines = hdr_raw.split(b"\r\n")
            parts = lines[0].decode("latin1").split(" ")
            if len(parts) < 3:
                return
            method, target_uri, version = parts[0], parts[1], parts[2]
            if method.upper() == "CONNECT":
                hp = target_uri.rsplit(":", 1)
                thost = hp[0].strip("[]")
                tport = int(hp[1]) if len(hp) == 2 else 443
                up, _ = self._open_backend(thost, tport, is_connect=True)
                cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    up.sendall(rest)
                self._pump_bidirectional(cli, up)
                return

            parsed = urllib.parse.urlsplit(target_uri)
            thost = parsed.hostname or ""
            tport = parsed.port or (443 if parsed.scheme == "https" else 80)
            if not thost:
                for ln in lines[1:]:
                    if ln.lower().startswith(b"host:"):
                        hval = ln.split(b":", 1)[1].strip().decode("latin1")
                        hp = hval.rsplit(":", 1)
                        thost = hp[0].strip("[]")
                        if len(hp) == 2 and hp[1].isdigit():
                            tport = int(hp[1])
                        break
            if not thost:
                return

            up, keep_abs_uri = self._open_backend(thost, tport, is_connect=False)
            if keep_abs_uri:
                out_first = lines[0]
            else:
                rel_path = parsed.path or "/"
                if parsed.query:
                    rel_path += f"?{parsed.query}"
                out_first = f"{method} {rel_path} {version}".encode("latin1")

            out_hdrs = [out_first]
            has_conn = False
            for ln in lines[1:]:
                low_ln = ln.lower()
                if low_ln.startswith(b"proxy-connection:"):
                    continue
                if low_ln.startswith(b"connection:"):
                    out_hdrs.append(b"Connection: close")
                    has_conn = True
                else:
                    out_hdrs.append(ln)
            if not has_conn:
                out_hdrs.append(b"Connection: close")
            up.sendall(b"\r\n".join(out_hdrs) + b"\r\n\r\n" + rest)
            self._pump_bidirectional(cli, up)
        except OSError:
            pass
        finally:
            try:
                cli.close()
            except OSError:
                pass
            if up is not None:
                try:
                    up.close()
                except OSError:
                    pass


class BoardTransport:
    """Execute bounded-timeout commands and tar/sparse streams on an online board via ADB or SSH."""

    def __init__(
        self,
        *,
        host: str = "",
        user: str = "ubuntu",
        ssh_key: str = "",
        adb_serial: str = "",
        sudo_pass: str = "password",
    ) -> None:
        self.host = host.strip()
        self.user = user.strip()
        self.ssh_key = ssh_key.strip()
        self.adb_serial = adb_serial.strip()
        self.sudo_pass = sudo_pass
        self._resolved_adb: str | None = None
        self._remote_is_root: bool | None = None
        self.remote_tmp_dir: str = "/tmp"

    @property
    def mode(self) -> str:
        return "ssh" if self.host else "adb"

    def resolve_adb(self) -> str:
        if self._resolved_adb:
            return self._resolved_adb
        proc = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10, check=True)
        serials = [
            ln.split()[0]
            for ln in proc.stdout.splitlines()
            if len(ln.split()) >= 2 and ln.split()[1] == "device"
        ]
        if self.adb_serial:
            if self.adb_serial not in serials:
                raise RuntimeError(f"ADB device {self.adb_serial!r} is not online (connected: {serials})")
            self._resolved_adb = self.adb_serial
        elif not serials:
            raise RuntimeError("No online ADB device detected (connect USB ADB or pass --host <ip> for SSH).")
        elif len(serials) > 1:
            raise RuntimeError(f"Multiple ADB devices attached ({serials}); pass --adb-serial <serial> explicitly.")
        else:
            self._resolved_adb = serials[0]
        return self._resolved_adb

    def describe(self) -> str:
        if self.host:
            return f"ssh:{self.user}@{self.host}" if self.user else f"ssh:{self.host}"
        return f"adb:{self.adb_serial or '<auto>'}"

    def _base_cmd(self, exec_out: bool = False) -> list[str]:
        if self.host:
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
            if self.ssh_key:
                cmd.extend(["-i", self.ssh_key])
            target = f"{self.user}@{self.host}" if self.user else self.host
            cmd.append(target)
            return cmd
        serial = self.resolve_adb()
        return ["adb", "-s", serial, "exec-out" if exec_out else "shell"]

    def is_remote_root(self) -> bool:
        if self._remote_is_root is None:
            if not self.host:
                ensure_adb_root(self.resolve_adb())
            proc = subprocess.run(
                [*self._base_cmd(exec_out=False), "timeout 10s id -u"],
                capture_output=True,
                text=True,
                timeout=20,
                check=True,
            )
            self._remote_is_root = proc.stdout.strip() == "0"
        return self._remote_is_root

    def _wrap_script(self, script: str, timeout_s: int, as_root: bool) -> tuple[str, bytes]:
        if not as_root or self.is_remote_root():
            return f"timeout {timeout_s}s bash -s", script.encode("utf-8")
        qpass = shlex.quote(self.sudo_pass)
        remote_cmd = (
            f"timeout {timeout_s}s sh -c "
            + shlex.quote(
                f"(sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); exec sudo -n bash -s"
            )
        )
        return remote_cmd, script.encode("utf-8")

    def run_script(self, script: str, *, timeout_s: int, as_root: bool = False) -> str:
        if not self.host:
            # Stage script via base64 + ADB SYNC/shell so Ubuntu adbd PTY never mangles large multi-line scripts
            serial = self.resolve_adb()
            b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
            remote_sh = f"/tmp/.dk_run_{os.getpid()}.sh"
            with tempfile.TemporaryDirectory(prefix="dk-adb-sh-") as tdir:
                lsh = Path(tdir) / "run.sh"
                lsh.write_bytes(script.encode("utf-8"))
                staged_ok = False
                for attempt in range(3):
                    r_push = subprocess.run(
                        ["adb", "-s", serial, "push", str(lsh), remote_sh],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    if r_push.returncode == 0:
                        staged_ok = True
                        break
                    r_b64 = subprocess.run(
                        ["adb", "-s", serial, "shell", f"printf %s {b64} | base64 -d > {remote_sh}"],
                        capture_output=True,
                        timeout=30,
                        check=False,
                    )
                    if r_b64.returncode == 0:
                        staged_ok = True
                        break
                    if attempt < 2:
                        time.sleep(1.5)
                        subprocess.run(["adb", "-s", serial, "wait-for-device"], capture_output=True, timeout=15, check=False)
                        if self._remote_is_root:
                            ensure_adb_root(serial)
                if not staged_ok:
                    subprocess.run(
                        ["adb", "-s", serial, "shell", f"printf %s {b64} | base64 -d > {remote_sh}"],
                        capture_output=True,
                        timeout=30,
                        check=True,
                    )
            if timeout_s >= 120:
                # Run long builds in an independent systemd transient unit (`systemd-run`) outside
                # `adbd.service`'s cgroup so any transient USB ADB re-enumeration or `adbd` restart
                # never sends SIGTERM/SIGHUP to an in-flight kernel / U-Boot / .deb / rootfs build.
                tag = f"{os.getpid()}_{int(time.monotonic() * 1000)}"
                unit_name = f"dk-bg-{tag}"
                remote_runner = f"/tmp/.dk_bg_{tag}.sh"
                remote_log = f"{self.remote_tmp_dir}/.dk_bg_{tag}.log"
                remote_rc = f"{self.remote_tmp_dir}/.dk_bg_{tag}.rc"
                inner_job = (
                    f"timeout {timeout_s}s bash {remote_sh} >{remote_log} 2>&1; "
                    f"rc=$?; chmod 0644 {remote_log} 2>/dev/null || true; "
                    f"printf \"%s\\n\" \"$rc\" >{remote_rc}.tmp && chmod 0644 {remote_rc}.tmp && mv -f {remote_rc}.tmp {remote_rc}; "
                    f"rm -f {remote_sh} {remote_runner}"
                )
                sudo_pfx = ""
                auth_line = ""
                if as_root and not self.is_remote_root():
                    qpass = shlex.quote(self.sudo_pass)
                    auth_line = f"(sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1)\n"
                    sudo_pfx = "sudo -n "
                bg_body = (
                    f"export PATH=/usr/sbin:/usr/bin:/sbin:/bin\n"
                    f"rm -f {remote_rc} {remote_rc}.tmp {remote_log}\n"
                    f"{auth_line}"
                    f"if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ]; then\n"
                    f"    {sudo_pfx}systemd-run --quiet --no-block --collect --unit={unit_name} /bin/sh -c {shlex.quote(inner_job)}\n"
                    f"else\n"
                    f"    {sudo_pfx}setsid /bin/sh -c {shlex.quote(inner_job)} </dev/null >/dev/null 2>&1 &\n"
                    f"fi\n"
                )
                with tempfile.TemporaryDirectory(prefix="dk-adb-bg-") as tdir:
                    lbg = Path(tdir) / "bg.sh"
                    lbg.write_bytes(bg_body.encode("utf-8"))
                    subprocess.run(["adb", "-s", serial, "push", str(lbg), remote_runner], capture_output=True, timeout=30, check=True)
                subprocess.run(["adb", "-s", serial, "shell", f"sh {remote_runner}"], capture_output=True, timeout=30, check=True)

                deadline = time.monotonic() + timeout_s + 60.0
                rc_val: int | None = None
                inactive_streak = 0
                while time.monotonic() < deadline:
                    time.sleep(3.0)
                    poll_sh = (
                        f"if [ -f {remote_rc} ]; then echo RC=$(cat {remote_rc}); "
                        f"elif command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then "
                        f"systemctl is-active {unit_name} 2>/dev/null || true; fi"
                    )
                    p_poll = subprocess.run(
                        ["adb", "-s", serial, "shell", poll_sh],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    if p_poll.returncode != 0:
                        subprocess.run(["adb", "-s", serial, "wait-for-device"], capture_output=True, timeout=45, check=False)
                        continue
                    txt = p_poll.stdout.strip()
                    if "RC=" in txt:
                        for ln in txt.splitlines():
                            if ln.strip().startswith("RC="):
                                rc_val = int(ln.strip().split("=", 1)[1])
                                break
                        if rc_val is not None:
                            break
                    elif txt in ("inactive", "failed", "unknown"):
                        inactive_streak += 1
                        if inactive_streak >= 2:
                            rc_val = 143
                            break
                    else:
                        inactive_streak = 0

                if rc_val is None:
                    raise TimeoutError(f"Detached remote command timed out after {timeout_s}s on {self.describe()}")

                out = ""
                with tempfile.TemporaryDirectory(prefix="dk-adb-log-") as tdir:
                    llog = Path(tdir) / "out.log"
                    r_pull = subprocess.run(["adb", "-s", serial, "pull", remote_log, str(llog)], capture_output=True, timeout=120, check=False)
                    if r_pull.returncode == 0 and llog.is_file():
                        out = llog.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
                subprocess.run(["adb", "-s", serial, "shell", f"rm -f {remote_log} {remote_rc}"], capture_output=True, timeout=20, check=False)
                if rc_val != 0:
                    raise RuntimeError(f"Remote command failed (rc={rc_val}) on {self.describe()}:\n{out[-16000:]}".strip())
                return out

            if not as_root or self.is_remote_root():
                exec_line = f"timeout {timeout_s}s bash {remote_sh}; rc=$?; rm -f {remote_sh}; exit $rc"
            else:
                qpass = shlex.quote(self.sudo_pass)
                exec_line = (
                    f"timeout {timeout_s}s sh -c "
                    + shlex.quote(
                        f"(sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); "
                        f"sudo -n bash {remote_sh}; rc=$?; rm -f {remote_sh}; exit $rc"
                    )
                )
            proc = subprocess.run(
                ["adb", "-s", serial, "shell", exec_line],
                capture_output=True,
                timeout=timeout_s + 30,
                check=False,
            )
            out = proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
            err = proc.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n")
            if proc.returncode != 0:
                raise RuntimeError(f"Remote command failed (rc={proc.returncode}) on {self.describe()}:\n{out}\n{err}".strip())
            return out

        remote_cmd, stdin_bytes = self._wrap_script(script, timeout_s=timeout_s, as_root=as_root)
        cmd = [*self._base_cmd(exec_out=False), remote_cmd]
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout_s + 30,
            check=False,
        )
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"Remote command failed (rc={proc.returncode}) on {self.describe()}:\n{out}\n{err}".strip())
        return out

    def run_in_buildroot(self, buildroot_dir: str, work_dir: str, inner_script: str, *, timeout_s: int) -> str:
        """Execute `inner_script` inside the isolated `buildroot_dir` chroot with `work_dir` mounted at `/work`."""
        helpers = buildroot_shell_functions(buildroot_dir)
        inner_b64 = base64.b64encode(inner_script.encode("utf-8")).decode("ascii")
        wrapper = f"""
set -euo pipefail
{helpers}
WORK={shlex.quote(work_dir)}
ensure_exec_mount "$WORK"
mkdir -p "$WORK" "$BR/work"
trap umount_buildroot EXIT
umount_buildroot
mount_buildroot
mount --bind "$WORK" "$BR/work"
mount -o bind,remount,rw,exec,suid,dev "$BR/work" 2>/dev/null || true
printf %s {inner_b64} | base64 -d > "$BR/tmp/.dk_inner.sh"
chmod 0755 "$BR/tmp/.dk_inner.sh"
chroot "$BR" /bin/bash -c 'export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C.UTF-8 LANG=C.UTF-8; /tmp/.dk_inner.sh; rc=$?; rm -f /tmp/.dk_inner.sh; exit $rc'
"""
        return self.run_script(wrapper, timeout_s=timeout_s, as_root=True)

    def push_tar_bytes(self, tar_bytes: bytes, remote_dir: str, *, timeout_s: int = 300) -> None:
        self.run_script(f"set -eu; mkdir -p {shlex.quote(remote_dir)}", timeout_s=30, as_root=False)
        if not self.host:
            is_gz = tar_bytes[:2] == b"\x1f\x8b"
            if not is_gz and len(tar_bytes) >= 1024 * 1024:
                payload = gzip.compress(tar_bytes, compresslevel=3)
                is_gz = True
            else:
                payload = tar_bytes
            ext = ".tar.gz" if is_gz else ".tar"
            tar_flag = "-xzf" if is_gz else "-xf"
            eff_timeout = max(timeout_s, int(len(payload) / (512 * 1024)) + 240)
            remote_tar = f"{self.remote_tmp_dir}/.dk_push_{os.getpid()}{ext}"
            with tempfile.TemporaryDirectory(prefix="dk-adb-push-") as tdir:
                ltar = Path(tdir) / f"payload{ext}"
                ltar.write_bytes(payload)
                self.push_file_stream(ltar, remote_tar, timeout_s=eff_timeout)
            self.run_script(
                f"set -eu; tar {tar_flag} {shlex.quote(remote_tar)} -C {shlex.quote(remote_dir)}; rm -f {shlex.quote(remote_tar)}",
                timeout_s=max(timeout_s, 600),
                as_root=False,
            )
            return

        remote_cmd = f"timeout {timeout_s}s tar -xf - -C {shlex.quote(remote_dir)}"
        cmd = [*self._base_cmd(exec_out=False), remote_cmd]
        proc = subprocess.run(cmd, input=tar_bytes, capture_output=True, timeout=timeout_s + 30, check=False)
        if proc.returncode != 0:
            err = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Failed pushing tar stream to {remote_dir}:\n{err}")

    def push_file_stream(self, local_path: Path, remote_path: str, *, timeout_s: int = 600) -> None:
        eff_timeout = max(timeout_s, int(local_path.stat().st_size / (512 * 1024)) + 240)
        parent = str(Path(remote_path).parent.as_posix())
        self.run_script(f"set -eu; mkdir -p {shlex.quote(parent)}", timeout_s=30, as_root=False)
        if not self.host:
            serial = self.resolve_adb()
            proc = subprocess.run(
                ["adb", "-s", serial, "push", str(local_path), remote_path],
                capture_output=True,
                text=True,
                timeout=eff_timeout,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"`adb push` failed for {local_path} -> {remote_path}:\n{proc.stdout}\n{proc.stderr}")
            return

        remote_cmd = f"timeout {eff_timeout}s sh -c {shlex.quote(f'cat > {shlex.quote(remote_path)}')}"
        with local_path.open("rb") as fh:
            proc = subprocess.run(
                [*self._base_cmd(exec_out=False), remote_cmd],
                stdin=fh,
                capture_output=True,
                timeout=eff_timeout + 30,
                check=False,
            )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"SSH stream upload failed for {local_path} -> {remote_path}:\n{err}")

    def pull_tar_to_dir(self, remote_base: str, rel_items: list[str], local_dir: Path, *, timeout_s: int = 300) -> None:
        local_dir.mkdir(parents=True, exist_ok=True)
        quoted_items = " ".join(shlex.quote(x) for x in rel_items)
        if not self.host:
            serial = self.resolve_adb()
            remote_tar = f"{self.remote_tmp_dir}/.dk_pull_{os.getpid()}.tar"
            self.run_script(
                f"set -eu; tar -cf {shlex.quote(remote_tar)} -C {shlex.quote(remote_base)} {quoted_items}",
                timeout_s=timeout_s,
                as_root=False,
            )
            with tempfile.TemporaryDirectory(prefix="dk-adb-pull-") as tdir:
                ltar = Path(tdir) / "pull.tar"
                try:
                    r_pull = subprocess.run(
                        ["adb", "-s", serial, "pull", remote_tar, str(ltar)],
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                    )
                    if r_pull.returncode != 0 or not ltar.is_file():
                        raise RuntimeError(f"`adb pull` failed: {r_pull.stdout}\n{r_pull.stderr}")
                    raw_tar = ltar.read_bytes()
                finally:
                    self.run_script(f"rm -f {shlex.quote(remote_tar)}", timeout_s=30, as_root=False)
        else:
            remote_cmd = f"timeout {timeout_s}s sh -c {shlex.quote(f'tar -cf - -C {shlex.quote(remote_base)} {quoted_items} 2>/dev/null')}"
            proc = subprocess.run(
                [*self._base_cmd(exec_out=True), remote_cmd],
                capture_output=True,
                timeout=timeout_s + 30,
                check=False,
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Failed pulling {rel_items} from {remote_base}:\n{err}")
            raw_tar = proc.stdout

        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                target = (local_dir / member.name).resolve()
                if not target.is_relative_to(local_dir.resolve()):
                    raise ValueError(f"Unsafe tar member path: {member.name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    target.write_bytes(src.read())

    def pull_sparse_file(self, remote_path: str, local_path: Path, *, timeout_s: int = 3600) -> dict[str, int | str]:
        """Stream only allocated SEEK_DATA..SEEK_HOLE extents (zlib-compressed on the wire) over SSH pipe or ADB exec-out."""
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_local = local_path.with_name(f".{local_path.name}.part")
        tmp_local.unlink(missing_ok=True)
        with tmp_local.open("wb"):
            pass
        if os.name == "nt":
            subprocess.run(["fsutil", "sparse", "setflag", str(tmp_local), "1"], capture_output=True, timeout=10, check=False)

        stream_body = (
            "class ZOut:\n"
            "    def __init__(self, raw):\n"
            "        self.raw = raw\n"
            "        self.c = zlib.compressobj(1)\n"
            "    def write(self, b):\n"
            "        d = self.c.compress(b)\n"
            "        if d:\n"
            "            self.raw.write(d)\n"
            "    def flush(self):\n"
            "        d = self.c.flush()\n"
            "        if d:\n"
            "            self.raw.write(d)\n"
            "        self.raw.flush()\n"
            "def send_sparse(out, p):\n"
            "    fd = os.open(p, os.O_RDONLY)\n"
            "    sz = os.fstat(fd).st_size\n"
            f"    out.write({SPARSE_RECEIVER_MAGIC!r} + struct.pack('<Q', sz))\n"
            "    h = hashlib.sha256()\n"
            "    pos = 0\n"
            "    while pos < sz:\n"
            "        try:\n"
            "            ds = os.lseek(fd, pos, os.SEEK_DATA)\n"
            "        except OSError:\n"
            "            break\n"
            "        de = os.lseek(fd, ds, os.SEEK_HOLE)\n"
            "        ln = de - ds\n"
            "        if ln > 0:\n"
            "            out.write(struct.pack('<QQ', ds, ln))\n"
            "            os.lseek(fd, ds, os.SEEK_SET)\n"
            "            rem = ln\n"
            "            while rem > 0:\n"
            "                buf = os.read(fd, min(4194304, rem))\n"
            "                if not buf:\n"
            "                    raise RuntimeError('Unexpected EOF reading sparse extent')\n"
            "                h.update(buf)\n"
            "                out.write(buf)\n"
            "                rem -= len(buf)\n"
            "        pos = de\n"
            "    out.write(struct.pack('<QQ', 0, 0) + h.digest())\n"
            "    out.flush()\n"
            "    os.close(fd)\n"
        )

        deadline = time.monotonic() + timeout_s + 60.0
        proc: subprocess.Popen[bytes] | None = None
        remote_py_file = ""
        remote_err_file = ""

        try:
            sender_py = f"import hashlib, os, struct, sys, zlib\n{stream_body}\nsend_sparse(ZOut(sys.stdout.buffer), {remote_path!r})\n"
            if self.host:
                remote_cmd = f"timeout {timeout_s}s python3 -c {shlex.quote(sender_py)}"
                proc = subprocess.Popen([*self._base_cmd(exec_out=True), remote_cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            else:
                serial = self.resolve_adb()
                remote_py_file = f"/tmp/.dk_sparse_srv_{os.getpid()}.py"
                remote_err_file = f"/tmp/.dk_sparse_err_{os.getpid()}.log"
                with tempfile.TemporaryDirectory(prefix="dk-adb-sp-") as tdir:
                    lpy = Path(tdir) / "srv.py"
                    lpy.write_bytes(sender_py.encode("utf-8"))
                    subprocess.run(["adb", "-s", serial, "push", str(lpy), remote_py_file], capture_output=True, timeout=20, check=True)
                proc = subprocess.Popen(
                    [
                        "adb",
                        "-s",
                        serial,
                        "exec-out",
                        f"rm -f {remote_err_file}; timeout {timeout_s}s python3 -u {remote_py_file} 2>{remote_err_file}; rc=$?; rm -f {remote_py_file}; exit $rc",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

            assert proc.stdout is not None
            decomp = zlib.decompressobj()
            uz_buf = bytearray()
            raw_eof = False

            def read_exact(n: int) -> bytes:
                nonlocal raw_eof
                buf = bytearray()
                while len(buf) < n:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Timed out pulling sparse image {remote_path}")
                    if uz_buf:
                        take = min(len(uz_buf), n - len(buf))
                        buf.extend(uz_buf[:take])
                        del uz_buf[:take]
                        continue
                    if raw_eof or decomp.eof:
                        err = proc.stderr.read().decode("utf-8", errors="replace") if (proc and proc.stderr) else ""
                        if remote_err_file and not self.host:
                            r_cat = subprocess.run(
                                ["adb", "-s", self.resolve_adb(), "shell", f"cat {remote_err_file} 2>/dev/null || true"],
                                capture_output=True,
                                text=True,
                                timeout=10,
                                check=False,
                            )
                            err = f"{err}\n{r_cat.stdout}".strip()
                        raise RuntimeError(f"Unexpected EOF in sparse stream ({len(buf)}/{n}): {err}")
                    assert proc is not None and proc.stdout is not None
                    raw_chunk = proc.stdout.read(262144)
                    if not raw_chunk:
                        raw_eof = True
                        tail = decomp.flush()
                        if tail:
                            uz_buf.extend(tail)
                        continue
                    uz_buf.extend(decomp.decompress(raw_chunk))
                    if decomp.eof:
                        tail = decomp.flush()
                        if tail:
                            uz_buf.extend(tail)
                return bytes(buf)

            transferred = 0
            extents = 0
            hasher = hashlib.sha256()
            hdr = read_exact(16)
            if hdr[:8] != SPARSE_RECEIVER_MAGIC:
                raise RuntimeError(f"Invalid sparse stream magic {hdr[:8]!r}")
            total_size = struct.unpack_from("<Q", hdr, 8)[0]

            with tmp_local.open("r+b") as lf:
                lf.truncate(total_size)
                while True:
                    off, length = struct.unpack("<QQ", read_exact(16))
                    if off == 0 and length == 0:
                        break
                    extents += 1
                    lf.seek(off)
                    rem = length
                    while rem > 0:
                        chunk = read_exact(min(4 * 1024 * 1024, rem))
                        hasher.update(chunk)
                        lf.write(chunk)
                        rem -= len(chunk)
                        transferred += len(chunk)
                expected_digest = read_exact(32)

            if proc is not None:
                rc = proc.wait(timeout=30)
                if rc != 0:
                    out_s = (proc.stdout.read() if proc.stdout else b"").decode("utf-8", errors="replace")
                    err_s = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
                    raise RuntimeError(f"Remote sparse sender exited with {rc}: {out_s}\n{err_s}")
        except BaseException:
            tmp_local.unlink(missing_ok=True)
            raise
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
            if (remote_py_file or remote_err_file) and not self.host:
                subprocess.run(
                    ["adb", "-s", self.resolve_adb(), "shell", f"rm -f {remote_py_file} {remote_err_file}"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )

        if hasher.digest() != expected_digest:
            tmp_local.unlink(missing_ok=True)
            raise RuntimeError("Sparse extent stream SHA-256 mismatch!")
        tmp_local.replace(local_path)
        return {
            "logical_bytes": total_size,
            "transferred_bytes": transferred,
            "extents": extents,
            "extent_sha256": hasher.hexdigest(),
        }


def build_tar_from_paths(entries: list[tuple[Path, str]]) -> bytes:
    """Pack `(local_path, arcname)` pairs into an in-memory POSIX tar with LF normalization on text scripts."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for src, arc in entries:
            if src.is_dir():
                for f in sorted(src.rglob("*")):
                    if f.is_dir() or "__pycache__" in f.parts or ".git" in f.parts:
                        continue
                    rel = f.relative_to(src).as_posix()
                    add_file_to_tar(tf, f, f"{arc.rstrip('/')}/{rel}")
            elif src.is_file():
                add_file_to_tar(tf, src, arc)
    return buf.getvalue()


def add_file_to_tar(tf: tarfile.TarFile, src: Path, arcname: str) -> None:
    data = src.read_bytes()
    ti = tarfile.TarInfo(name=arcname)
    ti.size = len(data)
    ti.mtime = int(src.stat().st_mtime)
    if src.suffix in (".sh", ".py") or src.name.endswith("-generator") or "sbin/" in arcname or "bin/" in arcname:
        ti.mode = 0o755
    else:
        ti.mode = 0o644
    tf.addfile(ti, io.BytesIO(data))


def git_archive_with_dirty(repo_dir: Path, timeout_s: int = 300) -> tuple[bytes, bytes]:
    """Return `(git_archive_tar_bytes, tracked_diff_patch_bytes)` from a local Git checkout with strict LF endings."""
    git_lf = ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(repo_dir)]
    r_arch = subprocess.run(
        [*git_lf, "archive", "--format=tar", "HEAD"],
        capture_output=True,
        timeout=timeout_s,
        check=True,
    )
    r_diff = subprocess.run(
        [*git_lf, "diff", "--binary", "HEAD"],
        capture_output=True,
        timeout=60,
        check=True,
    )
    return r_arch.stdout, r_diff.stdout


def git_tree_fingerprint(repo_dir: Path) -> tuple[str, bytes]:
    """Fast local fingerprint `(head_plus_diff_id, diff_bytes)` without packing the full source archive."""
    git_lf = ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(repo_dir)]
    r_head = subprocess.run([*git_lf, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15, check=True)
    r_diff = subprocess.run([*git_lf, "diff", "--binary", "HEAD"], capture_output=True, timeout=60, check=True)
    diff_sha = hashlib.sha256(r_diff.stdout).hexdigest()[:16]
    return f"{r_head.stdout.strip()}:{diff_sha}", r_diff.stdout


def hash_paths(paths: list[Path]) -> str:
    """Deterministic SHA-256 digest across files and directories (ignoring `__pycache__` and `.git`)."""
    h = hashlib.sha256()
    for p in paths:
        if p.is_file():
            h.update(f"F:{p.name}:{p.stat().st_size}:".encode("utf-8"))
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
        elif p.is_dir():
            for sub in sorted(p.rglob("*")):
                if sub.is_dir() or "__pycache__" in sub.parts or ".git" in sub.parts:
                    continue
                rel = sub.relative_to(p).as_posix()
                h.update(f"D:{p.name}/{rel}:{sub.stat().st_size}:".encode("utf-8"))
                with sub.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
        else:
            h.update(f"MISSING:{p}".encode("utf-8"))
    return h.hexdigest()


def is_firmware_staged_cleanly(board: str, fw_stage_dir: Path) -> tuple[bool, str]:
    """Return `(is_complete, manifest_sha256)` for `firmware/staging/<board>/`."""
    mpath = fw_stage_dir.parents[1] / "manifests" / f"{board}-firmware-staging.json"
    if not mpath.is_file() or not fw_stage_dir.is_dir():
        return False, ""
    mbytes = mpath.read_bytes()
    msha = hashlib.sha256(mbytes).hexdigest()
    try:
        mdata = json.loads(mbytes.decode("utf-8"))
        files = mdata.get("files", [])
        if not files:
            return False, msha
        for item in files:
            rel_name = str(item.get("staged") or item.get("path") or "")
            if not rel_name:
                return False, msha
            fp = fw_stage_dir / rel_name
            if not fp.is_file() or fp.stat().st_size != int(item["bytes"]):
                return False, msha
    except (OSError, ValueError, KeyError, TypeError):
        return False, msha
    return True, msha


def load_bundle_checkpoint(ckpt_path: Path) -> dict[str, Any]:
    if not ckpt_path.is_file():
        return {}
    try:
        data = json.loads(ckpt_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_bundle_checkpoint(ckpt_path: Path, data: dict[str, Any]) -> None:
    ckpt_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ckpt_path.with_name(f".{ckpt_path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(ckpt_path)


def has_device_backup(board: str) -> bool:
    rec_root = REPO_ROOT / "resources" / board / "recovery"
    if not rec_root.is_dir():
        return False
    for d in rec_root.iterdir():
        if d.is_dir() and (d / "xbl_a.bin").is_file() and (d / "SHA256SUMS.txt").is_file():
            return True
    return False


def discover_default_firmware_sources(board: str) -> list[Path]:
    """Discover local backup directories FIRST (prioritizing 2025-12-12+ on FV04, OpenFW EL2 on FV01), then vendor ROM dirs/zips."""
    sources: list[Path] = []
    rec_root = REPO_ROOT / "resources" / board / "recovery"
    rom_root = REPO_ROOT / "resources" / board / "roms"

    if board == "fv01":
        if rec_root.is_dir():
            for d in sorted(rec_root.iterdir(), reverse=True):
                if d.is_dir() and "openfw" in d.name.lower() and "pre-openfw" not in d.name.lower():
                    sources.append(d)
        if rom_root.is_dir():
            for d in sorted(rom_root.rglob("*")):
                if d.is_dir() and "openfw" in d.name.lower() and (any(d.glob("*.elf")) or any(d.glob("*.mbn"))):
                    if d not in sources:
                        sources.append(d)

    if rec_root.is_dir():
        for d in sorted(rec_root.iterdir(), reverse=True):
            if d.is_dir() and d not in sources:
                sources.append(d)

    if rom_root.is_dir():
        # Prefer unpacked directories first, then .zip archives
        for d in sorted(rom_root.rglob("*")):
            if (d.is_dir() and any(d.glob("*.elf"))) or (d.is_dir() and any(d.glob("*.mbn"))) or (d.is_dir() and any(d.glob("*.melf"))):
                if d not in sources:
                    sources.append(d)
        for z in sorted(rom_root.rglob("*.zip")):
            sources.append(z)
    return sources


def resolve_fv04_legacy_qupv3_nodes(fw_sources: list[Path]) -> tuple[list[str], str]:
    """Inspect FV04 `devcfg.mbn` / `devcfg_a.bin` in `fw_sources`; return `(disable_dt_nodes, summary)`."""
    if not fw_sources:
        return [], ""
    with tempfile.TemporaryDirectory(prefix="dk-devcfg-") as tdir:
        tmp_devcfg = Path(tdir) / "devcfg.mbn"
        try:
            stage_payload_binary(
                "devcfg.mbn",
                tmp_devcfg,
                "fv04",
                "",
                "",
                "",
                REPO_ROOT / "release" / "fv04",
                fw_sources,
                {},
            )
        except FileNotFoundError:
            return [], ""
        qup = inspect_fv04_devcfg_qupac(tmp_devcfg)
        return list(qup["disable_dt_nodes"]), str(qup["summary"])


def build_missing_userspace_debs(
    *,
    transport: BoardTransport,
    board: str,
    buildroot_dir: str,
    remote_work: str,
    local_out_dir: Path,
    build_qcom_va: bool,
    build_resources: bool,
    chroot_proxy_url: str = "",
) -> list[Path]:
    """Compile missing board userspace `.deb` packages (`qcom-va-driver`, `resources`) on-the-fly
    inside an ephemeral `overlayfs` mounted over `buildroot_dir` so neither the persistent
    buildroot nor the target rootfs is polluted with `-dev` / Rust build dependencies.
    """
    targets: list[str] = []
    if build_qcom_va:
        targets.append("qcom-va-driver")
    if build_resources:
        targets.append(f"resources (+{board})")
    print(f"      Building missing userspace .deb package(s) in isolated overlayfs: {', '.join(targets)} ...", flush=True)

    qva_flag = "1" if build_qcom_va else "0"
    res_flag = "1" if build_resources else "0"
    helpers = buildroot_shell_functions(buildroot_dir)
    cache_root = f"{buildroot_dir}-cache"
    pkg_script = f"""
set -euo pipefail
{helpers}
WORK={shlex.quote(remote_work)}
CACHE_ROOT={shlex.quote(cache_root)}
APT_CACHE="$CACHE_ROOT/apt-archives"
SRC_CACHE="$CACHE_ROOT/src"
OVL="$WORK/deb-ovl"
UPPER="$OVL/upper"
OWORK="$OVL/work"
MERGED="$OVL/merged"
BUILT_DIR="$WORK/built-debs"

cleanup_ovl() {{
    for sub in var/cache/apt/archives cache-src work dev/pts dev proc sys run; do
        umount -lf "$MERGED/$sub" 2>/dev/null || true
    done
    umount -lf "$MERGED" 2>/dev/null || true
    umount -lf "$OVL" 2>/dev/null || true
    rm -rf "$OVL" 2>/dev/null || true
}}
trap cleanup_ovl EXIT
cleanup_ovl
ensure_exec_mount "$BR"
ensure_exec_mount "$WORK"
mkdir -p "$OVL" "$BUILT_DIR" "$APT_CACHE/partial" "$SRC_CACHE/resources-apt"
mount --bind "$OVL" "$OVL"
mount -o bind,remount,rw,exec,suid,dev "$OVL" 2>/dev/null || true
mkdir -p "$UPPER" "$OWORK" "$MERGED"

mount -t overlay overlay -o "lowerdir=$BR,upperdir=$UPPER,workdir=$OWORK" "$MERGED"
mount -o remount,rw,exec,suid,dev "$MERGED" 2>/dev/null || true
mkdir -p "$MERGED/proc" "$MERGED/sys" "$MERGED/dev/pts" "$MERGED/run" "$MERGED/work" "$MERGED/cache-src" "$MERGED/var/cache/apt/archives" "$MERGED/tmp" "$MERGED/var/tmp"
chmod 1777 "$MERGED/tmp" "$MERGED/var/tmp"
mount -t proc proc "$MERGED/proc"
mount -t sysfs sys "$MERGED/sys"
mount --bind /dev "$MERGED/dev"
mount --bind /dev/pts "$MERGED/dev/pts"
mount -t tmpfs -o mode=0755 tmpfs "$MERGED/run"
mount --bind "$WORK" "$MERGED/work"
mount --bind "$SRC_CACHE" "$MERGED/cache-src"
mount --bind "$APT_CACHE" "$MERGED/var/cache/apt/archives"

mkdir -p "$MERGED/etc/apt/apt.conf.d"
cat > "$MERGED/etc/apt/apt.conf.d/99devkit-keep-cache" << 'KEOF'
Binary::apt::APT::Keep-Downloaded-Packages "true";
APT::Keep-Downloaded-Packages "true";
APT::Sandbox::User "root";
APT::Sandbox::Seccomp "false";
KEOF
if [ -n {shlex.quote(chroot_proxy_url)} ]; then
    printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\n' {shlex.quote(chroot_proxy_url)} {shlex.quote(chroot_proxy_url)} >> "$MERGED/etc/apt/apt.conf.d/99devkit-keep-cache"
fi

rm -f "$MERGED/etc/resolv.conf"
{{
    if [ -f /run/systemd/resolve/resolv.conf ]; then
        grep -E '^nameserver[[:space:]]+' /run/systemd/resolve/resolv.conf | grep -v '127\\.0\\.0\\.' || true
    fi
    if [ -f /etc/resolv.conf ]; then
        grep -E '^nameserver[[:space:]]+' /etc/resolv.conf | grep -v '127\\.0\\.0\\.' || true
    fi
    echo "nameserver 223.5.5.5"
    echo "nameserver 114.114.114.114"
}} | awk '!seen[$0]++' > "$MERGED/etc/resolv.conf"

cat > "$MERGED/usr/sbin/policy-rc.d" << 'PEOF'
#!/bin/sh
exit 101
PEOF
chmod 0755 "$MERGED/usr/sbin/policy-rc.d"
FAST_MIRROR="$(chroot "$MERGED" /bin/bash -c '
if [ -n {shlex.quote(chroot_proxy_url)} ]; then
    export http_proxy={shlex.quote(chroot_proxy_url)} https_proxy={shlex.quote(chroot_proxy_url)}
fi
best="http://ports.ubuntu.com/ubuntu-ports/"
best_spd=0
for m in http://ports.ubuntu.com/ubuntu-ports/ http://mirrors.aliyun.com/ubuntu-ports/ http://mirrors.tuna.tsinghua.edu.cn/ubuntu-ports/ http://mirrors.ustc.edu.cn/ubuntu-ports/; do
    spd="$(curl -fsSL -r 0-262143 --connect-timeout 2 --max-time 4 -o /dev/null -w "%{{speed_download}}" "${{m}}ls-lR.gz" 2>/dev/null | cut -d. -f1 || echo 0)"
    case "$spd" in ""|*[!0-9]*) spd=0 ;; esac
    if [ "$spd" -gt "$best_spd" ]; then best_spd="$spd"; best="$m"; fi
done
printf "%s" "$best"
')"
echo "[apt] Selected fastest Ubuntu 26.04 mirror for overlay build: $FAST_MIRROR"

chroot "$MERGED" /bin/bash -c '
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C.UTF-8 LANG=C.UTF-8
export DEBIAN_FRONTEND=noninteractive
if [ -n {shlex.quote(chroot_proxy_url)} ]; then
    export http_proxy={shlex.quote(chroot_proxy_url)} https_proxy={shlex.quote(chroot_proxy_url)} HTTP_PROXY={shlex.quote(chroot_proxy_url)} HTTPS_PROXY={shlex.quote(chroot_proxy_url)}
fi

if [ -f /etc/apt/sources.list.d/ubuntu.sources ]; then
    sed -i -e "s/^Types: deb$/Types: deb deb-src/" -e "s|^URIs: .*|URIs: '"$FAST_MIRROR"'|" /etc/apt/sources.list.d/ubuntu.sources
fi
apt-get update -qq
apt-get install -y --no-install-recommends dpkg-dev debhelper ca-certificates git patch

mkdir -p /tmp/pkgbuild
chmod 1777 /tmp/pkgbuild

if [ "{qva_flag}" = "1" ] && ! ls /work/built-debs/qcom-va-driver_*+{board}_*.deb >/dev/null 2>&1; then
    echo "[deb] Compiling patched qcom-va-driver (+{board}) from radxa-pkg/qcom-va-driver ..."
    rm -rf /tmp/pkgbuild/qva && mkdir -p /tmp/pkgbuild/qva
    if [ -d /work/rootfs-devkit/qcom-va-driver/debian ]; then
        rm -rf /cache-src/qcom-va-driver
        cp -a /work/rootfs-devkit/qcom-va-driver /cache-src/qcom-va-driver
    elif [ ! -d /cache-src/qcom-va-driver/debian ]; then
        rm -rf /cache-src/qcom-va-driver
        git clone --depth 1 https://github.com/radxa-pkg/qcom-va-driver.git /cache-src/qcom-va-driver
    fi
    cp -a /cache-src/qcom-va-driver /tmp/pkgbuild/qva/qcom-va-driver
    apt-get build-dep -y --no-install-recommends /tmp/pkgbuild/qva/qcom-va-driver
    (
        cd /tmp/pkgbuild/qva/qcom-va-driver
        if [ -f /work/rootfs-devkit/rootfs/common/userspace-src/qcom-va-driver-grd-enc.patch ]; then
            patch -p1 --forward < /work/rootfs-devkit/rootfs/common/userspace-src/qcom-va-driver-grd-enc.patch || true
            sed -i -E "1s/(\\+[a-z0-9]+)?\\)/+{board})/" debian/changelog
        fi
        DEB_BUILD_OPTIONS="parallel=$(nproc) nocheck" dpkg-buildpackage -B -uc -us
    )
    for d in /tmp/pkgbuild/qva/*.deb; do
        [ -f "$d" ] && cp -f "$d" /work/built-debs/
    done
fi

if [ "{res_flag}" = "1" ] && ! ls /work/built-debs/resources_*.deb >/dev/null 2>&1; then
    echo "[deb] Compiling patched GNOME Resources (+{board}) ..."
    rm -rf /tmp/pkgbuild/res && mkdir -p /tmp/pkgbuild/res && chmod 1777 /tmp/pkgbuild/res
    apt-get build-dep -y --no-install-recommends resources
    if ! ls /cache-src/resources-apt/*.dsc >/dev/null 2>&1; then
        (cd /cache-src/resources-apt && apt-get -d -o APT::Sandbox::User=root source resources)
    fi
    (cd /tmp/pkgbuild/res && dpkg-source -x /cache-src/resources-apt/*.dsc)
    RDIR="$(find /tmp/pkgbuild/res -maxdepth 1 -mindepth 1 -type d -name "resources-*" | head -n 1)"
    if [ -z "$RDIR" ]; then
        echo "ERROR: dpkg-source did not unpack a resources-* directory" >&2
        exit 1
    fi
    (
        cd "$RDIR"
        patch -p1 < /work/rootfs-devkit/rootfs/common/userspace-src/qcom-fv-resources-arm64.patch
        sed -i "1s/+qcomfv1/+{board}/" debian/changelog
        DEB_BUILD_OPTIONS="parallel=$(nproc) nocheck terse" dpkg-buildpackage -B -uc -us
    )
    for d in /tmp/pkgbuild/res/*.deb; do
        [ -f "$d" ] && cp -f "$d" /work/built-debs/
    done
fi

if [ -d /work/rootfs-devkit/debs ]; then
    cp -f /work/built-debs/*.deb /work/rootfs-devkit/debs/
fi
chmod -R a+rX /work/built-debs
ls -lh /work/built-debs
'
"""
    transport.run_script(pkg_script, timeout_s=2400, as_root=True)
    shutil.rmtree(local_out_dir, ignore_errors=True)
    transport.pull_tar_to_dir(f"{remote_work}/built-debs", ["."], local_out_dir, timeout_s=180)
    return sorted(local_out_dir.glob("*.deb"))


def select_bundled_debs(rel_pkg_dir: Path, *, include_ungoogled_chromium: bool = False) -> list[Path]:
    """Select archived .deb packages from release/<board>/packages/ for rootfs installation.

    ungoogled-chromium*.deb archives are opt-in (--install-ungoogled-chromium) and skipped by default.
    """
    if not rel_pkg_dir.is_dir():
        return []
    selected: list[Path] = []
    for p in sorted(rel_pkg_dir.glob("*.deb")):
        if p.name.startswith("ungoogled-chromium") and not include_ungoogled_chromium:
            continue
        selected.append(p)
    return selected


def run_host_py(script_rel: str, args_list: list[str], *, timeout_s: int = 600) -> str:
    cmd = [sys.executable, "-B", str(REPO_ROOT / script_rel), *args_list]
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=timeout_s, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{script_rel} failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}".strip())
    return proc.stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--board", required=True, choices=("fv01", "fv04"), help="Target board ID")
    ap.add_argument(
        "--out-dir",
        type=Path,
        help="Output 9008 package directory (default: scratch/<board>/images/<BOARD>_OpenFW_Ubuntu2604_9008)",
    )
    ap.add_argument("--host", default="", help="Target board SSH IP/hostname (uses USB ADB if omitted)")
    ap.add_argument("--user", default="ubuntu", help="SSH username when --host is used (default: ubuntu)")
    ap.add_argument("--ssh-key", default="", help="Optional SSH private key path")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB serial when multiple boards are attached")
    ap.add_argument("--sudo-pass", default="password", help="Board sudo password if non-root (default: password)")
    ap.add_argument(
        "--proxy",
        default="",
        help="Host network proxy (<port>, <host>:<port>, <scheme>://<host>:<port>, or 'none' for direct; e.g. 7890, 192.168.1.10:7890, socks5h://127.0.0.1:10808)",
    )
    ap.add_argument(
        "--buildroot-dir",
        default=DEFAULT_BOARD_BUILDROOT,
        help=f"Persistent isolated Ubuntu 26.04 chroot on target board (default: {DEFAULT_BOARD_BUILDROOT})",
    )
    ap.add_argument(
        "--buildroot-archive",
        default="",
        help="Optional local path or URL to prebuilt devkit-buildroot-ubuntu26.04-arm64.tar.gz (auto-detects release/shared/ or GitHub Releases if omitted)",
    )
    ap.add_argument(
        "--from-ubuntu-base",
        action="store_true",
        help="Bootstrap board buildroot from scratch via ubuntu-base + apt-get instead of prebuilt archive",
    )

    ap.add_argument("--skip-backup", action="store_true", help="Do not auto-run backup_board.py when resources/<board>/recovery/ has no device backup")
    ap.add_argument("--skip-firmware", action="store_true", help="Reuse existing firmware/staging/<board>/")
    ap.add_argument("--firmware-from-backup", action="store_true", help="Extract firmware offline from resources/<board>/recovery/")
    ap.add_argument("--skip-kernel", action="store_true", help="Reuse existing kernel/DTB/boot.img in release/<board>/kernel/")
    ap.add_argument("--skip-uboot", action="store_true", help="Reuse existing bootloader binaries in release/<board>/bootloader/")
    ap.add_argument("--skip-rootfs", action="store_true", help="Reuse an existing ext4 image (--rootfs-img)")
    ap.add_argument(
        "--skip-userspace-debs",
        action="store_true",
        help="Skip on-the-fly compilation of missing qcom-va-driver / GNOME Resources .deb packages during Stage 4",
    )
    ap.add_argument(
        "--rootfs-img",
        type=Path,
        help="Path to Ubuntu 26.04 ext4 image (output path when building Stage 4, or input path with --skip-rootfs)",
    )
    ap.add_argument("--ubuntu-base-tar", type=Path, help="Optional local ubuntu-base-26.04-*-arm64.tar.gz to avoid downloading")
    ap.add_argument("--qairt-src", type=Path, help="Optional host QAIRT SDK directory or .tar archive to bundle into /opt/qairt")
    ap.add_argument("--install-google-chrome", action="store_true", help="Install official Google Chrome Stable ARM64 in rootfs")
    ap.add_argument(
        "--install-ungoogled-chromium",
        action="store_true",
        help="Install archived ungoogled-chromium ARM64 .deb packages from release/<board>/packages/ in rootfs (disabled by default)",
    )
    ap.add_argument("--extra-deb", type=Path, nargs="*", default=[], help="Additional ARM64 .deb packages to install into rootfs")
    ap.add_argument("--default-user", default="ubuntu", help="Initial admin account in rootfs (default: ubuntu)")
    ap.add_argument("--default-pass", default="password", help="Initial admin password in rootfs (default: password)")
    ap.add_argument("--tfa-src", default="", help="Optional remote TF-A path on board when building FV01 bl2.mbn/fip.elf")
    ap.add_argument("--optee-src", default="", help="Optional remote OP-TEE path on board when building FV01 bl2.mbn/fip.elf")
    ap.add_argument(
        "--programmer",
        type=Path,
        help="Optional explicit path to Firehose 9008 programmer (auto-resolves from release/shared/ or GitHub Releases if omitted)",
    )
    ap.add_argument(
        "--firmware-source",
        type=Path,
        nargs="*",
        default=[],
        help="Explicit 9008 signed partition source dirs/ZIPs/files (auto-discovers resources/<board>/{recovery,roms} if omitted)",
    )
    ap.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically resume from verified stage checkpoints and cached downloads/source trees (default: enabled; pass --no-resume to rebuild all stages)",
    )
    ap.add_argument(
        "--force-rebuild",
        action="store_true",
        help="Alias for --no-resume: ignore stage checkpoints and rebuild all unskipped stages",
    )
    ap.add_argument("--clean-board-work",
        action="store_true",
        help="Optionally remove /var/tmp/devkit-bundle-<board> on board after build (kept cached by default; never removes --buildroot-dir)",
    )
    ap.add_argument("--clean-temp-rootfs", action="store_true", help="Delete intermediate local ext4 rootfs image after 9008 chunking")
    ap.add_argument("--dry-run", action="store_true", help="Validate inputs and print the 6-stage build plan without executing")
    args = ap.parse_args()
    resume = bool(args.resume) and not bool(args.force_rebuild)

    try:
        host_proxy = normalize_proxy_url(args.proxy)
        if host_proxy and not args.dry_run:
            verify_proxy_reachable(host_proxy)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"ERROR: {exc}") from exc

    board = args.board
    buildroot_dir = args.buildroot_dir
    cfg = parse_simple_yaml(REPO_ROOT / "boards" / f"{board}.yaml")
    gpt_layout_path = REPO_ROOT / "firmware" / "manifests" / "9008" / board / "gpt-layout.json"
    gpt_layout = json.loads(gpt_layout_path.read_text(encoding="utf-8"))
    sys_sectors = int(gpt_layout["system_partition"]["num_partition_sectors"])
    sys_bytes = sys_sectors * int(gpt_layout["sector_size_bytes"])

    out_dir = (
        args.out_dir.resolve()
        if args.out_dir
        else (REPO_ROOT / "scratch" / board / "images" / f"{board.upper()}_OpenFW_Ubuntu2604_9008")
    )
    rootfs_img = (
        args.rootfs_img.resolve()
        if args.rootfs_img
        else (REPO_ROOT / "scratch" / board / "images" / f"{board}-ubuntu2604.ext4")
    )
    fw_sources = [p.resolve() for p in args.firmware_source] if args.firmware_source else discover_default_firmware_sources(board)

    if not args.skip_kernel and not (REPO_ROOT / "kernel" / "linux" / ".git").exists():
        raise SystemExit("ERROR: kernel/linux is missing. Run `python tools/setup_env.py` first or pass --skip-kernel.")
    if not args.skip_uboot and not (REPO_ROOT / "uefi" / "u-boot" / "src" / ".git").exists():
        raise SystemExit("ERROR: uefi/u-boot/src is missing. Run `python tools/setup_env.py` first or pass --skip-uboot.")
    if args.skip_rootfs and not rootfs_img.is_file():
        raise SystemExit(f"ERROR: --skip-rootfs specified, but rootfs image does not exist: {rootfs_img}")
    if args.programmer and not args.programmer.is_file():
        raise SystemExit(f"ERROR: --programmer file not found: {args.programmer}")
    if args.qairt_src and not args.qairt_src.exists():
        raise SystemExit(f"ERROR: --qairt-src path does not exist: {args.qairt_src}")
    for deb in args.extra_deb:
        if not deb.is_file():
            raise SystemExit(f"ERROR: --extra-deb file not found: {deb}")

    auto_backup_needed = (
        not args.firmware_source
        and not has_device_backup(board)
        and not args.skip_backup
        and not args.firmware_from_backup
    )
    if not fw_sources and not auto_backup_needed:
        raise SystemExit(
            f"ERROR: No --firmware-source provided and none found under resources/{board}/recovery/ or resources/{board}/roms/."
        )

    need_buildroot = (not args.skip_kernel) or (not args.skip_uboot) or (not args.skip_rootfs)
    need_board = need_buildroot or auto_backup_needed or (not args.skip_firmware and not args.firmware_from_backup)
    transport = BoardTransport(
        host=args.host,
        user=args.user,
        ssh_key=args.ssh_key,
        adb_serial=args.adb_serial,
        sudo_pass=args.sudo_pass,
    )

    rel_pkg_dir = REPO_ROOT / "release" / board / "packages"
    bundled_debs = select_bundled_debs(
        rel_pkg_dir,
        include_ungoogled_chromium=bool(args.install_ungoogled_chromium),
    )
    all_extra_debs = [*bundled_debs, *(p.resolve() for p in args.extra_deb)]
    need_qcom_va = (
        not args.skip_rootfs
        and not args.skip_userspace_debs
        and board in ("fv01", "fv04")
        and not any(
            p.name.startswith("qcom-va-driver_") and f"+{board}" in p.name
            for p in all_extra_debs
        )
    )
    need_resources = (
        not args.skip_rootfs
        and not args.skip_userspace_debs
        and not any(p.name.startswith("resources_") for p in all_extra_debs)
    )

    prog_name = str(gpt_layout["programmer"])
    prog_url = str(gpt_layout.get("programmer_release_url", "")).strip()
    if args.programmer:
        prog_source = f"override:{args.programmer.resolve()}"
    elif (REPO_ROOT / "release" / "shared" / prog_name).is_file():
        prog_source = f"local:release/shared/{prog_name}"
    elif (REPO_ROOT / "resources" / board / "recovery" / "programmers" / prog_name).is_file():
        prog_source = f"local:resources/{board}/recovery/programmers/{prog_name}"
    elif prog_url:
        prog_source = f"github-release:{prog_url}"
    else:
        prog_source = "firmware_sources"

    plan = {
        "board": board,
        "soc": cfg["soc"]["part_number"],
        "host_proxy": host_proxy or None,
        "transport": transport.describe() if need_board else "offline-only",
        "isolated_board_buildroot": buildroot_dir if need_buildroot else None,
        "persistent_board_buildroot": True,
        "auto_partition_backup": auto_backup_needed,
        "out_dir": str(out_dir),
        "rootfs_img": str(rootfs_img),
        "system_partition_bytes": sys_bytes,
        "firmware_sources": [str(p) for p in fw_sources],
        "programmer_source": prog_source,
        "programmer_override": str(args.programmer.resolve()) if args.programmer else None,
        "extra_debs": [str(p) for p in all_extra_debs],
        "build_missing_debs_on_the_fly": [
            *(["qcom-va-driver"] if need_qcom_va else []),
            *([f"resources (+{board})"] if need_resources else []),
        ],
        "qairt_src": str(args.qairt_src.resolve()) if args.qairt_src else None,
        "install_google_chrome": bool(args.install_google_chrome),
        "install_ungoogled_chromium": bool(args.install_ungoogled_chromium),
        "stages": {
            "1_firmware": "skip" if args.skip_firmware else ("from-backup" if args.firmware_from_backup else f"live ({transport.mode})"),
            "2_kernel": "skip (reuse release/)" if args.skip_kernel else f"build inside isolated {buildroot_dir}",
            "3_uboot": "skip (reuse release/)" if args.skip_uboot else f"build inside isolated {buildroot_dir}",
            "4_rootfs": "skip (reuse --rootfs-img)" if args.skip_rootfs else f"provision Ubuntu 26.04 via isolated {buildroot_dir}",
            "5_stage_release": f"release/{board}/SHA256SUMS.txt",
            "6_assemble_9008": str(out_dir),
        },
    }
    if args.dry_run:
        print(json.dumps({"dry_run": True, "plan": plan}, indent=2), flush=True)
        return 0

    if (need_buildroot or args.clean_board_work) and buildroot_dir == DEFAULT_BOARD_BUILDROOT:
        buildroot_dir = resolve_board_buildroot_dir(
            requested_dir=buildroot_dir,
            host=args.host,
            user=args.user,
            ssh_key=args.ssh_key,
            adb_serial=args.adb_serial,
            sudo_pass=args.sudo_pass,
            remount_rw_exec=need_buildroot,
        )

    storage_base = Path(buildroot_dir).parent.as_posix().rstrip("/") or "/var/tmp"
    remote_work = f"{storage_base}/devkit-bundle-{board}"
    scratch_img_dir = REPO_ROOT / "scratch" / board / "images"
    scratch_img_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = scratch_img_dir / ".bundle-checkpoint.json"
    ckpt = load_bundle_checkpoint(ckpt_path) if resume else {}
    rel_board_dir = REPO_ROOT / "release" / board

    if need_buildroot:
        transport.run_script(
            f"set -eu; mkdir -p {shlex.quote(remote_work)}; chmod 0777 {shlex.quote(remote_work)}",
            timeout_s=30,
            as_root=True,
        )
        transport.remote_tmp_dir = remote_work
        print(
            f"[0/6] Ensuring persistent isolated ARM64 buildroot at {buildroot_dir} on board ({transport.describe()})...",
            flush=True,
        )
        prep_args = [
            "--board",
            board,
            "--skip-venv",
            "--skip-kernel-repo",
            "--skip-uboot-repo",
            "--prepare-board",
            "--buildroot-dir",
            buildroot_dir,
        ]
        if args.buildroot_archive:
            prep_args.extend(["--buildroot-archive", args.buildroot_archive])
        if args.from_ubuntu_base:
            prep_args.append("--from-ubuntu-base")
            if args.ubuntu_base_tar:
                prep_args.extend(["--ubuntu-base-tar", str(args.ubuntu_base_tar.resolve())])
        if args.host:
            prep_args.extend(["--host", args.host, "--user", args.user])
            if args.ssh_key:
                prep_args.extend(["--ssh-key", args.ssh_key])
        elif args.adb_serial:
            prep_args.extend(["--adb-serial", args.adb_serial])
        if host_proxy:
            prep_args.extend(["--proxy", host_proxy])
        prep_args.extend(["--sudo-pass", args.sudo_pass])
        run_host_py("tools/setup_env.py", prep_args, timeout_s=960)

    # ------------------------------------------------------------------
    # Stage 1: Read-Only Partition Backup (if missing) & Firmware Staging
    # ------------------------------------------------------------------
    if auto_backup_needed:
        print(f"[1a/6] Capturing read-only partition & GPT backup from live {board} board -> resources/{board}/recovery/ ...", flush=True)
        bkp_args = ["--board", board, "--sudo-pass", args.sudo_pass]
        if args.host:
            bkp_args.extend(["--host", args.host, "--user", args.user])
            if args.ssh_key:
                bkp_args.extend(["--ssh-key", args.ssh_key])
        else:
            bkp_args.append("--adb")
            if args.adb_serial:
                bkp_args.extend(["--adb-serial", args.adb_serial])
        run_host_py("tools/audit/backup_board.py", bkp_args, timeout_s=1800)
        fw_sources = discover_default_firmware_sources(board)

    fw_stage_dir = REPO_ROOT / "firmware" / "staging" / board
    fw_clean, fw_manifest_sha = is_firmware_staged_cleanly(board, fw_stage_dir)
    if args.skip_firmware:
        if not fw_stage_dir.is_dir():
            raise SystemExit(f"ERROR: --skip-firmware specified, but {fw_stage_dir} does not exist.")
        print(f"[1/6] Reusing existing staged firmware at {fw_stage_dir}", flush=True)
    elif resume and fw_clean:
        print(f"[1/6] [resume] Verified staged firmware at {fw_stage_dir} matches manifest; skipping re-extraction.", flush=True)
    else:
        print(f"[1/6] Staging {board} proprietary firmware...", flush=True)
        fw_args = ["--board", board]
        if args.firmware_from_backup:
            fw_args.append("--from-backup")
        elif args.host:
            fw_args.extend(["--host", args.host, "--user", args.user])
            if args.ssh_key:
                fw_args.extend(["--ssh-key", args.ssh_key])
        else:
            fw_args.extend(["--adb", "--sudo-pass", args.sudo_pass])
            if args.adb_serial:
                fw_args.extend(["--adb-serial", args.adb_serial])
        if host_proxy:
            fw_args.extend(["--proxy", host_proxy])
        run_host_py("tools/firmware/stage_board_firmware.py", fw_args, timeout_s=300)
        _, fw_manifest_sha = is_firmware_staged_cleanly(board, fw_stage_dir)

    legacy_qupv3_disable_nodes: list[str] = []
    runtime_fv04_dtb: Path | None = None
    if board == "fv04":
        legacy_qupv3_disable_nodes, devcfg_summary = resolve_fv04_legacy_qupv3_nodes(fw_sources)
        if legacy_qupv3_disable_nodes:
            print(
                f"      [compat] Detected legacy pre-2025-12 devcfg.mbn ({devcfg_summary}); "
                f"will disable incompatible 40-pin QUPv3 nodes in runtime DTB & boot.img: {legacy_qupv3_disable_nodes}",
                flush=True,
            )

    # ------------------------------------------------------------------
    # Stage 2: Isolated ARM64 Mainline Linux Kernel Build
    # ------------------------------------------------------------------
    staged_kernel_files: list[Path] = []
    staged_overlay_files: list[Path] = []
    built_krel = str(ckpt.get("built_krel", f"7.3.1-{board}"))
    canon_dtb_name = Path(str(cfg["boot"]["canonical_dtb"])).name

    kernel_tree_id = ""
    kernel_diff_bytes = b""
    kernel_fp = ""
    if not args.skip_kernel:
        kernel_tree_id, kernel_diff_bytes = git_tree_fingerprint(REPO_ROOT / "kernel" / "linux")
        k_cfg_sha = hash_paths(
            [
                REPO_ROOT / "boards" / f"{board}.yaml",
                REPO_ROOT / "firmware" / "manifests" / f"{board}-abl-dtbo-symbol-map.json",
                REPO_ROOT / "tools" / "bootimg" / ("pack_android_boot_v2.py" if board == "fv04" else "pack_legacy_boot.py"),
            ]
        )
        kernel_fp = hashlib.sha256(
            f"{kernel_tree_id}|{k_cfg_sha}|{fw_manifest_sha}|{json.dumps(legacy_qupv3_disable_nodes)}".encode("utf-8")
        ).hexdigest()

    rel_kdir = rel_board_dir / "kernel"
    expected_kver = built_krel.split("-")[0]
    expected_rel_kernel_files = [
        rel_kdir / f"Image-{built_krel}",
        rel_kdir / canon_dtb_name,
        *(
            [rel_kdir / f"boot-fv04-{expected_kver}.img", rel_kdir / f"boot-fv04-{expected_kver}-ufs.img"]
            if board == "fv04"
            else [rel_kdir / f"boot-fv01-{expected_kver}.img"]
        ),
    ]
    can_resume_kernel = (
        resume
        and not args.skip_kernel
        and bool(kernel_fp)
        and ckpt.get("kernel_fp") == kernel_fp
        and all(p.is_file() for p in expected_rel_kernel_files)
    )

    if args.skip_kernel:
        print(f"[2/6] Skipping kernel build; reusing release/{board}/kernel/", flush=True)
    elif can_resume_kernel:
        print(f"[2/6] [resume] Kernel {built_krel} & boot images match HEAD/config; reusing release/{board}/kernel/", flush=True)
    else:
        remote_k_tree = transport.run_script(
            f"cat {shlex.quote(remote_work)}/linux-src/.devkit-tree-id 2>/dev/null || true",
            timeout_s=20,
            as_root=False,
        ).strip()
        if resume and remote_k_tree == kernel_tree_id:
            print(f"[2/6] [resume] Kernel source tree unchanged on board; running incremental build in {buildroot_dir}...", flush=True)
        else:
            print(f"[2/6] Streaming kernel/linux HEAD and compiling inside isolated {buildroot_dir}...", flush=True)
            k_tar, k_diff = git_archive_with_dirty(REPO_ROOT / "kernel" / "linux", timeout_s=300)
            transport.run_script(f"set -eu; rm -rf {shlex.quote(remote_work)}/linux-src; mkdir -p {shlex.quote(remote_work)}/linux-src", timeout_s=60, as_root=True)
            transport.run_script(f"set -eu; chmod 0777 {shlex.quote(remote_work)} {shlex.quote(remote_work)}/linux-src", timeout_s=30, as_root=True)
            transport.push_tar_bytes(k_tar, f"{remote_work}/linux-src", timeout_s=300)
            if k_diff.strip():
                pbuf = io.BytesIO()
                with tarfile.open(fileobj=pbuf, mode="w", format=tarfile.PAX_FORMAT) as tf:
                    ti = tarfile.TarInfo(name="local.patch")
                    ti.size = len(k_diff)
                    ti.mode = 0o644
                    tf.addfile(ti, io.BytesIO(k_diff))
                transport.push_tar_bytes(pbuf.getvalue(), f"{remote_work}/linux-src", timeout_s=60)

        defcfg = str(cfg["kernel"]["defconfig"])
        frag = str(cfg["kernel"]["fragment"])
        extra_fw_blobs: list[str] = []
        for kcfg_name in (defcfg, frag):
            kcfg_path = REPO_ROOT / "kernel" / "linux" / "arch" / "arm64" / "configs" / kcfg_name
            if kcfg_path.is_file():
                for raw_ln in kcfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s_ln = raw_ln.strip()
                    if s_ln.startswith('CONFIG_EXTRA_FIRMWARE="') and s_ln.endswith('"'):
                        val = s_ln[len('CONFIG_EXTRA_FIRMWARE="') : -1].strip()
                        extra_fw_blobs = [x for x in val.split() if x]
        if extra_fw_blobs:
            transport.run_script(
                f"set -eu; rm -rf {shlex.quote(remote_work)}/kfw; mkdir -p {shlex.quote(remote_work)}/kfw; chmod 0777 {shlex.quote(remote_work)}/kfw",
                timeout_s=30,
                as_root=True,
            )
            kfw_entries: list[tuple[Path, str]] = []
            missing_kfw: list[str] = []
            for rel_fw in extra_fw_blobs:
                cand_fw = fw_stage_dir / rel_fw
                if cand_fw.is_file() and cand_fw.stat().st_size > 0:
                    kfw_entries.append((cand_fw, rel_fw))
                else:
                    missing_kfw.append(rel_fw)
            if kfw_entries:
                transport.push_tar_bytes(build_tar_from_paths(kfw_entries), f"{remote_work}/kfw", timeout_s=60)
            if missing_kfw:
                q_missing = " ".join(shlex.quote(x) for x in missing_kfw)
                seed_sh = (
                    f"set -eu; KFW={shlex.quote(remote_work)}/kfw; "
                    f"for rel in {q_missing}; do "
                    '  mkdir -p "$KFW/$(dirname "$rel")"; '
                    '  for base in /lib/firmware /usr/lib/firmware; do '
                    '    if [ -s "$base/$rel" ]; then cp -Lf "$base/$rel" "$KFW/$rel"; break; fi; '
                    "  done; "
                    '  if [ ! -s "$KFW/$rel" ]; then echo "MISSING_KFW:$rel" >&2; exit 1; fi; '
                    "done"
                )
                transport.run_script(seed_sh, timeout_s=30, as_root=True)

        kbuild_inner = f"""
set -euo pipefail
KSRC=/work/linux-src
KOUT=/work/kout
KMOD=/work/kmod
KSTAGE=/work/kstage
if [ -f "$KSRC/local.patch" ]; then
    (cd "$KSRC" && git apply local.patch && rm -f local.patch)
fi
printf '%s\\n' {shlex.quote(kernel_tree_id)} > "$KSRC/.devkit-tree-id"
rm -rf "$KMOD" "$KSTAGE"
mkdir -p "$KOUT" "$KMOD" "$KSTAGE/overlays"
make -C "$KSRC" ARCH=arm64 O="$KOUT" {shlex.quote(defcfg)} {shlex.quote(frag)}
if [ -d /work/kfw ] && grep -q '^CONFIG_EXTRA_FIRMWARE="' "$KOUT/.config"; then
    sed -i 's|^CONFIG_EXTRA_FIRMWARE_DIR=.*|CONFIG_EXTRA_FIRMWARE_DIR="/work/kfw"|' "$KOUT/.config"
    make -C "$KSRC" ARCH=arm64 O="$KOUT" olddefconfig
fi
make -C "$KSRC" ARCH=arm64 O="$KOUT" -j"$(nproc)" Image dtbs modules
make -C "$KSRC" ARCH=arm64 O="$KOUT" INSTALL_MOD_PATH="$KMOD" INSTALL_MOD_STRIP=1 modules_install
KREL="$(cat "$KOUT/include/config/kernel.release")"
cp -f "$KOUT/arch/arm64/boot/Image" "$KSTAGE/Image-$KREL"
for d in "$KOUT"/arch/arm64/boot/dts/qcom/*{board}*.dtb; do
    [ -f "$d" ] && cp -f "$d" "$KSTAGE/"
done
for o in "$KOUT"/arch/arm64/boot/dts/qcom/*{board}*.dtbo "$KOUT"/arch/arm64/boot/dts/qcom/kodiak-el2.dtbo; do
    if [ -f "$o" ]; then
        if [ "{board}" = "fv01" ] || [ "$(basename "$o")" != "kodiak-el2.dtbo" ]; then
            cp -f "$o" "$KSTAGE/overlays/"
        fi
    fi
done
chmod -R a+rX "$KSTAGE"
echo "KERNEL_RELEASE=$KREL"
"""
        k_out = transport.run_in_buildroot(buildroot_dir, remote_work, kbuild_inner, timeout_s=3600)
        for ln in k_out.splitlines():
            if ln.startswith("KERNEL_RELEASE="):
                built_krel = ln.split("=", 1)[1].strip()

        k_pull_dir = scratch_img_dir / "kstage"
        shutil.rmtree(k_pull_dir, ignore_errors=True)
        transport.pull_tar_to_dir(f"{remote_work}/kstage", ["."], k_pull_dir, timeout_s=300)

        img_file = k_pull_dir / f"Image-{built_krel}"
        canon_dtb = k_pull_dir / canon_dtb_name
        staged_kernel_files.extend([img_file, canon_dtb])
        if board == "fv01" and (k_pull_dir / "qcs6490-fv01-el2.dtb").is_file():
            staged_kernel_files.append(k_pull_dir / "qcs6490-fv01-el2.dtb")
        for dtbo in sorted((k_pull_dir / "overlays").glob("*.dtbo")):
            staged_overlay_files.append(dtbo)

        if board == "fv04":
            ufs_pack_dtb = canon_dtb
            if legacy_qupv3_disable_nodes:
                patched_dtb_bytes, _ = disable_fdt_nodes(canon_dtb.read_bytes(), legacy_qupv3_disable_nodes)
                runtime_fv04_dtb = scratch_img_dir / "qcs8550-fv04-runtime.dtb"
                runtime_fv04_dtb.write_bytes(patched_dtb_bytes)
                ufs_pack_dtb = runtime_fv04_dtb
            abl_boot = scratch_img_dir / f"boot-fv04-{built_krel.split('-')[0]}.img"
            ufs_boot = scratch_img_dir / f"boot-fv04-{built_krel.split('-')[0]}-ufs.img"
            abl_manifest = abl_boot.with_suffix(".manifest.json")
            ufs_manifest = ufs_boot.with_suffix(".manifest.json")
            run_host_py(
                "tools/bootimg/pack_android_boot_v2.py",
                [
                    "--board",
                    "fv04",
                    "--gzip",
                    "--kernel",
                    str(img_file),
                    "--dtb",
                    str(canon_dtb),
                    "--output",
                    str(abl_boot),
                    "--manifest",
                    str(abl_manifest),
                ],
                timeout_s=120,
            )
            run_host_py(
                "tools/bootimg/pack_android_boot_v2.py",
                [
                    "--board",
                    "fv04",
                    "--no-abl-quarantine",
                    "--gzip",
                    "--kernel",
                    str(img_file),
                    "--dtb",
                    str(ufs_pack_dtb),
                    "--output",
                    str(ufs_boot),
                    "--manifest",
                    str(ufs_manifest),
                ],
                timeout_s=120,
            )
            staged_kernel_files.extend([abl_boot, abl_manifest, ufs_boot, ufs_manifest])
        else:
            leg_boot = scratch_img_dir / f"boot-fv01-{built_krel.split('-')[0]}.img"
            leg_manifest = leg_boot.with_suffix(".manifest.json")
            run_host_py(
                "tools/bootimg/pack_legacy_boot.py",
                [
                    "--board",
                    "fv01",
                    "--kernel",
                    str(img_file),
                    "--dtb",
                    str(canon_dtb),
                    "--output",
                    str(leg_boot),
                    "--manifest",
                    str(leg_manifest),
                ],
                timeout_s=120,
            )
            staged_kernel_files.extend([leg_boot, leg_manifest])

        run_host_py("tools/audit/validate_board_port.py", ["--board", board, "--dtb", str(canon_dtb)], timeout_s=120)
        k_stage_args = ["--board", board, "--skip-dtb-validation", "--kernel", *(str(p) for p in staged_kernel_files)]
        if staged_overlay_files:
            k_stage_args.extend(["--overlay", *(str(p) for p in staged_overlay_files)])
        run_host_py("tools/release/stage_board_release.py", k_stage_args, timeout_s=180)
        staged_kernel_files.clear()
        staged_overlay_files.clear()
        ckpt["kernel_fp"] = kernel_fp
        ckpt["built_krel"] = built_krel
        save_bundle_checkpoint(ckpt_path, ckpt)

    # ------------------------------------------------------------------
    # Stage 3: Isolated ARM64 Open-Source U-Boot 2026.10 Build
    # ------------------------------------------------------------------
    staged_bootloader_files: list[Path] = []
    dtb_for_uboot = (
        (scratch_img_dir / "kstage" / canon_dtb_name)
        if (scratch_img_dir / "kstage" / canon_dtb_name).is_file()
        else (rel_board_dir / "kernel" / canon_dtb_name)
    )
    uboot_tree_id = ""
    uboot_fp = ""
    fv01_el2_fip_inputs: list[Path] = []
    if board == "fv01":
        for el2_fn in ("bl2.mbn", "bl31.bin", "tee-raw.bin"):
            for el2_dir in (
                REPO_ROOT / "release" / "fv01" / "bootloader",
                REPO_ROOT / "resources" / "fv01" / "recovery" / "openfw-el2-20261119",
            ):
                if (el2_dir / el2_fn).is_file():
                    fv01_el2_fip_inputs.append(el2_dir / el2_fn)
                    break
    if not args.skip_uboot:
        uboot_tree_id, _ = git_tree_fingerprint(REPO_ROOT / "uefi" / "u-boot" / "src")
        u_cfg_sha = hash_paths(
            [
                REPO_ROOT / "boards" / f"{board}.yaml",
                REPO_ROOT / "firmware" / "manifests" / f"{board}-abl-dtbo-symbol-map.json",
                REPO_ROOT / "tools" / "bootimg",
                dtb_for_uboot,
                *fv01_el2_fip_inputs,
            ]
        )
        uboot_fp = hashlib.sha256(f"{uboot_tree_id}|{u_cfg_sha}|{args.tfa_src}|{args.optee_src}".encode("utf-8")).hexdigest()

    rel_bdir = rel_board_dir / "bootloader"
    expected_rel_bootloader = (
        [rel_bdir / "bl2.mbn", rel_bdir / "fip.elf"]
        if board == "fv01"
        else [rel_bdir / "u-boot-fv04-uefi.mbn", rel_bdir / "u-boot-fv04-chainload.img"]
    )
    can_resume_uboot = (
        resume
        and not args.skip_uboot
        and bool(uboot_fp)
        and ckpt.get("uboot_fp") == uboot_fp
        and rel_bdir.is_dir()
        and all(p.is_file() for p in expected_rel_bootloader)
    )

    if args.skip_uboot:
        print(f"[3/6] Skipping U-Boot build; reusing release/{board}/bootloader/", flush=True)
    elif can_resume_uboot:
        print(f"[3/6] [resume] U-Boot artifacts match HEAD/DTB fingerprint; reusing release/{board}/bootloader/", flush=True)
    else:
        u_remote = f"{remote_work}/uboot-devkit"
        remote_u_tree = transport.run_script(
            f"cat {shlex.quote(u_remote)}/.devkit-tree-id 2>/dev/null || true",
            timeout_s=20,
            as_root=False,
        ).strip()
        if resume and remote_u_tree == uboot_tree_id:
            print(f"[3/6] [resume] U-Boot source tree unchanged on board; rebuilding in {buildroot_dir}...", flush=True)
        else:
            print(f"[3/6] Streaming uefi/u-boot/src and building U-Boot 2026.10 inside isolated {buildroot_dir}...", flush=True)
            u_tar, u_diff = git_archive_with_dirty(REPO_ROOT / "uefi" / "u-boot" / "src", timeout_s=180)
            transport.run_script(
                f"set -eu; rm -rf {shlex.quote(u_remote)}; mkdir -p {shlex.quote(u_remote)}/uefi/u-boot/src; chmod -R 0777 {shlex.quote(remote_work)}",
                timeout_s=60,
                as_root=True,
            )
            transport.push_tar_bytes(u_tar, f"{u_remote}/uefi/u-boot/src", timeout_s=180)
            if u_diff.strip():
                pbuf = io.BytesIO()
                with tarfile.open(fileobj=pbuf, mode="w", format=tarfile.PAX_FORMAT) as tf:
                    ti = tarfile.TarInfo(name="uboot-local.patch")
                    ti.size = len(u_diff)
                    ti.mode = 0o644
                    tf.addfile(ti, io.BytesIO(u_diff))
                transport.push_tar_bytes(pbuf.getvalue(), f"{u_remote}/uefi/u-boot/src", timeout_s=60)

        helper_entries: list[tuple[Path, str]] = [
            (REPO_ROOT / "boards" / f"{board}.yaml", f"boards/{board}.yaml"),
            (REPO_ROOT / "firmware" / "manifests" / f"{board}-abl-dtbo-symbol-map.json", f"firmware/manifests/{board}-abl-dtbo-symbol-map.json"),
            (REPO_ROOT / "tools" / "bootimg", "tools/bootimg"),
        ]
        if dtb_for_uboot.is_file():
            helper_entries.append((dtb_for_uboot, f"scratch/{board}/images/{canon_dtb_name}"))
        for el2_p in fv01_el2_fip_inputs:
            helper_entries.append((el2_p, f"release/fv01/bootloader/{el2_p.name}"))
        transport.push_tar_bytes(build_tar_from_paths(helper_entries), u_remote, timeout_s=120)

        env_extra = ""
        if args.tfa_src:
            env_extra += f" TFA_SRC={shlex.quote(args.tfa_src)}"
        if args.optee_src:
            env_extra += f" OPTEE_SRC={shlex.quote(args.optee_src)}"

        uboot_inner = f"""
set -euo pipefail
cd /work/uboot-devkit
if [ -f uefi/u-boot/src/uboot-local.patch ]; then
    (cd uefi/u-boot/src && patch -p1 < uboot-local.patch && rm -f uboot-local.patch)
fi
if [ ! -d uefi/u-boot/src/.git ]; then
    git -C uefi/u-boot/src init -q
    git -C uefi/u-boot/src config user.email "devkit@local"
    git -C uefi/u-boot/src config user.name "devkit"
    git -C uefi/u-boot/src add -A && git -C uefi/u-boot/src commit -q -m "snapshot"
fi
printf '%s\\n' {shlex.quote(uboot_tree_id)} > /work/uboot-devkit/.devkit-tree-id
{env_extra} bash tools/bootimg/build_uboot.sh --board {shlex.quote(board)}
chmod -R a+rX scratch/{shlex.quote(board)}/images
"""
        transport.run_in_buildroot(buildroot_dir, remote_work, uboot_inner, timeout_s=1200)
        u_pull_dir = scratch_img_dir / "ustage"
        shutil.rmtree(u_pull_dir, ignore_errors=True)
        transport.pull_tar_to_dir(f"{u_remote}/scratch/{board}/images", ["."], u_pull_dir, timeout_s=180)
        for uf in sorted(u_pull_dir.iterdir()):
            if uf.is_file() and uf.name != canon_dtb_name:
                staged_bootloader_files.append(uf)
        if staged_bootloader_files:
            run_host_py(
                "tools/release/stage_board_release.py",
                ["--board", board, "--bootloader", *(str(p) for p in staged_bootloader_files)],
                timeout_s=180,
            )
            staged_bootloader_files.clear()
        ckpt["uboot_fp"] = uboot_fp
        save_bundle_checkpoint(ckpt_path, ckpt)

    # ------------------------------------------------------------------
    # Stage 4: Clean Ubuntu 26.04 LTS Rootfs Build + Sparse Pull
    # ------------------------------------------------------------------
    staged_package_files: list[Path] = []
    debstage_dir = scratch_img_dir / "debstage"
    if resume and debstage_dir.is_dir():
        leftover_debs = sorted(debstage_dir.glob("*.deb"))
        if leftover_debs:
            run_host_py(
                "tools/release/stage_board_release.py",
                ["--board", board, "--package", *(str(p) for p in leftover_debs)],
                timeout_s=180,
            )
    if args.skip_rootfs:
        print(f"[4/6] Skipping rootfs build; reusing {rootfs_img}", flush=True)
    else:
        # Refresh bundled .debs from release/<board>/packages/ so any previously staged .debs are reused automatically
        bundled_debs = select_bundled_debs(
            rel_pkg_dir,
            include_ungoogled_chromium=bool(args.install_ungoogled_chromium),
        )
        all_extra_debs = [*bundled_debs, *(p.resolve() for p in args.extra_deb)]
        need_qcom_va = (
            not args.skip_userspace_debs
            and board in ("fv01", "fv04")
            and not any(
                p.name.startswith("qcom-va-driver_") and f"+{board}" in p.name
                for p in all_extra_debs
            )
        )
        need_resources = (
            not args.skip_userspace_debs
            and not any(p.name.startswith("resources_") for p in all_extra_debs)
        )

        r_stage = f"{remote_work}/rootfs-devkit"
        adb_proxy_bridge: AdbHttpProxyBridge | None = None
        chroot_proxy_url = ""
        if not transport.host:
            net_probe = transport.run_script(
                "if ip route show default 2>/dev/null | grep -q '^default '; then "
                "if command -v curl >/dev/null 2>&1; then "
                "curl -fsSL -r 0-63 --connect-timeout 2 --max-time 4 -o /dev/null http://mirrors.aliyun.com/ubuntu-ports/ls-lR.gz && echo DIRECT_OK || echo NEED_TUNNEL; "
                "elif command -v wget >/dev/null 2>&1; then "
                "wget -q --spider --timeout=4 http://mirrors.aliyun.com/ubuntu-ports/ls-lR.gz && echo DIRECT_OK || echo NEED_TUNNEL; "
                "else echo DIRECT_OK; fi; "
                "else echo NEED_TUNNEL; fi",
                timeout_s=15,
                as_root=False,
            ).strip()
            if "DIRECT_OK" not in net_probe:
                adb_proxy_bridge = AdbHttpProxyBridge(serial=transport.resolve_adb(), upstream_proxy=host_proxy)
                chroot_proxy_url = adb_proxy_bridge.start()
                print(
                    f"      [net] Target board has no direct outbound Internet route; enabled ephemeral USB `adb reverse` HTTP tunnel ({chroot_proxy_url})",
                    flush=True,
                )

        try:
            if need_qcom_va or need_resources:
                deb_stage_entries: list[tuple[Path, str]] = [
                    (REPO_ROOT / "rootfs" / "common" / "userspace-src", "rootfs/common/userspace-src"),
                ]
                if need_qcom_va:
                    qva_local = ensure_host_git_repo(
                        label="qcom-va-driver",
                        dest=REPO_ROOT / "scratch" / "shared" / "qcom-va-driver",
                        repo_url=QCOM_VA_DRIVER_REPO,
                        git_proxy=host_proxy,
                    )
                    deb_stage_entries.append((qva_local, "qcom-va-driver"))
                transport.run_script(
                    f"set -eu; rm -rf {shlex.quote(r_stage)}; mkdir -p {shlex.quote(r_stage)}/debs; chmod -R 0777 {shlex.quote(remote_work)}",
                    timeout_s=60,
                    as_root=True,
                )
                transport.push_tar_bytes(
                    build_tar_from_paths(deb_stage_entries),
                    r_stage,
                    timeout_s=120,
                )
                if adb_proxy_bridge is not None:
                    adb_proxy_bridge.ensure_reverse()
                built_debs = build_missing_userspace_debs(
                    transport=transport,
                    board=board,
                    buildroot_dir=buildroot_dir,
                    remote_work=remote_work,
                    local_out_dir=scratch_img_dir / "debstage",
                    build_qcom_va=need_qcom_va,
                    build_resources=need_resources,
                    chroot_proxy_url=chroot_proxy_url,
                )
                if built_debs:
                    run_host_py(
                        "tools/release/stage_board_release.py",
                        ["--board", board, "--package", *(str(p) for p in built_debs)],
                        timeout_s=180,
                    )
                bundled_debs = select_bundled_debs(
                    rel_pkg_dir,
                    include_ungoogled_chromium=bool(args.install_ungoogled_chromium),
                )
                all_extra_debs = [*bundled_debs, *(p.resolve() for p in args.extra_deb)]

            ensure_host_git_repo(
                label="fastrpc-public",
                dest=REPO_ROOT / "rootfs" / "common" / "userspace-src" / "fastrpc-public",
                repo_url=FASTRPC_PUBLIC_REPO,
                commit=FASTRPC_PUBLIC_COMMIT,
                git_proxy=host_proxy,
            )

            qairt_desc = ""
            if args.qairt_src:
                qsrc_r = args.qairt_src.resolve()
                qairt_desc = f"{qsrc_r}:{qsrc_r.stat().st_mtime_ns}"

            rootfs_input_sha = hash_paths(
                [
                    REPO_ROOT / "rootfs" / "common",
                    REPO_ROOT / "rootfs" / "board-packages" / board,
                    REPO_ROOT / "tools" / "rootfs",
                    REPO_ROOT / "uefi" / "extlinux" / f"{board}.conf",
                    rel_kdir,
                    *all_extra_debs,
                ]
            )
            rootfs_fp = hashlib.sha256(
                f"{rootfs_input_sha}|{fw_manifest_sha}|{kernel_fp}|{sys_bytes}|"
                f"{bool(args.install_google_chrome)}|{bool(args.install_ungoogled_chromium)}|"
                f"{args.default_user}|{args.default_pass}|{qairt_desc}|"
                f"{json.dumps(legacy_qupv3_disable_nodes)}".encode("utf-8")
            ).hexdigest()

            remote_ext4 = f"{remote_work}/{board}-ubuntu2604.ext4"
            remote_rootfs_fp_file = f"{remote_work}/.rootfs-ready-fp"
            can_resume_host_rootfs = (
                resume
                and ckpt.get("rootfs_fp") == rootfs_fp
                and rootfs_img.is_file()
                and rootfs_img.stat().st_size == sys_bytes
            )

            if can_resume_host_rootfs:
                print(f"[4/6] [resume] Local ext4 rootfs image matches input fingerprint; reusing {rootfs_img}", flush=True)
            else:
                remote_ready_fp = ""
                if resume:
                    remote_ready_fp = transport.run_script(
                        f"if [ -s {shlex.quote(remote_ext4)} ] && [ -f {shlex.quote(remote_rootfs_fp_file)} ]; then cat {shlex.quote(remote_rootfs_fp_file)}; fi",
                        timeout_s=20,
                        as_root=False,
                    ).strip()

                if resume and remote_ready_fp == rootfs_fp:
                    print(
                        f"[4/6] [resume] Verified remote ext4 image on board matches fingerprint; resuming sparse pull -> {rootfs_img} ...",
                        flush=True,
                    )
                else:
                    print(f"[4/6] Provisioning clean Ubuntu 26.04 LTS rootfs via isolated {buildroot_dir} ({sys_bytes / (1024**3):.2f} GiB logical)...", flush=True)
                    transport.run_script(
                        f"set -eu; rm -rf {shlex.quote(r_stage)} {shlex.quote(remote_rootfs_fp_file)}; mkdir -p {shlex.quote(r_stage)}/debs; chmod -R 0777 {shlex.quote(remote_work)}",
                        timeout_s=60,
                        as_root=True,
                    )

                    rootfs_bundle_entries: list[tuple[Path, str]] = [
                        (REPO_ROOT / "rootfs" / "common", "rootfs/common"),
                        (REPO_ROOT / "rootfs" / "board-packages" / board, f"rootfs/board-packages/{board}"),
                        (REPO_ROOT / "tools" / "rootfs", "tools/rootfs"),
                        (REPO_ROOT / "uefi" / "extlinux" / f"{board}.conf", f"uefi/extlinux/{board}.conf"),
                        (fw_stage_dir, f"firmware/staging/{board}"),
                    ]
                    if rel_kdir.is_dir() and any(rel_kdir.iterdir()):
                        rootfs_bundle_entries.append((rel_kdir, "prebuilt-kernel"))
                    if board == "fv04" and legacy_qupv3_disable_nodes:
                        if runtime_fv04_dtb is None:
                            base_dtb = rel_kdir / canon_dtb_name
                            if base_dtb.is_file():
                                patched_dtb_bytes, _ = disable_fdt_nodes(base_dtb.read_bytes(), legacy_qupv3_disable_nodes)
                                runtime_fv04_dtb = scratch_img_dir / "qcs8550-fv04-runtime.dtb"
                                runtime_fv04_dtb.write_bytes(patched_dtb_bytes)
                        if runtime_fv04_dtb is not None and runtime_fv04_dtb.is_file():
                            rootfs_bundle_entries.append((runtime_fv04_dtb, "runtime-fv04.dtb"))
                    for deb in all_extra_debs:
                        rootfs_bundle_entries.append((deb, f"debs/{deb.name}"))

                    cache_root = f"{buildroot_dir}-cache"
                    cached_ubase = f"{cache_root}/ubuntu-base-26.04-arm64.tar.gz"
                    cached_chrome = f"{cache_root}/downloads/google-chrome-stable_current_arm64.deb"

                    if args.install_google_chrome and ((host_proxy and host_proxy != "direct") or bool(chroot_proxy_url)):
                        has_board_chrome = (
                            transport.run_script(
                                f"if [ -s {shlex.quote(cached_chrome)} ]; then echo YES; else echo NO; fi",
                                timeout_s=20,
                                as_root=False,
                            ).strip()
                            == "YES"
                        )
                        if not has_board_chrome:
                            chrome_local = download_url_verified(
                                GOOGLE_CHROME_ARM64_DEB_URL,
                                REPO_ROOT / "scratch" / "shared" / "google-chrome-stable_current_arm64.deb",
                                min_bytes=50 * 1024 * 1024,
                                allow_404=False,
                                timeout_s=300,
                                proxy=host_proxy,
                            )
                            if chrome_local is not None and chrome_local.is_file():
                                rootfs_bundle_entries.append((chrome_local, "debs/google-chrome-stable_current_arm64.deb"))

                    transport.push_tar_bytes(build_tar_from_paths(rootfs_bundle_entries), r_stage, timeout_s=600)

                    if args.ubuntu_base_tar:
                        transport.push_file_stream(args.ubuntu_base_tar.resolve(), f"{remote_work}/ubuntu-base-26.04-arm64.tar.gz", timeout_s=600)
                    elif (host_proxy and host_proxy != "direct") or bool(chroot_proxy_url):
                        has_board_ubase = (
                            transport.run_script(
                                f"if [ -s {shlex.quote(cached_ubase)} ]; then echo YES; else echo NO; fi",
                                timeout_s=20,
                                as_root=False,
                            ).strip()
                            == "YES"
                        )
                        if not has_board_ubase:
                            local_ubase = fetch_ubuntu_base_on_host(REPO_ROOT / "scratch" / "shared", proxy=host_proxy)
                            transport.push_file_stream(local_ubase, f"{remote_work}/ubuntu-base-26.04-arm64.tar.gz", timeout_s=600)

                    chroot_qairt = ""
                    if args.qairt_src:
                        qsrc = args.qairt_src.resolve()
                        if qsrc.is_file():
                            transport.push_file_stream(qsrc, f"{remote_work}/{qsrc.name}", timeout_s=900)
                            chroot_qairt = f"/work/{qsrc.name}"
                        else:
                            qtar_local = scratch_img_dir / f".qairt-{board}-tmp.tar"
                            print(f"      Packing local QAIRT directory {qsrc} -> temporary tar for upload...", flush=True)
                            q_dirname = qsrc.name if qsrc.name.startswith("qairt") else f"qairt-{qsrc.name}"
                            with tarfile.open(qtar_local, mode="w") as tf:
                                tf.add(str(qsrc), arcname=q_dirname)
                            try:
                                transport.push_file_stream(qtar_local, f"{remote_work}/qairt-bundle.tar", timeout_s=900)
                                chroot_qairt = "/work/qairt-bundle.tar"
                            finally:
                                qtar_local.unlink(missing_ok=True)

                    install_chrome_flag = "1" if args.install_google_chrome else "0"
                    helpers = buildroot_shell_functions(buildroot_dir)
                    if adb_proxy_bridge is not None:
                        adb_proxy_bridge.ensure_reverse()

                    # Reuse cached ubuntu-base + persistent APT & Chrome download caches across retries!
                    rootfs_outer_script = f"""
set -euo pipefail
{helpers}
WORK={shlex.quote(remote_work)}
IMG={shlex.quote(remote_ext4)}
CACHE_ROOT={shlex.quote(cache_root)}
CACHE_TAR={shlex.quote(cached_ubase)}
APT_CACHE="$CACHE_ROOT/apt-archives"
DL_CACHE="$CACHE_ROOT/downloads"

cleanup_all() {{
    for sub in var/cache/apt/archives dev/pts dev proc sys run; do
        umount -lf "$BR/mnt/target/$sub" 2>/dev/null || true
    done
    umount -lf "$BR/mnt/target" 2>/dev/null || true
    umount -lf "$BR/cache" 2>/dev/null || true
    umount_buildroot
}}
trap cleanup_all EXIT
cleanup_all

mkdir -p "$CACHE_ROOT" "$APT_CACHE/partial" "$DL_CACHE"
if [ -s "$WORK/ubuntu-base-26.04-arm64.tar.gz" ] && [ ! -s "$CACHE_TAR" ]; then
    cp -f "$WORK/ubuntu-base-26.04-arm64.tar.gz" "$CACHE_TAR"
elif [ ! -s "$WORK/ubuntu-base-26.04-arm64.tar.gz" ] && [ -s "$CACHE_TAR" ]; then
    cp -f "$CACHE_TAR" "$WORK/ubuntu-base-26.04-arm64.tar.gz"
fi

ensure_exec_mount "$WORK"
mkdir -p "$BR/work" "$BR/cache" "$BR/mnt/target"
mount_buildroot
mount --bind "$WORK" "$BR/work"
mount -o bind,remount,rw,exec,suid,dev "$BR/work" 2>/dev/null || true
mount --bind "$CACHE_ROOT" "$BR/cache"

# 1. Create sparse ext4 image inside isolated Ubuntu 26.04 buildroot (modern e2fsprogs guaranteed)
chroot "$BR" /bin/bash -c '
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
if [ -n {shlex.quote(chroot_proxy_url)} ]; then
    export http_proxy={shlex.quote(chroot_proxy_url)} https_proxy={shlex.quote(chroot_proxy_url)}
fi
UBASE=/work/ubuntu-base-26.04-arm64.tar.gz
if [ ! -s "$UBASE" ]; then
    TNAME="$(curl -fsSL --max-time 30 {shlex.quote(UBUNTU_BASE_INDEX_URL)} | grep -oE "ubuntu-base-26\\.04(\\.[0-9]+)?-base-arm64\\.tar\\.gz" | head -n 1)"
    curl -fL -C - --retry 3 --max-time 600 -o "/cache/ubuntu-base-26.04-arm64.tar.gz.part" "{UBUNTU_BASE_INDEX_URL}$TNAME"
    mv -f "/cache/ubuntu-base-26.04-arm64.tar.gz.part" "/cache/ubuntu-base-26.04-arm64.tar.gz"
    cp -f "/cache/ubuntu-base-26.04-arm64.tar.gz" "$UBASE"
fi
rm -f /work/{board}-ubuntu2604.ext4
truncate -s {sys_bytes} /work/{board}-ubuntu2604.ext4
case "$(uname -r)" in
    4.*|5.[0-9].*|5.1[0-4].*) MKFS_OPTS="^metadata_csum_seed,^orphan_file" ;;
    *)                        MKFS_OPTS="^metadata_csum_seed" ;;
esac
mkfs.ext4 -F -b 4096 -O "$MKFS_OPTS" -L "{board}-rootfs" /work/{board}-ubuntu2604.ext4 >/dev/null
'

# 2. Loop-mount target ext4 image onto $BR/mnt/target (visible inside $BR as /mnt/target)
mount -o loop,rw,exec,suid,dev "$IMG" "$BR/mnt/target"

# Extract ubuntu-base via GNU tar inside $BR, then bind-mount persistent APT .deb cache onto $BR/mnt/target/var/cache/apt/archives
chroot "$BR" tar --numeric-owner -xzpf /work/ubuntu-base-26.04-arm64.tar.gz -C /mnt/target
mkdir -p "$BR/mnt/target/var/cache/apt/archives" "$BR/mnt/target/etc/apt/apt.conf.d"
mount --bind "$APT_CACHE" "$BR/mnt/target/var/cache/apt/archives"
cat > "$BR/mnt/target/etc/apt/apt.conf.d/99devkit-keep-cache" << 'KEOF'
Binary::apt::APT::Keep-Downloaded-Packages "true";
APT::Keep-Downloaded-Packages "true";
APT::Sandbox::User "root";
APT::Sandbox::Seccomp "false";
KEOF
if [ -n {shlex.quote(chroot_proxy_url)} ]; then
    printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\n' {shlex.quote(chroot_proxy_url)} {shlex.quote(chroot_proxy_url)} >> "$BR/mnt/target/etc/apt/apt.conf.d/99devkit-keep-cache"
fi

# If --skip-kernel was used and /lib/modules was only on the running board, seed it before entering $BR
if [ ! -d "$WORK/kmod/lib/modules" ] && [ -d "/lib/modules/7.3.1-{board}" ]; then
    mkdir -p "$BR/mnt/target/lib/modules"
    cp -a "/lib/modules/7.3.1-{board}" "$BR/mnt/target/lib/modules/"
    rm -f "$BR/mnt/target/lib/modules/7.3.1-{board}/build" "$BR/mnt/target/lib/modules/7.3.1-{board}/source"
fi

# 3. Stage kernel/DTB/overlays, run provision_ubuntu2604_chroot.sh + extra .debs + oem_prepare_rootfs.py inside $BR
chroot "$BR" /bin/bash -c '
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
if [ -n {shlex.quote(chroot_proxy_url)} ]; then
    export http_proxy={shlex.quote(chroot_proxy_url)} https_proxy={shlex.quote(chroot_proxy_url)} HTTP_PROXY={shlex.quote(chroot_proxy_url)} HTTPS_PROXY={shlex.quote(chroot_proxy_url)}
fi
MNT=/mnt/target
RSTAGE=/work/rootfs-devkit
ROOT_UUID="$(blkid -s UUID -o value /work/{board}-ubuntu2604.ext4)"

mkdir -p "$MNT/boot/overlays" "$MNT/lib/modules"

if [ -d /work/kmod/lib/modules ]; then
    cp -a /work/kmod/lib/modules/. "$MNT/lib/modules/"
    rm -f "$MNT"/lib/modules/*/build "$MNT"/lib/modules/*/source
fi

if [ -d /work/kstage ]; then
    if [ "{board}" = "fv04" ]; then
        cp -f "/work/kstage/Image-{built_krel}" "$MNT/boot/vmlinuz-7.3.1-fv04"
        cp -f /work/kstage/qcs8550-fv04.dtb "$MNT/boot/qcs8550-fv04.dtb"
    else
        cp -f "/work/kstage/Image-{built_krel}" "$MNT/boot/Image-7.3.1-fv01"
        [ -f /work/kstage/qcs6490-fv01.dtb ] && cp -f /work/kstage/qcs6490-fv01.dtb "$MNT/boot/"
        [ -f /work/kstage/qcs6490-fv01-el2.dtb ] && cp -f /work/kstage/qcs6490-fv01-el2.dtb "$MNT/boot/"
    fi
    for o in /work/kstage/overlays/*.dtbo; do
        [ -f "$o" ] && cp -f "$o" "$MNT/boot/overlays/"
    done
elif [ -d "$RSTAGE/prebuilt-kernel" ]; then
    if [ "{board}" = "fv04" ]; then
        cp -f "$RSTAGE"/prebuilt-kernel/Image* "$MNT/boot/vmlinuz-7.3.1-fv04"
        cp -f "$RSTAGE/prebuilt-kernel/qcs8550-fv04.dtb" "$MNT/boot/qcs8550-fv04.dtb"
    else
        cp -f "$RSTAGE"/prebuilt-kernel/Image* "$MNT/boot/Image-7.3.1-fv01"
        for d in "$RSTAGE"/prebuilt-kernel/*.dtb; do [ -f "$d" ] && cp -f "$d" "$MNT/boot/"; done
    fi
    for o in "$RSTAGE"/prebuilt-kernel/overlays/*.dtbo; do
        [ -f "$o" ] && cp -f "$o" "$MNT/boot/overlays/"
    done
fi
if [ -f "$RSTAGE/runtime-fv04.dtb" ] && [ "{board}" = "fv04" ]; then
    cp -f "$RSTAGE/runtime-fv04.dtb" "$MNT/boot/qcs8550-fv04.dtb"
fi

if [ -f "$MNT/etc/apt/sources.list.d/ubuntu.sources" ]; then
    cp -a "$MNT/etc/apt/sources.list.d/ubuntu.sources" "$MNT/etc/apt/sources.list.d/ubuntu.sources.dk_orig"
    FAST_MIRROR="http://ports.ubuntu.com/ubuntu-ports/"
    BEST_SPD=0
    for m in http://ports.ubuntu.com/ubuntu-ports/ http://mirrors.aliyun.com/ubuntu-ports/ http://mirrors.tuna.tsinghua.edu.cn/ubuntu-ports/ http://mirrors.ustc.edu.cn/ubuntu-ports/; do
        spd="$(curl -fsSL -r 0-262143 --connect-timeout 2 --max-time 4 -o /dev/null -w "%{{speed_download}}" "${{m}}ls-lR.gz" 2>/dev/null | cut -d. -f1 || echo 0)"
        case "$spd" in ""|*[!0-9]*) spd=0 ;; esac
        if [ "$spd" -gt "$BEST_SPD" ]; then BEST_SPD="$spd"; FAST_MIRROR="$m"; fi
    done
    echo "[apt] Selected fastest Ubuntu 26.04 mirror for rootfs build: $FAST_MIRROR (${{BEST_SPD}} B/s)"
    sed -i "s|^URIs: .*|URIs: $FAST_MIRROR|" "$MNT/etc/apt/sources.list.d/ubuntu.sources"
fi

KEEP_APT_CACHE=1 \\
TARGET_ROOT="$MNT" \\
ROOT_UUID="$ROOT_UUID" \\
QAIRT_SRC={shlex.quote(chroot_qairt)} \\
DEFAULT_USER={shlex.quote(args.default_user)} \\
DEFAULT_PASS={shlex.quote(args.default_pass)} \\
bash "$RSTAGE/tools/rootfs/provision_ubuntu2604_chroot.sh" --board {shlex.quote(board)}

if [ "{install_chrome_flag}" = "1" ] || ls "$RSTAGE"/debs/*.deb >/dev/null 2>&1; then
    mkdir -p "$MNT/tmp/extra-debs"
    if ls "$RSTAGE"/debs/*.deb >/dev/null 2>&1; then
        cp -f "$RSTAGE"/debs/*.deb "$MNT/tmp/extra-debs/"
    fi
    if [ "{install_chrome_flag}" = "1" ]; then
        CHROME_CACHE=/cache/downloads/google-chrome-stable_current_arm64.deb
        if [ -s "$MNT/tmp/extra-debs/google-chrome-stable_current_arm64.deb" ]; then
            if ! dpkg-deb -I "$CHROME_CACHE" >/dev/null 2>&1; then
                cp -f "$MNT/tmp/extra-debs/google-chrome-stable_current_arm64.deb" "$CHROME_CACHE"
            fi
        else
            if ! dpkg-deb -I "$CHROME_CACHE" >/dev/null 2>&1; then
                curl -fL -C - --retry 3 --max-time 300 -o "$CHROME_CACHE.part" {shlex.quote(GOOGLE_CHROME_ARM64_DEB_URL)}
                mv -f "$CHROME_CACHE.part" "$CHROME_CACHE"
            fi
            cp -f "$CHROME_CACHE" "$MNT/tmp/extra-debs/google-chrome-stable_current_arm64.deb"
        fi
    fi
    cat > "$MNT/usr/sbin/policy-rc.d" << "PEOF"
#!/bin/sh
exit 101
PEOF
    chmod 0755 "$MNT/usr/sbin/policy-rc.d"
    chroot "$MNT" env DEBIAN_FRONTEND=noninteractive apt-get update -qq
    chroot "$MNT" /bin/bash -c "env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends /tmp/extra-debs/*.deb"
    for hp in qcom-va-driver resources ungoogled-chromium ungoogled-chromium-common ungoogled-chromium-sandbox; do
        if chroot "$MNT" dpkg -s "$hp" >/dev/null 2>&1; then
            echo "$hp hold" | chroot "$MNT" dpkg --set-selections
        fi
    done
    rm -f "$MNT/usr/sbin/policy-rc.d"
    rm -rf "$MNT/tmp/extra-debs"
    ln -snf ../run/systemd/resolve/stub-resolv.conf "$MNT/etc/resolv.conf"
fi

if [ -f "$MNT/etc/apt/sources.list.d/ubuntu.sources.dk_orig" ]; then
    mv -f "$MNT/etc/apt/sources.list.d/ubuntu.sources.dk_orig" "$MNT/etc/apt/sources.list.d/ubuntu.sources"
fi
rm -f "$MNT/etc/apt/apt.conf.d/99devkit-keep-cache"
for sub in var/cache/apt/archives dev/pts dev proc sys run; do
    umount -lf "$MNT/$sub" 2>/dev/null || true
done
rm -rf "$MNT/var/cache/apt/archives"/* 2>/dev/null || true
mkdir -p "$MNT/var/cache/apt/archives/partial"
touch "$MNT/var/cache/apt/archives/lock"
chmod 0640 "$MNT/var/cache/apt/archives/lock"
python3 "$RSTAGE/tools/rootfs/oem_prepare_rootfs.py" --root "$MNT" --board {shlex.quote(board)}
'

sync
umount "$BR/mnt/target"

# 4. Run offline e2fsck inside isolated Ubuntu 26.04 buildroot
chroot "$BR" /bin/bash -c '
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
e2fsck -fy /work/{board}-ubuntu2604.ext4 >/dev/null || [ "$?" -le 1 ]
e2fsck -fn /work/{board}-ubuntu2604.ext4 >/dev/null
chmod 0644 /work/{board}-ubuntu2604.ext4
'
printf '%s\\n' {shlex.quote(rootfs_fp)} > {shlex.quote(remote_rootfs_fp_file)}
echo "ROOTFS_READY"
"""
                    transport.run_script(rootfs_outer_script, timeout_s=5400, as_root=True)

                print(f"      Streaming sparse ext4 extents from board -> {rootfs_img} ...", flush=True)
                pull_stats = transport.pull_sparse_file(remote_ext4, rootfs_img, timeout_s=3600)
                print(
                    f"      Pulled {pull_stats['transferred_bytes'] / (1024**3):.2f} GiB across "
                    f"{pull_stats['extents']} extents (SHA-256 {str(pull_stats['extent_sha256'])[:16]}...)",
                    flush=True,
                )
                ckpt["rootfs_fp"] = rootfs_fp
                save_bundle_checkpoint(ckpt_path, ckpt)
        finally:
            if adb_proxy_bridge is not None:
                adb_proxy_bridge.close()

    if need_board and args.clean_board_work:
        print(f"      Cleaning bundle workdir {remote_work} on target board (keeping {buildroot_dir} intact)...", flush=True)
        transport.remote_tmp_dir = "/tmp"
        transport.run_script(f"rm -rf {shlex.quote(remote_work)}", timeout_s=60, as_root=True)

    # ------------------------------------------------------------------
    # Stage 5: Stage Golden Artifacts into release/<board>/
    # ------------------------------------------------------------------
    print(f"[5/6] Updating release/{board}/ and SHA256SUMS.txt...", flush=True)
    stage_args = ["--board", board]
    if staged_kernel_files:
        stage_args.extend(["--kernel", *(str(p) for p in staged_kernel_files)])
    if staged_overlay_files:
        stage_args.extend(["--overlay", *(str(p) for p in staged_overlay_files)])
    if staged_bootloader_files:
        stage_args.extend(["--bootloader", *(str(p) for p in staged_bootloader_files)])
    if staged_package_files:
        stage_args.extend(["--package", *(str(p) for p in staged_package_files)])
    run_host_py("tools/release/stage_board_release.py", stage_args, timeout_s=180)

    # ------------------------------------------------------------------
    # Stage 6: Assemble & Verify 6-LUN 9008 Flash Package
    # ------------------------------------------------------------------
    print(f"[6/6] Assembling and offline-verifying 9008 package -> {out_dir} ...", flush=True)
    asm_args = [
        "--board",
        board,
        "--rootfs-img",
        str(rootfs_img),
        "--firmware-source",
        *(str(p) for p in fw_sources),
        "--out-dir",
        str(out_dir),
    ]
    if args.programmer:
        asm_args.extend(["--programmer", str(args.programmer.resolve())])
    if host_proxy:
        asm_args.extend(["--proxy", host_proxy])
    asm_out = run_host_py("tools/release/assemble_9008_package.py", asm_args, timeout_s=900)

    if args.clean_temp_rootfs and not args.skip_rootfs and rootfs_img.is_file():
        rootfs_img.unlink(missing_ok=True)
    for tmp_sub in ("kstage", "ustage", "debstage"):
        shutil.rmtree(scratch_img_dir / tmp_sub, ignore_errors=True)

    print(asm_out, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

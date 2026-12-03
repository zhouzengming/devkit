#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""One-command workspace & isolated target-board buildroot setup for DevKit (FV01 & FV04).

Uses only the Python standard library so it can be executed directly with a fresh
system Python (`python tools/setup_env.py`) before `.venv` exists.

Capabilities:
  1. Host toolchain check (`python`, `git`, `adb`, `fastboot`, Qualcomm QPST `QSaharaServer`/`fh_loader`).
  2. Top-level Git line-ending hygiene (`core.autocrlf=false`).
  3. Isolated host `.venv` creation and `requirements.txt` installation (`--skip-venv` to bypass).
  4. Sub-repository checkout (`kernel/linux` and `uefi/u-boot/src`) driven by `boards/<board>.yaml`,
     automatically enabling Windows NTFS per-directory case-sensitivity (`fsutil.exe`) and setting
     `core.autocrlf=false` + `core.symlinks=false` on Windows (`--check-only` for read-only audit).
  5. Isolated target-board `aarch64` Ubuntu 26.04 buildroot setup (`--prepare-board`, default path
     `/var/tmp/devkit-buildroot`) over USB ADB or SSH: bootstraps a standalone Ubuntu 26.04 chroot
     and installs all kernel/U-Boot/rootfs build packages strictly inside that sandbox without
     touching or modifying the board's host OS packages, `apt`/`dpkg` state, or libraries.
     The sandbox is kept cached on `/var/tmp/devkit-buildroot` for reuse across builds (only
     transient `/proc`, `/sys`, `/dev`, `/run` mounts are unmounted after each command).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import urllib.request
import venv

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

DEFAULT_QPST_DIRS = (
    r"C:\Program Files (x86)\Qualcomm\QPST\bin",
    r"C:\Program Files\Qualcomm\QPST\bin",
)

DEFAULT_BOARD_BUILDROOT = "/var/tmp/devkit-buildroot"
UBUNTU_BASE_INDEX_URL = "https://cdimage.ubuntu.com/ubuntu-base/releases/26.04/release/"

BOARD_BUILD_APT_PACKAGES = (
    "build-essential",
    "pkg-config",
    "bc",
    "bison",
    "flex",
    "libssl-dev",
    "libelf-dev",
    "libgnutls28-dev",
    "uuid-dev",
    "dwarves",
    "swig",
    "device-tree-compiler",
    "kmod",
    "xxd",
    "file",
    "gawk",
    "python3",
    "python3-dev",
    "python3-setuptools",
    "python3-pyelftools",
    "python3-cryptography",
    "python3-yaml",
    "u-boot-tools",
    "cpio",
    "bzip2",
    "lz4",
    "xz-utils",
    "zstd",
    "rsync",
    "git",
    "mount",
    "parted",
    "gdisk",
    "e2fsprogs",
    "dosfstools",
    "curl",
    "ca-certificates",
)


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
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                parsed: Any = val[1:-1]
            elif val.lower() in ("true", "false"):
                parsed = val.lower() == "true"
            else:
                try:
                    parsed = int(val, 0)
                except ValueError:
                    parsed = val
            parent[key] = parsed
    return root


def run_cmd(
    cmd: list[str],
    *,
    timeout: float = 60.0,
    cwd: Path | None = None,
    check: bool = True,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        out = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n{out}")
    return proc


def find_qpst_tool(binary_name: str, qpst_dir: Path | None = None) -> str | None:
    candidates: list[Path] = []
    if qpst_dir:
        candidates.append(qpst_dir)
    env_dir = os.environ.get("QPST_BIN", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    hit = shutil.which(binary_name)
    if hit:
        return hit
    if os.name == "nt":
        for d in DEFAULT_QPST_DIRS:
            candidates.append(Path(d))
    for d in candidates:
        p = d / binary_name
        if p.is_file():
            return str(p)
    return None


def check_ntfs_case_sensitive(path: Path) -> bool | None:
    if os.name != "nt" or not path.is_dir():
        return None
    proc = run_cmd(["fsutil.exe", "file", "queryCaseSensitiveInfo", str(path)], timeout=10.0, check=False)
    text = (proc.stdout + proc.stderr).decode("utf-8", errors="ignore").lower()
    if "enabled" in text or "已启用" in text:
        return True
    if "disabled" in text or "已禁用" in text:
        return False
    return None


def enable_ntfs_case_sensitive(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if any(path.iterdir()):
        cs = check_ntfs_case_sensitive(path)
        if cs is True:
            return
        raise RuntimeError(
            f"Directory {path} is non-empty and NTFS case-sensitivity is not enabled; "
            "empty it first so `fsutil.exe file setCaseSensitiveInfo <dir> enable` can succeed."
        )
    run_cmd(["fsutil.exe", "file", "setCaseSensitiveInfo", str(path), "enable"], timeout=15.0, check=True)


def venv_python_path(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_venv(venv_dir: Path, req_file: Path, check_only: bool) -> dict[str, Any]:
    vpy = venv_python_path(venv_dir)
    if check_only:
        return {
            "venv_dir": str(venv_dir.relative_to(REPO_ROOT)),
            "exists": vpy.is_file(),
            "python": str(vpy) if vpy.is_file() else None,
        }

    if not vpy.is_file():
        print(f"[venv] Creating virtual environment at {venv_dir} ...", flush=True)
        builder = venv.EnvBuilder(with_pip=True)
        builder.create(str(venv_dir))

    print(f"[venv] Syncing dependencies from {req_file.name} ...", flush=True)
    run_cmd(
        [str(vpy), "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", str(req_file)],
        cwd=REPO_ROOT,
        timeout=240.0,
        check=True,
    )
    return {
        "venv_dir": str(venv_dir.relative_to(REPO_ROOT)),
        "exists": True,
        "python": str(vpy),
    }


def ensure_subrepo(
    *,
    label: str,
    dest: Path,
    repo_url: str,
    branch: str,
    check_only: bool,
    full_clone: bool,
    update_existing: bool,
    git_proxy: str,
) -> dict[str, Any]:
    rel = dest.relative_to(REPO_ROOT).as_posix()
    git_dir = dest / ".git"
    git_prefix = ["git"]
    if git_proxy:
        git_prefix.extend(["-c", f"http.proxy={git_proxy}"])

    if check_only:
        exists = git_dir.exists()
        head = None
        cur_branch = None
        autocrlf = None
        if exists:
            r_head = run_cmd(["git", "-C", str(dest), "rev-parse", "--short", "HEAD"], timeout=10.0, check=False)
            head = r_head.stdout.decode("utf-8", errors="ignore").strip() or None
            r_br = run_cmd(["git", "-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"], timeout=10.0, check=False)
            cur_branch = r_br.stdout.decode("utf-8", errors="ignore").strip() or None
            r_crlf = run_cmd(["git", "-C", str(dest), "config", "--get", "core.autocrlf"], timeout=10.0, check=False)
            autocrlf = r_crlf.stdout.decode("utf-8", errors="ignore").strip() or None
        return {
            "name": label,
            "path": rel,
            "exists": exists,
            "expected_repo": repo_url,
            "expected_branch": branch,
            "current_branch": cur_branch,
            "head": head,
            "core_autocrlf": autocrlf,
            "ntfs_case_sensitive": check_ntfs_case_sensitive(dest),
        }

    if not git_dir.exists():
        print(f"[repo] Cloning {label} ({repo_url} @ {branch}) -> {rel} ...", flush=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.mkdir(parents=True, exist_ok=True)

        if os.name == "nt":
            enable_ntfs_case_sensitive(dest)

        clone_cmd = [*git_prefix, "-c", "core.autocrlf=false"]
        if os.name == "nt":
            clone_cmd.extend(["-c", "core.symlinks=false"])
        clone_cmd.extend(["clone", "-b", branch])
        if not full_clone:
            clone_cmd.extend(["--depth", "1"])
        clone_cmd.extend([repo_url, str(dest)])
        run_cmd(clone_cmd, cwd=REPO_ROOT, timeout=900.0, check=True)
    else:
        run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
        if os.name == "nt":
            run_cmd(["git", "-C", str(dest), "config", "core.symlinks", "false"], timeout=10.0, check=True)
        if update_existing:
            print(f"[repo] Fetching latest updates for {rel} ...", flush=True)
            run_cmd([*git_prefix, "-C", str(dest), "fetch", "--prune", "origin", branch], timeout=300.0, check=True)

    r_head = run_cmd(["git", "-C", str(dest), "rev-parse", "--short", "HEAD"], timeout=10.0, check=True)
    r_br = run_cmd(["git", "-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"], timeout=10.0, check=True)
    return {
        "name": label,
        "path": rel,
        "exists": True,
        "expected_repo": repo_url,
        "expected_branch": branch,
        "current_branch": r_br.stdout.decode("utf-8", errors="ignore").strip(),
        "head": r_head.stdout.decode("utf-8", errors="ignore").strip(),
        "core_autocrlf": "false",
        "ntfs_case_sensitive": check_ntfs_case_sensitive(dest),
    }


def resolve_adb_serial(explicit_serial: str) -> str:
    proc = run_cmd(["adb", "devices"], timeout=10.0, check=True)
    serials: list[str] = []
    for ln in proc.stdout.decode("utf-8", errors="ignore").splitlines():
        parts = ln.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    if explicit_serial:
        if explicit_serial not in serials:
            raise RuntimeError(f"ADB device {explicit_serial!r} is not online (connected: {serials})")
        return explicit_serial
    if not serials:
        raise RuntimeError("No online ADB device detected for --prepare-board (or pass --host <ip> for SSH).")
    if len(serials) > 1:
        raise RuntimeError(f"Multiple ADB devices attached ({serials}); pass --adb-serial <serial> explicitly.")
    return serials[0]


def run_board_root_script(
    *,
    script: str,
    timeout_s: int,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    sudo_pass: str,
) -> tuple[str, str]:
    """Execute a bash script as root on the target board via ADB or SSH with explicit timeouts."""
    qpass = shlex.quote(sudo_pass)
    if host:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if ssh_key:
            cmd.extend(["-i", ssh_key])
        target = f"{user}@{host}" if user else host
        remote_cmd = (
            f"timeout {timeout_s}s sh -c "
            + shlex.quote(
                "if [ \"$(id -u)\" = \"0\" ]; then exec bash -s; "
                f"else (sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); "
                "exec sudo -n bash -s; fi"
            )
        )
        cmd.extend([target, remote_cmd])
        proc = run_cmd(cmd, timeout=float(timeout_s + 30), check=True, input_bytes=script.encode("utf-8"))
        return f"ssh:{target}", proc.stdout.decode("utf-8", errors="replace")

    serial = resolve_adb_serial(adb_serial)
    remote_sh = f"/tmp/.dk_setup_{os.getpid()}.sh"
    with tempfile.TemporaryDirectory(prefix="dk-setup-") as tdir:
        lsh = Path(tdir) / "setup.sh"
        lsh.write_bytes(script.encode("utf-8"))
        r_push = run_cmd(["adb", "-s", serial, "push", str(lsh), remote_sh], timeout=30.0, check=False)
        if r_push.returncode != 0:
            b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
            run_cmd(
                ["adb", "-s", serial, "shell", f"printf %s {b64} | base64 -d > {remote_sh}"],
                timeout=30.0,
                check=True,
            )

    exec_line = (
        f"timeout {timeout_s}s sh -c "
        + shlex.quote(
            "if [ \"$(id -u)\" = \"0\" ]; then bash " + remote_sh + "; rc=$?; "
            f"else (sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); "
            f"sudo -n bash {remote_sh}; rc=$?; fi; rm -f {remote_sh}; exit $rc"
        )
    )
    proc = run_cmd(["adb", "-s", serial, "shell", exec_line], timeout=float(timeout_s + 30), check=True)
    return f"adb:{serial}", proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")


def push_file_to_board(
    *,
    local_path: Path,
    remote_path: str,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    timeout_s: int = 600,
) -> None:
    if host:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if ssh_key:
            cmd.extend(["-i", ssh_key])
        target = f"{user}@{host}" if user else host
        parent = str(Path(remote_path).parent.as_posix())
        remote_cmd = f"timeout {timeout_s}s sh -c {shlex.quote(f'mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(remote_path)}')}"
        with local_path.open("rb") as fh:
            proc = subprocess.run(
                [*cmd, target, remote_cmd],
                stdin=fh,
                capture_output=True,
                timeout=timeout_s + 30,
                check=False,
            )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed uploading {local_path} -> {remote_path}: {proc.stderr.decode('utf-8', errors='replace')}")
        return

    serial = resolve_adb_serial(adb_serial)
    parent = str(Path(remote_path).parent.as_posix())
    run_cmd(["adb", "-s", serial, "shell", f"mkdir -p {shlex.quote(parent)}"], timeout=20.0, check=True)
    run_cmd(["adb", "-s", serial, "push", str(local_path), remote_path], timeout=float(timeout_s), check=True)


def fetch_ubuntu_base_on_host(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(UBUNTU_BASE_INDEX_URL, headers={"User-Agent": "DevKit/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    m = re.search(r"ubuntu-base-26\.04(?:\.[0-9]+)?-base-arm64\.tar\.gz", html)
    if not m:
        raise RuntimeError(f"Could not find Ubuntu 26.04 arm64 tarball in {UBUNTU_BASE_INDEX_URL}")
    tar_name = m.group(0)
    dst = cache_dir / tar_name
    if dst.is_file() and dst.stat().st_size > 10 * 1024 * 1024:
        return dst
    url = f"{UBUNTU_BASE_INDEX_URL}{tar_name}"
    print(f"[host] Downloading {url} -> {dst} ...", flush=True)
    req_tar = urllib.request.Request(url, headers={"User-Agent": "DevKit/1.0"})
    tmp_dst = dst.with_suffix(".part")
    with urllib.request.urlopen(req_tar, timeout=300) as resp, tmp_dst.open("wb") as out:
        shutil.copyfileobj(resp, out)
    tmp_dst.replace(dst)
    return dst


def buildroot_shell_functions(buildroot_dir: str) -> str:
    """Reusable shell helpers to mount/unmount the isolated Ubuntu 26.04 chroot cleanly without deleting it."""
    qbr = shlex.quote(buildroot_dir)
    return f"""
BR={qbr}
umount_buildroot() {{
    for sub in mnt/target work dev/pts dev proc sys run; do
        if [ -e "$BR/$sub" ]; then
            umount -lf "$BR/$sub" 2>/dev/null || true
        fi
    done
    if mountpoint -q "$BR" 2>/dev/null; then
        umount -lf "$BR" 2>/dev/null || true
    fi
}}
mount_buildroot() {{
    mkdir -p "$BR/proc" "$BR/sys" "$BR/dev/pts" "$BR/run" "$BR/tmp" "$BR/var/tmp"
    chmod 1777 "$BR/tmp" "$BR/var/tmp"
    if ! mountpoint -q "$BR" 2>/dev/null; then
        mount --bind "$BR" "$BR"
    fi
    mount -o remount,rw,exec,suid,dev "$BR" 2>/dev/null || true
    mountpoint -q "$BR/proc"    || mount -t proc proc "$BR/proc"
    mountpoint -q "$BR/sys"     || mount -t sysfs sys "$BR/sys"
    mountpoint -q "$BR/dev"     || mount --bind /dev "$BR/dev"
    mountpoint -q "$BR/dev/pts" || mount --bind /dev/pts "$BR/dev/pts"
    mountpoint -q "$BR/run"     || mount -t tmpfs -o mode=0755 tmpfs "$BR/run"
    rm -f "$BR/etc/resolv.conf"
    {{
        if [ -f /run/systemd/resolve/resolv.conf ]; then
            grep -E '^nameserver[[:space:]]+' /run/systemd/resolve/resolv.conf | grep -v '127\\.0\\.0\\.' || true
        fi
        if [ -f /etc/resolv.conf ]; then
            grep -E '^nameserver[[:space:]]+' /etc/resolv.conf | grep -v '127\\.0\\.0\\.' || true
        fi
        echo "nameserver 223.5.5.5"
        echo "nameserver 114.114.114.114"
    }} | awk '!seen[$0]++' > "$BR/etc/resolv.conf"
    mkdir -p "$BR/usr/sbin"
    cat > "$BR/usr/sbin/policy-rc.d" << 'PEOF'
#!/bin/sh
exit 101
PEOF
    chmod 0755 "$BR/usr/sbin/policy-rc.d"
}}
"""


def prepare_target_board(
    *,
    buildroot_dir: str,
    ubuntu_base_tar: Path | None,
    clean_buildroot: bool,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    sudo_pass: str,
    check_only: bool,
) -> dict[str, Any]:
    pkg_str = " ".join(BOARD_BUILD_APT_PACKAGES)
    helpers = buildroot_shell_functions(buildroot_dir)
    remote_tar_cache = f"{buildroot_dir}-cache/ubuntu-base-26.04-arm64.tar.gz"

    if clean_buildroot and not check_only:
        clean_script = f"set -eu\n{helpers}\numount_buildroot\nrm -rf {shlex.quote(buildroot_dir)}\necho CLEANED_OK\n"
        transport, _ = run_board_root_script(
            script=clean_script,
            timeout_s=120,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
            sudo_pass=sudo_pass,
        )
        return {
            "transport": transport,
            "mode": "cleaned",
            "buildroot_dir": buildroot_dir,
            "isolated_from_host_os": True,
        }

    if check_only:
        check_script = f"""
set -eu
{helpers}
uname -m
uname -r
if [ ! -f "$BR/etc/os-release" ]; then
    echo "BUILDROOT_STATE=not_initialized"
    exit 0
fi
trap umount_buildroot EXIT
mount_buildroot
chroot "$BR" /bin/bash -c '
set -eu
. /etc/os-release
echo "BUILDROOT_OS=$PRETTY_NAME"
missing=""
for p in {pkg_str}; do
    dpkg -s "$p" >/dev/null 2>&1 || missing="$missing $p"
done
echo "MISSING_PKGS:$missing"
if command -v gcc >/dev/null 2>&1; then
    gcc --version | head -n 1
fi
'
"""
        transport, out = run_board_root_script(
            script=check_script,
            timeout_s=60,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
            sudo_pass=sudo_pass,
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return {
            "transport": transport,
            "mode": "check",
            "buildroot_dir": buildroot_dir,
            "isolated_from_host_os": True,
            "persistent_cache": True,
            "details": lines,
        }

    print(
        f"[board] Preparing persistent isolated Ubuntu 26.04 buildroot at {buildroot_dir} (host OS untouched)...",
        flush=True,
    )
    if ubuntu_base_tar:
        push_file_to_board(
            local_path=ubuntu_base_tar.resolve(),
            remote_path=remote_tar_cache,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
        )
    else:
        # Check if board already has ubuntu-base cached or can download it directly; otherwise fallback to host download
        probe_dl_script = f"""
set -eu
CACHE_TAR={shlex.quote(remote_tar_cache)}
BR={shlex.quote(buildroot_dir)}
if [ -f "$BR/etc/os-release" ] || [ -s "$CACHE_TAR" ]; then
    echo "TAR_READY"
    exit 0
fi
mkdir -p "$(dirname "$CACHE_TAR")"
if command -v curl >/dev/null 2>&1; then
    TNAME="$(curl -fsSL --max-time 25 {shlex.quote(UBUNTU_BASE_INDEX_URL)} | grep -oE 'ubuntu-base-26\\.04(\\.[0-9]+)?-base-arm64\\.tar\\.gz' | head -n 1 || true)"
    if [ -n "$TNAME" ] && curl -fL --retry 2 --max-time 300 -o "$CACHE_TAR" "{UBUNTU_BASE_INDEX_URL}$TNAME"; then
        echo "TAR_READY"
        exit 0
    fi
elif command -v wget >/dev/null 2>&1; then
    TNAME="$(wget -qO- --timeout=25 {shlex.quote(UBUNTU_BASE_INDEX_URL)} | grep -oE 'ubuntu-base-26\\.04(\\.[0-9]+)?-base-arm64\\.tar\\.gz' | head -n 1 || true)"
    if [ -n "$TNAME" ] && wget -q --timeout=300 -O "$CACHE_TAR" "{UBUNTU_BASE_INDEX_URL}$TNAME"; then
        echo "TAR_READY"
        exit 0
    fi
fi
rm -f "$CACHE_TAR"
echo "NEED_HOST_UPLOAD"
"""
        _, dl_out = run_board_root_script(
            script=probe_dl_script,
            timeout_s=360,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
            sudo_pass=sudo_pass,
        )
        if "NEED_HOST_UPLOAD" in dl_out:
            local_tar = fetch_ubuntu_base_on_host(REPO_ROOT / "scratch" / "shared")
            push_file_to_board(
                local_path=local_tar,
                remote_path=remote_tar_cache,
                host=host,
                user=user,
                ssh_key=ssh_key,
                adb_serial=adb_serial,
            )

    install_script = f"""
set -eu
{helpers}
CACHE_TAR={shlex.quote(remote_tar_cache)}
ARCH="$(uname -m)"
if [ "$ARCH" != "aarch64" ]; then
    echo "ERROR: Expected aarch64 target board, got $ARCH" >&2
    exit 1
fi

trap umount_buildroot EXIT
umount_buildroot

if [ ! -f "$BR/etc/os-release" ]; then
    mkdir -p "$BR"
    tar -xzpf "$CACHE_TAR" -C "$BR"
fi

mount_buildroot
chroot "$BR" /bin/bash -c '
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export DEBIAN_FRONTEND=noninteractive
missing=""
for p in {pkg_str}; do
    dpkg -s "$p" >/dev/null 2>&1 || missing="$missing $p"
done
if [ -n "$missing" ]; then
    dpkg --configure -a
    apt-get update -qq
    apt-get install -y --no-install-recommends {pkg_str}
    apt-get clean
fi
. /etc/os-release
echo "BUILDROOT_OS=$PRETTY_NAME"
gcc --version | head -n 1
'
"""
    transport, out = run_board_root_script(
        script=install_script,
        timeout_s=900,
        host=host,
        user=user,
        ssh_key=ssh_key,
        adb_serial=adb_serial,
        sudo_pass=sudo_pass,
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return {
        "transport": transport,
        "mode": "install",
        "buildroot_dir": buildroot_dir,
        "isolated_from_host_os": True,
        "persistent_cache": True,
        "tail_output": lines[-5:],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--board", choices=("all", "fv01", "fv04"), default="all", help="Board config(s) to read (default: all)")
    ap.add_argument("--check-only", action="store_true", help="Audit host tools, .venv, sub-repos, and board buildroot without modifying files")
    ap.add_argument("--skip-venv", action="store_true", help="Skip creating/updating .venv")
    ap.add_argument("--skip-kernel-repo", action="store_true", help="Skip cloning/checking kernel/linux")
    ap.add_argument("--skip-uboot-repo", action="store_true", help="Skip cloning/checking uefi/u-boot/src")
    ap.add_argument("--full-clone", action="store_true", help="Clone full Git history instead of shallow --depth 1")
    ap.add_argument("--update-repos", action="store_true", help="Run `git fetch --prune` on already-cloned sub-repos")
    ap.add_argument("--git-proxy", default="", help="Optional Git proxy URL (e.g. socks5h://127.0.0.1:10808)")
    ap.add_argument("--qpst-dir", type=Path, help="Optional directory containing QSaharaServer and fh_loader")
    ap.add_argument(
        "--prepare-board",
        action="store_true",
        help="Check or bootstrap the persistent isolated ARM64 Ubuntu 26.04 buildroot on the connected board",
    )
    ap.add_argument(
        "--buildroot-dir",
        default=DEFAULT_BOARD_BUILDROOT,
        help=f"Isolated chroot directory on target board (default: {DEFAULT_BOARD_BUILDROOT}; kept cached across runs)",
    )
    ap.add_argument("--ubuntu-base-tar", type=Path, help="Optional local ubuntu-base-26.04-*-arm64.tar.gz for offline board bootstrap")
    ap.add_argument("--clean-board-buildroot", action="store_true", help="Explicitly unmount and remove --buildroot-dir on target board")
    ap.add_argument("--host", default="", help="Target board SSH IP/hostname for --prepare-board (uses ADB if omitted)")
    ap.add_argument("--user", default="ubuntu", help="SSH username for --prepare-board (default: ubuntu)")
    ap.add_argument("--ssh-key", default="", help="Optional SSH private key path for --prepare-board")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB serial for --prepare-board when multiple boards are attached")
    ap.add_argument("--sudo-pass", default="password", help="Board sudo password when ADB/SSH user is non-root (default: password)")
    args = ap.parse_args()

    if sys.version_info < (3, 10):
        raise SystemExit(f"ERROR: Python 3.10+ required (found {sys.version.split()[0]})")

    boards = ("fv01", "fv04") if args.board == "all" else (args.board,)
    board_cfgs = {b: parse_simple_yaml(REPO_ROOT / "boards" / f"{b}.yaml") for b in boards}

    sahara_name = "QSaharaServer.exe" if os.name == "nt" else "QSaharaServer"
    fh_name = "fh_loader.exe" if os.name == "nt" else "fh_loader"
    host_tools = {
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "git": shutil.which("git"),
        "adb": shutil.which("adb"),
        "fastboot": shutil.which("fastboot"),
        "qsaharaserver": find_qpst_tool(sahara_name, args.qpst_dir),
        "fh_loader": find_qpst_tool(fh_name, args.qpst_dir),
    }

    if not host_tools["git"]:
        raise SystemExit("ERROR: `git` is not installed or not in PATH.")

    if not args.check_only and (REPO_ROOT / ".git").exists():
        run_cmd(["git", "-C", str(REPO_ROOT), "config", "core.autocrlf", "false"], timeout=10.0, check=True)

    venv_status: dict[str, Any] | None = None
    if not args.skip_venv:
        venv_status = ensure_venv(REPO_ROOT / ".venv", REPO_ROOT / "requirements.txt", check_only=args.check_only)

    sample_cfg = next(iter(board_cfgs.values()))
    subrepos: list[dict[str, Any]] = []
    if not args.skip_kernel_repo:
        kcfg = sample_cfg["kernel"]
        subrepos.append(
            ensure_subrepo(
                label="linux-kernel",
                dest=REPO_ROOT / "kernel" / "linux",
                repo_url=str(kcfg["repo"]),
                branch=str(kcfg["branch"]),
                check_only=args.check_only,
                full_clone=args.full_clone,
                update_existing=args.update_repos,
                git_proxy=args.git_proxy,
            )
        )
    if not args.skip_uboot_repo:
        ucfg = sample_cfg["bootloader"]
        subrepos.append(
            ensure_subrepo(
                label="u-boot",
                dest=REPO_ROOT / "uefi" / "u-boot" / "src",
                repo_url=str(ucfg["repo"]),
                branch=str(ucfg["branch"]),
                check_only=args.check_only,
                full_clone=args.full_clone,
                update_existing=args.update_repos,
                git_proxy=args.git_proxy,
            )
        )

    board_prep: dict[str, Any] | None = None
    if args.prepare_board or args.clean_board_buildroot:
        board_prep = prepare_target_board(
            buildroot_dir=args.buildroot_dir,
            ubuntu_base_tar=args.ubuntu_base_tar,
            clean_buildroot=args.clean_board_buildroot,
            host=args.host,
            user=args.user,
            ssh_key=args.ssh_key,
            adb_serial=args.adb_serial,
            sudo_pass=args.sudo_pass,
            check_only=args.check_only,
        )

    warnings: list[str] = []
    for tname in ("adb", "fastboot"):
        if not host_tools[tname]:
            warnings.append(f"`{tname}` not found in PATH (needed for USB debugging / `fastboot boot`).")
    if os.name == "nt" and (not host_tools["qsaharaserver"] or not host_tools["fh_loader"]):
        warnings.append("Qualcomm QPST (`QSaharaServer.exe` / `fh_loader.exe`) not found (needed for 9008 flashing).")

    report = {
        "mode": "check-only" if args.check_only else "setup",
        "boards": list(boards),
        "host_tools": host_tools,
        "venv": venv_status,
        "subrepositories": subrepos,
        "board_build_env": board_prep,
        "warnings": warnings,
    }
    print(json.dumps(report, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

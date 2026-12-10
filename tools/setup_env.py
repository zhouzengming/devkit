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
     from a prebuilt release archive (`release/shared/devkit-buildroot-ubuntu26.04-arm64.tar.gz`,
     `--buildroot-archive <path-or-url>`, or GitHub Releases) with automatic fallback to official
     `ubuntu-base` + `apt-get`, leaving the board's host OS packages, `apt`/`dpkg` state, and
     libraries untouched. The sandbox is kept cached on `/var/tmp/devkit-buildroot` across builds.
  6. Export & sanitize `/var/tmp/devkit-buildroot` into a GitHub-Release-ready `.tar.gz` archive
     plus `.manifest.json` and `SHA256SUMS.txt` (`--export-buildroot`, saved by default under
     `release/shared/devkit-buildroot-ubuntu26.04-arm64.tar.gz`).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import venv

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

DEFAULT_QPST_DIRS = (
    r"C:\Program Files (x86)\Qualcomm\QPST\bin",
    r"C:\Program Files\Qualcomm\QPST\bin",
)

DEFAULT_BOARD_BUILDROOT = "/var/tmp/devkit-buildroot"
MIN_BUILDROOT_FREE_KB = 16 * 1024 * 1024  # 16 GiB persistent space for buildroot + kernel/rootfs build
UBUNTU_BASE_INDEX_URL = "https://cdimage.ubuntu.com/ubuntu-base/releases/26.04/release/"
UBUNTU_BASE_MIRROR_URLS = (
    "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-cdimage/ubuntu-base/releases/26.04/release/",
    "https://mirrors.ustc.edu.cn/ubuntu-cdimage/ubuntu-base/releases/26.04/release/",
    UBUNTU_BASE_INDEX_URL,
)
FASTRPC_PUBLIC_REPO = "https://github.com/qualcomm/fastrpc.git"
FASTRPC_PUBLIC_COMMIT = "a56e9d4"
QCOM_VA_DRIVER_REPO = "https://github.com/radxa-pkg/qcom-va-driver.git"
BUILDROOT_ARCHIVE_NAME = "devkit-buildroot-ubuntu26.04-arm64.tar.gz"
DEFAULT_BUILDROOT_EXPORT_PATH = REPO_ROOT / "release" / "shared" / BUILDROOT_ARCHIVE_NAME
DEFAULT_BUILDROOT_RELEASE_URL = (
    f"https://github.com/zhouzengming/devkit/releases/latest/download/{BUILDROOT_ARCHIVE_NAME}"
)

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
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        input=input_bytes,
        env=env,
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


_PROXY_SCHEME_CACHE: dict[tuple[str, int], str] = {}


def _proxy_supports_http(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5) as s:
            s.settimeout(0.4)
            s.sendall(b"HEAD / HTTP/1.0\r\n\r\n")
            resp = s.recv(8)
            return resp.startswith(b"HTTP/")
    except OSError:
        return False


def _detect_proxy_scheme(host: str, port: int) -> str:
    """Auto-detect SOCKS5 (`socks5h`) vs HTTP when user passes a bare `<port>` or `<host>:<port>`."""
    key = (host, port)
    if key in _PROXY_SCHEME_CACHE:
        return _PROXY_SCHEME_CACHE[key]
    scheme = "http"
    try:
        with socket.create_connection((host, port), timeout=0.5) as s:
            s.settimeout(0.4)
            s.sendall(b"\x05\x01\x00")
            resp = s.recv(2)
            if len(resp) >= 1 and resp[0] == 0x05:
                _PROXY_SCHEME_CACHE[key] = "socks5h"
                return "socks5h"
    except OSError:
        pass
    if _proxy_supports_http(host, port):
        scheme = "http"
    _PROXY_SCHEME_CACHE[key] = scheme
    return scheme


def normalize_proxy_url(raw: str) -> str:
    """Normalize `<port>`, `<host>:<port>`, `<scheme>://<host>:<port>`, or `'none'` into a canonical proxy setting."""
    val = raw.strip()
    if not val:
        return ""
    if val.lower() in ("none", "direct", "off"):
        return "direct"
    if val.isdigit():
        port_num = int(val)
        if not (1 <= port_num <= 65535):
            raise ValueError(f"Proxy port {val!r} out of range 1..65535")
        detected = _detect_proxy_scheme("127.0.0.1", port_num)
        return f"{detected}://127.0.0.1:{port_num}"
    if "://" not in val:
        parts_tmp = urllib.parse.urlsplit(f"http://{val}")
        if parts_tmp.hostname and parts_tmp.port and (1 <= parts_tmp.port <= 65535):
            detected = _detect_proxy_scheme(parts_tmp.hostname, parts_tmp.port)
            val = f"{detected}://{val}"
        else:
            val = f"http://{val}"
    parts = urllib.parse.urlsplit(val)
    scheme = parts.scheme.lower()
    if scheme == "socks5":
        scheme = "socks5h"
    if scheme not in ("http", "https", "socks5h", "socks4", "socks4a"):
        raise ValueError(
            f"Unsupported proxy scheme in {raw!r} (expected <port>, <host>:<port>, http://..., https://..., socks5h://..., or 'none')"
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid proxy port in {raw!r}: {exc}") from exc
    if not parts.hostname or port is None or not (1 <= port <= 65535):
        raise ValueError(
            f"Proxy {raw!r} must include port 1..65535 (e.g. 7890, 127.0.0.1:7890, 192.168.1.10:7890, or socks5h://127.0.0.1:10808)"
        )
    return urllib.parse.urlunsplit((scheme, parts.netloc, parts.path, parts.query, parts.fragment))


def verify_proxy_reachable(proxy_url: str, *, timeout: float = 3.0) -> None:
    """Verify TCP reachability of an explicitly configured host proxy right at script startup."""
    if not proxy_url or proxy_url == "direct":
        return
    parts = urllib.parse.urlsplit(proxy_url)
    if not parts.hostname or parts.port is None:
        raise ValueError(f"Invalid normalized proxy URL: {proxy_url!r}")
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=timeout):
            pass
    except OSError as exc:
        raise RuntimeError(
            f"Cannot connect to configured --proxy {proxy_url} ({exc}). "
            f"Check that the proxy service on {parts.hostname}:{parts.port} is running and reachable."
        ) from exc


def open_url_with_proxy(req: urllib.request.Request, *, proxy: str = "", timeout: float = 30.0):
    if proxy == "direct":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    if proxy and proxy.startswith(("http://", "https://")):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_bytes_with_proxy(url: str, *, proxy: str = "", timeout: float = 45.0) -> bytes:
    """Fetch raw bytes over HTTP(S), honoring explicit HTTP(S)/SOCKS5 proxy or `'direct'`."""
    norm = normalize_proxy_url(proxy) if proxy else ""
    if norm.startswith("socks"):
        curl_bin = shutil.which("curl")
        if not curl_bin:
            raise RuntimeError(f"SOCKS proxy {norm!r} requested, but `curl` is not installed in PATH.")
        proc = run_cmd(
            [curl_bin, "-fsSL", "-x", norm, "--max-time", str(max(5, int(timeout))), url],
            timeout=timeout + 10.0,
            check=True,
        )
        return proc.stdout
    req = urllib.request.Request(url, headers={"User-Agent": "DevKit/1.0"})
    with open_url_with_proxy(req, proxy=norm, timeout=timeout) as resp:
        return resp.read()


def venv_python_path(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_venv(venv_dir: Path, req_file: Path, check_only: bool, *, proxy: str = "") -> dict[str, Any]:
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

    req_sha = sha256_file(req_file) if req_file.is_file() else ""
    req_stamp = venv_dir / ".devkit-req.sha256"
    if req_sha and req_stamp.is_file() and req_stamp.read_text(encoding="utf-8", errors="ignore").strip() == req_sha:
        print(f"[venv] [resume] Virtual environment up to date ({req_file.name} unchanged).", flush=True)
    else:
        print(f"[venv] Syncing dependencies from {req_file.name} ...", flush=True)
        # Standard venv `pip` lacks PySocks; strip `socks*` (or all proxy vars when proxy=='direct'/explicit)
        pip_env = dict(os.environ)
        for k in list(pip_env.keys()):
            if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                if proxy or pip_env[k].strip().lower().startswith("socks"):
                    pip_env.pop(k, None)
        pip_cmd = [str(vpy), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
        if proxy and proxy.startswith(("http://", "https://")):
            pip_cmd.extend(["--proxy", proxy])
        elif proxy and proxy.startswith("socks"):
            parts_p = urllib.parse.urlsplit(proxy)
            if parts_p.hostname and parts_p.port and _proxy_supports_http(parts_p.hostname, parts_p.port):
                pip_cmd.extend(["--proxy", f"http://{parts_p.netloc}"])
        pip_cmd.extend(["-r", str(req_file)])
        run_cmd(
            pip_cmd,
            cwd=REPO_ROOT,
            timeout=240.0,
            check=True,
            env=pip_env,
        )
        if req_sha:
            req_stamp.write_text(req_sha + "\n", encoding="utf-8", newline="\n")
    return {
        "venv_dir": str(venv_dir.relative_to(REPO_ROOT)),
        "exists": True,
        "python": str(vpy),
    }


def _git_proxy_prefix(git_proxy: str) -> list[str]:
    if not git_proxy:
        return ["git"]
    if git_proxy == "direct":
        return ["git", "-c", "http.proxy=", "-c", "https.proxy="]
    return ["git", "-c", f"http.proxy={git_proxy}", "-c", f"https.proxy={git_proxy}"]


def _subrepo_ready(dest: Path) -> bool:
    if not (dest / ".git").exists():
        return False
    r_head = run_cmd(["git", "-C", str(dest), "rev-parse", "--verify", "HEAD"], timeout=10.0, check=False)
    if r_head.returncode != 0:
        return False
    return any(p.name != ".git" for p in dest.iterdir())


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
    git_prefix = _git_proxy_prefix(git_proxy)

    if check_only:
        exists = _subrepo_ready(dest)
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

    if not _subrepo_ready(dest):
        resuming = git_dir.exists()
        action_msg = "Resuming interrupted fetch for" if resuming else "Cloning"
        print(f"[repo] {action_msg} {label} ({repo_url} @ {branch}) -> {rel} ...", flush=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.mkdir(parents=True, exist_ok=True)

        if os.name == "nt" and not any(dest.iterdir()):
            enable_ntfs_case_sensitive(dest)
        elif os.name == "nt" and check_ntfs_case_sensitive(dest) is False:
            raise RuntimeError(
                f"Directory {dest} exists without NTFS case-sensitivity enabled; "
                "remove it so setup_env.py can recreate it with case-sensitivity enabled."
            )

        if not git_dir.exists():
            run_cmd(["git", "-C", str(dest), "init"], timeout=15.0, check=True)

        run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
        run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)
        if os.name == "nt":
            run_cmd(["git", "-C", str(dest), "config", "core.symlinks", "false"], timeout=10.0, check=True)

        r_rem = run_cmd(["git", "-C", str(dest), "remote", "get-url", "origin"], timeout=10.0, check=False)
        if r_rem.returncode == 0:
            run_cmd(["git", "-C", str(dest), "remote", "set-url", "origin", repo_url], timeout=10.0, check=True)
        else:
            run_cmd(["git", "-C", str(dest), "remote", "add", "origin", repo_url], timeout=10.0, check=True)

        fetch_cmd = [*git_prefix, "-C", str(dest), "fetch", "--prune"]
        if not full_clone:
            fetch_cmd.extend(["--depth", "1"])
        fetch_cmd.extend(["origin", branch])
        run_cmd(fetch_cmd, cwd=REPO_ROOT, timeout=900.0, check=True)
        run_cmd(["git", "-C", str(dest), "checkout", "-f", "-B", branch, "FETCH_HEAD"], timeout=180.0, check=True)
    else:
        if update_existing:
            print(f"[repo] Fetching latest updates for {rel} ...", flush=True)
            run_cmd([*git_prefix, "-C", str(dest), "fetch", "--prune", "origin", branch], timeout=300.0, check=True)
        else:
            print(f"[repo] [resume] Reusing existing {rel} checkout.", flush=True)

    run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
    run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)
    if os.name == "nt":
        run_cmd(["git", "-C", str(dest), "config", "core.symlinks", "false"], timeout=10.0, check=True)

    r_head = run_cmd(["git", "-C", str(dest), "rev-parse", "--short", "HEAD"], timeout=10.0, check=True)
    r_br = run_cmd(["git", "-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"], timeout=10.0, check=True)
    r_crlf = run_cmd(["git", "-C", str(dest), "config", "--get", "core.autocrlf"], timeout=10.0, check=False)
    return {
        "name": label,
        "path": rel,
        "exists": True,
        "expected_repo": repo_url,
        "expected_branch": branch,
        "current_branch": r_br.stdout.decode("utf-8", errors="ignore").strip(),
        "head": r_head.stdout.decode("utf-8", errors="ignore").strip(),
        "core_autocrlf": r_crlf.stdout.decode("utf-8", errors="ignore").strip() or "unset",
        "ntfs_case_sensitive": check_ntfs_case_sensitive(dest),
    }


def ensure_host_git_repo(
    *,
    label: str,
    dest: Path,
    repo_url: str,
    commit: str = "",
    git_proxy: str = "",
) -> Path:
    """Clone or verify a lightweight userspace helper repository on the host PC (using host Git proxy/config)."""
    git_prefix = _git_proxy_prefix(git_proxy)

    if not _subrepo_ready(dest):
        print(f"[repo] Fetching userspace source {label} ({repo_url}) -> {dest.relative_to(REPO_ROOT).as_posix()} ...", flush=True)
        shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        clone_cmd = [*git_prefix, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "clone", "-q"]
        if not commit:
            clone_cmd.extend(["--depth", "1"])
        clone_cmd.extend([repo_url, str(dest)])
        run_cmd(clone_cmd, cwd=REPO_ROOT, timeout=300.0, check=True)
        run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
        run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)

    run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
    run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)

    if commit:
        cur = run_cmd(["git", "-C", str(dest), "rev-parse", "HEAD"], timeout=10.0, check=True).stdout.decode("utf-8", errors="ignore").strip()
        if not cur.startswith(commit):
            run_cmd(["git", "-c", "core.autocrlf=false", "-C", str(dest), "checkout", "-f", "-q", commit], timeout=30.0, check=True)

    dirty = bool(run_cmd(["git", "-C", str(dest), "status", "--porcelain"], timeout=10.0, check=True).stdout.strip())
    has_crlf = any(
        p.is_file() and (b"\r\n" in p.read_bytes())
        for p in (dest / "configure.ac", dest / "Makefile.am", dest / "meson.build", dest / "CMakeLists.txt")
    )
    if dirty or has_crlf:
        run_cmd(["git", "-c", "core.autocrlf=false", "-C", str(dest), "rm", "--cached", "-r", "-q", "."], timeout=30.0, check=True)
        run_cmd(["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(dest), "reset", "--hard", "-q", "HEAD"], timeout=30.0, check=True)
        run_cmd(["git", "-C", str(dest), "clean", "-fdq"], timeout=30.0, check=True)
    return dest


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


def ensure_adb_root(serial: str) -> bool:
    """Elevate `adbd` to uid 0 via `adb root` when stock boards boot with unprivileged adbd and no passwordless sudo."""
    r_id = run_cmd(["adb", "-s", serial, "shell", "id -u"], timeout=10.0, check=False)
    if r_id.returncode == 0 and r_id.stdout.decode("utf-8", errors="ignore").strip() == "0":
        return True
    r_root = run_cmd(["adb", "-s", serial, "root"], timeout=15.0, check=False)
    if r_root.returncode != 0:
        return False
    run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=15.0, check=False)
    for _ in range(8):
        r_chk = run_cmd(["adb", "-s", serial, "shell", "id -u"], timeout=10.0, check=False)
        if r_chk.returncode == 0 and r_chk.stdout.decode("utf-8", errors="ignore").strip() == "0":
            return True
        time.sleep(0.5)
    return False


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
    ensure_adb_root(serial)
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
            f"sudo -n bash {remote_sh}; rc=$?; fi; rm -f {remote_sh}; printf '\\n__DK_RC__:%s\\n' \"$rc\"; exit $rc"
        )
    )
    proc = run_cmd(["adb", "-s", serial, "shell", exec_line], timeout=float(timeout_s + 30), check=True)
    out_txt = proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
    m_rc = re.findall(r"__DK_RC__:(\d+)", out_txt)
    if m_rc:
        remote_rc = int(m_rc[-1])
        out_txt = re.sub(r"\n?__DK_RC__:\d+\n?", "\n", out_txt)
        if remote_rc != 0:
            raise RuntimeError(f"Remote board script failed on adb:{serial} (rc={remote_rc}):\n{out_txt[-4000:].strip()}")
    return f"adb:{serial}", out_txt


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
    eff_timeout = max(timeout_s, int(local_path.stat().st_size / (512 * 1024)) + 240)
    parent = str(Path(remote_path).parent.as_posix())
    run_cmd(["adb", "-s", serial, "shell", f"mkdir -p {shlex.quote(parent)}"], timeout=20.0, check=True)
    run_cmd(["adb", "-s", serial, "push", str(local_path), remote_path], timeout=float(eff_timeout), check=True)


def pull_file_from_board(
    *,
    remote_path: str,
    local_path: Path,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    timeout_s: int = 900,
) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = local_path.with_name(f".{local_path.name}.part")
    tmp_dst.unlink(missing_ok=True)
    try:
        if host:
            cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
            if ssh_key:
                cmd.extend(["-i", ssh_key])
            target = f"{user}@{host}" if user else host
            remote_cmd = f"timeout {timeout_s}s cat {shlex.quote(remote_path)}"
            with tmp_dst.open("wb") as out_fh:
                proc = subprocess.run(
                    [*cmd, target, remote_cmd],
                    stdout=out_fh,
                    stderr=subprocess.PIPE,
                    timeout=timeout_s + 30,
                    check=False,
                )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Failed pulling {remote_path} -> {local_path}: {proc.stderr.decode('utf-8', errors='replace')}"
                )
        else:
            serial = resolve_adb_serial(adb_serial)
            run_cmd(["adb", "-s", serial, "pull", remote_path, str(tmp_dst)], timeout=float(timeout_s), check=True)
        tmp_dst.replace(local_path)
    finally:
        tmp_dst.unlink(missing_ok=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest_path_for_archive(archive_path: Path) -> Path:
    if archive_path.name.endswith(".tar.gz"):
        base = archive_path.name[:-7]
        return archive_path.with_name(f"{base}.manifest.json")
    return archive_path.with_suffix(".manifest.json")


def verify_local_buildroot_archive(path: Path) -> str:
    actual = sha256_file(path)
    mpath = manifest_path_for_archive(path)
    if mpath.is_file():
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        expected = str(mdata.get("sha256", "")).strip().lower()
        if expected and expected != actual:
            raise RuntimeError(f"SHA-256 mismatch for {path}: expected {expected} (from {mpath.name}), got {actual}")
    sums_path = path.parent / "SHA256SUMS.txt"
    if sums_path.is_file():
        for raw in sums_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = raw.strip().split(None, 1)
            if len(parts) == 2 and parts[1].lstrip("*") == path.name:
                if parts[0].lower() != actual:
                    raise RuntimeError(
                        f"SHA-256 mismatch for {path}: expected {parts[0]} (from SHA256SUMS.txt), got {actual}"
                    )
    return actual


def download_url_verified(
    url: str,
    dst: Path,
    *,
    expected_sha256: str = "",
    min_bytes: int = 20 * 1024 * 1024,
    allow_404: bool = False,
    timeout_s: int = 600,
    proxy: str = "",
) -> Path | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    norm_proxy = normalize_proxy_url(proxy) if proxy else ""
    expected_sha = expected_sha256.strip().lower()
    base_dir_url = url.rsplit("/", 1)[0]
    fname = url.rsplit("/", 1)[-1]
    gh_match = re.match(r"^https://github\.com/([^/]+/[^/]+)/releases/latest/download/([^/?#]+)$", url)
    gh_env = dict(os.environ)
    if norm_proxy == "direct":
        for k in list(gh_env.keys()):
            if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                gh_env.pop(k, None)
    elif norm_proxy:
        gh_env["HTTPS_PROXY"] = norm_proxy
        gh_env["HTTP_PROXY"] = norm_proxy
        gh_env["ALL_PROXY"] = norm_proxy

    if not expected_sha:
        try:
            sum_txt = fetch_bytes_with_proxy(f"{base_dir_url}/SHA256SUMS.txt", proxy=norm_proxy, timeout=15.0).decode(
                "utf-8", errors="ignore"
            )
            for raw in sum_txt.splitlines():
                parts = raw.strip().split(None, 1)
                if len(parts) == 2 and parts[1].lstrip("*") == fname:
                    expected_sha = parts[0].lower()
                    break
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError):
            if gh_match and shutil.which("gh"):
                with tempfile.TemporaryDirectory(prefix="dk-gh-sum-") as tdir:
                    r_sum = subprocess.run(
                        ["gh", "release", "download", "-R", gh_match.group(1), "--pattern", "SHA256SUMS.txt", "--dir", tdir, "--clobber"],
                        capture_output=True,
                        env=gh_env,
                        timeout=30,
                        check=False,
                    )
                    sfile = Path(tdir) / "SHA256SUMS.txt"
                    if r_sum.returncode == 0 and sfile.is_file():
                        for raw in sfile.read_text(encoding="utf-8", errors="ignore").splitlines():
                            parts = raw.strip().split(None, 1)
                            if len(parts) == 2 and parts[1].lstrip("*") == fname:
                                expected_sha = parts[0].lower()
                                break

    if dst.is_file() and dst.stat().st_size >= min_bytes:
        if not expected_sha or sha256_file(dst) == expected_sha:
            return dst

    tmp_dst = dst.with_name(f".{dst.name}.part")

    def _finalize(candidate: Path) -> Path:
        if expected_sha:
            actual = sha256_file(candidate)
            if actual != expected_sha:
                candidate.unlink(missing_ok=True)
                raise RuntimeError(f"Downloaded asset {fname} SHA-256 mismatch: expected {expected_sha}, got {actual}")
        candidate.replace(dst)
        return dst

    if tmp_dst.is_file() and expected_sha and tmp_dst.stat().st_size >= min_bytes and sha256_file(tmp_dst) == expected_sha:
        return _finalize(tmp_dst)

    existing_bytes = tmp_dst.stat().st_size if tmp_dst.is_file() else 0

    if norm_proxy and norm_proxy != "direct":
        curl_bin = shutil.which("curl")
        if curl_bin:
            curl_proxy_args = ["-x", norm_proxy]
            via_label = f"proxy {norm_proxy}"
            if not gh_match and "github.com" not in url:
                r_probe = subprocess.run(
                    [curl_bin, "-fsSL", "-r", "0-262143", "--noproxy", "*", "--connect-timeout", "2", "--max-time", "3", "-o", os.devnull, "-w", "%{speed_download}", url],
                    capture_output=True,
                    text=True,
                    timeout=6,
                    check=False,
                )
                try:
                    spd_direct = int(float(r_probe.stdout.strip() or "0")) if r_probe.returncode == 0 else 0
                except ValueError:
                    spd_direct = 0
                if spd_direct >= 512 * 1024:
                    curl_proxy_args = ["--noproxy", "*"]
                    via_label = f"direct ({spd_direct // 1024} KiB/s)"
            print(f"[host] Downloading {url} via {via_label} -> {dst} ...", flush=True)
            r_curl = subprocess.run(
                [curl_bin, "-fL", "-C", "-", *curl_proxy_args, "--retry", "2", "--max-time", str(timeout_s), "-o", str(tmp_dst), url],
                capture_output=True,
                timeout=timeout_s + 30,
                check=False,
            )
            if (r_curl.returncode != 0 or not tmp_dst.is_file() or tmp_dst.stat().st_size < min_bytes) and curl_proxy_args != ["-x", norm_proxy]:
                r_curl = subprocess.run(
                    [curl_bin, "-fL", "-C", "-", "-x", norm_proxy, "--retry", "2", "--max-time", str(timeout_s), "-o", str(tmp_dst), url],
                    capture_output=True,
                    timeout=timeout_s + 30,
                    check=False,
                )
            if r_curl.returncode == 0 and tmp_dst.is_file() and tmp_dst.stat().st_size >= min_bytes:
                return _finalize(tmp_dst)
            if gh_match and shutil.which("gh"):
                repo_slug = gh_match.group(1)
                with tempfile.TemporaryDirectory(prefix="dk-gh-dl-") as tdir:
                    print(f"[host] Fetching {fname} from GitHub Releases ({repo_slug}) via gh CLI ...", flush=True)
                    r_gh = subprocess.run(
                        ["gh", "release", "download", "-R", repo_slug, "--pattern", fname, "--dir", tdir, "--clobber"],
                        capture_output=True,
                        text=True,
                        env=gh_env,
                        timeout=timeout_s,
                        check=False,
                    )
                    gh_file = Path(tdir) / fname
                    if r_gh.returncode == 0 and gh_file.is_file():
                        shutil.copy2(gh_file, tmp_dst)
                        return _finalize(tmp_dst)
            if allow_404:
                return None
            err_txt = r_curl.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"curl download failed via {norm_proxy} for {url}: {err_txt}")

    headers = {"User-Agent": "DevKit/1.0"}
    if existing_bytes > 0:
        headers["Range"] = f"bytes={existing_bytes}-"
    req = urllib.request.Request(url, headers=headers)

    try:
        with open_url_with_proxy(req, proxy=norm_proxy, timeout=min(45, timeout_s)) as resp:
            status = getattr(resp, "status", 200)
            if existing_bytes > 0 and status == 206:
                print(
                    f"[host] [resume] Continuing download of {fname} from byte {existing_bytes:,} -> {dst} ...",
                    flush=True,
                )
                mode = "ab"
            else:
                if existing_bytes > 0:
                    print(f"[host] Server returned HTTP {status}; restarting download {url} -> {dst} ...", flush=True)
                else:
                    print(f"[host] Downloading release asset {url} -> {dst} ...", flush=True)
                mode = "wb"
            with tmp_dst.open(mode) as out_fh:
                shutil.copyfileobj(resp, out_fh, length=1024 * 1024)
        return _finalize(tmp_dst)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and tmp_dst.is_file():
            return _finalize(tmp_dst)
        # Fallback to `gh release download` if repository is private and `gh` CLI is authenticated
        if gh_match and shutil.which("gh"):
            repo_slug = gh_match.group(1)
            with tempfile.TemporaryDirectory(prefix="dk-gh-dl-") as tdir:
                print(f"[host] Fetching {fname} from GitHub Releases ({repo_slug}) via gh CLI ...", flush=True)
                r_gh = subprocess.run(
                    ["gh", "release", "download", "-R", repo_slug, "--pattern", fname, "--dir", tdir, "--clobber"],
                    capture_output=True,
                    text=True,
                    env=gh_env,
                    timeout=timeout_s,
                    check=False,
                )
                gh_file = Path(tdir) / fname
                if r_gh.returncode == 0 and gh_file.is_file():
                    shutil.copy2(gh_file, tmp_dst)
                    return _finalize(tmp_dst)
        if allow_404 and exc.code in (401, 403, 404):
            return None
        raise
    except (urllib.error.URLError, TimeoutError, OSError):
        # Preserve `tmp_dst` on transient network interruption so the next run resumes via HTTP Range!
        if gh_match and shutil.which("gh"):
            repo_slug = gh_match.group(1)
            with tempfile.TemporaryDirectory(prefix="dk-gh-dl-") as tdir:
                print(f"[host] Fetching {fname} from GitHub Releases ({repo_slug}) via gh CLI ...", flush=True)
                r_gh = subprocess.run(
                    ["gh", "release", "download", "-R", repo_slug, "--pattern", fname, "--dir", tdir, "--clobber"],
                    capture_output=True,
                    text=True,
                    env=gh_env,
                    timeout=timeout_s,
                    check=False,
                )
                gh_file = Path(tdir) / fname
                if r_gh.returncode == 0 and gh_file.is_file():
                    shutil.copy2(gh_file, tmp_dst)
                    return _finalize(tmp_dst)
        if allow_404:
            return None
        raise


def resolve_prebuilt_buildroot_archive(
    *,
    explicit_archive: str,
    release_url: str,
    from_ubuntu_base: bool,
    proxy: str = "",
) -> tuple[Path | None, str]:
    if from_ubuntu_base:
        return None, "ubuntu-base"

    if explicit_archive:
        if explicit_archive.startswith(("http://", "https://")):
            fname = explicit_archive.rsplit("/", 1)[-1] or BUILDROOT_ARCHIVE_NAME
            dl = download_url_verified(explicit_archive, REPO_ROOT / "scratch" / "shared" / fname, allow_404=False, proxy=proxy)
            assert dl is not None
            return dl, f"url:{explicit_archive}"
        p = Path(explicit_archive).resolve()
        if not p.is_file():
            raise SystemExit(f"ERROR: --buildroot-archive file not found: {p}")
        verify_local_buildroot_archive(p)
        return p, f"local:{p}"

    for cand in (
        REPO_ROOT / "release" / "shared" / BUILDROOT_ARCHIVE_NAME,
        REPO_ROOT / "resources" / "shared" / BUILDROOT_ARCHIVE_NAME,
        REPO_ROOT / "scratch" / "shared" / BUILDROOT_ARCHIVE_NAME,
    ):
        if cand.is_file() and cand.stat().st_size > 20 * 1024 * 1024:
            verify_local_buildroot_archive(cand)
            return cand, f"local:{cand}"

    if release_url:
        dl = download_url_verified(
            release_url,
            REPO_ROOT / "scratch" / "shared" / BUILDROOT_ARCHIVE_NAME,
            allow_404=True,
            proxy=proxy,
        )
        if dl is not None:
            return dl, f"github-release:{release_url}"

    return None, "ubuntu-base"


def fetch_ubuntu_base_on_host(cache_dir: Path, *, proxy: str = "") -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(cache_dir.glob("ubuntu-base-26.04*-base-arm64.tar.gz"))
    if existing and existing[-1].stat().st_size > 10 * 1024 * 1024:
        return existing[-1]

    tar_name = ""
    expected_sha = ""
    chosen_base = UBUNTU_BASE_INDEX_URL
    for base_url in UBUNTU_BASE_MIRROR_URLS:
        p_arg = "direct" if "mirrors." in base_url else proxy
        try:
            sums_txt = fetch_bytes_with_proxy(f"{base_url}SHA256SUMS", proxy=p_arg, timeout=10.0).decode("utf-8", errors="ignore")
            for raw in sums_txt.splitlines():
                parts = raw.strip().split(None, 1)
                if len(parts) == 2:
                    cand_name = parts[1].lstrip("*")
                    if re.match(r"^ubuntu-base-26\.04(?:\.[0-9]+)?-base-arm64\.tar\.gz$", cand_name):
                        expected_sha = parts[0].lower()
                        tar_name = cand_name
                        chosen_base = base_url
                        break
            if tar_name:
                break
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError):
            continue

    if not tar_name:
        html = fetch_bytes_with_proxy(UBUNTU_BASE_INDEX_URL, proxy=proxy, timeout=30.0).decode("utf-8", errors="ignore")
        m = re.search(r"ubuntu-base-26\.04(?:\.[0-9]+)?-base-arm64\.tar\.gz", html)
        if not m:
            raise RuntimeError(f"Could not find Ubuntu 26.04 arm64 tarball in {UBUNTU_BASE_INDEX_URL}")
        tar_name = m.group(0)
        chosen_base = UBUNTU_BASE_INDEX_URL

    dst = cache_dir / tar_name
    if dst.is_file() and dst.stat().st_size > 10 * 1024 * 1024 and (not expected_sha or sha256_file(dst) == expected_sha):
        return dst

    for base_url in (chosen_base, *UBUNTU_BASE_MIRROR_URLS):
        url = f"{base_url}{tar_name}"
        p_arg = "direct" if "mirrors." in base_url else proxy
        try:
            out = download_url_verified(
                url,
                dst,
                expected_sha256=expected_sha,
                min_bytes=10 * 1024 * 1024,
                allow_404=False,
                timeout_s=300,
                proxy=p_arg,
            )
            if out is not None:
                return out
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError):
            continue
    raise RuntimeError(f"Failed to download {tar_name} from any configured Ubuntu mirror.")


def build_storage_probe_script(*, min_free_kb: int = MIN_BUILDROOT_FREE_KB, remount_rw_exec: bool = True) -> str:
    """Build a POSIX/BusyBox-portable root shell script to pick a persistent >=16 GiB storage base."""
    remount_flag = "1" if remount_rw_exec else "0"
    return f"""
set -eu
MIN_KB={int(min_free_kb)}
REMOUNT={remount_flag}

probe_dir() {{
    d="$1"
    [ -d "$d" ] || return 1
    ls "$d/." >/dev/null 2>&1 || true
    set -- $(df -Pk "$d/." 2>/dev/null | awk 'NR==2 {{print $4, $6}}')
    [ "$#" -ge 2 ] || return 1
    avail="$1"
    mnt="$2"
    fstype="$(awk -v m="$mnt" '$2 == m {{t=$3}} END {{print t}}' /proc/mounts)"
    case "$fstype" in
        ""|tmpfs|ramfs|devtmpfs|autofs|squashfs|erofs|iso9660|overlay) return 1 ;;
    esac
    printf '%s %s %s\\n' "$avail" "$mnt" "$fstype"
}}

ensure_rw_exec() {{
    mnt="$1"
    [ "$REMOUNT" = "1" ] || return 0
    if [ -n "$mnt" ] && [ "$mnt" != "/" ]; then
        if awk -v m="$mnt" '$2 == m {{opts=$4}} END {{exit !(opts ~ /(^|,)(ro|noexec|nosuid|nodev)(,|$)/)}}' /proc/mounts; then
            mount -o remount,rw,exec,suid,dev "$mnt" 2>/dev/null || true
        fi
    fi
}}

mkdir -p /var/tmp 2>/dev/null || true
if [ -f "/var/tmp/devkit-buildroot/etc/os-release" ]; then
    if info="$(probe_dir /var/tmp)"; then
        set -- $info
        ensure_rw_exec "$2"
        echo "SELECTED_BUILDROOT=/var/tmp/devkit-buildroot"
        echo "SELECTED_REASON=existing-default:$2:$3:${{1}}KB"
        exit 0
    fi
fi

for cand in /overlay /data /mnt/userdata; do
    if [ -d "$cand" ]; then
        ls "$cand/." >/dev/null 2>&1 || true
        if [ -f "$cand/devkit-buildroot/etc/os-release" ]; then
            if info="$(probe_dir "$cand")"; then
                set -- $info
                ensure_rw_exec "$2"
                echo "SELECTED_BUILDROOT=$cand/devkit-buildroot"
                echo "SELECTED_REASON=existing-alt:$2:$3:${{1}}KB"
                exit 0
            fi
        fi
    fi
done

if info="$(probe_dir /var/tmp)"; then
    set -- $info
    if [ "$1" -ge "$MIN_KB" ]; then
        ensure_rw_exec "$2"
        echo "SELECTED_BUILDROOT=/var/tmp/devkit-buildroot"
        echo "SELECTED_REASON=default-ok:$2:$3:${{1}}KB"
        exit 0
    fi
    DEF_STATUS="$2:$3:${{1}}KB"
else
    def_mnt="$(df -Pk /var/tmp/. 2>/dev/null | awk 'NR==2 {{print $6}}')"
    def_fs="$(awk -v m="$def_mnt" '$2 == m {{t=$3}} END {{print t}}' /proc/mounts)"
    def_av="$(df -Pk /var/tmp/. 2>/dev/null | awk 'NR==2 {{print $4}}')"
    DEF_STATUS="${{def_mnt:-/var/tmp}}:${{def_fs:-unknown}}:${{def_av:-0}}KB"
fi

EXTRA_CAND=""
if [ -e /dev/disk/by-partlabel/userdata ]; then
    UD_DEV="$(readlink -f /dev/disk/by-partlabel/userdata 2>/dev/null || echo /dev/disk/by-partlabel/userdata)"
    UD_MNT="$(awk -v d="$UD_DEV" '$1 == d {{m=$2}} END {{print m}}' /proc/mounts)"
    if [ -n "$UD_MNT" ]; then
        EXTRA_CAND="$UD_MNT"
    elif [ "$REMOUNT" = "1" ]; then
        if [ -d /overlay ]; then
            ls /overlay/. >/dev/null 2>&1 || true
            UD_MNT="$(awk -v d="$UD_DEV" '$1 == d {{m=$2}} END {{print m}}' /proc/mounts)"
        fi
        if [ -z "$UD_MNT" ] && command -v blkid >/dev/null 2>&1; then
            UD_FS="$(blkid -s TYPE -o value "$UD_DEV" 2>/dev/null || true)"
            case "$UD_FS" in
                ext4|f2fs|xfs|btrfs)
                    mkdir -p /overlay
                    mount -t "$UD_FS" -o rw,exec,suid,dev "$UD_DEV" /overlay 2>/dev/null || true
                    ;;
            esac
        fi
    fi
fi

for cand in /overlay $EXTRA_CAND /data /mnt/userdata; do
    [ -n "$cand" ] && [ -d "$cand" ] || continue
    if [ "$REMOUNT" = "1" ] && [ "$cand" = "/overlay" ]; then
        for _ in 1 2 3 4; do
            if info="$(probe_dir "$cand")"; then
                set -- $info
                [ "$1" -ge "$MIN_KB" ] && break
            fi
            sleep 1
        done
    fi
    if info="$(probe_dir "$cand")"; then
        set -- $info
        if [ "$1" -ge "$MIN_KB" ]; then
            ensure_rw_exec "$2"
            echo "SELECTED_BUILDROOT=$cand/devkit-buildroot"
            echo "SELECTED_REASON=fallback_from(${{DEF_STATUS}})_to($2:$3:${{1}}KB)"
            exit 0
        fi
    fi
done

echo "SELECTED_BUILDROOT=/var/tmp/devkit-buildroot"
echo "SELECTED_REASON=unmatched(${{DEF_STATUS}})"
"""


def resolve_board_buildroot_dir(
    *,
    requested_dir: str,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    sudo_pass: str,
    remount_rw_exec: bool = True,
    quiet: bool = False,
) -> str:
    """Resolve `/var/tmp/devkit-buildroot` to `/overlay/devkit-buildroot` (or `/data`) when `/var/tmp` is tmpfs/small."""
    if requested_dir != DEFAULT_BOARD_BUILDROOT:
        return requested_dir

    _, out = run_board_root_script(
        script=build_storage_probe_script(min_free_kb=MIN_BUILDROOT_FREE_KB, remount_rw_exec=remount_rw_exec),
        timeout_s=30,
        host=host,
        user=user,
        ssh_key=ssh_key,
        adb_serial=adb_serial,
        sudo_pass=sudo_pass,
    )
    selected = requested_dir
    reason = ""
    for raw in out.splitlines():
        ln = raw.strip()
        if ln.startswith("SELECTED_BUILDROOT="):
            selected = ln.split("=", 1)[1].strip() or requested_dir
        elif ln.startswith("SELECTED_REASON="):
            reason = ln.split("=", 1)[1].strip()

    if selected != requested_dir and not quiet:
        print(
            f"[board] Auto-selected persistent board storage {selected} ({reason}).",
            flush=True,
        )
    return selected


def buildroot_shell_functions(buildroot_dir: str) -> str:
    """Reusable shell helpers to mount/unmount the isolated Ubuntu 26.04 chroot cleanly without deleting it."""
    qbr = shlex.quote(buildroot_dir)
    return f"""
BR={qbr}
ensure_exec_mount() {{
    target_dir="$1"
    mkdir -p "$target_dir"
    mnt_pt="$(df -Pk "$target_dir/." 2>/dev/null | awk 'NR==2 {{print $6}}')"
    if [ -n "$mnt_pt" ] && [ "$mnt_pt" != "/" ]; then
        if awk -v m="$mnt_pt" '$2 == m {{opts=$4}} END {{exit !(opts ~ /(^|,)(ro|noexec|nosuid|nodev)(,|$)/)}}' /proc/mounts; then
            mount -o remount,rw,exec,suid,dev "$mnt_pt" 2>/dev/null || true
        fi
    fi
}}
tar_extract_numeric() {{
    archive="$1"
    dest="$2"
    if tar --help 2>&1 | grep -q -- '--numeric-owner'; then
        tar --numeric-owner -xzpf "$archive" -C "$dest"
    else
        tar -xzpf "$archive" -C "$dest"
    fi
}}
select_fastest_ubuntu_mirror() {{
    best="http://ports.ubuntu.com/ubuntu-ports/"
    best_spd=0
    if command -v curl >/dev/null 2>&1; then
        for m in \
            http://ports.ubuntu.com/ubuntu-ports/ \
            http://mirrors.aliyun.com/ubuntu-ports/ \
            http://mirrors.tuna.tsinghua.edu.cn/ubuntu-ports/ \
            http://mirrors.ustc.edu.cn/ubuntu-ports/; do
            spd="$(curl -fsSL -r 0-262143 --connect-timeout 2 --max-time 4 -o /dev/null -w '%{{speed_download}}' "${{m}}ls-lR.gz" 2>/dev/null | cut -d. -f1 || echo 0)"
            case "$spd" in ''|*[!0-9]*) spd=0 ;; esac
            if [ "$spd" -gt "$best_spd" ]; then
                best_spd="$spd"
                best="$m"
            fi
        done
    fi
    printf '%s\\n' "$best"
}}
umount_buildroot() {{
    for sub in mnt/target cache work dev/pts dev proc sys run; do
        if [ -e "$BR/$sub" ]; then
            umount -lf "$BR/$sub" 2>/dev/null || true
        fi
    done
    if mountpoint -q "$BR" 2>/dev/null; then
        umount -lf "$BR" 2>/dev/null || true
    fi
}}
mount_buildroot() {{
    ensure_exec_mount "$BR"
    mkdir -p "$BR/proc" "$BR/sys" "$BR/dev/pts" "$BR/run" "$BR/tmp" "$BR/var/tmp"
    chmod 1777 "$BR/tmp" "$BR/var/tmp"
    if ! mountpoint -q "$BR" 2>/dev/null; then
        mount --bind "$BR" "$BR"
    fi
    mount -o bind,remount,rw,exec,suid,dev "$BR" 2>/dev/null || true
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
    buildroot_archive: str,
    buildroot_release_url: str,
    from_ubuntu_base: bool,
    ubuntu_base_tar: Path | None,
    clean_buildroot: bool,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    sudo_pass: str,
    check_only: bool,
    proxy: str = "",
) -> dict[str, Any]:
    buildroot_dir = resolve_board_buildroot_dir(
        requested_dir=buildroot_dir,
        host=host,
        user=user,
        ssh_key=ssh_key,
        adb_serial=adb_serial,
        sudo_pass=sudo_pass,
        remount_rw_exec=not check_only,
        quiet=check_only,
    )
    pkg_str = " ".join(BOARD_BUILD_APT_PACKAGES)
    helpers = buildroot_shell_functions(buildroot_dir)
    cache_dir = f"{buildroot_dir}-cache"
    remote_tar_cache = f"{cache_dir}/ubuntu-base-26.04-arm64.tar.gz"
    remote_prebuilt_tmp = f"{cache_dir}/.dk_prebuilt_buildroot_{os.getpid()}.tar.gz"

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

    pkg_sha = hashlib.sha256(pkg_str.encode("utf-8")).hexdigest()[:16]
    transport_chk, state_out = run_board_root_script(
        script=(
            f"set -eu\nBR={shlex.quote(buildroot_dir)}\nCACHE_DIR={shlex.quote(cache_dir)}\n"
            f"mkdir -p \"$CACHE_DIR\" && chmod 1777 \"$CACHE_DIR\"\n"
            f"if [ -f \"$BR/.devkit-ready\" ] && [ \"$(cat \"$BR/.devkit-ready\" 2>/dev/null || true)\" = {shlex.quote(pkg_sha)} ]; then echo READY_FAST;\n"
            f"elif [ -f \"$BR/etc/os-release\" ]; then echo EXISTING;\n"
            f"else echo NEW; fi\n"
        ),
        timeout_s=30,
        host=host,
        user=user,
        ssh_key=ssh_key,
        adb_serial=adb_serial,
        sudo_pass=sudo_pass,
    )
    if "READY_FAST" in state_out:
        print(f"[board] [resume] Persistent buildroot at {buildroot_dir} already verified.", flush=True)
        return {
            "transport": transport_chk,
            "mode": "reused",
            "buildroot_dir": buildroot_dir,
            "bootstrap_source": "persistent-cache",
            "isolated_from_host_os": True,
            "persistent_cache": True,
        }
    already_initialized = "EXISTING" in state_out
    bootstrap_source = "persistent-cache"
    use_prebuilt_tar = False

    if not already_initialized:
        prebuilt_tar, prebuilt_src = resolve_prebuilt_buildroot_archive(
            explicit_archive=buildroot_archive,
            release_url=buildroot_release_url,
            from_ubuntu_base=from_ubuntu_base or (ubuntu_base_tar is not None),
            proxy=proxy,
        )
        if prebuilt_tar is not None:
            bootstrap_source = prebuilt_src
            use_prebuilt_tar = True
            print(f"[board] Streaming prebuilt buildroot archive ({prebuilt_tar.name}) to board...", flush=True)
            push_file_to_board(
                local_path=prebuilt_tar,
                remote_path=remote_prebuilt_tmp,
                host=host,
                user=user,
                ssh_key=ssh_key,
                adb_serial=adb_serial,
                timeout_s=900,
            )
        elif ubuntu_base_tar:
            bootstrap_source = f"ubuntu-base:{ubuntu_base_tar.resolve()}"
            push_file_to_board(
                local_path=ubuntu_base_tar.resolve(),
                remote_path=remote_tar_cache,
                host=host,
                user=user,
                ssh_key=ssh_key,
                adb_serial=adb_serial,
            )
        elif proxy and proxy != "direct":
            bootstrap_source = "ubuntu-base+apt"
            _, cache_out = run_board_root_script(
                script=(
                    f"set -eu\nCACHE_TAR={shlex.quote(remote_tar_cache)}\nBR={shlex.quote(buildroot_dir)}\n"
                    'if [ -f "$BR/etc/os-release" ] || [ -s "$CACHE_TAR" ]; then echo TAR_READY; else echo NEED_HOST_UPLOAD; fi\n'
                ),
                timeout_s=30,
                host=host,
                user=user,
                ssh_key=ssh_key,
                adb_serial=adb_serial,
                sudo_pass=sudo_pass,
            )
            if "NEED_HOST_UPLOAD" in cache_out:
                local_tar = fetch_ubuntu_base_on_host(REPO_ROOT / "scratch" / "shared", proxy=proxy)
                push_file_to_board(
                    local_path=local_tar,
                    remote_path=remote_tar_cache,
                    host=host,
                    user=user,
                    ssh_key=ssh_key,
                    adb_serial=adb_serial,
                )
        else:
            bootstrap_source = "ubuntu-base+apt"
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
                local_tar = fetch_ubuntu_base_on_host(REPO_ROOT / "scratch" / "shared", proxy=proxy)
                push_file_to_board(
                    local_path=local_tar,
                    remote_path=remote_tar_cache,
                    host=host,
                    user=user,
                    ssh_key=ssh_key,
                    adb_serial=adb_serial,
                )

    extract_tar = remote_prebuilt_tmp if use_prebuilt_tar else remote_tar_cache
    cleanup_prebuilt = f"rm -f {shlex.quote(remote_prebuilt_tmp)}" if use_prebuilt_tar else ":"

    install_script = f"""
set -eu
{helpers}
EXTRACT_TAR={shlex.quote(extract_tar)}
ARCH="$(uname -m)"
if [ "$ARCH" != "aarch64" ]; then
    {cleanup_prebuilt}
    echo "ERROR: Expected aarch64 target board, got $ARCH" >&2
    exit 1
fi

trap '{cleanup_prebuilt}; umount_buildroot' EXIT
umount_buildroot

if [ ! -f "$BR/etc/os-release" ]; then
    mkdir -p "$BR"
    tar_extract_numeric "$EXTRACT_TAR" "$BR"
    {cleanup_prebuilt}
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
printf '%s\n' {shlex.quote(pkg_sha)} > "$BR/.devkit-ready"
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
        "bootstrap_source": bootstrap_source,
        "isolated_from_host_os": True,
        "persistent_cache": True,
        "tail_output": lines[-5:],
    }


def export_board_buildroot(
    *,
    buildroot_dir: str,
    out_archive: Path,
    host: str,
    user: str,
    ssh_key: str,
    adb_serial: str,
    sudo_pass: str,
) -> dict[str, Any]:
    """Sanitize the persistent board buildroot, pack a reproducible `.tar.gz`, pull & verify SHA-256."""
    buildroot_dir = resolve_board_buildroot_dir(
        requested_dir=buildroot_dir,
        host=host,
        user=user,
        ssh_key=ssh_key,
        adb_serial=adb_serial,
        sudo_pass=sudo_pass,
        remount_rw_exec=True,
    )
    pkg_str = " ".join(BOARD_BUILD_APT_PACKAGES)
    helpers = buildroot_shell_functions(buildroot_dir)
    cache_dir = f"{buildroot_dir}-cache"
    remote_tmp_tar = f"{cache_dir}/.dk_buildroot_export_{os.getpid()}.tar.gz"
    out_archive = out_archive.resolve()

    print(f"[board] Sanitizing and packing isolated buildroot {buildroot_dir} -> {out_archive} ...", flush=True)
    export_script = f"""
set -euo pipefail
{helpers}
CACHE_DIR={shlex.quote(cache_dir)}
RTAR={shlex.quote(remote_tmp_tar)}
mkdir -p "$CACHE_DIR" && chmod 1777 "$CACHE_DIR"
if [ ! -f "$BR/etc/os-release" ]; then
    echo "ERROR: Buildroot $BR is not initialized yet; run with --prepare-board first." >&2
    exit 1
fi

umount_buildroot
mount_buildroot
META="$(chroot "$BR" /bin/bash -c '
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
missing=""
for p in {pkg_str}; do
    dpkg -s "$p" >/dev/null 2>&1 || missing="$missing $p"
done
if [ -n "$missing" ]; then
    echo "ERROR: Buildroot is missing packages:$missing" >&2
    exit 1
fi
apt-get clean
. /etc/os-release
echo "OS_NAME=$PRETTY_NAME"
echo "GCC_VER=$(gcc --version | head -n 1)"
for p in {pkg_str}; do
    ver="$(dpkg-query -W "$p" | cut -f2)"
    echo "PKG=$p=$ver"
done
')"
umount_buildroot

if grep -qF "$BR" /proc/mounts; then
    echo "ERROR: Refusing to archive $BR while submounts remain active in /proc/mounts!" >&2
    exit 1
fi

# Sanitize transient caches, apt index lists, logs, and host/network identifiers before archiving
rm -rf "$BR/var/cache/apt/archives"/*.deb "$BR/var/cache/apt/archives/partial"/* "$BR/var/cache/apt"/*.bin 2>/dev/null || true
rm -rf "$BR/var/lib/apt/lists"/* 2>/dev/null || true
mkdir -p "$BR/var/lib/apt/lists/partial"
rm -rf "$BR/tmp"/* "$BR/tmp"/.[!.]* "$BR/var/tmp"/* "$BR/var/tmp"/.[!.]* "$BR/root/.bash_history" "$BR/work" "$BR/mnt/target" 2>/dev/null || true
find "$BR/var/log" -type f -exec truncate -s 0 {{}} + 2>/dev/null || true
: > "$BR/etc/machine-id"
[ -f "$BR/var/lib/dbus/machine-id" ] && : > "$BR/var/lib/dbus/machine-id" || true
printf 'devkit-buildroot\\n' > "$BR/etc/hostname"
printf 'nameserver 223.5.5.5\\nnameserver 114.114.114.114\\n' > "$BR/etc/resolv.conf"
mkdir -p "$BR/proc" "$BR/sys" "$BR/dev/pts" "$BR/run" "$BR/tmp" "$BR/var/tmp"
chmod 1777 "$BR/tmp" "$BR/var/tmp"

if du -sb "$BR" >/dev/null 2>&1; then
    UNCOMPRESSED_BYTES="$(du -sb "$BR" | awk '{{print $1}}')"
else
    UNCOMPRESSED_BYTES="$(du -sk "$BR" | awk '{{print $1 * 1024}}')"
fi
rm -f "$RTAR"
if tar --help 2>&1 | grep -q -- '--numeric-owner'; then
    GZIP=-9 tar --one-file-system --numeric-owner -czpf "$RTAR" -C "$BR" .
else
    GZIP=-9 tar --one-file-system -czpf "$RTAR" -C "$BR" .
fi
chmod 0644 "$RTAR"
REMOTE_SHA="$(sha256sum "$RTAR" | awk '{{print $1}}')"
printf '%s\\n' "$META"
echo "UNCOMPRESSED_BYTES=$UNCOMPRESSED_BYTES"
echo "REMOTE_SHA256=$REMOTE_SHA"
"""
    try:
        transport, out = run_board_root_script(
            script=export_script,
            timeout_s=900,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
            sudo_pass=sudo_pass,
        )
        os_name = "Ubuntu 26.04 LTS"
        gcc_ver = ""
        uncompressed_bytes = 0
        remote_sha = ""
        pkgs: list[str] = []
        for raw in out.splitlines():
            ln = raw.strip()
            if ln.startswith("OS_NAME="):
                os_name = ln.split("=", 1)[1]
            elif ln.startswith("GCC_VER="):
                gcc_ver = ln.split("=", 1)[1]
            elif ln.startswith("UNCOMPRESSED_BYTES="):
                uncompressed_bytes = int(ln.split("=", 1)[1])
            elif ln.startswith("REMOTE_SHA256="):
                remote_sha = ln.split("=", 1)[1].lower()
            elif ln.startswith("PKG="):
                pkgs.append(ln.split("=", 1)[1])

        pull_file_from_board(
            remote_path=remote_tmp_tar,
            local_path=out_archive,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
            timeout_s=900,
        )
    finally:
        run_board_root_script(
            script=f"rm -f {shlex.quote(remote_tmp_tar)}",
            timeout_s=30,
            host=host,
            user=user,
            ssh_key=ssh_key,
            adb_serial=adb_serial,
            sudo_pass=sudo_pass,
        )

    local_sha = sha256_file(out_archive)
    if remote_sha and local_sha != remote_sha:
        out_archive.unlink(missing_ok=True)
        raise RuntimeError(f"Exported archive SHA-256 mismatch: board={remote_sha} vs host={local_sha}")

    with tarfile.open(out_archive, mode="r:gz") as tf:
        member_count = sum(1 for _ in tf)

    manifest_path = manifest_path_for_archive(out_archive)
    manifest = {
        "filename": out_archive.name,
        "arch": "aarch64",
        "distro": os_name,
        "gcc_version": gcc_ver,
        "size_bytes": out_archive.stat().st_size,
        "uncompressed_bytes": uncompressed_bytes,
        "member_count": member_count,
        "sha256": local_sha,
        "github_release_asset_url": DEFAULT_BUILDROOT_RELEASE_URL,
        "installed_packages": pkgs,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")

    sums_lines: list[str] = []
    for f in sorted(out_archive.parent.iterdir()):
        if not f.is_file() or f.name == "SHA256SUMS.txt" or f.name.startswith("."):
            continue
        sums_lines.append(f"{sha256_file(f)}  {f.name}")
    sums_path = out_archive.parent / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8", newline="\n")

    return {
        "transport": transport,
        "archive_path": str(out_archive),
        "manifest_path": str(manifest_path),
        "sha256sums_path": str(sums_path),
        "size_bytes": manifest["size_bytes"],
        "uncompressed_bytes": uncompressed_bytes,
        "member_count": member_count,
        "sha256": local_sha,
        "distro": os_name,
        "gcc_version": gcc_ver,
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
    ap.add_argument(
        "--proxy",
        default="",
        help="Host network proxy (<port>, <host>:<port>, <scheme>://<host>:<port>, or 'none' for direct; e.g. 7890, 192.168.1.10:7890, socks5h://127.0.0.1:10808)",
    )
    ap.add_argument("--git-proxy", default="", help="Alias for --proxy (backward compatibility)")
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
    ap.add_argument(
        "--buildroot-archive",
        default="",
        help="Local path or HTTP(S) URL to prebuilt devkit-buildroot-ubuntu26.04-arm64.tar.gz (auto-detects release/shared/ or GitHub Releases if omitted)",
    )
    ap.add_argument(
        "--buildroot-release-url",
        default=DEFAULT_BUILDROOT_RELEASE_URL,
        help=f"GitHub Release URL probed when initializing a fresh board buildroot (default: {DEFAULT_BUILDROOT_RELEASE_URL})",
    )
    ap.add_argument(
        "--from-ubuntu-base",
        action="store_true",
        help="Bootstrap board buildroot from scratch via official ubuntu-base + apt-get instead of prebuilt archive",
    )
    ap.add_argument("--ubuntu-base-tar", type=Path, help="Optional local ubuntu-base-26.04-*-arm64.tar.gz for fresh base bootstrap")
    ap.add_argument(
        "--export-buildroot",
        nargs="?",
        const=str(DEFAULT_BUILDROOT_EXPORT_PATH),
        default="",
        metavar="OUT_TAR_GZ",
        help=f"Sanitize and export board buildroot to a GitHub-Release-ready .tar.gz + SHA256SUMS.txt (default: {DEFAULT_BUILDROOT_EXPORT_PATH})",
    )
    ap.add_argument("--clean-board-buildroot", action="store_true", help="Explicitly unmount and remove --buildroot-dir on target board")
    ap.add_argument("--host", default="", help="Target board SSH IP/hostname for board operations (uses ADB if omitted)")
    ap.add_argument("--user", default="ubuntu", help="SSH username for board operations (default: ubuntu)")
    ap.add_argument("--ssh-key", default="", help="Optional SSH private key path for board operations")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB serial when multiple boards are attached")
    ap.add_argument("--sudo-pass", default="password", help="Board sudo password when ADB/SSH user is non-root (default: password)")
    args = ap.parse_args()

    if sys.version_info < (3, 10):
        raise SystemExit(f"ERROR: Python 3.10+ required (found {sys.version.split()[0]})")

    try:
        host_proxy = normalize_proxy_url(args.proxy or args.git_proxy)
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc
    if host_proxy and not args.check_only:
        try:
            verify_proxy_reachable(host_proxy)
        except RuntimeError as exc:
            raise SystemExit(f"ERROR: {exc}") from exc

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
        venv_status = ensure_venv(
            REPO_ROOT / ".venv",
            REPO_ROOT / "requirements.txt",
            check_only=args.check_only,
            proxy=host_proxy,
        )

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
                git_proxy=host_proxy,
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
                git_proxy=host_proxy,
            )
        )

    if not args.check_only and (not args.skip_kernel_repo or not args.skip_uboot_repo):
        ensure_host_git_repo(
            label="fastrpc-public",
            dest=REPO_ROOT / "rootfs" / "common" / "userspace-src" / "fastrpc-public",
            repo_url=FASTRPC_PUBLIC_REPO,
            commit=FASTRPC_PUBLIC_COMMIT,
            git_proxy=host_proxy,
        )
        if "fv04" in boards:
            ensure_host_git_repo(
                label="qcom-va-driver",
                dest=REPO_ROOT / "scratch" / "shared" / "qcom-va-driver",
                repo_url=QCOM_VA_DRIVER_REPO,
                git_proxy=host_proxy,
            )

    board_prep: dict[str, Any] | None = None
    if args.prepare_board or args.clean_board_buildroot:
        board_prep = prepare_target_board(
            buildroot_dir=args.buildroot_dir,
            buildroot_archive=args.buildroot_archive,
            buildroot_release_url=args.buildroot_release_url,
            from_ubuntu_base=args.from_ubuntu_base,
            ubuntu_base_tar=args.ubuntu_base_tar,
            clean_buildroot=args.clean_board_buildroot,
            host=args.host,
            user=args.user,
            ssh_key=args.ssh_key,
            adb_serial=args.adb_serial,
            sudo_pass=args.sudo_pass,
            check_only=args.check_only,
            proxy=host_proxy,
        )

    exported_buildroot: dict[str, Any] | None = None
    if args.export_buildroot and not args.check_only:
        exported_buildroot = export_board_buildroot(
            buildroot_dir=args.buildroot_dir,
            out_archive=Path(args.export_buildroot),
            host=args.host,
            user=args.user,
            ssh_key=args.ssh_key,
            adb_serial=args.adb_serial,
            sudo_pass=args.sudo_pass,
        )

    warnings: list[str] = []
    for tname in ("adb", "fastboot"):
        if not host_tools[tname]:
            warnings.append(f"`{tname}` not found in PATH (needed for USB debugging / `fastboot boot`).")
    if os.name == "nt" and (not host_tools["qsaharaserver"] or not host_tools["fh_loader"]):
        warnings.append("Qualcomm QPST (`QSaharaServer.exe` / `fh_loader.exe`) not found (needed for 9008 flashing).")

    report: dict[str, Any] = {
        "mode": "check-only" if args.check_only else "setup",
        "boards": list(boards),
        "host_proxy": host_proxy or None,
        "host_tools": host_tools,
        "venv": venv_status,
        "subrepositories": subrepos,
        "board_build_env": board_prep,
        "warnings": warnings,
    }
    if exported_buildroot is not None:
        report["exported_buildroot"] = exported_buildroot
    print(json.dumps(report, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

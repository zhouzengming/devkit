#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""One-command workspace & isolated target-board buildroot setup for DevKit (FV01, FV04 & RhinoPi-X1).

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
import concurrent.futures
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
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
TFA_QCOM_REPO = "https://github.com/qualcomm-linux/trusted-firmware-a.git"
TFA_QCOM_REF = "qcom-next-2.15-20261117"
TFA_QCOM_COMMIT = "87eef83095db7c2aabb4265e591209f8b3d17c3a"
OPTEE_QCOM_REPO = "https://github.com/qualcomm-linux/optee_os.git"
OPTEE_QCOM_REF = "qcom-next-4.11-20261116"
OPTEE_QCOM_COMMIT = "7fb170405a6958c03b77a887bfb3b14192624ca0"
QTISECLIB_SC7280_URL = "https://raw.githubusercontent.com/coreboot/qc_blobs/master/sc7280/qtiseclib/libqtisec.a"
QTISECLIB_SC7280_BYTES = 607578
QTISECLIB_SC7280_SHA256 = "6860dda0701c8709530608cc0e5a61b76484ae16cb673ba9a23510cf4b3d57bf"
BUILDROOT_ARCHIVE_NAME = "devkit-buildroot-ubuntu26.04-arm64.tar.gz"
DEFAULT_BUILDROOT_EXPORT_PATH = REPO_ROOT / "release" / "shared" / BUILDROOT_ARCHIVE_NAME
DEFAULT_BUILDROOT_RELEASE_URL = (
    f"https://github.com/zhouzengming/devkit/releases/latest/download/{BUILDROOT_ARCHIVE_NAME}"
)
DEFAULT_QAIRT_DROPIN_REL = "resources/shared/qairt"
QAIRT_ARCHIVE_SUFFIXES = (".tar.gz", ".tar.xz", ".tar.zst", ".tgz", ".txz", ".tar", ".zip")


def _natural_ver_sort_key(text: str) -> tuple[tuple[int, int | str], ...]:
    parts = re.split(r"(\d+)", text)
    return tuple((0, int(tok)) if tok.isdigit() else (1, tok.lower()) for tok in parts if tok)


def infer_qairt_version_label(path: Path) -> str:
    """Infer canonical QAIRT version string (e.g. '2.52.0.261104') from dirname/filename or sdk.yaml."""
    raw_name = path.name
    low_name = raw_name.lower()
    for suf in QAIRT_ARCHIVE_SUFFIXES:
        if low_name.endswith(suf):
            raw_name = raw_name[: len(raw_name) - len(suf)]
            break
    m_ver = re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9._-]+)?)", raw_name)
    if m_ver:
        ver_str = m_ver.group(1)
        for trail in ("_qairt", "-qairt", "_sdk", "-sdk"):
            if ver_str.lower().endswith(trail):
                ver_str = ver_str[: -len(trail)]
        return ver_str

    if path.is_dir():
        sdk_yaml = path / "sdk.yaml"
        if sdk_yaml.is_file():
            try:
                ver_val = ""
                bid_val = ""
                for ln in sdk_yaml.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m_v = re.match(r"^\s*version\s*:\s*['\"]?([0-9][0-9A-Za-z._-]*)['\"]?\s*$", ln)
                    if m_v:
                        ver_val = m_v.group(1)
                    m_b = re.match(r"^\s*build_id\s*:\s*['\"]?([0-9]{6,})['\"]?\s*$", ln)
                    if m_b:
                        bid_val = m_b.group(1)[:6]
                if ver_val:
                    return f"{ver_val}.{bid_val}" if (bid_val and ver_val.count(".") < 3) else ver_val
            except OSError:
                pass

    cleaned = re.sub(r"^(?:qairt[-_]?|v(?=\d))", "", raw_name, flags=re.IGNORECASE).strip("._- ")
    return cleaned or "default"


def discover_local_qairt_source(repo_root: Path = REPO_ROOT) -> Path | None:
    """Auto-discover the highest-version QAIRT SDK directory or archive placed under resources/shared/qairt/."""
    dropin = repo_root / DEFAULT_QAIRT_DROPIN_REL
    if not dropin.is_dir():
        return None
    if (dropin / "lib").is_dir() and (dropin / "bin").is_dir():
        return dropin.resolve()

    candidates: list[Path] = []
    scan_dirs = [dropin]
    nested_qairt = dropin / "qairt"
    if nested_qairt.is_dir() and not (nested_qairt / "lib").is_dir():
        scan_dirs.append(nested_qairt)

    for sdir in scan_dirs:
        try:
            entries = list(sdir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                if (entry / "lib").is_dir() and (entry / "bin").is_dir():
                    candidates.append(entry.resolve())
            elif entry.is_file():
                low = entry.name.lower()
                if any(low.endswith(suf) for suf in QAIRT_ARCHIVE_SUFFIXES):
                    try:
                        if entry.stat().st_size > 1024:
                            candidates.append(entry.resolve())
                    except OSError:
                        pass

    if not candidates:
        return None
    candidates.sort(key=lambda p: (_natural_ver_sort_key(infer_qairt_version_label(p)), 1 if p.is_dir() else 0))
    return candidates[-1]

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
    with subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.PIPE if input_bytes is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            out_b, err_b = proc.communicate(input=input_bytes, timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                )
            else:
                proc.kill()
            try:
                out_b, err_b = proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                out_b, err_b = b"", b""
            raise subprocess.TimeoutExpired(cmd, timeout, output=out_b, stderr=err_b)
        rc = proc.returncode if proc.returncode is not None else -1
    res = subprocess.CompletedProcess(cmd, rc, out_b, err_b)
    if check and res.returncode != 0:
        out = (res.stdout + b"\n" + res.stderr).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n{out}")
    return res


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


@dataclass(frozen=True)
class EndpointProbeSpec:
    host: str
    url: str
    range_bytes: int = 0
    required: bool = False
    aliases: tuple[str, ...] = ()
    user_agent: str = "DevKit/1.0"


@dataclass
class EndpointProbeResult:
    ok: bool
    http_code: int = 0
    ttfb_ms: int = 0
    total_ms: int = 0
    bytes_dl: int = 0
    kib_s: float = 0.0
    error: str = ""

    def summary_str(self, *, has_range: bool) -> str:
        if not self.ok:
            return f"FAIL ({self.error or 'unreachable'})"
        if has_range or self.kib_s >= 64.0:
            return f"OK ({self.total_ms}ms, {self.kib_s:.0f} KiB/s)"
        return f"OK ({self.total_ms}ms)"


def probe_endpoint_once(
    url: str,
    *,
    via_proxy: str,
    range_bytes: int = 0,
    user_agent: str = "DevKit/1.0",
    connect_timeout: float = 0.0,
    max_time: float = 0.0,
    extra_headers: tuple[str, ...] = (),
) -> EndpointProbeResult:
    """Measure single-endpoint reachability, latency, and throughput sequentially without ambient proxy interference."""
    using_px = bool(via_proxy and via_proxy != "direct")
    if connect_timeout <= 0.0:
        connect_timeout = 4.5 if using_px else 2.0
    if max_time <= 0.0:
        max_time = 8.0 if using_px else 3.8
    curl_bin = shutil.which("curl")
    if curl_bin:
        px_args = ["--noproxy", "*"] if (not via_proxy or via_proxy == "direct") else ["-x", via_proxy]
        cmd = [
            curl_bin,
            "-fsSL",
            *px_args,
            "-A",
            user_agent,
            "--connect-timeout",
            f"{connect_timeout:.1f}",
            "--max-time",
            f"{max_time:.1f}",
        ]
        if range_bytes > 0:
            cmd.extend(["-r", f"0-{range_bytes - 1}"])
        for hdr in extra_headers:
            cmd.extend(["-H", hdr])
        cmd.extend([
            "-o",
            os.devnull,
            "-w",
            "%{http_code} %{time_starttransfer} %{time_total} %{size_download} %{speed_download}",
            url,
        ])
        t_curl0 = time.monotonic()
        try:
            proc = run_cmd(cmd, timeout=max_time + 3.0, check=False)
        except subprocess.TimeoutExpired:
            return EndpointProbeResult(
                ok=False,
                total_ms=max(1, int((time.monotonic() - t_curl0) * 1000.0)),
                error="timeout",
            )
        except OSError:
            return EndpointProbeResult(
                ok=False,
                total_ms=max(1, int((time.monotonic() - t_curl0) * 1000.0)),
                error="conn_err",
            )
        parts = proc.stdout.decode("utf-8", errors="ignore").strip().split()
        http_code = int(parts[0]) if (parts and parts[0].isdigit()) else 0
        ttfb_ms = int(float(parts[1]) * 1000.0) if len(parts) >= 2 else 0
        total_ms = int(float(parts[2]) * 1000.0) if len(parts) >= 3 else 0
        bytes_dl = int(float(parts[3])) if len(parts) >= 4 else 0
        spd_bps = float(parts[4]) if len(parts) >= 5 else 0.0
        if proc.returncode == 0 and 200 <= http_code < 400 and bytes_dl > 0:
            return EndpointProbeResult(
                ok=True,
                http_code=http_code,
                ttfb_ms=ttfb_ms,
                total_ms=max(1, total_ms),
                bytes_dl=bytes_dl,
                kib_s=round(spd_bps / 1024.0, 1),
            )
        rc_map = {6: "dns_fail", 7: "conn_refused", 22: f"http_{http_code or 'err'}", 28: "timeout", 35: "tls_err", 56: "conn_reset"}
        reason = rc_map.get(proc.returncode, f"curl_{proc.returncode}")
        return EndpointProbeResult(ok=False, http_code=http_code, total_ms=total_ms, error=reason)

    # Pure-stdlib fallback when curl is unavailable (supports direct and HTTP(S) proxies)
    if via_proxy and via_proxy != "direct" and via_proxy.startswith("socks"):
        return EndpointProbeResult(ok=False, error="no_curl_for_socks")
    headers = {"User-Agent": user_agent}
    if range_bytes > 0:
        headers["Range"] = f"bytes=0-{range_bytes - 1}"
    for hdr in extra_headers:
        if ":" in hdr:
            hk, hv = hdr.split(":", 1)
            headers[hk.strip()] = hv.strip()
    req = urllib.request.Request(url, headers=headers)
    t0 = time.monotonic()
    try:
        px_arg = "direct" if (not via_proxy or via_proxy == "direct") else via_proxy
        with open_url_with_proxy(req, proxy=px_arg, timeout=max_time) as resp:
            t_ttfb = time.monotonic() - t0
            body = resp.read(range_bytes if range_bytes > 0 else 262144)
            dt = max(0.001, time.monotonic() - t0)
            code = int(getattr(resp, "status", 200))
            return EndpointProbeResult(
                ok=(200 <= code < 400 and len(body) > 0),
                http_code=code,
                ttfb_ms=int(t_ttfb * 1000.0),
                total_ms=max(1, int(dt * 1000.0)),
                bytes_dl=len(body),
                kib_s=round((len(body) / 1024.0) / dt, 1),
            )
    except urllib.error.HTTPError as exc:
        return EndpointProbeResult(ok=False, http_code=exc.code, error=f"http_{exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        msg = str(getattr(exc, "reason", exc)).lower()
        reason = "timeout" if "timed out" in msg else "conn_err"
        return EndpointProbeResult(ok=False, error=reason)


DOMESTIC_DIRECT_SUFFIXES = (
    ".cn",
    "aliyun.com",
    "aliyuncs.com",
    "tsinghua.edu.cn",
    "ustc.edu.cn",
    "bfsu.edu.cn",
    "tencent.com",
    "huaweicloud.com",
)


def is_domestic_mirror_host(host: str) -> bool:
    low = host.lower().strip().rstrip(".")
    return any(low == s.lstrip(".") or low.endswith(s) for s in DOMESTIC_DIRECT_SUFFIXES)


def _select_endpoint_route(
    *,
    host: str = "",
    direct_res: EndpointProbeResult | None,
    proxy_res: EndpointProbeResult | None,
    configured_proxy: str,
    proxy_mode: str,
    has_range: bool,
) -> str:
    has_proxy = bool(configured_proxy and configured_proxy != "direct")
    if proxy_mode == "off" or not has_proxy:
        return "direct" if (direct_res and direct_res.ok) else "unreachable"
    if proxy_mode == "force":
        return configured_proxy if (proxy_res and proxy_res.ok) else "unreachable"

    d_ok = bool(direct_res and direct_res.ok)
    p_ok = bool(proxy_res and proxy_res.ok)
    if d_ok and not p_ok:
        return "direct"
    if p_ok and not d_ok:
        return configured_proxy
    if not d_ok and not p_ok:
        return "unreachable"

    assert direct_res is not None and proxy_res is not None
    if is_domestic_mirror_host(host):
        # Never waste proxy quota/hops on domestic mirrors when direct is healthy
        if has_range and direct_res.kib_s >= 384.0:
            return "direct"
        if not has_range and direct_res.total_ms <= 2000:
            return "direct"
    if has_range:
        # Prefer direct when its uncontended throughput is >= 512 KiB/s and at least 85% of proxy speed
        if direct_res.kib_s >= max(512.0, proxy_res.kib_s * 0.85):
            return "direct"
        return configured_proxy
    if direct_res.total_ms <= int(proxy_res.total_ms * 1.15) + 80:
        return "direct"
    return configured_proxy


class EndpointProxyRouter:
    """Per-endpoint direct-vs-proxy routing table populated via sequential startup probing."""

    ENV_KEY = "DEVKIT_ENDPOINT_ROUTES"

    def __init__(
        self,
        *,
        configured_proxy: str = "",
        proxy_mode: str = "auto",
        proxy_reachable: bool = False,
        proxy_source: str = "none",
    ) -> None:
        self.configured_proxy = configured_proxy if configured_proxy != "direct" else ""
        self.proxy_mode = proxy_mode
        self.proxy_reachable = proxy_reachable
        self.proxy_source = proxy_source
        self.routes: dict[str, str] = {}
        self.records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    @property
    def has_working_proxy(self) -> bool:
        return bool(self.configured_proxy and self.proxy_reachable and self.proxy_mode != "off")

    def lookup_host(self, host: str) -> str | None:
        low = host.lower().strip().rstrip(".")
        if not low:
            return None
        with self._lock:
            if low in self.routes:
                return self.routes[low]
            for dom, route in self.routes.items():
                if low.endswith("." + dom):
                    return route
        return None

    def set_host_route(self, host: str, route: str, aliases: tuple[str, ...] = ()) -> None:
        with self._lock:
            for h in (host, *aliases):
                cl = h.lower().strip().rstrip(".")
                if cl:
                    self.routes[cl] = route
            os.environ[self.ENV_KEY] = self._serialize_unlocked()

    def proxy_for_host(self, host: str, fallback: str = "") -> str:
        if self.proxy_mode == "off":
            return "direct"
        if self.proxy_mode == "force" and self.has_working_proxy:
            return self.configured_proxy
        hit = self.lookup_host(host)
        if hit and hit != "unreachable":
            return hit
        if fallback:
            norm_fb = normalize_proxy_url(fallback)
            if norm_fb == "direct" or not self.configured_proxy:
                return norm_fb
            if self.has_working_proxy:
                return norm_fb
            return "direct"
        if self.has_working_proxy:
            return self.configured_proxy
        return "direct"

    def proxy_for_url(self, url: str, fallback: str = "") -> str:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        return self.proxy_for_host(host, fallback=fallback)

    def alternate_route_for(self, primary_route: str) -> str:
        """Return an alternate route (`'direct'` <-> `configured_proxy`) when both paths are viable candidates."""
        if self.proxy_mode in ("force", "off"):
            return ""
        if primary_route == "direct" and self.has_working_proxy:
            return self.configured_proxy
        if primary_route and primary_route != "direct":
            return "direct"
        return ""

    def probe_and_cache_url(
        self,
        url: str,
        *,
        range_bytes: int = 1048576,
        aliases: tuple[str, ...] = (),
        user_agent: str = "DevKit/1.0",
    ) -> str:
        """Sequentially probe an unseen endpoint URL on first encounter and cache its route."""
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
        if not host:
            return "direct"
        existing = self.lookup_host(host)
        if existing and existing != "unreachable":
            return existing
        if self.proxy_mode == "off" or not self.has_working_proxy:
            self.set_host_route(host, "direct", aliases=aliases)
            return "direct"
        if self.proxy_mode == "force":
            self.set_host_route(host, self.configured_proxy, aliases=aliases)
            return self.configured_proxy

        # Serialize dynamic probes under lock so two threads never compete for bandwidth during speed measurement
        with self._lock:
            if host in self.routes and self.routes[host] != "unreachable":
                return self.routes[host]
            d_res = probe_endpoint_once(url, via_proxy="direct", range_bytes=range_bytes, user_agent=user_agent)
            p_res = probe_endpoint_once(url, via_proxy=self.configured_proxy, range_bytes=range_bytes, user_agent=user_agent)
            chosen = _select_endpoint_route(
                host=host,
                direct_res=d_res,
                proxy_res=p_res,
                configured_proxy=self.configured_proxy,
                proxy_mode=self.proxy_mode,
                has_range=(range_bytes >= 131072),
            )
            eff = "direct" if chosen in ("direct", "unreachable") else chosen
            for h in (host, *aliases):
                cl = h.lower().strip().rstrip(".")
                if cl:
                    self.routes[cl] = eff
            lbl = "direct" if eff == "direct" else "proxy"
            print(
                f"[net] Endpoint probe {host:<34} "
                f"direct: {d_res.summary_str(has_range=range_bytes >= 131072):<26} | "
                f"proxy: {p_res.summary_str(has_range=range_bytes >= 131072):<26} -> {lbl}",
                flush=True,
            )
            os.environ[self.ENV_KEY] = self._serialize_unlocked()
            return eff

    def _serialize_unlocked(self) -> str:
        return json.dumps(
            {
                "configured_proxy": self.configured_proxy,
                "proxy_mode": self.proxy_mode,
                "proxy_reachable": self.proxy_reachable,
                "proxy_source": self.proxy_source,
                "routes": self.routes,
            },
            separators=(",", ":"),
        )

    def to_report_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configured_proxy": self.configured_proxy or None,
                "proxy_source": self.proxy_source,
                "proxy_mode": self.proxy_mode,
                "proxy_port_reachable": self.proxy_reachable if self.configured_proxy else None,
                "routes": {k: ("direct" if v == "direct" else f"proxy ({v})" if v != "unreachable" else v) for k, v in sorted(self.routes.items())},
            }

    @classmethod
    def from_env(cls) -> EndpointProxyRouter | None:
        raw = os.environ.get(cls.ENV_KEY, "").strip()
        if not raw:
            return None
        try:
            obj = json.loads(raw)
            inst = cls(
                configured_proxy=str(obj.get("configured_proxy", "")),
                proxy_mode=str(obj.get("proxy_mode", "auto")),
                proxy_reachable=bool(obj.get("proxy_reachable", False)),
                proxy_source=str(obj.get("proxy_source", "inherited")),
            )
            routes = obj.get("routes", {})
            if isinstance(routes, dict):
                inst.routes = {str(k).lower(): str(v) for k, v in routes.items()}
            return inst
        except (ValueError, TypeError, KeyError):
            return None


_ACTIVE_PROXY_ROUTER: EndpointProxyRouter | None = EndpointProxyRouter.from_env()


def get_active_proxy_router() -> EndpointProxyRouter | None:
    return _ACTIVE_PROXY_ROUTER


def resolve_effective_proxy_for_url(url: str, proxy: str = "") -> str:
    norm_arg = normalize_proxy_url(proxy) if proxy else ""
    if norm_arg == "direct":
        return "direct"
    router = _ACTIVE_PROXY_ROUTER
    if router is not None:
        return router.proxy_for_url(url, fallback=norm_arg)
    return norm_arg


def _discover_raw_proxy_input(explicit_proxy: str, proxy_mode: str) -> tuple[str, str]:
    if proxy_mode == "off":
        return "direct", "cli:--proxy-mode=off"
    if explicit_proxy.strip():
        return explicit_proxy.strip(), "cli:--proxy"
    env_dk = os.environ.get("DEVKIT_PROXY", "").strip()
    if env_dk:
        return env_dk, "env:DEVKIT_PROXY"
    for ek in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        ev = os.environ.get(ek, "").strip()
        if ev:
            return ev, f"env:{ek}"
    return "", "none"


def run_network_preflight(
    *,
    explicit_proxy: str,
    proxy_mode: str = "auto",
    specs: list[EndpointProbeSpec],
) -> EndpointProxyRouter:
    """Run sequential (non-concurrent) direct-vs-proxy reachability & speed checks at script startup."""
    global _ACTIVE_PROXY_ROUTER

    raw_px, px_src = _discover_raw_proxy_input(explicit_proxy, proxy_mode)
    norm_px = normalize_proxy_url(raw_px) if raw_px else ""
    if norm_px == "direct":
        proxy_mode = "off"
        cfg_px = ""
    else:
        cfg_px = norm_px

    if proxy_mode == "force" and not cfg_px:
        raise RuntimeError("--proxy-mode force requires --proxy <port-or-url> (or HTTPS_PROXY / ALL_PROXY).")

    inherited = EndpointProxyRouter.from_env()
    if (
        inherited is not None
        and inherited.configured_proxy == cfg_px
        and inherited.proxy_mode == proxy_mode
        and all(inherited.lookup_host(sp.host) not in (None, "unreachable") for sp in specs)
    ):
        _ACTIVE_PROXY_ROUTER = inherited
        return inherited

    px_ok = False
    if cfg_px and proxy_mode != "off":
        try:
            verify_proxy_reachable(cfg_px, timeout=1.5)
            px_ok = True
        except RuntimeError as exc:
            if proxy_mode == "force":
                raise
            print(f"[net] WARNING: {exc} Falling back to direct connection checks.", flush=True)
            px_ok = False

    router = EndpointProxyRouter(
        configured_proxy=cfg_px,
        proxy_mode=proxy_mode,
        proxy_reachable=px_ok,
        proxy_source=px_src,
    )
    if inherited is not None and inherited.configured_proxy == cfg_px and inherited.proxy_mode == proxy_mode:
        router.routes.update(inherited.routes)

    specs_to_probe = [sp for sp in specs if router.lookup_host(sp.host) in (None, "unreachable")]
    if specs_to_probe:
        px_desc = f"{cfg_px} ({px_src})" if (cfg_px and px_ok) else ("unreachable" if cfg_px else "none")
        print(f"[net] Sequential endpoint preflight (proxy: {px_desc}, mode: {proxy_mode}):", flush=True)

        gh_tok = ""
        if any(sp.host == "api.github.com" for sp in specs_to_probe) and shutil.which("gh"):
            r_t = run_cmd(["gh", "auth", "token"], timeout=5.0, check=False)
            if r_t.returncode == 0:
                gh_tok = r_t.stdout.decode("utf-8", errors="ignore").strip()

        for sp in specs_to_probe:
            has_rng = sp.range_bytes >= 131072
            hdrs = (f"Authorization: Bearer {gh_tok}",) if (sp.host == "api.github.com" and gh_tok) else ()
            d_res: EndpointProbeResult | None = None
            p_res: EndpointProbeResult | None = None

            if proxy_mode != "force":
                d_res = probe_endpoint_once(
                    sp.url,
                    via_proxy="direct",
                    range_bytes=sp.range_bytes,
                    user_agent=sp.user_agent,
                    extra_headers=hdrs,
                )
            skip_domestic_px = (
                proxy_mode == "auto"
                and is_domestic_mirror_host(sp.host)
                and d_res is not None
                and d_res.ok
                and ((has_rng and d_res.kib_s >= 512.0) or (not has_rng and d_res.total_ms <= 1500))
            )
            if cfg_px and px_ok and proxy_mode != "off" and not skip_domestic_px:
                p_res = probe_endpoint_once(
                    sp.url,
                    via_proxy=cfg_px,
                    range_bytes=sp.range_bytes,
                    user_agent=sp.user_agent,
                    extra_headers=hdrs,
                )

            chosen = _select_endpoint_route(
                host=sp.host,
                direct_res=d_res,
                proxy_res=p_res,
                configured_proxy=cfg_px,
                proxy_mode=proxy_mode,
                has_range=has_rng,
            )
            router.set_host_route(sp.host, chosen, aliases=sp.aliases)
            d_txt = d_res.summary_str(has_range=has_rng) if d_res is not None else "SKIP (force)"
            lbl = "direct" if chosen == "direct" else ("UNREACHABLE" if chosen == "unreachable" else "proxy")
            if p_res is not None:
                p_txt = p_res.summary_str(has_range=has_rng)
                print(f"      {sp.host:<28} direct: {d_txt:<26} | proxy: {p_txt:<26} -> {lbl}", flush=True)
            elif skip_domestic_px and cfg_px and px_ok:
                p_txt = "SKIP (domestic direct)"
                print(f"      {sp.host:<28} direct: {d_txt:<26} | proxy: {p_txt:<26} -> {lbl}", flush=True)
            else:
                p_txt = None
                print(f"      {sp.host:<28} direct: {d_txt:<26} -> {lbl}", flush=True)
            router.records.append(
                {
                    "host": sp.host,
                    "required": sp.required,
                    "direct": d_txt,
                    "proxy": p_txt,
                    "selected": chosen,
                }
            )

    failed_req = [sp.host for sp in specs if sp.required and router.lookup_host(sp.host) == "unreachable"]
    if failed_req:
        joined = ", ".join(failed_req)
        if not cfg_px:
            raise RuntimeError(
                f"Required endpoint(s) unreachable via direct connection: {joined}. "
                "Pass --proxy <port-or-url> (e.g. --proxy 10808 or --proxy 7890)."
            )
        if not px_ok:
            raise RuntimeError(
                f"Configured proxy {cfg_px} is not listening AND direct connection failed for required endpoint(s): {joined}."
            )
        raise RuntimeError(
            f"Required endpoint(s) unreachable via both direct connection and proxy ({cfg_px}): {joined}."
        )

    os.environ[EndpointProxyRouter.ENV_KEY] = router._serialize_unlocked()
    _ACTIVE_PROXY_ROUTER = router
    return router


def open_url_with_proxy(req: urllib.request.Request, *, proxy: str = "", timeout: float = 30.0):
    if proxy == "direct":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    if proxy and proxy.startswith(("http://", "https://")):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_bytes_with_proxy(url: str, *, proxy: str = "", timeout: float = 45.0) -> bytes:
    """Fetch raw bytes over HTTP(S), honoring per-endpoint routing, explicit HTTP(S)/SOCKS5 proxy, or `'direct'`."""
    router = _ACTIVE_PROXY_ROUTER
    url_host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if router is not None and proxy != "direct" and router.lookup_host(url_host) is None:
        norm = router.probe_and_cache_url(url, range_bytes=262144)
    else:
        norm = resolve_effective_proxy_for_url(url, proxy)
    alt = router.alternate_route_for(norm) if (router is not None and proxy != "direct") else ""
    routes = [norm, *([alt] if alt and alt != norm else [])]
    curl_bin = shutil.which("curl")
    last_exc: Exception | None = None
    for rt in routes:
        try:
            if rt.startswith("socks") or (rt == "direct" and curl_bin) or (rt and curl_bin):
                if not curl_bin:
                    raise RuntimeError(f"SOCKS proxy {rt!r} requested, but `curl` is not installed in PATH.")
                px_args = ["--noproxy", "*"] if (not rt or rt == "direct") else ["-x", rt]
                proc = run_cmd(
                    [curl_bin, "-fsSL", *px_args, "--max-time", str(max(5, int(timeout))), url],
                    timeout=timeout + 10.0,
                    check=True,
                )
                return proc.stdout
            req = urllib.request.Request(url, headers={"User-Agent": "DevKit/1.0"})
            with open_url_with_proxy(req, proxy=rt, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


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
        eff_pip_proxy = resolve_effective_proxy_for_url("https://pypi.org/simple/pip/", proxy)
        # Standard venv `pip` lacks PySocks; strip `socks*` (or all proxy vars when proxy=='direct'/explicit)
        pip_env = dict(os.environ)
        for k in list(pip_env.keys()):
            if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                if eff_pip_proxy or pip_env[k].strip().lower().startswith("socks"):
                    pip_env.pop(k, None)
        pip_cmd = [str(vpy), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
        if eff_pip_proxy and eff_pip_proxy != "direct" and eff_pip_proxy.startswith(("http://", "https://")):
            pip_cmd.extend(["--proxy", eff_pip_proxy])
        elif eff_pip_proxy and eff_pip_proxy.startswith("socks"):
            parts_p = urllib.parse.urlsplit(eff_pip_proxy)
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


_HOST_NET_SEMAPHORE = threading.Semaphore(3)
_GIT_WIN_OPENSSL_LOCK = threading.Lock()
_GIT_WIN_OPENSSL_ARGS: list[str] | None = None


def _git_ssl_backend_args() -> list[str]:
    """Prefer Git for Windows OpenSSL backend over SChannel to avoid `missing close_notify` drops on long packs."""
    global _GIT_WIN_OPENSSL_ARGS
    if os.name != "nt":
        return []
    with _GIT_WIN_OPENSSL_LOCK:
        if _GIT_WIN_OPENSSL_ARGS is None:
            r = run_cmd(["git", "-c", "http.sslBackend=openssl", "version"], timeout=5.0, check=False)
            _GIT_WIN_OPENSSL_ARGS = ["-c", "http.sslBackend=openssl"] if r.returncode == 0 else []
        return list(_GIT_WIN_OPENSSL_ARGS)


def _git_proxy_prefix(git_proxy: str) -> list[str]:
    base_args = [
        *_git_ssl_backend_args(),
        "-c",
        "http.lowSpeedLimit=1",
        "-c",
        "http.lowSpeedTime=90",
    ]
    if not git_proxy:
        return ["git", *base_args]
    if git_proxy == "direct":
        return ["git", *base_args, "-c", "http.proxy=", "-c", "https.proxy="]
    return ["git", *base_args, "-c", f"http.proxy={git_proxy}", "-c", f"https.proxy={git_proxy}"]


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
    eff_git_proxy = resolve_effective_proxy_for_url(repo_url, git_proxy)
    git_prefix = _git_proxy_prefix(eff_git_proxy)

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
        else:
            for lk in ("shallow.lock", "index.lock"):
                (git_dir / lk).unlink(missing_ok=True)

        run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
        run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)
        if os.name == "nt":
            run_cmd(["git", "-C", str(dest), "config", "core.symlinks", "false"], timeout=10.0, check=True)

        r_rem = run_cmd(["git", "-C", str(dest), "remote", "get-url", "origin"], timeout=10.0, check=False)
        if r_rem.returncode == 0:
            run_cmd(["git", "-C", str(dest), "remote", "set-url", "origin", repo_url], timeout=10.0, check=True)
        else:
            run_cmd(["git", "-C", str(dest), "remote", "add", "origin", repo_url], timeout=10.0, check=True)

        router = _ACTIVE_PROXY_ROUTER
        repo_host = (urllib.parse.urlsplit(repo_url).hostname or "").lower()
        alt_git_proxy = router.alternate_route_for(eff_git_proxy) if (router is not None and git_proxy != "direct") else ""
        switched_route = False

        def _build_fetch_cmd(px_prefix: list[str]) -> list[str]:
            cmd_f = [*px_prefix, "-C", str(dest), "fetch", "--progress", "--prune"]
            if not full_clone:
                cmd_f.extend(["--depth", "1"])
            cmd_f.extend(["origin", branch])
            return cmd_f

        fetch_cmd = _build_fetch_cmd(git_prefix)
        for attempt in range(1, 4):
            try:
                with _HOST_NET_SEMAPHORE:
                    run_cmd(fetch_cmd, cwd=REPO_ROOT, timeout=900.0, check=True)
                break
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                if attempt >= 3:
                    raise
                for lk in ("shallow.lock", "index.lock"):
                    (git_dir / lk).unlink(missing_ok=True)
                if not switched_route and alt_git_proxy and alt_git_proxy != eff_git_proxy:
                    eff_git_proxy = alt_git_proxy
                    git_prefix = _git_proxy_prefix(eff_git_proxy)
                    fetch_cmd = _build_fetch_cmd(git_prefix)
                    switched_route = True
                    if router is not None and repo_host:
                        router.set_host_route(repo_host, eff_git_proxy)
                    via_lbl = "direct" if eff_git_proxy == "direct" else f"proxy {eff_git_proxy}"
                    print(f"[repo] [fallback] Switching {label} ({repo_host}) route to {via_lbl} after stall/error ...", flush=True)
                wait_s = 2.0 * attempt
                print(f"[repo] [retry {attempt}/3] Transient fetch error on {label}, retrying in {wait_s:.0f}s ...\n{exc}", flush=True)
                time.sleep(wait_s)
        run_cmd(["git", "-C", str(dest), "checkout", "-f", "-B", branch, "FETCH_HEAD"], timeout=180.0, check=True)
    else:
        if update_existing:
            print(f"[repo] Fetching latest updates for {rel} ...", flush=True)
            for lk in ("shallow.lock", "index.lock"):
                (git_dir / lk).unlink(missing_ok=True)
            try:
                with _HOST_NET_SEMAPHORE:
                    run_cmd([*git_prefix, "-C", str(dest), "fetch", "--progress", "--prune", "origin", branch], timeout=300.0, check=True)
            except (RuntimeError, subprocess.TimeoutExpired):
                router = _ACTIVE_PROXY_ROUTER
                alt_git_proxy = router.alternate_route_for(eff_git_proxy) if (router is not None and git_proxy != "direct") else ""
                if not alt_git_proxy or alt_git_proxy == eff_git_proxy:
                    raise
                for lk in ("shallow.lock", "index.lock"):
                    (git_dir / lk).unlink(missing_ok=True)
                eff_git_proxy = alt_git_proxy
                git_prefix = _git_proxy_prefix(eff_git_proxy)
                with _HOST_NET_SEMAPHORE:
                    run_cmd([*git_prefix, "-C", str(dest), "fetch", "--progress", "--prune", "origin", branch], timeout=300.0, check=True)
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


def _rmtree_force(target: Path) -> None:
    """Remove a directory tree even when Git packfiles are marked read-only on Windows."""
    if not target.exists() and not target.is_symlink():
        return

    def _clear_readonly(func: Any, path_str: str, _exc: Any) -> None:
        try:
            os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
            func(path_str)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_clear_readonly)
    else:
        shutil.rmtree(target, onerror=_clear_readonly)


def ensure_host_git_repo(
    *,
    label: str,
    dest: Path,
    repo_url: str,
    branch: str = "",
    commit: str = "",
    git_proxy: str = "",
) -> Path:
    """Clone or verify a lightweight helper repository on the host PC (using per-endpoint route or host Git proxy)."""
    eff_git_proxy = resolve_effective_proxy_for_url(repo_url, git_proxy)
    git_prefix = _git_proxy_prefix(eff_git_proxy)

    if not _subrepo_ready(dest):
        ref_desc = f" @ {branch}" if branch else ""
        rel_disp = dest.relative_to(REPO_ROOT).as_posix() if dest.is_relative_to(REPO_ROOT) else str(dest)
        print(f"[repo] Fetching source {label} ({repo_url}{ref_desc}) -> {rel_disp} ...", flush=True)
        _rmtree_force(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        router = _ACTIVE_PROXY_ROUTER
        repo_host = (urllib.parse.urlsplit(repo_url).hostname or "").lower()
        alt_git_proxy = router.alternate_route_for(eff_git_proxy) if (router is not None and git_proxy != "direct") else ""
        switched_route = False

        def _build_clone_cmd(px_prefix: list[str]) -> list[str]:
            cmd_c = [*px_prefix, "-c", "core.autocrlf=false", "-c", "core.eol=lf"]
            if os.name == "nt":
                cmd_c.extend(["-c", "core.symlinks=false"])
            cmd_c.extend(["clone", "-q"])
            if branch:
                cmd_c.extend(["--depth", "1", "--branch", branch])
            elif commit:
                cmd_c.extend(["--filter=blob:none", "--no-checkout"])
            else:
                cmd_c.extend(["--depth", "1"])
            cmd_c.extend([repo_url, str(dest)])
            return cmd_c

        clone_cmd = _build_clone_cmd(git_prefix)
        for attempt in range(1, 4):
            if attempt > 1:
                _rmtree_force(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                with _HOST_NET_SEMAPHORE:
                    run_cmd(clone_cmd, cwd=REPO_ROOT, timeout=300.0, check=True)
                break
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                if attempt >= 3:
                    raise
                if not switched_route and alt_git_proxy and alt_git_proxy != eff_git_proxy:
                    eff_git_proxy = alt_git_proxy
                    git_prefix = _git_proxy_prefix(eff_git_proxy)
                    clone_cmd = _build_clone_cmd(git_prefix)
                    switched_route = True
                    if router is not None and repo_host:
                        router.set_host_route(repo_host, eff_git_proxy)
                    via_lbl = "direct" if eff_git_proxy == "direct" else f"proxy {eff_git_proxy}"
                    print(f"[repo] [fallback] Switching {label} ({repo_host}) route to {via_lbl} after stall/error ...", flush=True)
                wait_s = 2.0 * attempt
                print(f"[repo] [retry {attempt}/3] Transient clone error on {label}, retrying in {wait_s:.0f}s ...\n{exc}", flush=True)
                time.sleep(wait_s)
        run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
        run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)

    run_cmd(["git", "-C", str(dest), "config", "core.autocrlf", "false"], timeout=10.0, check=True)
    run_cmd(["git", "-C", str(dest), "config", "core.eol", "lf"], timeout=10.0, check=True)

    if commit:
        cur = run_cmd(["git", "-C", str(dest), "rev-parse", "HEAD"], timeout=10.0, check=True).stdout.decode("utf-8", errors="ignore").strip()
        if not cur.startswith(commit):
            if branch:
                run_cmd(
                    [*git_prefix, "-C", str(dest), "fetch", "-q", "--depth", "1", "origin", f"refs/tags/{branch}:refs/tags/{branch}"],
                    timeout=180.0,
                    check=False,
                )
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
    # Allow stock Qualcomm FunctionFS / usb.service ~1.2s to finish its USB unbind/rebind cycle
    time.sleep(1.2)
    run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=20.0, check=False)
    stable_ok = 0
    for _ in range(12):
        r_chk = run_cmd(["adb", "-s", serial, "shell", "id -u"], timeout=10.0, check=False)
        if r_chk.returncode == 0 and r_chk.stdout.decode("utf-8", errors="ignore").strip() == "0":
            stable_ok += 1
            if stable_ok >= 2:
                return True
            time.sleep(0.6)
        else:
            stable_ok = 0
            time.sleep(0.8)
            run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=15.0, check=False)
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
    remote_sh = f"/tmp/.dk_setup_{os.getpid()}.sh"
    exec_line = (
        f"timeout {timeout_s}s sh -c "
        + shlex.quote(
            "if [ \"$(id -u)\" = \"0\" ]; then bash " + remote_sh + "; rc=$?; "
            f"else (sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); "
            f"sudo -n bash {remote_sh}; rc=$?; fi; rm -f {remote_sh}; printf '\\n__DK_RC__:%s\\n' \"$rc\"; exit $rc"
        )
    )

    last_err = ""
    for attempt in range(3):
        ensure_adb_root(serial)
        with tempfile.TemporaryDirectory(prefix="dk-setup-") as tdir:
            lsh = Path(tdir) / "setup.sh"
            lsh.write_bytes(script.encode("utf-8"))
            r_push = run_cmd(["adb", "-s", serial, "push", str(lsh), remote_sh], timeout=30.0, check=False)
            if r_push.returncode != 0:
                b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
                r_b64 = run_cmd(
                    ["adb", "-s", serial, "shell", f"printf %s {b64} | base64 -d > {remote_sh}"],
                    timeout=30.0,
                    check=False,
                )
                if r_b64.returncode != 0:
                    last_err = (r_b64.stdout + b"\n" + r_b64.stderr).decode("utf-8", errors="replace").strip()
                    if attempt < 2:
                        time.sleep(1.5)
                        run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=20.0, check=False)
                        continue
                    raise RuntimeError(f"Failed staging script to adb:{serial}: {last_err}")

        proc = run_cmd(["adb", "-s", serial, "shell", exec_line], timeout=float(timeout_s + 30), check=False)
        out_txt = proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
        err_txt = proc.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n")
        m_rc = re.findall(r"__DK_RC__:(\d+)", out_txt)
        if m_rc:
            remote_rc = int(m_rc[-1])
            out_txt = re.sub(r"\n?__DK_RC__:\d+\n?", "\n", out_txt)
            if remote_rc != 0:
                raise RuntimeError(f"Remote board script failed on adb:{serial} (rc={remote_rc}):\n{out_txt[-4000:].strip()}")
            return f"adb:{serial}", out_txt

        if proc.returncode == 0:
            return f"adb:{serial}", out_txt

        # No __DK_RC__ sentinel + non-zero adb returncode => transient USB/adbd disconnect mid-command
        last_err = f"rc={proc.returncode}\n{out_txt}\n{err_txt}".strip()
        if attempt < 2:
            time.sleep(1.5)
            run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=25.0, check=False)
            continue
        raise RuntimeError(f"ADB command transport failed on adb:{serial} after 3 attempts ({last_err})")

    raise RuntimeError(f"ADB command failed on adb:{serial}: {last_err}")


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
    for attempt in range(3):
        ensure_adb_root(serial)
        r_mk = run_cmd(["adb", "-s", serial, "shell", f"mkdir -p {shlex.quote(parent)}"], timeout=20.0, check=False)
        if r_mk.returncode == 0:
            r_up = run_cmd(["adb", "-s", serial, "push", str(local_path), remote_path], timeout=float(eff_timeout), check=False)
            if r_up.returncode == 0:
                return
            last_push_err = (r_up.stdout + b"\n" + r_up.stderr).decode("utf-8", errors="replace").strip()
        else:
            last_push_err = (r_mk.stdout + b"\n" + r_mk.stderr).decode("utf-8", errors="replace").strip()
        if attempt < 2:
            time.sleep(1.5)
            run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=25.0, check=False)
            continue
        raise RuntimeError(f"ADB push failed for {local_path} -> {remote_path} after 3 attempts:\n{last_push_err}")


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
    expected_sha = expected_sha256.strip().lower()
    if dst.is_file() and dst.stat().st_size >= min_bytes and expected_sha and sha256_file(dst) == expected_sha:
        return dst

    norm_proxy = resolve_effective_proxy_for_url(url, proxy)
    api_proxy = resolve_effective_proxy_for_url("https://api.github.com/rate_limit", proxy)
    base_dir_url = url.rsplit("/", 1)[0]
    fname = url.rsplit("/", 1)[-1]
    gh_match = re.match(r"^https://github\.com/([^/]+/[^/]+)/releases/latest/download/([^/?#]+)$", url)
    def _make_proxy_env(px: str) -> dict[str, str]:
        env_d = dict(os.environ)
        if px == "direct" or not px:
            if px == "direct":
                for k in list(env_d.keys()):
                    if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                        env_d.pop(k, None)
        else:
            env_d["HTTPS_PROXY"] = px
            env_d["HTTP_PROXY"] = px
            env_d["ALL_PROXY"] = px
        return env_d

    gh_env = _make_proxy_env(api_proxy)
    router_init = get_active_proxy_router()
    gh_dl_proxy = (
        router_init.configured_proxy
        if (router_init is not None and router_init.has_working_proxy)
        else (norm_proxy if (norm_proxy and norm_proxy != "direct") else api_proxy)
    )
    gh_dl_env = _make_proxy_env(gh_dl_proxy)

    used_gh_auth = False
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
                        env=gh_dl_env,
                        timeout=30,
                        check=False,
                    )
                    sfile = Path(tdir) / "SHA256SUMS.txt"
                    if r_sum.returncode == 0 and sfile.is_file():
                        used_gh_auth = True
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

    def _try_gh_authenticated_download(repo_slug: str, *, dl_timeout_cap: int) -> Path | None:
        curl_bin_gh = shutil.which("curl")
        cdn_url = ""
        if curl_bin_gh:
            for rel_px in dict.fromkeys([api_proxy, gh_dl_proxy]):
                try:
                    r_tok = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=False)
                    r_rel = subprocess.run(
                        ["gh", "api", f"repos/{repo_slug}/releases/latest"],
                        capture_output=True,
                        text=True,
                        env=_make_proxy_env(rel_px),
                        timeout=20,
                        check=False,
                    )
                    tok = r_tok.stdout.strip() if r_tok.returncode == 0 else ""
                    if tok and r_rel.returncode == 0:
                        rel_obj = json.loads(r_rel.stdout)
                        api_asset_url = next((str(a.get("url", "")) for a in rel_obj.get("assets", []) if a.get("name") == fname), "")
                        if api_asset_url:
                            red_px = ["--noproxy", "*"] if rel_px == "direct" else (["-x", rel_px] if rel_px else [])
                            r_red = subprocess.run(
                                [
                                    curl_bin_gh, "-fsS", *red_px,
                                    "-H", f"Authorization: Bearer {tok}",
                                    "-H", "Accept: application/octet-stream",
                                    "--connect-timeout", "8", "--max-time", "20",
                                    "-o", os.devnull, "-w", "%{redirect_url}",
                                    api_asset_url,
                                ],
                                capture_output=True, text=True, timeout=25, check=False,
                            )
                            if r_red.returncode == 0 and r_red.stdout.strip().startswith("https://"):
                                cdn_url = r_red.stdout.strip()
                                break
                except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                    cdn_url = ""

        eff_gh_dl_env = gh_dl_env
        if cdn_url and curl_bin_gh:
            cdn_disp = cdn_url.split("?", 1)[0]
            router = get_active_proxy_router()
            if router is not None:
                cdn_route = router.probe_and_cache_url(
                    cdn_url,
                    range_bytes=min(1048576, max(65536, min_bytes)),
                    aliases=("release-assets.githubusercontent.com", "objects.githubusercontent.com"),
                )
                alt_route = router.alternate_route_for(cdn_route)
            else:
                d_probe = probe_endpoint_once(cdn_url, via_proxy="direct", range_bytes=min(1048576, max(65536, min_bytes)))
                p_probe = (
                    probe_endpoint_once(cdn_url, via_proxy=norm_proxy, range_bytes=min(1048576, max(65536, min_bytes)))
                    if (norm_proxy and norm_proxy != "direct")
                    else None
                )
                cdn_route = _select_endpoint_route(
                    direct_res=d_probe,
                    proxy_res=p_probe,
                    configured_proxy=norm_proxy,
                    proxy_mode="auto",
                    has_range=True,
                )
                if cdn_route == "unreachable":
                    cdn_route = "direct"
                alt_route = norm_proxy if (cdn_route == "direct" and norm_proxy and norm_proxy != "direct") else ("direct" if cdn_route != "direct" else "")

            eff_gh_dl_env = _make_proxy_env(cdn_route if cdn_route != "direct" else gh_dl_proxy)
            route_candidates = [cdn_route, *([alt_route] if alt_route and alt_route != cdn_route else [])]
            for idx_rt, rt in enumerate(route_candidates):
                mode_direct = (rt == "direct" or not rt)
                px_args = ["--noproxy", "*"] if mode_direct else ["-x", rt]
                via_lbl = "direct CDN" if mode_direct else f"proxy {rt}"
                has_fallback = (idx_rt == 0 and len(route_candidates) > 1 and min_bytes >= 20 * 1024 * 1024)
                spd_lim = "262144" if has_fallback else "16384"
                spd_tm = "20" if has_fallback else "30"
                max_tries = 1 if has_fallback else 3
                print(f"[host] Downloading {fname} ({cdn_disp}) via {via_lbl} -> {dst} ...", flush=True)
                for attempt in range(1, max_tries + 1):
                    if mode_direct:
                        r_cdl = subprocess.run(
                            [curl_bin_gh, "-fL", "-C", "-", *px_args, "--speed-limit", spd_lim, "--speed-time", spd_tm, "--max-time", str(dl_timeout_cap), "-o", str(tmp_dst), cdn_url],
                            capture_output=True, timeout=dl_timeout_cap + 30, check=False,
                        )
                    else:
                        with _HOST_NET_SEMAPHORE:
                            r_cdl = subprocess.run(
                                [curl_bin_gh, "-fL", "-C", "-", *px_args, "--speed-limit", spd_lim, "--speed-time", spd_tm, "--max-time", str(dl_timeout_cap), "-o", str(tmp_dst), cdn_url],
                                capture_output=True, timeout=dl_timeout_cap + 30, check=False,
                            )
                    if r_cdl.returncode == 0 and tmp_dst.is_file() and tmp_dst.stat().st_size >= min_bytes:
                        return _finalize(tmp_dst)
                    if attempt < max_tries:
                        time.sleep(2.0 * attempt)

        for attempt in range(1, 4):
            with tempfile.TemporaryDirectory(prefix="dk-gh-dl-") as tdir:
                print(f"[host] Fetching {fname} from GitHub Releases ({repo_slug}) via gh CLI ...", flush=True)
                with _HOST_NET_SEMAPHORE:
                    r_gh = subprocess.run(
                        ["gh", "release", "download", "-R", repo_slug, "--pattern", fname, "--dir", tdir, "--clobber"],
                        capture_output=True,
                        text=True,
                        env=eff_gh_dl_env,
                        timeout=dl_timeout_cap,
                        check=False,
                    )
                gh_file = Path(tdir) / fname
                if r_gh.returncode == 0 and gh_file.is_file():
                    shutil.copy2(gh_file, tmp_dst)
                    return _finalize(tmp_dst)
            if attempt < 3:
                time.sleep(2.0 * attempt)
        return None

    if used_gh_auth and gh_match and shutil.which("gh"):
        gh_hit = _try_gh_authenticated_download(gh_match.group(1), dl_timeout_cap=max(int(timeout_s), 1200))
        if gh_hit is not None:
            return gh_hit

    curl_bin = shutil.which("curl")
    if curl_bin and norm_proxy:
        router = get_active_proxy_router()
        url_host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if router is not None and not gh_match and router.lookup_host(url_host) is None:
            norm_proxy = router.probe_and_cache_url(url, range_bytes=524288)
        alt_rt = router.alternate_route_for(norm_proxy) if router is not None else ""
        rt_list = [norm_proxy, *([alt_rt] if alt_rt and alt_rt != norm_proxy else [])]
        last_err = ""
        for rt in rt_list:
            is_dir = (rt == "direct")
            curl_proxy_args = ["--noproxy", "*"] if is_dir else ["-x", rt]
            via_label = "direct" if is_dir else f"proxy {rt}"
            print(f"[host] Downloading {url} via {via_label} -> {dst} ...", flush=True)
            if is_dir:
                r_curl = subprocess.run(
                    [curl_bin, "-fL", "-C", "-", *curl_proxy_args, "--retry", "2", "--speed-limit", "16384", "--speed-time", "30", "--max-time", str(timeout_s), "-o", str(tmp_dst), url],
                    capture_output=True,
                    timeout=timeout_s + 30,
                    check=False,
                )
            else:
                with _HOST_NET_SEMAPHORE:
                    r_curl = subprocess.run(
                        [curl_bin, "-fL", "-C", "-", *curl_proxy_args, "--retry", "2", "--speed-limit", "16384", "--speed-time", "30", "--max-time", str(timeout_s), "-o", str(tmp_dst), url],
                        capture_output=True,
                        timeout=timeout_s + 30,
                        check=False,
                    )
            if r_curl.returncode == 0 and tmp_dst.is_file() and tmp_dst.stat().st_size >= min_bytes:
                return _finalize(tmp_dst)
            last_err = r_curl.stderr.decode("utf-8", errors="replace").strip()

        if gh_match and shutil.which("gh"):
            gh_hit = _try_gh_authenticated_download(gh_match.group(1), dl_timeout_cap=max(int(timeout_s), 300))
            if gh_hit is not None:
                return gh_hit
        if allow_404:
            return None
        raise RuntimeError(f"curl download failed ({rt_list}) for {url}: {last_err}")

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
    dpkg --force-unsafe-io --configure -a
    apt-get update -qq
    apt-get -o DPkg::Options::=--force-unsafe-io install -y --no-install-recommends {pkg_str}
    apt-get clean
    sync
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
    ap.add_argument(
        "--board",
        choices=("all", "fv01", "fv04"),
        default="all",
        help="Board config(s) to read (default: all; fv04 natively covers FV04 & RhinoPi-X1)",
    )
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
    ap.add_argument(
        "--proxy-mode",
        choices=("auto", "force", "off"),
        default="auto",
        help="Per-endpoint routing policy: 'auto' probes direct vs proxy sequentially per endpoint (default), 'force' forces proxy, 'off' forces direct",
    )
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

    boards = ("fv01", "fv04") if args.board == "all" else (args.board,)
    board_cfgs = {b: parse_simple_yaml(REPO_ROOT / "boards" / f"{b}.yaml") for b in boards}
    sample_cfg = next(iter(board_cfgs.values()))

    raw_proxy_arg = args.proxy or args.git_proxy
    proxy_router: EndpointProxyRouter | None = None
    try:
        host_proxy = "direct" if args.proxy_mode == "off" else normalize_proxy_url(raw_proxy_arg)
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc

    if not args.check_only:
        vpy_path = venv_python_path(REPO_ROOT / ".venv")
        req_file = REPO_ROOT / "requirements.txt"
        req_sha = sha256_file(req_file) if req_file.is_file() else ""
        req_stamp = REPO_ROOT / ".venv" / ".devkit-req.sha256"
        need_pip_net = (
            not args.skip_venv
            and (
                not vpy_path.is_file()
                or not (req_sha and req_stamp.is_file() and req_stamp.read_text(encoding="utf-8", errors="ignore").strip() == req_sha)
            )
        )
        need_git_net = bool(args.update_repos)
        if not args.skip_kernel_repo and not _subrepo_ready(REPO_ROOT / "kernel" / "linux"):
            need_git_net = True
        if not args.skip_uboot_repo and not _subrepo_ready(REPO_ROOT / "uefi" / "u-boot" / "src"):
            need_git_net = True
        if not args.skip_kernel_repo or not args.skip_uboot_repo:
            if not _subrepo_ready(REPO_ROOT / "rootfs" / "common" / "userspace-src" / "fastrpc-public"):
                need_git_net = True
            if ("fv01" in boards or "fv04" in boards) and not _subrepo_ready(REPO_ROOT / "scratch" / "shared" / "qcom-va-driver"):
                need_git_net = True
            if "fv01" in boards and not args.skip_uboot_repo:
                if not _subrepo_ready(REPO_ROOT / "scratch" / "shared" / "trusted-firmware-a") or not _subrepo_ready(
                    REPO_ROOT / "scratch" / "shared" / "optee_os"
                ):
                    need_git_net = True

        qtisec_dst_chk = REPO_ROOT / "scratch" / "shared" / "libqtisec.a"
        need_raw_gh = (
            "fv01" in boards
            and not args.skip_uboot_repo
            and not (qtisec_dst_chk.is_file() and qtisec_dst_chk.stat().st_size == QTISECLIB_SC7280_BYTES)
        )
        has_local_br = bool(args.buildroot_archive and not args.buildroot_archive.startswith(("http://", "https://"))) or any(
            (REPO_ROOT / sub / BUILDROOT_ARCHIVE_NAME).is_file() for sub in ("release/shared", "resources/shared", "scratch/shared")
        )
        need_br_release = bool(args.prepare_board and not args.from_ubuntu_base and not has_local_br)
        need_ubase_mirror = bool(args.prepare_board and args.from_ubuntu_base and not args.ubuntu_base_tar)

        preflight_specs: list[EndpointProbeSpec] = []
        if need_git_net or raw_proxy_arg:
            preflight_specs.append(
                EndpointProbeSpec(
                    host="github.com",
                    url=f"{FASTRPC_PUBLIC_REPO.removesuffix('.git')}.git/info/refs?service=git-upload-pack",
                    required=need_git_net,
                )
            )
        if need_br_release:
            preflight_specs.append(
                EndpointProbeSpec(
                    host="api.github.com",
                    url="https://api.github.com/rate_limit",
                    required=False,
                )
            )
        if need_raw_gh:
            preflight_specs.append(
                EndpointProbeSpec(
                    host="raw.githubusercontent.com",
                    url=QTISECLIB_SC7280_URL,
                    range_bytes=524288,
                    required=False,
                )
            )
        if need_pip_net:
            preflight_specs.append(
                EndpointProbeSpec(
                    host="pypi.org",
                    url="https://pypi.org/simple/pip/",
                    required=True,
                    aliases=("files.pythonhosted.org",),
                )
            )
        if need_ubase_mirror:
            preflight_specs.append(
                EndpointProbeSpec(
                    host="mirrors.ustc.edu.cn",
                    url="https://mirrors.ustc.edu.cn/ubuntu-ports/ls-lR.gz",
                    range_bytes=1048576,
                    required=False,
                    user_agent="Debian APT-HTTP/1.3",
                )
            )

        if preflight_specs or raw_proxy_arg or args.proxy_mode == "force":
            try:
                proxy_router = run_network_preflight(
                    explicit_proxy=raw_proxy_arg,
                    proxy_mode=args.proxy_mode,
                    specs=preflight_specs,
                )
                if proxy_router.has_working_proxy:
                    host_proxy = proxy_router.configured_proxy
                elif raw_proxy_arg or args.proxy_mode == "off":
                    host_proxy = "direct"
            except (ValueError, RuntimeError) as exc:
                raise SystemExit(f"ERROR: {exc}") from exc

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
    subrepos: list[dict[str, Any]] = []
    board_prep: dict[str, Any] | None = None

    def _ensure_qtisec() -> None:
        qtisec_dst = REPO_ROOT / "scratch" / "shared" / "libqtisec.a"
        if not (
            qtisec_dst.is_file()
            and qtisec_dst.stat().st_size == QTISECLIB_SC7280_BYTES
            and sha256_file(qtisec_dst) == QTISECLIB_SC7280_SHA256
        ):
            download_url_verified(
                QTISECLIB_SC7280_URL,
                qtisec_dst,
                expected_sha256=QTISECLIB_SC7280_SHA256,
                min_bytes=QTISECLIB_SC7280_BYTES,
                allow_404=True,
                timeout_s=120,
                proxy=host_proxy,
            )

    if args.check_only:
        if not args.skip_venv:
            venv_status = ensure_venv(
                REPO_ROOT / ".venv",
                REPO_ROOT / "requirements.txt",
                check_only=True,
                proxy=host_proxy,
            )
        if not args.skip_kernel_repo:
            kcfg = sample_cfg["kernel"]
            subrepos.append(
                ensure_subrepo(
                    label="linux-kernel",
                    dest=REPO_ROOT / "kernel" / "linux",
                    repo_url=str(kcfg["repo"]),
                    branch=str(kcfg["branch"]),
                    check_only=True,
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
                    check_only=True,
                    full_clone=args.full_clone,
                    update_existing=args.update_repos,
                    git_proxy=host_proxy,
                )
            )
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
                check_only=True,
                proxy=host_proxy,
            )
    else:
        # Execute independent host Git clones, .venv creation, and target-board buildroot deployment concurrently
        futures_map: dict[str, concurrent.futures.Future[Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="dk-setup") as pool:
            if args.prepare_board or args.clean_board_buildroot:
                futures_map["board_prep"] = pool.submit(
                    prepare_target_board,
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
                    check_only=False,
                    proxy=host_proxy,
                )
            if not args.skip_venv:
                futures_map["venv"] = pool.submit(
                    ensure_venv,
                    REPO_ROOT / ".venv",
                    REPO_ROOT / "requirements.txt",
                    False,
                    proxy=host_proxy,
                )
            if not args.skip_kernel_repo:
                kcfg = sample_cfg["kernel"]
                futures_map["kernel"] = pool.submit(
                    ensure_subrepo,
                    label="linux-kernel",
                    dest=REPO_ROOT / "kernel" / "linux",
                    repo_url=str(kcfg["repo"]),
                    branch=str(kcfg["branch"]),
                    check_only=False,
                    full_clone=args.full_clone,
                    update_existing=args.update_repos,
                    git_proxy=host_proxy,
                )
            if not args.skip_uboot_repo:
                ucfg = sample_cfg["bootloader"]
                futures_map["uboot"] = pool.submit(
                    ensure_subrepo,
                    label="u-boot",
                    dest=REPO_ROOT / "uefi" / "u-boot" / "src",
                    repo_url=str(ucfg["repo"]),
                    branch=str(ucfg["branch"]),
                    check_only=False,
                    full_clone=args.full_clone,
                    update_existing=args.update_repos,
                    git_proxy=host_proxy,
                )
            if not args.skip_kernel_repo or not args.skip_uboot_repo:
                futures_map["fastrpc"] = pool.submit(
                    ensure_host_git_repo,
                    label="fastrpc-public",
                    dest=REPO_ROOT / "rootfs" / "common" / "userspace-src" / "fastrpc-public",
                    repo_url=FASTRPC_PUBLIC_REPO,
                    commit=FASTRPC_PUBLIC_COMMIT,
                    git_proxy=host_proxy,
                )
                if "fv01" in boards or "fv04" in boards:
                    futures_map["qcom_va"] = pool.submit(
                        ensure_host_git_repo,
                        label="qcom-va-driver",
                        dest=REPO_ROOT / "scratch" / "shared" / "qcom-va-driver",
                        repo_url=QCOM_VA_DRIVER_REPO,
                        git_proxy=host_proxy,
                    )
                if "fv01" in boards and not args.skip_uboot_repo:
                    futures_map["tfa"] = pool.submit(
                        ensure_host_git_repo,
                        label="trusted-firmware-a",
                        dest=REPO_ROOT / "scratch" / "shared" / "trusted-firmware-a",
                        repo_url=TFA_QCOM_REPO,
                        branch=TFA_QCOM_REF,
                        commit=TFA_QCOM_COMMIT,
                        git_proxy=host_proxy,
                    )
                    futures_map["optee"] = pool.submit(
                        ensure_host_git_repo,
                        label="optee_os",
                        dest=REPO_ROOT / "scratch" / "shared" / "optee_os",
                        repo_url=OPTEE_QCOM_REPO,
                        branch=OPTEE_QCOM_REF,
                        commit=OPTEE_QCOM_COMMIT,
                        git_proxy=host_proxy,
                    )
                    futures_map["qtisec"] = pool.submit(_ensure_qtisec)

            # Raise first exception cleanly if any parallel task failed
            for key in ("venv", "kernel", "uboot", "fastrpc", "qcom_va", "tfa", "optee", "qtisec", "board_prep"):
                if key in futures_map:
                    res = futures_map[key].result()
                    if key == "venv":
                        venv_status = res
                    elif key in ("kernel", "uboot"):
                        subrepos.append(res)
                    elif key == "board_prep":
                        board_prep = res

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

    detected_qairt = discover_local_qairt_source(REPO_ROOT)
    detected_qairt_ver = infer_qairt_version_label(detected_qairt) if detected_qairt else None

    report: dict[str, Any] = {
        "mode": "check-only" if args.check_only else "setup",
        "boards": list(boards),
        "host_proxy": host_proxy or None,
        "endpoint_routes": proxy_router.to_report_dict() if proxy_router is not None else None,
        "host_tools": host_tools,
        "venv": venv_status,
        "subrepositories": subrepos,
        "board_build_env": board_prep,
        "qairt_sdk": {
            "dropin_dir": DEFAULT_QAIRT_DROPIN_REL,
            "detected_source": str(detected_qairt) if detected_qairt else None,
            "detected_version": detected_qairt_ver,
        },
        "warnings": warnings,
    }
    if exported_buildroot is not None:
        report["exported_buildroot"] = exported_buildroot
    print(json.dumps(report, indent=2), flush=True)
    if not args.check_only and not args.skip_venv:
        if detected_qairt:
            print(
                f"[qairt] Detected local QAIRT SDK ({detected_qairt_ver}) at {detected_qairt}: "
                f"build_9008_bundle.py will pre-install it to /opt/qcom/aistack/qairt/{detected_qairt_ver} automatically.",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                f"[qairt] Tip: Place a Qualcomm QAIRT SDK (<version>/ folder or .zip/.tar* archive) into "
                f"{DEFAULT_QAIRT_DROPIN_REL}/ before running build_9008_bundle.py (or pass --qairt-src <path>) "
                f"to bundle /opt/qcom/aistack/qairt/<version> into the image and run Hexagon HTP NPU tests.",
                file=sys.stderr,
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

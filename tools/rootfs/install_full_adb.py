#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Isolated Buildroot compiler, installer, verifier, and uninstaller for full mDNS-enabled ADB.

Compiles upstream `nmeum/android-tools` 37.0.1 (AOSP `android-17.0.0_r2`) on ARM64 Linux with
`-DANDROID_TOOLS_ADB_ENABLE_MDNS=ON` (first-party Rust `adbmdns` / `adb discovery 0.0.0` wireless
auto-discovery & TLS auto-reconnect backend) strictly inside an ephemeral `overlayfs` mounted over
the board's isolated `/var/tmp/devkit-buildroot` sandbox:
  1. Zero host OS package pollution: never runs `apt` on the board's live `/` rootfs, and leaves
     system `/usr/bin/adb` and USB Gadget `adbd.service` (`/usr/lib/android-sdk/platform-tools/adbd`)
     completely untouched.
  2. Zero persistent buildroot bloat: C++/Go/Rust/Protobuf `-dev` toolchains are installed only in
     an ephemeral `overlayfs` upper layer (reusing `${buildroot}-cache/apt-archives`) and discarded
     on exit.
  3. Self-contained runtime bundle: stages `adb` and its non-glibc runtime shared libraries into
     `/usr/local/lib/adb-full/{bin,lib}` with `$ORIGIN/../lib` `RUNPATH`, and exposes
     `/usr/local/bin/adb -> ../lib/adb-full/bin/adb` (with optional `--enable-service` to run a
     persistent `adb-server.service` on `127.0.0.1:5037` for local users or containers).

Execution modes (pure Python 3 standard library):
  - On-board direct:
      sudo python3 tools/rootfs/install_full_adb.py --install
      sudo python3 tools/rootfs/install_full_adb.py --install --enable-service
      python3 tools/rootfs/install_full_adb.py --check
      sudo python3 tools/rootfs/install_full_adb.py --uninstall
  - Host remote over USB ADB or SSH (supports host-side `--proxy` tarball pre-staging):
      .\\.venv\\Scripts\\python.exe tools\\rootfs\\install_full_adb.py --board fv04 --adb --install
      .\\.venv\\Scripts\\python.exe tools\\rootfs\\install_full_adb.py --board fv04 --adb --proxy 7890 --install
      .\\.venv\\Scripts\\python.exe tools\\rootfs\\install_full_adb.py --board fv04 --adb --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parents[2]

ANDROID_TOOLS_VERSION = "37.0.1"
ANDROID_TOOLS_ARCHIVES: tuple[dict[str, Any], ...] = (
    {
        "filename": f"android-tools-{ANDROID_TOOLS_VERSION}.tar.xz",
        "url": f"https://github.com/nmeum/android-tools/releases/download/{ANDROID_TOOLS_VERSION}/android-tools-{ANDROID_TOOLS_VERSION}.tar.xz",
        "size": 19268168,
        "sha256": "bf9647dd9cdfebf9540765c075c002b4a562bae911d226ef47be4db38a37cc03",
    },
    {
        "filename": f"android-tools-{ANDROID_TOOLS_VERSION}-vendor.tar.xz",
        "url": f"https://github.com/nmeum/android-tools/releases/download/{ANDROID_TOOLS_VERSION}/android-tools-{ANDROID_TOOLS_VERSION}-vendor.tar.xz",
        "size": 13177384,
        "sha256": "172a9a2eff15ab9c27dc690c90c7c3aa5f484789ae64afcccf45b9d5bd50c32f",
    },
)

INSTALL_ROOT = Path("/usr/local/lib/adb-full")
INSTALL_BIN = INSTALL_ROOT / "bin" / "adb"
INSTALL_LIB_DIR = INSTALL_ROOT / "lib"
SYMLINK_PATH = Path("/usr/local/bin/adb")
ADB_SERVER_UNIT_PATH = Path("/etc/systemd/system/adb-server.service")

CANDIDATE_BUILDROOT_DIRS = (
    Path("/var/tmp/devkit-buildroot"),
    Path("/overlay/devkit-buildroot"),
    Path("/data/devkit-buildroot"),
)
MIN_FREE_BYTES = int(2.5 * 1024 * 1024 * 1024)  # 2.5 GiB temporary headroom for overlay compile


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def normalize_proxy_url(raw: str) -> str:
    val = (raw or "").strip()
    if not val or val.lower() in ("none", "off", "direct"):
        return ""
    if val.isdigit():
        return f"http://127.0.0.1:{val}"
    if "://" not in val:
        return f"http://{val}"
    return val


def is_socks_proxy(proxy_url: str) -> bool:
    return proxy_url.lower().startswith(("socks5://", "socks5h://", "socks4://", "socks4a://"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_archive_file(path: Path, expected_size: int, expected_sha256: str) -> bool:
    if not path.is_file() or path.stat().st_size != expected_size:
        return False
    return sha256_file(path).lower() == expected_sha256.lower()


def download_verified(
    url: str,
    dest: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    proxy_url: str = "",
    timeout_s: int = 300,
) -> Path:
    if verify_archive_file(dest, expected_size, expected_sha256):
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    if part.is_file() and part.stat().st_size > expected_size:
        part.unlink(missing_ok=True)

    curl_bin = shutil.which("curl.exe" if os.name == "nt" else "curl") or shutil.which("curl")
    if curl_bin and (not proxy_url or is_socks_proxy(proxy_url)):
        cmd = [
            curl_bin,
            "-fL",
            "-C",
            "-",
            "--retry",
            "3",
            "--connect-timeout",
            "15",
            "--max-time",
            str(timeout_s),
            "-A",
            "DevKit-FullADB/1.0",
            "-o",
            str(part),
        ]
        if proxy_url:
            cmd.extend(["-x", proxy_url])
        cmd.append(url)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s + 20)
        if res.returncode != 0:
            raise RuntimeError(f"curl download failed for {url} (rc={res.returncode}): {res.stderr.strip()}")
    else:
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
            if proxy_url
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )
        existing = part.stat().st_size if part.is_file() else 0
        headers = {"User-Agent": "DevKit-FullADB/1.0"}
        if 0 < existing < expected_size:
            headers["Range"] = f"bytes={existing}-"
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=min(60, timeout_s)) as resp:
            code = getattr(resp, "status", 200)
            mode = "ab" if (existing > 0 and code == 206) else "wb"
            with part.open(mode) as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)

    if not verify_archive_file(part, expected_size, expected_sha256):
        actual_sz = part.stat().st_size if part.is_file() else -1
        actual_sha = sha256_file(part) if part.is_file() else "missing"
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"Archive verification failed for {dest.name}: size={actual_sz} (expected {expected_size}), "
            f"sha256={actual_sha} (expected {expected_sha256})"
        )
    os.replace(part, dest)
    return dest


# ---------------------------------------------------------------------------
# On-Board Helpers
# ---------------------------------------------------------------------------


def run_root_cmd(cmd: list[str], *, timeout_s: int = 300) -> subprocess.CompletedProcess[str]:
    if os.geteuid() == 0:
        full = cmd
    else:
        sudo_pw = os.environ.get("DEVKIT_SUDO_PASSWORD", "")
        if sudo_pw:
            proc = subprocess.run(
                ["sudo", "-S", "-p", "", *cmd],
                input=sudo_pw + "\n",
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
            )
            return proc
        full = ["sudo", "-n", *cmd]
    return subprocess.run(
        full,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout_s,
    )


def resolve_target_user(explicit_user: str = "") -> tuple[str, Path]:
    import pwd

    candidates = [
        explicit_user.strip(),
        os.environ.get("SUDO_USER", "").strip(),
    ]
    for cand in candidates:
        if cand and cand != "root":
            pw = pwd.getpwnam(cand)
            return pw.pw_name, Path(pw.pw_dir)
    for uid_probe in (1000, 1001):
        try:
            pw = pwd.getpwuid(uid_probe)
            if pw.pw_name != "root":
                return pw.pw_name, Path(pw.pw_dir)
        except KeyError:
            pass
    for fallback in ("ubuntu", "zzm"):
        try:
            pw = pwd.getpwnam(fallback)
            return pw.pw_name, Path(pw.pw_dir)
        except KeyError:
            pass
    pw = pwd.getpwuid(os.geteuid())
    return pw.pw_name, Path(pw.pw_dir)


def resolve_onboard_buildroot(explicit_dir: str = "") -> Path | None:
    if explicit_dir:
        p = Path(explicit_dir)
        return p if (p / "usr/bin/apt-get").is_file() else None
    for cand in CANDIDATE_BUILDROOT_DIRS:
        if (cand / "usr/bin/apt-get").is_file():
            return cand
    return None


def pick_ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def is_tcp_port_open(host: str, port: int, timeout_s: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def probe_mdns_check(adb_bin: Path) -> tuple[bool, str]:
    if not adb_bin.is_file() or not os.access(adb_bin, os.X_OK):
        return False, ""

    # If a 37.0.1+ server is already listening on 127.0.0.1:5037, query it non-destructively first
    if is_tcp_port_open("127.0.0.1", 5037):
        try:
            res = subprocess.run(
                [str(adb_bin), "mdns", "check"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            txt = f"{res.stdout}\n{res.stderr}".strip()
            if res.returncode == 0 and ("adb discovery" in txt.lower() or "mdns daemon version" in txt.lower()):
                return True, txt.splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError):
            pass

    # Otherwise spawn a short-lived server on an isolated ephemeral port so :5037 is untouched
    port = pick_ephemeral_port()
    with tempfile.TemporaryDirectory(prefix="devkit-adb-mdns-") as tmp_home:
        env = {
            **os.environ,
            "HOME": tmp_home,
            "ADB_VENDOR_KEYS": "",
        }
        env.pop("ADB_SERVER_SOCKET", None)
        env.pop("ADB_MDNS", None)
        try:
            subprocess.run(
                [str(adb_bin), "-P", str(port), "start-server"],
                env=env,
                capture_output=True,
                text=True,
                timeout=12,
            )
            res = subprocess.run(
                [str(adb_bin), "-P", str(port), "mdns", "check"],
                env=env,
                capture_output=True,
                text=True,
                timeout=8,
            )
            txt = f"{res.stdout}\n{res.stderr}".strip()
            ok = res.returncode == 0 and ("adb discovery" in txt.lower() or "mdns daemon version" in txt.lower())
            first_line = txt.splitlines()[0].strip() if txt else ""
            return ok, first_line
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        finally:
            try:
                subprocess.run(
                    [str(adb_bin), "-P", str(port), "kill-server"],
                    env=env,
                    capture_output=True,
                    timeout=6,
                )
            except (OSError, subprocess.SubprocessError):
                pass


def board_collect_check(buildroot_arg: str = "") -> dict[str, Any]:
    arch = platform.machine()
    is_arm64 = platform.system() == "Linux" and arch in ("aarch64", "arm64")
    br = resolve_onboard_buildroot(buildroot_arg)
    bin_exists = INSTALL_BIN.is_file() and os.access(INSTALL_BIN, os.X_OK)
    symlink_target = ""
    symlink_ok = False
    if SYMLINK_PATH.is_symlink() or SYMLINK_PATH.is_file():
        try:
            resolved = SYMLINK_PATH.resolve()
            symlink_target = str(resolved)
            symlink_ok = resolved == INSTALL_BIN.resolve()
        except OSError:
            symlink_ok = False

    version_str = ""
    version_ok = False
    missing_libs: list[str] = []
    bundled_libs: list[str] = []
    if INSTALL_LIB_DIR.is_dir():
        bundled_libs = sorted(p.name for p in INSTALL_LIB_DIR.iterdir() if p.is_file() or p.is_symlink())

    if bin_exists:
        try:
            ldd_res = subprocess.run(
                ["ldd", str(INSTALL_BIN)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for ln in ldd_res.stdout.splitlines():
                if "not found" in ln:
                    missing_libs.append(ln.strip())
        except (OSError, subprocess.SubprocessError) as exc:
            missing_libs.append(f"ldd_error:{exc}")

        if not missing_libs:
            try:
                ver_res = subprocess.run(
                    [str(INSTALL_BIN), "--version"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                lines = [x.strip() for x in ver_res.stdout.splitlines() if x.strip()]
                version_str = " | ".join(lines[:2])
                version_ok = ver_res.returncode == 0 and ANDROID_TOOLS_VERSION in ver_res.stdout
            except (OSError, subprocess.SubprocessError) as exc:
                version_str = f"error:{exc}"

    mdns_ok, mdns_detail = (probe_mdns_check(INSTALL_BIN) if (bin_exists and not missing_libs) else (False, ""))

    sys_adb_ver = ""
    if Path("/usr/bin/adb").is_file():
        try:
            r_sys = subprocess.run(["/usr/bin/adb", "--version"], capture_output=True, text=True, timeout=6)
            sys_adb_ver = " | ".join(x.strip() for x in r_sys.stdout.splitlines()[:2] if x.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    adbd_bin = Path("/usr/lib/android-sdk/platform-tools/adbd")
    adbd_present = adbd_bin.is_file() or bool(shutil.which("adbd"))

    svc_enabled = False
    svc_active = False
    if ADB_SERVER_UNIT_PATH.is_file():
        try:
            r_en = subprocess.run(["systemctl", "is-enabled", "adb-server.service"], capture_output=True, text=True, timeout=6)
            svc_enabled = r_en.stdout.strip() == "enabled"
            r_ac = subprocess.run(["systemctl", "is-active", "adb-server.service"], capture_output=True, text=True, timeout=6)
            svc_active = r_ac.stdout.strip() == "active"
        except (OSError, subprocess.SubprocessError):
            pass

    installed_ready = bool(is_arm64 and bin_exists and symlink_ok and version_ok and not missing_libs and mdns_ok)
    return {
        "platform": platform.system(),
        "arch": arch,
        "kernel": platform.release(),
        "platform_ready": is_arm64,
        "buildroot_dir": str(br) if br else None,
        "buildroot_ready": br is not None,
        "install_root": str(INSTALL_ROOT),
        "adb_binary": str(INSTALL_BIN),
        "adb_binary_present": bin_exists,
        "symlink_path": str(SYMLINK_PATH),
        "symlink_target": symlink_target or None,
        "symlink_ok": symlink_ok,
        "adb_version": version_str or None,
        "version_ok": version_ok,
        "bundled_libs_count": len(bundled_libs),
        "missing_shared_libs": missing_libs,
        "mdns_ok": mdns_ok,
        "mdns_detail": mdns_detail or None,
        "system_usr_bin_adb": sys_adb_ver or "not-installed",
        "board_usb_adbd_intact": adbd_present,
        "adb_server_service_present": ADB_SERVER_UNIT_PATH.is_file(),
        "adb_server_service_enabled": svc_enabled,
        "adb_server_service_active": svc_active,
        "installed_ready": installed_ready,
    }


def print_check_report(report: dict[str, Any]) -> None:
    print("=== Full mDNS-Enabled ADB Readiness & Smoke Report ===", flush=True)
    print(f"  Kernel / Arch          : {report.get('kernel')} ({report.get('arch')})", flush=True)
    print(f"  Isolated Buildroot     : {report.get('buildroot_dir') or 'NOT FOUND (run setup_env.py --prepare-board)'}", flush=True)
    print(f"  Installed Binary       : {report.get('adb_binary')} (present={report.get('adb_binary_present')})", flush=True)
    print(f"  /usr/local/bin/adb     : -> {report.get('symlink_target') or 'NONE'} (ok={report.get('symlink_ok')})", flush=True)
    print(f"  Full ADB Version       : {report.get('adb_version') or 'NONE'}", flush=True)
    print(f"  Bundled Shared Libs    : {report.get('bundled_libs_count')} (missing={report.get('missing_shared_libs')})", flush=True)
    print(f"  Built-in mDNS Backend  : {report.get('mdns_detail') or 'NONE'} (ok={report.get('mdns_ok')})", flush=True)
    print(f"  System /usr/bin/adb    : {report.get('system_usr_bin_adb')} (untouched)", flush=True)
    print(f"  Board USB Gadget adbd  : intact={report.get('board_usb_adbd_intact')}", flush=True)
    print(
        f"  adb-server.service     : present={report.get('adb_server_service_present')} "
        f"enabled={report.get('adb_server_service_enabled')} active={report.get('adb_server_service_active')}",
        flush=True,
    )
    print(f"  OVERALL READY          : {'YES' if report.get('installed_ready') else 'NO'}", flush=True)


def configure_adb_server_service(user: str, home: Path) -> None:
    log(f"Configuring & starting persistent adb-server.service (127.0.0.1:5037) as user '{user}'...")
    unit_text = f"""[Unit]
Description=Android Debug Bridge (ADB) Host Server (127.0.0.1:5037, native mDNS enabled)
After=network-online.target systemd-udevd.service
Wants=network-online.target

[Service]
Type=forking
User={user}
Group=plugdev
Environment=HOME={home}
Environment=ADB_MDNS_AUTO_CONNECT=adb-tls-connect
ExecStart={SYMLINK_PATH} start-server
ExecStop={SYMLINK_PATH} kill-server
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
"""
    script = f"""set -euo pipefail
cat > {shlex.quote(str(ADB_SERVER_UNIT_PATH))} <<'__UNIT_EOF__'
{unit_text}__UNIT_EOF__
chmod 0644 {shlex.quote(str(ADB_SERVER_UNIT_PATH))}
systemctl daemon-reload
systemctl enable adb-server.service
systemctl restart adb-server.service
"""
    res = run_root_cmd(["bash", "-c", script], timeout_s=60)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to configure/start adb-server.service:\n{res.stdout}")


def board_install(args: argparse.Namespace) -> int:
    pre = board_collect_check(args.buildroot_dir)
    if not pre["platform_ready"]:
        print_check_report(pre)
        raise RuntimeError("Target machine must be an ARM64 Linux board.")

    if pre["installed_ready"] and not args.force:
        log(f"Full mDNS-enabled ADB ({ANDROID_TOOLS_VERSION}) is already installed and verified.")
        if args.enable_service:
            user, home = resolve_target_user(args.user)
            configure_adb_server_service(user, home)
            pre = board_collect_check(args.buildroot_dir)
        print_check_report(pre)
        return 0

    br = resolve_onboard_buildroot(args.buildroot_dir)
    if br is None:
        raise RuntimeError(
            "Isolated buildroot not found at /var/tmp/devkit-buildroot (or /overlay/devkit-buildroot). "
            "Run `python tools/setup_env.py --prepare-board` first so compilation stays isolated from the host OS."
        )

    storage_parent = br.parent
    free_bytes = shutil.disk_usage(storage_parent).free
    if free_bytes < MIN_FREE_BYTES:
        raise RuntimeError(
            f"Insufficient free space under {storage_parent}: {free_bytes / (1024**3):.2f} GiB available, "
            f"need at least {MIN_FREE_BYTES / (1024**3):.1f} GiB for temporary overlay build."
        )

    cache_root = Path(f"{br}-cache")
    dl_cache = cache_root / "downloads"
    apt_cache = cache_root / "apt-archives"
    proxy_url = normalize_proxy_url(args.proxy)

    stage_in = Path(args.stage_dir) if args.stage_dir else None
    staged_tarballs: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="devkit-adb-dl-") as tmp_dl_str:
        tmp_dl = Path(tmp_dl_str)
        for spec in ANDROID_TOOLS_ARCHIVES:
            fname = spec["filename"]
            cand_paths = []
            if stage_in and (stage_in / fname).is_file():
                cand_paths.append(stage_in / fname)
            if (dl_cache / fname).is_file():
                cand_paths.append(dl_cache / fname)

            verified_path: Path | None = None
            for cp in cand_paths:
                if verify_archive_file(cp, spec["size"], spec["sha256"]):
                    verified_path = cp
                    break
            if verified_path is None:
                target_dl = (dl_cache / fname) if os.geteuid() == 0 else (tmp_dl / fname)
                log(f"[1/4] Downloading & SHA-256 verifying {fname} ({spec['size'] / 1048576:.1f} MiB)...")
                verified_path = download_verified(
                    spec["url"],
                    target_dl,
                    expected_size=spec["size"],
                    expected_sha256=spec["sha256"],
                    proxy_url=proxy_url,
                    timeout_s=300,
                )
            else:
                log(f"[1/4] Verified cached {fname}")
            staged_tarballs[fname] = verified_path

        src_tar = staged_tarballs[f"android-tools-{ANDROID_TOOLS_VERSION}.tar.xz"]
        vendor_tar = staged_tarballs[f"android-tools-{ANDROID_TOOLS_VERSION}-vendor.tar.xz"]

        log(f"[2/4] Compiling android-tools {ANDROID_TOOLS_VERSION} (Rust adbmdns enabled) in ephemeral overlayfs over {br}...")
        build_sh = f"""set -euo pipefail
umask 022
BR={shlex.quote(str(br))}
CACHE_ROOT={shlex.quote(str(cache_root))}
APT_CACHE={shlex.quote(str(apt_cache))}
DL_CACHE={shlex.quote(str(dl_cache))}
SRC_TAR={shlex.quote(str(src_tar))}
VENDOR_TAR={shlex.quote(str(vendor_tar))}
PROXY_URL={shlex.quote(proxy_url)}
VER={shlex.quote(ANDROID_TOOLS_VERSION)}

OVL="$(mktemp -d "{storage_parent}/devkit-full-adb-ovl.XXXXXXXX")"
UPPER="$OVL/upper"
OWORK="$OVL/work"
MERGED="$OVL/merged"
STAGE_OUT="$OVL/stage-out"

cleanup_ovl() {{
    for sub in var/cache/apt/archives dev/pts dev proc sys run; do
        umount -lf "$MERGED/$sub" 2>/dev/null || true
    done
    umount -lf "$MERGED" 2>/dev/null || true
    umount -lf "$OVL" 2>/dev/null || true
    rm -rf "$OVL" 2>/dev/null || true
}}
trap cleanup_ovl EXIT

mkdir -p "$CACHE_ROOT" "$APT_CACHE/partial" "$DL_CACHE"
if [ "$SRC_TAR" != "$DL_CACHE/$(basename "$SRC_TAR")" ]; then
    cp -f "$SRC_TAR" "$DL_CACHE/$(basename "$SRC_TAR")" 2>/dev/null || true
fi
if [ "$VENDOR_TAR" != "$DL_CACHE/$(basename "$VENDOR_TAR")" ]; then
    cp -f "$VENDOR_TAR" "$DL_CACHE/$(basename "$VENDOR_TAR")" 2>/dev/null || true
fi

mount --bind "$BR" "$BR" 2>/dev/null || true
mount -o bind,remount,rw,exec,suid,dev "$BR" 2>/dev/null || true
mount --bind "$OVL" "$OVL"
mount -o bind,remount,rw,exec,suid,dev "$OVL" 2>/dev/null || true
mkdir -p "$UPPER" "$OWORK" "$MERGED" "$STAGE_OUT/bin" "$STAGE_OUT/lib"

mount -t overlay overlay -o "lowerdir=$BR,upperdir=$UPPER,workdir=$OWORK" "$MERGED"
mount -o remount,rw,exec,suid,dev "$MERGED" 2>/dev/null || true
mkdir -p "$MERGED/proc" "$MERGED/sys" "$MERGED/dev/pts" "$MERGED/run" "$MERGED/var/cache/apt/archives" "$MERGED/tmp/adb-build" "$MERGED/var/tmp"
chmod 1777 "$MERGED/tmp" "$MERGED/var/tmp"
mount -t proc proc "$MERGED/proc"
mount -t sysfs sys "$MERGED/sys"
mount --bind /dev "$MERGED/dev"
mount --bind /dev/pts "$MERGED/dev/pts"
mount -t tmpfs -o mode=0755 tmpfs "$MERGED/run"
mount --bind "$APT_CACHE" "$MERGED/var/cache/apt/archives"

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

cat > "$MERGED/usr/sbin/policy-rc.d" <<'PEOF'
#!/bin/sh
exit 101
PEOF
chmod 0755 "$MERGED/usr/sbin/policy-rc.d"

mkdir -p "$MERGED/etc/apt/apt.conf.d" "$MERGED/etc/dpkg/dpkg.cfg.d"
printf 'force-unsafe-io\\n' > "$MERGED/etc/dpkg/dpkg.cfg.d/99devkit-unsafe-io"
cat > "$MERGED/etc/apt/apt.conf.d/99devkit-keep-cache" <<'KEOF'
Binary::apt::APT::Keep-Downloaded-Packages "true";
APT::Keep-Downloaded-Packages "true";
APT::Sandbox::User "root";
APT::Sandbox::Seccomp "false";
Acquire::http::Pipeline-Depth "10";
DPkg::Options:: "--force-unsafe-io";
KEOF

if [ -f "$MERGED/etc/apt/sources.list.d/ubuntu.sources" ]; then
    sed -i -E 's|^URIs:.*|URIs: https://mirrors.tuna.tsinghua.edu.cn/ubuntu-ports/ http://mirrors.ustc.edu.cn/ubuntu-ports/ http://ports.ubuntu.com/ubuntu-ports/|' "$MERGED/etc/apt/sources.list.d/ubuntu.sources"
fi

cp -f "$SRC_TAR" "$MERGED/tmp/adb-build/android-tools-$VER.tar.xz"
cp -f "$VENDOR_TAR" "$MERGED/tmp/adb-build/android-tools-$VER-vendor.tar.xz"

chroot "$MERGED" /usr/bin/env -i \\
    HOME=/root \\
    PATH=/usr/sbin:/usr/bin:/sbin:/bin \\
    TMPDIR=/tmp \\
    LC_ALL=C.UTF-8 \\
    LANG=C.UTF-8 \\
    DEBIAN_FRONTEND=noninteractive \\
    CARGO_NET_OFFLINE=true \\
    http_proxy="$PROXY_URL" \\
    https_proxy="$PROXY_URL" \\
    /bin/bash -c "
set -euo pipefail
apt-get update -qq
apt-get install -y --no-install-recommends \\
    ca-certificates xz-utils cmake ninja-build pkg-config patchelf python3 \\
    golang-go rustc cargo \\
    protobuf-compiler libprotobuf-dev libprotoc-dev \\
    libbrotli-dev liblz4-dev libpcre2-dev libusb-1.0-0-dev libudev-dev libzstd-dev zlib1g-dev libgtest-dev

cd /tmp/adb-build
tar -xf android-tools-$VER.tar.xz
tar -xf android-tools-$VER-vendor.tar.xz -C android-tools-$VER
cd android-tools-$VER
cmake -B build -G Ninja \\
    -DCMAKE_BUILD_TYPE=Release \\
    -DANDROID_TOOLS_PATCH_VENDOR=OFF \\
    -DANDROID_TOOLS_ADB_ENABLE_MDNS=ON \\
    -DANDROID_TOOLS_USE_BUNDLED_CORROSION=ON \\
    -DANDROID_TOOLS_USE_BUNDLED_FMT=ON \\
    -DANDROID_TOOLS_USE_BUNDLED_LIBUSB=OFF
ninja -C build -j\\$(nproc) adb
ADB_OUT=\\$(find build -maxdepth 3 -type f -name adb -executable | head -n 1)
test -n \\"\\$ADB_OUT\\"
strip \\"\\$ADB_OUT\\"
cp -f \\"\\$ADB_OUT\\" /tmp/adb-build/adb-built

python3 - <<'PY'
import os, re, shutil, subprocess
out = subprocess.check_output(['ldd', '/tmp/adb-build/adb-built'], text=True)
skip = (
    'libc.so.', 'libm.so.', 'libpthread.so.', 'libdl.so.', 'librt.so.',
    'ld-linux', 'linux-vdso', 'libgcc_s.so.', 'libstdc++.so.'
)
os.makedirs('/tmp/adb-build/bundled-libs', exist_ok=True)
bundled = []
for ln in out.splitlines():
    m = re.search(r'=>\\s*(/\\S+)', ln)
    if not m:
        continue
    p = m.group(1)
    bn = os.path.basename(p)
    if any(bn.startswith(s) for s in skip):
        continue
    shutil.copy2(os.path.realpath(p), os.path.join('/tmp/adb-build/bundled-libs', bn))
    bundled.append(bn)
print('Bundled non-glibc runtime libraries:', sorted(bundled))
PY
patchelf --set-rpath '\\$ORIGIN/../lib:\\$ORIGIN/../lib/adb-full' /tmp/adb-build/adb-built
chmod 0755 /tmp/adb-build/adb-built
"

install -d -m 0755 "$STAGE_OUT/bin" "$STAGE_OUT/lib"
install -m 0755 "$MERGED/tmp/adb-build/adb-built" "$STAGE_OUT/bin/adb"
for so_f in "$MERGED/tmp/adb-build/bundled-libs/"*; do
    [ -f "$so_f" ] || continue
    install -m 0644 "$so_f" "$STAGE_OUT/lib/$(basename "$so_f")"
done

DEST_ROOT={shlex.quote(str(INSTALL_ROOT))}
DEST_TMP="${{DEST_ROOT}}.new.$$"
rm -rf "$DEST_TMP"
install -d -m 0755 "$(dirname "$DEST_ROOT")" /usr/local/bin
mv "$STAGE_OUT" "$DEST_TMP"
chown -R 0:0 "$DEST_TMP"
rm -rf "${{DEST_ROOT}}.old"
if [ -d "$DEST_ROOT" ]; then
    mv "$DEST_ROOT" "${{DEST_ROOT}}.old"
fi
mv "$DEST_TMP" "$DEST_ROOT"
rm -rf "${{DEST_ROOT}}.old"
ln -sfn ../lib/adb-full/bin/adb {shlex.quote(str(SYMLINK_PATH))}
"""
        res = run_root_cmd(["bash", "-c", build_sh], timeout_s=1500)
        if res.returncode != 0:
            raise RuntimeError(f"Isolated full ADB compilation failed (rc={res.returncode}):\n{res.stdout}")
        sys.stdout.write(res.stdout)
        sys.stdout.flush()

    if args.enable_service:
        log("[3/4] Configuring persistent adb-server.service...")
        user, home = resolve_target_user(args.user)
        configure_adb_server_service(user, home)
    elif ADB_SERVER_UNIT_PATH.is_file():
        r_active = subprocess.run(["systemctl", "is-active", "adb-server.service"], capture_output=True, text=True, timeout=6)
        if r_active.stdout.strip() == "active":
            log("[3/4] Restarting active adb-server.service to pick up newly built binary...")
            run_root_cmd(["systemctl", "restart", "adb-server.service"], timeout_s=30)

    log("[4/4] Running post-install smoke verification (version + shared libs + built-in mDNS discovery)...")
    post = board_collect_check(args.buildroot_dir)
    print_check_report(post)
    if not post["installed_ready"]:
        raise RuntimeError("Post-install verification failed.")
    return 0


def board_uninstall(args: argparse.Namespace) -> int:
    log("Uninstalling /usr/local/lib/adb-full and /usr/local/bin/adb (keeping system /usr/bin/adb & adbd intact)...")
    keep_svc = "1" if args.keep_service else "0"
    uninstall_sh = f"""set -euo pipefail
if [ "{keep_svc}" = "0" ] && [ -f {shlex.quote(str(ADB_SERVER_UNIT_PATH))} ]; then
    if grep -qE '/usr/local/(bin/adb|lib/adb-full)' {shlex.quote(str(ADB_SERVER_UNIT_PATH))} 2>/dev/null; then
        systemctl disable --now adb-server.service 2>/dev/null || true
        rm -f {shlex.quote(str(ADB_SERVER_UNIT_PATH))}
        systemctl daemon-reload || true
    fi
fi
if [ -L {shlex.quote(str(SYMLINK_PATH))} ]; then
    target="$(readlink {shlex.quote(str(SYMLINK_PATH))} || true)"
    case "$target" in
        *adb-full*) rm -f {shlex.quote(str(SYMLINK_PATH))} ;;
    esac
fi
rm -rf {shlex.quote(str(INSTALL_ROOT))}
"""
    res = run_root_cmd(["bash", "-c", uninstall_sh], timeout_s=60)
    if res.returncode != 0:
        raise RuntimeError(f"Uninstall failed:\n{res.stdout}")
    log("Uninstall complete.")
    return 0


# ---------------------------------------------------------------------------
# Host Remote Orchestration (--adb / --host)
# ---------------------------------------------------------------------------


def read_board_default_serial(board: str) -> str:
    if not board:
        return ""
    yaml_path = REPO_ROOT / "boards" / f"{board}.yaml"
    if not yaml_path.is_file():
        return ""
    for raw in yaml_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("adb_serial:"):
            return line.split(":", 1)[1].strip().strip('"').strip("'")
    return ""


def resolve_host_adb_serial(explicit_serial: str, board: str) -> str:
    if explicit_serial:
        return explicit_serial
    yaml_serial = read_board_default_serial(board)
    if yaml_serial:
        return yaml_serial

    proc = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10, check=False)
    online = []
    for ln in (proc.stdout or "").splitlines()[1:]:
        parts = ln.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            online.append(parts[0])
    if len(online) <= 1:
        return online[0] if online else ""

    # When both a DevKit Ubuntu board and an Android phone (e.g. wireless _adb-tls-connect._tcp)
    # are connected to the host PC, filter for Linux boards lacking Android's ro.build.version.sdk.
    linux_boards: list[str] = []
    for ser in online:
        if "_adb-tls-connect._tcp" in ser or ser.startswith("emulator-"):
            continue
        probe = subprocess.run(
            ["adb", "-s", ser, "shell", "uname -m; getprop ro.build.version.sdk 2>/dev/null || true"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        lines = [x.strip() for x in (probe.stdout or "").splitlines() if x.strip()]
        if lines and lines[0] in ("aarch64", "arm64") and (len(lines) == 1 or not lines[-1].isdigit()):
            linux_boards.append(ser)
    if len(linux_boards) == 1:
        return linux_boards[0]
    raise RuntimeError(
        f"Multiple ADB devices attached ({online}); pass --serial <board_serial> explicitly."
    )


class RemoteTarget:
    def __init__(self, mode: str, target: str) -> None:
        self.mode = mode  # "adb" or "ssh"
        self.target = target

    def _adb_prefix(self) -> list[str]:
        return ["adb", "-s", self.target] if self.target else ["adb"]

    def run(self, remote_sh: str, timeout_s: int = 300, stream: bool = False) -> subprocess.CompletedProcess[str]:
        wrapped = f"timeout {max(10, timeout_s - 5)} sh -c {shlex.quote(remote_sh)}"
        sudo_pw = os.environ.get("DEVKIT_SUDO_PASSWORD", "")
        if sudo_pw and self.mode == "ssh":
            wrapped = f"DEVKIT_SUDO_PASSWORD={shlex.quote(sudo_pw)} " + wrapped
        if self.mode == "adb":
            cmd = [*self._adb_prefix(), "shell", wrapped]
        else:
            cmd = [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "StrictHostKeyChecking=accept-new",
                self.target,
                wrapped,
            ]
        if not stream:
            return subprocess.run(
                cmd,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
            )
        proc = subprocess.Popen(
            cmd,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        collected: list[str] = []
        start_t = time.monotonic()
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            collected.append(line)
            if time.monotonic() - start_t > timeout_s:
                proc.kill()
                raise subprocess.TimeoutExpired(cmd, timeout_s)
        rc = proc.wait(timeout=15)
        return subprocess.CompletedProcess(cmd, rc, "".join(collected), None)

    def push(self, local_path: Path, remote_path: str, timeout_s: int = 300) -> None:
        if self.mode == "adb":
            cmd = [*self._adb_prefix(), "push", str(local_path), remote_path]
        else:
            cmd = [
                "scp",
                "-r",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "StrictHostKeyChecking=accept-new",
                str(local_path),
                f"{self.target}:{remote_path}",
            ]
        res = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout_s,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to push {local_path} -> {remote_path}:\n{res.stdout}")


def host_remote_run(args: argparse.Namespace) -> int:
    proxy_url = normalize_proxy_url(args.proxy)
    if args.host:
        remote = RemoteTarget("ssh", args.host)
    else:
        serial = resolve_host_adb_serial(args.serial, args.board)
        remote = RemoteTarget("adb", serial)

    with tempfile.TemporaryDirectory(prefix="devkit-host-fulladb-") as tmp_str:
        tmp_dir = Path(tmp_str)
        lf_script = tmp_dir / "install_full_adb.py"
        lf_script.write_bytes(SCRIPT_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8"))
        created = remote.run("mktemp -d /var/tmp/devkit-fulladb-XXXXXXXX", timeout_s=15)
        remote_dir = created.stdout.strip()
        if created.returncode or not re.fullmatch(r"/var/tmp/devkit-fulladb-[a-zA-Z0-9]{8}", remote_dir):
            raise RuntimeError(f"Could not create remote staging directory: {created.stdout}")
        remote_script = f"{remote_dir}/install_full_adb.py"
        remote_stage = f"{remote_dir}/stage"

        try:
            remote.push(lf_script, remote_script, timeout_s=30)
            prepared = remote.run(f"chmod 0755 {remote_dir} && chmod 0644 {remote_script}", timeout_s=15)
            if prepared.returncode:
                raise RuntimeError(f"Could not set remote staging permissions: {prepared.stdout}")

            br_flag = f"--buildroot-dir {shlex.quote(args.buildroot_dir)}" if args.buildroot_dir else ""
            user_flag = f"--user {shlex.quote(args.user)}" if args.user else ""

            if args.action == "check":
                json_flag = "--json" if args.json else ""
                res = remote.run(
                    f"python3 {remote_script} --on-board --check {br_flag} {json_flag}",
                    timeout_s=60,
                    stream=not args.json,
                )
                if args.json:
                    sys.stdout.write(res.stdout)
                return res.returncode

            if args.action == "uninstall":
                keep_flag = "--keep-service" if args.keep_service else ""
                res = remote.run(
                    f"python3 {remote_script} --on-board --uninstall {keep_flag}",
                    timeout_s=90,
                    stream=True,
                )
                return res.returncode

            probe = remote.run(f"python3 {remote_script} --on-board --check --json {br_flag}", timeout_s=60)
            json_start = probe.stdout.find("{")
            if probe.returncode not in (0, 1) or json_start == -1:
                raise RuntimeError(f"Board readiness probe failed:\n{probe.stdout}")
            state = json.loads(probe.stdout[json_start:])
            if not state.get("platform_ready"):
                print_check_report(state)
                raise RuntimeError("Target machine is not an ARM64 Linux board.")
            if state.get("installed_ready") and not args.force and not args.enable_service:
                log(f"Target board already has full mDNS-enabled ADB ({ANDROID_TOOLS_VERSION}) installed and verified!")
                print_check_report(state)
                return 0
            if not state.get("buildroot_ready"):
                print_check_report(state)
                raise RuntimeError(
                    "Target board does not have /var/tmp/devkit-buildroot initialized yet. "
                    "Run `python tools/setup_env.py --prepare-board` first."
                )

            wan_probe = remote.run("ip route show default 2>/dev/null | head -n 1", timeout_s=15)
            board_has_default_route = bool(wan_probe.stdout.strip())
            use_host_stage = bool(proxy_url or args.host_stage or not board_has_default_route)

            stage_flag = ""
            if use_host_stage and (args.force or not state.get("installed_ready")):
                board_tag = args.board or "shared"
                host_cache = REPO_ROOT / "scratch" / board_tag / "full-adb-cache"
                host_cache.mkdir(parents=True, exist_ok=True)
                log(f"[Host Stage] Downloading & SHA-256 verifying android-tools {ANDROID_TOOLS_VERSION} archives ({host_cache})...")
                remote.run(f"mkdir -p {remote_stage}", timeout_s=20)
                for spec in ANDROID_TOOLS_ARCHIVES:
                    local_tar = host_cache / spec["filename"]
                    download_verified(
                        spec["url"],
                        local_tar,
                        expected_size=spec["size"],
                        expected_sha256=spec["sha256"],
                        proxy_url=proxy_url,
                        timeout_s=300,
                    )
                    log(f"  [Host Stage] Pushing {spec['filename']} ({spec['size'] / 1048576:.1f} MiB) -> board...")
                    remote.push(local_tar, f"{remote_stage}/{spec['filename']}", timeout_s=180)
                if not args.keep_cache:
                    shutil.rmtree(host_cache, ignore_errors=True)
                stage_flag = f"--stage-dir {remote_stage}"

            force_flag = "--force" if args.force else ""
            svc_flag = "--enable-service" if args.enable_service else ""
            res = remote.run(
                f"chmod -R a+rX {remote_stage} 2>/dev/null || true; "
                f"python3 {remote_script} --on-board --install {br_flag} {user_flag} {force_flag} {svc_flag} {stage_flag}",
                timeout_s=1600,
                stream=True,
            )
            return res.returncode
        finally:
            remote.run(f"rm -rf -- {remote_dir}", timeout_s=30)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Isolated Buildroot compiler, installer, verifier, and uninstaller for full mDNS-enabled ADB (FV04 & FV01)."
    )
    mode_grp = ap.add_mutually_exclusive_group()
    mode_grp.add_argument("--install", dest="action", action="store_const", const="install", help="Compile in devkit-buildroot overlay & install full mDNS-enabled ADB into /usr/local (default)")
    mode_grp.add_argument("--check", dest="action", action="store_const", const="check", help="Read-only readiness & built-in mDNS smoke verification check")
    mode_grp.add_argument("--uninstall", dest="action", action="store_const", const="uninstall", help="Cleanly remove /usr/local/lib/adb-full and /usr/local/bin/adb symlink")
    ap.set_defaults(action="install")

    ap.add_argument("--board", choices=("fv01", "fv04"), default="", help="Optional board profile (for default ADB serial & scratch cache path)")
    conn_grp = ap.add_mutually_exclusive_group()
    conn_grp.add_argument("--adb", action="store_true", help="Deploy/check remotely on an attached board over USB ADB")
    conn_grp.add_argument("--host", default="", metavar="[USER@]HOST", help="Deploy/check remotely over SSH (e.g. ubuntu@172.16.42.1)")
    conn_grp.add_argument("--on-board", action="store_true", help="Force local on-board execution mode")
    ap.add_argument("--serial", "--adb-serial", dest="serial", default="", help="Explicit ADB device serial when multiple devices are attached")

    ap.add_argument("--buildroot-dir", default="", help="Explicit isolated Ubuntu 26.04 buildroot path on board (auto-detects /var/tmp/devkit-buildroot)")
    ap.add_argument("--enable-service", action="store_true", help="Also configure & enable persistent adb-server.service (127.0.0.1:5037, wireless mDNS auto-connect)")
    ap.add_argument("--user", default="", help="Target Linux user when --enable-service is used (auto-detects SUDO_USER / UID 1000)")
    ap.add_argument("--keep-service", action="store_true", help="During --uninstall, do not remove /etc/systemd/system/adb-server.service")
    ap.add_argument("--proxy", default="", help="Optional HTTP/SOCKS5 proxy (<port>, <host>:<port>, <scheme>://<host>:<port>, or 'none') for GitHub release tarballs")
    ap.add_argument("--host-stage", action="store_true", help="Pre-download and SHA-256 verify source + Rust vendor tarballs on the host before pushing to the board")
    ap.add_argument("--keep-cache", action="store_true", help="Retain scratch/<board>/full-adb-cache on host after remote install")
    ap.add_argument("--force", action="store_true", help="Force full recompilation even if already installed and verified")
    ap.add_argument("--json", action="store_true", help="Emit JSON output in --check mode")
    ap.add_argument("--stage-dir", default="", help=argparse.SUPPRESS)
    return ap


def main() -> int:
    args = build_parser().parse_args()

    is_linux_arm64 = platform.system() == "Linux" and platform.machine() in ("aarch64", "arm64")
    run_remotely = bool(args.adb or args.host or (not args.on_board and not is_linux_arm64))
    if run_remotely:
        if not args.adb and not args.host:
            args.adb = True
        return host_remote_run(args)

    if args.action == "check":
        report = board_collect_check(args.buildroot_dir)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print_check_report(report)
        return 0 if report["installed_ready"] else 1

    if args.action == "uninstall":
        return board_uninstall(args)

    return board_install(args)


if __name__ == "__main__":
    raise SystemExit(main())

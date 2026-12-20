#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Zero-Snap Native ARM64 Steam + FEX-Emu one-command installer, verifier, and uninstaller.

Deploys the SteamOS-ARM-aligned hybrid stack on FV04 (QCS8550) and FV01 (QCS6490) running
mainline Linux (4K pages + 48-bit VA + NTSYNC + Mesa Turnip Vulkan 1.3+) on Ubuntu ARM64:
  1. FEX-Emu (fex-emu-armv8.2 / armv8.0 + binfmt32/64 + wine) via official FEX PPA (zero snapd).
  2. Multi-arch Ubuntu x86_64/i386 Guest RootFS (fex-mesa) mapped to /usr/share/guestos/fex-mesa
     with pressure-vessel bwrap-safe symlink direction.
   3. Valve official steam_client_publicbeta_linuxarm64 native ARM64 client + SteamRT3arm64
      pressure-vessel runtime (with automatic domestic/global CDN selection, SHA-256 verification,
      backslash path normalization, and steamrt64/steam two-stage host-updater + SteamRT3c pv-run.sh bridge).
  4. Steam Input /dev/uinput uaccess rule, ~/.local/bin/steam CLI launcher, and GNOME desktop entry.

Execution modes (pure Python 3 standard library):
  - On-board direct:
      python3 tools/rootfs/install_native_steam.py --install
      python3 tools/rootfs/install_native_steam.py --check
      python3 tools/rootfs/install_native_steam.py --uninstall
  - Host remote over USB ADB or SSH (supports host-side --proxy download staging):
      .\\.venv\\Scripts\\python.exe tools\\rootfs\\install_native_steam.py --board fv04 --adb --install
      .\\.venv\\Scripts\\python.exe tools\\rootfs\\install_native_steam.py --board fv04 --adb --proxy 7890 --install
      .\\.venv\\Scripts\\python.exe tools\\rootfs\\install_native_steam.py --board fv04 --adb --check
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zipfile

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parents[2]

FEX_GPG_KEY_URL = (
    "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0xEDB98BFE8A2310DC9C4A376E76DBFEBEA206F5AC"
)
FEX_PPA_BASE = "https://ppa.launchpadcontent.net/fex-emu/fex/ubuntu"
FEX_ROOTFS_INDEX_URLS = (
    "https://rootfs.fex-emu.gg/RootFS_links.json",
    "https://rootfs.fex-emu.org/RootFS_links.json",
)
VALVE_MANIFEST_NAME = "steam_client_publicbeta_linuxarm64"
VALVE_DOMESTIC_CDNS = (
    "https://media.st.dl.eccdnx.com/client",
    "http://media.st.dl.bscstorage.net/client",
)
VALVE_GLOBAL_CDNS = (
    "https://client-update.fastly.steamstatic.com/client",
    "https://media.steampowered.com/client",
)
MIN_FREE_BYTES = int(5.5 * 1024 * 1024 * 1024)  # 5.5 GiB free required for fresh unpack + cache

HOST_SUPPORT_PACKAGES = (
    "squashfs-tools",
    "squashfuse",
    "erofs-utils",
    "patchelf",
    "binfmt-support",
    "bubblewrap",
    "zenity",
    "ca-certificates",
    "gpg",
    "vulkan-tools",
)

UINPUT_RULE_PATH = Path("/etc/udev/rules.d/70-steam-uinput.rules")
UINPUT_RULE_CONTENT = (
    'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"\n'
)
FEX_KEYRING_PATH = Path("/etc/apt/keyrings/fex-emu.gpg")
FEX_LIST_PATH = Path("/etc/apt/sources.list.d/fex-emu.list")
GUESTOS_DIR = Path("/usr/share/guestos")
GUESTOS_LINK = GUESTOS_DIR / "fex-mesa"

FEX_CONFIG_JSON = {
    "Config": {
        "RootFS": "fex-mesa",
        "TSOEnabled": "1",
        "VectorTSOEnabled": "0",
        "HalfBarrierTSOEnabled": "1",
        "MemcpySetTSOEnabled": "0",
    }
}

SDKARM64_LAUNCH_WRAPPER_SCRIPT = r"""#!/bin/sh
set -eu

# Escape SteamRT3c client container to the OUTER host srt-launcher-service
# so compatibility tools (FEX fex-compat-tool, Proton, SteamLinuxRuntime 3.0) run
# directly in the host namespace with system /usr/bin/python3, /usr/share/guestos/fex-mesa,
# external Steam libraries, and unnested bubblewrap namespaces.
#
# Note: Steam spawns a second inner steam-runtime-launcher-service inside SteamRT3c and
# overwrites SRT_LAUNCHER_SERVICE_ALONGSIDE_STEAM in child environments to that inner
# instance. We therefore recover the immutable initial host bus name from
# /proc/<steam.pid>/environ and guard with DEVKIT_STEAMRT_ESCAPE_ATTEMPTED=1 so recursion
# is impossible.
if [ -d /run/pressure-vessel ]; then
    if [ "${DEVKIT_STEAMRT_ESCAPE_ATTEMPTED-}" = "1" ]; then
        echo "steam-launch-wrapper: ERROR: host launcher escape stayed inside pressure-vessel; aborting to prevent recursion." >&2
        exit 126
    fi
    LAUNCH_CLIENT=""
    if command -v steam-runtime-launch-client >/dev/null 2>&1; then
        LAUNCH_CLIENT="$(command -v steam-runtime-launch-client)"
    elif [ -x /usr/bin/steam-runtime-launch-client ]; then
        LAUNCH_CLIENT="/usr/bin/steam-runtime-launch-client"
    fi
    HOST_BUS=""
    STEAM_PID_FILE="$HOME/.steam/steam.pid"
    if [ -f "$STEAM_PID_FILE" ]; then
        STEAM_PID="$(cat "$STEAM_PID_FILE" 2>/dev/null || true)"
        if [ -n "$STEAM_PID" ] && [ -r "/proc/$STEAM_PID/environ" ]; then
            HOST_BUS="$(tr '\0' '\n' < "/proc/$STEAM_PID/environ" | sed -n 's/^SRT_LAUNCHER_SERVICE_ALONGSIDE_STEAM=//p' | head -n 1)"
        fi
    fi
    if [ -z "$HOST_BUS" ]; then
        HOST_BUS="${SRT_LAUNCHER_SERVICE_ALONGSIDE_STEAM-}"
    fi
    if [ -z "$LAUNCH_CLIENT" ] || [ -z "$HOST_BUS" ]; then
        echo "steam-launch-wrapper: ERROR: missing steam-runtime-launch-client or host launcher bus inside SteamRT3c." >&2
        exit 126
    fi
    CLEAN_LDLP=""
    if [ -n "${LD_LIBRARY_PATH-}" ]; then
        OLD_IFS="$IFS"
        IFS=":"
        for p in $LD_LIBRARY_PATH; do
            case "$p" in
                ""|/usr/lib/pressure-vessel*|/tmp/pressure-vessel-libs-*) ;;
                *) CLEAN_LDLP="${CLEAN_LDLP:+$CLEAN_LDLP:}$p" ;;
            esac
        done
        IFS="$OLD_IFS"
    fi
    set -- \
        "--bus-name=$HOST_BUS" \
        "--directory=$(pwd)" \
        --pass-env-matching='*' \
        --env=DEVKIT_STEAMRT_ESCAPE_ATTEMPTED=1 \
        --inherit-env=AT_SPI_BUS_ADDRESS \
        --inherit-env=DBUS_SESSION_BUS_ADDRESS \
        --inherit-env=EGL_EXTERNAL_PLATFORM_CONFIG_DIRS \
        --inherit-env=GBM_BACKENDS_PATH \
        --inherit-env=LD_LIBRARY_PATH \
        --inherit-env=LIBGL_DRIVERS_PATH \
        --inherit-env=LIBVA_DRIVERS_PATH \
        --inherit-env=PATH \
        --inherit-env=PRESSURE_VESSEL_ARCHITECTURES \
        --inherit-env=PRESSURE_VESSEL_COPY_RUNTIME \
        --inherit-env=PRESSURE_VESSEL_RUNTIME \
        --inherit-env=PRESSURE_VESSEL_RUNTIME_BASE \
        --inherit-env=PULSE_CLIENTCONFIG \
        --inherit-env=PULSE_SERVER \
        --inherit-env=SRT_LAUNCHER_SERVICE_ALONGSIDE_STEAM \
        --inherit-env=STEAM_ZENITY \
        --inherit-env=TERMINFO_DIRS \
        --inherit-env=TZDIR \
        --inherit-env=VDPAU_DRIVER_PATH \
        --inherit-env=VK_DRIVER_FILES \
        --inherit-env=VK_ICD_FILENAMES \
        --inherit-env=VK_IMPLICIT_LAYER_PATH \
        --inherit-env=VK_LAYER_PATH \
        --inherit-env=XAUTHORITY \
        --inherit-env=XCURSOR_PATH \
        --inherit-env=XDG_DATA_DIRS \
        --inherit-env=__EGL_VENDOR_LIBRARY_DIRS \
        --inherit-env=__EGL_VENDOR_LIBRARY_FILENAMES \
        --inherit-env=container \
        ${CLEAN_LDLP:+"--env=LD_LIBRARY_PATH=$CLEAN_LDLP"} \
        -- "$0" "$@"
    exec "$LAUNCH_CLIENT" "$@"
fi

unset DEVKIT_STEAMRT_ESCAPE_ATTEMPTED || true

STEAMROOT="${STEAM_COMPAT_CLIENT_INSTALL_PATH:-$HOME/.local/share/Steam}"
if [ ! -d "$STEAMROOT" ] && [ -L "$HOME/.steam/root" ]; then
    STEAMROOT="$(readlink -f "$HOME/.steam/root")"
fi

for vdf in "$STEAMROOT/steamapps/libraryfolders.vdf" "$STEAMROOT/config/libraryfolders.vdf"; do
    if [ -f "$vdf" ]; then
        while IFS= read -r libpath; do
            [ -n "$libpath" ] && [ -d "$libpath" ] || continue
            case "$libpath" in
                "$HOME"/*|"$HOME") ;;
                *)
                    case ":${STEAM_COMPAT_MOUNTS-}:" in
                        *":$libpath:"*) ;;
                        *) STEAM_COMPAT_MOUNTS="${STEAM_COMPAT_MOUNTS:+$STEAM_COMPAT_MOUNTS:}$libpath" ;;
                    esac
                    ;;
            esac
        done <<EOF
$(sed -n 's/^[[:space:]]*"path"[[:space:]]*"\([^"]*\)".*/\1/p' "$vdf")
EOF
    fi
done
if [ -n "${STEAM_COMPAT_MOUNTS-}" ]; then
    export STEAM_COMPAT_MOUNTS
fi

if command -v FEXServer >/dev/null 2>&1; then
    FEXServer -p >/dev/null 2>&1 || true
fi

exec "$STEAMROOT/linuxarm64/steam-launch-wrapper" "$@"
"""

CEF_TASKSET_WRAPPER_SCRIPT = r"""#!/bin/sh
# Intercept steamwebhelper.sh's `exec taskset ... .../steamwebhelper "$@"`
# to switch Chromium 126 V4L2 decode from legacy V4L2VDA (V4L2DevicePoller CPU spin
# on empty-queue EPOLLERR) to V4L2FlatStatefulVideoDecoder without touching Valve files.
TASKSET_BIN="/usr/bin/taskset"
[ -x "$TASKSET_BIN" ] || TASKSET_BIN="/bin/taskset"

is_webhelper=0
for arg in "$@"; do
    case "$arg" in
        */steamwebhelper|steamwebhelper)
            is_webhelper=1
            break
            ;;
    esac
done

if [ "$is_webhelper" -eq 1 ]; then
    rewritten=0
    for arg in "$@"; do
        if [ "$rewritten" -eq 0 ]; then
            set --
            rewritten=1
        fi
        case "$arg" in
            --enable-features=*V4L2VideoDecode*)
                case "$arg" in
                    *V4L2FlatStatefulVideoDecoder*) set -- "$@" "$arg" ;;
                    *) set -- "$@" "${arg},V4L2FlatStatefulVideoDecoder" ;;
                esac
                ;;
            *)
                set -- "$@" "$arg"
                ;;
        esac
    done
fi

exec "$TASKSET_BIN" "$@"
"""

STEAMRT64_BRIDGE_SCRIPT = (
    r"""#!/usr/bin/env bash
set -euo pipefail
umask 022

STEAMROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARM64_DIR="$STEAMROOT/steamrtarm64"

# If already inside the SteamRT3c pressure-vessel container, prepend ~/.steam/cef-bin
# (pv-adverb resets PATH on container entry) and invoke the real ARM64 binary directly
if [ -d /run/pressure-vessel ] || grep -q '^ID=steamrt' /etc/os-release 2>/dev/null; then
    if [ -d "$HOME/.steam/cef-bin" ]; then
        case ":${PATH-}:" in
            *":$HOME/.steam/cef-bin:"*) ;;
            *) export PATH="$HOME/.steam/cef-bin${PATH:+:$PATH}" ;;
        esac
    fi
    if [ "${1-}" = --devkit-steam-link-shm ]; then
        CAPTURE_LIB="${2:?Steam Link capture library path is required}"
        shift 2
        export DEVKIT_STEAM_LINK_PREVIOUS_PRELOAD="${LD_PRELOAD-}"
        export LD_PRELOAD="$CAPTURE_LIB${LD_PRELOAD:+:$LD_PRELOAD}"
    fi
    exec "$ARM64_DIR/steam" "$@"
fi

# Run bootstrapper/self-updater stage on the host first (avoids container bind-mount EXDEV on rename,
# completes in <0.4s when already up to date, and exits cleanly before loading steamui.so)
SKIP_HOST_BOOTSTRAP=0
for arg in "$@"; do
    case "$arg" in
        -version|--version|-h|--help|-shutdown|+quit|-exitsteam)
            SKIP_HOST_BOOTSTRAP=1
            break
            ;;
    esac
done
STEAM_PID_FILE="$HOME/.steam/steam.pid"
STEAM_ALREADY_RUNNING=0
if [ -f "$STEAM_PID_FILE" ]; then
    spid="$(cat "$STEAM_PID_FILE" 2>/dev/null || true)"
    if [ -n "$spid" ] && [ -r "/proc/$spid/comm" ] && [ "$(cat "/proc/$spid/comm" 2>/dev/null || true)" = "steam" ]; then
        STEAM_ALREADY_RUNNING=1
    fi
fi
if [ "$SKIP_HOST_BOOTSTRAP" -eq 0 ] && [ "$STEAM_ALREADY_RUNNING" -eq 0 ] && { [ -n "${DISPLAY-}" ] || [ -n "${WAYLAND_DISPLAY-}" ]; }; then
    "$ARM64_DIR/steam" -exitsteam || true
fi

# Ensure -arm64 runtime compatibility symlinks exist
PV_DIR="$ARM64_DIR/pv-runtime"
if [ -d "$PV_DIR/steam-runtime-steamrt" ]; then
    ln -sfn steam-runtime-steamrt "$PV_DIR/steam-runtime-steamrt-arm64"
    if [ -f "$PV_DIR/steam-runtime-steamrt.version.txt" ]; then
        ln -sfn steam-runtime-steamrt.version.txt "$PV_DIR/steam-runtime-steamrt-arm64.version.txt"
    fi
fi

# Ensure ~/.steam multi-arch SDK & runtime paths stay aligned across client self-updates
mkdir -p "$HOME/.steam"
ln -sfn "$STEAMROOT" "$HOME/.steam/root"
ln -sfn "$STEAMROOT" "$HOME/.steam/steam"
[ -d "$ARM64_DIR" ] && ln -sfn "$ARM64_DIR" "$HOME/.steam/bin64"
[ -d "$STEAMROOT/ubuntu12_32" ] && ln -sfn "$STEAMROOT/ubuntu12_32" "$HOME/.steam/bin32"
[ -d "$STEAMROOT/linux64" ] && ln -sfn "$STEAMROOT/linux64" "$HOME/.steam/sdk64"
[ -d "$STEAMROOT/linux32" ] && ln -sfn "$STEAMROOT/linux32" "$HOME/.steam/sdk32"
if [ -d "$STEAMROOT/linuxarm64" ]; then
    SDKARM64_DIR="$HOME/.steam/sdkarm64"
    if [ -L "$SDKARM64_DIR" ] || [ -f "$SDKARM64_DIR" ]; then
        rm -f "$SDKARM64_DIR"
    fi
    mkdir -p "$SDKARM64_DIR"
    for f in "$STEAMROOT/linuxarm64"/*; do
        [ -e "$f" ] || continue
        bn="$(basename "$f")"
        [ "$bn" = "steam-launch-wrapper" ] && continue
        ln -sfn "$f" "$SDKARM64_DIR/$bn"
    done
    if [ -L "$SDKARM64_DIR/steam-launch-wrapper" ] || [ ! -x "$SDKARM64_DIR/steam-launch-wrapper" ]; then
        rm -f "$SDKARM64_DIR/steam-launch-wrapper"
        cat <<'__SDKARM64_WRAPPER_EOF__' > "$SDKARM64_DIR/steam-launch-wrapper"
"""
    + SDKARM64_LAUNCH_WRAPPER_SCRIPT
    + r"""__SDKARM64_WRAPPER_EOF__
        chmod 0755 "$SDKARM64_DIR/steam-launch-wrapper"
    fi
fi

CEF_BIN_DIR="$HOME/.steam/cef-bin"
mkdir -p "$CEF_BIN_DIR"
if [ -L "$CEF_BIN_DIR/taskset" ] || [ ! -x "$CEF_BIN_DIR/taskset" ] || ! grep -q 'V4L2FlatStatefulVideoDecoder' "$CEF_BIN_DIR/taskset" 2>/dev/null; then
    rm -f "$CEF_BIN_DIR/taskset"
    cat <<'__CEF_TASKSET_EOF__' > "$CEF_BIN_DIR/taskset"
"""
    + CEF_TASKSET_WRAPPER_SCRIPT
    + r"""__CEF_TASKSET_EOF__
    chmod 0755 "$CEF_BIN_DIR/taskset"
fi

# Ensure persistent host FEXServer socket is active so x86_64/i386 binaries run inside pressure-vessel
if command -v FEXServer >/dev/null 2>&1; then
    FEXServer -p >/dev/null 2>&1 || true
fi

# Forward external Steam library mounts (outside $HOME) into pressure-vessel if configured
for vdf in "$STEAMROOT/steamapps/libraryfolders.vdf" "$STEAMROOT/config/libraryfolders.vdf"; do
    if [ -f "$vdf" ]; then
        while IFS= read -r libpath; do
            [ -n "$libpath" ] && [ -d "$libpath" ] || continue
            case "$libpath" in
                "$HOME"/*|"$HOME") ;;
                *)
                    case ":${STEAM_COMPAT_MOUNTS-}:" in
                        *":$libpath:"*) ;;
                        *) STEAM_COMPAT_MOUNTS="${STEAM_COMPAT_MOUNTS:+$STEAM_COMPAT_MOUNTS:}$libpath" ;;
                    esac
                    ;;
            esac
        done < <(sed -n 's/^[[:space:]]*"path"[[:space:]]*"\([^"]*\)".*/\1/p' "$vdf")
    fi
done
if [ -n "${STEAM_COMPAT_MOUNTS-}" ]; then
    export STEAM_COMPAT_MOUNTS
fi

if [ "${SDL_VIDEO_DRIVER-}" = "wayland" ]; then
    export SDL_VIDEO_DRIVER="wayland,x11"
fi
if [ "${SDL_VIDEODRIVER-}" = "wayland" ]; then
    export SDL_VIDEODRIVER="wayland,x11"
fi

exec "$ARM64_DIR/pv-run.sh" -- "$STEAMROOT/steamrt64/steam" "$@"
"""
)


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


def build_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    if not proxy_url:
        # Explicitly bypass OS/Registry ambient proxy so direct domestic CDNs run at full line rate.
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )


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


def fetch_bytes(
    url: str,
    proxy_url: str = "",
    prefer_direct: bool = False,
    timeout_s: int = 30,
    headers: dict[str, str] | None = None,
) -> bytes:
    hdrs = {"User-Agent": "DevKit-NativeSteam/1.0"}
    if headers:
        hdrs.update(headers)

    attempts: list[str] = []
    if prefer_direct or not proxy_url:
        attempts.append("")
        if proxy_url:
            attempts.append(proxy_url)
    else:
        attempts.append(proxy_url)
        attempts.append("")

    last_err: Exception | None = None
    for p_url in attempts:
        try:
            if p_url and is_socks_proxy(p_url):
                curl_bin = shutil.which("curl.exe") or shutil.which("curl")
                if not curl_bin:
                    raise RuntimeError(f"curl is required for SOCKS proxy {p_url}")
                cmd = [curl_bin, "-fsSL", "--max-time", str(timeout_s), "-x", p_url]
                for hk, hv in hdrs.items():
                    cmd.extend(["-H", f"{hk}: {hv}"])
                cmd.append(url)
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s + 10)
                if res.returncode != 0:
                    raise RuntimeError(res.stderr.decode("utf-8", "replace").strip() or f"curl rc={res.returncode}")
                return res.stdout

            opener = build_opener(p_url)
            req = urllib.request.Request(url, headers=hdrs)
            with opener.open(req, timeout=timeout_s) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Failed to fetch {url}: {last_err}")


def download_resumable(
    urls: list[str] | tuple[str, ...],
    dest: Path,
    expected_size: int = 0,
    expected_sha256: str = "",
    proxy_url: str = "",
    prefer_direct: bool = False,
    timeout_s: int = 45,
    max_retries: int = 20,
    user_agent: str = "Valve/Steam HTTP Client 1.0",
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        size_ok = expected_size <= 0 or dest.stat().st_size == expected_size
        sha_ok = not expected_sha256 or sha256_file(dest) == expected_sha256.lower()
        if size_ok and sha_ok:
            return
        dest.unlink()

    part = dest.with_name(dest.name + ".part")
    if expected_size > 0 and part.is_file() and part.stat().st_size > expected_size:
        part.unlink()

    route_candidates: list[str] = []
    if prefer_direct or not proxy_url:
        route_candidates.append("")
        if proxy_url:
            route_candidates.append(proxy_url)
    else:
        route_candidates.append(proxy_url)
        route_candidates.append("")

    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    attempt = 0
    while attempt < max_retries:
        have = part.stat().st_size if part.is_file() else 0
        if expected_size > 0 and have == expected_size:
            if expected_sha256:
                got = sha256_file(part)
                if got != expected_sha256.lower():
                    part.unlink(missing_ok=True)
                    attempt += 1
                    continue
            part.replace(dest)
            return

        url = urls[attempt % len(urls)]
        is_domestic = any(d in url for d in ("eccdnx.com", "bscstorage.net", "ustc.edu.cn", "tsinghua.edu.cn"))
        p_url = "" if is_domestic else route_candidates[(attempt // len(urls)) % len(route_candidates)]
        attempt += 1

        try:
            if p_url and is_socks_proxy(p_url):
                if not curl_bin:
                    raise RuntimeError(f"curl not found for SOCKS proxy {p_url}")
                cmd = [
                    curl_bin,
                    "-fSL",
                    "--connect-timeout",
                    "15",
                    "--speed-time",
                    "30",
                    "--speed-limit",
                    "8192",
                    "-A",
                    user_agent,
                    "-x",
                    p_url,
                ]
                if have > 0:
                    cmd.extend(["-C", str(have)])
                cmd.extend(["-o", str(part), url])
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
                if res.returncode != 0:
                    raise RuntimeError(res.stderr.decode("utf-8", "replace").strip() or f"curl rc={res.returncode}")
            else:
                opener = build_opener(p_url)
                headers = {"User-Agent": user_agent}
                if have > 0:
                    headers["Range"] = f"bytes={have}-"
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=timeout_s) as resp:
                    status = getattr(resp, "status", 200)
                    if have > 0 and status == 200:
                        part.unlink(missing_ok=True)
                        have = 0
                    elif have > 0 and status != 206:
                        raise RuntimeError(f"Unexpected HTTP {status} on Range resume")
                    mode = "ab" if have > 0 else "wb"
                    with part.open(mode) as fh:
                        while True:
                            buf = resp.read(256 * 1024)
                            if not buf:
                                break
                            fh.write(buf)

            now_size = part.stat().st_size if part.is_file() else 0
            if expected_size > 0 and now_size != expected_size:
                continue
            if expected_sha256:
                got = sha256_file(part)
                if got != expected_sha256.lower():
                    part.unlink(missing_ok=True)
                    raise RuntimeError(f"SHA-256 mismatch on {dest.name}: {got} != {expected_sha256}")
            part.replace(dest)
            return
        except Exception as exc:
            wait_s = min(8, 2 * min(attempt, 4))
            log(f"  retry {attempt}/{max_retries} for {dest.name} via {url}: {exc} (wait {wait_s}s)")
            time.sleep(wait_s)

    raise RuntimeError(f"Exhausted {max_retries} download retries for {dest.name}")


def parse_valve_manifest(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    block_re = re.compile(r'"([^"]+)"\s*\{([^{}]+)\}', re.MULTILINE)
    kv_re = re.compile(r'"([^"]+)"\s+"([^"]*)"')
    for match in block_re.finditer(text):
        kvs = dict(kv_re.findall(match.group(2)))
        if "file" in kvs and "size" in kvs and "sha2" in kvs:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", kvs["file"]) or kvs["file"] in (".", ".."):
                raise ValueError(f"Invalid Steam package filename: {kvs['file']!r}")
            if not re.fullmatch(r"[a-fA-F0-9]{64}", kvs["sha2"]):
                raise ValueError(f"Invalid Steam package SHA-256 for {kvs['file']}")
            entries.append(
                {
                    "section": match.group(1),
                    "file": kvs["file"],
                    "size": int(kvs["size"]),
                    "sha2": kvs["sha2"].lower(),
                }
            )
    if len(entries) < 15:
        raise RuntimeError(f"Unexpected entry count ({len(entries)}) in {VALVE_MANIFEST_NAME}")
    return entries


def resolve_fex_rootfs_meta(proxy_url: str = "") -> tuple[str, str]:
    last_err: Exception | None = None
    data: dict[str, Any] = {}
    for idx_url in FEX_ROOTFS_INDEX_URLS:
        try:
            raw = fetch_bytes(idx_url, proxy_url=proxy_url, prefer_direct=False, timeout_s=20)
            data = json.loads(raw.decode("utf-8"))
            break
        except Exception as exc:
            last_err = exc
    if not data:
        raise RuntimeError(f"Unable to fetch FEX RootFS_links.json: {last_err}")

    v1 = data.get("v1", data)
    candidates: list[tuple[int, str, str]] = []
    for name, info in v1.items():
        url = info.get("URL", "") if isinstance(info, dict) else str(info)
        if not url:
            continue
        low_name = name.lower()
        low_url = url.lower()
        if "ubuntu" not in low_name and "ubuntu" not in low_url:
            continue
        # Require SquashFS (.sqsh) so unsquashfs unpacks deterministically inside unprivileged/root envs
        if not low_url.endswith(".sqsh") and "squashfs" not in low_name:
            continue
        score = 0
        if "24.04" in low_name or "24_04" in low_url:
            score += 100
        elif "22.04" in low_name or "22_04" in low_url:
            score += 50
        candidates.append((score, name, url))

    if not candidates:
        raise RuntimeError("No Ubuntu SquashFS entry found in FEX RootFS_links.json")
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, chosen_name, chosen_url = candidates[0]
    return chosen_name, chosen_url


def resolve_fex_ppa_debs(codename: str, fex_pkg: str, proxy_url: str = "") -> list[dict[str, Any]]:
    pkgs_gz_url = f"{FEX_PPA_BASE}/dists/{codename}/main/binary-arm64/Packages.gz"
    compressed = fetch_bytes(pkgs_gz_url, proxy_url=proxy_url, prefer_direct=False, timeout_s=30)
    text = gzip.decompress(compressed).decode("utf-8", errors="replace")

    wanted = {fex_pkg, "fex-emu-binfmt32", "fex-emu-binfmt64", "fex-emu-wine"}
    best: dict[str, dict[str, Any]] = {}
    for stanza in text.split("\n\n"):
        if not stanza.strip():
            continue
        fields: dict[str, str] = {}
        for line in stanza.splitlines():
            if ":" in line and not line.startswith((" ", "\t")):
                k, v = line.split(":", 1)
                fields[k.strip()] = v.strip()
        pkg_name = fields.get("Package", "")
        if pkg_name in wanted and "Filename" in fields and "SHA256" in fields:
            best[pkg_name] = {
                "package": pkg_name,
                "version": fields.get("Version", ""),
                "filename": Path(fields["Filename"]).name,
                "url": f"{FEX_PPA_BASE}/{fields['Filename'].lstrip('/')}",
                "size": int(fields.get("Size", "0")),
                "sha256": fields["SHA256"].lower(),
            }

    missing = wanted - set(best.keys())
    if missing:
        raise RuntimeError(f"FEX PPA ({codename}) missing packages: {', '.join(sorted(missing))}")
    return [best[k] for k in sorted(best.keys())]


# ---------------------------------------------------------------------------
# On-board Helpers (Linux ARM64)
# ---------------------------------------------------------------------------


def resolve_target_user(explicit_user: str = "") -> tuple[str, int, int, Path]:
    import pwd

    candidates = [
        explicit_user.strip(),
        os.environ.get("SUDO_USER", "").strip(),
        "ubuntu",
    ]
    for name in candidates:
        if not name or name == "root":
            continue
        try:
            pw = pwd.getpwnam(name)
            return pw.pw_name, pw.pw_uid, pw.pw_gid, Path(pw.pw_dir)
        except KeyError:
            continue
    # Fallback to UID 1000 if present
    try:
        pw = pwd.getpwuid(1000)
        return pw.pw_name, pw.pw_uid, pw.pw_gid, Path(pw.pw_dir)
    except KeyError as exc:
        raise RuntimeError("Could not resolve non-root desktop user; pass --user <username>.") from exc


def run_root_cmd(cmd: list[str], timeout_s: int = 300, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    if os.geteuid() == 0:
        full_cmd = cmd
        stdin_text: str | None = None
    else:
        sudo_pw = os.environ.get("DEVKIT_SUDO_PASSWORD", "")
        if sudo_pw:
            full_cmd = ["sudo", "-S", "-p", "", *cmd]
            stdin_text = sudo_pw + "\n"
        else:
            if sys.stdin.isatty():
                subprocess.run(["sudo", "-v"], timeout=60, check=False)
            full_cmd = ["sudo", "-n", *cmd]
            stdin_text = None
    return subprocess.run(
        full_cmd,
        input=stdin_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout_s,
        env=env,
    )


def run_as_user(
    user: str,
    script: str,
    timeout_s: int = 300,
) -> subprocess.CompletedProcess[str]:
    if os.geteuid() != 0:
        import pwd

        if pwd.getpwuid(os.getuid()).pw_name != user:
            raise RuntimeError(f"Run as {user} or use sudo to select that user")
        cmd = ["bash", "-lc", script]
    else:
        cmd = ["su", "-", user, "-c", script]
    return subprocess.run(
        cmd,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout_s,
    )


def detect_ubuntu_codename() -> str:
    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        for line in os_rel.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VERSION_CODENAME="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "resolute"


def detect_fex_isa_package(override: str = "auto") -> str:
    if override != "auto":
        return f"fex-emu-{override}"
    cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore")
    features: set[str] = set()
    for line in cpuinfo.splitlines():
        if line.lower().startswith("features"):
            _, _, rhs = line.partition(":")
            features.update(rhs.strip().split())
    # Note: FEX PPA ships armv8.0, armv8.2 (used by QCS8550 & QCS6490), and armv8.4.
    # Avoid selecting armv8.4 unless atomic/uscat + flagm2 are uniformly supported across all big.LITTLE cores.
    if "asimddp" in features and "lrcpc" in features:
        return "fex-emu-armv8.2"
    return "fex-emu-armv8.0"


def probe_va_bits() -> int:
    # Probe whether userspace can map above 39-bit (512 GiB = 0x80_0000_0000)
    probe_code = (
        "import ctypes, mmap; "
        "libc = ctypes.CDLL('libc.so.6'); "
        "libc.mmap.restype = ctypes.c_void_p; "
        "libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]; "
        "libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]; "
        "hint = 0x10000000000; "
        "p = libc.mmap(ctypes.c_void_p(hint), 4096, 3, 0x22, -1, 0); "
        "ok = bool(p and p != ctypes.c_void_p(-1).value and p >= (1 << 39)); "
        "p and p != ctypes.c_void_p(-1).value and libc.munmap(ctypes.c_void_p(p), 4096); "
        "print(48 if ok else 39)"
    )
    res = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, timeout=10)
    try:
        return int(res.stdout.strip())
    except ValueError:
        return 0


def steam_cli_script(steam_sh: Path) -> str:
    # Valve's steam.sh resolves its runtime directory relative to $0.
    return f'#!/bin/sh\nexec {shlex.quote(str(steam_sh))} "$@"\n'


def board_collect_check(user: str, uid: int, gid: int, home: Path) -> dict[str, Any]:
    page_size = os.sysconf("SC_PAGE_SIZE")
    va_bits = probe_va_bits()
    ntsync_ok = Path("/dev/ntsync").exists()
    uinput_rule_ok = UINPUT_RULE_PATH.is_file()

    meminfo = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
    mem_kib = 0
    swap_kib = 0
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            mem_kib = int(line.split()[1])
        elif line.startswith("SwapTotal:"):
            swap_kib = int(line.split()[1])

    snapd_installed = (
        subprocess.run(["dpkg-query", "-W", "-f=${Status}", "snapd"], capture_output=True, text=True, timeout=10)
        .stdout.strip()
        == "install ok installed"
    )
    free_bytes = shutil.disk_usage(home if home.exists() else Path("/")).free

    fex_root = home / ".local/share/fex-emu/RootFS/fex-mesa"
    fex_cfg = home / ".config/fex-emu/Config.json"
    guestos_ok = GUESTOS_LINK.is_symlink() and GUESTOS_LINK.resolve() == fex_root.resolve()
    multilib_ok = (fex_root / "usr/lib/x86_64-linux-gnu").is_dir() and (fex_root / "usr/lib/i386-linux-gnu").is_dir()
    binfmt_ok = Path("/proc/sys/fs/binfmt_misc/FEX-x86_64").exists() and Path("/proc/sys/fs/binfmt_misc/FEX-x86").exists()

    x86_uname = ""
    if multilib_ok and binfmt_ok and (fex_root / "usr/bin/uname").exists():
        u_res = run_as_user(user, f"{shlex.quote(str(fex_root / 'usr/bin/uname'))} -srm", timeout_s=15)
        if u_res.returncode == 0:
            x86_uname = u_res.stdout.strip()

    host_vulkan_gpu = ""
    if shutil.which("vulkaninfo"):
        vk_res = run_as_user(
            user,
            "vulkaninfo --summary 2>/dev/null | grep -E 'deviceName|driverName|apiVersion' | head -n 6",
            timeout_s=20,
        )
        if vk_res.returncode == 0:
            host_vulkan_gpu = " | ".join(line.strip() for line in vk_res.stdout.splitlines() if line.strip())

    steam_root = home / ".local/share/Steam"
    steam_bin = steam_root / "steamrtarm64/steam"
    steam_sh = steam_root / "steam.sh"
    pv_run_sh = steam_root / "steamrtarm64/pv-run.sh"
    rt64_dir = steam_root / "steamrt64"
    rt64_bridge = rt64_dir / "steam"
    rt64_bridge_text = rt64_bridge.read_text(encoding="utf-8", errors="ignore") if rt64_bridge.is_file() else ""
    rt64_ok = (
        rt64_dir.is_dir()
        and not rt64_dir.is_symlink()
        and rt64_bridge.is_file()
        and not rt64_bridge.is_symlink()
        and os.access(rt64_bridge, os.X_OK)
        and (rt64_dir / "pv-runtime").is_symlink()
        and (rt64_dir / "pv-run.sh").is_file()
        and not (rt64_dir / "pv-run.sh").is_symlink()
        and rt64_bridge_text == STEAMRT64_BRIDGE_SCRIPT
    )
    pv_dir = steam_root / "steamrtarm64/pv-runtime"
    pv_runner = pv_dir / "steam-runtime-steamrt.sh"
    pv_unpacked = (pv_dir / "steam-runtime-steamrt/_v2-entry-point").is_file()
    pv_arm64_link_ok = (pv_dir / "steam-runtime-steamrt-arm64").is_symlink()
    dot_steam = home / ".steam"
    sdkarm64_dir = dot_steam / "sdkarm64"
    launch_wrapper = sdkarm64_dir / "steam-launch-wrapper"
    launch_wrapper_text = launch_wrapper.read_text(encoding="utf-8", errors="ignore") if launch_wrapper.is_file() else ""
    cef_taskset = dot_steam / "cef-bin/taskset"
    cef_taskset_text = cef_taskset.read_text(encoding="utf-8", errors="ignore") if cef_taskset.is_file() else ""
    sdk_links_ok = (
        sdkarm64_dir.is_dir()
        and not sdkarm64_dir.is_symlink()
        and (sdkarm64_dir / "steamclient.so").is_symlink()
        and launch_wrapper.is_file()
        and not launch_wrapper.is_symlink()
        and os.access(launch_wrapper, os.X_OK)
        and launch_wrapper_text == SDKARM64_LAUNCH_WRAPPER_SCRIPT
        and cef_taskset.is_file()
        and not cef_taskset.is_symlink()
        and os.access(cef_taskset, os.X_OK)
        and cef_taskset_text == CEF_TASKSET_WRAPPER_SCRIPT
        and (dot_steam / "sdk64").is_symlink()
        and (dot_steam / "sdk64").resolve() == (steam_root / "linux64").resolve()
        and (dot_steam / "sdk32").is_symlink()
        and (dot_steam / "sdk32").resolve() == (steam_root / "linux32").resolve()
        and (dot_steam / "bin64").is_symlink()
    )
    cli_launcher = home / ".local/bin/steam"
    cli_launcher_ok = (
        not cli_launcher.is_symlink()
        and cli_launcher.is_file()
        and os.access(cli_launcher, os.X_OK)
        and cli_launcher.read_bytes() == steam_cli_script(steam_sh).encode("utf-8")
    )
    desktop_file = home / ".local/share/applications/steam.desktop"
    desktop_ok = desktop_file.is_file()

    pv_fex_vulkan_ok = False
    pv_summary = ""
    missing_libs: list[str] = []
    if (
        pv_runner.is_file()
        and pv_run_sh.is_file()
        and pv_unpacked
        and pv_arm64_link_ok
        and guestos_ok
        and x86_uname
        and steam_bin.is_file()
    ):
        xdg_dir = Path(f"/run/user/{uid}")
        temp_xdg = False
        if not xdg_dir.is_dir():
            xdg_dir = Path(tempfile.mkdtemp(prefix=f"devkit-xdg-{uid}-"))
            if os.geteuid() == 0:
                os.chown(xdg_dir, uid, gid)
            temp_xdg = True
        try:
            inner_sh = (
                "set -e\n"
                "export PATH=\"$PATH:/run/host/usr/bin\"\n"
                "GUEST=''\n"
                "for root in /usr/share/guestos/fex-mesa /run/host/usr/share/guestos/fex-mesa; do\n"
                "  if [ -x \"$root/usr/bin/uname\" ]; then GUEST=\"$root\"; break; fi\n"
                "done\n"
                "[ -n \"$GUEST\" ]\n"
                "GUEST_UNAME=$(\"$GUEST/usr/bin/uname\" -m)\n"
                "echo \"PV_X86=$GUEST_UNAME\"\n"
                "if [ -x \"$GUEST/usr/bin/vulkaninfo\" ]; then\n"
                "  for icd in \"$GUEST/usr/share/vulkan/icd.d/freedreno_icd.x86_64.json\" \"$GUEST/usr/share/vulkan/icd.d/freedreno_icd.json\"; do\n"
                "    [ -r \"$icd\" ] || continue\n"
                "    if VK_OUT=$(env -u LD_LIBRARY_PATH -u VK_ICD_FILENAMES LC_ALL=C VK_DRIVER_FILES=\"$icd\" \"$GUEST/usr/bin/vulkaninfo\" --summary 2>/dev/null); then\n"
                "      printf '%s\\n' \"$VK_OUT\" | sed -n '/deviceName\\|driverName\\|driverInfo/s/^/PV_VK=/p'\n"
                "    fi\n"
                "    break\n"
                "  done\n"
                "fi\n"
                f"SR={shlex.quote(str(steam_root / 'steamrtarm64'))}\n"
                "LD_LIBRARY_PATH=\"$SR:$SR/libs\" ldd \"$SR/steam\" \"$SR/steamui.so\" \"$SR/steamwebhelper\" \"$SR/steamclient.so\" 2>/dev/null "
                "| grep 'not found' | sed 's/^/MISSING_LIB:/' || true\n"
            )
            fex_start = "FEXServer -p 10 >/dev/null 2>&1 & sleep 0.25" if temp_xdg else "FEXServer -p >/dev/null 2>&1 || true; sleep 0.15"
            fex_stop = "FEXServer -k >/dev/null 2>&1 || true" if temp_xdg else "true"
            pv_cmd = (
                f"export XDG_RUNTIME_DIR={shlex.quote(str(xdg_dir))}; "
                f"{fex_start}; "
                f"{shlex.quote(str(pv_runner))} -- bash -c {shlex.quote(inner_sh)}; "
                f"rc=$?; {fex_stop}; exit $rc"
            )
            pv_res = run_as_user(user, pv_cmd, timeout_s=45)
            pv_x86 = ""
            pv_vk: list[str] = []
            for raw_ln in pv_res.stdout.splitlines():
                ln = raw_ln.strip()
                if ln.startswith("PV_X86="):
                    pv_x86 = ln.split("=", 1)[1].strip()
                elif ln.startswith("PV_VK="):
                    pv_vk.append(" ".join(ln.split("=", 1)[1].split()))
                elif ln.startswith("MISSING_LIB:"):
                    missing_libs.append(ln.split(":", 1)[1].strip())
            pv_summary = " | ".join([f"guest={pv_x86 or 'N/A'}", *pv_vk])
            pv_fex_vulkan_ok = (
                pv_res.returncode == 0 and pv_x86 == "x86_64"
                and any(line.lower().startswith("drivername = turnip") for line in pv_vk)
            )
        finally:
            if temp_xdg:
                shutil.rmtree(xdg_dir, ignore_errors=True)

    platform_ready = (
        platform.machine() in ("aarch64", "arm64")
        and page_size == 4096
        and va_bits >= 48
        and ntsync_ok
        and not snapd_installed
    )
    installed_ready = (
        platform_ready
        and uinput_rule_ok
        and fex_cfg.is_file()
        and guestos_ok
        and multilib_ok
        and binfmt_ok
        and "x86_64" in x86_uname
        and steam_sh.is_file()
        and steam_bin.is_file()
        and rt64_ok
        and sdk_links_ok
        and pv_unpacked
        and pv_arm64_link_ok
        and desktop_ok
        and cli_launcher_ok
        and pv_fex_vulkan_ok
        and not missing_libs
    )

    return {
        "user": user,
        "home": str(home),
        "codename": detect_ubuntu_codename(),
        "fex_isa_package": detect_fex_isa_package(),
        "arch": platform.machine(),
        "kernel": platform.release(),
        "page_size": page_size,
        "va_bits": va_bits,
        "ntsync": ntsync_ok,
        "snapd_installed": snapd_installed,
        "ram_gib": round(mem_kib / (1024 * 1024), 2),
        "swap_gib": round(swap_kib / (1024 * 1024), 2),
        "free_gib": round(free_bytes / (1024**3), 2),
        "uinput_rule": uinput_rule_ok,
        "host_vulkan": host_vulkan_gpu,
        "binfmt_fex": binfmt_ok,
        "guestos_symlink": guestos_ok,
        "fex_multilib": multilib_ok,
        "fex_x86_64_uname": x86_uname,
        "steam_client_present": steam_bin.is_file() and rt64_ok and sdk_links_ok,
        "pv_runtime_present": pv_unpacked and pv_arm64_link_ok,
        "pv_container_smoke": pv_fex_vulkan_ok,
        "pv_container_detail": pv_summary,
        "missing_shared_libs": missing_libs,
        "desktop_launcher": desktop_ok and cli_launcher_ok,
        "platform_ready": platform_ready,
        "installed_ready": installed_ready,
    }


def print_check_report(report: dict[str, Any]) -> None:
    print("=== Native ARM64 Steam + FEX-Emu Status ===")
    print(f"  Target User / Home : {report['user']} ({report['home']})")
    print(f"  Kernel / Arch      : {report['kernel']} ({report['arch']}, Ubuntu {report['codename']})")
    print(
        f"  PageSize / VA / NT : {report['page_size']} B / {report['va_bits']}-bit VA / "
        f"/dev/ntsync={'OK' if report['ntsync'] else 'MISSING'}"
    )
    print(
        f"  Memory / Swap / FS : RAM {report['ram_gib']} GiB | Swap {report['swap_gib']} GiB | "
        f"Free disk {report['free_gib']} GiB"
    )
    if report["swap_gib"] < 1.0:
        print("  [WARN] Swap is 0 GiB; configuring NVMe/Optane swap (>= 8 GiB) is strongly recommended for large x86 games.")
    print(f"  Zero-Snap Policy   : {'OK (snapd not installed)' if not report['snapd_installed'] else 'WARN (snapd installed)'}")
    print(f"  Host Vulkan Driver : {report['host_vulkan'] or 'NOT DETECTED'}")
    print(
        f"  FEX-Emu & GuestOS  : binfmt={'OK' if report['binfmt_fex'] else 'NO'} | "
        f"guestos={'OK' if report['guestos_symlink'] else 'NO'} | "
        f"x86_64 uname='{report['fex_x86_64_uname'] or 'N/A'}'"
    )
    print(
        f"  Steam ARM64 Client : client={'OK' if report['steam_client_present'] else 'NO'} | "
        f"pv-runtime={'OK' if report['pv_runtime_present'] else 'NO'} | "
        f"launcher={'OK' if report['desktop_launcher'] else 'NO'}"
    )
    print(
        f"  SteamRT3 pv-wrap   : {'PASS' if report['pv_container_smoke'] else 'NOT READY'} "
        f"({report['pv_container_detail'] or 'N/A'})"
    )
    if report["missing_shared_libs"]:
        print(f"  Missing Libraries  : {report['missing_shared_libs']}")
    print(f"  Overall Readiness  : {'READY' if report['installed_ready'] else 'INCOMPLETE'}")


def remove_existing_path(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def extract_zip_normalized(zpath: Path, dest_root: Path) -> tuple[int, int]:
    dest_root = dest_root.resolve()
    file_cnt = 0
    bs_fixed = 0
    with zipfile.ZipFile(zpath, "r") as zf:
        for info in zf.infolist():
            raw_name = info.filename
            norm_name = raw_name.replace("\\", "/")
            if "\\" in raw_name:
                bs_fixed += 1
            relative_path = PurePosixPath(norm_name)
            if not relative_path.parts or relative_path.is_absolute() or ".." in relative_path.parts:
                raise ValueError(f"Unsafe Steam package member: {raw_name!r}")
            target_path = dest_root / relative_path
            if not target_path.parent.resolve().is_relative_to(dest_root):
                raise ValueError(f"Steam package member crosses the installation directory: {raw_name!r}")
            unix_attr = info.external_attr >> 16
            is_dir = norm_name.endswith("/") or stat.S_ISDIR(unix_attr)
            is_lnk = stat.S_ISLNK(unix_attr)

            if is_dir:
                if not target_path.resolve().is_relative_to(dest_root):
                    raise ValueError(f"Steam package directory crosses the installation directory: {raw_name!r}")
                target_path.mkdir(parents=True, exist_ok=True)
                continue

            target_path.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(info)

            if is_lnk:
                link_target = data.decode("utf-8").replace("\\", "/")
                if not (target_path.parent / link_target).resolve().is_relative_to(dest_root):
                    raise ValueError(f"Steam package symlink crosses the installation directory: {raw_name!r}")
                remove_existing_path(target_path)
                os.symlink(link_target, target_path)
                file_cnt += 1
                continue

            if target_path.exists() or target_path.is_symlink():
                remove_existing_path(target_path)
            target_path.write_bytes(data)

            is_exec_payload = data.startswith(b"\x7fELF") or data.startswith(b"#!") or target_path.suffix == ".sh"
            mode = 0o755 if is_exec_payload or unix_attr & 0o111 else 0o644
            os.chmod(target_path, mode)
            file_cnt += 1
    return file_cnt, bs_fixed


def write_managed_file(path: Path, content: str, mode: int) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        staged = Path(out.name)
        try:
            out.write(content.encode("utf-8"))
            out.close()
            staged.chmod(mode)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def replace_managed_symlink(path: Path, target: str) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        staged = Path(work) / path.name
        staged.symlink_to(target)
        staged.replace(path)


def configure_guest_rootfs(home_path: str, archive_path: str) -> None:
    home = Path(home_path)
    rootfs = home / ".local/share/fex-emu/RootFS/fex-mesa"
    config_path = home / ".config/fex-emu/Config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    user_settings = config.setdefault("Config", {})
    for name, value in FEX_CONFIG_JSON["Config"].items():
        user_settings.setdefault(name, value)
    user_settings["RootFS"] = "fex-mesa"

    if archive_path:
        rootfs.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="fex-mesa.unpack-", dir=rootfs.parent) as work:
            payload = Path(work) / "rootfs"
            result = subprocess.run(
                ["unsquashfs", "-n", "-p", "2", "-d", str(payload), archive_path],
                capture_output=True, text=True, timeout=600,
            )
            if result.returncode:
                raise RuntimeError(f"unsquashfs failed:\n{result.stdout}{result.stderr}")
            for arch in ("x86_64", "i386"):
                if not (payload / f"usr/lib/{arch}-linux-gnu").is_dir():
                    raise RuntimeError(f"Guest RootFS is missing {arch} libraries")
            previous = None
            if rootfs.exists() or rootfs.is_symlink():
                backup_dir = Path(tempfile.mkdtemp(prefix="fex-mesa.previous-", dir=rootfs.parent))
                previous = backup_dir / "rootfs"
                rootfs.rename(previous)
            try:
                payload.rename(rootfs)
            except OSError:
                if previous is not None:
                    previous.rename(rootfs)
                    previous.parent.rmdir()
                raise
            if previous is not None:
                log(f"Previous FEX Guest RootFS retained at {previous}")

    config_path.parent.mkdir(parents=True, exist_ok=True)
    write_managed_file(config_path, json.dumps(config, indent=2) + "\n", 0o644)


def steam_package_matches(path: Path, entry: dict[str, Any]) -> bool:
    return path.is_file() and path.stat().st_size == entry["size"] and sha256_file(path) == entry["sha2"]


def install_steam_archives(home_path: str, cache_path: str, skip_extraction: str) -> None:
    steam_root = Path(home_path) / ".local/share/Steam"
    pkg_dir = steam_root / "package"
    cache = Path(cache_path)
    manifest = (cache / VALVE_MANIFEST_NAME).read_text(encoding="utf-8")
    entries = parse_valve_manifest(manifest)
    pkg_dir.mkdir(parents=True, exist_ok=True)

    for entry in entries:
        name = entry["file"]
        src = cache / name
        if not steam_package_matches(src, entry):
            raise RuntimeError(f"Steam package no longer matches the manifest: {name}")
        dest = pkg_dir / name
        if dest.is_symlink() or not steam_package_matches(dest, entry):
            with tempfile.TemporaryDirectory(dir=pkg_dir) as work:
                staged = Path(work) / name
                shutil.copyfile(src, staged)
                staged.chmod(0o644)
                staged.replace(dest)

    if skip_extraction == "1":
        log("[5/6] Steam ARM64 archives match installed manifest; refreshing launchers...")
        return
    total_files = total_normalized = 0
    for entry in entries:
        extracted, normalized = extract_zip_normalized(cache / entry["file"], steam_root)
        total_files += extracted
        total_normalized += normalized
    write_managed_file(pkg_dir / VALVE_MANIFEST_NAME, manifest, 0o644)
    write_managed_file(pkg_dir / "beta", "publicbeta\n", 0o644)
    log(f"[5/6] Extracted {total_files} entries across {len(entries)} archives (normalized {total_normalized} backslash paths)")


def install_launchers(home_path: str) -> None:
    home = Path(home_path)
    steam_root = home / ".local/share/Steam"
    pv_run = steam_root / "steamrtarm64/pv-run.sh"
    if not (steam_root / "steam.sh").is_file() or not pv_run.is_file():
        raise RuntimeError("The ARM64 Steam client and its pv-run.sh must already be installed")
    bridge = steam_root / "steamrt64/steam"
    if not bridge.parent.is_symlink() and bridge.is_file():
        with bridge.open("rb") as current:
            if current.read(4) == b"\x7fELF":
                raise RuntimeError("Steam ships a native steamrt64 client in this version. Review the compatibility bridge before replacing it.")

    for rel_exec in (
        "steam.sh",
        "steam_msg.sh",
        "steamrtarm64/steam",
        "steamrtarm64/steamwebhelper",
        "steamrtarm64/steamwebhelper.sh",
        "steamrtarm64/reaper",
        "steamrtarm64/pv-run.sh",
        "steamrtarm64/steam-runtime-steamrt.sh",
        "steamrtarm64/pv-runtime/steam-runtime-steamrt.sh",
        "linuxarm64/steam-launch-wrapper",
        "linuxarm64/pw-audio-namespace",
        "linuxarm64/steamerrorreporter",
        "linux64/steamerrorreporter",
    ):
        ep = steam_root / rel_exec
        if ep.is_file() and not ep.is_symlink():
            ep.chmod(0o755)

    # Build steamrt64/ bridge directory so Valve's unmodified steam.sh seamlessly runs
    # host-side self-updates (-exitsteam) and then enters SteamRT3c (steamrtarm64/pv-run.sh)
    rt64_dir = steam_root / "steamrt64"
    if rt64_dir.is_symlink() or rt64_dir.is_file():
        rt64_dir.unlink()
    rt64_dir.mkdir(parents=True, exist_ok=True)
    replace_managed_symlink(rt64_dir / "pv-runtime", "../steamrtarm64/pv-runtime")
    # BVerifyInstalledFiles expects steamrt64/pv-run.sh as a regular non-symlink file
    rt64_pv_run = rt64_dir / "pv-run.sh"
    write_managed_file(rt64_pv_run, pv_run.read_text(encoding="utf-8"), 0o755)
    rt64_bridge = rt64_dir / "steam"
    write_managed_file(rt64_bridge, STEAMRT64_BRIDGE_SCRIPT, 0o755)

    dot_steam = home / ".steam"
    dot_steam.mkdir(parents=True, exist_ok=True)
    dot_links = [
        ("root", steam_root),
        ("steam", steam_root),
        ("bin64", steam_root / "steamrtarm64"),
        ("sdk64", steam_root / "linux64"),
        ("sdk32", steam_root / "linux32"),
    ]
    if (steam_root / "ubuntu12_32").is_dir():
        dot_links.append(("bin32", steam_root / "ubuntu12_32"))
    for lname, ltarget in dot_links:
        lp = dot_steam / lname
        replace_managed_symlink(lp, str(ltarget))

    sdkarm64_dir = dot_steam / "sdkarm64"
    if sdkarm64_dir.is_symlink() or sdkarm64_dir.is_file():
        sdkarm64_dir.unlink()
    sdkarm64_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted((steam_root / "linuxarm64").iterdir()):
        if item.name == "steam-launch-wrapper":
            continue
        dst_item = sdkarm64_dir / item.name
        replace_managed_symlink(dst_item, str(item))
    sdkarm64_wrapper = sdkarm64_dir / "steam-launch-wrapper"
    write_managed_file(sdkarm64_wrapper, SDKARM64_LAUNCH_WRAPPER_SCRIPT, 0o755)

    cef_bin_dir = dot_steam / "cef-bin"
    cef_bin_dir.mkdir(parents=True, exist_ok=True)
    cef_taskset = cef_bin_dir / "taskset"
    write_managed_file(cef_taskset, CEF_TASKSET_WRAPPER_SCRIPT, 0o755)

    local_bin = home / ".local/bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    write_managed_file(local_bin / "steam", steam_cli_script(steam_root / "steam.sh"), 0o755)
    for directory in (steam_root, rt64_dir, dot_steam, sdkarm64_dir, cef_bin_dir):
        if not directory.is_symlink():
            directory.chmod(stat.S_IMODE(directory.stat().st_mode) & ~0o022)

    icon_val = "steam"
    tray_png = steam_root / "public/steam_tray_mono.png"
    if tray_png.is_file():
        icon_val = str(tray_png)
    else:
        for png in sorted((steam_root / "public").glob("*steam*.png")):
            icon_val = str(png)
            break

    apps_dir = home / ".local/share/applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    (apps_dir / "steam-arm64.desktop").unlink(missing_ok=True)
    desktop_path = apps_dir / "steam.desktop"
    write_managed_file(
        desktop_path,
        f"""[Desktop Entry]
Name=Steam
Comment=Application for managing and playing games on Steam
Exec={steam_root / 'steam.sh'} %U
Icon={icon_val}
Terminal=false
Type=Application
Categories=Network;FileTransfer;Game;
MimeType=x-scheme-handler/steam;x-scheme-handler/steamlink;
StartupWMClass=steam
""",
        0o644,
    )
    pv_dir = steam_root / "steamrtarm64/pv-runtime"
    for source, link in (
        ("steam-runtime-steamrt", "steam-runtime-steamrt-arm64"),
        ("steam-runtime-steamrt.version.txt", "steam-runtime-steamrt-arm64.version.txt"),
    ):
        if (pv_dir / source).exists():
            replace_managed_symlink(pv_dir / link, source)
    if shutil.which("update-desktop-database"):
        subprocess.run(
            ["update-desktop-database", str(apps_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )




def run_user_payload(user: str, work_dir: Path, action: str, *args: str, timeout_s: int) -> None:
    copied_script = work_dir / "install_native_steam.py"
    if not copied_script.is_file():
        shutil.copyfile(SCRIPT_PATH, copied_script)
        copied_script.chmod(0o644)
    code = "import runpy, sys; runpy.run_path(sys.argv[1])[sys.argv[2]](*sys.argv[3:])"
    cmd = shlex.join([sys.executable, "-c", code, str(copied_script), action, *args])
    result = run_as_user(user, cmd, timeout_s=timeout_s)
    if result.returncode:
        raise RuntimeError(f"Steam user payload {action} failed:\n{result.stdout}")
    if result.stdout:
        log(result.stdout.rstrip())


def board_repair_launchers(args: argparse.Namespace) -> int:
    user, uid, gid, home = resolve_target_user(args.user)
    active_steam = subprocess.run(["pgrep", "-u", str(uid), "-x", "steam"],
                                  capture_output=True, timeout=5)
    if active_steam.returncode != 1:
        raise RuntimeError("Exit Steam before refreshing its launchers")
    with tempfile.TemporaryDirectory(prefix="devkit-steam-launchers-", dir="/var/tmp") as workspace:
        work_dir = Path(workspace)
        work_dir.chmod(0o755)
        run_user_payload(user, work_dir, "install_launchers", str(home), timeout_s=40)
    report = board_collect_check(user, uid, gid, home)
    print_check_report(report)
    return 0 if report["installed_ready"] else 1


def board_install(args: argparse.Namespace) -> int:
    user, uid, gid, home = resolve_target_user(args.user)
    proxy_url = normalize_proxy_url(args.proxy)
    stage_dir = Path(args.stage_dir).resolve() if args.stage_dir else None

    log(f"[1/6] Running pre-flight checks for user '{user}' ({home})...")
    pre = board_collect_check(user, uid, gid, home)
    if not pre["platform_ready"]:
        raise RuntimeError(
            f"Kernel/platform prerequisites failed: arch={pre['arch']}, page_size={pre['page_size']}, "
            f"va_bits={pre['va_bits']}, ntsync={pre['ntsync']}, snapd={pre['snapd_installed']}"
        )
    if pre["installed_ready"] and not args.force:
        log("Native ARM64 Steam + FEX-Emu is already installed and verified! (pass --force to reinstall)")
        print_check_report(pre)
        return 0

    free_bytes = shutil.disk_usage(home).free
    if not pre["fex_multilib"] and not pre["steam_client_present"] and free_bytes < MIN_FREE_BYTES:
        raise RuntimeError(
            f"Insufficient free disk space on {home}: {free_bytes / (1024**3):.2f} GiB < 5.50 GiB required"
        )
    if pre["swap_gib"] < 1.0:
        log("WARN: No active Swap detected (SwapTotal=0). Heavy x86 games under FEX/Proton should have >=8 GiB NVMe/Optane Swap.")

    codename = pre["codename"]
    fex_pkg = detect_fex_isa_package(args.fex_arch)
    work_dir = Path(tempfile.mkdtemp(prefix="devkit-native-steam-", dir="/var/tmp"))
    os.chmod(work_dir, 0o755)

    try:
        # Step 2: udev uinput rule + FEX-Emu & Ubuntu support packages
        log(f"[2/6] Configuring /dev/uinput rule, FEX PPA ({codename}), and {fex_pkg}...")
        staged_key = stage_dir / "fex-emu.asc" if (stage_dir and (stage_dir / "fex-emu.asc").is_file()) else None
        if staged_key:
            asc_bytes = staged_key.read_bytes()
        else:
            asc_bytes = fetch_bytes(FEX_GPG_KEY_URL, proxy_url=proxy_url, prefer_direct=False, timeout_s=30)
        asc_tmp = work_dir / "fex-emu.asc"
        asc_tmp.write_bytes(asc_bytes)

        uinput_tmp = work_dir / "70-steam-uinput.rules"
        uinput_tmp.write_text(UINPUT_RULE_CONTENT, encoding="utf-8")
        fex_list_tmp = work_dir / "fex-emu.list"
        fex_list_tmp.write_text(
            f"deb [arch=arm64 signed-by={FEX_KEYRING_PATH}] {FEX_PPA_BASE} {codename} main\n",
            encoding="utf-8",
        )

        staged_debs = sorted(stage_dir.glob("fex-emu-*.deb")) if stage_dir and stage_dir.is_dir() else []
        apt_proxy_opts: list[str] = []
        if proxy_url and not is_socks_proxy(proxy_url) and not staged_debs:
            apt_proxy_opts = [
                "-o",
                f"Acquire::http::Proxy={proxy_url}",
                "-o",
                f"Acquire::https::Proxy={proxy_url}",
            ]

        setup_root_sh = f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
install -d -m 0755 /etc/apt/keyrings /etc/udev/rules.d
install -m 0644 {shlex.quote(str(uinput_tmp))} {shlex.quote(str(UINPUT_RULE_PATH))}
udevadm control --reload-rules || true
udevadm trigger --sysname-match=uinput || true
gpg --dearmor --yes -o {shlex.quote(str(FEX_KEYRING_PATH))} {shlex.quote(str(asc_tmp))}
chmod 0644 {shlex.quote(str(FEX_KEYRING_PATH))}
install -m 0644 {shlex.quote(str(fex_list_tmp))} {shlex.quote(str(FEX_LIST_PATH))}
"""
        r_setup = run_root_cmd(["bash", "-c", setup_root_sh], timeout_s=120)
        if r_setup.returncode != 0:
            raise RuntimeError(f"Root setup failed:\n{r_setup.stdout}")

        required_pkgs = [*HOST_SUPPORT_PACKAGES, fex_pkg, "fex-emu-binfmt32", "fex-emu-binfmt64", "fex-emu-wine"]
        all_pkgs_present = True
        for pkg_name in required_pkgs:
            q_res = subprocess.run(
                ["dpkg-query", "-W", "-f=${Status}", pkg_name],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if q_res.stdout.strip() != "install ok installed":
                all_pkgs_present = False
                break

        if all_pkgs_present and not args.force and not staged_debs:
            log("  All host support & FEX-Emu APT packages are already installed; skipping apt-get update.")
        else:
            if staged_debs:
                # Update only standard Ubuntu lists (skip slow Launchpad PPA hit when .debs are already staged)
                deb_args = [str(p) for p in staged_debs]
                apt_sh = (
                    "set -euo pipefail\nexport DEBIAN_FRONTEND=noninteractive\n"
                    "dpkg --configure -a\n"
                    "apt-get update -o Dir::Etc::sourcelist=/etc/apt/sources.list "
                    "-o Dir::Etc::sourceparts=/dev/null -o APT::Get::List-Cleanup=0 || apt-get update\n"
                    f"apt-get install -y --no-install-recommends {' '.join(HOST_SUPPORT_PACKAGES)} "
                    f"{' '.join(shlex.quote(d) for d in deb_args)}\n"
                )
            else:
                apt_opts_str = " ".join(shlex.quote(x) for x in apt_proxy_opts)
                fex_pkgs = f"{fex_pkg} fex-emu-binfmt32 fex-emu-binfmt64 fex-emu-wine"
                apt_sh = (
                    "set -euo pipefail\nexport DEBIAN_FRONTEND=noninteractive\n"
                    "dpkg --configure -a\n"
                    f"apt-get {apt_opts_str} update\n"
                    f"apt-get {apt_opts_str} install -y --no-install-recommends {' '.join(HOST_SUPPORT_PACKAGES)} {fex_pkgs}\n"
                )
            r_apt = run_root_cmd(["bash", "-c", apt_sh], timeout_s=900)
            if r_apt.returncode != 0:
                raise RuntimeError(f"APT package installation failed:\n{r_apt.stdout}")

        # Step 3: FEX x86_64/i386 Guest RootFS (fex-mesa) + /usr/share/guestos/fex-mesa
        fex_rootfs_dir = home / ".local/share/fex-emu/RootFS/fex-mesa"
        need_fex_unpack = args.force or not (
            (fex_rootfs_dir / "usr/lib/x86_64-linux-gnu").is_dir()
            and (fex_rootfs_dir / "usr/lib/i386-linux-gnu").is_dir()
        )
        sqsh_path = None
        if need_fex_unpack:
            staged_sqsh = stage_dir / "fex-rootfs.sqsh" if (stage_dir and (stage_dir / "fex-rootfs.sqsh").is_file()) else None
            if staged_sqsh:
                sqsh_path = staged_sqsh
                log(f"[3/6] Using host-staged FEX Guest RootFS ({sqsh_path.stat().st_size / 1048576:.1f} MiB)...")
            else:
                r_name, r_url = resolve_fex_rootfs_meta(proxy_url=proxy_url)
                sqsh_path = work_dir / "fex-rootfs.sqsh"
                log(f"[3/6] Downloading FEX Guest RootFS '{r_name}' ({r_url})...")
                download_resumable(
                    [r_url],
                    sqsh_path,
                    proxy_url=proxy_url,
                    prefer_direct=False,
                    timeout_s=60,
                    user_agent="DevKit-NativeSteam/1.0",
                )
            with sqsh_path.open("rb") as sfh:
                if sfh.read(4) != b"hsqs":
                    raise RuntimeError(f"{sqsh_path} is not a valid SquashFS image (missing 'hsqs' magic)")

            log("  Unpacking SquashFS to ~/.local/share/fex-emu/RootFS/fex-mesa...")
        else:
            log("[3/6] Reusing ~/.local/share/fex-emu/RootFS/fex-mesa...")
        run_user_payload(user, work_dir, "configure_guest_rootfs", str(home),
                         str(sqsh_path) if sqsh_path is not None else "", timeout_s=620)

        guestos_sh = (
            f"set -euo pipefail\n"
            f"install -d -m 0755 {shlex.quote(str(GUESTOS_DIR))}\n"
            f"ln -sfnT {shlex.quote(str(fex_rootfs_dir))} {shlex.quote(str(GUESTOS_LINK))}\n"
        )
        r_guest = run_root_cmd(["bash", "-c", guestos_sh], timeout_s=30)
        if r_guest.returncode != 0:
            raise RuntimeError(f"Failed to configure {GUESTOS_LINK}:\n{r_guest.stdout}")

        # Step 4: Valve Native ARM64 Steam (steam_client_publicbeta_linuxarm64)
        steam_root = home / ".local/share/Steam"
        pkg_dir = steam_root / "package"
        steam_cache = stage_dir / "steam-cache" if (stage_dir and (stage_dir / "steam-cache").is_dir()) else (work_dir / "steam-cache")
        steam_cache.mkdir(parents=True, exist_ok=True)

        cdn_urls = [*VALVE_DOMESTIC_CDNS, *VALVE_GLOBAL_CDNS]
        manifest_file = steam_cache / VALVE_MANIFEST_NAME
        if not manifest_file.is_file() or manifest_file.stat().st_size < 100:
            manifest_bytes = fetch_bytes(
                f"{VALVE_DOMESTIC_CDNS[0]}/{VALVE_MANIFEST_NAME}",
                proxy_url=proxy_url,
                prefer_direct=True,
                timeout_s=20,
                headers={"User-Agent": "Valve/Steam HTTP Client 1.0"},
            )
            manifest_file.write_bytes(manifest_bytes)
        manifest_text = manifest_file.read_text(encoding="utf-8")
        entries = parse_valve_manifest(manifest_text)

        # Reuse any already-verified packages inside ~/.local/share/Steam/package/
        todo: list[dict[str, Any]] = []
        for entry in entries:
            fname = entry["file"]
            installed_pkg = pkg_dir / fname
            cached_pkg = steam_cache / fname
            if steam_package_matches(cached_pkg, entry):
                continue
            if steam_package_matches(installed_pkg, entry):
                shutil.copyfile(installed_pkg, cached_pkg)
                continue
            todo.append(entry)

        log(
            f"[4/6] Steam ARM64 packages: {len(entries) - len(todo)}/{len(entries)} cached/verified; "
            f"downloading {len(todo)} package(s)..."
        )
        if todo:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futures = [
                    pool.submit(
                        download_resumable,
                        [f"{base}/{e['file']}" for base in cdn_urls],
                        steam_cache / e["file"],
                        e["size"],
                        e["sha2"],
                        proxy_url,
                        True,
                    )
                    for e in todo
                ]
                for fut in concurrent.futures.as_completed(futures):
                    fut.result()

        installed_manifest = pkg_dir / VALVE_MANIFEST_NAME
        same_manifest = (
            not args.force
            and not todo
            and installed_manifest.is_file()
            and installed_manifest.read_text(encoding="utf-8", errors="ignore") == manifest_text
            and (steam_root / "steamrtarm64/steam").is_file()
        )

        run_user_payload(user, work_dir, "install_steam_archives", str(home), str(steam_cache),
                         str(int(same_manifest)), timeout_s=300)

        # Unpack SteamRT3arm64 pressure-vessel runtime if needed and ensure -arm64 symlinks exist
        pv_dir = steam_root / "steamrtarm64/pv-runtime"
        pv_tar_outer = steam_root / "steamrtarm64/steam-runtime-steamrt.tar.xz"
        pv_unpack_outer = steam_root / "steamrtarm64/steam-runtime-steamrt.sh"
        pv_tar_inner = pv_dir / "steam-runtime-steamrt.tar.xz"
        pv_unpack_inner = pv_dir / "steam-runtime-steamrt.sh"
        if (pv_tar_outer.is_file() or not (pv_dir / "steam-runtime-steamrt").is_dir()) and pv_unpack_outer.is_file():
            log("  Unpacking SteamRT3arm64 pressure-vessel runtime...")
            r_pv = run_as_user(
                user,
                f"{shlex.quote(str(pv_unpack_outer))} "
                f"--unpack-dir={shlex.quote(str(steam_root / 'steamrtarm64'))} "
                "--runtime=steam-runtime-steamrt",
                timeout_s=300,
            )
            if r_pv.returncode != 0:
                raise RuntimeError(f"steam-runtime-steamrt.sh unpack failed:\n{r_pv.stdout}")
        elif (pv_tar_inner.is_file() or not (pv_dir / "steam-runtime-steamrt").is_dir()) and pv_unpack_inner.is_file():
            log("  Unpacking SteamRT3arm64 pressure-vessel runtime (pv-runtime/)...")
            r_pv = run_as_user(
                user,
                f"{shlex.quote(str(pv_unpack_inner))} "
                f"--unpack-dir={shlex.quote(str(pv_dir))} "
                "--runtime=steam-runtime-steamrt",
                timeout_s=300,
            )
            if r_pv.returncode != 0:
                raise RuntimeError(f"pv-runtime/steam-runtime-steamrt.sh unpack failed:\n{r_pv.stdout}")

        run_user_payload(user, work_dir, "install_launchers", str(home), timeout_s=40)

        log("[6/6] Running post-install smoke verification (FEX + SteamRT3 pressure-vessel + Turnip Vulkan)...")
        post = board_collect_check(user, uid, gid, home)
        print_check_report(post)
        if not post["installed_ready"]:
            raise RuntimeError("Post-install verification did not pass all readiness checks.")
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def board_uninstall(args: argparse.Namespace) -> int:
    user, _, _, home = resolve_target_user(args.user)
    log(f"Uninstalling Native ARM64 Steam + FEX-Emu user payloads for '{user}' ({home})...")

    for rel in (
        ".local/share/Steam",
        ".steam",
        ".local/bin/steam",
        ".local/share/applications/steam.desktop",
        ".local/share/applications/steam-arm64.desktop",
        ".local/share/fex-emu/RootFS/fex-mesa",
        ".config/fex-emu",
    ):
        remove_existing_path(home / rel)

    fex_parent = home / ".local/share/fex-emu"
    if fex_parent.is_dir():
        shutil.rmtree(fex_parent, ignore_errors=True)

    cleanup_root_sh = f"""set -euo pipefail
rm -f {shlex.quote(str(GUESTOS_LINK))} {shlex.quote(str(UINPUT_RULE_PATH))}
rmdir {shlex.quote(str(GUESTOS_DIR))} 2>/dev/null || true
udevadm control --reload-rules || true
"""
    if not args.keep_fex_packages:
        cleanup_root_sh += f"""export DEBIAN_FRONTEND=noninteractive
apt-get purge -y 'fex-emu*' 2>/dev/null || true
rm -f {shlex.quote(str(FEX_LIST_PATH))} {shlex.quote(str(FEX_KEYRING_PATH))}
"""
    res = run_root_cmd(["bash", "-c", cleanup_root_sh], timeout_s=300)
    if res.returncode != 0:
        raise RuntimeError(f"Root uninstall cleanup failed:\n{res.stdout}")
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
            val = line.split(":", 1)[1].strip().strip('"').strip("'")
            return val
    return ""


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
        serial = args.serial or read_board_default_serial(args.board)
        remote = RemoteTarget("adb", serial)

    # Write LF-normalized copy of this script to push cleanly even from Windows
    with tempfile.TemporaryDirectory(prefix="devkit-host-steam-") as tmp_str:
        tmp_dir = Path(tmp_str)
        lf_script = tmp_dir / "install_native_steam.py"
        lf_script.write_bytes(SCRIPT_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8"))
        created = remote.run("mktemp -d /var/tmp/devkit-steam-XXXXXXXX", timeout_s=15)
        remote_dir = created.stdout.strip()
        if created.returncode or not re.fullmatch(r"/var/tmp/devkit-steam-[a-zA-Z0-9]{8}", remote_dir):
            raise RuntimeError(f"Could not create a Steam staging directory: {created.stdout}")
        remote_script = f"{remote_dir}/install_native_steam.py"
        remote_stage = f"{remote_dir}/stage"

        try:
            remote.push(lf_script, remote_script, timeout_s=30)
            prepared = remote.run(f"chmod 0755 {remote_dir} && chmod 0644 {remote_script}", timeout_s=15)
            if prepared.returncode:
                raise RuntimeError(f"Could not set Steam staging permissions: {prepared.stdout}")
            user_flag = f"--user {shlex.quote(args.user)}" if args.user else ""
            if args.action == "check":
                json_flag = "--json" if args.json else ""
                res = remote.run(
                    f"python3 {remote_script} --on-board --check {user_flag} {json_flag}",
                    timeout_s=90,
                    stream=not args.json,
                )
                if args.json:
                    sys.stdout.write(res.stdout)
                return res.returncode

            if args.action == "repair-launchers":
                res = remote.run(
                    f"python3 {remote_script} --on-board --repair-launchers {user_flag}",
                    timeout_s=120,
                    stream=True,
                )
                return res.returncode

            if args.action == "uninstall":
                keep_flag = "--keep-fex-packages" if args.keep_fex_packages else ""
                res = remote.run(
                    f"python3 {remote_script} --on-board --uninstall {user_flag} {keep_flag}",
                    timeout_s=360,
                    stream=True,
                )
                return res.returncode

            # Action == install: first query target board's current readiness in JSON
            probe = remote.run(f"python3 {remote_script} --on-board --check --json {user_flag}", timeout_s=90)
            if probe.returncode not in (0, 1):
                raise RuntimeError(f"Board readiness probe failed:\n{probe.stdout}")
            state = json.loads(probe.stdout)
            if not state.get("platform_ready"):
                print_check_report(state)
                raise RuntimeError("Target board kernel/platform does not meet Native ARM64 Steam prerequisites.")
            if state.get("installed_ready") and not args.force:
                log("Target board already has Native ARM64 Steam + FEX-Emu installed and verified!")
                print_check_report(state)
                return 0

            # Decide whether to pre-stage downloads on the host:
            # Always stage on host when --proxy or --host-stage is specified, or when board lacks WAN route.
            wan_probe = remote.run("ip route show default 2>/dev/null | head -n 1", timeout_s=15)
            board_has_default_route = bool(wan_probe.stdout.strip())
            use_host_stage = bool(proxy_url or args.host_stage or not board_has_default_route)

            stage_flag = ""
            if use_host_stage:
                board_tag = args.board or "shared"
                host_cache = REPO_ROOT / "scratch" / board_tag / "native-steam-cache"
                host_cache.mkdir(parents=True, exist_ok=True)
                log(f"[Host Stage] Preparing verified packages on host ({host_cache})...")

                remote.run(f"mkdir -p {remote_stage}/steam-cache", timeout_s=30)

                # 1. FEX GPG key + 4 PPA .deb packages
                key_local = host_cache / "fex-emu.asc"
                key_local.write_bytes(fetch_bytes(FEX_GPG_KEY_URL, proxy_url=proxy_url, timeout_s=30))
                remote.push(key_local, f"{remote_stage}/fex-emu.asc", timeout_s=30)

                fex_pkg = detect_fex_isa_package(args.fex_arch) if args.fex_arch != "auto" else state["fex_isa_package"]
                debs = resolve_fex_ppa_debs(state["codename"], fex_pkg, proxy_url=proxy_url)
                for deb in debs:
                    deb_local = host_cache / deb["filename"]
                    download_resumable(
                        [deb["url"]],
                        deb_local,
                        expected_size=deb["size"],
                        expected_sha256=deb["sha256"],
                        proxy_url=proxy_url,
                        prefer_direct=False,
                        user_agent="DevKit-NativeSteam/1.0",
                    )
                    log(f"  [Host Stage] Verified {deb['filename']} ({deb['version']})")
                    remote.push(deb_local, f"{remote_stage}/{deb['filename']}", timeout_s=120)

                # 2. FEX Guest RootFS SquashFS (only if board doesn't already have fex-mesa or --force)
                if args.force or not state.get("fex_multilib"):
                    r_name, r_url = resolve_fex_rootfs_meta(proxy_url=proxy_url)
                    sqsh_name = Path(urllib.parse.urlparse(r_url).path).name or "Ubuntu_24_04.sqsh"
                    sqsh_local = host_cache / sqsh_name
                    log(f"  [Host Stage] Downloading FEX Guest RootFS '{r_name}' ({r_url})...")
                    download_resumable(
                        [r_url],
                        sqsh_local,
                        proxy_url=proxy_url,
                        prefer_direct=False,
                        timeout_s=60,
                        user_agent="DevKit-NativeSteam/1.0",
                    )
                    log(f"  [Host Stage] Pushing {sqsh_name} ({sqsh_local.stat().st_size / 1048576:.1f} MiB) to board...")
                    remote.push(sqsh_local, f"{remote_stage}/fex-rootfs.sqsh", timeout_s=600)

                # 3. Valve Native ARM64 Steam client archives
                if args.force or not state.get("steam_client_present"):
                    steam_local_dir = host_cache / "steam-cache"
                    steam_local_dir.mkdir(parents=True, exist_ok=True)
                    manifest_local = steam_local_dir / VALVE_MANIFEST_NAME
                    manifest_bytes = fetch_bytes(
                        f"{VALVE_DOMESTIC_CDNS[0]}/{VALVE_MANIFEST_NAME}",
                        proxy_url=proxy_url,
                        prefer_direct=True,
                        timeout_s=20,
                        headers={"User-Agent": "Valve/Steam HTTP Client 1.0"},
                    )
                    manifest_local.write_bytes(manifest_bytes)
                    entries = parse_valve_manifest(manifest_bytes.decode("utf-8"))
                    cdn_urls = [*VALVE_DOMESTIC_CDNS, *VALVE_GLOBAL_CDNS]
                    log(f"  [Host Stage] Fetching & verifying {len(entries)} Steam ARM64 archives...")
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                        futs = [
                            pool.submit(
                                download_resumable,
                                [f"{base}/{e['file']}" for base in cdn_urls],
                                steam_local_dir / e["file"],
                                e["size"],
                                e["sha2"],
                                proxy_url,
                                True,
                            )
                            for e in entries
                        ]
                        for fut in concurrent.futures.as_completed(futs):
                            fut.result()
                    log("  [Host Stage] Pushing Steam ARM64 package cache to board...")
                    remote.push(manifest_local, f"{remote_stage}/steam-cache/{VALVE_MANIFEST_NAME}", timeout_s=30)
                    for e in entries:
                        remote.push(
                            steam_local_dir / e["file"],
                            f"{remote_stage}/steam-cache/{e['file']}",
                            timeout_s=180,
                        )

                if not args.keep_cache:
                    shutil.rmtree(host_cache, ignore_errors=True)
                stage_flag = f"--stage-dir {remote_stage}"

            force_flag = "--force" if args.force else ""
            arch_flag = f"--fex-arch {shlex.quote(args.fex_arch)}"
            try:
                res = remote.run(
                    f"chmod -R a+rX {remote_stage} 2>/dev/null || true; "
                    f"python3 {remote_script} --on-board --install {user_flag} {force_flag} {arch_flag} {stage_flag}",
                    timeout_s=1800,
                    stream=True,
                )
                return res.returncode
            finally:
                if stage_flag:
                    remote.run(f"rm -rf {remote_stage}", timeout_s=30)
        finally:
            remote.run(f"rm -rf -- {remote_dir}", timeout_s=30)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Zero-Snap Native ARM64 Steam + FEX-Emu installer, verifier, and uninstaller (FV04 & FV01)."
    )
    mode_grp = ap.add_mutually_exclusive_group()
    mode_grp.add_argument("--install", dest="action", action="store_const", const="install", help="Install or repair Native ARM64 Steam + FEX-Emu (default)")
    mode_grp.add_argument("--check", dest="action", action="store_const", const="check", help="Read-only pre-flight & smoke verification check")
    mode_grp.add_argument("--repair-launchers", dest="action", action="store_const", const="repair-launchers", help="Refresh an existing Steam installation's launchers without downloading or replacing the guest rootfs")
    mode_grp.add_argument("--uninstall", dest="action", action="store_const", const="uninstall", help="Cleanly remove Native ARM64 Steam, fex-mesa GuestOS, and FEX packages")
    ap.set_defaults(action="install")

    ap.add_argument("--board", choices=("fv01", "fv04"), default="", help="Optional board profile (for default ADB serial & scratch cache path)")
    conn_grp = ap.add_mutually_exclusive_group()
    conn_grp.add_argument("--adb", action="store_true", help="Deploy/check remotely on an attached board over USB ADB")
    conn_grp.add_argument("--host", default="", metavar="[USER@]HOST", help="Deploy/check remotely over SSH (e.g. ubuntu@172.16.42.1)")
    conn_grp.add_argument("--on-board", action="store_true", help="Force local on-board execution mode")
    ap.add_argument("--serial", default="", help="Explicit ADB device serial when multiple boards are attached")

    ap.add_argument("--user", default="", help="Target desktop Linux user on the board (auto-detects SUDO_USER / ubuntu)")
    ap.add_argument("--proxy", default="", help="Optional HTTP/SOCKS5 proxy (<port>, <host>:<port>, <scheme>://<host>:<port>, or 'none') for overseas FEX PPA/RootFS")
    ap.add_argument("--fex-arch", choices=("auto", "armv8.0", "armv8.2", "armv8.4"), default="auto", help="FEX-Emu host ISA package variant (default: auto -> armv8.2 on QCS8550/QCS6490)")
    ap.add_argument("--host-stage", action="store_true", help="Pre-download and SHA-256 verify FEX + Steam archives on the host before pushing to the board")
    ap.add_argument("--keep-cache", action="store_true", help="Retain scratch/<board>/native-steam-cache on host after remote install")
    ap.add_argument("--keep-fex-packages", action="store_true", help="During --uninstall, keep system fex-emu-* packages installed")
    ap.add_argument("--force", action="store_true", help="Force full re-extraction even if already installed and verified")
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
        user, uid, gid, home = resolve_target_user(args.user)
        report = board_collect_check(user, uid, gid, home)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print_check_report(report)
        return 0 if report["installed_ready"] else 1

    if args.action == "uninstall":
        return board_uninstall(args)

    if args.action == "repair-launchers":
        return board_repair_launchers(args)

    return board_install(args)


if __name__ == "__main__":
    raise SystemExit(main())

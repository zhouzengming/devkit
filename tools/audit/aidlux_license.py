#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check, back up, and restore stock AidLux activation credentials for DevKit boards.

Retail RhinoPi-X1 / FV04 and FV01 boards preinstalled with the AidLux Ubuntu software
stack store their hardware-bound permanent activation certificate (`*.lic` managed by
`aid-lms`, bound to SoC `serial_number` and `/factory/lanmac.txt`) on the root
filesystem (`/etc/opt/aidlux/license/` and `/mmkv/.AidLux/`) rather than in `/factory`
or `/persist`. Flashing an open-source Ubuntu 26.04 image or a generic factory ROM
overwrites the `system` partition and removes those rootfs files.

This generic utility contains zero board-specific credentials and operates over USB ADB
or SSH (`--board {fv01,fv04}`):
  - `--check`   : Read-only probe of stock AidLux stack and `aid-lms` activation status.
  - `--backup`  : Read-only atomic archive of `/etc/opt/aidlux`, `/mmkv`, `/etc/aidlux`,
                  `/factory`, and `/persist/data/pfm` into gitignored
                  `resources/<board>/recovery/aidlux-license-<serial>/` with SHA-256
                  verification (idempotent; never overwrites existing backups).
  - `--restore` : Verified restoration of `/etc/opt/aidlux` and `/mmkv` onto a board
                  running stock AidLux OS after confirming SoC `serial_number` match,
                  followed by `aid-lms` restart and activation status check.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from setup_env import ensure_adb_root, parse_simple_yaml, run_cmd  # noqa: E402


PROBE_REMOTE_SCRIPT = r"""
python3 - <<'PY'
import glob, hashlib, json, os, re, subprocess

def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()

os_rel = read_text("/etc/os-release")
cmdline = read_text("/proc/cmdline")
m_ser = re.search(r"(?:^|\s)androidboot\.serialno=([^\s]+)", cmdline)
boot_serial = m_ser.group(1) if m_ser else ""

soc_sn_raw = read_text("/sys/devices/soc0/serial_number")
try:
    soc_sn = int(soc_sn_raw, 0) if soc_sn_raw else 0
except ValueError:
    soc_sn = 0

lms_bin = ""
for cand in ("/opt/aidlux/cpf/aid-lms/lms", "/var/opt/aidlux/install/aid-lms/lms"):
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        lms_bin = cand
        break

archive_roots = []
for rel in ("etc/opt/aidlux", "mmkv", "etc/aidlux", "factory", "persist/data/pfm"):
    if os.path.exists("/" + rel):
        archive_roots.append(rel)

stack_present = bool(
    lms_bin
    or "AIDLUX_EDITION=" in os_rel
    or os.path.isdir("/etc/opt/aidlux")
    or os.path.isdir("/mmkv/.AidLux")
    or os.path.isdir("/opt/aidlux")
)

lic_dirs = (
    "/etc/opt/aidlux/license/AidLuxLics",
    "/mmkv/.AidLux/.licenses",
)
lic_files = []
seen_paths = set()
for d in lic_dirs:
    if not os.path.isdir(d):
        continue
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".lic"):
            continue
        fp = os.path.join(d, fn)
        if os.path.isfile(fp) and fp not in seen_paths:
            seen_paths.add(fp)
            st = os.stat(fp)
            lic_files.append({
                "name": fn,
                "path": fp,
                "size": st.st_size,
                "sha256": sha256_file(fp),
            })

lms_version = ""
lms_sn = ""
lms_list = ""
lms_check = ""
lms_env = ""
if lms_bin:
    env = dict(os.environ, HOME="/root", PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    for key, args in (
        ("ver", [lms_bin, "-v"]),
        ("sn", [lms_bin, "sn"]),
        ("lst", [lms_bin, "list"]),
        ("chk", [lms_bin, "check"]),
        ("env", [lms_bin, "env"]),
    ):
        try:
            r = subprocess.run(args, capture_output=True, text=True, env=env, timeout=6)
            val = (r.stdout + "\n" + r.stderr).strip()
        except Exception as exc:
            val = f"error: {exc}"
        if key == "ver":
            lms_version = val
        elif key == "sn":
            lms_sn = val
        elif key == "lst":
            lms_list = val
        elif key == "chk":
            lms_check = val
        elif key == "env":
            lms_env = val

is_active = None
is_trial = None
expired_date = None
activate_time = ""
activate_method = None
feature_code = ""
active_lic_id = ""
lic_score = None
session_no_lic = False

for ln in lms_list.splitlines():
    if ".lic" in ln and "|" in ln:
        cols = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cols) >= 5 and cols[0].endswith(".lic"):
            active_lic_id = cols[0][:-4]
            feature_code = cols[1]
            try:
                expired_date = int(cols[2])
            except ValueError:
                expired_date = None
            activate_time = cols[3]
            try:
                activate_method = int(cols[4])
            except ValueError:
                activate_method = None
            break

if lms_check.splitlines():
    last_chk = lms_check.splitlines()[-1].strip().lower()
    if last_chk in ("true", "false"):
        is_active = (last_chk == "true")

log_path = "/var/opt/aidlux/cpf/log/aid-lms/aid_lms_info.log"
if os.path.isfile(log_path):
    try:
        with open(log_path, "rb") as lf:
            lf.seek(0, os.SEEK_END)
            sz = lf.tell()
            lf.seek(max(0, sz - 65536), os.SEEK_SET)
            tail = lf.read().decode("utf-8", errors="ignore")
        # Only inspect lines from the CURRENT aid-lms daemon instance (stop at its startup banner)
        cur_lines = []
        for ln in reversed(tail.splitlines()):
            cur_lines.append(ln)
            if "Service is Running. version:" in ln:
                break
        for ln in cur_lines:
            if "license files not found" in ln or "license file is empty" in ln:
                session_no_lic = True
            if lic_score is None:
                ms = re.search(r"license score:\s*(\d+)", ln)
                if ms:
                    lic_score = int(ms.group(1))
            if not feature_code:
                mf = re.search(r"featureCode:\s*([0-9A-Za-z_-]+)", ln)
                if mf:
                    feature_code = mf.group(1)
            if is_trial is None:
                m = re.search(r"license is Active:\s*(true|false),\s*isTrial:\s*(true|false),\s*expired time:\s*(-?\d+)", ln)
                if m:
                    is_active = (m.group(1) == "true")
                    is_trial = (m.group(2) == "true")
                    expired_date = int(m.group(3))
    except OSError:
        pass

if not lic_files and not active_lic_id:
    # No .lic file exists on disk: board is either in trial countdown or unactivated
    m_env = re.search(r"Activated:\s*(true|false)\s+Trial:\s*(true|false)\s+ExpireTime:\s*(-?\d+)", lms_env, re.I)
    if m_env:
        is_active = (m_env.group(1).lower() == "true")
        is_trial = (m_env.group(2).lower() == "true")
        expired_date = int(m_env.group(3))
    elif session_no_lic or is_trial is None:
        is_trial = True
        expired_date = None
elif is_trial is None and is_active is True and (expired_date == -1 or (lic_score is not None and lic_score > 0)):
    is_trial = False
    if expired_date is None:
        expired_date = -1

out = {
    "stack_present": stack_present,
    "lms_bin": lms_bin,
    "lms_version": lms_version,
    "lms_sn": lms_sn,
    "lms_check": lms_check,
    "lms_list": lms_list,
    "boot_serial": boot_serial,
    "soc_serial_number": soc_sn,
    "factory_sn": read_text("/factory/sn.txt"),
    "factory_phone_sn": read_text("/factory/phoneSN.txt"),
    "factory_lan_mac": read_text("/factory/lanmac.txt"),
    "aidsys_present": os.path.isfile("/etc/opt/aidlux/aidsys"),
    "archive_roots": archive_roots,
    "lic_files": lic_files,
    "active_lic_id": active_lic_id or (lic_files[0]["name"][:-4] if lic_files else ""),
    "feature_code": feature_code,
    "is_active": is_active,
    "is_trial": is_trial,
    "expired_date": expired_date,
    "activate_time": activate_time,
    "activate_method": activate_method,
}
print("AIDLUX_PROBE_JSON:" + json.dumps(out, ensure_ascii=False))
PY
"""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sanitize_tag(raw: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "-", raw.strip()).strip("-")
    return cleaned or "unknown"


def list_online_adb_serials() -> list[str]:
    try:
        proc = run_cmd(["adb", "devices"], timeout=10.0, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for ln in proc.stdout.decode("utf-8", errors="ignore").splitlines():
        parts = ln.split()
        if len(parts) >= 2 and parts[1] == "device":
            out.append(parts[0])
    return out


class LicenseEndpoint:
    """Bounded-timeout root command & binary file helper over USB ADB or SSH."""

    def __init__(
        self,
        *,
        board: str,
        host: str = "",
        user: str = "ubuntu",
        ssh_key: str = "",
        adb_serial: str = "",
        sudo_pass: str = "password",
    ) -> None:
        self.board = board
        self.host = host.strip()
        self.user = user.strip() or "ubuntu"
        self.ssh_key = ssh_key.strip()
        self.adb_serial = adb_serial.strip()
        self.sudo_pass = sudo_pass or os.environ.get("DEVKIT_SUDO_PASSWORD") or "password"
        self._resolved_serial: str = ""

        cfg = parse_simple_yaml(REPO_ROOT / "boards" / f"{board}.yaml")
        conn = cfg.get("connection_defaults", {})
        if not self.adb_serial and not self.host:
            cfg_ser = str(conn.get("adb_serial", "")).strip()
            if cfg_ser:
                self.adb_serial = cfg_ser

    @property
    def is_ssh(self) -> bool:
        return bool(self.host)

    def resolve_adb_serial(self) -> str:
        if self._resolved_serial:
            return self._resolved_serial
        online = list_online_adb_serials()
        if self.adb_serial:
            if self.adb_serial not in online:
                raise RuntimeError(f"ADB device {self.adb_serial!r} is not online (connected: {online})")
            self._resolved_serial = self.adb_serial
        elif not online:
            raise RuntimeError("No online ADB device detected (connect USB ADB or pass --host <ip>).")
        elif len(online) > 1:
            raise RuntimeError(f"Multiple ADB devices attached ({online}); pass --adb-serial <serial>.")
        else:
            self._resolved_serial = online[0]
        ensure_adb_root(self._resolved_serial)
        return self._resolved_serial

    def label(self) -> str:
        if self.is_ssh:
            return f"ssh:{self.user}@{self.host}"
        return f"adb:{self.resolve_adb_serial()}"

    def _root_shell_wrapper(self, timeout_s: int) -> str:
        qpass = shlex.quote(self.sudo_pass)
        inner = (
            'if [ "$(id -u)" = "0" ]; then exec sh -s; '
            f"elif (sudo -n true 2>/dev/null || printf '%s\\n' {qpass} | sudo -S -p '' -v >/dev/null 2>&1); then "
            "exec sudo -n sh -s; "
            "elif [ -x /bin/su ] || [ -x /system/xbin/su ]; then exec su -c 'sh -s'; "
            f"else printf '%s\\n' {qpass} | exec sudo -S -p '' sh -s; fi"
        )
        return f"timeout {int(timeout_s)}s sh -c {shlex.quote(inner)}"

    def run_root_script(self, script: str, *, timeout_s: int = 30) -> str:
        wrapped = self._root_shell_wrapper(timeout_s)
        if self.is_ssh:
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
            if self.ssh_key:
                cmd.extend(["-i", self.ssh_key])
            cmd.extend([f"{self.user}@{self.host}", wrapped])
        else:
            ser = self.resolve_adb_serial()
            cmd = ["adb", "-s", ser, "shell", wrapped]
        proc = run_cmd(cmd, timeout=float(timeout_s + 15), check=True, input_bytes=script.encode("utf-8"))
        return proc.stdout.decode("utf-8", errors="replace")

    def pull_file(self, remote_path: str, local_path: Path, *, timeout_s: int = 60) -> None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        if self.is_ssh:
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
            if self.ssh_key:
                cmd.extend(["-i", self.ssh_key])
            cmd.extend([f"{self.user}@{self.host}", f"timeout {int(timeout_s)}s cat {shlex.quote(remote_path)}"])
            proc = run_cmd(cmd, timeout=float(timeout_s + 15), check=True)
            local_path.write_bytes(proc.stdout)
        else:
            ser = self.resolve_adb_serial()
            run_cmd(["adb", "-s", ser, "pull", remote_path, str(local_path)], timeout=float(timeout_s + 15), check=True)

    def push_file(self, local_path: Path, remote_path: str, *, timeout_s: int = 60) -> None:
        if self.is_ssh:
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
            if self.ssh_key:
                cmd.extend(["-i", self.ssh_key])
            cmd.extend(
                [
                    f"{self.user}@{self.host}",
                    f"timeout {int(timeout_s)}s sh -c {shlex.quote(f'cat > {shlex.quote(remote_path)} && chmod 0644 {shlex.quote(remote_path)}')}",
                ]
            )
            run_cmd(cmd, timeout=float(timeout_s + 15), check=True, input_bytes=local_path.read_bytes())
        else:
            ser = self.resolve_adb_serial()
            run_cmd(["adb", "-s", ser, "push", str(local_path), remote_path], timeout=float(timeout_s + 15), check=True)


def probe_aidlux_license(ep: LicenseEndpoint) -> dict[str, Any]:
    out = ep.run_root_script(PROBE_REMOTE_SCRIPT, timeout_s=25)
    for ln in reversed(out.splitlines()):
        if ln.startswith("AIDLUX_PROBE_JSON:"):
            info: dict[str, Any] = json.loads(ln[len("AIDLUX_PROBE_JSON:") :])
            if not ep.is_ssh:
                info["adb_serial"] = ep.resolve_adb_serial()
            else:
                info["adb_serial"] = info.get("boot_serial", "")
            info["endpoint"] = ep.label()
            return info
    raise RuntimeError(f"Failed to parse AidLux license probe output:\n{out}")


def verify_backup_dir_integrity(bdir: Path) -> dict[str, Any] | None:
    """Return parsed `license-manifest.json` if `bdir` exists and passes all SHA-256 checks."""
    manifest_path = bdir / "license-manifest.json"
    sha_path = bdir / "SHA256SUMS.txt"
    tar_path = bdir / "aidlux-license-rootfs.tar.gz"
    if not (manifest_path.is_file() and sha_path.is_file() and tar_path.is_file()):
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        lines = [ln.strip() for ln in sha_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return None
        for ln in lines:
            parts = ln.split("  ", 1)
            if len(parts) != 2:
                return None
            exp_sha, rel = parts
            fp = bdir / rel
            if not fp.is_file() or sha256_file(fp) != exp_sha:
                return None
        return manifest
    except (OSError, ValueError, KeyError):
        return None


def _extract_manifest_lic_hashes(manifest: dict[str, Any]) -> set[str]:
    hashes: set[str] = set()
    active = manifest.get("active_license") or {}
    if active.get("sha256"):
        hashes.add(str(active["sha256"]))
    for f in manifest.get("files") or []:
        rpath = str(f.get("rootfs_path", ""))
        if rpath.endswith(".lic") and f.get("sha256"):
            hashes.add(str(f["sha256"]))
    return hashes


def find_existing_verified_backup(
    board: str,
    *,
    soc_serial_number: int,
    board_serial: str,
    live_lic_hashes: set[str] | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Locate an existing verified AidLux license backup for this exact board in `resources/<board>/recovery/`."""
    rec_root = REPO_ROOT / "resources" / board / "recovery"
    if not rec_root.is_dir():
        return None
    candidates = sorted(
        [p for p in rec_root.iterdir() if p.is_dir() and p.name.startswith("aidlux-license")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for cand in candidates:
        manifest = verify_backup_dir_integrity(cand)
        if manifest is None:
            continue
        m_ssn = int(manifest.get("soc_serial_number") or 0)
        m_adb = str(manifest.get("adb_serial") or "").strip()
        if soc_serial_number and m_ssn:
            if m_ssn != soc_serial_number:
                continue
        elif board_serial and m_adb:
            if m_adb.lower() != board_serial.lower():
                continue
        else:
            continue
        if live_lic_hashes is not None:
            archived_hashes = _extract_manifest_lic_hashes(manifest)
            if live_lic_hashes != archived_hashes:
                continue
        return cand, manifest
    return None


def resolve_board_tag(probe: dict[str, Any]) -> str:
    for key in ("adb_serial", "boot_serial", "factory_sn"):
        val = str(probe.get(key) or "").strip()
        if val:
            return sanitize_tag(val.lower())
    ssn = int(probe.get("soc_serial_number") or 0)
    if ssn:
        return f"ssn-{ssn}"
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def has_valid_formal_license(probe: dict[str, Any]) -> bool:
    """Return True only when at least one `.lic` file exists and `aid-lms` accepts it as active non-trial."""
    lic_files = probe.get("lic_files") or []
    return bool(lic_files) and (probe.get("is_active") is True) and (probe.get("is_trial") is False)


def format_aidlux_restore_banner(
    result: dict[str, Any],
    *,
    board: str,
    prefix: str = "[aidlux]",
) -> str:
    """Format a clear multi-line summary & restoration guide when AidLux license backup is present."""
    status = result.get("status", "")
    if status == "no_stack" or not status:
        return ""
    if status == "no_valid_license":
        return (
            f"{prefix} Detected stock AidLux software stack without valid formal license "
            f"(trial/unactivated); skipping AidLux license backup."
        )

    bdir = result.get("backup_dir", "")
    try:
        rel_bdir = Path(bdir).resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except Exception:
        rel_bdir = str(bdir)

    lic_names = result.get("license_files") or []
    is_perm = bool(result.get("is_active")) and (result.get("is_trial") is False) and (result.get("expired_date") == -1)
    action_word = (
        "Valid AidLux activation detected (verified existing local backup)"
        if result.get("reused_existing")
        else "Valid AidLux activation detected and automatically backed up"
    )

    lines: list[str] = [f"{prefix} {action_word}:"]
    if lic_names:
        lic_desc = ", ".join(lic_names)
        state_desc = (
            "Permanent activation (Active=True, Trial=False, Expire=-1)"
            if is_perm
            else f"Active={result.get('is_active')}, Trial={result.get('is_trial')}, Expire={result.get('expired_date')}"
        )
        lines.append(f"{prefix}   License file(s) : {lic_desc} [{state_desc}]")
    lines.append(f"{prefix}   Backup location : {rel_bdir}")
    lines.append(
        f"{prefix}   Notice          : Stock AidLux stores activation files in the root partition (/etc/opt/aidlux & /mmkv),"
    )
    lines.append(
        f"{prefix}                     which is overwritten when flashing Ubuntu 26.04 or a generic factory ROM."
    )
    lines.append(f"{prefix}   Restore command (after flashing back to stock AidLux OS):")
    lines.append(f"{prefix}     python tools/audit/aidlux_license.py --board {board} --restore")
    return "\n".join(lines)


def backup_aidlux_license(
    ep: LicenseEndpoint,
    *,
    out_dir: Path | None = None,
    if_present: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    probe = probe_aidlux_license(ep)
    lic_files = probe.get("lic_files") or []
    lic_names = sorted({str(x["name"]) for x in lic_files})
    live_hashes = {str(x["sha256"]) for x in lic_files if x.get("sha256")}

    if not probe.get("stack_present"):
        if if_present:
            return {"status": "no_stack", "board": ep.board, "probe": probe}
        raise RuntimeError(
            f"Target {ep.board} ({ep.label()}) does not have the stock AidLux software stack installed."
        )

    if not has_valid_formal_license(probe):
        if if_present:
            return {"status": "no_valid_license", "board": ep.board, "probe": probe}
        if not force:
            raise RuntimeError(
                f"Target {ep.board} ({ep.label()}) has the stock AidLux stack but no valid formal license "
                f"(lic_files={lic_names}, Active={probe.get('is_active')}, Trial={probe.get('is_trial')}); "
                "skipping backup (pass --force to archive configuration snapshot anyway)."
            )

    archive_roots: list[str] = list(probe.get("archive_roots") or [])
    aidlux_roots = [r for r in archive_roots if r in ("etc/opt/aidlux", "mmkv", "etc/aidlux")]
    if not aidlux_roots and if_present:
        return {"status": "no_stack", "board": ep.board, "probe": probe}

    soc_sn = int(probe.get("soc_serial_number") or 0)
    b_ser = str(probe.get("adb_serial") or probe.get("boot_serial") or "").strip()

    if out_dir is None and not force:
        existing = find_existing_verified_backup(
            ep.board,
            soc_serial_number=soc_sn,
            board_serial=b_ser,
            live_lic_hashes=live_hashes,
        )
        if existing is not None:
            ex_dir, _ex_manifest = existing
            return {
                "status": "backed_up",
                "reused_existing": True,
                "board": ep.board,
                "backup_dir": str(ex_dir),
                "license_files": lic_names,
                "is_active": probe.get("is_active"),
                "is_trial": probe.get("is_trial"),
                "expired_date": probe.get("expired_date"),
                "probe": probe,
            }

    rec_root = REPO_ROOT / "resources" / ep.board / "recovery"
    tag = resolve_board_tag(probe)
    if out_dir is not None:
        target_dir = out_dir.resolve()
        if target_dir.exists() and any(target_dir.iterdir()):
            raise RuntimeError(
                f"Refusing to overwrite non-empty backup directory: {target_dir} "
                "(pass a new --out-dir to preserve existing recovery archives)."
            )
    else:
        target_dir = rec_root / f"aidlux-license-{tag}"
        if target_dir.exists():
            ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            target_dir = rec_root / f"aidlux-license-{tag}-{ts}"

    target_dir.mkdir(parents=True, exist_ok=True)
    remote_tar = f"/tmp/.dk_aidlux_lic_{os.getpid()}_{int(time.time())}.tar.gz"
    quoted_roots = " ".join(shlex.quote(r) for r in archive_roots)
    pack_script = f"""
set -eu
rm -f {shlex.quote(remote_tar)}
tar --numeric-owner -czpf {shlex.quote(remote_tar)} -C / --exclude='factory/lost+found' {quoted_roots}
chmod 0644 {shlex.quote(remote_tar)}
printf 'REMOTE_TAR_SHA256:%s\\n' "$(sha256sum {shlex.quote(remote_tar)} | awk '{{print $1}}')"
"""
    local_tar = target_dir / "aidlux-license-rootfs.tar.gz"
    try:
        pack_out = ep.run_root_script(pack_script, timeout_s=30)
        remote_sha = ""
        for ln in reversed(pack_out.splitlines()):
            if ln.startswith("REMOTE_TAR_SHA256:"):
                remote_sha = ln.split(":", 1)[1].strip()
                break
        if not remote_sha:
            raise RuntimeError(f"Failed to compute remote tarball SHA-256:\n{pack_out}")
        ep.pull_file(remote_tar, local_tar, timeout_s=45)
    finally:
        try:
            ep.run_root_script(f"rm -f {shlex.quote(remote_tar)}", timeout_s=15)
        except Exception:
            pass

    local_sha = sha256_file(local_tar)
    if local_sha != remote_sha:
        raise RuntimeError(f"AidLux license archive SHA-256 mismatch: local={local_sha} vs remote={remote_sha}")

    files_root = target_dir / "files"
    files_root.mkdir(exist_ok=True)
    member_records: list[dict[str, Any]] = []
    with tarfile.open(local_tar, "r:gz") as tf:
        for member in tf.getmembers():
            rel_norm = PurePosixPath(member.name.lstrip("./"))
            if not str(rel_norm) or str(rel_norm) == "." or ".." in rel_norm.parts:
                continue
            dst = files_root / Path(*rel_norm.parts)
            if member.isdir():
                dst.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dst.parent.mkdir(parents=True, exist_ok=True)
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                data = fobj.read()
                dst.write_bytes(data)
                member_records.append(
                    {
                        "rootfs_path": "/" + rel_norm.as_posix(),
                        "archived_copy": "files/" + rel_norm.as_posix(),
                        "size": len(data),
                        "mode_octal": oct(member.mode),
                        "uid": member.uid,
                        "gid": member.gid,
                        "mtime": member.mtime,
                        "sha256": sha256_bytes(data),
                    }
                )
    member_records.sort(key=lambda r: r["rootfs_path"])

    primary_lic = lic_files[0] if lic_files else {}
    manifest = {
        "board": ep.board,
        "date": dt.date.today().isoformat(),
        "endpoint": ep.label(),
        "adb_serial": b_ser,
        "factory_sn": probe.get("factory_sn", ""),
        "factory_phone_sn": probe.get("factory_phone_sn", ""),
        "factory_lan_mac": probe.get("factory_lan_mac", ""),
        "soc_serial_number": soc_sn,
        "lms_version": probe.get("lms_version", ""),
        "lms_device_fingerprint": probe.get("lms_sn", ""),
        "active_license": {
            "lic_id": probe.get("active_lic_id", ""),
            "filename": primary_lic.get("name", ""),
            "feature_code": probe.get("feature_code", ""),
            "is_active": probe.get("is_active"),
            "is_trial": probe.get("is_trial"),
            "expired_date": probe.get("expired_date"),
            "activate_time": probe.get("activate_time", ""),
            "activate_method": probe.get("activate_method"),
            "sha256": primary_lic.get("sha256", ""),
        },
        "tarball": {
            "file": local_tar.name,
            "size": local_tar.stat().st_size,
            "sha256": local_sha,
            "restore_cli": f"python tools/audit/aidlux_license.py --board {ep.board} --restore",
            "restore_manual_shell": (
                "sudo systemctl stop aid-lms && "
                "sudo tar --numeric-owner -xzpf aidlux-license-rootfs.tar.gz -C / etc/opt/aidlux mmkv && "
                "sudo systemctl start aid-lms"
            ),
        },
        "files": member_records,
    }
    (target_dir / "license-manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    sha_lines: list[str] = []
    for p in sorted(target_dir.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            sha_lines.append(f"{sha256_file(p)}  {p.relative_to(target_dir).as_posix()}")
    (target_dir / "SHA256SUMS.txt").write_text("\n".join(sha_lines) + "\n", encoding="utf-8", newline="\n")

    return {
        "status": "backed_up",
        "reused_existing": False,
        "board": ep.board,
        "backup_dir": str(target_dir),
        "license_files": lic_names,
        "is_active": probe.get("is_active"),
        "is_trial": probe.get("is_trial"),
        "expired_date": probe.get("expired_date"),
        "probe": probe,
    }


def restore_aidlux_license(
    ep: LicenseEndpoint,
    *,
    backup_dir: Path | None = None,
    archive_path: Path | None = None,
    include_factory_pfm: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    probe_before = probe_aidlux_license(ep)
    if not probe_before.get("stack_present") and not force:
        raise RuntimeError(
            f"Target {ep.board} ({ep.label()}) is not running the stock AidLux OS "
            "(no /opt/aidlux or aid-lms detected). Flash back to the stock AidLux ROM first, "
            "or pass --force to override."
        )

    soc_sn = int(probe_before.get("soc_serial_number") or 0)
    b_ser = str(probe_before.get("adb_serial") or probe_before.get("boot_serial") or "").strip()

    manifest: dict[str, Any] | None = None
    resolved_dir: Path | None = None

    if archive_path is not None:
        tar_path = archive_path.resolve()
        if not tar_path.is_file():
            raise RuntimeError(f"--archive file does not exist: {tar_path}")
        if (tar_path.parent / "license-manifest.json").is_file():
            resolved_dir = tar_path.parent
            manifest = verify_backup_dir_integrity(resolved_dir)
            if manifest is None and not force:
                raise RuntimeError(f"Backup directory failed SHA256SUMS integrity check: {resolved_dir}")
    elif backup_dir is not None:
        resolved_dir = backup_dir.resolve()
        manifest = verify_backup_dir_integrity(resolved_dir)
        if manifest is None:
            raise RuntimeError(f"Backup directory missing files or failed SHA256SUMS check: {resolved_dir}")
        tar_path = resolved_dir / "aidlux-license-rootfs.tar.gz"
    else:
        found = find_existing_verified_backup(
            ep.board,
            soc_serial_number=soc_sn,
            board_serial=b_ser,
            live_lic_hashes=None,
        )
        if found is None:
            raise RuntimeError(
                f"Could not find a verified AidLux license backup matching board {ep.board} "
                f"(soc_serial_number={soc_sn}, serial={b_ser!r}) under resources/{ep.board}/recovery/. "
                "Pass --backup-dir <dir> or --archive <aidlux-license-rootfs.tar.gz> explicitly."
            )
        resolved_dir, manifest = found
        tar_path = resolved_dir / "aidlux-license-rootfs.tar.gz"

    if manifest is not None and not force:
        m_ssn = int(manifest.get("soc_serial_number") or 0)
        if soc_sn and m_ssn and soc_sn != m_ssn:
            raise RuntimeError(
                f"Hardware serial mismatch: connected board soc_serial_number={soc_sn} != "
                f"backup soc_serial_number={m_ssn} ({resolved_dir}). "
                "AidLux permanent licenses are hardware-bound; refusing cross-board restore (use --force to override)."
            )
        m_mac = str(manifest.get("factory_lan_mac") or "").strip().upper()
        cur_mac = str(probe_before.get("factory_lan_mac") or "").strip().upper()
        if m_mac and cur_mac and m_mac != cur_mac:
            print(
                f"[aidlux] WARNING: Current /factory/lanmac.txt ({cur_mac}) differs from backup ({m_mac}); "
                "pass --include-factory-pfm if /factory needs to be restored as well.",
                flush=True,
            )
        elif m_mac and not cur_mac and not include_factory_pfm:
            print(
                f"[aidlux] WARNING: /factory/lanmac.txt is missing on target (expected {m_mac}); "
                "re-run with --include-factory-pfm if aid-lms reports EMAC mismatch.",
                flush=True,
            )

    with tarfile.open(tar_path, "r:gz") as tf:
        top_roots = {PurePosixPath(m.name.lstrip("./")).parts[0] for m in tf.getmembers() if PurePosixPath(m.name.lstrip("./")).parts}

    wanted_roots = ["etc/opt/aidlux", "mmkv"]
    if include_factory_pfm:
        wanted_roots.extend(["factory", "persist/data/pfm"])

    extract_targets: list[str] = []
    with tarfile.open(tar_path, "r:gz") as tf:
        names = [m.name.lstrip("./").rstrip("/") for m in tf.getmembers()]
    for w in wanted_roots:
        if any(n == w or n.startswith(w + "/") for n in names):
            extract_targets.append(w)
    if not extract_targets:
        raise RuntimeError(f"Archive {tar_path} does not contain any of {wanted_roots} (found top-level: {sorted(top_roots)})")

    expected_sha = sha256_file(tar_path)
    remote_tar = f"/tmp/.dk_aidlux_rst_{os.getpid()}_{int(time.time())}.tar.gz"
    quoted_targets = " ".join(shlex.quote(t) for t in extract_targets)

    ep.push_file(tar_path, remote_tar, timeout_s=45)
    try:
        restore_script = f"""
set -eu
ACTUAL_SHA="$(sha256sum {shlex.quote(remote_tar)} | awk '{{print $1}}')"
if [ "$ACTUAL_SHA" != {shlex.quote(expected_sha)} ]; then
    echo "Remote SHA-256 mismatch: $ACTUAL_SHA != {expected_sha}" >&2
    exit 1
fi
if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files aid-lms.service >/dev/null 2>&1; then
    systemctl stop aid-lms.service || true
elif [ -x /opt/aidlux/cpf/aid-lms/manager.sh ]; then
    /opt/aidlux/cpf/aid-lms/manager.sh stop || true
fi
tar --numeric-owner -xzpf {shlex.quote(remote_tar)} -C / {quoted_targets}
rm -f {shlex.quote(remote_tar)}
if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files aid-lms.service >/dev/null 2>&1; then
    systemctl start aid-lms.service || true
elif [ -x /opt/aidlux/cpf/aid-lms/manager.sh ]; then
    /opt/aidlux/cpf/aid-lms/manager.sh start || true
fi
sleep 2
"""
        ep.run_root_script(restore_script, timeout_s=45)
    finally:
        try:
            ep.run_root_script(f"rm -f {shlex.quote(remote_tar)}", timeout_s=15)
        except Exception:
            pass

    had_archived_lic = any(n.endswith(".lic") for n in names)
    probe_after = probe_aidlux_license(ep)
    return {
        "status": "restored",
        "board": ep.board,
        "source_archive": str(tar_path),
        "extracted_roots": extract_targets,
        "expected_lic": had_archived_lic,
        "is_active": probe_after.get("is_active"),
        "is_trial": probe_after.get("is_trial"),
        "expired_date": probe_after.get("expired_date"),
        "active_lic_id": probe_after.get("active_lic_id"),
        "probe_after": probe_after,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--board", required=True, choices=("fv01", "fv04"), help="Target board profile (fv01 or fv04)")

    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only check of stock AidLux stack and activation status (default)")
    mode.add_argument("--backup", action="store_true", help="Read-only archive of AidLux activation & identity files to resources/<board>/recovery/")
    mode.add_argument("--restore", action="store_true", help="Restore archived AidLux activation credentials onto stock AidLux OS")

    ap.add_argument("--if-present", action="store_true", help="With --backup: exit 0 quietly when target is not running stock AidLux OS")
    ap.add_argument("--adb", action="store_true", help="Connect over USB ADB (default when --host is omitted)")
    ap.add_argument("--adb-serial", default="", help="Explicit USB ADB serial when multiple boards are attached")
    ap.add_argument("--host", default="", help="Connect over SSH to hostname/IP instead of USB ADB")
    ap.add_argument("--user", default="ubuntu", help="SSH username (default: ubuntu)")
    ap.add_argument("--ssh-key", default="", help="Optional SSH private key file")
    ap.add_argument("--sudo-pass", default="", help="Sudo password if non-root (defaults to DEVKIT_SUDO_PASSWORD or 'password')")

    ap.add_argument("--out-dir", type=Path, help="Explicit output directory for --backup")
    ap.add_argument("--backup-dir", type=Path, help="Explicit backup directory for --restore")
    ap.add_argument("--archive", type=Path, help="Explicit aidlux-license-rootfs.tar.gz path for --restore")
    ap.add_argument(
        "--include-factory-pfm",
        action="store_true",
        help="With --restore: also restore /factory and /persist/data/pfm from the archive",
    )
    ap.add_argument("--force", action="store_true", help="Force new timestamped backup or override SSN/OS guard on restore")
    ap.add_argument("--json", action="store_true", help="Print structured JSON result")
    args = ap.parse_args()

    ep = LicenseEndpoint(
        board=args.board,
        host=args.host,
        user=args.user,
        ssh_key=args.ssh_key,
        adb_serial=args.adb_serial,
        sudo_pass=args.sudo_pass,
    )

    if args.backup:
        res = backup_aidlux_license(ep, out_dir=args.out_dir, if_present=args.if_present, force=args.force)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            banner = format_aidlux_restore_banner(res, board=args.board)
            if banner:
                print(banner, flush=True)
        return 0

    if args.restore:
        res = restore_aidlux_license(
            ep,
            backup_dir=args.backup_dir,
            archive_path=args.archive,
            include_factory_pfm=args.include_factory_pfm,
            force=args.force,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(
                f"[aidlux] Restored {res['extracted_roots']} from {res['source_archive']}\n"
                f"[aidlux] Post-restore aid-lms status: lic_id={res['active_lic_id'] or '(none)'} "
                f"Active={res['is_active']} Trial={res['is_trial']} Expire={res['expired_date']}",
                flush=True,
            )
            if not res.get("is_active"):
                raise SystemExit("ERROR: aid-lms did not report Active=True after restore; inspect /var/opt/aidlux/cpf/log/aid-lms/aid_lms_info.log.")
            if res.get("expected_lic") and (res.get("is_trial") is not False or not res.get("active_lic_id")):
                raise SystemExit("ERROR: Restored .lic file was not accepted as a formal non-trial license by aid-lms.")
        return 0

    # Default: --check
    probe = probe_aidlux_license(ep)
    if args.json:
        print(json.dumps(probe, indent=2, ensure_ascii=False))
        return 0

    if not probe.get("stack_present"):
        print(f"[aidlux] {args.board} ({probe['endpoint']}): Stock AidLux stack NOT present.", flush=True)
        return 0

    lic_names = sorted({f["name"] for f in (probe.get("lic_files") or [])})
    existing = find_existing_verified_backup(
        args.board,
        soc_serial_number=int(probe.get("soc_serial_number") or 0),
        board_serial=str(probe.get("adb_serial") or probe.get("boot_serial") or ""),
        live_lic_hashes={f["sha256"] for f in (probe.get("lic_files") or []) if f.get("sha256")} if lic_names else None,
    )
    print(f"[aidlux] {args.board} ({probe['endpoint']}): Stock AidLux stack detected (aid-lms {probe.get('lms_version') or 'N/A'})", flush=True)
    print(f"[aidlux]   SoC serial (SSN) : {probe.get('soc_serial_number')} | Factory LAN MAC: {probe.get('factory_lan_mac') or 'N/A'}", flush=True)
    print(f"[aidlux]   License file(s)  : {', '.join(lic_names) if lic_names else '(none — trial/unactivated)'}", flush=True)
    print(
        f"[aidlux]   Activation state : Active={probe.get('is_active')} | Trial={probe.get('is_trial')} | "
        f"Expire={probe.get('expired_date')} | Feature={probe.get('feature_code') or 'N/A'}",
        flush=True,
    )
    if not has_valid_formal_license(probe):
        print(f"[aidlux]   Local backup     : N/A (no valid formal license on board — backup skipped)", flush=True)
    elif existing is not None:
        rel_ex = existing[0].resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        print(f"[aidlux]   Local backup     : VERIFIED ({rel_ex})", flush=True)
    else:
        print(
            f"[aidlux]   Local backup     : MISSING — run `python tools/audit/aidlux_license.py --board {args.board} --backup` before flashing!",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

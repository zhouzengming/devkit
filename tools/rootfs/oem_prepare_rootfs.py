#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Prepare a mounted Ubuntu rootfs directory (FV01 / FV04) for clean OEM distribution.

Resets per-machine identity (/etc/machine-id, OpenSSH host keys), saved Wi-Fi/Bluetooth
credentials, desktop/browser session state, backup kernels, world-writable permissions,
logs, and APT/transient build caches on an offline mounted target directory.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import stat


def clear_children(directory: Path, keep_names: set[str] | None = None) -> None:
    if not directory.is_dir() or directory.is_symlink():
        return
    keep = keep_names or set()
    for item in list(directory.iterdir()):
        if item.name in keep:
            continue
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)


def fix_world_writable(base: Path) -> None:
    if not base.exists() or base.is_symlink():
        return
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dp = Path(dirpath)
        if not dp.is_symlink():
            st = dp.stat().st_mode
            # Preserve sticky /tmp-style dirs if ever encountered, clear o+w elsewhere
            if (st & stat.S_IWOTH) and not (st & stat.S_ISVTX):
                os.chmod(dp, stat.S_IMODE(st) & ~stat.S_IWOTH & ~stat.S_IWGRP)
        for fn in filenames:
            fp = dp / fn
            if not fp.is_symlink():
                st = fp.stat().st_mode
                if st & stat.S_IWOTH:
                    os.chmod(fp, stat.S_IMODE(st) & ~stat.S_IWOTH & ~stat.S_IWGRP)


def ensure_fstab_root_growfs(fstab_path: Path) -> bool:
    """Ensure the `/` ext4 entry in `/etc/fstab` carries `x-systemd.growfs` for first-boot online expansion."""
    if not fstab_path.is_file() or fstab_path.is_symlink():
        return False
    orig_lines = fstab_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    new_lines: list[str] = []
    changed = False
    for line in orig_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            new_lines.append(line)
            continue
        code_part, sep, comment_part = line.partition("#")
        fields = code_part.split()
        if len(fields) >= 4 and fields[1] == "/" and fields[2] == "ext4":
            opts = [o for o in fields[3].split(",") if o]
            if "x-systemd.growfs" not in opts:
                opts.append("x-systemd.growfs")
                fields[3] = ",".join(opts)
                rebuilt = "  ".join(fields)
                if sep:
                    rebuilt = f"{rebuilt}  #{comment_part}"
                new_lines.append(rebuilt)
                changed = True
                continue
        new_lines.append(line)
    if changed:
        fstab_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
    return changed


def detect_board(root: Path) -> str:
    hostname = (root / "etc" / "hostname").read_text(encoding="utf-8", errors="ignore").lower() if (root / "etc" / "hostname").is_file() else ""
    if (
        "fv01" in hostname
        or "kodiak" in hostname
        or (root / "var" / "lib" / "fv01-fan").exists()
        or (root / "boot" / "qcs6490-fv01.dtb").is_file()
        or (root / "boot" / "qcs6490-fv01-el2.dtb").is_file()
    ):
        return "fv01"
    return "fv04"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, required=True, help="Mounted offline rootfs path")
    ap.add_argument("--board", choices=["auto", "fv01", "fv04"], default="auto", help="Target board")
    args = ap.parse_args()
    root = args.root.resolve()
    if not (root / "etc" / "os-release").is_file():
        raise SystemExit(f"ERROR: {root} is not a mounted Linux rootfs")

    board = detect_board(root) if args.board == "auto" else args.board

    # 1. Converge /boot backup artifacts
    boot_dir = root / "boot"
    if boot_dir.is_dir():
        for item in list(boot_dir.iterdir()):
            if item.name.endswith((".bak", ".old")) or "-debug" in item.name or "-dbg" in item.name:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)

    # 2. Clean accounts (/home/ubuntu & /root)
    clear_children(root / "home", keep_names={"ubuntu"})
    ubuntu_home = root / "home" / "ubuntu"
    if ubuntu_home.is_dir():
        clear_children(
            ubuntu_home,
            keep_names={
                ".bashrc",
                ".profile",
                ".bash_logout",
                ".config",
                "Desktop",
                "Documents",
                "Downloads",
                "Music",
                "Pictures",
                "Public",
                "Templates",
                "Videos",
            },
        )
        for xdg_sub in ("Desktop", "Documents", "Downloads", "Music", "Pictures", "Public", "Templates", "Videos"):
            clear_children(ubuntu_home / xdg_sub)
        ubuntu_cfg = ubuntu_home / ".config"
        ubuntu_cfg.mkdir(mode=0o700, exist_ok=True)
        clear_children(ubuntu_cfg, keep_names={"gnome-initial-setup-done", "gnome-initial-setup"})
        os_ver = "26.04"
        for line in (root / "etc" / "os-release").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VERSION_ID="):
                os_ver = line.split("=", 1)[1].strip().strip('"') or os_ver
                break
        gis_dir = ubuntu_cfg / "gnome-initial-setup"
        gis_dir.mkdir(mode=0o755, exist_ok=True)
        os.chown(gis_dir, 1000, 1000)
        for marker in (ubuntu_cfg / "gnome-initial-setup-done", gis_dir / f"upgrade-{os_ver}-done"):
            if not marker.is_file():
                marker.write_text("yes\n", encoding="utf-8")
            os.chown(marker, 1000, 1000)
            os.chmod(marker, 0o644)

    systemd_user_dir = root / "etc" / "systemd" / "user"
    systemd_user_dir.mkdir(parents=True, exist_ok=True)
    for gis_unit in (
        "gnome-initial-setup-first-login.service",
        "gnome-initial-setup-upgrade-login.service",
        "gnome-initial-setup-copy-worker.service",
    ):
        unit_link = systemd_user_dir / gis_unit
        if not unit_link.is_symlink():
            unit_link.unlink(missing_ok=True)
            unit_link.symlink_to("/dev/null")

    root_home = root / "root"
    if root_home.is_dir():
        clear_children(root_home, keep_names={".bashrc", ".profile"})

    clear_children(root / "var" / "lib" / "gdm3" / ".cache")
    clear_children(root / "var" / "lib" / "gdm3" / ".local")
    (root / "var" / "lib" / "gdm3" / ".config" / "monitors.xml").unlink(missing_ok=True)
    (root / "var" / "lib" / "gdm3" / "seat0" / "config" / "monitors.xml").unlink(missing_ok=True)
    clear_children(root / "var" / "lib" / "gdm3" / "seat0" / "config" / "dconf")
    clear_children(root / "var" / "lib" / "gdm3" / "seat0" / "state")

    # 3. Clean saved Wi-Fi, Bluetooth, DHCP & transient state
    clear_children(root / "etc" / "NetworkManager" / "system-connections")
    clear_children(root / "etc" / "netplan", keep_names={"01-network-manager-all.yaml"})
    clear_children(root / "var" / "lib" / "NetworkManager")
    clear_children(root / "var" / "lib" / "dhcp")
    clear_children(root / "var" / "lib" / "bluetooth")
    clear_children(root / "tmp")
    clear_children(root / "var" / "tmp")
    clear_children(root / "var" / "crash")
    clear_children(root / "var" / "lib" / "systemd" / "coredump")
    clear_children(root / "var" / "lib" / "apt" / "lists")
    clear_children(root / "var" / "cache" / "apt" / "archives", keep_names={"partial", "lock"})
    clear_children(root / "var" / "cache" / "apt" / "archives" / "partial")
    clear_children(root / "var" / "log" / "journal")
    clear_children(root / "var" / "log" / "apt")

    for bin_cache in (root / "var" / "cache" / "apt").glob("*.bin"):
        bin_cache.unlink(missing_ok=True)
    (root / "etc" / "apt" / "apt.conf.d" / "99devkit-keep-cache").unlink(missing_ok=True)
    (root / "etc" / "dpkg" / "dpkg.cfg.d" / "99devkit-unsafe-io").unlink(missing_ok=True)
    (root / "usr" / "lib" / "aarch64-linux-gnu" / "libdk_nofsync.so").unlink(missing_ok=True)
    (root / "usr" / "lib" / "libdk_nofsync.so").unlink(missing_ok=True)
    for log_f in (root / "var" / "log").glob("*.log*"):
        if log_f.is_file() and not log_f.is_symlink():
            log_f.write_bytes(b"")
    for utmp_name in ("wtmp", "btmp", "lastlog"):
        uf = root / "var" / "log" / utmp_name
        if uf.is_file() and not uf.is_symlink():
            uf.write_bytes(b"")

    # 4. Reset per-machine SSH host keys, RDP TLS keys & machine-id
    for key_file in (root / "etc" / "ssh").glob("ssh_host_*"):
        key_file.unlink(missing_ok=True)
    grd_cert_dir = (
        root / "var" / "lib" / "gnome-remote-desktop" / ".local" / "share" / "gnome-remote-desktop" / "certificates"
    )
    for rdp_key in ("rdp-tls.crt", "rdp-tls.key"):
        (grd_cert_dir / rdp_key).unlink(missing_ok=True)
    for usb_latch in ("fv01-postflash-usb-checked", "fv01-usb-compliance-latch"):
        (root / "var" / "lib" / "misc" / usb_latch).unlink(missing_ok=True)

    machine_id = root / "etc" / "machine-id"
    machine_id.write_bytes(b"")
    os.chmod(machine_id, 0o444)
    dbus_dir = root / "var" / "lib" / "dbus"
    dbus_dir.mkdir(parents=True, exist_ok=True)
    dbus_mid = dbus_dir / "machine-id"
    dbus_mid.unlink(missing_ok=True)
    dbus_mid.symlink_to("/etc/machine-id")

    # 5. Default fan mode = auto; reset on-demand fv-ap config to generic template (disabled on boot)
    for legacy_fan_sub in ("fv01-fan", "fv04-fan"):
        shutil.rmtree(root / "var" / "lib" / legacy_fan_sub, ignore_errors=True)
    fan_dir = root / "var" / "lib" / "fan-control"
    fan_dir.mkdir(parents=True, exist_ok=True)
    (fan_dir / "state").write_text("auto\n", encoding="utf-8")

    fv_ap_tpl = Path(__file__).resolve().parents[2] / "rootfs" / "common" / "overlay-base" / "config" / "fv-ap.conf"
    fv_ap_dst = root / "etc" / "fv-ap.conf"
    if fv_ap_tpl.is_file() and (fv_ap_dst.is_file() or (root / "usr" / "local" / "bin" / "fv-ap").is_file()):
        fv_ap_dst.write_bytes(fv_ap_tpl.read_bytes())
        os.chmod(fv_ap_dst, 0o600)
    (root / "etc" / "systemd" / "system" / "multi-user.target.wants" / "fv-ap.service").unlink(missing_ok=True)
    shutil.rmtree(root / "var" / "lib" / "fv-ap", ignore_errors=True)
    shutil.rmtree(root / "run" / "fv-ap", ignore_errors=True)

    # 6. Ensure `/` ext4 mount in /etc/fstab carries x-systemd.growfs for compact 9008 image auto-expansion
    ensure_fstab_root_growfs(root / "etc" / "fstab")

    # 7. Normalize system & module permissions (eliminate world-writable files/dirs)
    for sys_sub in ("boot", "etc", "usr/local", "opt", "lib/modules", "root"):
        fix_world_writable(root / sys_sub)
    nm_disp = root / "etc" / "NetworkManager" / "dispatcher.d"
    if nm_disp.is_dir() and not nm_disp.is_symlink():
        os.chown(nm_disp, 0, 0)
        os.chmod(nm_disp, 0o755)
        for hook in nm_disp.iterdir():
            if hook.is_file() and not hook.is_symlink():
                os.chown(hook, 0, 0)
                os.chmod(hook, 0o755)
    mod_root = root / "lib" / "modules"
    if mod_root.is_dir():
        for kdir in mod_root.iterdir():
            if kdir.is_dir():
                os.chmod(kdir, 0o755)
    # Restore +x on /opt/qcom/aistack/qairt/*/bin/** when QAIRT SDK archives were packed on Windows NTFS (mode 0644)
    qairt_parent = root / "opt" / "qcom" / "aistack" / "qairt"
    if qairt_parent.is_dir():
        for qdir in qairt_parent.iterdir():
            if qdir.is_dir() and not qdir.is_symlink() and (qdir / "bin").is_dir():
                for dirpath, _dirnames, filenames in os.walk(qdir / "bin", followlinks=False):
                    dp = Path(dirpath)
                    for fn in filenames:
                        fp = dp / fn
                        if fp.is_file() and not fp.is_symlink():
                            os.chmod(fp, 0o755)

    print(f"OEM_PREPARE_ROOTFS_OK ({board})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

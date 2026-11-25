#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Prepare a mounted Ubuntu rootfs directory for OEM image packaging.

Resets per-machine identity (/etc/machine-id, OpenSSH host keys), saved network
profiles, and APT/transient build caches on an offline mounted target directory.
"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path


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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, required=True, help="Mounted offline rootfs path")
    args = ap.parse_args()
    root = args.root.resolve()
    if not (root / "etc" / "os-release").is_file():
        raise SystemExit(f"ERROR: {root} is not a mounted Linux rootfs")

    clear_children(root / "home", keep_names={"ubuntu"})
    clear_children(root / "etc" / "NetworkManager" / "system-connections")
    clear_children(root / "etc" / "netplan", keep_names={"01-network-manager-all.yaml"})
    clear_children(root / "var" / "lib" / "NetworkManager")
    clear_children(root / "var" / "lib" / "dhcp")
    clear_children(root / "var" / "lib" / "bluetooth")
    clear_children(root / "tmp")
    clear_children(root / "var" / "tmp")
    clear_children(root / "var" / "crash")
    clear_children(root / "var" / "lib" / "apt" / "lists")
    clear_children(root / "var" / "cache" / "apt" / "archives")
    clear_children(root / "var" / "log" / "journal")

    for bin_cache in (root / "var" / "cache" / "apt").glob("*.bin"):
        bin_cache.unlink(missing_ok=True)
    for key_file in (root / "etc" / "ssh").glob("ssh_host_*"):
        key_file.unlink(missing_ok=True)

    machine_id = root / "etc" / "machine-id"
    machine_id.write_bytes(b"")
    os.chmod(machine_id, 0o444)
    dbus_dir = root / "var" / "lib" / "dbus"
    dbus_dir.mkdir(parents=True, exist_ok=True)
    dbus_mid = dbus_dir / "machine-id"
    dbus_mid.unlink(missing_ok=True)
    dbus_mid.symlink_to("/etc/machine-id")

    for acct_dir in (root / "root", root / "home" / "ubuntu"):
        if acct_dir.is_dir():
            shutil.rmtree(acct_dir / ".cache", ignore_errors=True)
    (root / "home" / "ubuntu" / ".config" / "gnome-initial-setup-done").unlink(missing_ok=True)

    fan_dir = root / "var" / "lib" / "fv04-fan"
    fan_dir.mkdir(parents=True, exist_ok=True)
    (fan_dir / "mode").write_text("auto\n", encoding="utf-8")

    mod_root = root / "lib" / "modules"
    if mod_root.is_dir():
        for kdir in mod_root.iterdir():
            if kdir.is_dir():
                os.chmod(kdir, 0o755)

    print("OEM_PREPARE_ROOTFS_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

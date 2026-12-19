#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Install or roll back an x86_64 Turnip driver in the FEX Guest RootFS."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile


LIBRARY = "libvulkan_freedreno.so"


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def check_library(path: Path) -> None:
    with path.open("rb") as source:
        header = source.read(64)
    if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
            or header[16:20] != b"\x03\x00\x3e\x00"):
        raise ValueError(f"Expected an x86_64 ELF shared library: {path}")


def replace_library(src: Path, dst: Path, expected: str) -> None:
    with tempfile.TemporaryDirectory(prefix=".turnip-", dir=dst.parent) as work:
        staged = Path(work) / dst.name
        shutil.copyfile(src, staged)
        check_library(staged)
        if digest(staged) != expected:
            raise ValueError(f"SHA-256 mismatch: {src}")
        staged.chmod(0o644)
        staged.replace(dst)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--install", type=Path, metavar="PACKAGE_DIR")
    actions.add_argument("--rollback", action="store_true")
    actions.add_argument("--check", action="store_true")
    parser.add_argument("--guest-root", type=Path, default=Path.home() / ".local/share/fex-emu/RootFS/fex-mesa")
    parser.add_argument("--original", type=Path, help="Verified backup from a previous manual install")
    args = parser.parse_args()
    if args.original is not None and args.install is None:
        parser.error("--original requires --install")

    root = args.guest_root.resolve(strict=True)
    driver = root / "usr/lib/x86_64-linux-gnu" / LIBRARY
    if driver.is_symlink() or not driver.resolve(strict=True).is_relative_to(root):
        raise SystemExit(f"Expected a regular Guest RootFS driver at {driver}")
    check_library(driver)
    state = root / ".devkit-turnip"
    backup = state / "original.so"
    if args.check:
        print(f"{digest(driver)}  {driver}")
        if backup.is_file():
            print(f"{digest(backup)}  {backup}")
        return 0

    import fcntl

    if os.geteuid() == 0 or driver.stat().st_uid != os.getuid():
        raise SystemExit("Run this command as the owner of the FEX Guest RootFS")
    state.mkdir(mode=0o700, exist_ok=True)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.rollback:
            if not backup.is_file():
                raise SystemExit("There is no saved driver to roll back to")
            replace_library(backup, driver, digest(backup))
        else:
            src = args.install / LIBRARY
            manifest = (args.install / "SHA256SUMS.txt").read_text(encoding="ascii")
            match = re.fullmatch(r"([a-f0-9]{64})  libvulkan_freedreno\.so\n?", manifest)
            if match is None or digest(src) != match[1]:
                raise SystemExit("The Turnip package does not match SHA256SUMS.txt")
            check_library(src)
            if args.original is not None and backup.exists():
                raise SystemExit(f"An original driver is already saved at {backup}")
            if not backup.exists():
                original = args.original or driver
                original_hash = digest(original)
                if original_hash == match[1]:
                    raise SystemExit("This driver is already installed. Supply its original backup with --original.")
                replace_library(original, backup, original_hash)
            if digest(driver) != match[1]:
                replace_library(src, driver, match[1])
    print(f"{digest(driver)}  {driver}")
    print(f"Saved original: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

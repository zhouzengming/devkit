#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Stage verified build artifacts into the fixed `release/<board>/` directory tree
and generate a deterministic `SHA256SUMS.txt`.

Fixed symmetric layout enforced for every board (`boards/<board>.yaml`):
  release/<board>/
  ├── kernel/          # Image*, *.dtb, boot*.img, boot*.manifest.json, overlays/*.dtbo
  ├── bootloader/      # bl2.mbn, fip.elf, u-boot*.{mbn,img,bin}, *manifest.json
  ├── packages/        # *.deb board userspace packages
  └── SHA256SUMS.txt   # Standard GNU sha256sum manifest covering all staged files
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
sys.path.insert(0, str(REPO_ROOT / "tools" / "bootimg"))

from pack_legacy_boot import parse_simple_yaml  # noqa: E402

CANONICAL_SUBDIRS = ("kernel", "bootloader", "packages")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def classify_artifact(path: Path) -> str:
    """Return target relative path inside `release/<board>/` for a single file."""
    name = path.name
    low = name.lower()
    if low.endswith(".deb"):
        return f"packages/{name}"
    if low.endswith(".dtbo"):
        return f"kernel/overlays/{name}"
    if (
        low.startswith(("u-boot", "bl2", "bl31", "fip", "tee", "openfw", "xbl"))
        or low.endswith((".mbn", ".elf", ".fv"))
    ):
        return f"bootloader/{name}"
    if (
        low.startswith(("image", "vmlinuz", "boot"))
        or low.endswith((".dtb", ".img"))
        or (low.endswith(".manifest.json") and "boot" in low)
    ):
        return f"kernel/{name}"
    raise ValueError(f"Cannot auto-classify artifact {name!r}; pass explicit --kernel/--bootloader/--package")


def copy_verified(src: Path, dst: Path) -> None:
    src_resolved = src.resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src_resolved == dst.resolve():
        return
    src_hash = sha256_file(src_resolved)
    tmp_dst = dst.with_name(f".{dst.name}.tmp")
    shutil.copy2(src_resolved, tmp_dst)
    if sha256_file(tmp_dst) != src_hash:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(f"SHA-256 mismatch while staging {src} -> {dst}")
    tmp_dst.replace(dst)


def move_verified(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        return
    copy_verified(src, dst)
    src.unlink()


def normalize_existing_tree(board_dir: Path) -> list[str]:
    """Migrate any flat or legacy subdirectory artifacts into canonical subdirs."""
    moved: list[str] = []
    if not board_dir.is_dir():
        return moved

    for p in sorted(board_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(board_dir).as_posix()
        if rel == "SHA256SUMS.txt":
            continue
        # Remove obsolete nested SHA256SUMS.txt; top-level SHA256SUMS.txt will be regenerated
        if p.name == "SHA256SUMS.txt" and rel != "SHA256SUMS.txt":
            p.unlink()
            continue
        top = rel.split("/", 1)[0]
        if top in CANONICAL_SUBDIRS:
            # Ensure .dtbo inside kernel/ lives under kernel/overlays/
            if top == "kernel" and p.suffix.lower() == ".dtbo" and rel != f"kernel/overlays/{p.name}":
                target_rel = f"kernel/overlays/{p.name}"
                move_verified(p, board_dir / target_rel)
                moved.append(f"{rel} -> {target_rel}")
            continue

        target_rel = classify_artifact(p)
        dst = board_dir / target_rel
        if dst.exists() and sha256_file(dst) == sha256_file(p):
            p.unlink()
            moved.append(f"{rel} -> {target_rel} (deduped)")
        elif dst.exists():
            raise RuntimeError(f"Conflicting files during normalization: {p} vs {dst}")
        else:
            move_verified(p, dst)
            moved.append(f"{rel} -> {target_rel}")

    # Prune empty non-canonical directories
    for d in sorted((x for x in board_dir.rglob("*") if x.is_dir()), reverse=True):
        rel = d.relative_to(board_dir).as_posix()
        if rel not in CANONICAL_SUBDIRS and not any(d.iterdir()):
            d.rmdir()

    return moved


def collect_from_build(board: str, boot_cfg: dict[str, Any]) -> list[tuple[Path, str]]:
    canon_dtb = str(boot_cfg.get("canonical_dtb", f"qcom/qcs6490-{board}.dtb"))
    dtb_name = Path(canon_dtb).name
    kout = REPO_ROOT / "kernel" / "linux" / "out" / board / "arch" / "arm64" / "boot"
    scratch_img = REPO_ROOT / "scratch" / board / "images"

    staged: list[tuple[Path, str]] = []
    if (kout / "Image").is_file():
        staged.append((kout / "Image", "kernel/Image"))
    if (kout / "dts" / canon_dtb).is_file():
        staged.append((kout / "dts" / canon_dtb, f"kernel/{dtb_name}"))
    if scratch_img.is_dir():
        for pat in (f"u-boot-{board}-*.mbn", f"u-boot-{board}-*.img", "bl2.mbn", "fip.elf"):
            for f in sorted(scratch_img.glob(pat)):
                staged.append((f, f"bootloader/{f.name}"))
    return staged


def write_sha256sums(board_dir: Path) -> list[dict[str, Any]]:
    for sub in CANONICAL_SUBDIRS:
        (board_dir / sub).mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    lines: list[str] = []
    for sub in CANONICAL_SUBDIRS:
        sub_dir = board_dir / sub
        for p in sorted(sub_dir.rglob("*")):
            if not p.is_file() or p.name.startswith("."):
                continue
            rel = p.relative_to(board_dir).as_posix()
            digest = sha256_file(p)
            size = p.stat().st_size
            entries.append({"path": rel, "bytes": size, "sha256": digest})
            lines.append(f"{digest}  {rel}")

    # Prune empty canonical dirs if no files were staged in them? Keep canonical dirs present so layout is fixed!
    sums_path = board_dir / "SHA256SUMS.txt"
    sums_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return entries


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", required=True, choices=("fv01", "fv04"), help="Board ID matching boards/<board>.yaml")
    ap.add_argument("--release-dir", type=Path, help="Override target release/<board> directory")
    ap.add_argument("--kernel", type=Path, nargs="*", default=[], help="Kernel Image, .dtb, or boot*.img files to stage")
    ap.add_argument("--overlay", type=Path, nargs="*", default=[], help="DTBO overlay files to stage under kernel/overlays/")
    ap.add_argument(
        "--prune-stale-overlays",
        action="store_true",
        help="Remove .dtbo files in kernel/overlays/ that are not present in the staged --overlay set",
    )
    ap.add_argument("--bootloader", type=Path, nargs="*", default=[], help="Bootloader binaries (.mbn, .elf, u-boot*.img) to stage")
    ap.add_argument("--package", type=Path, nargs="*", default=[], help="Board .deb packages to stage under packages/")
    ap.add_argument(
        "--from-build",
        action="store_true",
        help="Auto-collect built kernel/DTB/bootloader outputs from kernel/linux/out/<board> and scratch/<board>/images",
    )
    ap.add_argument(
        "--normalize-existing",
        action="store_true",
        help="Reorganize existing files in release/<board>/ into the fixed kernel/, bootloader/, packages/ layout",
    )
    ap.add_argument(
        "--skip-dtb-validation",
        action="store_true",
        help="Skip running tools/audit/validate_board_port.py on staged canonical .dtb",
    )
    args = ap.parse_args()

    cfg = parse_simple_yaml(REPO_ROOT / "boards" / f"{args.board}.yaml")
    boot_cfg = cfg.get("boot", {})
    board_dir = args.release_dir or (REPO_ROOT / "release" / args.board)
    board_dir.mkdir(parents=True, exist_ok=True)

    moved: list[str] = []
    if args.normalize_existing:
        moved = normalize_existing_tree(board_dir)

    staged_ops: list[tuple[Path, str]] = []
    if args.from_build:
        staged_ops.extend(collect_from_build(args.board, boot_cfg))
    for p in args.kernel:
        rel = f"kernel/overlays/{p.name}" if p.suffix.lower() == ".dtbo" else f"kernel/{p.name}"
        staged_ops.append((p, rel))
    for p in args.overlay:
        staged_ops.append((p, f"kernel/overlays/{p.name}"))
    for p in args.bootloader:
        staged_ops.append((p, f"bootloader/{p.name}"))
    for p in args.package:
        staged_ops.append((p, f"packages/{p.name}"))

    staged_new_dtb = False
    staged_image_names: set[str] = set()
    staged_overlay_names: set[str] = set()
    canon_dtb_name = Path(str(boot_cfg.get("canonical_dtb", f"qcom/qcs6490-{args.board}.dtb"))).name
    for src, rel in staged_ops:
        if not src.is_file():
            raise FileNotFoundError(f"Input artifact not found: {src}")
        copy_verified(src, board_dir / rel)
        rel_name = Path(rel).name
        if rel.startswith("kernel/") and rel_name.startswith("Image-"):
            staged_image_names.add(rel_name)
        if rel.startswith("kernel/overlays/") and rel_name.endswith(".dtbo"):
            staged_overlay_names.add(rel_name)
        if rel_name == canon_dtb_name:
            staged_new_dtb = True

    if staged_image_names and (board_dir / "kernel").is_dir():
        for old_img in sorted((board_dir / "kernel").glob("Image-*")):
            if old_img.is_file() and old_img.name not in staged_image_names:
                old_img.unlink()

    if args.prune_stale_overlays and staged_overlay_names and (board_dir / "kernel" / "overlays").is_dir():
        for old_dtbo in sorted((board_dir / "kernel" / "overlays").glob("*.dtbo")):
            if old_dtbo.is_file() and old_dtbo.name not in staged_overlay_names:
                old_dtbo.unlink()

    canon_dtb_in_rel = board_dir / "kernel" / canon_dtb_name
    if staged_new_dtb and canon_dtb_in_rel.is_file() and not args.skip_dtb_validation:
        validator = REPO_ROOT / "tools" / "audit" / "validate_board_port.py"
        subprocess.run(
            [sys.executable, "-B", str(validator), "--board", args.board, "--dtb", str(canon_dtb_in_rel)],
            check=True,
            timeout=60,
        )

    entries = write_sha256sums(board_dir)
    print(
        json.dumps(
            {
                "board": args.board,
                "release_dir": board_dir.relative_to(REPO_ROOT).as_posix() if board_dir.is_relative_to(REPO_ROOT) else str(board_dir),
                "normalized_moves": moved,
                "total_files": len(entries),
                "total_bytes": sum(e["bytes"] for e in entries),
                "sha256sums": f"{(board_dir / 'SHA256SUMS.txt').relative_to(REPO_ROOT).as_posix() if board_dir.is_relative_to(REPO_ROOT) else board_dir / 'SHA256SUMS.txt'}",
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

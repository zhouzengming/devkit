#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Run bounded ADB hardware/accelerator diagnostic commands and archive raw outputs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]


def read_adb_serial_from_board_yaml(board: str) -> str:
    cfg = REPO_ROOT / "boards" / f"{board}.yaml"
    if not cfg.is_file():
        return ""
    in_conn = False
    for raw in cfg.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith(" "):
            in_conn = line.strip() == "connection_defaults:"
            continue
        if in_conn and line.strip().startswith("adb_serial:"):
            val = line.split(":", 1)[1].strip().strip("\"'")
            return val
    return ""


def run_check(
    name: str,
    remote_cmd: str,
    adb_bin: str,
    serial: str,
    out_dir: Path,
    timeout: int = 60,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [adb_bin]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["shell", remote_cmd])

    start = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        result: dict[str, Any] = {
            "name": name,
            "command": remote_cmd,
            "exit_code": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", "replace").replace("\r", ""),
            "stderr": proc.stderr.decode("utf-8", "replace").replace("\r", ""),
        }
    except subprocess.TimeoutExpired as exc:
        result = {
            "name": name,
            "command": remote_cmd,
            "timed_out": True,
            "stdout": (exc.stdout or b"").decode("utf-8", "replace").replace("\r", ""),
            "stderr": (exc.stderr or b"").decode("utf-8", "replace").replace("\r", ""),
        }
    result["elapsed_seconds"] = round(time.time() - start, 3)
    (out_dir / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / f"{name}.txt").write_text(
        result["stdout"] + "\nSTDERR:\n" + result["stderr"], encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="Check identifier (used as output filename stem)")
    parser.add_argument("command", help="Remote shell command to execute over ADB")
    parser.add_argument("--board", default="fv01", help="Board ID matching boards/<board>.yaml")
    parser.add_argument("--serial", help="Explicit ADB device serial override")
    parser.add_argument("--adb", default=shutil.which("adb") or "adb", help="Path to adb binary")
    parser.add_argument("--out-dir", type=Path, help="Output directory (default: scratch/<board>/logs/accelerator-tests)")
    parser.add_argument("--timeout", type=int, default=60, help="Hard command timeout in seconds")
    args = parser.parse_args()

    serial = args.serial if args.serial is not None else read_adb_serial_from_board_yaml(args.board)
    out_dir = args.out_dir or (REPO_ROOT / "scratch" / args.board / "logs" / "accelerator-tests")
    res = run_check(args.name, args.command, args.adb, serial, out_dir, args.timeout)
    return 0 if res.get("exit_code") == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

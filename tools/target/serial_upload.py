#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Transfer small diagnostic files over an active serial_capture.py UART shell with SHA-256 verification."""

from __future__ import annotations

import argparse
import base64
import hashlib
from pathlib import Path
import shlex
import time

from serial_control import command, ensure_login, get_password


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", required=True, type=Path, help="Active serial_capture.py binlog path")
    parser.add_argument("--board", help="Optional board ID (fv01 or fv04) for password env lookup")
    parser.add_argument("--username", default="ubuntu", help="Target login username (default: ubuntu)")
    parser.add_argument("--password-env", help="Environment variable holding serial login password")
    parser.add_argument("source", type=Path, help="Local source file")
    parser.add_argument("destination", help="Remote destination file path on board")
    args = parser.parse_args()

    password = get_password(args.password_env, args.board)
    ensure_login(args.log, args.username, password, 35)
    raw = args.source.read_bytes()
    payload = base64.b64encode(raw).decode("ascii")
    temporary = shlex.quote(args.destination + ".b64")
    for offset in range(0, len(payload), 512):
        redirect = ">" if offset == 0 else ">>"
        cmd = f"printf '%s' {shlex.quote(payload[offset : offset + 512])} {redirect} {temporary}"
        command(args.log, cmd, args.username, None, 25, False)
        time.sleep(0.08)
    destination = shlex.quote(args.destination)
    result = command(
        args.log,
        f"base64 -d {temporary} > {destination} && rm -f {temporary} && sha256sum {destination}",
        args.username,
        None,
        25,
        False,
    ).decode("utf-8", errors="replace")
    expected = hashlib.sha256(raw).hexdigest()
    if expected not in result:
        raise SystemExit(f"Transfer checksum mismatch: {result}")
    print(f"UPLOAD_OK {args.destination} sha256={expected}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

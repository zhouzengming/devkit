#!/usr/bin/env python3
"""Transfer small diagnostic sources over the existing COM6 shell, with SHA256."""

import argparse
import base64
import hashlib
from pathlib import Path
import shlex
import time

from serial_control import command, ensure_login, get_password


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--log', required=True, type=Path)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination')
    args = parser.parse_args()
    password = get_password(None)
    ensure_login(args.log, 'ubuntu', password, 35)
    payload = base64.b64encode(args.source.read_bytes()).decode()
    temporary = shlex.quote(args.destination + '.b64')
    for offset in range(0, len(payload), 512):
        redirect = '>' if offset == 0 else '>>'
        cmd = f"printf '%s' {shlex.quote(payload[offset:offset + 512])} {redirect} {temporary}"
        command(args.log, cmd, 'ubuntu', None, 25, False)
        time.sleep(0.08)
    destination = shlex.quote(args.destination)
    result = command(args.log, f'base64 -d {temporary} > {destination}; sha256sum {destination}',
                     'ubuntu', None, 25, False).decode()
    expected = hashlib.sha256(args.source.read_bytes()).hexdigest()
    if expected not in result:
        raise SystemExit(f'Transfer checksum mismatch: {result}')
    print(f'UPLOAD_OK {args.destination} sha256={expected}')


if __name__ == '__main__':
    main()

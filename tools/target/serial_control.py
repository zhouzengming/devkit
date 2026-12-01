#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Control a board UART console through serial_capture.py's atomic request file.

The capture process owns the serial port. This helper only queues requests and
reads the append-only binlog, so it can run while kernel/userspace output is active.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import sys
import time
import uuid

ANSI_RE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
SHELL_PROMPT_RE = rb"@[A-Za-z0-9_.-]+:[^\r\n]*[$#]"
LOGIN_PROMPT_RE = rb"(?:[A-Za-z0-9_.-]+\s+)?login:"


def read_from(path: pathlib.Path, offset: int) -> tuple[bytes, int]:
    if not path.exists():
        return b"", offset
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        length = stream.tell()
        if length < offset:
            offset = 0
        stream.seek(offset)
        data = stream.read()
    return data, offset + len(data)


def recent(path: pathlib.Path, limit: int = 131072) -> bytes:
    if not path.exists():
        return b""
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        length = stream.tell()
        stream.seek(max(0, length - limit))
        return stream.read()


def enqueue(log_path: pathlib.Path, request: dict) -> None:
    send_path = pathlib.Path(str(log_path) + ".send.json")
    send_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = send_path.with_name(send_path.name + f".{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(request, separators=(",", ":")), encoding="utf-8")
    for attempt in range(40):
        try:
            os.replace(tmp, send_path)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def send_text(log_path: pathlib.Path, text: str, label: str, sensitive: bool = False) -> None:
    enqueue(log_path, {"action": "text", "label": label, "text": text, "sensitive": sensitive})


def send_sysrq(
    log_path: pathlib.Path, key: str, break_seconds: float = 0.30, gap_seconds: float = 0.25
) -> None:
    if len(key) != 1 or not key.isascii():
        raise ValueError("SysRq key must be one ASCII character")
    enqueue(
        log_path,
        {
            "action": "sysrq",
            "key": key,
            "break_seconds": break_seconds,
            "gap_seconds": gap_seconds,
        },
    )


def wait_regex(
    log_path: pathlib.Path, pattern: bytes, timeout: float, start: int | None = None
) -> tuple[bytes, int]:
    offset = start
    if offset is None:
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            offset = stream.tell()
    deadline = time.monotonic() + timeout
    data = bytearray()
    while time.monotonic() < deadline:
        chunk, offset = read_from(log_path, offset)
        if chunk:
            data.extend(chunk)
            if re.search(pattern, bytes(data), re.IGNORECASE | re.MULTILINE):
                return bytes(data), offset
        time.sleep(0.10)
    raise TimeoutError(f"timed out waiting for {pattern!r}; tail={bytes(data[-2000:])!r}")


def get_password(explicit_env: str | None, board: str | None = None) -> str:
    if explicit_env:
        value = os.environ.get(explicit_env)
        if value is None:
            raise RuntimeError(f"environment variable {explicit_env} is not set")
        return value
    candidates = ["DEVKIT_SERIAL_PASSWORD"]
    if board:
        candidates.append(f"{board.upper()}_SERIAL_PASSWORD")
    candidates.extend(["FV01_SERIAL_PASSWORD", "FV04_SERIAL_PASSWORD"])
    for env_name in candidates:
        value = os.environ.get(env_name)
        if value is not None:
            return value
    return ""


def ensure_login(log_path: pathlib.Path, username: str, password: str, timeout: float) -> None:
    start = log_path.stat().st_size
    send_text(log_path, "\r", "serial live prompt check")
    tail, offset = wait_regex(
        log_path, rb"(?:" + SHELL_PROMPT_RE + rb"|" + LOGIN_PROMPT_RE + rb")", timeout, start=start
    )
    if re.search(SHELL_PROMPT_RE, tail):
        return
    send_text(log_path, f"{username}\r", "serial login username")
    login_tail, offset = wait_regex(
        log_path, rb"(?:Password:|" + SHELL_PROMPT_RE + rb")", timeout, start=offset
    )
    if re.search(SHELL_PROMPT_RE, login_tail):
        return
    send_text(log_path, f"{password}\r", "serial login password", sensitive=True)
    result, _ = wait_regex(
        log_path, rb"(?:" + SHELL_PROMPT_RE + rb"|Login incorrect)", timeout, start=offset
    )
    if b"Login incorrect" in result:
        raise RuntimeError("serial login failed")


def command(
    log_path: pathlib.Path,
    cmd: str,
    username: str,
    password: str | None,
    timeout: float,
    do_login: bool,
    use_sudo: bool = False,
) -> bytes:
    cmd = cmd.rstrip("\r\n")
    if do_login:
        if password is None:
            raise ValueError("password is required with --login")
        ensure_login(log_path, username, password, timeout)
    if use_sudo and password is None:
        raise ValueError("password is required with --sudo")
    token = uuid.uuid4().hex[:8]
    begin = f"__SERIAL_BEGIN_{token}__"
    end = f"__SERIAL_END_{token}__"
    send_text(log_path, "stty -echo\r", "serial command echo off", sensitive=False)
    time.sleep(0.25)
    with log_path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        start = stream.tell()
    inner = (
        "export SYSTEMD_PAGER=cat PAGER=cat SYSTEMD_COLORS=0; "
        f"printf '\\n{begin}\\n'; {cmd}; printf '\\n{end}\\n'"
    )
    script = (
        ("sudo -n sh -c " if not password else "sudo -k -S -p '' sh -c ") + shlex.quote(inner)
        if use_sudo
        else inner
    )
    send_text(log_path, script + "\r", f"serial command {token}", sensitive=False)
    if use_sudo and password:
        time.sleep(0.35)
        send_text(log_path, f"{password}\r", "serial sudo command password", sensitive=True)
    try:
        data, _ = wait_regex(log_path, re.escape(end).encode(), timeout, start=start)
    finally:
        send_text(log_path, "stty echo\r", "serial command echo on", sensitive=False)
    clean = ANSI_RE.sub(b"", data).decode("utf-8", "replace")
    if begin in clean and end in clean:
        clean = clean.split(begin, 1)[1].rsplit(end, 1)[0].strip("\r\n")
    return clean.encode()


def reboot_bootloader(
    log_path: pathlib.Path,
    username: str,
    password: str,
    timeout: float,
    direct_helper: str | None = None,
) -> None:
    if direct_helper is not None and not direct_helper.startswith("/"):
        raise ValueError("direct helper must be an absolute board path")
    ensure_login(log_path, username, password, timeout)
    if direct_helper:
        q_helper = shlex.quote(direct_helper)
        reboot_cmd = f"sh -c 'if [ -x {q_helper} ]; then exec {q_helper}; else exec systemctl --no-block --reboot-argument=bootloader reboot; fi'"
    else:
        reboot_cmd = "systemctl --no-block --reboot-argument=bootloader reboot"
    sudo_prefix = "sudo -n" if not password else "sudo -k -S -p ''"
    send_text(log_path, f"{sudo_prefix} {reboot_cmd}\r", "serial reboot bootloader")
    if password:
        time.sleep(0.35)
        send_text(log_path, f"{password}\r", "serial sudo password", sensitive=True)
    time.sleep(1.0)


def safe_reboot(log_path: pathlib.Path, timeout: float = 20.0) -> None:
    send_sysrq(log_path, "s")
    wait_regex(log_path, rb"sysrq: Emergency Sync", min(timeout, 15.0))
    time.sleep(0.5)
    send_sysrq(log_path, "b")
    time.sleep(0.5)


def usb_rebind(log_path: pathlib.Path, username: str, password: str, timeout: float) -> bytes:
    cmd = """for svc in fv01-usb-gadget-setup.service fv04-usb-gadget-setup.service; do
    if systemctl list-unit-files "$svc" >/dev/null 2>&1; then
        systemctl restart "$svc" adbd.service || true
    fi
done
sleep 2
printf 'UDC='; cat /sys/kernel/config/usb_gadget/g1/UDC 2>/dev/null || true
printf ' STATE='; cat /sys/class/udc/*/state 2>/dev/null || true
"""
    return command(log_path, cmd, username, password, timeout, True, True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", required=True, type=pathlib.Path, help="Active serial_capture.py binlog path")
    parser.add_argument("--board", help="Optional board ID (fv01 or fv04) for password env lookup")
    sub = parser.add_subparsers(dest="action", required=True)

    p_send = sub.add_parser("send")
    p_send.add_argument("text")
    p_send.add_argument("--label", default="serial text")
    p_send.add_argument("--sensitive", action="store_true")

    p_sysrq = sub.add_parser("sysrq")
    p_sysrq.add_argument("key")
    p_sysrq.add_argument("--break-seconds", type=float, default=0.30)
    p_sysrq.add_argument("--gap-seconds", type=float, default=0.25)

    p_login = sub.add_parser("login")
    p_login.add_argument("--username", default="ubuntu")
    p_login.add_argument("--password-env")
    p_login.add_argument("--timeout", type=float, default=35.0)

    p_cmd = sub.add_parser("command")
    p_cmd.add_argument("command")
    p_cmd.add_argument("--username", default="ubuntu")
    p_cmd.add_argument("--password-env")
    p_cmd.add_argument("--login", action="store_true")
    p_cmd.add_argument("--sudo", action="store_true")
    p_cmd.add_argument("--timeout", type=float, default=45.0)

    p_safe = sub.add_parser("safe-reboot")
    p_safe.add_argument("--timeout", type=float, default=20.0)

    p_usb = sub.add_parser("usb-rebind")
    p_usb.add_argument("--username", default="ubuntu")
    p_usb.add_argument("--password-env")
    p_usb.add_argument("--timeout", type=float, default=45.0)

    p_reboot = sub.add_parser("reboot-bootloader")
    p_reboot.add_argument("--username", default="ubuntu")
    p_reboot.add_argument("--password-env")
    p_reboot.add_argument("--timeout", type=float, default=35.0)
    p_reboot.add_argument(
        "--direct-helper",
        default="/usr/local/sbin/reboot_to_bootloader_clean",
        help="Absolute board path to Fastboot transition helper (falls back to systemctl reboot bootloader)",
    )

    args = parser.parse_args(argv)
    if args.action == "send":
        send_text(args.log, args.text, args.label, args.sensitive)
    elif args.action == "sysrq":
        send_sysrq(args.log, args.key, args.break_seconds, args.gap_seconds)
        print(f"queued SysRq {args.key}")
    elif args.action == "login":
        ensure_login(args.log, args.username, get_password(args.password_env, args.board), args.timeout)
        print("serial shell ready")
    elif args.action == "safe-reboot":
        safe_reboot(args.log, args.timeout)
        print("sync and SysRq reboot requested")
    elif args.action == "usb-rebind":
        output = usb_rebind(args.log, args.username, get_password(args.password_env, args.board), args.timeout)
        sys.stdout.buffer.write(output + b"\n")
    elif args.action == "reboot-bootloader":
        reboot_bootloader(
            args.log,
            args.username,
            get_password(args.password_env, args.board),
            args.timeout,
            args.direct_helper,
        )
        print("bootloader reboot requested")
    elif args.action == "command":
        password = get_password(args.password_env, args.board) if (args.login or args.sudo) else None
        output = command(args.log, args.command, args.username, password, args.timeout, args.login, args.sudo)
        sys.stdout.buffer.write(output + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

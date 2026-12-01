#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exclusive UART log capture daemon with optional atomic TX/SysRq request queue.

Reads default UART port/baud from boards/<board>.yaml (or explicit --port / --baud),
appends raw console bytes to <output>, and optionally processes queued JSON TX/SysRq
requests from serial_control.py when --allow-tx is enabled.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import serial
from serial.tools.list_ports import comports

REPO_ROOT = Path(__file__).resolve().parents[2]


def parse_simple_yaml(path: Path) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, sep, val = line.strip().partition(":")
        if not sep:
            continue
        val = val.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if not val:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                parsed: Any = val[1:-1]
            elif val.lower() in ("null", "~"):
                parsed = None
            elif val.lower() in ("true", "false"):
                parsed = val.lower() == "true"
            else:
                try:
                    parsed = int(val, 0)
                except ValueError:
                    parsed = val
            parent[key] = parsed
    return root


def resolve_uart_config(args: argparse.Namespace) -> tuple[str, int]:
    port_name = args.port or os.environ.get("DEVKIT_UART_PORT", "")
    baud = args.baud
    if args.board:
        cfg_path = args.board_config or (REPO_ROOT / "boards" / f"{args.board}.yaml")
        if cfg_path.is_file():
            conn = parse_simple_yaml(cfg_path).get("connection_defaults", {})
            if not port_name and conn.get("uart_port"):
                port_name = str(conn["uart_port"])
            if baud is None and conn.get("uart_baud"):
                baud = int(conn["uart_baud"])
    if not port_name:
        raise SystemExit(
            "ERROR: UART port not specified. Pass --port <COMx|/dev/ttyUSBx>, set DEVKIT_UART_PORT, "
            "or set connection_defaults.uart_port in boards/<board>.yaml."
        )
    return port_name, (baud or 115200)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("output", type=Path, help="Output raw UART binlog path (e.g. scratch/fv04/logs/uart.binlog)")
    ap.add_argument(
        "duration",
        nargs="?",
        type=int,
        default=0,
        help="Capture duration in seconds (0 = continuous until <output>.stop exists)",
    )
    ap.add_argument("--board", help="Board ID matching boards/<board>.yaml (fv01 or fv04)")
    ap.add_argument("--board-config", type=Path, help="Explicit path to board YAML")
    ap.add_argument("--port", help="Serial device (e.g. COM6 or /dev/ttyUSB0)")
    ap.add_argument("--baud", type=int, help="Baud rate (default: 115200 or board YAML uart_baud)")
    ap.add_argument("--allow-tx", action="store_true", help="Enable atomic <output>.send.json TX/SysRq queue")
    args = ap.parse_args(argv)

    port_name, baud = resolve_uart_config(args)
    output: Path = args.output
    seconds: int = args.duration
    allow_tx: bool = args.allow_tx

    output.parent.mkdir(parents=True, exist_ok=True)
    state_path = output.with_suffix(output.suffix + ".state.json")
    stop_path = output.with_suffix(output.suffix + ".stop")
    send_path = output.with_suffix(output.suffix + ".send.json")
    state: dict[str, Any] = {
        "pid": os.getpid(),
        "board": args.board,
        "port": port_name,
        "baud": baud,
        "started": datetime.datetime.now().astimezone().isoformat(),
        "bytes_received": 0,
        "status": "opening",
        "open_attempts": 0,
        "serial_errors": 0,
        "allow_tx": allow_tx,
        "bytes_sent": 0,
        "breaks_sent": 0,
    }

    def status(value: str) -> None:
        state["status"] = value
        state["heartbeat"] = datetime.datetime.now().astimezone().isoformat()
        try:
            state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"heartbeat update skipped: {exc}", file=sys.stderr, flush=True)

    port = None
    try:
        with output.open("ab", buffering=0) as stream, output.with_suffix(
            output.suffix + ".events.jsonl"
        ).open("a", encoding="utf-8", buffering=1) as events:
            def event(kind: str, **fields: Any) -> None:
                events.write(
                    json.dumps(
                        {
                            "timestamp": datetime.datetime.now().astimezone().isoformat(),
                            "event": kind,
                            **fields,
                        }
                    )
                    + "\n"
                )

            marker = f"\r\n--- capture {state['started']} {port_name} {baud} ---\r\n"
            stream.write(marker.encode("utf-8"))
            status("waiting_for_port")
            deadline = time.monotonic() + seconds if seconds > 0 else float("inf")
            heartbeat_at = 0.0
            retry_at = 0.0
            while time.monotonic() < deadline and not stop_path.exists():
                try:
                    if port is None:
                        if time.monotonic() < retry_at:
                            time.sleep(0.1)
                            continue
                        retry_at = time.monotonic() + 2.0
                        state["port_present"] = (
                            Path(port_name).exists()
                            if port_name.startswith("/")
                            else any(p.device.upper() == port_name.upper() for p in comports())
                        )
                        if not state["port_present"]:
                            status("waiting_for_port")
                            continue
                        port = serial.Serial(
                            port=None,
                            baudrate=baud,
                            timeout=0.2,
                            write_timeout=2,
                            dsrdtr=False,
                            rtscts=False,
                            xonxoff=False,
                        )
                        port.port = port_name
                        port.dtr = False
                        port.rts = False
                        state["open_attempts"] += 1
                        port.open()
                        state["last_opened"] = datetime.datetime.now().astimezone().isoformat()
                        event("port_opened", attempt=state["open_attempts"])
                        status("listening")
                        print(json.dumps(state), flush=True)
                    if allow_tx and send_path.exists():
                        request = json.loads(send_path.read_text(encoding="utf-8-sig"))
                        action = request.get("action", "text")
                        send_path.unlink()
                        if action == "text":
                            text = request["text"]
                            payload = text.encode("utf-8")
                            if not 0 < len(payload) <= 8192:
                                raise ValueError("Serial request length outside 1..8192")
                            count = port.write(payload)
                            port.flush()
                            state["bytes_sent"] += count
                            shown_tx = "<redacted>" if request.get("sensitive") else text
                            event(
                                "transmitted",
                                label=request.get("label", "console input"),
                                length=count,
                                text=shown_tx,
                            )
                            if count != len(payload):
                                raise serial.SerialException("Short serial write; input not retried")
                        elif action == "sysrq":
                            key = str(request.get("key", "b"))
                            if len(key) != 1 or not key.isascii():
                                raise ValueError("SysRq key must be one ASCII character")
                            break_seconds = float(request.get("break_seconds", 0.30))
                            if not 0.05 <= break_seconds <= 1.0:
                                raise ValueError("break_seconds must be in 0.05..1.0")
                            gap_seconds = float(request.get("gap_seconds", 0.25))
                            if not 0.0 <= gap_seconds <= 2.0:
                                raise ValueError("gap_seconds must be in 0..2")
                            port.send_break(break_seconds)
                            state["breaks_sent"] += 1
                            time.sleep(gap_seconds)
                            payload = key.encode("ascii")
                            count = port.write(payload)
                            port.flush()
                            state["bytes_sent"] += count
                            event(
                                "sysrq_sent",
                                key=key,
                                break_seconds=break_seconds,
                                gap_seconds=gap_seconds,
                                length=count,
                            )
                            if count != 1:
                                raise serial.SerialException("Short SysRq key write; input not retried")
                        else:
                            raise ValueError(f"Unsupported serial action: {action}")
                    data = port.read(port.in_waiting or 1)
                    if data:
                        stream.write(data)
                        state["bytes_received"] += len(data)
                        state["last_received"] = datetime.datetime.now().astimezone().isoformat()
                except (serial.SerialException, OSError) as exc:
                    state["serial_errors"] += 1
                    state["last_serial_error"] = repr(exc)
                    event("serial_error", error=repr(exc))
                    if port is not None:
                        try:
                            port.close()
                        except OSError:
                            pass
                    port = None
                    retry_at = time.monotonic() + 2.0
                    status("waiting_for_port")
                if time.monotonic() >= heartbeat_at:
                    status("listening" if port is not None else "waiting_for_port")
                    heartbeat_at = time.monotonic() + 2.0
        status("stopped")
    except Exception as exc:
        state["error"] = repr(exc)
        status("error")
        raise
    finally:
        if port is not None:
            port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

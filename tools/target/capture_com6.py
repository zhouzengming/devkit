import datetime
import json
import os
import pathlib
import sys
import time

import serial
from serial.tools.list_ports import comports


def main() -> int:
    output = pathlib.Path(sys.argv[1])
    seconds = int(sys.argv[2])
    allow_tx = "--allow-tx" in sys.argv[3:]
    output.parent.mkdir(parents=True, exist_ok=True)
    state_path = output.with_suffix(output.suffix + ".state.json")
    stop_path = output.with_suffix(output.suffix + ".stop")
    send_path = output.with_suffix(output.suffix + ".send.json")
    state = {"pid": os.getpid(), "port": "COM6", "baud": 115200,
             "started": datetime.datetime.now().astimezone().isoformat(),
             "bytes_received": 0, "status": "opening",
             "open_attempts": 0, "serial_errors": 0,
             "allow_tx": allow_tx, "bytes_sent": 0, "breaks_sent": 0}

    def status(value):
        state["status"] = value
        state["heartbeat"] = datetime.datetime.now().astimezone().isoformat()
        # PowerShell Get-Content can keep a handle without FILE_SHARE_DELETE.
        # Renaming a temporary file over that path can fail with WinError 5.
        # Heartbeat publication must never terminate serial capture.
        try:
            state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"heartbeat update skipped: {exc}", file=sys.stderr, flush=True)

    port = None
    try:
        with output.open("ab", buffering=0) as stream, output.with_suffix(
            output.suffix + ".events.jsonl"
        ).open("a", encoding="utf-8", buffering=1) as events:
            def event(kind, **fields):
                events.write(json.dumps({
                    "timestamp": datetime.datetime.now().astimezone().isoformat(),
                    "event": kind, **fields,
                }) + "\n")

            marker = f"\r\n--- capture {state['started']} COM6 115200 ---\r\n"
            stream.write(marker.encode())
            status("waiting_for_port")
            deadline = time.monotonic() + seconds if seconds > 0 else float("inf")
            heartbeat_at = 0
            retry_at = 0
            while time.monotonic() < deadline and not stop_path.exists():
                try:
                    if port is None:
                        if time.monotonic() < retry_at:
                            time.sleep(0.1)
                            continue
                        retry_at = time.monotonic() + 2
                        state["port_present"] = any(p.device.upper() == "COM6" for p in comports())
                        if not state["port_present"]:
                            status("waiting_for_port")
                            continue
                        # Set modem lines before each open. Never transmit bytes.
                        port = serial.Serial(port=None, baudrate=115200, timeout=0.2,
                                             write_timeout=2, dsrdtr=False,
                                             rtscts=False, xonxoff=False)
                        port.port = "COM6"
                        port.dtr = False
                        port.rts = False
                        state["open_attempts"] += 1
                        port.open()
                        state["last_opened"] = datetime.datetime.now().astimezone().isoformat()
                        event("port_opened", attempt=state["open_attempts"])
                        status("listening")
                        print(json.dumps(state), flush=True)
                    if allow_tx and send_path.exists():
                        # Explicit console mode only. Consume one prepared
                        # request. Supported actions are "text" (default) and
                        # "sysrq" (UART BREAK followed by one SysRq key).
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
                            event("transmitted", label=request.get("label", "console input"),
                                  length=count,
                                  text=shown_tx)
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
                            event("sysrq_sent", key=key, break_seconds=break_seconds,
                                  gap_seconds=gap_seconds, length=count)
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
                    retry_at = time.monotonic() + 2
                    status("waiting_for_port")
                if time.monotonic() >= heartbeat_at:
                    status("listening" if port is not None else "waiting_for_port")
                    heartbeat_at = time.monotonic() + 2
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

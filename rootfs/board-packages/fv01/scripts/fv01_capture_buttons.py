#!/usr/bin/env python3
"""Non-exclusive evdev listener for FV01 3 physical buttons (event0, event1, event3)."""

import datetime
import fcntl
import os
import select
import signal
import struct
import sys

EVENT_STRUCT = struct.Struct("<qqHHi")
KEY_NAMES = {
    114: "KEY_VOLUMEDOWN",
    115: "KEY_VOLUMEUP",
    116: "KEY_POWER",
}
VAL_NAMES = {
    0: "RELEASE",
    1: "PRESS",
    2: "REPEAT",
}
LOG_PATH = "/tmp/fv01-button-events.log"
DEVICES = [
    "/dev/input/event0",
    "/dev/input/event1",
    "/dev/input/event3",
]

running = True


def handle_sig(_signum, _frame):
    global running
    running = False


def get_evdev_name(fd: int, fallback: str) -> str:
    try:
        buf = bytearray(256)
        # _IOC(_IOC_READ=2, 'E'=0x45, 0x06, 256) = 0x81004506
        fcntl.ioctl(fd, 0x81004506, buf, True)
        name = bytes(buf).split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        return name or fallback
    except OSError:
        return fallback


def main() -> int:
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    fds = {}
    with open(LOG_PATH, "a", encoding="utf-8", buffering=1) as log:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log.write(f"=== FV01 Button Capture Started at {now} (PID {os.getpid()}) ===\n")
        for path in DEVICES:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as exc:
                log.write(f"ERROR opening {path}: {exc}\n")
                continue
            name = get_evdev_name(fd, os.path.basename(path))
            fds[fd] = (path, name)
            log.write(f"Listening on {path} -> {name}\n")
        log.flush()

        if not fds:
            log.write("No button evdev devices opened; exiting.\n")
            log.flush()
            return 1

        try:
            while running:
                readable, _, _ = select.select(list(fds.keys()), [], [], 1.0)
                for fd in readable:
                    path, name = fds[fd]
                    while True:
                        try:
                            chunk = os.read(fd, EVENT_STRUCT.size * 16)
                        except BlockingIOError:
                            break
                        if not chunk:
                            break
                        for offset in range(0, len(chunk) - (len(chunk) % EVENT_STRUCT.size), EVENT_STRUCT.size):
                            sec, usec, ev_type, code, value = EVENT_STRUCT.unpack_from(chunk, offset)
                            if ev_type == 1:  # EV_KEY
                                kname = KEY_NAMES.get(code, f"KEY_{code}")
                                vname = VAL_NAMES.get(value, f"VAL_{value}")
                                ts = f"{sec}.{usec:06d}"
                                log.write(f"[{ts}] {path} ({name}) code={code} ({kname}) state={vname} ({value})\n")
                                log.flush()
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            done_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log.write(f"=== FV01 Button Capture Stopped at {done_ts} ===\n")
            log.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

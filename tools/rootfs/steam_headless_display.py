#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Opt-in virtual monitor for Steam Link on GNOME Wayland."""
import argparse
import os
from pathlib import Path
import shutil
import signal
import sys
import time
import subprocess
import tempfile


def log(msg: str) -> None:
    print(f"[steam-headless-display] {msg}", flush=True)


def is_physical_monitor(mon) -> bool:
    conn, vendor, _prod, _ser = (str(x) for x in mon[0])
    return vendor != "MetaVendor" and not conn.startswith("Meta-")


class HeadlessDisplayKeeper:
    def __init__(self, mirror_rdp: bool) -> None:
        from dbus.mainloop.glib import DBusGMainLoop

        self.mirror_rdp = mirror_rdp
        Gst.init(None)
        DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SessionBus()
        self.loop = GLib.MainLoop()
        self.v_sess = None
        self.v_stream = None
        self.v_pipe = None
        self.creating = False
        self.pre_serials: set[str] = set()
        self.our_serial: str = ""
        self.last_mirror_attempt = 0.0
        self.reconcile_pending = False

        self.bus.add_signal_receiver(
            self._on_monitors_changed,
            signal_name="MonitorsChanged",
            dbus_interface="org.gnome.Mutter.DisplayConfig",
        )
        add_signal = GLibUnix.signal_add if GLibUnix is not None else GLib.unix_signal_add
        add_signal(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_quit)
        add_signal(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_quit)
        self._schedule_reconcile(100)

    def _on_quit(self) -> bool:
        self._stop_virtual_monitor()
        self.loop.quit()
        return False

    def _on_monitors_changed(self) -> None:
        self._schedule_reconcile(150)

    def _schedule_reconcile(self, delay_ms: int) -> None:
        if self.reconcile_pending:
            return
        self.reconcile_pending = True
        GLib.timeout_add(delay_ms, self._reconcile)

    def _stop_virtual_monitor(self) -> None:
        pipe, sess = self.v_pipe, self.v_sess
        self.v_pipe = self.v_sess = self.v_stream = None
        self.creating = False
        self.our_serial = ""
        if pipe is not None:
            pipe.set_state(Gst.State.NULL)
            pipe.get_bus().remove_signal_watch()
        if sess is not None:
            try:
                sess.Stop(dbus_interface="org.gnome.Mutter.ScreenCast.Session")
            except dbus.DBusException as exc:
                log(f"ScreenCast session already unavailable: {exc}")

    def _retry(self, reason: str) -> None:
        log(reason)
        self._stop_virtual_monitor()
        self._schedule_reconcile(1500)

    def _start_virtual_monitor(self, current_serials: set[str]) -> None:
        if self.v_sess is not None or self.creating:
            return
        self.creating = True
        self.pre_serials = set(current_serials)
        try:
            sc = self.bus.get_object("org.gnome.Mutter.ScreenCast", "/org/gnome/Mutter/ScreenCast")
            sess_path = sc.CreateSession({}, dbus_interface="org.gnome.Mutter.ScreenCast")
            sess = self.bus.get_object("org.gnome.Mutter.ScreenCast", sess_path)
            self.v_sess = sess
            stream_path = sess.RecordVirtual(
                {"is-platform": dbus.Boolean(True), "cursor-mode": dbus.UInt32(1)},
                dbus_interface="org.gnome.Mutter.ScreenCast.Session",
            )
            stream = self.bus.get_object("org.gnome.Mutter.ScreenCast", stream_path)

            def _on_closed() -> None:
                if self.v_sess is sess:
                    self._retry("Mutter closed the virtual monitor session")

            def _startup_deadline() -> bool:
                if self.v_sess is sess and self.creating:
                    self._retry("Virtual monitor did not start within 8 seconds")
                return False

            def _on_pw_added(node_id) -> None:
                if self.v_sess is not sess or self.v_pipe is not None:
                    return
                nid = int(node_id)
                try:
                    pipe = Gst.parse_launch(
                        f"pipewiresrc path={nid} ! "
                        "video/x-raw,max-framerate=60/1,width=1920,height=1080 ! "
                        "fakesink sync=false"
                    )
                    self.v_pipe = pipe
                    bus = pipe.get_bus()
                    bus.add_signal_watch()

                    def _message(_bus, msg) -> None:
                        if self.v_pipe is not pipe:
                            return
                        if msg.type == Gst.MessageType.ERROR:
                            error, _debug = msg.parse_error()
                            self._retry(f"Virtual monitor pipeline failed: {error}")
                        elif msg.type == Gst.MessageType.EOS:
                            self._retry("Virtual monitor pipeline ended")
                        elif msg.type == Gst.MessageType.STATE_CHANGED and msg.src == pipe:
                            _old, state, _pending = msg.parse_state_changed()
                            if self.creating and state == Gst.State.PLAYING:
                                self.creating = False
                                log(f"Virtual monitor is playing on PipeWire node {nid}")
                                self._schedule_reconcile(500)

                    bus.connect("message", _message)
                    if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                        self._retry("Could not start the virtual monitor pipeline")
                except GLib.Error as exc:
                    self._retry(f"Could not configure the virtual monitor pipeline: {exc}")

            sess.connect_to_signal("Closed", _on_closed, dbus_interface="org.gnome.Mutter.ScreenCast.Session")
            stream.connect_to_signal(
                "PipeWireStreamAdded", _on_pw_added, dbus_interface="org.gnome.Mutter.ScreenCast.Stream"
            )
            self.v_stream = stream
            sess.Start(dbus_interface="org.gnome.Mutter.ScreenCast.Session")
            GLib.timeout_add_seconds(8, _startup_deadline)
        except dbus.DBusException as exc:
            self._retry(f"Could not start the virtual monitor: {exc}")

    def _try_mirror_virtual_monitors(self, dc, cfg_serial: int, monitors, logical_monitors) -> None:
        if len(monitors) < 2:
            return
        if len(logical_monitors) == 1 and len(logical_monitors[0][5]) == len(monitors):
            return
        now = time.monotonic()
        if now - self.last_mirror_attempt < 1.0:
            return

        # Find a common (width, height) supported by all active virtual monitors (prefer 1920x1080)
        mode_maps: list[dict[tuple[int, int], str]] = []
        current_res: tuple[int, int] | None = None
        for m in monitors:
            mmap: dict[tuple[int, int], str] = {}
            for md in m[1]:
                mid = str(md[0])
                res = (int(md[1]), int(md[2]))
                if res not in mmap or md[6].get("is-current") or md[6].get("is-preferred"):
                    mmap[res] = mid
                if str(m[0][3]) != self.our_serial and md[6].get("is-current"):
                    current_res = res
            mode_maps.append(mmap)

        common = set(mode_maps[0].keys())
        for mp in mode_maps[1:]:
            common &= set(mp.keys())
        if not common:
            return

        if (1920, 1080) in common:
            target_res = (1920, 1080)
        elif current_res and current_res in common:
            target_res = current_res
        else:
            target_res = sorted(common, reverse=True)[0]

        ordered = sorted(
            zip(monitors, mode_maps),
            key=lambda pair: (0 if str(pair[0][0][3]) == self.our_serial else 1, str(pair[0][0][0])),
        )
        mon_entries = [
            (str(m[0][0]), mp[target_res], dbus.Dictionary({}, signature="sv"))
            for m, mp in ordered
        ]
        new_logical = [
            (
                dbus.Int32(0),
                dbus.Int32(0),
                dbus.Double(1.0),
                dbus.UInt32(0),
                dbus.Boolean(True),
                dbus.Array(mon_entries, signature="(ssa{sv})"),
            )
        ]
        self.last_mirror_attempt = now
        try:
            dc.ApplyMonitorsConfig(
                dbus.UInt32(cfg_serial),
                dbus.UInt32(1),
                dbus.Array(new_logical, signature="(iiduba(ssa{sv}))"),
                dbus.Dictionary({}, signature="sv"),
                dbus_interface="org.gnome.Mutter.DisplayConfig",
            )
            log(f"Mirrored {len(mon_entries)} virtual monitors at {target_res[0]}x{target_res[1]}: {[e[0] for e in mon_entries]}")
        except Exception as exc:
            log(f"Mirror ApplyMonitorsConfig skipped: {exc}")

    def _reconcile(self) -> bool:
        self.reconcile_pending = False
        try:
            dc = self.bus.get_object("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig")
            cfg_serial, monitors, logical_monitors, _props = dc.GetCurrentState(
                dbus_interface="org.gnome.Mutter.DisplayConfig"
            )
        except Exception:
            GLib.timeout_add(1500, lambda: (self._schedule_reconcile(50), False)[-1])
            return False

        if any(is_physical_monitor(m) for m in monitors):
            if self.v_sess is not None or self.creating:
                log("Physical display detected; releasing headless virtual monitor")
                self._stop_virtual_monitor()
            return False

        cur_serials = {str(m[0][3]) for m in monitors}
        if self.v_sess is not None and not self.creating:
            if not self.our_serial:
                diff = sorted(cur_serials - self.pre_serials)
                if diff:
                    self.our_serial = diff[0]
                    for m in monitors:
                        if str(m[0][3]) == self.our_serial:
                            log(f"Persistent virtual monitor active: {tuple(str(x) for x in m[0])}")
            elif self.our_serial not in cur_serials:
                log("Persistent virtual monitor disappeared; recreating")
                self._stop_virtual_monitor()

        if self.v_sess is None and not self.creating:
            self._start_virtual_monitor(cur_serials)
            return False

        if self.mirror_rdp and self.our_serial and not self.creating and len(monitors) == 2:
            self._try_mirror_virtual_monitors(dc, int(cfg_serial), monitors, logical_monitors)

        return False

    def run(self) -> int:
        self.loop.run()
        return 0


UNIT_NAME = "devkit-steam-headless-display.service"


def change_installation(install: bool, mirror_rdp: bool) -> None:
    if os.geteuid() == 0:
        raise SystemExit("Run this command as the GNOME desktop user")
    home = Path.home()
    program = home / ".local/libexec/devkit-steam-headless-display.py"
    unit = home / ".config/systemd/user" / UNIT_NAME
    systemctl = ["systemctl", "--user"]

    if not install:
        if unit.is_file():
            subprocess.run([*systemctl, "disable", "--now", UNIT_NAME], check=True, timeout=20)
            unit.unlink()
        program.unlink(missing_ok=True)
        subprocess.run([*systemctl, "daemon-reload"], check=True, timeout=15)
        return

    mirror_flag = " --mirror-rdp" if mirror_rdp else ""
    unit_text = f"""[Unit]
Description=DevKit virtual display for Steam Link
PartOf=graphical-session.target
After=pipewire.service wireplumber.service
ConditionEnvironment=WAYLAND_DISPLAY

[Service]
ExecStart=/usr/bin/python3 %h/.local/libexec/devkit-steam-headless-display.py{mirror_flag}
Restart=on-failure
RestartSec=2

[Install]
WantedBy=graphical-session.target
"""
    for path, source in ((program, Path(__file__)), (unit, None)):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as work:
            staged = Path(work) / path.name
            if source is None:
                staged.write_text(unit_text, encoding="utf-8")
            else:
                shutil.copyfile(source, staged)
            staged.chmod(0o644)
            staged.replace(path)
    subprocess.run([*systemctl, "daemon-reload"], check=True, timeout=15)
    subprocess.run([*systemctl, "enable", UNIT_NAME], check=True, timeout=15)
    active = subprocess.run([*systemctl, "is-active", "--quiet", "graphical-session.target"], timeout=10)
    if active.returncode == 0:
        subprocess.run([*systemctl, "restart", UNIT_NAME], check=True, timeout=20)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--install", action="store_true", help="Enable the opt-in user service")
    actions.add_argument("--uninstall", action="store_true", help="Remove the opt-in user service")
    parser.add_argument("--mirror-rdp", action="store_true", help="Mirror a second virtual output for RDP")
    args = parser.parse_args()

    if args.uninstall:
        change_installation(False, False)
        return 0

    global dbus, GLib, Gst, GLibUnix
    import dbus
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gst

    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
    except (ImportError, ValueError):
        GLibUnix = None

    if args.install:
        change_installation(True, args.mirror_rdp)
        return 0
    if not os.environ.get("WAYLAND_DISPLAY"):
        return 0
    return HeadlessDisplayKeeper(args.mirror_rdp).run()


if __name__ == "__main__":
    raise SystemExit(main())

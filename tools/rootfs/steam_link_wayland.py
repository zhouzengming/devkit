#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Install an optional Steam Link launcher for the FV04 GNOME Wayland desktop."""

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile


EXTENSION = "steam-link-scanout@devkit"
BUS_NAME = "org.devkit.SteamLink"
EXT_BUS = "org.gnome.Shell.Extensions"
EXT_PATH = "/org/gnome/Shell/Extensions"
DESKTOP_FILE = "devkit-steam-remote-play.desktop"
NAME = "Steam (Remote Play)"
DEFAULT_SOURCE = Path(__file__).resolve().parents[2] / "rootfs/common/userspace-src/steam-link-pipewire-shm.c"

GNOME_EXTENSION = f'''// SPDX-License-Identifier: GPL-2.0-only
import Gio from 'gi://Gio';
import {{Extension}} from 'resource:///org/gnome/shell/extensions/extension.js';

export default class SteamLinkScanout extends Extension {{
    enable() {{
        this._inhibited = false;
        this._watch = Gio.bus_watch_name(Gio.BusType.SESSION, '{BUS_NAME}',
            Gio.BusNameWatcherFlags.NONE,
            () => {{
                if (!this._inhibited) {{
                    global.compositor.disable_unredirect();
                    this._inhibited = true;
                    console.log('DevKit Steam Link: direct scanout inhibited');
                }}
            }},
            () => this._release());
    }}

    _release() {{
        if (this._inhibited) {{
            global.compositor.enable_unredirect();
            this._inhibited = false;
            console.log('DevKit Steam Link: direct scanout restored');
        }}
    }}

    disable() {{
        Gio.bus_unwatch_name(this._watch);
        this._release();
    }}
}}
'''


def write_file(path: Path, contents: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        staged = Path(file.name)
        try:
            file.write(contents)
            file.close()
            staged.chmod(mode)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def update_extension_list(settings, enabled: bool) -> None:
    key = "enabled-extensions"
    values = settings.get_strv(key)
    changed = list(values)
    if enabled and EXTENSION not in changed:
        changed.append(EXTENSION)
    if not enabled and EXTENSION in changed:
        changed.remove(EXTENSION)
    if changed != values and not settings.set_strv(key, changed):
        raise RuntimeError("GNOME did not save the Steam Link extension setting")


def desktop_entry(launcher: Path, steam_root: Path) -> bytes:
    path = str(launcher).replace("\\", "\\\\\\\\").replace('"', '\\\\"')
    icon = steam_root / "public/steam_tray_mono.png"
    return (
        f"[Desktop Entry]\nName={NAME}\nName[zh_CN]=Steam（串流）\n"
        f'Type=Application\nExec=/usr/bin/python3 "{path}" --run\n'
        f"Icon={icon if icon.is_file() else 'steam'}\nTerminal=false\nCategories=Game;\n"
        "Keywords=Steam Link;Remote Play;PipeWire;\n"
    ).encode()


def install(args, profile: Path, extension: Path, desktop: Path, entry: bytes, settings) -> None:
    if settings.get_boolean("disable-user-extensions"):
        raise RuntimeError("Enable GNOME user extensions before installing the Steam Link launcher")
    profile.mkdir(parents=True, exist_ok=True)
    if args.include_root:
        flags = ["-isystem", str(args.include_root / "usr/include/pipewire-0.3"),
                 "-isystem", str(args.include_root / "usr/include/spa-0.2")]
    else:
        flags = shlex.split(subprocess.check_output(
            ["pkg-config", "--cflags", "libpipewire-0.3"], text=True, timeout=5))
    with tempfile.TemporaryDirectory(dir=profile) as work:
        library = Path(work) / "capture-shm.so"
        subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared", *flags,
                        "-o", str(library), str(args.source), "-ldl"], check=True, timeout=30)
        if shutil.which("desktop-file-validate"):
            app = Path(work) / DESKTOP_FILE
            app.write_bytes(entry)
            subprocess.run(["desktop-file-validate", str(app)], check=True, timeout=5)
        write_file(profile / library.name, library.read_bytes())
    write_file(profile / "launcher.py", Path(__file__).read_bytes(), 0o755)
    data = {"uuid": EXTENSION, "name": "DevKit Steam Link scanout", "shell-version": ["50"],
            "description": "Keeps fullscreen capture composited while the Steam Link launcher is running."}
    write_file(extension / "metadata.json", (json.dumps(data, indent=2) + "\n").encode())
    write_file(extension / "extension.js", GNOME_EXTENSION.encode())
    update_extension_list(settings, True)
    backup = profile / "previous.desktop"
    if desktop.is_file() and desktop.read_bytes() != entry and not backup.exists():
        write_file(backup, desktop.read_bytes())
    write_file(desktop, entry)


def uninstall(profile: Path, extension: Path, desktop: Path, entry: bytes, settings) -> None:
    update_extension_list(settings, False)
    backup = profile / "previous.desktop"
    if desktop.is_file() and desktop.read_bytes() == entry:
        if backup.is_file():
            write_file(desktop, backup.read_bytes())
            backup.unlink()
        else:
            desktop.unlink()
    for path in (extension / "extension.js", extension / "metadata.json",
                 profile / "launcher.py", profile / "capture-shm.so"):
        path.unlink(missing_ok=True)


def launch(profile: Path, steam_root: Path, gio, glib) -> int:
    if not os.environ.get("WAYLAND_DISPLAY"):
        raise RuntimeError("Start Steam (Remote Play) from the GNOME Wayland desktop")
    pgrep = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "steam"],
                           stdout=subprocess.DEVNULL, timeout=5, check=False)
    if pgrep.returncode == 0:
        raise RuntimeError("Exit the running Steam client before starting Steam (Remote Play)")
    if pgrep.returncode != 1:
        raise RuntimeError("Could not check whether Steam is already running")
    bridge = steam_root / "steamrt64/steam"
    if b"--devkit-steam-link-shm" not in bridge.read_bytes():
        raise RuntimeError("Refresh the DevKit Steam launchers before starting Steam (Remote Play)")
    bus = gio.bus_get_sync(gio.BusType.SESSION, None)
    result = bus.call_sync(EXT_BUS, EXT_PATH, EXT_BUS, "GetExtensionInfo", glib.Variant("(s)", (EXTENSION,)),
                           None, gio.DBusCallFlags.NONE, 3000, None).unpack()[0]
    if result.get("state") != 1:
        raise RuntimeError("Log out and back in to activate the DevKit Steam Link GNOME extension")
    dbus = "org.freedesktop.DBus"
    reply = bus.call_sync(dbus, "/org/freedesktop/DBus", dbus, "RequestName",
                          glib.Variant("(su)", (BUS_NAME, 4)), None,
                          gio.DBusCallFlags.NONE, 3000, None)
    if reply.unpack() != (1,):
        raise RuntimeError("Steam (Remote Play) is already starting")
    return subprocess.call([str(steam_root / "steam.sh"), "--devkit-steam-link-shm",
                            str(profile / "capture-shm.so"), "-pipewire"])


def is_supported_qcom_wayland_target() -> bool:
    compat_path = Path("/proc/device-tree/compatible")
    if compat_path.is_file():
        compat_raw = compat_path.read_bytes().lower()
        if any(
            tok in compat_raw
            for tok in (
                b"qcom,sm8550",
                b"qcom,qcs8550",
                b"qcom,qcm8550",
                b"qcom,sc7280",
                b"qcom,qcm6490",
                b"qcom,qcs6490",
            )
        ):
            return True
    return Path("/sys/bus/platform/drivers/msm_dpu").is_dir()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--install", action="store_true")
    actions.add_argument("--uninstall", action="store_true")
    actions.add_argument("--run", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--include-root", type=Path, help="Use unpacked PipeWire development packages")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("Run this as the GNOME desktop user")
    if not is_supported_qcom_wayland_target():
        parser.error("This compatibility launcher requires a Qualcomm msm_dpu Wayland platform")

    from gi.repository import Gio, GLib

    data = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    profile = data / "devkit-steam-link"
    extension = data / "gnome-shell/extensions" / EXTENSION
    desktop = data / "applications" / DESKTOP_FILE
    steam_root = Path.home() / ".local/share/Steam"
    entry = desktop_entry(profile / "launcher.py", steam_root)
    if args.run:
        try:
            return launch(profile, steam_root, Gio, GLib)
        except (OSError, RuntimeError, subprocess.SubprocessError, GLib.Error) as error:
            print(error, flush=True)
            if shutil.which("notify-send"):
                subprocess.run(["notify-send", NAME, str(error)], timeout=5, check=False)
            return 1
    settings = Gio.Settings.new("org.gnome.shell")
    if args.install:
        bridge = steam_root / "steamrt64/steam"
        if not bridge.is_file() or b"--devkit-steam-link-shm" not in bridge.read_bytes():
            parser.error("Refresh the DevKit Steam launchers before installing Steam (Remote Play)")
        install(args, profile, extension, desktop, entry, settings)
    else:
        uninstall(profile, extension, desktop, entry, settings)
    Gio.Settings.sync()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Install (or uninstall) mainline 7.3.1 modules, staged firmwares, shared
# overlay-base policies, and dual-kernel-safe systemd helpers onto a factory Ubuntu rootfs.
#
# All installed scripts/units check `uname -r` (or ConditionKernelVersion) and
# no-op on the factory kernel, so rebooting back into factory boot_a is unaffected.
#
# Usage:
#   sh tools/rootfs/install_mainline_support.sh [--board fv04] [--check | --install | --uninstall]
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
DEVKIT_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/../.." 2>/dev/null && pwd || true)"
BOARD="${BOARD:-fv04}"
MODE="--check"

while [ $# -gt 0 ]; do
    case "$1" in
        --board)
            BOARD="${2:-}"
            shift 2
            ;;
        --check|--install|--uninstall)
            MODE="$1"
            shift
            ;;
        -h|--help)
            sed -n '2,10p' "$0"
            exit 0
            ;;
        *)
            echo "Usage: sh tools/rootfs/install_mainline_support.sh [--board fv04] [--check | --install | --uninstall]" >&2
            exit 2
            ;;
    esac
done

if [ "$BOARD" != "fv04" ]; then
    echo "ERROR: factory dual-kernel staging installer currently supports --board fv04 (for FV01 use provision_ubuntu2604_chroot.sh --board fv01)." >&2
    exit 2
fi

STAGE_BASE="${STAGE_BASE:-/var/tmp/devkit-work/${BOARD}-staging}"
if [ -d "$STAGE_BASE/board-package" ]; then
    BP="${BP:-$STAGE_BASE/board-package}"
elif [ -n "$DEVKIT_ROOT" ] && [ -d "$DEVKIT_ROOT/rootfs/board-packages/$BOARD" ]; then
    BP="${BP:-$DEVKIT_ROOT/rootfs/board-packages/$BOARD}"
else
    BP="${BP:-$STAGE_BASE/board-package}"
fi
if [ -d "$STAGE_BASE/overlay-base" ]; then
    OVERLAY="${OVERLAY:-$STAGE_BASE/overlay-base}"
elif [ -n "$DEVKIT_ROOT" ] && [ -d "$DEVKIT_ROOT/rootfs/common/overlay-base" ]; then
    OVERLAY="${OVERLAY:-$DEVKIT_ROOT/rootfs/common/overlay-base}"
else
    OVERLAY="${OVERLAY:-$STAGE_BASE/overlay-base}"
fi
if [ -d "$STAGE_BASE/firmware" ]; then
    FW_STAGE="${FW_STAGE:-$STAGE_BASE/firmware}"
elif [ -n "$DEVKIT_ROOT" ] && [ -d "$DEVKIT_ROOT/firmware/staging/$BOARD" ]; then
    FW_STAGE="${FW_STAGE:-$DEVKIT_ROOT/firmware/staging/$BOARD}"
else
    FW_STAGE="${FW_STAGE:-$STAGE_BASE/firmware}"
fi

FACTORY_ONLY_SERVICES="usb.service usbd.service ethd.service init_post_boot.service init_display.service init_audio.service bt_dlkm.service wlan_daemon.service start_cnss_daemon.service start_cnss_daemon_w.service qrtr_ns.service pdmapper.service qseecomd_init.service qseecomd.service smcinvoke.service binderfs.service servicemanager.service qmmf-server.service cdsp.service eva.service data-init.service msmirqbalance.service qcedev.service qrb_ros_startup.service qrng.service rmt_storage.service sscrpcd.service subsystem-ramdump.service tz_log.service"

case "$MODE" in
    --check)
        echo "=== FV04 Mainline Staging Check ($STAGE_BASE) ==="
        ls -ld "$STAGE_BASE/rootfs/lib/modules/"* 2>/dev/null || echo "  (modules not staged)"
        ls -ld "$FW_STAGE/"* 2>/dev/null || echo "  (firmware not staged: $FW_STAGE)"
        ls -ld "$BP/"* 2>/dev/null || echo "  (board-package not staged: $BP)"
        ls -ld "$OVERLAY/"* 2>/dev/null || echo "  (overlay-base not staged: $OVERLAY)"
        ;;
    --install)
        if [ "$(id -u)" -ne 0 ]; then
            echo "ERROR: --install requires root (sudo)." >&2
            exit 1
        fi
        if [ ! -d "$OVERLAY" ]; then
            echo "ERROR: shared overlay-base directory not found at $OVERLAY" >&2
            exit 1
        fi
        echo "Installing mainline modules into /lib/modules/ ..."
        cp -a "$STAGE_BASE/rootfs/lib/modules/"* /lib/modules/
        for kdir in "$STAGE_BASE/rootfs/lib/modules/"*; do
            krel="$(basename "$kdir")"
            depmod -a "$krel"
        done

        echo "Installing non-conflicting mainline firmwares into /lib/firmware/ ..."
        mkdir -p /lib/firmware/qcom/qcs8550 /lib/firmware/qcom/sm8550 /lib/firmware/qcom/vpu \
                 /lib/firmware/ath12k/WCN7850/hw2.0
        for f in "$FW_STAGE/qcom/"*; do
            [ -f "$f" ] || continue
            [ -e "/lib/firmware/qcom/$(basename "$f")" ] || cp -a "$f" /lib/firmware/qcom/
        done
        cp -af "$FW_STAGE/qcom/qcs8550/"* /lib/firmware/qcom/qcs8550/
        cp -af "$FW_STAGE/qcom/sm8550/"* /lib/firmware/qcom/sm8550/
        cp -af "$FW_STAGE/qcom/vpu/"* /lib/firmware/qcom/vpu/
        cp -af "$FW_STAGE/ath12k/WCN7850/hw2.0/"* /lib/firmware/ath12k/WCN7850/hw2.0/
        if [ ! -L /lib/firmware/qca ]; then
            mkdir -p /lib/firmware/qca
            cp -an "$FW_STAGE/qca/"* /lib/firmware/qca/
        fi
        [ -f /lib/firmware/renesas_usb_fw.mem ] || cp -a "$FW_STAGE/renesas_usb_fw.mem" /lib/firmware/

        echo "Installing shared overlay-base & dual-kernel-safe FV04 board-package units ..."
        # Remove pre-unification duplicate names if upgrading an earlier staging install
        systemctl disable fv04-display-ondemand.service fv04-usb-gadget-setup.service fv04-usb-gadget-watch.service fv04-firstboot-grd.service 2>/dev/null || true
        rm -f /etc/systemd/system/fv04-display-ondemand.service \
              /etc/systemd/system/fv04-firstboot-grd.service \
              /etc/systemd/system/fv04-usb-gadget-setup.service \
              /etc/systemd/system/fv04-usb-gadget-watch.service \
              /usr/local/sbin/fv04-display-ondemand.sh \
              /usr/local/sbin/fv04-grd-setup.sh \
              /usr/local/sbin/fv04-usb-gadget-setup.sh \
              /usr/local/sbin/fv04-usb-gadget-watch.sh \
              /etc/udev/rules.d/90-fv04-display-ondemand.rules \
              /etc/udev/rules.d/99-z-fv04-udc-nowants.rules \
              /etc/modprobe.d/fv04-tc956x.conf \
              /etc/environment.d/60-fv04-gpu.conf \
              /etc/profile.d/fv04-gpu-opencl.sh \
              /etc/sysctl.d/60-fv04-console-loglevel.conf \
              /etc/sysctl.d/90-fv04.conf \
              /etc/tmpfiles.d/90-fv04-mm-tune.conf \
              /etc/NetworkManager/conf.d/90-fv04-unmanaged.conf \
              /etc/systemd/system/getty@tty1.service.d/10-fv04-getty-tty1-hotplug.conf \
              /etc/systemd/system/serial-getty@ttyGS0.service.d/10-fv04-ttygs0-guard.conf

        install -m 0755 "$OVERLAY/scripts/qcom-fv-display-ondemand.sh" /usr/local/sbin/qcom-fv-display-ondemand.sh
        install -m 0755 "$OVERLAY/scripts/qcom-fv-grd-setup.sh" /usr/local/sbin/qcom-fv-grd-setup.sh
        install -m 0755 "$OVERLAY/scripts/qcom-fv-chrome-flags-sync" /usr/local/sbin/qcom-fv-chrome-flags-sync
        install -m 0755 "$OVERLAY/scripts/qcom-fv-osk-ext-sync" /usr/local/sbin/qcom-fv-osk-ext-sync
        mkdir -p /usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit
        install -m 0644 "$OVERLAY/gnome-shell/extensions/qcom-fv-touch-osk@devkit/metadata.json" \
            /usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit/metadata.json
        install -m 0644 "$OVERLAY/gnome-shell/extensions/qcom-fv-touch-osk@devkit/extension.js" \
            /usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit/extension.js
        install -m 0644 "$OVERLAY/gnome-shell/extensions/qcom-fv-touch-osk@devkit/stylesheet.css" \
            /usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit/stylesheet.css
        mkdir -p /usr/share/qcom-fv-chrome-extensions/qcom-fv-fullscreen-fix
        install -m 0644 "$OVERLAY/chrome/extensions/qcom-fv-fullscreen-fix/manifest.json" \
            /usr/share/qcom-fv-chrome-extensions/qcom-fv-fullscreen-fix/manifest.json
        install -m 0644 "$OVERLAY/chrome/extensions/qcom-fv-fullscreen-fix/fullscreen-fix.css" \
            /usr/share/qcom-fv-chrome-extensions/qcom-fv-fullscreen-fix/fullscreen-fix.css
        mkdir -p /usr/local/bin /usr/local/sbin /etc/xdg/autostart
        install -m 0755 "$OVERLAY/scripts/qcom-fv-factory-id.py" /usr/local/sbin/qcom-fv-factory-id
        ln -snf ../sbin/qcom-fv-factory-id /usr/local/bin/qcom-fv-factory-id
        install -m 0755 "$OVERLAY/scripts/qcom-fv-dsa-policy-route.py" /usr/local/sbin/qcom-fv-dsa-policy-route
        install -m 0755 "$OVERLAY/scripts/qcom-fv-colord-srgb-sync" /usr/local/bin/qcom-fv-colord-srgb-sync
        install -m 0644 "$OVERLAY/autostart/qcom-fv-colord-srgb.desktop" /etc/xdg/autostart/qcom-fv-colord-srgb.desktop
        install -m 0755 "$OVERLAY/scripts/reboot_to_bootloader_clean" /usr/local/sbin/reboot_to_bootloader_clean
        install -m 0755 "$BP/scripts/fv04-usb-gadget-setup.sh" /usr/local/sbin/qcom-fv-usb-gadget-setup.sh
        install -m 0755 "$BP/scripts/fv04-usb-gadget-watch.sh" /usr/local/sbin/qcom-fv-usb-gadget-watch.sh
        install -m 0755 "$OVERLAY/scripts/qcom-fv-bt-ready.sh" /usr/local/sbin/qcom-fv-bt-ready.sh
        ln -snf qcom-fv-bt-ready.sh /usr/local/sbin/fv04-bt-ready.sh
        install -m 0755 "$OVERLAY/scripts/fv-ap" /usr/local/bin/fv-ap
        [ -f /etc/fv-ap.conf ] || install -m 0600 "$OVERLAY/config/fv-ap.conf" /etc/fv-ap.conf
        install -m 0755 "$BP/scripts/fv04-network-loader.sh" /usr/local/sbin/fv04-network-loader.sh
        install -m 0755 "$BP/scripts/fv04-boot-diag-capture.sh" /usr/local/sbin/fv04-boot-diag-capture.sh
        gcc -O2 -Wall -Wextra -Werror -o /usr/local/sbin/fan-control -x c - -x none -lm < "$OVERLAY/src/fan-control.c"
        chmod 0755 /usr/local/sbin/fan-control
        if [ -f "$OVERLAY/src/qcom-fv-powerkey.c" ] && command -v gcc >/dev/null 2>&1; then
            gcc -O2 -Wall -Wextra -Werror -o /usr/local/sbin/qcom-fv-powerkey -x c - < "$OVERLAY/src/qcom-fv-powerkey.c"
            chmod 0755 /usr/local/sbin/qcom-fv-powerkey
        fi
        if [ -f "$OVERLAY/src/qcom-fv-hdmi-in-bridge.c" ] && command -v gcc >/dev/null 2>&1; then
            gcc -O2 -Wall -Wextra -Werror -pthread -o /usr/local/sbin/qcom-fv-hdmi-in-bridge -x c - < "$OVERLAY/src/qcom-fv-hdmi-in-bridge.c"
            chmod 0755 /usr/local/sbin/qcom-fv-hdmi-in-bridge
        fi
        ln -snf fan-control /usr/local/sbin/fv04-fan-key-toggle-dual.py
        [ -f /etc/fan-control.conf ] || install -m 0644 "$BP/fan/fan-control.conf" /etc/fan-control.conf
        install -m 0755 "$BP/scripts/fv04-part-mount.sh" /usr/local/sbin/fv04-part-mount.sh
        install -m 0755 "$BP/scripts/fv04-wifi-regdom" /usr/local/sbin/fv04-wifi-regdom
        [ -f /etc/default/fv04-wifi-regdom ] || install -m 0644 "$BP/default/fv04-wifi-regdom" /etc/default/fv04-wifi-regdom

        rm -f /etc/modules-load.d/fv04-mainline.conf
        install -m 0644 "$OVERLAY/modprobe.d/qcom-fv-tc956x.conf" /etc/modprobe.d/qcom-fv-tc956x.conf
        install -m 0644 "$BP/modprobe.d/fv04-msm.conf" /etc/modprobe.d/fv04-msm.conf
        install -m 0644 "$BP/udev/60-fastrpc.rules" /etc/udev/rules.d/60-fastrpc.rules
        install -m 0644 "$OVERLAY/udev/61-qcom-vpu-dec.rules" /etc/udev/rules.d/61-qcom-vpu-dec.rules
        install -m 0644 "$OVERLAY/udev/62-qcom-fv-rfkill.rules" /etc/udev/rules.d/62-qcom-fv-rfkill.rules
        install -m 0644 "$OVERLAY/udev/70-qcom-fv-factory-mac.rules" /etc/udev/rules.d/70-qcom-fv-factory-mac.rules
        install -m 0644 "$BP/udev/71-fv04-wlan-powersave.rules" /etc/udev/rules.d/71-fv04-wlan-powersave.rules
        install -m 0644 "$OVERLAY/udev/72-qcom-fv-seat-headless.rules" /etc/udev/rules.d/72-qcom-fv-seat-headless.rules
        install -m 0644 "$OVERLAY/udev/90-qcom-fv-display-ondemand.rules" /etc/udev/rules.d/90-qcom-fv-display-ondemand.rules
        install -m 0644 "$BP/udev/90-fv04-ufs-boot-luns.rules" /etc/udev/rules.d/90-fv04-ufs-boot-luns.rules
        install -m 0644 "$OVERLAY/udev/99-z-qcom-fv-udc-nowants.rules" /etc/udev/rules.d/99-z-qcom-fv-udc-nowants.rules

        mkdir -p /etc/environment.d /etc/profile.d /etc/sysctl.d /etc/tmpfiles.d /usr/share/drirc.d /etc/systemd/sleep.conf.d /etc/polkit-1/rules.d /etc/apt/apt.conf.d
        if [ -f "$OVERLAY/apparmor/local-lsusb" ]; then
            mkdir -p /etc/apparmor.d/local
            install -m 0644 "$OVERLAY/apparmor/local-lsusb" /etc/apparmor.d/local/lsusb
            if [ -f /etc/apparmor.d/lsusb ] && command -v apparmor_parser >/dev/null 2>&1; then
                apparmor_parser -r /etc/apparmor.d/lsusb >/dev/null 2>&1 || true
            fi
        fi
        install -m 0644 "$OVERLAY/polkit/40-qcom-fv-remote-desktop.rules" /etc/polkit-1/rules.d/40-qcom-fv-remote-desktop.rules
        install -m 0644 "$OVERLAY/apt/90qcom-fv-chrome-flags" /etc/apt/apt.conf.d/90qcom-fv-chrome-flags
        if [ -f "$BP/chrome/chrome-flags.conf" ]; then
            mkdir -p /etc/opt/chrome
            install -m 0644 "$BP/chrome/chrome-flags.conf" /etc/opt/chrome/chrome-flags.conf
        fi
        /usr/local/sbin/qcom-fv-chrome-flags-sync || true
        /usr/local/sbin/qcom-fv-osk-ext-sync || true
        install -m 0644 "$BP/systemd/sleep.conf.d/90-fv04-s2idle.conf" /etc/systemd/sleep.conf.d/90-fv04-s2idle.conf
        install -m 0644 "$OVERLAY/drirc.d/10-qcom-fv-adreno.conf" /usr/share/drirc.d/10-qcom-fv-adreno.conf
        install -m 0644 "$OVERLAY/environment.d/60-qcom-fv-gpu.conf" /etc/environment.d/60-qcom-fv-gpu.conf
        [ -f "$BP/environment.d/65-fv04-gpu-flicker.conf" ] && install -m 0644 "$BP/environment.d/65-fv04-gpu-flicker.conf" /etc/environment.d/65-fv04-gpu-flicker.conf
        install -m 0644 "$BP/environment.d/60-fv04-vaapi.conf" /etc/environment.d/60-fv04-vaapi.conf
        install -m 0644 "$OVERLAY/profile.d/qcom-fv-gpu-opencl.sh" /etc/profile.d/qcom-fv-gpu-opencl.sh
        [ -f "$BP/profile.d/fv04-gpu-flicker.sh" ] && install -m 0644 "$BP/profile.d/fv04-gpu-flicker.sh" /etc/profile.d/fv04-gpu-flicker.sh
        [ -f "$BP/profile.d/fv04-vaapi.sh" ] && install -m 0644 "$BP/profile.d/fv04-vaapi.sh" /etc/profile.d/fv04-vaapi.sh
        [ -f "$OVERLAY/profile.d/qcom-fv-qairt-dsp.sh" ] && install -m 0644 "$OVERLAY/profile.d/qcom-fv-qairt-dsp.sh" /etc/profile.d/qcom-fv-qairt-dsp.sh
        rm -f /etc/profile.d/fv04-qairt-dsp.sh
        install -m 0644 "$OVERLAY/sysctl.d/60-qcom-fv-console-loglevel.conf" /etc/sysctl.d/60-qcom-fv-console-loglevel.conf
        install -m 0644 "$OVERLAY/sysctl.d/90-qcom-fv.conf" /etc/sysctl.d/90-qcom-fv.conf
        install -m 0644 "$OVERLAY/tmpfiles.d/90-qcom-fv-mm-tune.conf" /etc/tmpfiles.d/90-qcom-fv-mm-tune.conf
        rm -f /etc/xdg/monitors.xml /var/lib/gdm3/.config/monitors.xml
        getent group fastrpc >/dev/null 2>&1 || groupadd -r fastrpc
        if id ubuntu >/dev/null 2>&1; then
            usermod -aG fastrpc,render,video ubuntu 2>/dev/null || usermod -aG fastrpc ubuntu || true
        fi
        [ -e /vendor/dsp ] || ln -s /dsp /vendor/dsp
        mkdir -p /etc/NetworkManager/conf.d /etc/NetworkManager/dispatcher.d
        if ! dpkg-divert --list /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf 2>/dev/null | grep -Fq /etc/NetworkManager/conf.d/00-default-wifi-powersave-on.conf; then
            dpkg-divert --package qcom-fv-rootfs --quiet --add --rename \
                --divert /etc/NetworkManager/conf.d/00-default-wifi-powersave-on.conf \
                /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
        fi
        rm -f /etc/NetworkManager/conf.d/zz-fv04-wifi-powersave.conf
        install -m 0644 "$BP/NetworkManager/conf.d/60-fv04-wifi-powersave.conf" /etc/NetworkManager/conf.d/60-fv04-wifi-powersave.conf
        install -o 0 -g 0 -m 0755 "$OVERLAY/NetworkManager/dispatcher.d/20-qcom-fv-dsa-policy-routing" \
            /etc/NetworkManager/dispatcher.d/20-qcom-fv-dsa-policy-routing
        # Remove static 90-qcom-fv-unmanaged.conf on dual-kernel rootfs so factory 5.15.* eth0 WAN
        # stays managed by NetworkManager; fv04-network-loader.sh stages it in /run on mainline (!5.15.*).
        rm -f /etc/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf

        for unit in qcom-fv-display-ondemand.service qcom-fv-firstboot-grd.service \
                    qcom-fv-hdmi-in-bridge.service \
                    qcom-fv-rdp-proxy.socket qcom-fv-rdp-proxy.service \
                    qcom-fv-usb-gadget-setup.service qcom-fv-usb-gadget-watch.service \
                    qcom-fv-user-reap@.service qcom-fv-powerkey.service \
                    fan-control.service fv-ap.service; do
            install -m 0644 "$OVERLAY/systemd/$unit" "/etc/systemd/system/$unit"
        done
        for unit in fv04-bt-ready.service fv04-network-loader.service fv04-wifi-regdom.service fv04-boot-diag-capture.service; do
            install -m 0644 "$BP/systemd/$unit" "/etc/systemd/system/$unit"
        done
        mkdir -p /etc/systemd/system-generators
        install -m 0755 "$OVERLAY/systemd/generators/qcom-fv-slot-mounts-generator" /etc/systemd/system-generators/qcom-fv-slot-mounts-generator
        install -m 0755 "$BP/systemd/generators/fv04-mainline-generator" /etc/systemd/system-generators/fv04-mainline-generator

        # Guard factory 5.15-only services so they do not conflict with mainline USB/DSA/QRTR/PD-mapper
        for svc in $FACTORY_ONLY_SERVICES; do
            mkdir -p "/etc/systemd/system/${svc}.d"
            install -m 0644 "$BP/systemd/dropins/10-fv04-factory-only.conf" \
                "/etc/systemd/system/${svc}.d/10-fv04-factory-only.conf"
        done

        mkdir -p /etc/systemd/system/adbd.service.d \
                 /etc/systemd/system/getty@tty1.service.d \
                 /etc/systemd/system/fv04-fan-key-toggle.service.d \
                 /etc/systemd/system/rc-local.service.d \
                 /etc/systemd/system/serial-getty@.service.d \
                 /etc/systemd/system/serial-getty@ttyGS0.service.d \
                 /etc/systemd/system/bt_firmware-mount.service.d \
                 /etc/systemd/system/dsp-mount.service.d \
                 /etc/systemd/system/firmware-mount.service.d \
                 /etc/systemd/system/gnome-remote-desktop.service.d \
                 /etc/systemd/system/user@.service.d
        install -m 0644 "$OVERLAY/systemd/user@.service.d/10-qcom-fv-reap-gdm.conf" \
            /etc/systemd/system/user@.service.d/10-qcom-fv-reap-gdm.conf
        install -m 0644 "$OVERLAY/systemd/gnome-remote-desktop-system.conf" \
            /etc/systemd/system/gnome-remote-desktop.service.d/10-qcom-fv-system.conf
        mkdir -p /etc/systemd/user/wireplumber.service.d \
                 /etc/wireplumber/wireplumber.conf.d \
                 /usr/share/wireplumber/scripts
        install -m 0644 "$OVERLAY/systemd/wireplumber.service.d/10-qcom-fv-gdm-video-only.conf" \
            /etc/systemd/user/wireplumber.service.d/10-qcom-fv-gdm-video-only.conf
        install -m 0644 "$OVERLAY/wireplumber/50-qcom-fv-alsa-popfree.conf" \
            /etc/wireplumber/wireplumber.conf.d/50-qcom-fv-alsa-popfree.conf
        install -m 0644 "$OVERLAY/wireplumber/scripts/qcom-fv-rdp-audio.lua" \
            /usr/share/wireplumber/scripts/qcom-fv-rdp-audio.lua
        if [ -d /usr/share/alsa/ucm2 ] && [ -d "$BP/ucm2/Qualcomm/sm8550/QCS8550-FV04" ]; then
            install -d /usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04 \
                       /usr/share/alsa/ucm2/conf.d/sm8550
            install -m 0644 "$BP/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
                /usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf
            install -m 0644 "$BP/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf" \
                /usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf
            ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
                /usr/share/alsa/ucm2/conf.d/sm8550/QCS8550-FV04.conf
            ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
                /usr/share/alsa/ucm2/conf.d/sm8550/sm8550.conf
            ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
                /usr/share/alsa/ucm2/conf.d/sm8550/faiot-FAIOTFV04A8550PF1QCS8550.conf
        fi
        if command -v dconf >/dev/null 2>&1 && [ -f "$OVERLAY/dconf/00-qcom-fv-gdm" ]; then
            mkdir -p /etc/dconf/profile /etc/dconf/db/gdm.d/locks
            install -m 0644 "$OVERLAY/dconf/profile-gdm" /etc/dconf/profile/gdm
            install -m 0644 "$OVERLAY/dconf/00-qcom-fv-gdm" /etc/dconf/db/gdm.d/00-qcom-fv-gdm
            if [ -f "$OVERLAY/dconf/locks/00-qcom-fv-gdm" ]; then
                install -m 0644 "$OVERLAY/dconf/locks/00-qcom-fv-gdm" /etc/dconf/db/gdm.d/locks/00-qcom-fv-gdm
            fi
            rm -f /var/lib/gdm3/seat0/config/dconf/user
            dconf update >/dev/null 2>&1 || true
        fi
        install -m 0644 "$BP/systemd/dropins/10-fv04-adbd-order.conf" \
            /etc/systemd/system/adbd.service.d/10-fv04-adbd-order.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-grd-enable.conf" \
            /etc/systemd/system/gnome-remote-desktop.service.d/10-fv04-grd-enable.conf
        if [ -f "$OVERLAY/src/qcom-fv-adbd-shell.c" ] && command -v gcc >/dev/null 2>&1; then
            mkdir -p /usr/local/lib
            if gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-adbd-shell.so -x c - -x none -ldl < "$OVERLAY/src/qcom-fv-adbd-shell.c"; then
                chmod 0644 /usr/local/lib/qcom-fv-adbd-shell.so
            fi
        fi
        if [ -f "$OVERLAY/src/qcom-fv-mutter-scale.c" ] && command -v gcc >/dev/null 2>&1; then
            mkdir -p /usr/local/lib /etc/systemd/user/org.gnome.Shell@.service.d
            if gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-mutter-scale.so -x c - -x none -ldl < "$OVERLAY/src/qcom-fv-mutter-scale.c"; then
                chmod 0644 /usr/local/lib/qcom-fv-mutter-scale.so
                install -m 0644 "$OVERLAY/systemd/org.gnome.Shell@.service.d/10-qcom-fv-mutter-scale.conf" \
                    /etc/systemd/user/org.gnome.Shell@.service.d/10-qcom-fv-mutter-scale.conf
            fi
        fi
        if [ -f "$OVERLAY/src/qcom-fv-grd-rdpgfx.c" ] && command -v gcc >/dev/null 2>&1; then
            mkdir -p /usr/local/lib
            if gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-grd-rdpgfx.so -x c - -x none -ldl -lpthread < "$OVERLAY/src/qcom-fv-grd-rdpgfx.c"; then
                chmod 0644 /usr/local/lib/qcom-fv-grd-rdpgfx.so
                for grd_dir in \
                    /etc/systemd/system/gnome-remote-desktop.service.d \
                    /etc/systemd/user/gnome-remote-desktop.service.d \
                    /etc/systemd/user/gnome-remote-desktop-handover.service.d \
                    /etc/systemd/user/gnome-remote-desktop-headless.service.d; do
                    mkdir -p "$grd_dir"
                    install -m 0644 "$OVERLAY/systemd/gnome-remote-desktop-rdpgfx.conf" \
                        "$grd_dir/10-qcom-fv-rdpgfx.conf"
                done
            fi
        fi
        install -m 0644 "$OVERLAY/systemd/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf" \
            /etc/systemd/system/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-fan-dual-kernel.conf" \
            /etc/systemd/system/fv04-fan-key-toggle.service.d/10-fv04-fan-dual-kernel.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-rc-local-led.conf" \
            /etc/systemd/system/rc-local.service.d/10-fv04-rc-local-led.conf
        install -m 0644 "$OVERLAY/systemd/serial-getty@.service.d/10-qcom-fv-serial-nonblock.conf" \
            /etc/systemd/system/serial-getty@.service.d/10-qcom-fv-serial-nonblock.conf
        install -m 0644 "$OVERLAY/systemd/serial-getty@ttyGS0.service.d/10-qcom-fv-ttygs0-guard.conf" \
            /etc/systemd/system/serial-getty@ttyGS0.service.d/10-qcom-fv-ttygs0-guard.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-bt-firmware-mount.conf" \
            /etc/systemd/system/bt_firmware-mount.service.d/10-fv04-bt-firmware-mount.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-dsp-mount.conf" \
            /etc/systemd/system/dsp-mount.service.d/10-fv04-dsp-mount.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-firmware-mount.conf" \
            /etc/systemd/system/firmware-mount.service.d/10-fv04-firmware-mount.conf

        systemctl daemon-reload
        systemctl disable nvmf-autoconnect.service 2>/dev/null || true
        systemctl disable --now cups-browsed.service cups.service cups.socket cups.path 2>/dev/null || true
        systemctl --global mask \
            gnome-initial-setup-first-login.service \
            gnome-initial-setup-upgrade-login.service \
            gnome-initial-setup-copy-worker.service 2>/dev/null || true
        sysctl --system >/dev/null 2>&1 || true
        systemd-tmpfiles --create /etc/tmpfiles.d/90-qcom-fv-mm-tune.conf >/dev/null 2>&1 || true
        systemctl disable gnome-remote-desktop.service fv-ap.service hostapd.service 2>/dev/null || true
        systemctl mask hostapd.service 2>/dev/null || true
        systemctl enable qcom-fv-usb-gadget-setup.service qcom-fv-usb-gadget-watch.service \
                         fan-control.service qcom-fv-powerkey.service fv04-bt-ready.service \
                         qcom-fv-display-ondemand.service qcom-fv-firstboot-grd.service \
                         qcom-fv-hdmi-in-bridge.service \
                         qcom-fv-rdp-proxy.socket fv04-network-loader.service \
                         fv04-wifi-regdom.service fv04-boot-diag-capture.service \
                         serial-getty@ttyGS0.service
        sync
        echo "FV04 mainline rootfs support installed cleanly (factory 5.15 boot unaffected)."
        ;;
    --uninstall)
        if [ "$(id -u)" -ne 0 ]; then
            echo "ERROR: --uninstall requires root (sudo)." >&2
            exit 1
        fi
        systemctl disable qcom-fv-usb-gadget-setup.service qcom-fv-usb-gadget-watch.service \
                          fv04-usb-gadget-setup.service fv04-usb-gadget-watch.service \
                          fan-control.service qcom-fv-powerkey.service \
                          qcom-fv-display-ondemand.service fv04-display-ondemand.service \
                          qcom-fv-firstboot-grd.service fv04-firstboot-grd.service \
                          qcom-fv-hdmi-in-bridge.service \
                          qcom-fv-rdp-proxy.socket qcom-fv-rdp-proxy.service \
                          fv04-network-loader.service fv04-wifi-regdom.service \
                          fv04-boot-diag-capture.service serial-getty@ttyGS0.service 2>/dev/null || true
        for svc in $FACTORY_ONLY_SERVICES; do
            rm -f "/etc/systemd/system/${svc}.d/10-fv04-factory-only.conf"
            rmdir "/etc/systemd/system/${svc}.d" 2>/dev/null || true
        done
        rm -f /etc/systemd/system/adbd.service.d/10-fv04-adbd-order.conf \
              /etc/systemd/system/gnome-remote-desktop.service.d/10-fv04-grd-enable.conf \
              /etc/systemd/system/gnome-remote-desktop.service.d/10-qcom-fv-system.conf \
              /etc/systemd/system/gnome-remote-desktop.service.d/10-qcom-fv-rdpgfx.conf \
              /etc/systemd/user/gnome-remote-desktop.service.d/10-qcom-fv-rdpgfx.conf \
              /etc/systemd/user/gnome-remote-desktop-handover.service.d/10-qcom-fv-rdpgfx.conf \
              /etc/systemd/user/gnome-remote-desktop-headless.service.d/10-qcom-fv-rdpgfx.conf \
              /etc/systemd/user/org.gnome.Shell@.service.d/10-qcom-fv-mutter-scale.conf \
              /etc/systemd/user/wireplumber.service.d/10-qcom-fv-gdm-video-only.conf \
              /etc/wireplumber/wireplumber.conf.d/50-qcom-fv-alsa-popfree.conf \
              /usr/share/wireplumber/scripts/qcom-fv-rdp-audio.lua \
              /usr/share/alsa/ucm2/conf.d/sm8550/QCS8550-FV04.conf \
              /usr/share/alsa/ucm2/conf.d/sm8550/sm8550.conf \
              /usr/share/alsa/ucm2/conf.d/sm8550/faiot-FAIOTFV04A8550PF1QCS8550.conf \
              /usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf \
              /usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf \
              /etc/dconf/profile/gdm \
              /etc/dconf/db/gdm.d/locks/00-qcom-fv-gdm \
              /etc/dconf/db/gdm.d/00-qcom-fv-gdm \
              /etc/systemd/system/user@.service.d/10-qcom-fv-reap-gdm.conf \
              /etc/systemd/system/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf \
              /etc/systemd/system/getty@tty1.service.d/10-fv04-getty-tty1-hotplug.conf \
              /etc/systemd/system/fv04-fan-key-toggle.service.d/10-fv04-fan-dual-kernel.conf \
              /etc/systemd/system/rc-local.service.d/10-fv04-rc-local-led.conf \
              /etc/systemd/system/serial-getty@.service.d/10-qcom-fv-serial-nonblock.conf \
              /etc/systemd/system/serial-getty@ttyGS0.service.d/10-qcom-fv-ttygs0-guard.conf \
              /etc/systemd/system/serial-getty@ttyGS0.service.d/10-fv04-ttygs0-guard.conf \
              /etc/systemd/system/bt_firmware-mount.service.d/10-fv04-bt-firmware-mount.conf \
              /etc/systemd/system/dsp-mount.service.d/10-fv04-dsp-mount.conf \
              /etc/systemd/system/firmware-mount.service.d/10-fv04-firmware-mount.conf \
              /usr/local/lib/qcom-fv-grd-rdpgfx.so \
              /usr/local/lib/qcom-fv-mutter-scale.so
        rmdir /etc/systemd/system/adbd.service.d \
              /etc/systemd/system/gnome-remote-desktop.service.d \
              /etc/systemd/user/gnome-remote-desktop.service.d \
              /etc/systemd/user/gnome-remote-desktop-handover.service.d \
              /etc/systemd/user/gnome-remote-desktop-headless.service.d \
              /etc/systemd/user/org.gnome.Shell@.service.d \
              /etc/systemd/user/wireplumber.service.d \
              /etc/wireplumber/wireplumber.conf.d \
              /etc/wireplumber \
              /etc/dconf/db/gdm.d/locks \
              /etc/dconf/db/gdm.d \
              /etc/systemd/system/user@.service.d \
              /etc/systemd/system/getty@tty1.service.d \
              /etc/systemd/system/fv04-fan-key-toggle.service.d \
              /etc/systemd/system/rc-local.service.d \
              /etc/systemd/system/serial-getty@.service.d \
              /etc/systemd/system/serial-getty@ttyGS0.service.d \
              /etc/systemd/system/bt_firmware-mount.service.d \
              /etc/systemd/system/dsp-mount.service.d \
              /etc/systemd/system/firmware-mount.service.d 2>/dev/null || true
        systemctl --global unmask \
            gnome-initial-setup-first-login.service \
            gnome-initial-setup-upgrade-login.service \
            gnome-initial-setup-copy-worker.service 2>/dev/null || true
        [ -x /usr/local/sbin/qcom-fv-chrome-flags-sync ] && /usr/local/sbin/qcom-fv-chrome-flags-sync --remove || true
        rm -rf /usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit \
               /usr/share/qcom-fv-chrome-extensions \
               /var/lib/fv-ap \
               /run/fv-ap
        [ -x /usr/local/sbin/qcom-fv-osk-ext-sync ] && /usr/local/sbin/qcom-fv-osk-ext-sync || true
        rm -f /etc/systemd/system/fv04-*.service \
              /etc/systemd/system/fv-ap.service \
              /etc/systemd/system/qcom-fv-*.service \
              /etc/systemd/system/qcom-fv-*.socket \
              /etc/systemd/system/fan-control.service \
              /etc/systemd/system-generators/qcom-fv-slot-mounts-generator \
              /etc/systemd/system-generators/fv04-mainline-generator \
              /usr/local/sbin/fv04-*.sh \
              /usr/local/sbin/qcom-fv-*.sh \
              /usr/local/sbin/qcom-fv-chrome-flags-sync \
              /usr/local/sbin/qcom-fv-osk-ext-sync \
              /usr/local/bin/qcom-fv-factory-id \
              /usr/local/bin/fv-ap \
              /usr/local/sbin/qcom-fv-factory-id \
              /usr/local/sbin/qcom-fv-dsa-policy-route \
              /etc/NetworkManager/dispatcher.d/20-qcom-fv-dsa-policy-routing \
              /usr/local/bin/qcom-fv-colord-srgb-sync \
              /etc/xdg/autostart/qcom-fv-colord-srgb.desktop \
              /usr/local/sbin/qcom-fv-hdmi-in-bridge \
              /usr/local/sbin/qcom-fv-powerkey \
              /usr/local/sbin/fv04-wifi-regdom \
              /usr/local/sbin/fan-control \
              /usr/local/sbin/fv04-fan-key-toggle-dual.py \
              /usr/local/sbin/reboot_to_bootloader_clean \
              /etc/apt/apt.conf.d/90qcom-fv-chrome-flags \
              /etc/apparmor.d/local/lsusb \
              /etc/polkit-1/rules.d/40-qcom-fv-remote-desktop.rules \
              /etc/default/fv04-wifi-regdom \
              /etc/modules-load.d/fv04-mainline.conf \
              /etc/modprobe.d/qcom-fv-tc956x.conf \
              /etc/modprobe.d/fv04-tc956x.conf \
              /etc/modprobe.d/fv04-msm.conf \
              /etc/udev/rules.d/61-qcom-vpu-dec.rules \
              /etc/udev/rules.d/62-qcom-fv-rfkill.rules \
              /etc/udev/rules.d/70-qcom-fv-factory-mac.rules \
              /etc/udev/rules.d/71-fv04-wlan-powersave.rules \
              /etc/udev/rules.d/72-qcom-fv-seat-headless.rules \
              /etc/udev/rules.d/90-qcom-fv-display-ondemand.rules \
              /etc/udev/rules.d/90-fv04-display-ondemand.rules \
              /etc/udev/rules.d/99-z-qcom-fv-udc-nowants.rules \
              /usr/share/drirc.d/10-qcom-fv-adreno.conf \
              /etc/environment.d/60-qcom-fv-gpu.conf \
              /etc/environment.d/60-fv04-gpu.conf \
              /etc/environment.d/65-fv04-gpu-flicker.conf \
              /etc/environment.d/60-fv04-vaapi.conf \
              /etc/profile.d/qcom-fv-gpu-opencl.sh \
              /etc/profile.d/fv04-gpu-opencl.sh \
              /etc/profile.d/fv04-gpu-flicker.sh \
              /etc/sysctl.d/60-qcom-fv-console-loglevel.conf \
              /etc/sysctl.d/60-fv04-console-loglevel.conf \
              /etc/sysctl.d/90-qcom-fv.conf \
              /etc/tmpfiles.d/90-qcom-fv-mm-tune.conf \
              /etc/tmpfiles.d/90-fv04-mm-tune.conf \
              /etc/NetworkManager/conf.d/60-fv04-wifi-powersave.conf \
              /etc/NetworkManager/conf.d/zz-fv04-wifi-powersave.conf \
              /etc/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf \
              /etc/NetworkManager/conf.d/90-fv04-unmanaged.conf
        if dpkg-divert --list /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf 2>/dev/null | grep -Fq /etc/NetworkManager/conf.d/00-default-wifi-powersave-on.conf; then
            dpkg-divert --package qcom-fv-rootfs --quiet --remove --rename \
                /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf >/dev/null 2>&1 || true
        fi
        if [ -f /etc/apparmor.d/lsusb ] && command -v apparmor_parser >/dev/null 2>&1; then
            apparmor_parser -r /etc/apparmor.d/lsusb >/dev/null 2>&1 || true
        fi
        systemctl daemon-reload
        sync
        echo "FV04 mainline board-package units removed."
        ;;
    *)
        echo "Usage: $0 [--check | --install | --uninstall]" >&2
        exit 2
        ;;
esac

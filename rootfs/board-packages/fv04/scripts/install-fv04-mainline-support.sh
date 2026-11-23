#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Install (or uninstall) FV04 mainline 7.3.1 modules, staged firmwares, and
# dual-kernel-safe systemd helpers onto FV04's Ubuntu rootfs (/dev/sda4).
#
# All installed scripts/units check `uname -r` (or ConditionKernelVersion) and
# no-op on factory 5.15.x, so rebooting back into factory boot_a is 100% unaffected.
set -eu

STAGE_BASE="${STAGE_BASE:-/var/tmp/devkit-work/fv04-staging}"
MODE="${1:---check}"

FACTORY_ONLY_SERVICES="usb.service usbd.service ethd.service init_post_boot.service init_display.service init_audio.service bt_dlkm.service wlan_daemon.service start_cnss_daemon.service start_cnss_daemon_w.service qrtr_ns.service pdmapper.service qseecomd_init.service qseecomd.service smcinvoke.service binderfs.service servicemanager.service qmmf-server.service cdsp.service eva.service data-init.service msmirqbalance.service qcedev.service qrb_ros_startup.service qrng.service rmt_storage.service sscrpcd.service subsystem-ramdump.service tz_log.service"

case "$MODE" in
    --check)
        echo "=== FV04 Mainline Staging Check ($STAGE_BASE) ==="
        ls -ld "$STAGE_BASE/rootfs/lib/modules/"* 2>/dev/null || echo "  (modules not staged)"
        ls -ld "$STAGE_BASE/firmware/"* 2>/dev/null || echo "  (firmware not staged)"
        ls -ld "$STAGE_BASE/board-package/"* 2>/dev/null || echo "  (board-package not staged)"
        ;;
    --install)
        if [ "$(id -u)" -ne 0 ]; then
            echo "ERROR: --install requires root (sudo)." >&2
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
        for f in "$STAGE_BASE/firmware/qcom/"*; do
            [ -f "$f" ] || continue
            [ -e "/lib/firmware/qcom/$(basename "$f")" ] || cp -a "$f" /lib/firmware/qcom/
        done
        cp -af "$STAGE_BASE/firmware/qcom/qcs8550/"* /lib/firmware/qcom/qcs8550/
        cp -af "$STAGE_BASE/firmware/qcom/sm8550/"* /lib/firmware/qcom/sm8550/
        cp -af "$STAGE_BASE/firmware/qcom/vpu/"* /lib/firmware/qcom/vpu/
        cp -af "$STAGE_BASE/firmware/ath12k/WCN7850/hw2.0/"* /lib/firmware/ath12k/WCN7850/hw2.0/
        if [ ! -L /lib/firmware/qca ]; then
            mkdir -p /lib/firmware/qca
            cp -an "$STAGE_BASE/firmware/qca/"* /lib/firmware/qca/
        fi
        [ -f /lib/firmware/renesas_usb_fw.mem ] || cp -a "$STAGE_BASE/firmware/renesas_usb_fw.mem" /lib/firmware/

        echo "Installing dual-kernel-safe FV04 board-package scripts & systemd units ..."
        BP="$STAGE_BASE/board-package"
        install -m 0755 "$BP/scripts/fv04-usb-gadget-setup.sh" /usr/local/sbin/fv04-usb-gadget-setup.sh
        install -m 0755 "$BP/scripts/fv04-usb-gadget-watch.sh" /usr/local/sbin/fv04-usb-gadget-watch.sh
        install -m 0755 "$BP/scripts/fv04-network-loader.sh" /usr/local/sbin/fv04-network-loader.sh
        install -m 0755 "$BP/scripts/fv04-boot-diag-capture.sh" /usr/local/sbin/fv04-boot-diag-capture.sh
        install -m 0755 "$BP/scripts/fv04-fan-key-toggle-dual.py" /usr/local/sbin/fv04-fan-key-toggle-dual.py
        install -m 0755 "$BP/scripts/fv04-part-mount.sh" /usr/local/sbin/fv04-part-mount.sh
        install -m 0755 "$BP/scripts/reboot_to_bootloader_clean" /usr/local/sbin/reboot_to_bootloader_clean

        rm -f /etc/modules-load.d/fv04-mainline.conf
        install -m 0644 "$BP/modprobe.d/fv04-tc956x.conf" /etc/modprobe.d/fv04-tc956x.conf
        install -m 0644 "$BP/udev/60-fastrpc.rules" /etc/udev/rules.d/60-fastrpc.rules
        getent group fastrpc >/dev/null 2>&1 || groupadd -r fastrpc
        if id ubuntu >/dev/null 2>&1; then
            usermod -aG fastrpc,render,video ubuntu 2>/dev/null || usermod -aG fastrpc ubuntu || true
        fi
        [ -e /vendor/dsp ] || ln -s /dsp /vendor/dsp
        mkdir -p /etc/NetworkManager/conf.d
        install -m 0644 "$BP/NetworkManager/conf.d/90-fv04-unmanaged.conf" /etc/NetworkManager/conf.d/90-fv04-unmanaged.conf

        for unit in fv04-usb-gadget-setup.service fv04-usb-gadget-watch.service fv04-network-loader.service fv04-boot-diag-capture.service; do
            install -m 0644 "$BP/systemd/$unit" "/etc/systemd/system/$unit"
        done
        mkdir -p /etc/systemd/system-generators
        install -m 0755 "$BP/systemd/generators/fv04-mainline-generator" /etc/systemd/system-generators/fv04-mainline-generator

        # Guard factory 5.15-only services so they do not conflict with mainline USB/DSA/QRTR/PD-mapper
        for svc in $FACTORY_ONLY_SERVICES; do
            mkdir -p "/etc/systemd/system/${svc}.d"
            install -m 0644 "$BP/systemd/dropins/10-fv04-factory-only.conf" \
                "/etc/systemd/system/${svc}.d/10-fv04-factory-only.conf"
        done

        mkdir -p /etc/systemd/system/adbd.service.d \
                 /etc/systemd/system/fv04-fan-key-toggle.service.d \
                 /etc/systemd/system/rc-local.service.d \
                 /etc/systemd/system/serial-getty@ttyGS0.service.d \
                 /etc/systemd/system/bt_firmware-mount.service.d \
                 /etc/systemd/system/dsp-mount.service.d \
                 /etc/systemd/system/firmware-mount.service.d
        install -m 0644 "$BP/systemd/dropins/10-fv04-adbd-order.conf" \
            /etc/systemd/system/adbd.service.d/10-fv04-adbd-order.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-fan-dual-kernel.conf" \
            /etc/systemd/system/fv04-fan-key-toggle.service.d/10-fv04-fan-dual-kernel.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-rc-local-led.conf" \
            /etc/systemd/system/rc-local.service.d/10-fv04-rc-local-led.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-ttygs0-guard.conf" \
            /etc/systemd/system/serial-getty@ttyGS0.service.d/10-fv04-ttygs0-guard.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-bt-firmware-mount.conf" \
            /etc/systemd/system/bt_firmware-mount.service.d/10-fv04-bt-firmware-mount.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-dsp-mount.conf" \
            /etc/systemd/system/dsp-mount.service.d/10-fv04-dsp-mount.conf
        install -m 0644 "$BP/systemd/dropins/10-fv04-firmware-mount.conf" \
            /etc/systemd/system/firmware-mount.service.d/10-fv04-firmware-mount.conf

        systemctl daemon-reload
        systemctl enable fv04-usb-gadget-setup.service fv04-usb-gadget-watch.service \
                         fv04-network-loader.service fv04-boot-diag-capture.service \
                         serial-getty@ttyGS0.service
        sync
        echo "FV04 mainline rootfs support installed cleanly (factory 5.15 boot unaffected)."
        ;;
    --uninstall)
        if [ "$(id -u)" -ne 0 ]; then
            echo "ERROR: --uninstall requires root (sudo)." >&2
            exit 1
        fi
        systemctl disable fv04-usb-gadget-setup.service fv04-usb-gadget-watch.service \
                          fv04-network-loader.service fv04-boot-diag-capture.service \
                          serial-getty@ttyGS0.service 2>/dev/null || true
        for svc in $FACTORY_ONLY_SERVICES; do
            rm -f "/etc/systemd/system/${svc}.d/10-fv04-factory-only.conf"
            rmdir "/etc/systemd/system/${svc}.d" 2>/dev/null || true
        done
        rm -f /etc/systemd/system/adbd.service.d/10-fv04-adbd-order.conf \
              /etc/systemd/system/fv04-fan-key-toggle.service.d/10-fv04-fan-dual-kernel.conf \
              /etc/systemd/system/rc-local.service.d/10-fv04-rc-local-led.conf \
              /etc/systemd/system/serial-getty@ttyGS0.service.d/10-fv04-ttygs0-guard.conf \
              /etc/systemd/system/bt_firmware-mount.service.d/10-fv04-bt-firmware-mount.conf \
              /etc/systemd/system/dsp-mount.service.d/10-fv04-dsp-mount.conf \
              /etc/systemd/system/firmware-mount.service.d/10-fv04-firmware-mount.conf
        rmdir /etc/systemd/system/adbd.service.d \
              /etc/systemd/system/fv04-fan-key-toggle.service.d \
              /etc/systemd/system/rc-local.service.d \
              /etc/systemd/system/serial-getty@ttyGS0.service.d \
              /etc/systemd/system/bt_firmware-mount.service.d \
              /etc/systemd/system/dsp-mount.service.d \
              /etc/systemd/system/firmware-mount.service.d 2>/dev/null || true
        rm -f /etc/systemd/system/fv04-*.service \
              /etc/systemd/system-generators/fv04-mainline-generator \
              /usr/local/sbin/fv04-*.sh \
              /usr/local/sbin/fv04-fan-key-toggle-dual.py \
              /usr/local/sbin/reboot_to_bootloader_clean \
              /etc/modules-load.d/fv04-mainline.conf \
              /etc/modprobe.d/fv04-tc956x.conf \
              /etc/NetworkManager/conf.d/90-fv04-unmanaged.conf
        systemctl daemon-reload
        sync
        echo "FV04 mainline board-package units removed."
        ;;
    *)
        echo "Usage: $0 [--check | --install | --uninstall]" >&2
        exit 2
        ;;
esac

#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# On-Demand GDM Desktop Starter (FV01 / FV04)
# - Headless boot (no physical display connected): keep gdm stopped (0 gnome-shell, 0% CPU)
# - Boot with display connected OR hot-plug via udev DRM change event: start gdm.service
set -eu

scan_connected_display() {
    for conn in /sys/class/drm/card*-*; do
        [ -f "$conn/status" ] || continue
        case "${conn##*/}" in
            *Writeback*) continue ;;
        esac
        if [ "$(cat "$conn/status" 2>/dev/null || true)" = "connected" ]; then
            printf '%s\n' "${conn##*/}"
            return 0
        fi
    done
    return 1
}

reprobe_drm_connectors() {
    for conn in /sys/class/drm/card*-*; do
        [ -w "$conn/status" ] || continue
        case "${conn##*/}" in
            *Writeback*) continue ;;
        esac
        printf 'detect\n' > "$conn/status" 2>/dev/null || true
    done
}

find_connected_display() {
    mode="${1:-cached}"
    if scan_connected_display; then
        return 0
    fi
    if [ "$mode" = "reprobe" ]; then
        reprobe_drm_connectors
        if scan_connected_display; then
            return 0
        fi
    fi
    return 1
}

wait_fbcon_settled() {
    i=0
    while [ ! -e /dev/fb0 ] && [ "$i" -lt 8 ]; do
        sleep 0.25
        i=$((i + 1))
    done
}

is_post_boot_hotplug() {
    awk '{ exit ($1 >= 20.0) ? 0 : 1 }' /proc/uptime 2>/dev/null
}

cmd="${1:-check}"
case "$cmd" in
    check)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 exec flock -n /run/qcom-fv-display-ondemand.lock "$0" check || exit 0
        fi
        if systemctl is-active --quiet gdm.service; then
            exit 0
        fi
        conn=""
        if ! conn=$(find_connected_display reprobe); then
            # Ride through monitor warm-reboot No-Signal->Standby HPD low pulses
            # and Type-C Hub DP Alt-Mode -> HDMI downstream HPD link-training delay.
            retry=0
            while [ "$retry" -lt 3 ]; do
                sleep 1
                if systemctl is-active --quiet gdm.service; then
                    exit 0
                fi
                if conn=$(find_connected_display reprobe); then
                    break
                fi
                retry=$((retry + 1))
            done
        fi
        if [ -n "$conn" ]; then
            wait_fbcon_settled
            case "$conn" in
                *DP-*)
                    # Let Type-C Hub PD/SuperSpeed/DP Alt-Mode link re-negotiation finish
                    # before Mutter grabs KMS master on /dev/dri/card0.
                    if is_post_boot_hotplug; then
                        sleep 2
                        conn=$(find_connected_display reprobe || true)
                    fi
                    ;;
            esac
        fi
        if [ -n "$conn" ]; then
            echo "qcom-fv-display-ondemand: detected connected display ($conn); starting gdm.service"
            systemctl start --no-block gdm.service
        else
            echo "qcom-fv-display-ondemand: no physical display connected; staying headless (gdm not started)"
        fi
        ;;
    status)
        if conn=$(find_connected_display reprobe); then
            echo "display : connected ($conn)"
        else
            echo "display : none connected"
        fi
        echo "gdm     : $(systemctl is-active gdm.service 2>/dev/null || true)"
        echo "default : $(systemctl get-default 2>/dev/null || true)"
        ;;
    start)
        systemctl start gdm.service
        ;;
    stop)
        systemctl stop gdm.service
        ;;
    *)
        echo "Usage: $0 [check|status|start|stop]" >&2
        exit 2
        ;;
esac

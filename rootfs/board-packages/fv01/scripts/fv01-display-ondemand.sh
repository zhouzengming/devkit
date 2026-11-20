#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV01 On-Demand GDM Desktop Starter
# - Headless boot (no physical display connected): keep gdm stopped (0 gnome-shell, 0% CPU)
# - Boot with display connected OR hot-plug via udev DRM change event: start gdm.service
set -eu

find_connected_display() {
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

cmd="${1:-check}"
case "$cmd" in
    check)
        if systemctl is-active --quiet gdm.service; then
            exit 0
        fi
        if conn=$(find_connected_display); then
            echo "fv01-display-ondemand: detected connected display ($conn); starting gdm.service"
            systemctl start --no-block gdm.service
        else
            echo "fv01-display-ondemand: no physical display connected; staying headless (gdm not started)"
        fi
        ;;
    status)
        if conn=$(find_connected_display); then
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

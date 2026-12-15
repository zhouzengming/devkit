#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# On-Demand GDM & RDP Desktop Manager (FV01 / FV04)
# - Headless boot (no physical display & no incoming RDP): keep gdm & grd stopped (~900 MiB RAM saved)
# - Physical display connected at boot or hot-plugged via DRM udev event: start gdm.service
# - Incoming TCP :3389 connection via qcom-fv-rdp-proxy.socket: start gdm + grd (:3390) on demand
# - Strategy A auto-reap: once no physical display is connected, no RDP connections are active,
#   and all graphical user sessions have logged out, stop gnome-remote-desktop & gdm after grace delay
set -eu

PUBLIC_RDP_PORT="${PUBLIC_RDP_PORT:-3389}"
BACKEND_RDP_PORT="${BACKEND_RDP_PORT:-3390}"
REAP_UNIT="qcom-fv-desktop-reap"
LOCK_FILE="/run/qcom-fv-display-ondemand.lock"
MANUAL_STOP_FLAG="/run/qcom-fv-gdm-manual-stop"

scan_connected_display() {
    [ ! -e /run/qcom-fv-ignore-drm-test ] || return 1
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
    [ ! -e /run/qcom-fv-ignore-drm-test ] || return 0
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
    while [ "$i" -lt 8 ]; do
        if [ -e /dev/fb0 ] && { [ ! -f /sys/class/vtconsole/vtcon1/bind ] || [ "$(cat /sys/class/vtconsole/vtcon1/bind 2>/dev/null || echo 0)" = "1" ]; }; then
            break
        fi
        sleep 0.25
        i=$((i + 1))
    done
}

is_post_boot_hotplug() {
    awk '{ exit ($1 >= 20.0) ? 0 : 1 }' /proc/uptime 2>/dev/null
}

cancel_pending_reap() {
    systemctl stop "${REAP_UNIT}.timer" "${REAP_UNIT}.service" 2>/dev/null || true
    systemctl reset-failed "${REAP_UNIT}.timer" "${REAP_UNIT}.service" 2>/dev/null || true
}

restore_tty1_console() {
    if [ -e /dev/fb0 ]; then
        if [ "$(cat /sys/class/tty/tty0/active 2>/dev/null || true)" != "tty1" ]; then
            chvt 1 2>/dev/null || true
        fi
        systemctl start --no-block getty@tty1.service 2>/dev/null || true
    fi
}

schedule_reap_timer() {
    delay="${1:-30s}"
    if ! systemctl is-active --quiet gdm.service && ! systemctl is-active --quiet gnome-remote-desktop.service; then
        return 0
    fi
    if scan_connected_display >/dev/null 2>&1; then
        return 0
    fi
    cancel_pending_reap
    systemd-run --quiet --collect --unit="$REAP_UNIT" \
        --on-active="$delay" --timer-property=AccuracySec=1s \
        /usr/local/sbin/qcom-fv-display-ondemand.sh reap >/dev/null 2>&1 || true
}

has_active_rdp_traffic() {
    if systemctl is-active --quiet qcom-fv-rdp-proxy.service; then
        return 0
    fi
    if ss -H -tn "( sport = :${PUBLIC_RDP_PORT} or sport = :${BACKEND_RDP_PORT} )" 2>/dev/null | grep -q .; then
        return 0
    fi
    return 1
}

has_active_user_gui_session() {
    for sid in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do
        [ -n "$sid" ] || continue
        props="$(loginctl show-session "$sid" -p Class -p Type -p State 2>/dev/null || true)"
        s_class=""
        s_type=""
        s_state=""
        for line in $props; do
            case "$line" in
                Class=*) s_class="${line#Class=}" ;;
                Type=*)  s_type="${line#Type=}" ;;
                State=*) s_state="${line#State=}" ;;
            esac
        done
        if [ "$s_class" = "user" ] && [ "$s_state" != "closing" ]; then
            case "$s_type" in
                wayland|x11|mir)
                    return 0
                    ;;
            esac
        fi
    done
    return 1
}

cmd="${1:-check}"
case "$cmd" in
    check)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 exec flock -n "$LOCK_FILE" "$0" check || exit 0
        fi
        if systemctl is-active --quiet gdm.service; then
            rm -f "$MANUAL_STOP_FLAG"
            if conn=$(scan_connected_display); then
                cancel_pending_reap
            else
                schedule_reap_timer 30s
            fi
            exit 0
        fi
        if [ -e "$MANUAL_STOP_FLAG" ]; then
            echo "qcom-fv-display-ondemand: gdm manually stopped; skipping hotplug auto-start"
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
            cancel_pending_reap
            echo "qcom-fv-display-ondemand: detected connected display ($conn); starting gdm.service"
            systemctl start --no-block gdm.service
        else
            echo "qcom-fv-display-ondemand: no physical display connected; staying headless (gdm not started)"
        fi
        ;;
    ensure-rdp-backend)
        rm -f "$MANUAL_STOP_FLAG"
        cancel_pending_reap
        if [ -x /usr/local/sbin/qcom-fv-grd-setup.sh ]; then
            /usr/local/sbin/qcom-fv-grd-setup.sh
        fi
        systemctl start gdm.service gnome-remote-desktop.service
        i=0
        while [ "$i" -lt 300 ]; do
            if ss -H -tln "sport = :${BACKEND_RDP_PORT}" 2>/dev/null | grep -q .; then
                exit 0
            fi
            sleep 0.05
            i=$((i + 1))
        done
        echo "qcom-fv-display-ondemand: timed out waiting for gnome-remote-desktop on :${BACKEND_RDP_PORT}" >&2
        exit 1
        ;;
    schedule-reap)
        schedule_reap_timer "${2:-20s}"
        ;;
    reap)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 exec flock -n "$LOCK_FILE" "$0" reap || exit 0
        fi
        if ! systemctl is-active --quiet gdm.service && ! systemctl is-active --quiet gnome-remote-desktop.service; then
            exit 0
        fi
        if conn=$(scan_connected_display); then
            exit 0
        fi
        if has_active_rdp_traffic; then
            exit 0
        fi
        if has_active_user_gui_session; then
            exit 0
        fi
        echo "qcom-fv-display-ondemand: no connected display, no RDP traffic, and no logged-in desktop sessions; stopping gnome-remote-desktop.service and gdm.service"
        systemctl stop gnome-remote-desktop.service gdm.service 2>/dev/null || true
        restore_tty1_console
        ;;
    status)
        if conn=$(find_connected_display cached); then
            echo "display   : connected ($conn)"
        else
            echo "display   : none connected"
        fi
        echo "gdm       : $(systemctl is-active gdm.service 2>/dev/null || true)$([ -e "$MANUAL_STOP_FLAG" ] && printf ' (manual-stop)' || true)"
        echo "tty1      : $(systemctl is-active getty@tty1.service 2>/dev/null || true) (active_vt=$(cat /sys/class/tty/tty0/active 2>/dev/null || echo unknown))"
        echo "grd       : $(systemctl is-active gnome-remote-desktop.service 2>/dev/null || true)"
        echo "rdp-3389  : $(systemctl is-active qcom-fv-rdp-proxy.socket 2>/dev/null || true) (proxy: $(systemctl is-active qcom-fv-rdp-proxy.service 2>/dev/null || true))"
        echo "default   : $(systemctl get-default 2>/dev/null || true)"
        ;;
    start|manual-start)
        rm -f "$MANUAL_STOP_FLAG"
        cancel_pending_reap
        systemctl start gdm.service
        ;;
    stop)
        rm -f "$MANUAL_STOP_FLAG"
        cancel_pending_reap
        systemctl stop gnome-remote-desktop.service gdm.service 2>/dev/null || true
        restore_tty1_console
        ;;
    manual-stop)
        : > "$MANUAL_STOP_FLAG"
        cancel_pending_reap
        systemctl stop gnome-remote-desktop.service gdm.service 2>/dev/null || true
        restore_tty1_console
        ;;
    *)
        echo "Usage: $0 [check|ensure-rdp-backend|schedule-reap [delay]|reap|status|start|manual-start|stop|manual-stop]" >&2
        exit 2
        ;;
esac

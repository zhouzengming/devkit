#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# On-Demand GDM & RDP Desktop Manager (FV01 / FV04)
# - Headless boot (no physical display & no incoming RDP): keep gdm & grd stopped (~900 MiB RAM saved)
# - Physical display connected at boot or hot-plugged via DRM udev event: enable seat0 CanGraphical=yes
#   (/run/qcom-fv-seat0-graphical) and start gdm.service (or attach local greeter to running gdm)
# - Incoming TCP :3389 connection via qcom-fv-rdp-proxy.socket: start gdm + grd (:3390) on demand
#   with seat0 CanGraphical=no when no physical monitor is attached (~300 MiB local greeter saved)
# - Strategy A auto-reap: once no physical display is connected, reap idle local seat0 greeter
#   even if RDP remains active; once no RDP connections or graphical user sessions remain,
#   stop gnome-remote-desktop & gdm after grace delay
set -eu

PUBLIC_RDP_PORT="${PUBLIC_RDP_PORT:-3389}"
BACKEND_RDP_PORT="${BACKEND_RDP_PORT:-3390}"
REAP_UNIT="qcom-fv-desktop-reap"
LOCK_FILE="/run/qcom-fv-display-ondemand.lock"
HOTPLUG_STAMP="/run/qcom-fv-display-hotplug.stamp"
MANUAL_STOP_FLAG="/run/qcom-fv-gdm-manual-stop"
SEAT0_GRAPHICAL_FLAG="/run/qcom-fv-seat0-graphical"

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
    proxy_state="$(systemctl show -p ActiveState --value qcom-fv-rdp-proxy.service 2>/dev/null || true)"
    case "$proxy_state" in
        active|activating|reloading)
            return 0
            ;;
    esac
    if ss -H -tn "( sport = :${PUBLIC_RDP_PORT} or sport = :${BACKEND_RDP_PORT} )" 2>/dev/null | grep -q .; then
        return 0
    fi
    if ss -H -tln "sport = :${PUBLIC_RDP_PORT}" 2>/dev/null | awk '$2 + 0 > 0 { found=1 } END { exit !found }'; then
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

has_active_seat0_user_gui_session() {
    for sid in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do
        [ -n "$sid" ] || continue
        props="$(loginctl show-session "$sid" -p Seat -p Class -p Type -p State 2>/dev/null || true)"
        s_seat=""
        s_class=""
        s_type=""
        s_state=""
        for line in $props; do
            case "$line" in
                Seat=*)  s_seat="${line#Seat=}" ;;
                Class=*) s_class="${line#Class=}" ;;
                Type=*)  s_type="${line#Type=}" ;;
                State=*) s_state="${line#State=}" ;;
            esac
        done
        if [ "$s_seat" = "seat0" ] && [ "$s_class" = "user" ] && [ "$s_state" != "closing" ]; then
            case "$s_type" in
                wayland|x11|mir)
                    return 0
                    ;;
            esac
        fi
    done
    return 1
}

has_active_seat0_greeter_session() {
    for sid in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do
        [ -n "$sid" ] || continue
        props="$(loginctl show-session "$sid" -p Seat -p Class -p State 2>/dev/null || true)"
        s_seat=""
        s_class=""
        s_state=""
        for line in $props; do
            case "$line" in
                Seat=*)  s_seat="${line#Seat=}" ;;
                Class=*) s_class="${line#Class=}" ;;
                State=*) s_state="${line#State=}" ;;
            esac
        done
        if [ "$s_seat" = "seat0" ] && [ "$s_class" = "greeter" ] && [ "$s_state" != "closing" ]; then
            return 0
        fi
    done
    return 1
}

reap_seat0_greeter_sessions() {
    for sid in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do
        [ -n "$sid" ] || continue
        props="$(loginctl show-session "$sid" -p Seat -p Class -p State 2>/dev/null || true)"
        s_seat=""
        s_class=""
        s_state=""
        for line in $props; do
            case "$line" in
                Seat=*)  s_seat="${line#Seat=}" ;;
                Class=*) s_class="${line#Class=}" ;;
                State=*) s_state="${line#State=}" ;;
            esac
        done
        if [ "$s_seat" = "seat0" ] && [ "$s_class" = "greeter" ] && [ "$s_state" != "closing" ]; then
            loginctl terminate-session "$sid" 2>/dev/null || true
        fi
    done
}

has_non_manager_session_for_uid() {
    target_uid="$1"
    for sid in $(loginctl list-sessions --no-legend 2>/dev/null | awk -v u="$target_uid" '$2 == u {print $1}'); do
        [ -n "$sid" ] || continue
        props="$(loginctl show-session "$sid" -p Class -p State 2>/dev/null || true)"
        s_class=""
        s_state=""
        for line in $props; do
            case "$line" in
                Class=*) s_class="${line#Class=}" ;;
                State=*) s_state="${line#State=}" ;;
            esac
        done
        case "$s_class" in
            manager|manager-early) continue ;;
        esac
        if [ "$s_state" != "closing" ]; then
            return 0
        fi
    done
    return 1
}

reap_stale_greeter_user_managers() {
    units=""
    for u in $(systemctl list-units 'user@*.service' --no-legend --plain 2>/dev/null | awk '{print $1}'); do
        case "$u" in
            user@[0-9]*.service) ;;
            *) continue ;;
        esac
        uid="${u#user@}"
        uid="${uid%.service}"
        is_greeter=0
        pw_entry="$(getent passwd "$uid" 2>/dev/null || true)"
        case "$pw_entry" in
            gdm-greeter:*|gdm-greeter-*:*|gdm:*)
                is_greeter=1
                ;;
            "")
                if [ "$uid" -ge 60000 ] 2>/dev/null && [ "$uid" -le 65533 ] 2>/dev/null; then
                    is_greeter=1
                fi
                ;;
        esac
        [ "$is_greeter" -eq 1 ] || continue
        if has_non_manager_session_for_uid "$uid"; then
            continue
        fi
        units="$units $u user-runtime-dir@${uid}.service"
    done
    if [ -n "$units" ]; then
        # Synchronously finish stopping lingering dynamic gdm-greeter user@60578+
        # instances (bypassing systemd-logind UserStopDelaySec=10s) so an immediate
        # gdm.service restart or new remote greeter never collides with a shutting-down
        # user@60578 D-Bus/session slice.
        # shellcheck disable=SC2086
        systemctl stop $units 2>/dev/null || true
    fi
}

get_seat0_can_graphical() {
    val="$(loginctl show-seat seat0 -p CanGraphical --value 2>/dev/null || true)"
    if [ -n "$val" ]; then
        printf '%s\n' "$val"
        return 0
    fi
    if grep -qx 'CAN_GRAPHICAL=1' /run/systemd/seats/seat0 2>/dev/null; then
        printf 'yes\n'
    elif [ -r /run/systemd/seats/seat0 ]; then
        printf 'no\n'
    else
        printf 'unknown\n'
    fi
}

sync_seat0_state_file_headless() {
    seat_file="/run/systemd/seats/seat0"
    [ -f "$seat_file" ] || return 0
    [ "$(get_seat0_can_graphical)" = "no" ] || return 0
    if grep -qx 'CAN_GRAPHICAL=1' "$seat_file" 2>/dev/null; then
        # Work around systemd-logind device_detach() omitting seat_save() when no
        # seat0 session closes afterwards: libsystemd sd_seat_can_graphical("seat0")
        # (used by GDM at startup) reads /run/systemd/seats/seat0 directly rather
        # than querying logind over D-Bus.
        tmp_seat="${seat_file}.tmp.$$"
        sed 's/^CAN_GRAPHICAL=1$/CAN_GRAPHICAL=0/' "$seat_file" > "$tmp_seat" 2>/dev/null && \
            chmod 0644 "$tmp_seat" 2>/dev/null && \
            mv -f "$tmp_seat" "$seat_file" 2>/dev/null || rm -f "$tmp_seat" 2>/dev/null || true
    fi
}

set_seat0_headless() {
    want_headless="${1:-0}"
    if [ "$want_headless" = "1" ]; then
        if has_active_seat0_user_gui_session; then
            return 0
        fi
        if [ ! -e "$SEAT0_GRAPHICAL_FLAG" ] && [ "$(get_seat0_can_graphical)" = "no" ] \
            && ! grep -qx 'CAN_GRAPHICAL=1' /run/systemd/seats/seat0 2>/dev/null \
            && ! has_active_seat0_greeter_session; then
            return 0
        fi
        rm -f "$SEAT0_GRAPHICAL_FLAG"
        udevadm trigger --settle --action=change --subsystem-match=drm --sysname-match="card[0-9]*" 2>/dev/null || true
        if [ -e /sys/class/graphics/fb0 ]; then
            udevadm trigger --settle --action=change --subsystem-match=graphics --sysname-match="fb[0-9]*" 2>/dev/null || true
        fi
        i=0
        while [ "$i" -lt 20 ]; do
            [ "$(get_seat0_can_graphical)" = "no" ] && break
            sleep 0.05
            i=$((i + 1))
        done
        reap_seat0_greeter_sessions
        sync_seat0_state_file_headless
    else
        if [ -e "$SEAT0_GRAPHICAL_FLAG" ] && [ "$(get_seat0_can_graphical)" = "yes" ] && grep -qx 'CAN_GRAPHICAL=1' /run/systemd/seats/seat0 2>/dev/null; then
            return 0
        fi
        : > "$SEAT0_GRAPHICAL_FLAG"
        udevadm trigger --settle --action=change --subsystem-match=drm --sysname-match="card[0-9]*" 2>/dev/null || true
        if [ -e /sys/class/graphics/fb0 ]; then
            udevadm trigger --settle --action=change --subsystem-match=graphics --sysname-match="fb[0-9]*" 2>/dev/null || true
        fi
        i=0
        while [ "$i" -lt 20 ]; do
            if [ "$(get_seat0_can_graphical)" = "yes" ] && grep -qx 'CAN_GRAPHICAL=1' /run/systemd/seats/seat0 2>/dev/null; then
                break
            fi
            sleep 0.05
            i=$((i + 1))
        done
    fi
}

cmd="${1:-check}"
case "$cmd" in
    notify-hotplug)
        stamp_tmp="${HOTPLUG_STAMP}.$$"
        printf '%s %s\n' "$(cat /proc/uptime 2>/dev/null || echo 0)" "$$" > "$stamp_tmp" 2>/dev/null || true
        mv -f "$stamp_tmp" "$HOTPLUG_STAMP" 2>/dev/null || true
        /usr/bin/systemctl reset-failed qcom-fv-display-ondemand.service >/dev/null 2>&1 || true
        exec /usr/bin/systemctl start --no-block qcom-fv-display-ondemand.service
        ;;
    check)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 flock -w 30 "$LOCK_FILE" "$0" check
            exit $?
        fi
        pass=0
        while [ "$pass" -lt 4 ]; do
            pass=$((pass + 1))
            stamp_before="$(cat "$HOTPLUG_STAMP" 2>/dev/null || true)"
            if systemctl is-active --quiet gdm.service; then
                rm -f "$MANUAL_STOP_FLAG"
                if [ -e "$SEAT0_GRAPHICAL_FLAG" ] && [ "$(get_seat0_can_graphical)" = "yes" ]; then
                    if conn=$(scan_connected_display); then
                        if has_active_seat0_greeter_session || has_active_seat0_user_gui_session; then
                            cancel_pending_reap
                            stamp_after="$(cat "$HOTPLUG_STAMP" 2>/dev/null || true)"
                            if [ "$stamp_after" != "$stamp_before" ]; then
                                continue
                            fi
                            exit 0
                        fi
                    else
                        schedule_reap_timer 15s
                        stamp_after="$(cat "$HOTPLUG_STAMP" 2>/dev/null || true)"
                        if [ "$stamp_after" != "$stamp_before" ] || scan_connected_display >/dev/null 2>&1; then
                            continue
                        fi
                        exit 0
                    fi
                fi
            elif [ -e "$MANUAL_STOP_FLAG" ]; then
                if ! scan_connected_display >/dev/null 2>&1; then
                    set_seat0_headless 1
                fi
                echo "qcom-fv-display-ondemand: gdm manually stopped; skipping hotplug auto-start"
                exit 0
            fi
            max_retries=3
            if is_post_boot_hotplug; then
                max_retries=5
            fi
            conn=""
            if ! conn=$(find_connected_display reprobe); then
                # Ride through monitor warm-reboot No-Signal->Standby HPD low pulses,
                # deep-standby monitor scaler wakeups, and Type-C Hub DP->HDMI training delay.
                retry=0
                while [ "$retry" -lt "$max_retries" ]; do
                    sleep 1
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
                was_graphical="$(get_seat0_can_graphical)"
                set_seat0_headless 0
                if systemctl is-active --quiet gdm.service; then
                    if [ "$was_graphical" = "yes" ] && ! has_active_seat0_greeter_session && ! has_active_seat0_user_gui_session; then
                        set_seat0_headless 1
                        set_seat0_headless 0
                    fi
                    echo "qcom-fv-display-ondemand: detected connected display ($conn); enabled seat0 local greeter on running gdm.service"
                else
                    echo "qcom-fv-display-ondemand: detected connected display ($conn); starting gdm.service"
                    reap_stale_greeter_user_managers
                    systemctl reset-failed gdm.service >/dev/null 2>&1 || true
                    systemctl start --no-block gdm.service
                fi
                exit 0
            fi
            set_seat0_headless 1
            stamp_after="$(cat "$HOTPLUG_STAMP" 2>/dev/null || true)"
            if [ "$stamp_after" != "$stamp_before" ] || scan_connected_display >/dev/null 2>&1; then
                continue
            fi
            if systemctl is-active --quiet gdm.service; then
                schedule_reap_timer 30s
            else
                echo "qcom-fv-display-ondemand: no physical display connected; staying headless (gdm not started, seat0 CanGraphical=no)"
            fi
            exit 0
        done
        ;;
    ensure-rdp-backend)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 flock -w 30 "$LOCK_FILE" "$0" ensure-rdp-backend
            exit $?
        fi
        rm -f "$MANUAL_STOP_FLAG"
        reap_stale_greeter_user_managers
        cancel_pending_reap
        if scan_connected_display >/dev/null 2>&1 || has_active_seat0_user_gui_session; then
            set_seat0_headless 0
        else
            set_seat0_headless 1
        fi
        if [ -x /usr/local/sbin/qcom-fv-grd-setup.sh ]; then
            /usr/local/sbin/qcom-fv-grd-setup.sh
        fi
        systemctl reset-failed gdm.service gnome-remote-desktop.service >/dev/null 2>&1 || true
        systemctl start gdm.service gnome-remote-desktop.service
        i=0
        while [ "$i" -lt 300 ]; do
            if ss -H -tln "sport = :${BACKEND_RDP_PORT}" 2>/dev/null | grep -q .; then
                cancel_pending_reap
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
            QCOM_FV_DISPLAY_LOCKED=1 flock -w 30 "$LOCK_FILE" "$0" reap
            exit $?
        fi
        if ! systemctl is-active --quiet gdm.service && ! systemctl is-active --quiet gnome-remote-desktop.service; then
            reap_stale_greeter_user_managers
            if ! scan_connected_display >/dev/null 2>&1; then
                set_seat0_headless 1
            fi
            exit 0
        fi
        if conn=$(scan_connected_display); then
            set_seat0_headless 0
            exit 0
        fi
        if ! has_active_seat0_user_gui_session; then
            if [ -e "$SEAT0_GRAPHICAL_FLAG" ] || [ "$(get_seat0_can_graphical)" = "yes" ] || has_active_seat0_greeter_session; then
                echo "qcom-fv-display-ondemand: no connected physical display; reaping idle local seat0 greeter"
                set_seat0_headless 1
            fi
        fi
        if has_active_rdp_traffic; then
            exit 0
        fi
        if has_active_user_gui_session; then
            exit 0
        fi
        echo "qcom-fv-display-ondemand: no connected display, no RDP traffic, and no logged-in desktop sessions; stopping gnome-remote-desktop.service and gdm.service"
        systemctl stop qcom-fv-rdp-proxy.service gnome-remote-desktop.service gdm.service 2>/dev/null || true
        reap_stale_greeter_user_managers
        if conn=$(scan_connected_display); then
            echo "qcom-fv-display-ondemand: display ($conn) connected during reap teardown; restarting gdm.service"
            set_seat0_headless 0
            systemctl reset-failed gdm.service >/dev/null 2>&1 || true
            systemctl start --no-block gdm.service
            exit 0
        fi
        sync_seat0_state_file_headless
        restore_tty1_console
        ;;
    status)
        if conn=$(find_connected_display cached); then
            echo "display   : connected ($conn)"
        else
            echo "display   : none connected"
        fi
        echo "seat0     : CanGraphical=$(get_seat0_can_graphical)$([ ! -e "$SEAT0_GRAPHICAL_FLAG" ] && printf ' (headless)' || true)"
        echo "gdm       : $(systemctl is-active gdm.service 2>/dev/null || true)$([ -e "$MANUAL_STOP_FLAG" ] && printf ' (manual-stop)' || true)"
        echo "tty1      : $(systemctl is-active getty@tty1.service 2>/dev/null || true) (active_vt=$(cat /sys/class/tty/tty0/active 2>/dev/null || echo unknown))"
        echo "grd       : $(systemctl is-active gnome-remote-desktop.service 2>/dev/null || true)"
        echo "rdp-3389  : $(systemctl is-active qcom-fv-rdp-proxy.socket 2>/dev/null || true) (proxy: $(systemctl is-active qcom-fv-rdp-proxy.service 2>/dev/null || true))"
        echo "default   : $(systemctl get-default 2>/dev/null || true)"
        ;;
    start|manual-start)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 flock -w 30 "$LOCK_FILE" "$0" "$cmd"
            exit $?
        fi
        rm -f "$MANUAL_STOP_FLAG"
        reap_stale_greeter_user_managers
        cancel_pending_reap
        if find_connected_display cached >/dev/null 2>&1 || has_active_seat0_user_gui_session; then
            set_seat0_headless 0
        else
            set_seat0_headless 1
        fi
        systemctl reset-failed gdm.service >/dev/null 2>&1 || true
        systemctl start gdm.service
        ;;
    stop)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 flock -w 30 "$LOCK_FILE" "$0" stop
            exit $?
        fi
        rm -f "$MANUAL_STOP_FLAG"
        cancel_pending_reap
        if ! scan_connected_display >/dev/null 2>&1; then
            set_seat0_headless 1
        fi
        systemctl stop qcom-fv-rdp-proxy.service gnome-remote-desktop.service gdm.service 2>/dev/null || true
        reap_stale_greeter_user_managers
        if ! scan_connected_display >/dev/null 2>&1; then
            sync_seat0_state_file_headless
        fi
        restore_tty1_console
        ;;
    manual-stop)
        if command -v flock >/dev/null 2>&1 && [ "${QCOM_FV_DISPLAY_LOCKED:-0}" != "1" ]; then
            QCOM_FV_DISPLAY_LOCKED=1 flock -w 30 "$LOCK_FILE" "$0" manual-stop
            exit $?
        fi
        : > "$MANUAL_STOP_FLAG"
        cancel_pending_reap
        if ! scan_connected_display >/dev/null 2>&1; then
            set_seat0_headless 1
        fi
        systemctl stop qcom-fv-rdp-proxy.service gnome-remote-desktop.service gdm.service 2>/dev/null || true
        reap_stale_greeter_user_managers
        if ! scan_connected_display >/dev/null 2>&1; then
            sync_seat0_state_file_headless
        fi
        restore_tty1_console
        ;;
    *)
        echo "Usage: $0 [notify-hotplug|check|ensure-rdp-backend|schedule-reap [delay]|reap|status|start|manual-start|stop|manual-stop]" >&2
        exit 2
        ;;
esac

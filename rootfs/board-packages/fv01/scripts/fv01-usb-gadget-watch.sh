#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV01 Type-C USB Gadget UDC Binder, usb0 Link Keeper, and Role-Switch Recovery Daemon
set -u

G=/sys/kernel/config/usb_gadget/g1
ROLE_SW=/sys/class/usb_role/a600000.usb-role-switch/role
UDC_NAME=
STATE=
unconfigured_polls=0
ffs_dead_polls=0
stage1_tried=0

log() {
    printf 'FV01 usb-gadget-watch: %s\n' "$*" >&2
}

discover_udc() {
    for udc_path in /sys/class/udc/*; do
        [ -e "$udc_path/state" ] || continue
        UDC_NAME=${udc_path##*/}
        STATE="$udc_path/state"
        return 0
    done
    UDC_NAME=
    STATE=
    return 1
}

ensure_usb0_ip() {
    if [ -d /sys/class/net/usb0 ]; then
        if ! ip -4 addr show dev usb0 2>/dev/null | grep -q '172\.16\.42\.1/'; then
            ip addr replace 172.16.42.1/24 dev usb0 2>/dev/null || true
        fi
        ip link set dev usb0 up 2>/dev/null || true
    fi
}

wait_ffs_ready() {
    i=0
    while [ "$i" -lt 40 ]; do
        if [ -e /dev/usb-ffs/adb/ep1 ]; then
            return 0
        fi
        i=$((i + 1))
        sleep 0.25
    done
    return 1
}

wait_udc_ready() {
    target_udc="$1"
    i=0
    while [ "$i" -lt 35 ]; do
        if [ -e "/sys/class/udc/$target_udc/state" ] && [ ! -d /sys/bus/usb/devices/usb4 ]; then
            UDC_NAME="$target_udc"
            STATE="/sys/class/udc/$target_udc/state"
            return 0
        fi
        i=$((i + 1))
        sleep 0.2
    done
    discover_udc || return 1
}

wait_configured() {
    i=0
    while [ "$i" -lt 14 ]; do
        if [ "$(cat "$STATE" 2>/dev/null || true)" = "configured" ]; then
            ensure_usb0_ip
            return 0
        fi
        i=$((i + 1))
        sleep 0.5
    done
    return 1
}

bind_gadget_clean() {
    if [ -w "$G/max_speed" ]; then
        printf 'super-speed\n' > "$G/max_speed" 2>/dev/null || true
    fi
    printf '%s\n' "$UDC_NAME" > "$G/UDC" 2>/dev/null
}

discover_udc || true
ensure_usb0_ip

while :; do
    ensure_usb0_ip
    if [ -z "$STATE" ] || [ ! -e "$STATE" ]; then
        discover_udc || true
    fi
    if [ -z "$STATE" ]; then
        unconfigured_polls=0
        sleep 1
        continue
    fi

    state=$(cat "$STATE" 2>/dev/null || true)
    udc=$(cat "$G/UDC" 2>/dev/null || true)
    cur_role=$(cat "$ROLE_SW" 2>/dev/null || true)
    up_int=$(awk '{print int($1)}' /proc/uptime 2>/dev/null || echo 20)

    vbus=0
    if [ "$cur_role" = "host" ]; then
        vbus=0
    elif [ -d /sys/class/typec/port0 ] && [ ! -e /sys/class/typec/port0-partner ]; then
        vbus=0
    elif [ "$cur_role" = "none" ] && [ "$up_int" -lt 14 ]; then
        vbus=0
    elif [ -e /dev/usb-ffs/adb/ep1 ]; then
        vbus=1
    fi

    if [ "$vbus" -eq 1 ]; then
        if [ "$state" = "configured" ]; then
            unconfigured_polls=0
            stage1_tried=0
            adbd_pid=$(pidof adbd 2>/dev/null | awk '{print $1}')
            if [ -n "$adbd_pid" ] && ! grep -qx 'UsbFfs-worker' /proc/"$adbd_pid"/task/*/comm 2>/dev/null; then
                ffs_dead_polls=$((ffs_dead_polls + 1))
                if [ "$ffs_dead_polls" -ge 3 ]; then
                    log "UDC configured (NCM active) but adbd missing UsbFfs-worker; rebinding UDC ($UDC_NAME)"
                    ffs_dead_polls=0
                    printf '\n' > "$G/UDC" 2>/dev/null || true
                    sleep 0.5
                    systemctl restart adbd.service 2>/dev/null || true
                    wait_ffs_ready && bind_gadget_clean || true
                    wait_configured || true
                fi
            else
                ffs_dead_polls=0
            fi
        elif [ -z "$udc" ]; then
            if wait_ffs_ready && bind_gadget_clean; then
                log "bound UDC ($UDC_NAME) after FunctionFS ADB ready"
                wait_configured || true
            fi
            unconfigured_polls=0
        else
            unconfigured_polls=$((unconfigured_polls + 1))
            threshold=10
            [ "$state" = "addressed" ] && threshold=15
            if [ "$unconfigured_polls" -ge "$threshold" ]; then
                saved_udc="$UDC_NAME"
                if [ "$stage1_tried" -eq 0 ]; then
                    log "UDC ($saved_udc) state='$state' for ${unconfigured_polls}s; Stage-1 USB role cycle"
                    stage1_tried=1
                    printf '\n' > "$G/UDC" 2>/dev/null || true
                    sleep 0.5
                    if [ -w "$ROLE_SW" ]; then
                        printf 'host\n' > "$ROLE_SW" 2>/dev/null || true
                        sleep 2
                        printf 'device\n' > "$ROLE_SW" 2>/dev/null || true
                    fi
                    if wait_udc_ready "$saved_udc" && wait_ffs_ready && bind_gadget_clean; then
                        if wait_configured; then
                            log "Stage-1 recovery succeeded: UDC ($UDC_NAME) configured"
                            stage1_tried=0
                        fi
                    fi
                else
                    log "UDC ($saved_udc) state='$state' after Stage-1; Stage-2 adbd + role reset"
                    stage1_tried=0
                    printf '\n' > "$G/UDC" 2>/dev/null || true
                    sleep 0.5
                    if [ -w "$ROLE_SW" ]; then
                        printf 'host\n' > "$ROLE_SW" 2>/dev/null || true
                        sleep 2
                        printf 'device\n' > "$ROLE_SW" 2>/dev/null || true
                    fi
                    if wait_udc_ready "$saved_udc"; then
                        systemctl restart adbd.service 2>/dev/null || true
                        sleep 1.5
                        if [ -z "$(cat "$G/UDC" 2>/dev/null || true)" ]; then
                            wait_ffs_ready && bind_gadget_clean || true
                        fi
                        if wait_configured; then
                            log "Stage-2 recovery succeeded: UDC ($UDC_NAME) configured"
                        fi
                    fi
                fi
                unconfigured_polls=0
            fi
        fi
    else
        unconfigured_polls=0
        stage1_tried=0
    fi

    sleep 1
done

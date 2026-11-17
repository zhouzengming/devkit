#!/bin/sh
set -u

G=/sys/kernel/config/usb_gadget/g1
EXTCON=/sys/class/extcon/extcon2/state
MODE=/sys/bus/platform/devices/a600000.ssusb/mode
SPEED=/sys/bus/platform/devices/a600000.ssusb/speed
ROLE_SW=/sys/class/usb_role/a600000.usb-role-switch/role
UDC_NAME=
STATE=
unconfigured_polls=0
stage1_tried=0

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

log() {
    printf 'FV01 usb-attach-watch: %s\n' "$*" >&2
}

wait_ffs_ready() {
    i=0
    while [ "$i" -lt 30 ]; do
        if [ -e /dev/ffs-diag/ep1 ] && [ -e /dev/usb-ffs/adb/ep1 ]; then
            return 0
        fi
        i=$((i + 1))
        sleep 0.2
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
            return 0
        fi
        i=$((i + 1))
        sleep 0.5
    done
    return 1
}

bind_gadget_clean() {
    rm -f /tmp/usb_bind_in_progress
    if [ -w "$G/max_speed" ]; then
        printf 'super-speed\n' > "$G/max_speed" 2>/dev/null || true
    fi
    printf '%s\n' "$UDC_NAME" > "$G/UDC" 2>/dev/null
}

# On Factory 5.4, the Type-C SuperSpeed redriver (14-001c on 980000.i2c) is not
# populated and fails with -107. Force high-speed mode on a600000.ssusb so
# warm transitions from Fastboot never get stuck in SuperSpeed link training.
if [ -w "$SPEED" ]; then
    cur_speed=$(cat "$SPEED" 2>/dev/null || true)
    if [ "$cur_speed" != "high-speed" ]; then
        printf 'high\n' > "$SPEED" 2>/dev/null || true
        log "forced a600000.ssusb speed to high-speed (was: ${cur_speed:-unknown})"
    fi
fi

discover_udc || true

while :; do
    if [ -z "$STATE" ] || [ ! -e "$STATE" ]; then
        discover_udc || true
    fi
    if [ -z "$STATE" ]; then
        unconfigured_polls=0
        sleep 1
        continue
    fi

    if [ -w "$SPEED" ]; then
        cur_speed=$(cat "$SPEED" 2>/dev/null || true)
        if [ "$cur_speed" != "high-speed" ]; then
            printf 'high\n' > "$SPEED" 2>/dev/null || true
        fi
    fi

    state=$(cat "$STATE" 2>/dev/null || true)
    udc=$(cat "$G/UDC" 2>/dev/null || true)

    if [ -e "$EXTCON" ]; then
        extcon=$(cat "$EXTCON" 2>/dev/null || true)
        vbus=0
        case "$extcon" in
            *USB=1*) case "$extcon" in *SDP=1*) vbus=1 ;; esac ;;
        esac
    else
        cur_role=$(cat "$ROLE_SW" 2>/dev/null || true)
        up_int=$(awk '{print int($1)}' /proc/uptime 2>/dev/null || echo 20)
        if [ "$cur_role" = "host" ]; then
            vbus=0
        elif [ -d /sys/class/typec/port0 ] && [ ! -e /sys/class/typec/port0-partner ]; then
            vbus=0
        elif [ "$cur_role" = "none" ] && [ "$up_int" -lt 14 ]; then
            vbus=0
        elif [ -e /dev/ffs-diag/ep1 ] && [ -e /dev/usb-ffs/adb/ep1 ]; then
            vbus=1
        else
            vbus=0
        fi
    fi

    if [ "$vbus" -eq 1 ]; then
        if [ "$state" = "configured" ]; then
            unconfigured_polls=0
            stage1_tried=0
        elif [ -z "$udc" ]; then
            if wait_ffs_ready && bind_gadget_clean; then
                log "bound UDC ($UDC_NAME) after VBUS/FunctionFS ready"
                wait_configured || true
            fi
            unconfigured_polls=0
        else
            unconfigured_polls=$((unconfigured_polls + 1))
            threshold=10
            [ "$state" = "addressed" ] && threshold=15
            if [ "$unconfigured_polls" -ge "$threshold" ]; then
                saved_udc="$UDC_NAME"
                if [ -w "$MODE" ]; then
                    log "UDC ($saved_udc) state='$state' for ${unconfigured_polls}s; cycling factory ssusb mode"
                    printf '\n' > "$G/UDC" 2>/dev/null || true
                    sleep 1
                    printf 'none\n' > "$MODE" 2>/dev/null || true
                    sleep 1
                    printf 'peripheral\n' > "$MODE" 2>/dev/null || true
                    sleep 1
                    wait_ffs_ready || true
                    bind_gadget_clean || true
                    wait_configured || true
                elif [ "$stage1_tried" -eq 0 ]; then
                    log "UDC ($saved_udc) state='$state' for ${unconfigured_polls}s; Stage-1 USB role VBUS/pullup cycle"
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
                    log "UDC ($saved_udc) state='$state' after Stage-1; Stage-2 FunctionFS + role reset"
                    stage1_tried=0
                    printf '\n' > "$G/UDC" 2>/dev/null || true
                    sleep 0.5
                    if [ -w "$ROLE_SW" ]; then
                        printf 'host\n' > "$ROLE_SW" 2>/dev/null || true
                        sleep 2
                        printf 'device\n' > "$ROLE_SW" 2>/dev/null || true
                    fi
                    if wait_udc_ready "$saved_udc"; then
                        systemctl restart diag-router.service adbd.service 2>/dev/null || true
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

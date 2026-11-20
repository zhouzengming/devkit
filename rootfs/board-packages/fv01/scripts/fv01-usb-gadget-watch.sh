#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV01 Type-C USB Gadget UDC Binder, usb0 Link Keeper, and Bounded Soft-Rebind Watcher
set -u

G=/sys/kernel/config/usb_gadget/g1
ROLE_SW=/sys/class/usb_role/a600000.usb-role-switch/role
UDC_NAME=
STATE=
unconfigured_polls=0
not_attached_boot_polls=0
boot_phy_reinit_done=0
ffs_dead_polls=0
recovery_attempts=0
MAX_RECOVERY_ATTEMPTS=1
recovery_exhausted=0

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
    if [ -w "$G/max_speed" ] && [ -r "/sys/class/udc/$UDC_NAME/maximum_speed" ]; then
        udc_max=$(cat "/sys/class/udc/$UDC_NAME/maximum_speed" 2>/dev/null || echo "high-speed")
        printf '%s\n' "$udc_max" > "$G/max_speed" 2>/dev/null || true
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

    if [ "$cur_role" = "host" ]; then
        unconfigured_polls=0
        recovery_attempts=0
        recovery_exhausted=0
        sleep 1
        continue
    fi

    if [ -d /sys/class/typec/port0 ] && [ ! -e /sys/class/typec/port0-partner ]; then
        unconfigured_polls=0
        recovery_attempts=0
        recovery_exhausted=0
        sleep 1
        continue
    fi

    if [ "$state" = "configured" ]; then
        unconfigured_polls=0
        not_attached_boot_polls=0
        boot_phy_reinit_done=1
        recovery_attempts=0
        recovery_exhausted=0
        adbd_pid=$(pidof adbd 2>/dev/null | awk '{print $1}')
        if [ -n "$adbd_pid" ] && ! grep -qx 'UsbFfs-worker' /proc/"$adbd_pid"/task/*/comm 2>/dev/null; then
            ffs_dead_polls=$((ffs_dead_polls + 1))
            if [ "$ffs_dead_polls" -ge 3 ]; then
                log "UDC configured (NCM active) but adbd missing UsbFfs-worker; rebinding UDC ($UDC_NAME)"
                ffs_dead_polls=0
                printf '\n' > "$G/UDC" 2>/dev/null || true
                sleep 1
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
    elif [ "$state" = "not attached" ] || [ "$state" = "suspended" ] || [ "$state" = "powered" ]; then
        # Cable unplugged or host idle: keep UDC bound passively and reset recovery latch
        # so the next physical plug/reset gets a fresh recovery budget. Never cycle to host mode.
        # One-shot boot safeguard: if ADSP/APSD touched 88e3000.phy after setup.sh ran,
        # re-probe dwc3-qcom cleanly ONCE while UDC is unbound.
        unconfigured_polls=0
        if [ "$state" = "not attached" ]; then
            recovery_attempts=0
            recovery_exhausted=0
            if [ "$boot_phy_reinit_done" -eq 0 ] && [ "$UDC_NAME" = "a600000.usb" ] && [ ! -d /sys/class/typec/port0 ]; then
                not_attached_boot_polls=$((not_attached_boot_polls + 1))
                if [ "$not_attached_boot_polls" -ge 5 ]; then
                    boot_phy_reinit_done=1
                    if [ -w /sys/bus/platform/drivers/dwc3-qcom/unbind ]; then
                        log "one-shot post-boot dwc3-qcom PHY re-init ($UDC_NAME)"
                        printf '\n' > "$G/UDC" 2>/dev/null || true
                        sleep 0.4
                        echo a600000.usb > /sys/bus/platform/drivers/dwc3-qcom/unbind 2>/dev/null || true
                        sleep 0.3
                        echo a600000.usb > /sys/bus/platform/drivers/dwc3-qcom/bind 2>/dev/null || true
                        i=0
                        while [ "$i" -lt 25 ]; do
                            [ -e "/sys/class/udc/a600000.usb/state" ] && break
                            i=$((i + 1))
                            sleep 0.1
                        done
                        discover_udc || true
                        wait_ffs_ready && bind_gadget_clean || true
                        wait_configured || true
                    fi
                fi
            fi
        fi
    elif [ "$state" = "default" ] || [ "$state" = "addressed" ]; then
        # Host attached but enumeration has not completed (e.g., Windows EUD 05C6:9501 DevAddr=2 collision).
        # Wait past Windows usbhub3's ~21s enumeration timeout, perform at most MAX_RECOVERY_ATTEMPTS
        # clean soft-rebinds (NEVER switch role to host against an upstream PC/EUD hub!), then stay quiet.
        if [ "$recovery_exhausted" -eq 0 ]; then
            unconfigured_polls=$((unconfigured_polls + 1))
            if [ "$unconfigured_polls" -ge 25 ]; then
                if [ "$recovery_attempts" -lt "$MAX_RECOVERY_ATTEMPTS" ]; then
                    recovery_attempts=$((recovery_attempts + 1))
                    log "UDC ($UDC_NAME) stalled in state='$state' for ${unconfigured_polls}s; clean soft-rebind attempt ${recovery_attempts}/${MAX_RECOVERY_ATTEMPTS} (no host role switch)"
                    printf '\n' > "$G/UDC" 2>/dev/null || true
                    sleep 1.5
                    systemctl restart adbd.service 2>/dev/null || true
                    if wait_ffs_ready && bind_gadget_clean; then
                        if wait_configured; then
                            log "soft-rebind succeeded: UDC ($UDC_NAME) configured"
                            recovery_attempts=0
                            recovery_exhausted=0
                        fi
                    fi
                else
                    log "UDC ($UDC_NAME) still in state='$state' after ${MAX_RECOVERY_ATTEMPTS} soft-rebind(s); stopping retries to prevent host error popup storm (replug USB cable or resolve EUD 05C6:9501 address collision)"
                    recovery_exhausted=1
                fi
                unconfigured_polls=0
            fi
        fi
    else
        unconfigured_polls=0
    fi

    sleep 1
done

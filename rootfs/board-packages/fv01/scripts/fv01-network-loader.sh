#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV01 PCIe1 TC956x + QCA8337 DSA Network & Renesas USB3 Bring-Up Loader
set -eu

case "$(uname -r)" in
    5.4.*)
        exit 0
        ;;
esac

KREL="$(uname -r)"
MODDIR="/lib/modules/$KREL"

find_tc956x_fn() {
    want_fn="$1"
    for d in /sys/bus/pci/devices/*."$want_fn"; do
        [ -f "$d/vendor" ] && [ -f "$d/device" ] || continue
        ven=$(cat "$d/vendor" 2>/dev/null || true)
        dev=$(cat "$d/device" 2>/dev/null || true)
        if [ "$ven" = "0x1179" ] && [ "$dev" = "0x0220" ]; then
            printf '%s\n' "$d"
            return 0
        fi
    done
    return 1
}

# Ensure M.2 NVMe slot GPIO2 (wwan_disable / PWRDIS) is LOW so NVMe SSDs remain enabled.
if [ -w /sys/devices/platform/m2-power-ctrl/wwan_disable ]; then
    echo 0 > /sys/devices/platform/m2-power-ctrl/wwan_disable || true
fi

if [ -f "$MODDIR/modules.dep" ]; then
    if [ ! -d /sys/bus/platform/drivers/fv01-pcie-power ] && [ ! -d /sys/module/fv01_pcie_power ]; then
        modprobe fv01_pcie_power 2>/dev/null || true
    fi

    TC_PF0=""
    for attempt in $(seq 1 60); do
        if TC_PF0=$(find_tc956x_fn 0); then
            break
        fi
        sleep 0.25
    done

    if TC_PF1=$(find_tc956x_fn 1); then
        if [ -w "$TC_PF1/driver_override" ] && [ ! -L "$TC_PF1/driver" ]; then
            printf 'fv01-unbound\n' > "$TC_PF1/driver_override" || true
        fi
    fi

    if [ -n "$TC_PF0" ] && [ -d "$TC_PF0" ]; then
        modprobe ledtrig_netdev 2>/dev/null || true
        modprobe qca83xx 2>/dev/null || true
        modprobe tag_qca 2>/dev/null || true
        modprobe tc956x_pcie_eth 2>/dev/null || true
        modprobe qca8k 2>/dev/null || true
    fi
fi

if [ -x /usr/local/sbin/qcom-fv-factory-id ]; then
    for wif in /sys/class/net/wlan*; do
        [ -d "$wif" ] && /usr/local/sbin/qcom-fv-factory-id apply-net "$(basename "$wif")" || true
    done
fi

# Wait for all qca8k DSA user ports swp1..swp4 to finish registering before configuring LEDs
for attempt in $(seq 1 30); do
    [ -d /sys/class/net/swp4 ] && break
    sleep 0.2
done

if [ -x /usr/local/sbin/qcom-fv-factory-id ]; then
    for port in eth0 swp1 swp2 swp3 swp4; do
        [ -d "/sys/class/net/$port" ] && /usr/local/sbin/qcom-fv-factory-id apply-net "$port" || true
    done
fi

for port in eth0 swp1 swp2 swp3 swp4; do
    [ ! -d "/sys/class/net/$port" ] || ip link set dev "$port" up || true
done

# Configure QCA8337 RJ45 LEDs in hardware-offloaded netdev mode (zero CPU overhead):
#   - Right green LED (led@1): steady ON on 10/100/1000 Mbps link
#   - Left amber LED  (led@0): blink on TX/RX activity
modprobe ledtrig_netdev 2>/dev/null || true
for led in /sys/class/leds/qca8k-*:green:*; do
    [ -d "$led" ] || continue
    echo none > "$led/trigger" 2>/dev/null || true
    echo netdev > "$led/trigger" 2>/dev/null || continue
    echo 0 > "$led/tx" 2>/dev/null || true
    echo 0 > "$led/rx" 2>/dev/null || true
    echo 0 > "$led/full_duplex" 2>/dev/null || true
    echo 0 > "$led/half_duplex" 2>/dev/null || true
    echo 1 > "$led/link_10" 2>/dev/null || true
    echo 1 > "$led/link_100" 2>/dev/null || true
    echo 1 > "$led/link_1000" 2>/dev/null || true
done
for led in /sys/class/leds/qca8k-*:amber:*; do
    [ -d "$led" ] || continue
    echo none > "$led/trigger" 2>/dev/null || true
    echo netdev > "$led/trigger" 2>/dev/null || continue
    echo 0 > "$led/link_10" 2>/dev/null || true
    echo 0 > "$led/link_100" 2>/dev/null || true
    echo 0 > "$led/link_1000" 2>/dev/null || true
    echo 0 > "$led/full_duplex" 2>/dev/null || true
    echo 0 > "$led/half_duplex" 2>/dev/null || true
    echo 1 > "$led/tx" 2>/dev/null || true
    echo 1 > "$led/rx" 2>/dev/null || true
done

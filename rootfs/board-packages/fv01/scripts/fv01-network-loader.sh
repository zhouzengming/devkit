#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV01 PCIe1 TC956x + QCA8337 DSA Network & Renesas USB3 Bring-Up Loader
# Supports standard in-tree /lib/modules/$(uname -r) modules (7.3.1-fv01+)
# while preserving fallback compatibility for legacy 7.3.1-fv01-wip builds.
set -eu

KREL="$(uname -r)"
MODDIR="/lib/modules/$KREL"

# Ensure M.2 NVMe slot GPIO2 (wwan_disable / PWRDIS) is LOW so NVMe SSDs remain enabled.
if [ -w /sys/devices/platform/m2-power-ctrl/wwan_disable ]; then
    echo 0 > /sys/devices/platform/m2-power-ctrl/wwan_disable || true
fi

if [ -f "$MODDIR/modules.dep" ] && grep -q "tc956x_pcie_eth" "$MODDIR/modules.dep"; then
    if [ ! -d /sys/bus/platform/drivers/fv01-pcie-power ] && [ ! -d /sys/module/fv01_pcie_power ]; then
        modprobe fv01_pcie_power 2>/dev/null || insmod /data/fv01-build/network-dsa-v23-20261108/fv01_pcie_power.ko
    fi

    for attempt in $(seq 1 60); do
        [ -d /sys/bus/pci/devices/0001:05:00.0 ] && break
        sleep 0.25
    done
    [ -d /sys/bus/pci/devices/0001:05:00.0 ]

    if [ -w /sys/bus/pci/devices/0001:05:00.1/driver_override ] && [ ! -L /sys/bus/pci/devices/0001:05:00.1/driver ]; then
        printf 'fv01-unbound\n' > /sys/bus/pci/devices/0001:05:00.1/driver_override || true
    fi

    modprobe ledtrig_netdev 2>/dev/null || true
    modprobe qca83xx
    modprobe tag_qca
    modprobe tc956x_pcie_eth
    modprobe qca8k
else
    ROOT=/data/fv01-build
    BASE="$ROOT/network-dsa-v23-20261108"
    RUN="$ROOT/network-dsa-v25-20261108"

    if [ ! -d /sys/module/fv01_pcie_power ]; then
        insmod "$BASE/fv01_pcie_power.ko"
    fi
    for attempt in $(seq 1 60); do
        [ -d /sys/bus/pci/devices/0001:05:00.0 ] && break
        sleep 0.25
    done
    [ -d /sys/bus/pci/devices/0001:05:00.0 ]
    sleep 0.5

    printf 'fv01-unbound\n' > /sys/bus/pci/devices/0001:05:00.1/driver_override
    modprobe ledtrig_netdev 2>/dev/null || true
    modprobe -d "$BASE/modules" qca83xx
    modprobe -d "$BASE/modules" tag_qca
    if [ ! -d /sys/module/tc956x_pcie_eth ]; then
        insmod "$RUN/tc956x_pcie_eth.ko" tc956x_eth_ports_bdf=0x500 \
            macX_interface=4 portX_c45_state=0 portX_mdc=8 portX_phyaddr=0 \
            macX_link_down_macrst=0
    fi
    modprobe -d "$BASE/modules" qca8k
fi

# Wait for all qca8k DSA user ports swp1..swp5 to finish registering before configuring LEDs
for attempt in $(seq 1 30); do
    [ -d /sys/class/net/swp5 ] && break
    sleep 0.2
done

for port in eth0 swp1 swp2 swp3 swp4 swp5; do
    [ ! -d "/sys/class/net/$port" ] || ip link set dev "$port" up || true
done

# Configure QCA8337 RJ45 LEDs in hardware-offloaded netdev mode (zero CPU overhead):
#   - Right green LED (led@1): steady ON on 10/100/1000 Mbps link
#   - Left amber LED  (led@0): blink on TX/RX activity
# Cycle none -> netdev after swp1..swp5 are registered so hw_control_get_device()
# deterministically binds each LED to its registered netdev with offloaded=1.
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

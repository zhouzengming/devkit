#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV04 PCIe1 TC956x + QCA8337 4x GbE DSA Network, RJ45 LEDs & Renesas USB3 Loader
# Guarded to activate only on mainline kernels (7.x+) so factory 5.15.x remains untouched.
set -eu

case "$(uname -r)" in
    5.15.*)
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

# Apply mainline DSA conduit/USB Gadget NetworkManager policy transiently in /run
# so dual-kernel factory 5.15.* (where eth0 is WAN rather than DSA conduit) stays managed.
if [ ! -f /etc/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf ]; then
    mkdir -p /run/NetworkManager/conf.d
    cat > /run/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf << 'EOF'
[keyfile]
unmanaged-devices=interface-name:usb0;interface-name:eth0

[device-qcom-fv-dsa]
match-device=interface-name:swp*
managed=1

[connectivity]
enabled=false
uri=
interval=0
EOF
fi

# Load mainline-only modular consumers & bring up WCN7850 Bluetooth UART (serial0-0)
if [ -f "$MODDIR/modules.dep" ]; then
    for mod in pwrseq_qcom_wcn qcom_q6v5_pas ath12k ath12k_wifi7 leds_qcom_lpg spidev btqca hci_uart; do
        modprobe "$mod" 2>/dev/null || true
    done
fi
if [ -x /usr/local/sbin/qcom-fv-factory-id ]; then
    for wif in /sys/class/net/wlan*; do
        [ -d "$wif" ] && /usr/local/sbin/qcom-fv-factory-id apply-net "$(basename "$wif")" || true
    done
fi
# Reload signed regulatory.db after UFS rootfs mount (built-in cfg80211 runs before rootfs mount under skip_initramfs)
if [ -f /lib/firmware/regulatory.db ] && [ -x /usr/sbin/iw ]; then
    /usr/sbin/iw reg reload 2>/dev/null || true
fi
if [ -f /bt_firmware/image/hmtbtfw20.tlv ] && [ -e /sys/bus/serial/devices/serial0-0 ]; then
    if dmesg | grep -q "Direct firmware load for qca/hmtbtfw20.tlv failed"; then
        printf 'serial0-0' > /sys/bus/serial/drivers/hci_uart_qca/unbind 2>/dev/null || true
        sleep 0.3
        printf 'serial0-0' > /sys/bus/serial/drivers/hci_uart_qca/bind 2>/dev/null || true
    fi
fi

# Wait up to 15s for PCIe1 to enumerate Toshiba TC956x MAC0 (0x1179:0x0220 fn 0) on any bus
TC_PF0=""
for attempt in $(seq 1 60); do
    if TC_PF0=$(find_tc956x_fn 0); then
        break
    fi
    sleep 0.25
done

# Unbind unused TC956x MAC1 (fn 1) dynamically so only MAC0 binds as DSA conduit
if TC_PF1=$(find_tc956x_fn 1); then
    if [ -w "$TC_PF1/driver_override" ] && [ ! -L "$TC_PF1/driver" ]; then
        printf 'fv04-unbound\n' > "$TC_PF1/driver_override" || true
    fi
fi

if [ -f "$MODDIR/modules.dep" ]; then
    modprobe xhci_pci_renesas 2>/dev/null || true
    modprobe xhci_pci 2>/dev/null || true
    if [ -n "$TC_PF0" ] && [ -d "$TC_PF0" ]; then
        modprobe ledtrig_netdev 2>/dev/null || true
        modprobe qca83xx 2>/dev/null || true
        modprobe tag_qca 2>/dev/null || true
        modprobe tc956x_pcie_eth 2>/dev/null || true
        modprobe qca8k 2>/dev/null || true
    fi
fi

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

# Ensure FV04 status green LED brightness=1 when standalone qcom-fv-status-led.service is not used
if ! systemctl is-enabled --quiet qcom-fv-status-led.service 2>/dev/null; then
    for attempt in $(seq 1 20); do
        [ -w /sys/class/leds/green/brightness ] && break
        sleep 0.1
    done
    if [ -w /sys/class/leds/green/brightness ]; then
        echo 1 > /sys/class/leds/green/brightness 2>/dev/null || true
    fi
fi

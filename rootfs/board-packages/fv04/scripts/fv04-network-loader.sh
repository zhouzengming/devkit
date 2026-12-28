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

# Detect the highest-numbered little CPU in policy0 (pinned 25 kHz pwm-gpio fan
# core, e.g. CPU2 on 6/8-core QCS8550) and run network bring-up + unbound
# power-efficient workqueues (phylib 1 Hz phy_state_machine) off that core.
detect_pwm_fan_cpu() {
    pwm_cpu=""
    if [ -r /proc/timer_list ]; then
        for _t in 1 2 3 4 5; do
            pwm_cpu="$(awk '/^cpu: [0-9]+/{c=$2} /pwm_gpio_timer/{print c; exit}' /proc/timer_list 2>/dev/null || true)"
            [ -n "$pwm_cpu" ] && break
        done
    fi
    if [ -z "$pwm_cpu" ] && [ -r /sys/devices/system/cpu/cpufreq/policy0/related_cpus ]; then
        for c in $(cat /sys/devices/system/cpu/cpufreq/policy0/related_cpus 2>/dev/null || true); do
            [ -r "/sys/devices/system/cpu/cpu$c/online" ] && [ "$(cat "/sys/devices/system/cpu/cpu$c/online" 2>/dev/null || echo 1)" = "0" ] && continue
            pwm_cpu="$c"
        done
    fi
    printf '%s\n' "${pwm_cpu:-2}"
}

PWM_FAN_CPU="$(detect_pwm_fan_cpu)"
if [ "${FV04_NET_AFFINITY_SET:-0}" != "1" ] && command -v taskset >/dev/null 2>&1; then
    NON_PWM_CPUS=""
    for cd in /sys/devices/system/cpu/cpu[0-9]*; do
        [ -d "$cd" ] || continue
        cn="${cd#/sys/devices/system/cpu/cpu}"
        [ "$cn" = "$PWM_FAN_CPU" ] && continue
        if [ -r "$cd/online" ] && [ "$(cat "$cd/online" 2>/dev/null || echo 1)" = "0" ]; then
            continue
        fi
        NON_PWM_CPUS="${NON_PWM_CPUS:+$NON_PWM_CPUS,}$cn"
    done
    if [ -n "$NON_PWM_CPUS" ]; then
        export FV04_NET_AFFINITY_SET=1
        exec taskset -c "$NON_PWM_CPUS" "$0" "$@"
    fi
fi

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

dt_node_is_enabled() {
    node="$1"
    [ -d "$node" ] || return 1
    if [ -r "$node/status" ]; then
        st=$(tr -d '\0\r\n ' < "$node/status" 2>/dev/null || true)
        [ -z "$st" ] || [ "$st" = "okay" ] || [ "$st" = "ok" ]
        return $?
    fi
    return 0
}

dt_has_dsa_switch() {
    pf0="$1"
    [ -n "$pf0" ] && [ -d "$pf0/of_node" ] || return 1
    for sw in "$pf0"/of_node/mdio*/*@*; do
        [ -d "$sw" ] || continue
        if [ -r "$sw/compatible" ] && tr '\0' '\n' < "$sw/compatible" 2>/dev/null | grep -Eq 'qca8337|qca8k|dsa'; then
            dt_node_is_enabled "$sw" && return 0
        fi
    done
    return 1
}

tc956x_fn1_is_active_in_dt() {
    pf1="$1"
    [ -n "$pf1" ] && dt_node_is_enabled "$pf1/of_node" || return 1
    [ -e "$pf1/of_node/phy-handle" ] || [ -d "$pf1/of_node/fixed-link" ] || [ -d "$pf1/of_node/mdio" ]
}

sync_nm_dsa_conduit_policy() {
    mkdir -p /run/NetworkManager/conf.d
    has_dsa_conduit=0
    conduit_if="eth0"
    for netd in /sys/class/net/eth* /sys/class/net/en*; do
        [ -d "$netd" ] || continue
        ifn=$(basename "$netd")
        for up in "$netd"/upper_swp*; do
            if [ -e "$up" ]; then
                has_dsa_conduit=1
                conduit_if="$ifn"
                break 2
            fi
        done
        if [ -d "$netd/dsa" ]; then
            has_dsa_conduit=1
            conduit_if="$ifn"
            break
        fi
    done

    if [ "$has_dsa_conduit" -eq 0 ] && [ "${1:-0}" -eq 1 ]; then
        has_dsa_conduit=1
    fi

    nm_changed=0
    if [ "$has_dsa_conduit" -eq 1 ]; then
        cat > /run/NetworkManager/conf.d/95-qcom-fv-dsa-conduit.conf << EOF
[keyfile]
unmanaged-devices=interface-name:${conduit_if}

[device-qcom-fv-dsa-conduit]
match-device=interface-name:${conduit_if}
managed=0

[device-qcom-fv-dsa]
match-device=interface-name:swp*
managed=1
EOF
        nm_changed=1
    elif [ -f /run/NetworkManager/conf.d/95-qcom-fv-dsa-conduit.conf ]; then
        rm -f /run/NetworkManager/conf.d/95-qcom-fv-dsa-conduit.conf
        nm_changed=1
    fi
    rm -f /run/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf

    if [ ! -f /etc/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf ]; then
        cat > /run/NetworkManager/conf.d/90-qcom-fv-base.conf << 'EOF'
[device-qcom-fv-usb0]
match-device=interface-name:usb0
managed=0

[device-fv-ap]
match-device=interface-name:ap*
managed=0

[device-qcom-fv-dsa]
match-device=interface-name:swp*
managed=1

[connection-qcom-fv-dsa]
match-device=interface-name:swp*
ethernet.cloned-mac-address=preserve
ipv4.dhcp-client-id=mac
ipv6.dhcp-duid=ll

[connectivity]
enabled=false
uri=
interval=0
EOF
        nm_changed=1
    fi

    if [ "$has_dsa_conduit" -eq 1 ] && [ -w "/proc/sys/net/ipv6/conf/$conduit_if/disable_ipv6" ]; then
        echo 1 > "/proc/sys/net/ipv6/conf/$conduit_if/disable_ipv6" 2>/dev/null || true
    fi

    if [ -x /usr/bin/nmcli ] && systemctl is-active --quiet NetworkManager.service 2>/dev/null; then
        if [ "$nm_changed" -eq 1 ]; then
            /usr/bin/nmcli general reload conf >/dev/null 2>&1 || true
        fi
        if [ "$has_dsa_conduit" -eq 1 ] && [ -d "/sys/class/net/$conduit_if" ]; then
            /usr/bin/nmcli dev set "$conduit_if" managed no >/dev/null 2>&1 || true
            ip link set dev "$conduit_if" up 2>/dev/null || true
        fi
    fi
}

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

# Unbind TC956x MAC1 (fn 1) ONLY when DT does not declare an active second PHY/link on fn 1
if TC_PF1=$(find_tc956x_fn 1); then
    if ! tc956x_fn1_is_active_in_dt "$TC_PF1"; then
        if [ -w "$TC_PF1/driver_override" ] && [ ! -L "$TC_PF1/driver" ]; then
            printf 'fv04-unbound\n' > "$TC_PF1/driver_override" || true
        fi
    fi
fi

HAS_DSA=0
if dt_has_dsa_switch "$TC_PF0"; then
    HAS_DSA=1
    sync_nm_dsa_conduit_policy 1
fi

if [ -f "$MODDIR/modules.dep" ]; then
    modprobe xhci_pci_renesas 2>/dev/null || true
    modprobe xhci_pci 2>/dev/null || true
    if [ -n "$TC_PF0" ] && [ -d "$TC_PF0" ]; then
        modprobe ledtrig_netdev 2>/dev/null || true
        if [ "$HAS_DSA" -eq 1 ]; then
            modprobe qca83xx 2>/dev/null || true
            modprobe tag_qca 2>/dev/null || true
        fi
        modprobe tc956x_pcie_eth 2>/dev/null || true
        if [ "$HAS_DSA" -eq 1 ]; then
            modprobe qca8k 2>/dev/null || true
        fi
    fi
fi

if [ "$HAS_DSA" -eq 1 ]; then
    for attempt in $(seq 1 30); do
        [ -d /sys/class/net/swp1 ] && break
        sleep 0.2
    done
fi

sync_nm_dsa_conduit_policy

for netp in /sys/class/net/eth* /sys/class/net/en* /sys/class/net/swp*; do
    [ -d "$netp" ] || continue
    port="$(basename "$netp")"
    if [ -x /usr/local/sbin/qcom-fv-factory-id ]; then
        /usr/local/sbin/qcom-fv-factory-id apply-net "$port" || true
    fi
    ip link set dev "$port" up || true
done

# Exclude the pinned 25 kHz pwm-gpio little core (PWM_FAN_CPU) from unbound /
# power-efficient workqueues (phylib 1 Hz phy_state_machine) and steer high-rate
# PCIe/USB/UFS/RPMh IRQs onto the remaining little cores so NO_HZ timer
# migration never funnels 1 Hz MDIO polling onto the software-PWM core.
PWM_FAN_CPU="$(detect_pwm_fan_cpu)"
WQ_HEX_MASK="$(awk -v excl="$PWM_FAN_CPU" '
    function bitval(b,    v, k) {
        v = 1;
        for (k = 0; k < b; k++) v *= 2;
        return v;
    }
    BEGIN { mask = 0 }
    {
        n = split($0, parts, ",");
        for (i = 1; i <= n; i++) {
            if (parts[i] ~ /-/) {
                split(parts[i], r, "-");
                for (c = r[1] + 0; c <= r[2] + 0; c++)
                    if (c != excl + 0 && c < 32) mask += bitval(c);
            } else if (parts[i] != "") {
                c = parts[i] + 0;
                if (c != excl + 0 && c < 32) mask += bitval(c);
            }
        }
    }
    END { if (mask > 0) printf "%x\n", mask }
' /sys/devices/system/cpu/possible 2>/dev/null || true)"
if [ -n "$WQ_HEX_MASK" ]; then
    for wqf in /sys/devices/virtual/workqueue/cpumask /sys/bus/workqueue/devices/*/cpumask; do
        [ -w "$wqf" ] && printf '%s\n' "$WQ_HEX_MASK" > "$wqf" 2>/dev/null || true
    done
fi

SIB_CPUS=""
if [ -r /sys/devices/system/cpu/cpufreq/policy0/related_cpus ]; then
    for c in $(cat /sys/devices/system/cpu/cpufreq/policy0/related_cpus 2>/dev/null || true); do
        [ "$c" != "$PWM_FAN_CPU" ] && SIB_CPUS="${SIB_CPUS:+$SIB_CPUS,}$c"
    done
fi
if [ -z "$SIB_CPUS" ]; then
    for c in 0 1; do
        [ "$c" != "$PWM_FAN_CPU" ] && [ -d "/sys/devices/system/cpu/cpu$c" ] && SIB_CPUS="${SIB_CPUS:+$SIB_CPUS,}$c"
    done
fi
if [ -n "$SIB_CPUS" ]; then
    for act in /proc/irq/*/eth* /proc/irq/*/*tc956x* /proc/irq/*/dwc3* /proc/irq/*/ufshcd* /proc/irq/*/apps_rsc*; do
        [ -e "$act" ] || continue
        irqd="$(dirname "$act")"
        if [ -w "$irqd/smp_affinity_list" ]; then
            printf '%s\n' "$SIB_CPUS" > "$irqd/smp_affinity_list" 2>/dev/null || true
        fi
    done
fi

sync_nm_dsa_conduit_policy
if [ -x /usr/local/sbin/qcom-fv-dsa-policy-route ]; then
    /usr/local/sbin/qcom-fv-dsa-policy-route || true
fi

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

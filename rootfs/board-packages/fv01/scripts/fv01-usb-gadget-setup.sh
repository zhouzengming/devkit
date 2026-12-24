#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV01 Type-C USB ConfigFS Composite Gadget: CDC-NCM (usb0) + FunctionFS ADB (ffs.adb) + CDC-ACM (ttyGS0)
set -eu

mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config

# Prevent USB controller/PHY runtime autosuspend from dropping ADB/NCM/ACM sessions
for pwr in /sys/class/udc/*/device/power/control \
           /sys/bus/platform/devices/a600000.usb/power/control \
           /sys/bus/platform/devices/88e3000.phy/power/control \
           /sys/bus/platform/devices/88e8000.phy/power/control; do
    [ -w "$pwr" ] && printf 'on\n' > "$pwr" 2>/dev/null || true
done

G=/sys/kernel/config/usb_gadget/g1
mkdir -p "$G"

if [ -n "$(cat "$G/UDC" 2>/dev/null || true)" ]; then
    printf '\n' > "$G/UDC" 2>/dev/null || true
    sleep 0.5
fi

# Never unbind dwc3-qcom (a600000.usb) from userspace: phy-qcom-snps-femto-v2
# and dwc3-qcom release ADSP BC1.2 UTMI overrides in-place without gating
# 88e3000.phy cfg_ahb_clk (which causes a CNOC NOC_ERROR hard reset if ADSP
# charger_pd accesses 0x088e3000 during cold boot) or breaking pmic_glink UCSI
# usb_role_switch / orientation device links.

# Match gadget bcdUSB / max_speed to the active UDC capability.
# Under SuperSpeed UDC (USB 3.2 Gen 1), Linux composite.c automatically sets
# bcdUSB=0x0320 on SuperSpeed links and 0x0210 (BOS-capable) on High-Speed cables.
UDC_MAX_SPEED="high-speed"
for udc_spd in /sys/class/udc/*/maximum_speed; do
    if [ -r "$udc_spd" ]; then
        UDC_MAX_SPEED=$(cat "$udc_spd" 2>/dev/null || echo "high-speed")
        break
    fi
done

case "$UDC_MAX_SPEED" in
    super-speed*) GADGET_BCD_USB=0x0210 ;;
    *)            GADGET_BCD_USB=0x0200 ;;
esac

# Linux Foundation Multifunction Composite Gadget (IAD: 0xEF / 0x02 / 0x01)
echo 0x1d6b            > "$G/idVendor"
echo 0x0104            > "$G/idProduct"
echo "$GADGET_BCD_USB" > "$G/bcdUSB"
echo 0x0101            > "$G/bcdDevice"
echo 0xEF              > "$G/bDeviceClass"
echo 0x02              > "$G/bDeviceSubClass"
echo 0x01              > "$G/bDeviceProtocol"

if [ -w "$G/max_speed" ]; then
    echo "$UDC_MAX_SPEED" > "$G/max_speed" 2>/dev/null || true
fi

mkdir -p "$G/strings/0x409"
SERIAL=""
SOC_SN=""
if [ -r /sys/devices/soc0/serial_number ]; then
    SOC_SN=$(tr -d '\0\r\n ' < /sys/devices/soc0/serial_number 2>/dev/null || true)
fi
if [ -r /proc/device-tree/serial-number ]; then
    SERIAL=$(tr -d '\0\r\n ' < /proc/device-tree/serial-number 2>/dev/null || true)
fi
# Derive unique USB serial from per-chip SMEM serial_number when U-Boot passes a generic board serial#
if [ -n "$SOC_SN" ] && { [ -z "$SERIAL" ] || [ "$SERIAL" = "fv01-dev" ] || [ "$SERIAL" = "fv01qcs6490" ]; }; then
    SERIAL=$(printf '%08x' "$SOC_SN" 2>/dev/null || true)
fi
[ -n "$SERIAL" ] || SERIAL="fv01qcs6490"
if [ -r /proc/cmdline ]; then
    for tok in $(cat /proc/cmdline); do
        case "$tok" in
            androidboot.serialno=*) SERIAL="${tok#androidboot.serialno=}" ;;
        esac
    done
fi
USB_MFG=""
USB_PROD=""
if [ -r /sys/class/dmi/id/sys_vendor ]; then
    USB_MFG=$(tr -d '\0\r\n' < /sys/class/dmi/id/sys_vendor 2>/dev/null || true)
fi
if [ -r /proc/device-tree/model ]; then
    USB_PROD=$(tr -d '\0\r\n' < /proc/device-tree/model 2>/dev/null || true)
fi
if [ -z "$USB_PROD" ] && [ -r /sys/devices/soc0/machine ]; then
    USB_PROD="Qualcomm $(tr -d '\0\r\n' < /sys/devices/soc0/machine 2>/dev/null || true)"
fi
[ -n "$USB_MFG" ] || USB_MFG="Qualcomm"
[ -n "$USB_PROD" ] || USB_PROD="QCS6490"
echo "$USB_MFG" > "$G/strings/0x409/manufacturer"
echo "${USB_PROD} Ubuntu (NCM+ADB+ACM)" > "$G/strings/0x409/product"
echo "$SERIAL" > "$G/strings/0x409/serialnumber"

mkdir -p "$G/configs/c.1/strings/0x409"
echo "CDC-NCM + ADB + CDC-ACM" > "$G/configs/c.1/strings/0x409/configuration"
echo 500 > "$G/configs/c.1/MaxPower"

mkdir -p "$G/functions/ncm.usb0"
# Deterministic 32-bit SoC-serial locally-administered MACs prevent host adapter collisions
if [ ! -L "$G/configs/c.1/f1" ]; then
    if [ -n "$SOC_SN" ]; then
        HEX8=$(printf '%08x' "$SOC_SN" 2>/dev/null || true)
    else
        HEX8=$(printf '%s' "$SERIAL" | tr -cd '0-9a-fA-F' | tr 'A-F' 'a-f' | cut -c1-8)
    fi
    while [ "${#HEX8}" -lt 8 ]; do HEX8="0${HEX8}"; done
    HEX8=$(printf '%s' "$HEX8" | cut -c1-8)
    B1=$(printf '%s' "$HEX8" | cut -c1-2)
    B2=$(printf '%s' "$HEX8" | cut -c3-4)
    B3=$(printf '%s' "$HEX8" | cut -c5-6)
    B4=$(printf '%s' "$HEX8" | cut -c7-8)
    echo "02:64:${B1}:${B2}:${B3}:${B4}" > "$G/functions/ncm.usb0/dev_addr" 2>/dev/null || true
    echo "06:64:${B1}:${B2}:${B3}:${B4}" > "$G/functions/ncm.usb0/host_addr" 2>/dev/null || true
fi

mkdir -p "$G/functions/ffs.adb"
mkdir -p "$G/functions/acm.gs0"

rm -f "$G/configs/c.1/f1" "$G/configs/c.1/f2" "$G/configs/c.1/f3"
ln -s "$G/functions/ncm.usb0" "$G/configs/c.1/f1"
ln -s "$G/functions/ffs.adb"  "$G/configs/c.1/f2"
ln -s "$G/functions/acm.gs0"  "$G/configs/c.1/f3"

mkdir -p /dev/usb-ffs/adb
mountpoint -q /dev/usb-ffs/adb || mount -t functionfs adb /dev/usb-ffs/adb

if [ -d /sys/class/net/usb0 ]; then
    ip addr replace 172.16.42.1/24 dev usb0 || true
    ip link set dev usb0 up || true
fi
mkdir -p /var/lib/misc
sync

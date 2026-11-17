#!/bin/sh
set -eu

G=/sys/kernel/config/usb_gadget/g1
[ -d "$G" ] || {
    echo "FV01 ConfigFS gadget g1 not found" >&2
    exit 1
}

if [ -n "$(cat "$G/UDC" 2>/dev/null || true)" ]; then
    printf '\n' > "$G/UDC" 2>/dev/null || true
    sleep 1
fi

mkdir -p "$G/strings/0x409" "$G/configs/c.1/strings/0x409"
[ -d "$G/functions/ffs.diag" ] && [ -d "$G/functions/ffs.adb" ]

if [ -w "$G/max_speed" ]; then
    echo super-speed > "$G/max_speed" 2>/dev/null || true
fi
echo 0x05c6 > "$G/idVendor"
echo 0x901d > "$G/idProduct"
echo 0x0200 > "$G/bcdUSB"
echo 0x0100 > "$G/bcdDevice"
echo 0x00 > "$G/bDeviceClass"
echo 0x00 > "$G/bDeviceSubClass"
echo 0x00 > "$G/bDeviceProtocol"
echo QCOM > "$G/strings/0x409/manufacturer"
echo "QCS6490 ADB" > "$G/strings/0x409/product"
echo fv01-dev > "$G/strings/0x409/serialnumber"
echo "ADB" > "$G/configs/c.1/strings/0x409/configuration"
echo 500 > "$G/configs/c.1/MaxPower"

links_ok=0
if [ "$(readlink "$G/configs/c.1/f1" 2>/dev/null || true)" = "../../../../usb_gadget/g1/functions/ffs.diag" ] &&
   [ "$(readlink "$G/configs/c.1/f2" 2>/dev/null || true)" = "../../../../usb_gadget/g1/functions/ffs.adb" ]; then
    links_ok=1
fi

if [ "$links_ok" -eq 0 ]; then
    for link in "$G/configs/c.1"/*; do
        [ -L "$link" ] || continue
        target=$(readlink "$link")
        case "$target" in
            */functions/ffs.diag|*/functions/ffs.adb) rm -f "$link" ;;
        esac
    done
    ln -s "$G/functions/ffs.diag" "$G/configs/c.1/f1"
    ln -s "$G/functions/ffs.adb" "$G/configs/c.1/f2"
fi

sync

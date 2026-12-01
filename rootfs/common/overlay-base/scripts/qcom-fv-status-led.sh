#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Qualcomm FV01 / FV04 Boot Status LED Sequence:
#   1. Breathe white (R+G+B synchronized) 3 complete cycles (~6.7s)
#   2. Settle at steady dim green (green/brightness = 1, red = 0, blue = 0)
#   3. Turn off all channels cleanly on shutdown
set -eu

MODE="${1:-start}"

if [ "$MODE" = "stop" ]; then
    for c in red green blue; do
        [ -w "/sys/class/leds/$c/brightness" ] && echo 0 > "/sys/class/leds/$c/brightness" 2>/dev/null || true
    done
    exit 0
fi

modprobe leds_qcom_lpg 2>/dev/null || true

# Wait up to 5s for PMIC LPG tri-LED sysfs nodes (PM8350C on FV01, PM8550B on FV04)
i=0
while [ "$i" -lt 50 ]; do
    if [ -w /sys/class/leds/red/breath ] && [ -w /sys/class/leds/green/breath ] && [ -w /sys/class/leds/blue/breath ]; then
        break
    fi
    i=$((i + 1))
    sleep 0.1
done

[ -w /sys/class/leds/green/brightness ] || exit 0

echo 0 > /sys/class/leds/red/brightness
echo 0 > /sys/class/leds/green/brightness
echo 0 > /sys/class/leds/blue/brightness

# Trigger 3 synchronized white breath cycles (falls back to 6.2s sleep if kernel only accepts 0/1)
if (echo 3 > /sys/class/leds/red/breath && echo 3 > /sys/class/leds/green/breath && echo 3 > /sys/class/leds/blue/breath) 2>/dev/null; then
    t=0
    while [ "$t" -lt 180 ]; do
        rb=$(cat /sys/class/leds/red/breath 2>/dev/null || echo 0)
        gb=$(cat /sys/class/leds/green/breath 2>/dev/null || echo 0)
        bb=$(cat /sys/class/leds/blue/breath 2>/dev/null || echo 0)
        if [ "$rb" = "0" ] && [ "$gb" = "0" ] && [ "$bb" = "0" ]; then
            break
        fi
        t=$((t + 1))
        sleep 0.05
    done
else
    echo 1 > /sys/class/leds/red/breath
    echo 1 > /sys/class/leds/green/breath
    echo 1 > /sys/class/leds/blue/breath
    sleep 6.2
fi

echo 0 > /sys/class/leds/red/brightness
echo 0 > /sys/class/leds/blue/brightness
echo 1 > /sys/class/leds/green/brightness

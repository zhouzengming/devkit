#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# FV04 UART-less Boot Diagnostics & pstore Crash Log Archiver
# Captures early dmesg, /sys/fs/pstore/*, PCIe/USB/network/thermal/remoteproc state
# to persistent UFS storage (/var/log/fv04-mainline-boot/) on every boot.
set -u

STAMP="$(date +%Y%m%d-%H%M%S 2>/dev/null || echo unknown)"
KREL="$(uname -r)"
OUTDIR="/var/log/fv04-mainline-boot/${STAMP}-${KREL}"
mkdir -p "$OUTDIR"

mountpoint -q /sys/fs/pstore || mount -t pstore pstore /sys/fs/pstore 2>/dev/null || true
if [ -d /sys/fs/pstore ]; then
    mkdir -p "$OUTDIR/pstore"
    cp -a /sys/fs/pstore/* "$OUTDIR/pstore/" 2>/dev/null || true
fi

uname -a > "$OUTDIR/uname.txt" 2>&1 || true
cat /proc/cmdline > "$OUTDIR/cmdline.txt" 2>&1 || true
dmesg > "$OUTDIR/dmesg.txt" 2>&1 || true
lsmod > "$OUTDIR/lsmod.txt" 2>&1 || true
lspci -nnvv > "$OUTDIR/lspci.txt" 2>&1 || true
ip -d addr > "$OUTDIR/ip-addr.txt" 2>&1 || true
lsblk -o NAME,SIZE,TYPE,FSTYPE,PARTLABEL,MOUNTPOINT > "$OUTDIR/lsblk.txt" 2>&1 || true

{
    for r in /sys/class/remoteproc/remoteproc*; do
        [ -e "$r/name" ] || continue
        printf '%s: name=%s state=%s fw=%s\n' "${r##*/}" \
            "$(cat "$r/name" 2>/dev/null)" \
            "$(cat "$r/state" 2>/dev/null)" \
            "$(cat "$r/firmware" 2>/dev/null)"
    done
    for tz in /sys/class/thermal/thermal_zone*; do
        [ -e "$tz/type" ] || continue
        printf '%s: type=%s temp=%s mode=%s\n' "${tz##*/}" \
            "$(cat "$tz/type" 2>/dev/null)" \
            "$(cat "$tz/temp" 2>/dev/null)" \
            "$(cat "$tz/mode" 2>/dev/null)"
    done
} > "$OUTDIR/subsystems.txt" 2>&1 || true

ln -sfn "$OUTDIR" /var/log/fv04-mainline-boot/latest
sync

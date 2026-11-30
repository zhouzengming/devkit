#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# MMC/SD card eject wrapper (FV01 / FV04): Linux mmc_block SDHCI cards do not implement CDROM/SCSI
# eject ioctls, causing udisks2 Drive.Eject -> eject(1) to always fail with
# "eject: unable to eject" after unmount. For /dev/mmcblk* devices, ensure all
# partitions are cleanly unmounted and flushed to flash, then return 0.
# All other devices and flags are passed directly to /usr/bin/eject.

target=""
for arg in "$@"; do
    case "$arg" in
        /dev/mmcblk[0-9]*)
            target="$arg"
            ;;
        -*)
            ;;
        *)
            # Non-mmc device passed explicitly: delegate to real eject
            exec /usr/bin/eject "$@"
            ;;
    esac
done

if [ -z "$target" ]; then
    exec /usr/bin/eject "$@"
fi

# Strip partition suffix (e.g. /dev/mmcblk2p1 -> /dev/mmcblk2)
base_dev=$(printf '%s' "$target" | sed -E 's/p[0-9]+$//')

# Ensure any mounted partitions on this MMC/SD card are cleanly unmounted
for mdev in $(awk -v pfx="${base_dev}" '$1 == pfx || index($1, pfx "p") == 1 { print $1 }' /proc/mounts); do
    if ! /usr/bin/umount "$mdev"; then
        echo "eject: unable to unmount busy device $mdev" >&2
        exit 1
    fi
done

/usr/bin/sync
if [ -b "$base_dev" ] && [ -x /usr/sbin/blockdev ]; then
    /usr/sbin/blockdev --flushbufs "$base_dev" 2>/dev/null || true
fi
exit 0

#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Dual-kernel partition mount helper: preserves SELinux context= mount option
# when SELinuxfs is active (factory 5.15), and omits it on non-SELinux mainline
# kernels (7.x+) where vfat/ext4 reject unknown context= mount options.
set -eu

FSTYPE="$1"
DEV="$2"
MP="$3"
BASE_OPTS="$4"
SELINUX_OPT="$5"

if [ -e /sys/fs/selinux/enforce ]; then
    exec /bin/mount -o "${BASE_OPTS},${SELINUX_OPT}" -t "$FSTYPE" "$DEV" "$MP"
else
    exec /bin/mount -o "$BASE_OPTS" -t "$FSTYPE" "$DEV" "$MP"
fi

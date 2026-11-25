#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Build a minimal static-busybox initramfs that mounts UFS /dev/sda4 at
# /run/initramfs/host-ufs and loop-mounts /var/tmp/devkit-work/fv04-ubuntu2604.img
# as /, enabling 100% zero-destructive `fastboot boot` verification of Ubuntu 26.04 LTS.
set -euo pipefail

OUT_CPIO="${1:-/tmp/initramfs-loop-trial.cpio.gz}"
HOST_PART="${HOST_PART:-/dev/sda4}"
LOOP_REL_IMG="${LOOP_REL_IMG:-var/tmp/devkit-work/fv04-ubuntu2604.img}"

BUSYBOX_BIN="$(command -v busybox || true)"
if [ -z "$BUSYBOX_BIN" ] || ! file "$BUSYBOX_BIN" | grep -q "statically linked"; then
    echo "ERROR: statically linked busybox (apt install busybox-static) is required." >&2
    exit 1
fi

WORK="$(mktemp -d /tmp/fv04-loop-initrd.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$WORK/bin" "$WORK/dev" "$WORK/proc" "$WORK/sys" "$WORK/run" "$WORK/newroot"
install -m 0755 "$BUSYBOX_BIN" "$WORK/bin/busybox"

cat > "$WORK/init" << EOF
#!/bin/busybox sh
/bin/busybox --install -s /bin
export PATH=/bin
mkdir -p /proc /sys /dev /run /newroot
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs devtmpfs /dev
mount -t tmpfs -o mode=0755 tmpfs /run

echo "[fv04-trial-initramfs] Waiting for UFS ${HOST_PART}..." >/dev/kmsg 2>/dev/null || true
i=0
while [ "\$i" -lt 150 ]; do
    [ -b "${HOST_PART}" ] && break
    i=\$((i + 1))
    sleep 0.1
done
if [ ! -b "${HOST_PART}" ]; then
    echo "[fv04-trial-initramfs] ERROR: ${HOST_PART} not found; warm-rebooting!" >/dev/kmsg 2>/dev/null || true
    sleep 2
    reboot -f
fi

mkdir -p /run/initramfs/host-ufs
mount -t ext4 -o rw,noatime "${HOST_PART}" /run/initramfs/host-ufs
IMG="/run/initramfs/host-ufs/${LOOP_REL_IMG}"
if [ ! -f "\$IMG" ]; then
    echo "[fv04-trial-initramfs] ERROR: \$IMG missing; warm-rebooting!" >/dev/kmsg 2>/dev/null || true
    umount /run/initramfs/host-ufs
    sleep 2
    reboot -f
fi

losetup /dev/loop0 "\$IMG"
mount -t ext4 -o rw,noatime /dev/loop0 /newroot
mkdir -p /newroot/run
mount --move /run /newroot/run
umount /proc /sys /dev 2>/dev/null || true
echo "[fv04-trial-initramfs] Switching root to FV04 Ubuntu 26.04 LTS (/dev/loop0)"
exec switch_root /newroot /sbin/init
EOF
chmod 0755 "$WORK/init"

(
    cd "$WORK"
    find . -print0 | sort -z | cpio --null -o -H newc --owner=0:0 2>/dev/null | gzip -n -9 > "$OUT_CPIO"
)
echo "Built loop-trial initramfs: $OUT_CPIO ($(stat -c%s "$OUT_CPIO") bytes)"

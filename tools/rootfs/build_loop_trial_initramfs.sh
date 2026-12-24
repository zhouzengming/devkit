#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Build a minimal static-busybox initramfs that mounts the target board's UFS
# host partition at /run/initramfs/host-ufs and loop-mounts a rootfs .img file
# as /, enabling 100% zero-flash `fastboot boot` verification of new OS images
# on both FV01 (QCS6490) and FV04 (QCS8550).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

BOARD=""
HOST_PART=""
LOOP_REL_IMG=""
OUT_CPIO=""

usage() {
    cat <<'EOF'
Usage:
  bash tools/rootfs/build_loop_trial_initramfs.sh --board {fv01|fv04} [options]

Options:
  --board {fv01|fv04}     Target board profile (sets default output path)
  --host-part <spec>      Block device, PARTLABEL=..., UUID=..., or PARTUUID=... holding the loop image
                          (default: PARTLABEL=system)
  --loop-img <rel-path>   Path to ext4 .img relative to --host-part mount root
                          (default: var/tmp/devkit-work/<board>-ubuntu2604.img)
  --output <path>         Output cpio.gz path
                          (default: scratch/<board>/images/initramfs-<board>-loop-trial.cpio.gz)
  -h, --help              Show this help message
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --board)
            BOARD="${2:-}"
            shift 2
            ;;
        --host-part)
            HOST_PART="${2:-}"
            shift 2
            ;;
        --loop-img)
            LOOP_REL_IMG="${2:-}"
            shift 2
            ;;
        --output)
            OUT_CPIO="${2:-}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

case "${BOARD}" in
    fv01|fv04)
        : "${HOST_PART:=PARTLABEL=system}"
        ;;
    *)
        echo "ERROR: --board must be 'fv01' or 'fv04'." >&2
        usage >&2
        exit 1
        ;;
esac

: "${LOOP_REL_IMG:=var/tmp/devkit-work/${BOARD}-ubuntu2604.img}"
LOOP_REL_IMG="${LOOP_REL_IMG#/}"
: "${OUT_CPIO:=${REPO_ROOT}/scratch/${BOARD}/images/initramfs-${BOARD}-loop-trial.cpio.gz}"

BUSYBOX_BIN="$(command -v busybox || true)"
if [ -z "${BUSYBOX_BIN}" ] || ! file "${BUSYBOX_BIN}" | grep -q "statically linked"; then
    echo "ERROR: statically linked busybox (apt-get install -y busybox-static) is required." >&2
    exit 1
fi

mkdir -p "$(dirname "${OUT_CPIO}")"
WORK="$(mktemp -d "/tmp/${BOARD}-loop-initrd.XXXXXX")"
trap 'rm -rf "${WORK}"' EXIT

mkdir -p "${WORK}/bin" "${WORK}/dev" "${WORK}/proc" "${WORK}/sys" "${WORK}/run" "${WORK}/newroot"
install -m 0755 "${BUSYBOX_BIN}" "${WORK}/bin/busybox"

cat > "${WORK}/init" <<EOF
#!/bin/busybox sh
/bin/busybox --install -s /bin
export PATH=/bin
mkdir -p /proc /sys /dev /run /newroot
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs devtmpfs /dev
mount -t tmpfs -o mode=0755 tmpfs /run

TARGET_SPEC="${HOST_PART}"
echo "[${BOARD}-trial-initramfs] Waiting for host UFS partition \${TARGET_SPEC}..." >/dev/kmsg 2>/dev/null || true
RESOLVED_DEV=""
i=0
while [ "\$i" -lt 150 ]; do
    case "\${TARGET_SPEC}" in
        PARTLABEL=*)
            WANT_PL="\${TARGET_SPEC#PARTLABEL=}"
            for ue in /sys/class/block/*/uevent; do
                [ -r "\$ue" ] || continue
                if grep -qx "PARTNAME=\${WANT_PL}" "\$ue" 2>/dev/null; then
                    BDEV="\$(basename "\$(dirname "\$ue")")"
                    [ -b "/dev/\${BDEV}" ] && RESOLVED_DEV="/dev/\${BDEV}" && break
                fi
            done
            ;;
        UUID=*|PARTUUID=*|LABEL=*)
            RESOLVED_DEV="\$(findfs "\${TARGET_SPEC}" 2>/dev/null || true)"
            ;;
        *)
            [ -b "\${TARGET_SPEC}" ] && RESOLVED_DEV="\${TARGET_SPEC}"
            ;;
    esac
    [ -n "\${RESOLVED_DEV}" ] && [ -b "\${RESOLVED_DEV}" ] && break
    i=\$((i + 1))
    sleep 0.1
done

if [ -z "\${RESOLVED_DEV}" ] || [ ! -b "\${RESOLVED_DEV}" ]; then
    echo "[${BOARD}-trial-initramfs] ERROR: \${TARGET_SPEC} not found; warm-rebooting!" >/dev/kmsg 2>/dev/null || true
    sleep 2
    reboot -f
fi

mkdir -p /run/initramfs/host-ufs
mount -t ext4 -o rw,noatime "\${RESOLVED_DEV}" /run/initramfs/host-ufs
IMG="/run/initramfs/host-ufs/${LOOP_REL_IMG}"
if [ ! -f "\${IMG}" ]; then
    echo "[${BOARD}-trial-initramfs] ERROR: \${IMG} missing; warm-rebooting!" >/dev/kmsg 2>/dev/null || true
    umount /run/initramfs/host-ufs
    sleep 2
    reboot -f
fi

losetup /dev/loop0 "\${IMG}"
mount -t ext4 -o rw,noatime /dev/loop0 /newroot
mkdir -p /newroot/run
mount --move /run /newroot/run
umount /proc /sys /dev 2>/dev/null || true
echo "[${BOARD}-trial-initramfs] Switching root to \${IMG} (/dev/loop0)" >/dev/kmsg 2>/dev/null || true
exec switch_root /newroot /sbin/init
EOF
chmod 0755 "${WORK}/init"

(
    cd "${WORK}"
    find . -print0 | sort -z | cpio --null -o -H newc --owner=0:0 2>/dev/null | gzip -n -9 > "${OUT_CPIO}"
)
echo "Built ${BOARD} loop-trial initramfs: ${OUT_CPIO} ($(stat -c%s "${OUT_CPIO}") bytes)"

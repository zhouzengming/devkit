#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Unified Ubuntu 26.04 LTS (resolute) Official GNOME Wayland Rootfs Provisioner
# for FV01 (QCS6490) and FV04 (QCS8550).
#
# Usage:
#   sudo TARGET_ROOT=/mnt/target ROOT_UUID=<ext4-uuid> \
#        bash tools/rootfs/provision_ubuntu2604_chroot.sh --board {fv01|fv04}
#
# Optional flags / environment overrides:
#   --board {fv01|fv04}      Target board (or BOARD env var)
#   --target-root <dir>      Mounted target rootfs (default: /mnt/nvme2604 on fv01, /mnt/fv04-ubuntu2604 on fv04)
#   --root-uuid <uuid>       Target ext4 UUID for /etc/fstab (omit or 'loop' to skip '/' UUID entry)
#   STAGE_DIR=<dir>          Optional standalone staging dir (auto-falls back to repo rootfs/, firmware/, uefi/)
#   SWAP_SPEC=<spec|none>    Optional swap device/file for /etc/fstab (default: none)
#   DEFAULT_USER / DEFAULT_PASS  Initial admin credentials (default: ubuntu / password)
set -euo pipefail
umask 0022

BOARD="${BOARD:-}"
TARGET_ROOT_ARG=""
ROOT_UUID_ARG=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --board)
            BOARD="${2:-}"
            shift 2
            ;;
        --target-root)
            TARGET_ROOT_ARG="${2:-}"
            shift 2
            ;;
        --root-uuid)
            ROOT_UUID_ARG="${2:-}"
            shift 2
            ;;
        -h|--help)
            sed -n '2,16p' "$0"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1 (expected --board {fv01|fv04})" >&2
            exit 1
            ;;
    esac
done

if [[ "${BOARD}" != "fv01" && "${BOARD}" != "fv04" ]]; then
    echo "Usage: sudo bash tools/rootfs/provision_ubuntu2604_chroot.sh --board {fv01|fv04} [--target-root <dir>] [--root-uuid <uuid>]" >&2
    exit 1
fi

if [[ "${BOARD}" == "fv01" ]]; then
    SOC_CODENAME="kodiak"
else
    SOC_CODENAME="kalama"
fi
DEFAULT_HOSTNAME="${DEFAULT_HOSTNAME:-${SOC_CODENAME}-ubuntu}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
REPO_ROOTFS="${REPO_ROOT}/rootfs"

if [[ -n "${TARGET_ROOT_ARG}" ]]; then
    TARGET_ROOT="${TARGET_ROOT_ARG}"
elif [[ "${BOARD}" == "fv01" ]]; then
    TARGET_ROOT="${TARGET_ROOT:-/mnt/nvme2604}"
else
    TARGET_ROOT="${TARGET_ROOT:-/mnt/fv04-ubuntu2604}"
fi

if [[ -n "${ROOT_UUID_ARG}" ]]; then
    ROOT_UUID="${ROOT_UUID_ARG}"
else
    ROOT_UUID="${ROOT_UUID:-}"
fi

STAGE_DIR="${STAGE_DIR:-/tmp/${BOARD}-rootfs-stage}"
if [[ -d "${STAGE_DIR}/firmware" ]]; then
    FIRMWARE_STAGE_DIR="${FIRMWARE_STAGE_DIR:-${STAGE_DIR}/firmware}"
else
    FIRMWARE_STAGE_DIR="${FIRMWARE_STAGE_DIR:-${REPO_ROOT}/firmware/staging/${BOARD}}"
fi
if [[ -d "${STAGE_DIR}/overlay-base" ]]; then
    OVERLAY_DIR="${OVERLAY_DIR:-${STAGE_DIR}/overlay-base}"
else
    OVERLAY_DIR="${OVERLAY_DIR:-${REPO_ROOTFS}/common/overlay-base}"
fi
if [[ -d "${STAGE_DIR}/${BOARD}" ]]; then
    BOARD_DIR="${BOARD_DIR:-${STAGE_DIR}/${BOARD}}"
else
    BOARD_DIR="${BOARD_DIR:-${REPO_ROOTFS}/board-packages/${BOARD}}"
fi
if [[ -d "${STAGE_DIR}/userspace-src" ]]; then
    USERSPACE_SRC_DIR="${USERSPACE_SRC_DIR:-${STAGE_DIR}/userspace-src}"
else
    USERSPACE_SRC_DIR="${USERSPACE_SRC_DIR:-${REPO_ROOTFS}/common/userspace-src}"
fi

SWAP_SPEC="${SWAP_SPEC:-none}"
MIGRATE_WIFI="${MIGRATE_WIFI:-0}"
DEFAULT_USER="${DEFAULT_USER:-ubuntu}"
DEFAULT_PASS="${DEFAULT_PASS:-password}"

echo "[1/8] Preparing chroot mounts and policy-rc.d for ${BOARD} (${TARGET_ROOT})..."
mountpoint -q "${TARGET_ROOT}"
mountpoint -q "${TARGET_ROOT}/dev"     || mount --bind /dev "${TARGET_ROOT}/dev"
mountpoint -q "${TARGET_ROOT}/dev/pts" || mount --bind /dev/pts "${TARGET_ROOT}/dev/pts"
mountpoint -q "${TARGET_ROOT}/proc"    || mount -t proc proc "${TARGET_ROOT}/proc"
mountpoint -q "${TARGET_ROOT}/sys"     || mount -t sysfs sys "${TARGET_ROOT}/sys"
mountpoint -q "${TARGET_ROOT}/run"     || mount -t tmpfs -o mode=0755 tmpfs "${TARGET_ROOT}/run"

mkdir -p "${TARGET_ROOT}/run/systemd/resolve"
cat > "${TARGET_ROOT}/run/systemd/resolve/stub-resolv.conf" << 'EOF'
nameserver 223.5.5.5
nameserver 114.114.114.114
EOF
ln -snf ../run/systemd/resolve/stub-resolv.conf "${TARGET_ROOT}/etc/resolv.conf"

cat > "${TARGET_ROOT}/usr/sbin/policy-rc.d" << 'EOF'
#!/bin/sh
exit 101
EOF
chmod 0755 "${TARGET_ROOT}/usr/sbin/policy-rc.d"

OWN_DPKG_UNSAFE_IO=0
if [[ ! -f "${TARGET_ROOT}/etc/dpkg/dpkg.cfg.d/99devkit-unsafe-io" ]]; then
    mkdir -p "${TARGET_ROOT}/etc/dpkg/dpkg.cfg.d"
    printf 'force-unsafe-io\n' > "${TARGET_ROOT}/etc/dpkg/dpkg.cfg.d/99devkit-unsafe-io"
    OWN_DPKG_UNSAFE_IO=1
fi
OWN_NOFSYNC_SO=0
NOFSYNC_SO_PATH="${TARGET_ROOT}/usr/lib/aarch64-linux-gnu/libdk_nofsync.so"
if [[ ! -f "${NOFSYNC_SO_PATH}" ]] && command -v gcc >/dev/null 2>&1; then
    mkdir -p "${TARGET_ROOT}/usr/lib/aarch64-linux-gnu"
    gcc -O2 -shared -fPIC -x c - -o "${NOFSYNC_SO_PATH}" << 'CEOF' 2>/dev/null || true
#define _GNU_SOURCE
#include <stddef.h>
#include <sys/types.h>
int fsync(int fd) { (void)fd; return 0; }
int fdatasync(int fd) { (void)fd; return 0; }
void sync(void) {}
int syncfs(int fd) { (void)fd; return 0; }
int msync(void *addr, size_t len, int flags) { (void)addr; (void)len; (void)flags; return 0; }
int sync_file_range(int fd, off64_t off, off64_t n, unsigned int fl) { (void)fd; (void)off; (void)n; (void)fl; return 0; }
CEOF
    if [[ -f "${NOFSYNC_SO_PATH}" ]]; then
        chown 0:0 "${NOFSYNC_SO_PATH}"
        chmod 4755 "${NOFSYNC_SO_PATH}"
        OWN_NOFSYNC_SO=1
    fi
fi
DPKG_PRELOAD_ENV=()
if [[ -f "${NOFSYNC_SO_PATH}" ]]; then
    DPKG_PRELOAD_ENV=(LD_PRELOAD=libdk_nofsync.so)
fi

echo "[2/8] Installing Ubuntu 26.04 GNOME Wayland & ${BOARD} hardware packages..."
mkdir -p "${TARGET_ROOT}/etc/apt/preferences.d"
cat > "${TARGET_ROOT}/etc/apt/preferences.d/nosnap.pref" << 'EOF'
# Pure native .deb Ubuntu GNOME Wayland desktop on mainline ARM64 kernel
Package: snapd
Pin: release a=*
Pin-Priority: -10

# Suppress Ubuntu background telemetry/crash-reporting & cloud-init metadata delays on devboard
Package: ubuntu-report ubuntu-insights popularity-contest whoopsie apport cloud-init cloud-init-base
Pin: release a=*
Pin-Priority: -10
EOF
chroot "${TARGET_ROOT}" dpkg --purge --force-all snapd ubuntu-report ubuntu-insights popularity-contest whoopsie apport cloud-init cloud-init-base 2>/dev/null || true
mkdir -p "${TARGET_ROOT}/etc/cloud"
touch "${TARGET_ROOT}/etc/cloud/cloud-init.disabled"

if [[ "${BOARD}" == "fv01" ]]; then
    # Defer file capability xattrs if host build kernel lacks CONFIG_EXT4_FS_SECURITY,
    # then replay them automatically on first boot into mainline kernel (CONFIG_EXT4_FS_SECURITY=y).
    if [[ ! -f "${TARGET_ROOT}/etc/fv01-firstboot-setcaps.sh" ]]; then
        cat > "${TARGET_ROOT}/etc/fv01-firstboot-setcaps.sh" << 'EOF'
#!/bin/sh
set -e
EOF
        chmod 0755 "${TARGET_ROOT}/etc/fv01-firstboot-setcaps.sh"
    fi
    if [[ -x "${TARGET_ROOT}/usr/sbin/setcap" && ! -e "${TARGET_ROOT}/usr/sbin/setcap.distrib" ]]; then
        chroot "${TARGET_ROOT}" dpkg-divert --local --rename --add /usr/sbin/setcap
        cat > "${TARGET_ROOT}/usr/sbin/setcap" << 'EOF'
#!/bin/bash
if /usr/sbin/setcap.distrib "$@" 2>/dev/null; then
    exit 0
fi
printf '/usr/sbin/setcap' >> /etc/fv01-firstboot-setcaps.sh
for arg in "$@"; do
    printf ' %q' "$arg" >> /etc/fv01-firstboot-setcaps.sh
done
printf ' || true\n' >> /etc/fv01-firstboot-setcaps.sh
exit 0
EOF
        chmod 0755 "${TARGET_ROOT}/usr/sbin/setcap"
    fi
fi

EXTRA_APT_PKGS=(
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good
    docker.io apparmor apparmor-utils nftables can-utils wireguard-tools
    cifs-utils nfs-common cryptsetup busybox-static cpio
)

chroot "${TARGET_ROOT}" env DEBIAN_FRONTEND=noninteractive "${DPKG_PRELOAD_ENV[@]}" dpkg --force-unsafe-io --configure -a
chroot "${TARGET_ROOT}" env DEBIAN_FRONTEND=noninteractive apt-get update -qq
chroot "${TARGET_ROOT}" env DEBIAN_FRONTEND=noninteractive "${DPKG_PRELOAD_ENV[@]}" apt-get -o DPkg::Options::=--force-unsafe-io install -y \
    systemd systemd-sysv systemd-timesyncd systemd-resolved dbus udev kmod acl \
    sudo locales tzdata ca-certificates dconf-cli \
    iproute2 iputils-ping net-tools ethtool iw wireless-regdb wpasupplicant \
    network-manager openssh-server dnsmasq-base hostapd adbd curl wget rsync \
    protection-domain-mapper qrtr-tools \
    bluez rfkill alsa-utils alsa-ucm-conf pipewire pipewire-alsa pipewire-pulse \
    wireplumber libspa-0.2-bluetooth \
    parted gdisk e2fsprogs dosfstools btrfs-progs nvme-cli pciutils usbutils \
    i2c-tools gpiod lm-sensors util-linux psmisc file lsof htop vim git python3 \
    device-tree-compiler \
    build-essential autoconf automake libtool pkg-config libyaml-dev libbsd-dev \
    ubuntu-desktop-minimal gdm3 gnome-shell gnome-remote-desktop fonts-noto-cjk \
    mesa-vulkan-drivers libegl-mesa0 libgl1-mesa-dri \
    mesa-opencl-icd clinfo opencl-headers ocl-icd-opencl-dev \
    glslang-tools spirv-tools vulkan-validationlayers libgbm-dev libdrm-dev \
    mesa-utils vulkan-tools glmark2-es2-wayland wayland-utils v4l-utils \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav ffmpeg \
    "${EXTRA_APT_PKGS[@]}"

install -m 0644 "${OVERLAY_DIR}/apt/nokernel.pref" "${TARGET_ROOT}/etc/apt/preferences.d/nokernel.pref"
rm -f "${TARGET_ROOT}/usr/sbin/policy-rc.d"
if [[ "${OWN_DPKG_UNSAFE_IO}" == "1" ]]; then
    rm -f "${TARGET_ROOT}/etc/dpkg/dpkg.cfg.d/99devkit-unsafe-io"
fi
if [[ "${OWN_NOFSYNC_SO}" == "1" ]]; then
    rm -f "${NOFSYNC_SO_PATH}"
fi
if [[ -e "${TARGET_ROOT}/usr/sbin/setcap.distrib" ]]; then
    rm -f "${TARGET_ROOT}/usr/sbin/setcap"
    chroot "${TARGET_ROOT}" dpkg-divert --local --rename --remove /usr/sbin/setcap
fi
if [[ "${KEEP_APT_CACHE:-0}" != "1" ]]; then
    chroot "${TARGET_ROOT}" apt-get clean
fi

echo "[3/8] Configuring locale, timezone, hostname, /etc/hosts, and /etc/fstab..."
echo "${DEFAULT_HOSTNAME}" > "${TARGET_ROOT}/etc/hostname"
cat > "${TARGET_ROOT}/etc/hosts" << EOF
127.0.0.1       localhost
127.0.1.1       ${DEFAULT_HOSTNAME}
::1             localhost ip6-localhost ip6-loopback
ff02::1         ip6-allnodes
ff02::2         ip6-allrouters
EOF

chroot "${TARGET_ROOT}" locale-gen en_US.UTF-8 zh_CN.UTF-8
cat > "${TARGET_ROOT}/etc/default/locale" << 'EOF'
LANG=en_US.UTF-8
EOF
ln -snf /usr/share/zoneinfo/Asia/Shanghai "${TARGET_ROOT}/etc/localtime"
echo "Asia/Shanghai" > "${TARGET_ROOT}/etc/timezone"

if [[ "${BOARD}" == "fv01" ]]; then
    mkdir -p "${TARGET_ROOT}/dsp"
    cat > "${TARGET_ROOT}/etc/fstab" << 'EOF'
# FV01 Ubuntu 26.04 LTS (A/B slot firmware /dsp mounted dynamically by qcom-fv-slot-mounts-generator)
EOF
    if [[ -n "${ROOT_UUID}" && "${ROOT_UUID}" != "loop" ]]; then
        printf 'UUID=%s  /     ext4  defaults,noatime,errors=remount-ro,x-systemd.growfs  0  1\n' "${ROOT_UUID}" >> "${TARGET_ROOT}/etc/fstab"
    fi
else
    mkdir -p "${TARGET_ROOT}/dsp" "${TARGET_ROOT}/firmware" "${TARGET_ROOT}/bt_firmware" "${TARGET_ROOT}/vendor"
    ln -snf /dsp "${TARGET_ROOT}/vendor/dsp"
    cat > "${TARGET_ROOT}/etc/fstab" << 'EOF'
# FV04 Ubuntu 26.04 LTS (A/B slot firmware /dsp, /firmware, /bt_firmware mounted dynamically by qcom-fv-slot-mounts-generator)
EOF
    if [[ -n "${ROOT_UUID}" && "${ROOT_UUID}" != "loop" ]]; then
        printf 'UUID=%s  /  ext4  defaults,noatime,errors=remount-ro,x-systemd.growfs  0  1\n' "${ROOT_UUID}" >> "${TARGET_ROOT}/etc/fstab"
    fi
fi
if [[ -n "${SWAP_SPEC}" && "${SWAP_SPEC}" != "none" ]]; then
    printf '%s  none  swap  sw,pri=100,discard=once,nofail,x-systemd.device-timeout=5s  0  0\n' "${SWAP_SPEC}" >> "${TARGET_ROOT}/etc/fstab"
fi

echo "[4/8] Creating default OEM admin user (${DEFAULT_USER})..."
chroot "${TARGET_ROOT}" /bin/sh -c 'getent group fastrpc >/dev/null || groupadd -r fastrpc'
chroot "${TARGET_ROOT}" /bin/sh -c "id -u ${DEFAULT_USER} >/dev/null 2>&1 || useradd -m -u 1000 -s /bin/bash ${DEFAULT_USER}"
for grp in adm dialout cdrom sudo audio dip video plugdev netdev input render fastrpc docker; do
    if chroot "${TARGET_ROOT}" getent group "${grp}" >/dev/null 2>&1; then
        chroot "${TARGET_ROOT}" usermod -aG "${grp}" "${DEFAULT_USER}"
    fi
done
printf '%s:%s\n' "${DEFAULT_USER}" "${DEFAULT_PASS}" | chroot "${TARGET_ROOT}" chpasswd
OS_VER_ID="$(sed -n 's/^VERSION_ID="\?\([^"]*\)"\?$/\1/p' "${TARGET_ROOT}/etc/os-release" | head -n 1)"
OS_VER_ID="${OS_VER_ID:-26.04}"
mkdir -p "${TARGET_ROOT}/home/${DEFAULT_USER}/.config/gnome-initial-setup" "${TARGET_ROOT}/etc/skel/.config/gnome-initial-setup"
echo "yes" > "${TARGET_ROOT}/home/${DEFAULT_USER}/.config/gnome-initial-setup-done"
echo "yes" > "${TARGET_ROOT}/home/${DEFAULT_USER}/.config/gnome-initial-setup/upgrade-${OS_VER_ID}-done"
echo "yes" > "${TARGET_ROOT}/etc/skel/.config/gnome-initial-setup-done"
echo "yes" > "${TARGET_ROOT}/etc/skel/.config/gnome-initial-setup/upgrade-${OS_VER_ID}-done"
chroot "${TARGET_ROOT}" chown -R "${DEFAULT_USER}:${DEFAULT_USER}" "/home/${DEFAULT_USER}/.config"

mkdir -p "${TARGET_ROOT}/etc/NetworkManager/system-connections"
if [[ "${MIGRATE_WIFI}" == "1" ]]; then
    for nmf in /etc/NetworkManager/system-connections/*.nmconnection; do
        [[ -f "${nmf}" ]] || continue
        cp -f "${nmf}" "${TARGET_ROOT}/etc/NetworkManager/system-connections/"
    done
    chmod 0600 "${TARGET_ROOT}/etc/NetworkManager/system-connections/"*.nmconnection 2>/dev/null || true
    chown root:root "${TARGET_ROOT}/etc/NetworkManager/system-connections/"*.nmconnection 2>/dev/null || true
fi

mkdir -p "${TARGET_ROOT}/etc/netplan"
rm -f "${TARGET_ROOT}/etc/netplan/"*.yaml
cat > "${TARGET_ROOT}/etc/netplan/01-network-manager-all.yaml" << 'EOF'
network:
  version: 2
  renderer: NetworkManager
EOF
chmod 0600 "${TARGET_ROOT}/etc/netplan/01-network-manager-all.yaml"

echo "[5/8] Populating mainline kernel modules, extlinux menu, and ${BOARD} firmware..."
mkdir -p "${TARGET_ROOT}/lib/modules" "${TARGET_ROOT}/lib/firmware" "${TARGET_ROOT}/boot"
if [[ ! -d "${TARGET_ROOT}/lib/modules/7.3.1-${SOC_CODENAME}" && -d "/lib/modules/7.3.1-${SOC_CODENAME}" ]]; then
    cp -a "/lib/modules/7.3.1-${SOC_CODENAME}" "${TARGET_ROOT}/lib/modules/"
elif [[ -z "$(ls -A "${TARGET_ROOT}/lib/modules" 2>/dev/null || true)" && -d "/lib/modules/7.3.1-${BOARD}" ]]; then
    cp -a "/lib/modules/7.3.1-${BOARD}" "${TARGET_ROOT}/lib/modules/"
fi
for kmod_dir in "${TARGET_ROOT}/lib/modules/"*; do
    [[ -d "${kmod_dir}" ]] || continue
    chmod 0755 "${kmod_dir}"
    chroot "${TARGET_ROOT}" depmod -a "$(basename "${kmod_dir}")"
done
if [[ "${BOARD}" == "fv01" ]]; then
    if [[ ! -f "${TARGET_ROOT}/boot/Image-7.3.1-kodiak" && -f /boot/Image-7.3.1-kodiak ]]; then
        cp -af /boot/Image-7.3.1-kodiak "${TARGET_ROOT}/boot/Image-7.3.1-kodiak"
    fi
    for dtb_cand in /boot/qcs6490-fv01.dtb /boot/qcs6490-fv01-el2.dtb; do
        [[ ! -f "${TARGET_ROOT}/boot/$(basename "${dtb_cand}")" && -f "${dtb_cand}" ]] && cp -af "${dtb_cand}" "${TARGET_ROOT}/boot/"
    done
    if [[ -z "$(ls -A "${TARGET_ROOT}/boot/overlays" 2>/dev/null || true)" && -d /boot/overlays ]]; then
        mkdir -p "${TARGET_ROOT}/boot/overlays"
        cp -af /boot/overlays/. "${TARGET_ROOT}/boot/overlays/"
    fi
    mkdir -p "${TARGET_ROOT}/lib/firmware/qcom/fv01" "${TARGET_ROOT}/lib/firmware/qcom/vpu-2.0"
else
    if [[ ! -f "${TARGET_ROOT}/boot/vmlinuz-7.3.1-kalama" ]]; then
        if [[ -f /boot/vmlinuz-7.3.1-kalama ]]; then
            cp -af /boot/vmlinuz-7.3.1-kalama "${TARGET_ROOT}/boot/vmlinuz-7.3.1-kalama"
        elif [[ -f /boot/Image-7.3.1-kalama ]]; then
            cp -af /boot/Image-7.3.1-kalama "${TARGET_ROOT}/boot/vmlinuz-7.3.1-kalama"
        fi
    fi
    if [[ ! -f "${TARGET_ROOT}/boot/qcs8550-fv04.dtb" && -f /boot/qcs8550-fv04.dtb ]]; then
        cp -af /boot/qcs8550-fv04.dtb "${TARGET_ROOT}/boot/qcs8550-fv04.dtb"
    fi
    if [[ -z "$(ls -A "${TARGET_ROOT}/boot/overlays" 2>/dev/null || true)" && -d /boot/overlays ]]; then
        mkdir -p "${TARGET_ROOT}/boot/overlays"
        cp -af /boot/overlays/. "${TARGET_ROOT}/boot/overlays/"
    fi
fi

if [[ -f "${STAGE_DIR}/extlinux/extlinux.conf" ]]; then
    install -d "${TARGET_ROOT}/boot/extlinux"
    install -m 0644 "${STAGE_DIR}/extlinux/extlinux.conf" "${TARGET_ROOT}/boot/extlinux/extlinux.conf"
elif [[ -f "${REPO_ROOT}/uefi/extlinux/${BOARD}.conf" ]]; then
    install -d "${TARGET_ROOT}/boot/extlinux"
    install -m 0644 "${REPO_ROOT}/uefi/extlinux/${BOARD}.conf" "${TARGET_ROOT}/boot/extlinux/extlinux.conf"
    # Note: without an initramfs, the Linux kernel mounts root= via PARTLABEL=, PARTUUID=, or /dev/sdX (never filesystem UUID=).
    if [[ -n "${ROOT_PARTUUID:-}" ]]; then
        sed -i -E "s#root=(PARTLABEL=[^ ]+|/dev/[^ ]+|PARTUUID=[^ ]+)#root=PARTUUID=${ROOT_PARTUUID}#g" \
            "${TARGET_ROOT}/boot/extlinux/extlinux.conf"
    elif [[ -n "${ROOT_DEV:-}" ]]; then
        sed -i -E "s#root=(PARTLABEL=[^ ]+|/dev/[^ ]+|PARTUUID=[^ ]+)#root=${ROOT_DEV}#g" \
            "${TARGET_ROOT}/boot/extlinux/extlinux.conf"
    fi
fi

if [[ -d "${FIRMWARE_STAGE_DIR}" ]]; then
    cp -af "${FIRMWARE_STAGE_DIR}/." "${TARGET_ROOT}/lib/firmware/"
else
    for fw_item in /lib/firmware/*; do
        [[ -e "${fw_item}" ]] || continue
        base="$(basename "${fw_item}")"
        [[ "${base}" == ".debug" ]] && continue
        if [[ -L "${fw_item}" ]]; then
            mkdir -p "${TARGET_ROOT}/lib/firmware/${base}"
            cp -aL "${fw_item}/." "${TARGET_ROOT}/lib/firmware/${base}/" 2>/dev/null || true
        elif [[ -d "${fw_item}" ]]; then
            mkdir -p "${TARGET_ROOT}/lib/firmware/${base}"
            cp -a "${fw_item}/." "${TARGET_ROOT}/lib/firmware/${base}/"
        elif [[ ! -e "${TARGET_ROOT}/lib/firmware/${base}" ]]; then
            cp -a "${fw_item}" "${TARGET_ROOT}/lib/firmware/${base}"
        fi
    done
fi

if [[ "${BOARD}" == "fv01" ]]; then
    for gfw in a660_sqe.fw a660_gmu.bin a660_zap.mdt a660_zap.b00 a660_zap.b01 a660_zap.b02 a660_zap.elf; do
        if [[ -e "${TARGET_ROOT}/lib/firmware/${gfw}" && ! -e "${TARGET_ROOT}/lib/firmware/qcom/${gfw}" ]]; then
            cp -a "${TARGET_ROOT}/lib/firmware/${gfw}" "${TARGET_ROOT}/lib/firmware/qcom/${gfw}"
        fi
    done
    if [[ -e "${TARGET_ROOT}/lib/firmware/a660_zap.elf" && ! -e "${TARGET_ROOT}/lib/firmware/qcom/fv01/a660_zap.elf" ]]; then
        cp -a "${TARGET_ROOT}/lib/firmware/a660_zap.elf" "${TARGET_ROOT}/lib/firmware/qcom/fv01/a660_zap.elf"
    fi
    if [[ -e "${TARGET_ROOT}/lib/firmware/K2026090.mem" && ! -e "${TARGET_ROOT}/lib/firmware/renesas_usb_fw.mem" ]]; then
        cp -a "${TARGET_ROOT}/lib/firmware/K2026090.mem" "${TARGET_ROOT}/lib/firmware/renesas_usb_fw.mem"
    fi
fi

echo "[6/8] Building Qualcomm public FastRPC (adsprpcd, cdsprpcd, libcdsprpc) natively in chroot..."
FASTRPC_REPO="${FASTRPC_REPO:-https://github.com/qualcomm/fastrpc.git}"
FASTRPC_COMMIT="${FASTRPC_COMMIT:-a56e9d4}"
rm -rf "${TARGET_ROOT}/tmp/fastrpc-build"
mkdir -p "${TARGET_ROOT}/tmp/fastrpc-build"
if [[ -d "${USERSPACE_SRC_DIR}/fastrpc-public/.git" ]]; then
    git -c core.autocrlf=false clone -q --shared "${USERSPACE_SRC_DIR}/fastrpc-public" "${TARGET_ROOT}/tmp/fastrpc-build/fastrpc-public"
    git -C "${TARGET_ROOT}/tmp/fastrpc-build/fastrpc-public" checkout -q "${FASTRPC_COMMIT}"
elif [[ -f "${USERSPACE_SRC_DIR}/fastrpc-public/configure.ac" ]]; then
    mkdir -p "${TARGET_ROOT}/tmp/fastrpc-build/fastrpc-public"
    cp -a "${USERSPACE_SRC_DIR}/fastrpc-public/." "${TARGET_ROOT}/tmp/fastrpc-build/fastrpc-public/"
else
    echo "  Cloning upstream ${FASTRPC_REPO} (${FASTRPC_COMMIT})..."
    timeout 180s git -c core.autocrlf=false clone -q "${FASTRPC_REPO}" "${TARGET_ROOT}/tmp/fastrpc-build/fastrpc-public"
    git -C "${TARGET_ROOT}/tmp/fastrpc-build/fastrpc-public" checkout -q "${FASTRPC_COMMIT}"
fi
cp -f "${USERSPACE_SRC_DIR}/fastrpc-public-local.patch" "${TARGET_ROOT}/tmp/fastrpc-build/"

chroot "${TARGET_ROOT}" /bin/bash -c '
set -euo pipefail
umask 0022
cd /tmp/fastrpc-build/fastrpc-public
mkdir -p m4
patch -p1 --forward --batch < ../fastrpc-public-local.patch
autoreconf -fi
./configure --prefix=/usr/local
make -j"$(nproc)"
make install
echo "/usr/local/lib" > /etc/ld.so.conf.d/fastrpc-local.conf
ldconfig
'
rm -rf "${TARGET_ROOT}/tmp/fastrpc-build"

if [[ "${BOARD}" == "fv04" ]]; then
    if [[ -d "${STAGE_DIR}/gunyah-vmm" ]]; then
        GUNYAH_VMM_DIR="${STAGE_DIR}/gunyah-vmm"
    else
        GUNYAH_VMM_DIR="${USERSPACE_SRC_DIR}/gunyah-vmm"
    fi
    if [[ -d "${GUNYAH_VMM_DIR}" ]]; then
        mkdir -p "${TARGET_ROOT}/tmp/gunyah-build" "${TARGET_ROOT}/opt/fv04-mainline/gunyah-vm"
        cp -a "${GUNYAH_VMM_DIR}/." "${TARGET_ROOT}/tmp/gunyah-build/"
        chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -pthread -o /usr/local/bin/gunyah-vmm /tmp/gunyah-build/gunyah_vmm.c
        install -m 0755 "${GUNYAH_VMM_DIR}/gunyah_pack_vm.py" "${TARGET_ROOT}/usr/local/bin/gunyah-pack-vm"
        install -m 0644 "${GUNYAH_VMM_DIR}/guest_vm.dts.in" "${TARGET_ROOT}/opt/fv04-mainline/gunyah-vm/guest_vm.dts.in"
        rm -rf "${TARGET_ROOT}/tmp/gunyah-build"
    fi
    if [[ ! -f "${TARGET_ROOT}/opt/fv04-mainline/gunyah-vm/initrd.img" ]]; then
        chroot "${TARGET_ROOT}" /bin/bash -c '
set -euo pipefail
GH_DIR=/opt/fv04-mainline/gunyah-vm
TMP_INITRD=/tmp/gh-guest-initrd
rm -rf "${TMP_INITRD}"
mkdir -p "${TMP_INITRD}/bin" "${TMP_INITRD}/proc" "${TMP_INITRD}/sys" "${TMP_INITRD}/dev"
cp -f /bin/busybox "${TMP_INITRD}/bin/busybox"
for app in sh mount uname grep wc poweroff; do
    ln -snf busybox "${TMP_INITRD}/bin/${app}"
done
cat > "${TMP_INITRD}/init" << "INITEOF"
#!/bin/sh
mount -t proc proc /proc 2>/dev/null || true
mount -t sysfs sys /sys 2>/dev/null || true
VCPUS=$(grep -c "^processor" /proc/cpuinfo 2>/dev/null || echo 1)
echo "[gunyah-guest] Linux $(uname -r) online vCPUs=${VCPUS} -> PSCI SYSTEM_OFF"
exec /bin/poweroff -f
INITEOF
chmod 0755 "${TMP_INITRD}/init"
(cd "${TMP_INITRD}" && find . -print0 | cpio --null -o -H newc --quiet | gzip -9 > "${GH_DIR}/initrd.img")
rm -rf "${TMP_INITRD}"

INITRD_SZ=$(stat -c "%s" "${GH_DIR}/initrd.img")
INITRD_END=$(printf "0x%x" $((0x82400000 + INITRD_SZ)))
sed \
    -e "s|__INITRD_END__|${INITRD_END}|g" \
    -e "s|__VENDOR__|qcom,oem|g" \
    -e "s|__IMAGE_NAME__|qcom,qcom-oem|g" \
    -e "s|__MEM_SIZE__|0x4000000|g" \
    "${GH_DIR}/guest_vm.dts.in" > /tmp/guest_vm.dts
dtc -I dts -O dtb -o "${GH_DIR}/guest_vm.dtb" /tmp/guest_vm.dts 2>/dev/null
rm -f /tmp/guest_vm.dts
python3 /usr/local/bin/gunyah-pack-vm --dump-cert-chain "${GH_DIR}/qtestsign_cert_chain.bin"
if [[ -f /boot/vmlinuz-7.3.1-kalama ]]; then
    python3 /usr/local/bin/gunyah-pack-vm \
        --kernel /boot/vmlinuz-7.3.1-kalama \
        --initrd "${GH_DIR}/initrd.img" \
        --dtb "${GH_DIR}/guest_vm.dtb" \
        --cert-chain "${GH_DIR}/qtestsign_cert_chain.bin" \
        --output "${GH_DIR}/svm_oemvm.mdt"
fi
'
    fi
fi

echo "[7/8] Installing shared overlay-base, ${BOARD} board-packages, USB gadget, and GNOME Wayland policies..."
install -d "${TARGET_ROOT}/etc/modprobe.d" "${TARGET_ROOT}/etc/modules-load.d" \
           "${TARGET_ROOT}/etc/udev/rules.d" "${TARGET_ROOT}/etc/sysctl.d" \
           "${TARGET_ROOT}/etc/polkit-1/rules.d" "${TARGET_ROOT}/etc/apt/apt.conf.d" \
           "${TARGET_ROOT}/etc/systemd/system" "${TARGET_ROOT}/etc/systemd/logind.conf.d" \
           "${TARGET_ROOT}/etc/systemd/system.conf.d" \
           "${TARGET_ROOT}/usr/lib/systemd/system-sleep" \
           "${TARGET_ROOT}/etc/NetworkManager/conf.d" "${TARGET_ROOT}/usr/local/sbin" \
           "${TARGET_ROOT}/usr/local/bin" "${TARGET_ROOT}/var/lib/${BOARD}-fan" \
           "${TARGET_ROOT}/etc/dconf/profile" "${TARGET_ROOT}/etc/dconf/db/local.d" \
           "${TARGET_ROOT}/etc/dconf/db/gdm.d/locks"

# Shared cross-board runtime overlays (rootfs/common/overlay-base)
install -m 0755 "${OVERLAY_DIR}/systemd/system-sleep/qcom-fv-adbd-resume" \
    "${TARGET_ROOT}/usr/lib/systemd/system-sleep/qcom-fv-adbd-resume"
install -m 0644 "${OVERLAY_DIR}/modprobe.d/qcom-fv-tc956x.conf" \
    "${TARGET_ROOT}/etc/modprobe.d/qcom-fv-tc956x.conf"
install -m 0644 "${OVERLAY_DIR}/udev/61-qcom-vpu-dec.rules" \
    "${TARGET_ROOT}/etc/udev/rules.d/61-qcom-vpu-dec.rules"
install -m 0644 "${OVERLAY_DIR}/udev/62-qcom-fv-rfkill.rules" \
    "${TARGET_ROOT}/etc/udev/rules.d/62-qcom-fv-rfkill.rules"
install -m 0644 "${OVERLAY_DIR}/udev/72-qcom-fv-seat-headless.rules" \
    "${TARGET_ROOT}/etc/udev/rules.d/72-qcom-fv-seat-headless.rules"
install -m 0644 "${OVERLAY_DIR}/udev/90-qcom-fv-display-ondemand.rules" \
    "${TARGET_ROOT}/etc/udev/rules.d/90-qcom-fv-display-ondemand.rules"
install -m 0644 "${OVERLAY_DIR}/udev/99-z-qcom-fv-udc-nowants.rules" \
    "${TARGET_ROOT}/etc/udev/rules.d/99-z-qcom-fv-udc-nowants.rules"
install -m 0644 "${OVERLAY_DIR}/sysctl.d/60-qcom-fv-console-loglevel.conf" \
    "${TARGET_ROOT}/etc/sysctl.d/60-qcom-fv-console-loglevel.conf"
install -m 0644 "${OVERLAY_DIR}/sysctl.d/90-qcom-fv.conf" \
    "${TARGET_ROOT}/etc/sysctl.d/90-qcom-fv.conf"
install -d "${TARGET_ROOT}/etc/systemd/system/getty@tty1.service.d" \
           "${TARGET_ROOT}/etc/systemd/system/serial-getty@.service.d" \
           "${TARGET_ROOT}/etc/systemd/system/serial-getty@ttyGS0.service.d"
install -m 0644 "${OVERLAY_DIR}/systemd/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf" \
    "${TARGET_ROOT}/etc/systemd/system/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf"
install -m 0644 "${OVERLAY_DIR}/systemd/serial-getty@.service.d/10-qcom-fv-serial-nonblock.conf" \
    "${TARGET_ROOT}/etc/systemd/system/serial-getty@.service.d/10-qcom-fv-serial-nonblock.conf"
install -m 0644 "${OVERLAY_DIR}/systemd/serial-getty@ttyGS0.service.d/10-qcom-fv-ttygs0-guard.conf" \
    "${TARGET_ROOT}/etc/systemd/system/serial-getty@ttyGS0.service.d/10-qcom-fv-ttygs0-guard.conf"
if ! chroot "${TARGET_ROOT}" dpkg-divert --list /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf 2>/dev/null | grep -Fq /etc/NetworkManager/conf.d/00-default-wifi-powersave-on.conf; then
    chroot "${TARGET_ROOT}" dpkg-divert --package qcom-fv-rootfs --quiet --add --rename \
        --divert /etc/NetworkManager/conf.d/00-default-wifi-powersave-on.conf \
        /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
fi
install -m 0644 "${OVERLAY_DIR}/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf" \
    "${TARGET_ROOT}/etc/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf"
install -d "${TARGET_ROOT}/etc/NetworkManager/dispatcher.d"
install -o 0 -g 0 -m 0755 "${OVERLAY_DIR}/NetworkManager/dispatcher.d/20-qcom-fv-dsa-policy-routing" \
    "${TARGET_ROOT}/etc/NetworkManager/dispatcher.d/20-qcom-fv-dsa-policy-routing"
install -m 0644 "${OVERLAY_DIR}/systemd/logind.conf.d/90-qcom-fv-powerkey.conf" \
    "${TARGET_ROOT}/etc/systemd/logind.conf.d/90-qcom-fv-powerkey.conf"
install -m 0644 "${OVERLAY_DIR}/polkit/40-qcom-fv-remote-desktop.rules" \
    "${TARGET_ROOT}/etc/polkit-1/rules.d/40-qcom-fv-remote-desktop.rules"
if [[ -f "${OVERLAY_DIR}/apparmor/local-lsusb" ]]; then
    install -d "${TARGET_ROOT}/etc/apparmor.d/local"
    install -m 0644 "${OVERLAY_DIR}/apparmor/local-lsusb" \
        "${TARGET_ROOT}/etc/apparmor.d/local/lsusb"
fi
install -d "${TARGET_ROOT}/etc/systemd/system/udisks2.service.d"
install -m 0644 "${OVERLAY_DIR}/systemd/udisks2.service.d/10-qcom-fv-path.conf" \
    "${TARGET_ROOT}/etc/systemd/system/udisks2.service.d/10-qcom-fv-path.conf"
install -d "${TARGET_ROOT}/etc/systemd/system/user@.service.d"
install -m 0644 "${OVERLAY_DIR}/systemd/user@.service.d/10-qcom-fv-reap-gdm.conf" \
    "${TARGET_ROOT}/etc/systemd/system/user@.service.d/10-qcom-fv-reap-gdm.conf"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-display-ondemand.sh" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-display-ondemand.sh"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-grd-setup.sh" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-grd-setup.sh"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-status-led.sh" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-status-led.sh"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-chrome-flags-sync" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-chrome-flags-sync"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-osk-ext-sync" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-osk-ext-sync"
install -d "${TARGET_ROOT}/usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit"
install -m 0644 "${OVERLAY_DIR}/gnome-shell/extensions/qcom-fv-touch-osk@devkit/metadata.json" \
    "${TARGET_ROOT}/usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit/metadata.json"
install -m 0644 "${OVERLAY_DIR}/gnome-shell/extensions/qcom-fv-touch-osk@devkit/extension.js" \
    "${TARGET_ROOT}/usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit/extension.js"
install -m 0644 "${OVERLAY_DIR}/gnome-shell/extensions/qcom-fv-touch-osk@devkit/stylesheet.css" \
    "${TARGET_ROOT}/usr/share/gnome-shell/extensions/qcom-fv-touch-osk@devkit/stylesheet.css"
install -d "${TARGET_ROOT}/usr/share/qcom-fv-chrome-extensions/qcom-fv-fullscreen-fix"
install -m 0644 "${OVERLAY_DIR}/chrome/extensions/qcom-fv-fullscreen-fix/manifest.json" \
    "${TARGET_ROOT}/usr/share/qcom-fv-chrome-extensions/qcom-fv-fullscreen-fix/manifest.json"
install -m 0644 "${OVERLAY_DIR}/chrome/extensions/qcom-fv-fullscreen-fix/fullscreen-fix.css" \
    "${TARGET_ROOT}/usr/share/qcom-fv-chrome-extensions/qcom-fv-fullscreen-fix/fullscreen-fix.css"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-colord-srgb-sync" \
    "${TARGET_ROOT}/usr/local/bin/qcom-fv-colord-srgb-sync"
install -d "${TARGET_ROOT}/etc/xdg/autostart"
install -m 0644 "${OVERLAY_DIR}/autostart/qcom-fv-colord-srgb.desktop" \
    "${TARGET_ROOT}/etc/xdg/autostart/qcom-fv-colord-srgb.desktop"
install -m 0644 "${OVERLAY_DIR}/apt/90qcom-fv-chrome-flags" \
    "${TARGET_ROOT}/etc/apt/apt.conf.d/90qcom-fv-chrome-flags"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-eject-wrapper.sh" \
    "${TARGET_ROOT}/usr/local/bin/eject"
install -m 0755 "${OVERLAY_DIR}/scripts/reboot_to_bootloader_clean" \
    "${TARGET_ROOT}/usr/local/sbin/reboot_to_bootloader_clean"
install -d "${TARGET_ROOT}/usr/lib/systemd/system-generators"
install -m 0755 "${OVERLAY_DIR}/systemd/generators/qcom-fv-slot-mounts-generator" \
    "${TARGET_ROOT}/usr/lib/systemd/system-generators/qcom-fv-slot-mounts-generator"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-factory-id.py" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-factory-id"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-dsa-policy-route.py" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-dsa-policy-route"
install -m 0755 "${OVERLAY_DIR}/scripts/qcom-fv-bt-ready.sh" \
    "${TARGET_ROOT}/usr/local/sbin/qcom-fv-bt-ready.sh"
install -m 0755 "${OVERLAY_DIR}/scripts/fv-ap" \
    "${TARGET_ROOT}/usr/local/bin/fv-ap"
install -m 0600 "${OVERLAY_DIR}/config/fv-ap.conf" \
    "${TARGET_ROOT}/etc/fv-ap.conf"
install -d "${TARGET_ROOT}/etc/udev/rules.d"
install -m 0644 "${OVERLAY_DIR}/udev/70-qcom-fv-factory-mac.rules" \
    "${TARGET_ROOT}/etc/udev/rules.d/70-qcom-fv-factory-mac.rules"
for shared_unit in qcom-fv-display-ondemand.service qcom-fv-firstboot-grd.service \
                   qcom-fv-hdmi-in-bridge.service \
                   qcom-fv-rdp-proxy.socket qcom-fv-rdp-proxy.service \
                   qcom-fv-status-led.service qcom-fv-usb-gadget-setup.service \
                   qcom-fv-usb-gadget-watch.service qcom-fv-usb-ncm-dhcp.service \
                   qcom-fv-user-reap@.service qcom-fv-powerkey.service \
                   fan-control.service fv-ap.service; do
    install -m 0644 "${OVERLAY_DIR}/systemd/${shared_unit}" \
        "${TARGET_ROOT}/etc/systemd/system/${shared_unit}"
done

mkdir -p "${TARGET_ROOT}/usr/local/lib" "${TARGET_ROOT}/usr/local/sbin"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -o /usr/local/sbin/fan-control -x c - -x none -lm < "${OVERLAY_DIR}/src/fan-control.c"
chmod 0755 "${TARGET_ROOT}/usr/local/sbin/fan-control"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -o /usr/local/sbin/qcom-fv-powerkey -x c - < "${OVERLAY_DIR}/src/qcom-fv-powerkey.c"
chmod 0755 "${TARGET_ROOT}/usr/local/sbin/qcom-fv-powerkey"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -pthread -o /usr/local/sbin/qcom-fv-hdmi-in-bridge -x c - < "${OVERLAY_DIR}/src/qcom-fv-hdmi-in-bridge.c"
chmod 0755 "${TARGET_ROOT}/usr/local/sbin/qcom-fv-hdmi-in-bridge"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-adbd-shell.so -x c - -ldl < "${OVERLAY_DIR}/src/qcom-fv-adbd-shell.c"
chmod 0644 "${TARGET_ROOT}/usr/local/lib/qcom-fv-adbd-shell.so"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-grd-rdpgfx.so -x c - -x none -ldl -lpthread < "${OVERLAY_DIR}/src/qcom-fv-grd-rdpgfx.c"
chmod 0644 "${TARGET_ROOT}/usr/local/lib/qcom-fv-grd-rdpgfx.so"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-gdm-atfork.so -x c - -x none -ldl -lpthread < "${OVERLAY_DIR}/src/qcom-fv-gdm-atfork.c"
chmod 0644 "${TARGET_ROOT}/usr/local/lib/qcom-fv-gdm-atfork.so"
chroot "${TARGET_ROOT}" gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-mutter-scale.so -x c - -x none -ldl < "${OVERLAY_DIR}/src/qcom-fv-mutter-scale.c"
chmod 0644 "${TARGET_ROOT}/usr/local/lib/qcom-fv-mutter-scale.so"
install -d "${TARGET_ROOT}/etc/systemd/system/gdm.service.d" \
           "${TARGET_ROOT}/etc/systemd/user/org.gnome.Shell@.service.d"
install -m 0644 "${OVERLAY_DIR}/systemd/gdm.service.d/10-qcom-fv-gdm-atfork.conf" \
    "${TARGET_ROOT}/etc/systemd/system/gdm.service.d/10-qcom-fv-gdm-atfork.conf"
install -m 0644 "${OVERLAY_DIR}/systemd/org.gnome.Shell@.service.d/10-qcom-fv-mutter-scale.conf" \
    "${TARGET_ROOT}/etc/systemd/user/org.gnome.Shell@.service.d/10-qcom-fv-mutter-scale.conf"
for grd_dropin_dir in \
    "${TARGET_ROOT}/etc/systemd/system/gnome-remote-desktop.service.d" \
    "${TARGET_ROOT}/etc/systemd/user/gnome-remote-desktop.service.d" \
    "${TARGET_ROOT}/etc/systemd/user/gnome-remote-desktop-handover.service.d" \
    "${TARGET_ROOT}/etc/systemd/user/gnome-remote-desktop-headless.service.d"; do
    install -d "${grd_dropin_dir}"
    install -m 0644 "${OVERLAY_DIR}/systemd/gnome-remote-desktop-rdpgfx.conf" \
        "${grd_dropin_dir}/10-qcom-fv-rdpgfx.conf"
done
install -m 0644 "${OVERLAY_DIR}/systemd/gnome-remote-desktop-system.conf" \
    "${TARGET_ROOT}/etc/systemd/system/gnome-remote-desktop.service.d/10-qcom-fv-system.conf"
install -d "${TARGET_ROOT}/etc/systemd/user/wireplumber.service.d" \
           "${TARGET_ROOT}/etc/wireplumber/wireplumber.conf.d" \
           "${TARGET_ROOT}/usr/share/wireplumber/scripts"
install -m 0644 "${OVERLAY_DIR}/systemd/wireplumber.service.d/10-qcom-fv-gdm-video-only.conf" \
    "${TARGET_ROOT}/etc/systemd/user/wireplumber.service.d/10-qcom-fv-gdm-video-only.conf"
install -m 0644 "${OVERLAY_DIR}/wireplumber/50-qcom-fv-alsa-popfree.conf" \
    "${TARGET_ROOT}/etc/wireplumber/wireplumber.conf.d/50-qcom-fv-alsa-popfree.conf"
install -m 0644 "${OVERLAY_DIR}/wireplumber/scripts/qcom-fv-rdp-audio.lua" \
    "${TARGET_ROOT}/usr/share/wireplumber/scripts/qcom-fv-rdp-audio.lua"

sed -i \
  -e 's/^# "\\eOH": beginning-of-line/"\\eOH": beginning-of-line/' \
  -e 's/^# "\\eOF": end-of-line/"\\eOF": end-of-line/' \
  -e 's/^# "\\e\[H": beginning-of-line/"\\e[H": beginning-of-line/' \
  -e 's/^# "\\e\[F": end-of-line/"\\e[F": end-of-line/' \
  -e 's/^# "\\e\[5~": history-search-backward/"\\e[5~": history-search-backward/' \
  -e 's/^# "\\e\[6~": history-search-forward/"\\e[6~": history-search-forward/' \
  "${TARGET_ROOT}/etc/inputrc"

if [[ -f "${TARGET_ROOT}/usr/share/misc/pci.ids" ]]; then
    install -d "${TARGET_ROOT}/usr/share/hwdata"
    ln -snf /usr/share/misc/pci.ids "${TARGET_ROOT}/usr/share/hwdata/pci.ids"
fi

# Standard FastRPC / QAIRT DSP shell symlinks backed by /dsp (dsp_a partition)
install -d "${TARGET_ROOT}/usr/lib/dsp" "${TARGET_ROOT}/usr/lib/rfsa" \
           "${TARGET_ROOT}/etc/profile.d" "${TARGET_ROOT}/etc/ld.so.conf.d" \
           "${TARGET_ROOT}/etc/environment.d" "${TARGET_ROOT}/etc/tmpfiles.d" \
           "${TARGET_ROOT}/usr/share/drirc.d"
ln -snf /dsp/cdsp "${TARGET_ROOT}/usr/lib/dsp/cdsp"
ln -snf /dsp/adsp "${TARGET_ROOT}/usr/lib/dsp/adsp"
ln -snf /dsp/cdsp/fastrpc_shell_3 "${TARGET_ROOT}/usr/lib/dsp/fastrpc_shell_3"
ln -snf /dsp/cdsp/fastrpc_shell_unsigned_3 "${TARGET_ROOT}/usr/lib/dsp/fastrpc_shell_unsigned_3"
ln -snf /dsp/adsp/fastrpc_shell_0 "${TARGET_ROOT}/usr/lib/dsp/fastrpc_shell_0"
ln -snf /usr/lib/dsp "${TARGET_ROOT}/usr/lib/rfsa/adsp"
install -m 0644 "${OVERLAY_DIR}/profile.d/qcom-fv-gpu-opencl.sh" "${TARGET_ROOT}/etc/profile.d/qcom-fv-gpu-opencl.sh"
install -m 0644 "${OVERLAY_DIR}/drirc.d/10-qcom-fv-adreno.conf" "${TARGET_ROOT}/usr/share/drirc.d/10-qcom-fv-adreno.conf"
install -m 0644 "${OVERLAY_DIR}/environment.d/60-qcom-fv-gpu.conf" "${TARGET_ROOT}/etc/environment.d/60-qcom-fv-gpu.conf"
install -m 0644 "${OVERLAY_DIR}/tmpfiles.d/90-qcom-fv-mm-tune.conf" "${TARGET_ROOT}/etc/tmpfiles.d/90-qcom-fv-mm-tune.conf"
QAIRT_AISTACK_ROOT="${TARGET_ROOT}/opt/qcom/aistack/qairt"
rm -rf "${TARGET_ROOT}/opt/qairt"
_parse_qairt_sdk_yaml_ver() {
    local yml="$1" v="" b=""
    [[ -f "${yml}" ]] || return 0
    v="$(sed -n "s/^[[:space:]]*version[[:space:]]*:[[:space:]]*['\"]*\\([0-9][0-9A-Za-z._-]*\\)['\"]*[[:space:]]*$/\\1/p" "${yml}" | head -n 1)"
    b="$(sed -n "s/^[[:space:]]*build_id[[:space:]]*:[[:space:]]*['\"]*\\([0-9]\\{6\\}\\)[0-9]*['\"]*[[:space:]]*$/\\1/p" "${yml}" | head -n 1)"
    if [[ -n "${v}" && -n "${b}" && "${v}" != *.*.*.* ]]; then
        printf '%s.%s\n' "${v}" "${b}"
    elif [[ -n "${v}" ]]; then
        printf '%s\n' "${v}"
    fi
}

if [[ -n "${QAIRT_SRC:-}" && -e "${QAIRT_SRC}" ]]; then
    mkdir -p "${QAIRT_AISTACK_ROOT}"
    if [[ -d "${QAIRT_SRC}" ]]; then
        qairt_ver="$(basename "${QAIRT_SRC}")"
        qairt_ver="${qairt_ver#qairt-}"
        if [[ ( "${qairt_ver}" == "qairt" || "${qairt_ver}" == "QAIRT" ) && -f "${QAIRT_SRC}/sdk.yaml" ]]; then
            parsed_ver="$(_parse_qairt_sdk_yaml_ver "${QAIRT_SRC}/sdk.yaml")"
            [[ -n "${parsed_ver}" ]] && qairt_ver="${parsed_ver}"
        fi
        rm -rf "${QAIRT_AISTACK_ROOT:?}/${qairt_ver}"
        cp -a "${QAIRT_SRC}" "${QAIRT_AISTACK_ROOT}/${qairt_ver}"
    elif [[ -f "${QAIRT_SRC}" ]]; then
        tmp_qairt_extract="${QAIRT_AISTACK_ROOT}/.extract.$$"
        rm -rf "${tmp_qairt_extract}"
        mkdir -p "${tmp_qairt_extract}"
        case "${QAIRT_SRC,,}" in
            *.zip)
                python3 -m zipfile -e "${QAIRT_SRC}" "${tmp_qairt_extract}"
                ;;
            *)
                tar -xf "${QAIRT_SRC}" -C "${tmp_qairt_extract}"
                ;;
        esac
        # Handle archives wrapped as <ver>/, qairt-<ver>/, qairt/<ver>/, or flat top-level SDK contents
        if [[ -d "${tmp_qairt_extract}/lib" && -d "${tmp_qairt_extract}/bin" ]]; then
            qairt_ver="$(_parse_qairt_sdk_yaml_ver "${tmp_qairt_extract}/sdk.yaml")"
            if [[ -z "${qairt_ver}" ]]; then
                qairt_ver="$(basename "${QAIRT_SRC}")"
                qairt_ver="${qairt_ver%.tar.gz}"; qairt_ver="${qairt_ver%.tar.xz}"; qairt_ver="${qairt_ver%.tar.zst}"
                qairt_ver="${qairt_ver%.tgz}"; qairt_ver="${qairt_ver%.txz}"; qairt_ver="${qairt_ver%.tar}"; qairt_ver="${qairt_ver%.zip}"
                qairt_ver="${qairt_ver#qairt-}"; qairt_ver="${qairt_ver#v}"
            fi
            rm -rf "${QAIRT_AISTACK_ROOT:?}/${qairt_ver}"
            mv "${tmp_qairt_extract}" "${QAIRT_AISTACK_ROOT}/${qairt_ver}"
        elif [[ -d "${tmp_qairt_extract}/qairt" ]] && [[ ! -d "${tmp_qairt_extract}/qairt/lib" ]]; then
            for qd in "${tmp_qairt_extract}/qairt"/*; do
                [[ -d "${qd}" ]] || continue
                qairt_ver="$(basename "${qd}")"
                qairt_ver="${qairt_ver#qairt-}"
                rm -rf "${QAIRT_AISTACK_ROOT:?}/${qairt_ver}"
                mv "${qd}" "${QAIRT_AISTACK_ROOT}/${qairt_ver}"
            done
        else
            for qd in "${tmp_qairt_extract}"/*; do
                [[ -d "${qd}" ]] || continue
                qairt_ver="$(basename "${qd}")"
                qairt_ver="${qairt_ver#qairt-}"
                rm -rf "${QAIRT_AISTACK_ROOT:?}/${qairt_ver}"
                mv "${qd}" "${QAIRT_AISTACK_ROOT}/${qairt_ver}"
            done
        fi
        rm -rf "${tmp_qairt_extract}"
    fi
fi

latest_qairt_dir=""
if [[ -d "${QAIRT_AISTACK_ROOT}" ]]; then
    latest_qairt_dir="$(
        find "${QAIRT_AISTACK_ROOT}" -mindepth 1 -maxdepth 1 -type d 2>/dev/null \
            | LC_ALL=C sort -V \
            | tail -n 1
    )"
fi
if [[ -n "${latest_qairt_dir}" && -d "${latest_qairt_dir}" ]]; then
    latest_qairt_ver="$(basename "${latest_qairt_dir}")"
    {
        for qlib_name in aarch64-oe-linux-gcc11.2 aarch64-ubuntu-gcc9.4 aarch64-oe-linux-gcc9.3; do
            if [[ -d "${latest_qairt_dir}/lib/${qlib_name}" ]]; then
                printf '/opt/qcom/aistack/qairt/%s/lib/%s\n' "${latest_qairt_ver}" "${qlib_name}"
            fi
        done
        for qlib in "${latest_qairt_dir}/lib"/aarch64-*linux* "${latest_qairt_dir}/lib"/aarch64-ubuntu*; do
            [[ -d "${qlib}" ]] || continue
            qlib_name="$(basename "${qlib}")"
            case "${qlib_name}" in
                aarch64-oe-linux-gcc11.2|aarch64-ubuntu-gcc9.4|aarch64-oe-linux-gcc9.3) continue ;;
                *android*|*windows*) continue ;;
            esac
            printf '/opt/qcom/aistack/qairt/%s/lib/%s\n' "${latest_qairt_ver}" "${qlib_name}"
        done
    } > "${TARGET_ROOT}/etc/ld.so.conf.d/qairt.conf"
    for qd in "${QAIRT_AISTACK_ROOT}"/*; do
        [[ -d "${qd}" ]] || continue
        chmod -R a+rX "${qd}"
        if [[ -d "${qd}/bin" ]]; then
            find -L "${qd}/bin" -type f -exec chmod 0755 {} +
        fi
    done
    chroot "${TARGET_ROOT}" ldconfig 2>/dev/null || true
else
    rm -f "${TARGET_ROOT}/etc/ld.so.conf.d/qairt.conf"
fi

# Do not pre-seed static developer monitors.xml; let Mutter negotiate native EDID preferred modes.
rm -f "${TARGET_ROOT}/home/${DEFAULT_USER}/.config/monitors.xml" \
      "${TARGET_ROOT}/var/lib/gdm3/.config/monitors.xml" \
      "${TARGET_ROOT}/etc/xdg/monitors.xml"

# Board-specific policies & helpers (rootfs/board-packages/<board>)
install -m 0644 "${BOARD_DIR}/fan/fan-control.conf" "${TARGET_ROOT}/etc/fan-control.conf"
install -m 0644 "${BOARD_DIR}/modprobe.d/"*.conf "${TARGET_ROOT}/etc/modprobe.d/"
install -m 0644 "${BOARD_DIR}/udev/60-fastrpc.rules" "${TARGET_ROOT}/etc/udev/rules.d/60-fastrpc.rules"
install -m 0644 "${BOARD_DIR}/udev/90-${BOARD}-ufs-boot-luns.rules" "${TARGET_ROOT}/etc/udev/rules.d/90-${BOARD}-ufs-boot-luns.rules"
install -m 0644 "${BOARD_DIR}/systemd/system.conf.d/10-${BOARD}-watchdog.conf" \
    "${TARGET_ROOT}/etc/systemd/system.conf.d/10-${BOARD}-watchdog.conf"
install -m 0644 "${OVERLAY_DIR}/profile.d/qcom-fv-qairt-dsp.sh" "${TARGET_ROOT}/etc/profile.d/qcom-fv-qairt-dsp.sh"
rm -f "${TARGET_ROOT}/etc/profile.d/${BOARD}-qairt-dsp.sh"

install -m 0755 "${BOARD_DIR}/scripts/${BOARD}-network-loader.sh" "${TARGET_ROOT}/usr/local/sbin/${BOARD}-network-loader.sh"
install -m 0755 "${BOARD_DIR}/scripts/${BOARD}-usb-gadget-setup.sh" "${TARGET_ROOT}/usr/local/sbin/qcom-fv-usb-gadget-setup.sh"
install -m 0755 "${BOARD_DIR}/scripts/${BOARD}-usb-gadget-watch.sh" "${TARGET_ROOT}/usr/local/sbin/qcom-fv-usb-gadget-watch.sh"
install -m 0755 "${BOARD_DIR}/scripts/${BOARD}-lscpu-wrapper.py" "${TARGET_ROOT}/usr/local/bin/lscpu"

if [[ "${BOARD}" == "fv01" ]]; then
    install -m 0644 "${BOARD_DIR}/modules-load.d/"*.conf "${TARGET_ROOT}/etc/modules-load.d/"
    install -m 0644 "${BOARD_DIR}/config/fv01-dtoverlay.conf" "${TARGET_ROOT}/etc/fv01-dtoverlay.conf"
    install -d "${TARGET_ROOT}/etc/profile.d" "${TARGET_ROOT}/etc/environment.d" "${TARGET_ROOT}/etc/default"
    install -m 0644 "${BOARD_DIR}/default/fv01-wifi-regdom" "${TARGET_ROOT}/etc/default/fv01-wifi-regdom"
    install -m 0644 "${BOARD_DIR}/profile.d/fv01-vaapi.sh" "${TARGET_ROOT}/etc/profile.d/fv01-vaapi.sh"
    install -m 0644 "${BOARD_DIR}/environment.d/60-fv01-vaapi.conf" "${TARGET_ROOT}/etc/environment.d/60-fv01-vaapi.conf"
    if [[ -f "${BOARD_DIR}/chrome/chrome-flags.conf" ]]; then
        install -d "${TARGET_ROOT}/etc/opt/chrome"
        install -m 0644 "${BOARD_DIR}/chrome/chrome-flags.conf" "${TARGET_ROOT}/etc/opt/chrome/chrome-flags.conf"
    fi
    install -m 0755 "${BOARD_DIR}/scripts/fv01-dtoverlay" "${TARGET_ROOT}/usr/local/bin/fv01-dtoverlay"
    install -m 0755 "${BOARD_DIR}/scripts/fv01-eud" "${TARGET_ROOT}/usr/local/sbin/fv01-eud"
    install -m 0755 "${BOARD_DIR}/scripts/fv01-wifi-regdom" "${TARGET_ROOT}/usr/local/sbin/fv01-wifi-regdom"

    for unit in fv01-network-loader.service fv01-wifi-regdom.service fv01-renesas-usb3.service fv01-bt-ready.service \
                fv01-dtoverlay.service fv01-firstboot-ssh.service adsprpcd.service cdsprpcd.service; do
        install -m 0644 "${BOARD_DIR}/systemd/${unit}" "${TARGET_ROOT}/etc/systemd/system/${unit}"
    done

    for grd_dir in \
        "${TARGET_ROOT}/etc/systemd/system/gnome-remote-desktop.service.d" \
        "${TARGET_ROOT}/etc/systemd/user/gnome-remote-desktop.service.d" \
        "${TARGET_ROOT}/etc/systemd/user/gnome-remote-desktop-handover.service.d" \
        "${TARGET_ROOT}/etc/systemd/user/gnome-remote-desktop-headless.service.d"; do
        install -d "${grd_dir}"
        install -m 0644 "${BOARD_DIR}/systemd/dropins/10-fv01-grd-enable.conf" \
            "${grd_dir}/10-fv01-grd-enable.conf"
    done

    cat > "${TARGET_ROOT}/etc/systemd/system/fv01-firstboot-setcaps.service" << 'EOF'
[Unit]
Description=Apply Deferred File Capabilities on First Boot (EXT4_FS_SECURITY)
ConditionPathExists=/etc/fv01-firstboot-setcaps.sh
Before=multi-user.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c '/etc/fv01-firstboot-setcaps.sh && rm -f /etc/fv01-firstboot-setcaps.sh'

[Install]
WantedBy=multi-user.target
EOF

    install -d "${TARGET_ROOT}/usr/share/alsa/ucm2/Qualcomm/qcs6490/QCS6490-FV01" \
               "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8250"
    install -m 0644 "${BOARD_DIR}/ucm2/Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf"
    install -m 0644 "${BOARD_DIR}/ucm2/Qualcomm/qcs6490/QCS6490-FV01/HiFi.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/Qualcomm/qcs6490/QCS6490-FV01/HiFi.conf"
    ln -snf "../../Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8250/QCS6490-FV01.conf"
    ln -snf "../../Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8250/sm8250.conf"
    ADBD_DESC="FV01 FunctionFS Composite NCM+ADB"
else
    install -m 0644 "${BOARD_DIR}/udev/71-fv04-wlan-powersave.rules" "${TARGET_ROOT}/etc/udev/rules.d/71-fv04-wlan-powersave.rules"
    install -m 0644 "${BOARD_DIR}/NetworkManager/conf.d/60-fv04-wifi-powersave.conf" \
        "${TARGET_ROOT}/etc/NetworkManager/conf.d/60-fv04-wifi-powersave.conf"
    install -d "${TARGET_ROOT}/etc/systemd/sleep.conf.d" "${TARGET_ROOT}/etc/default"
    install -m 0644 "${BOARD_DIR}/systemd/sleep.conf.d/90-fv04-s2idle.conf" \
        "${TARGET_ROOT}/etc/systemd/sleep.conf.d/90-fv04-s2idle.conf"
    install -m 0644 "${BOARD_DIR}/default/fv04-wifi-regdom" "${TARGET_ROOT}/etc/default/fv04-wifi-regdom"
    install -m 0644 "${BOARD_DIR}/profile.d/fv04-gpu-flicker.sh" "${TARGET_ROOT}/etc/profile.d/fv04-gpu-flicker.sh"
    install -m 0644 "${BOARD_DIR}/profile.d/fv04-vaapi.sh" "${TARGET_ROOT}/etc/profile.d/fv04-vaapi.sh"
    install -m 0644 "${BOARD_DIR}/environment.d/65-fv04-gpu-flicker.conf" "${TARGET_ROOT}/etc/environment.d/65-fv04-gpu-flicker.conf"
    install -m 0644 "${BOARD_DIR}/environment.d/60-fv04-vaapi.conf" "${TARGET_ROOT}/etc/environment.d/60-fv04-vaapi.conf"
    if [[ -f "${BOARD_DIR}/chrome/chrome-flags.conf" ]]; then
        install -d "${TARGET_ROOT}/etc/opt/chrome"
        install -m 0644 "${BOARD_DIR}/chrome/chrome-flags.conf" "${TARGET_ROOT}/etc/opt/chrome/chrome-flags.conf"
    fi

    ln -snf qcom-fv-bt-ready.sh "${TARGET_ROOT}/usr/local/sbin/fv04-bt-ready.sh"
    install -m 0755 "${BOARD_DIR}/scripts/fv04-wifi-regdom" "${TARGET_ROOT}/usr/local/sbin/fv04-wifi-regdom"

    for unit in fv04-network-loader.service fv04-wifi-regdom.service fv04-bt-ready.service \
                fv04-firstboot-ssh.service adsprpcd.service cdsprpcd.service; do
        install -m 0644 "${BOARD_DIR}/systemd/${unit}" "${TARGET_ROOT}/etc/systemd/system/${unit}"
    done

    install -d "${TARGET_ROOT}/etc/systemd/system/gnome-remote-desktop.service.d"
    install -m 0644 "${BOARD_DIR}/systemd/dropins/10-fv04-grd-enable.conf" \
        "${TARGET_ROOT}/etc/systemd/system/gnome-remote-desktop.service.d/10-fv04-grd-enable.conf"

    install -d "${TARGET_ROOT}/usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04" \
               "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8550"
    install -m 0644 "${BOARD_DIR}/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf"
    install -m 0644 "${BOARD_DIR}/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf"
    ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8550/QCS8550-FV04.conf"
    ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8550/sm8550.conf"
    ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
        "${TARGET_ROOT}/usr/share/alsa/ucm2/conf.d/sm8550/faiot-FAIOTFV04A8550PF1QCS8550.conf"
    ADBD_DESC="FV04 FunctionFS Composite NCM+ADB+ACM"
fi

chroot "${TARGET_ROOT}" /usr/local/sbin/qcom-fv-chrome-flags-sync || true
chroot "${TARGET_ROOT}" /usr/local/sbin/qcom-fv-osk-ext-sync || true

rm -rf "${TARGET_ROOT}/etc/systemd/system/adbd.service.d"
ADBD_BIN="/usr/lib/android-sdk/platform-tools/adbd"
if [[ ! -x "${TARGET_ROOT}${ADBD_BIN}" ]]; then
    ADBD_BIN="$(chroot "${TARGET_ROOT}" which adbd || echo /usr/bin/adbd)"
fi
cat > "${TARGET_ROOT}/etc/systemd/system/adbd.service" << EOF
[Unit]
Description=Android Debug Bridge Daemon (${ADBD_DESC})
After=qcom-fv-usb-gadget-setup.service
Requires=qcom-fv-usb-gadget-setup.service
ConditionPathExists=/dev/usb-ffs/adb
StartLimitIntervalSec=0

[Service]
Type=notify
Environment="LD_PRELOAD=/usr/local/lib/qcom-fv-adbd-shell.so"
ExecStart=${ADBD_BIN}
Restart=always
RestartSec=0.2

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "${TARGET_ROOT}/etc/systemd/system/adbd.service"

if [[ -f "${TARGET_ROOT}/etc/gdm3/custom.conf" ]]; then
    cat > "${TARGET_ROOT}/etc/gdm3/custom.conf" << 'EOF'
[daemon]
InitialSetupEnable=false
WaylandEnable=true
AutomaticLoginEnable=false

[security]

[xdmcp]

[chooser]

[debug]
EOF
fi
chroot "${TARGET_ROOT}" systemctl --global mask \
    gnome-initial-setup-first-login.service \
    gnome-initial-setup-upgrade-login.service \
    gnome-initial-setup-copy-worker.service 2>/dev/null || true

cat > "${TARGET_ROOT}/etc/dconf/profile/user" << 'EOF'
user-db:user
system-db:local
EOF
if [[ -f "${TARGET_ROOT}/etc/dconf/profile/ibus" ]] && ! grep -qx "system-db:local" "${TARGET_ROOT}/etc/dconf/profile/ibus"; then
    echo "system-db:local" >> "${TARGET_ROOT}/etc/dconf/profile/ibus"
fi
install -m 0644 "${OVERLAY_DIR}/dconf/99-qcom-fv-power.gschema.override" \
    "${TARGET_ROOT}/usr/share/glib-2.0/schemas/99-qcom-fv-power.gschema.override"
chroot "${TARGET_ROOT}" glib-compile-schemas --strict /usr/share/glib-2.0/schemas
install -m 0644 "${OVERLAY_DIR}/dconf/00-qcom-fv-power" \
    "${TARGET_ROOT}/etc/dconf/db/local.d/00-qcom-fv-power"
install -m 0644 "${OVERLAY_DIR}/dconf/profile-gdm" \
    "${TARGET_ROOT}/etc/dconf/profile/gdm"
install -m 0644 "${OVERLAY_DIR}/dconf/00-qcom-fv-gdm" \
    "${TARGET_ROOT}/etc/dconf/db/gdm.d/00-qcom-fv-gdm"
install -m 0644 "${OVERLAY_DIR}/dconf/locks/00-qcom-fv-gdm" \
    "${TARGET_ROOT}/etc/dconf/db/gdm.d/locks/00-qcom-fv-gdm"
chroot "${TARGET_ROOT}" dconf update

cat > "${TARGET_ROOT}/etc/apt/apt.conf.d/10periodic" << 'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Download-Upgradeable-Packages "0";
APT::Periodic::AutocleanInterval "0";
EOF
cat > "${TARGET_ROOT}/etc/apt/apt.conf.d/20auto-upgrades" << 'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Download-Upgradeable-Packages "0";
APT::Periodic::AutocleanInterval "0";
APT::Periodic::Unattended-Upgrade "0";
EOF
install -m 0644 "${OVERLAY_DIR}/apt/99-qcom-fv-no-auto-updates" \
    "${TARGET_ROOT}/etc/apt/apt.conf.d/99-qcom-fv-no-auto-updates"
if [[ -f "${TARGET_ROOT}/etc/update-manager/release-upgrades" ]]; then
    sed -i 's/^Prompt=.*/Prompt=never/' "${TARGET_ROOT}/etc/update-manager/release-upgrades"
fi
if [[ -f "${TARGET_ROOT}/etc/xdg/autostart/update-notifier.desktop" ]] && \
   ! grep -q '^X-GNOME-Autostart-enabled=' "${TARGET_ROOT}/etc/xdg/autostart/update-notifier.desktop"; then
    echo "X-GNOME-Autostart-enabled=false" >> "${TARGET_ROOT}/etc/xdg/autostart/update-notifier.desktop"
fi
echo "ENABLED=0" > "${TARGET_ROOT}/etc/default/motd-news"

echo "[8/8] Enabling systemd services & on-demand desktop target (multi-user.target)..."
mkdir -p "${TARGET_ROOT}/var/lib/systemd/timesync" "${TARGET_ROOT}/var/lib/dbus" "${TARGET_ROOT}/var/lib/fan-control"
touch "${TARGET_ROOT}/var/lib/systemd/timesync/clock"
chroot "${TARGET_ROOT}" chown -R systemd-timesync:systemd-timesync /var/lib/systemd/timesync 2>/dev/null || true
echo "auto" > "${TARGET_ROOT}/var/lib/fan-control/state"

if [[ "${BOARD}" == "fv01" ]]; then
    rm -f "${TARGET_ROOT}/etc/ssh/"ssh_host_*
    : > "${TARGET_ROOT}/etc/machine-id"
    chmod 0444 "${TARGET_ROOT}/etc/machine-id"
    ln -snf /etc/machine-id "${TARGET_ROOT}/var/lib/dbus/machine-id"
    BOARD_ENABLED_UNITS=(
        fv01-dtoverlay.service
        fv01-wifi-regdom.service
        fv01-renesas-usb3.service
        fv01-firstboot-setcaps.service
        fv01-firstboot-ssh.service
        serial-getty@ttyGS0.service
    )
else
    rm -f "${TARGET_ROOT}/etc/ssh/"ssh_host_*
    : > "${TARGET_ROOT}/etc/machine-id"
    chmod 0444 "${TARGET_ROOT}/etc/machine-id"
    ln -snf /etc/machine-id "${TARGET_ROOT}/var/lib/dbus/machine-id"
    BOARD_ENABLED_UNITS=(
        fv04-wifi-regdom.service
        fv04-firstboot-ssh.service
        serial-getty@ttyGS0.service
    )
fi

chroot "${TARGET_ROOT}" systemctl set-default multi-user.target
chroot "${TARGET_ROOT}" systemctl enable \
    NetworkManager.service \
    wpa_supplicant.service \
    systemd-timesyncd.service \
    systemd-resolved.service \
    bluetooth.service \
    "${BOARD}-bt-ready.service" \
    "${BOARD}-network-loader.service" \
    qcom-fv-status-led.service \
    qcom-fv-display-ondemand.service \
    qcom-fv-firstboot-grd.service \
    qcom-fv-hdmi-in-bridge.service \
    qcom-fv-rdp-proxy.socket \
    qcom-fv-usb-gadget-setup.service \
    adbd.service \
    qcom-fv-usb-gadget-watch.service \
    qcom-fv-usb-ncm-dhcp.service \
    qcom-fv-powerkey.service \
    fan-control.service \
    adsprpcd.service \
    cdsprpcd.service \
    "${BOARD_ENABLED_UNITS[@]}"

chroot "${TARGET_ROOT}" systemctl enable ssh.socket 2>/dev/null || chroot "${TARGET_ROOT}" systemctl enable ssh.service || true
chroot "${TARGET_ROOT}" systemctl disable \
    gdm.service \
    gnome-remote-desktop.service \
    fv-ap.service \
    hostapd.service \
    ModemManager.service \
    nvmf-autoconnect.service \
    pd-mapper.service \
    cups-browsed.service \
    cups.service \
    cups.socket \
    cups.path \
    apt-daily.timer \
    apt-daily-upgrade.timer \
    unattended-upgrades.service \
    update-notifier-download.timer \
    update-notifier-motd.timer \
    fwupd-refresh.timer \
    motd-news.timer \
    ua-timer.timer 2>/dev/null || true
chroot "${TARGET_ROOT}" systemctl mask hostapd.service 2>/dev/null || true

if chroot "${TARGET_ROOT}" systemctl list-unit-files qrtr-ns.service >/dev/null 2>&1; then
    chroot "${TARGET_ROOT}" systemctl enable qrtr-ns.service || true
fi

chroot "${TARGET_ROOT}" ldconfig
ln -snf ../run/systemd/resolve/stub-resolv.conf "${TARGET_ROOT}/etc/resolv.conf"
sync
echo "PROVISION_UBUNTU2604_OK (${BOARD})"

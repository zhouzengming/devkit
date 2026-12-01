#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Provision Clean Generic Ubuntu 26.04 LTS (resolute) Official GNOME Wayland Rootfs
# for FAIOT / AidLux FV04 (QCS8550 / A8550PF1).
#
# Expects target rootfs mounted at $TARGET_ROOT (default: /mnt/fv04-ubuntu2604).
# Reads shared & FV04 overlays from $STAGE_DIR if staged there, or directly from the repo tree.
# Default policy (aligned 1:1 with FV01 production):
#   - On-demand GNOME 50 Wayland desktop (multi-user.target default, AutomaticLogin=false;
#     auto-starts GDM when HDMI/DP connected, 0 desktop RAM overhead when headless)
#   - Boot white breath x3 -> steady dim green brightness=1 -> off on shutdown
#   - Power button short-press default = 'nothing' (unlocked in GNOME Settings)
#   - Background APT auto-updates & NetworkManager connectivity telemetry disabled
#   - Default 16GB Optane swap disabled (SWAP_SPEC=none, vm.swappiness=60)
set -euo pipefail
umask 0022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOTFS="$(cd "$SCRIPT_DIR/../.." && pwd)"
REPO_ROOT="$(cd "$REPO_ROOTFS/.." && pwd)"

TARGET_ROOT="${TARGET_ROOT:-/mnt/fv04-ubuntu2604}"
STAGE_DIR="${STAGE_DIR:-/tmp/fv04-rootfs-stage}"
if [ -d "$STAGE_DIR/firmware" ]; then
    FIRMWARE_STAGE_DIR="${FIRMWARE_STAGE_DIR:-$STAGE_DIR/firmware}"
else
    FIRMWARE_STAGE_DIR="${FIRMWARE_STAGE_DIR:-$REPO_ROOT/firmware/staging/fv04}"
fi
if [ -d "$STAGE_DIR/overlay-base" ]; then
    OVERLAY_DIR="${OVERLAY_DIR:-$STAGE_DIR/overlay-base}"
else
    OVERLAY_DIR="${OVERLAY_DIR:-$REPO_ROOTFS/common/overlay-base}"
fi
if [ -d "$STAGE_DIR/fv04" ]; then
    BOARD_DIR="${BOARD_DIR:-$STAGE_DIR/fv04}"
else
    BOARD_DIR="${BOARD_DIR:-$REPO_ROOTFS/board-packages/fv04}"
fi
if [ -d "$STAGE_DIR/userspace-src" ]; then
    USERSPACE_SRC_DIR="${USERSPACE_SRC_DIR:-$STAGE_DIR/userspace-src}"
else
    USERSPACE_SRC_DIR="${USERSPACE_SRC_DIR:-$REPO_ROOTFS/common/userspace-src}"
fi

ROOT_UUID="${ROOT_UUID:-}"
SWAP_SPEC="${SWAP_SPEC:-none}"
MIGRATE_WIFI="${MIGRATE_WIFI:-0}"
DEFAULT_USER="${DEFAULT_USER:-ubuntu}"
DEFAULT_PASS="${DEFAULT_PASS:-password}"

echo "[1/8] Preparing chroot mounts and policy-rc.d..."
mountpoint -q "$TARGET_ROOT"
mountpoint -q "$TARGET_ROOT/dev"     || mount --bind /dev "$TARGET_ROOT/dev"
mountpoint -q "$TARGET_ROOT/dev/pts" || mount --bind /dev/pts "$TARGET_ROOT/dev/pts"
mountpoint -q "$TARGET_ROOT/proc"    || mount -t proc proc "$TARGET_ROOT/proc"
mountpoint -q "$TARGET_ROOT/sys"     || mount -t sysfs sys "$TARGET_ROOT/sys"
mountpoint -q "$TARGET_ROOT/run"     || mount -t tmpfs -o mode=0755 tmpfs "$TARGET_ROOT/run"

mkdir -p "$TARGET_ROOT/run/systemd/resolve"
cat > "$TARGET_ROOT/run/systemd/resolve/stub-resolv.conf" << 'EOF'
nameserver 223.5.5.5
nameserver 114.114.114.114
EOF
ln -snf ../run/systemd/resolve/stub-resolv.conf "$TARGET_ROOT/etc/resolv.conf"

cat > "$TARGET_ROOT/usr/sbin/policy-rc.d" << 'EOF'
#!/bin/sh
exit 101
EOF
chmod 0755 "$TARGET_ROOT/usr/sbin/policy-rc.d"

echo "[2/8] Installing Ubuntu 26.04 GNOME Wayland & FV04 hardware packages..."
mkdir -p "$TARGET_ROOT/etc/apt/preferences.d"
cat > "$TARGET_ROOT/etc/apt/preferences.d/nosnap.pref" << 'EOF'
# Pure native .deb Ubuntu GNOME Wayland desktop on mainline ARM64 kernel
Package: snapd
Pin: release a=*
Pin-Priority: -10

# Suppress Ubuntu background telemetry/crash-reporting & cloud-init metadata delays on devboard
Package: ubuntu-report ubuntu-insights popularity-contest whoopsie apport cloud-init cloud-init-base
Pin: release a=*
Pin-Priority: -10
EOF
chroot "$TARGET_ROOT" dpkg --purge --force-all snapd ubuntu-report ubuntu-insights popularity-contest whoopsie apport cloud-init cloud-init-base 2>/dev/null || true
mkdir -p "$TARGET_ROOT/etc/cloud"
touch "$TARGET_ROOT/etc/cloud/cloud-init.disabled"

chroot "$TARGET_ROOT" env DEBIAN_FRONTEND=noninteractive dpkg --configure -a
chroot "$TARGET_ROOT" env DEBIAN_FRONTEND=noninteractive apt-get update -qq
chroot "$TARGET_ROOT" env DEBIAN_FRONTEND=noninteractive apt-get install -y \
    systemd systemd-sysv systemd-timesyncd systemd-resolved dbus udev kmod acl \
    sudo locales tzdata ca-certificates dconf-cli \
    iproute2 iputils-ping net-tools ethtool iw wireless-regdb wpasupplicant \
    network-manager openssh-server dnsmasq-base adbd curl wget rsync \
    protection-domain-mapper qrtr-tools \
    bluez rfkill alsa-utils alsa-ucm-conf pipewire pipewire-alsa pipewire-pulse \
    wireplumber libspa-0.2-bluetooth \
    parted gdisk e2fsprogs dosfstools btrfs-progs nvme-cli pciutils usbutils \
    i2c-tools gpiod lm-sensors util-linux psmisc file lsof htop vim git python3 \
    device-tree-compiler \
    build-essential autoconf automake libtool pkg-config libyaml-dev libbsd-dev \
    ubuntu-desktop-minimal gdm3 gnome-shell fonts-noto-cjk \
    mesa-vulkan-drivers libegl-mesa0 libgl1-mesa-dri \
    mesa-opencl-icd clinfo opencl-headers ocl-icd-opencl-dev \
    glslang-tools spirv-tools vulkan-validationlayers libgbm-dev libdrm-dev \
    mesa-utils vulkan-tools glmark2-es2-wayland wayland-utils v4l-utils \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav ffmpeg \
    docker.io apparmor apparmor-utils nftables can-utils wireguard-tools \
    cifs-utils nfs-common cryptsetup

install -m 0644 "$OVERLAY_DIR/apt/nokernel.pref" "$TARGET_ROOT/etc/apt/preferences.d/nokernel.pref"
rm -f "$TARGET_ROOT/usr/sbin/policy-rc.d"
chroot "$TARGET_ROOT" apt-get clean

echo "[3/8] Configuring locale, timezone, hostname, /etc/hosts, and /etc/fstab..."
echo "fv04-ubuntu" > "$TARGET_ROOT/etc/hostname"
cat > "$TARGET_ROOT/etc/hosts" << 'EOF'
127.0.0.1       localhost
127.0.1.1       fv04-ubuntu
::1             localhost ip6-localhost ip6-loopback
ff02::1         ip6-allnodes
ff02::2         ip6-allrouters
EOF

chroot "$TARGET_ROOT" locale-gen en_US.UTF-8 zh_CN.UTF-8
cat > "$TARGET_ROOT/etc/default/locale" << 'EOF'
LANG=en_US.UTF-8
EOF
ln -snf /usr/share/zoneinfo/Asia/Shanghai "$TARGET_ROOT/etc/localtime"
echo "Asia/Shanghai" > "$TARGET_ROOT/etc/timezone"

mkdir -p "$TARGET_ROOT/dsp" "$TARGET_ROOT/firmware" "$TARGET_ROOT/bt_firmware" "$TARGET_ROOT/vendor"
ln -snf /dsp "$TARGET_ROOT/vendor/dsp"

cat > "$TARGET_ROOT/etc/fstab" << 'EOF'
# FV04 Ubuntu 26.04 LTS (Optane NVMe swap intentionally disabled by default)
EOF
if [ -n "$ROOT_UUID" ] && [ "$ROOT_UUID" != "loop" ]; then
    printf 'UUID=%s  /  ext4  defaults,noatime,errors=remount-ro  0  1\n' "$ROOT_UUID" >> "$TARGET_ROOT/etc/fstab"
fi
cat >> "$TARGET_ROOT/etc/fstab" << 'EOF'
/dev/disk/by-partlabel/dsp_a        /dsp          ext4  ro,nofail,x-systemd.device-timeout=30s  0  2
/dev/disk/by-partlabel/modem_a      /firmware     vfat  ro,nofail,x-systemd.device-timeout=30s  0  2
/dev/disk/by-partlabel/bluetooth_a  /bt_firmware  vfat  ro,nofail,x-systemd.device-timeout=30s  0  2
EOF
if [ -n "$SWAP_SPEC" ] && [ "$SWAP_SPEC" != "none" ]; then
    printf '%s  none  swap  sw,pri=100,discard=once,nofail,x-systemd.device-timeout=5s  0  0\n' "$SWAP_SPEC" >> "$TARGET_ROOT/etc/fstab"
fi

echo "[4/8] Creating default OEM admin user (${DEFAULT_USER})..."
chroot "$TARGET_ROOT" /bin/sh -c 'getent group fastrpc >/dev/null || groupadd -r fastrpc'
chroot "$TARGET_ROOT" /bin/sh -c "id -u ${DEFAULT_USER} >/dev/null 2>&1 || useradd -m -u 1000 -s /bin/bash ${DEFAULT_USER}"
for grp in adm dialout cdrom sudo audio dip video plugdev netdev input render fastrpc docker; do
    if chroot "$TARGET_ROOT" getent group "$grp" >/dev/null 2>&1; then
        chroot "$TARGET_ROOT" usermod -aG "$grp" "$DEFAULT_USER"
    fi
done
printf '%s:%s\n' "$DEFAULT_USER" "$DEFAULT_PASS" | chroot "$TARGET_ROOT" chpasswd
mkdir -p "$TARGET_ROOT/home/${DEFAULT_USER}/.config"
chroot "$TARGET_ROOT" chown -R "${DEFAULT_USER}:${DEFAULT_USER}" "/home/${DEFAULT_USER}/.config"

mkdir -p "$TARGET_ROOT/etc/NetworkManager/system-connections"
if [ "$MIGRATE_WIFI" = "1" ]; then
    for nmf in /etc/NetworkManager/system-connections/*.nmconnection; do
        [ -f "$nmf" ] || continue
        cp -f "$nmf" "$TARGET_ROOT/etc/NetworkManager/system-connections/"
    done
    chmod 0600 "$TARGET_ROOT/etc/NetworkManager/system-connections/"*.nmconnection 2>/dev/null || true
    chown root:root "$TARGET_ROOT/etc/NetworkManager/system-connections/"*.nmconnection 2>/dev/null || true
fi

mkdir -p "$TARGET_ROOT/etc/netplan"
rm -f "$TARGET_ROOT/etc/netplan/"*.yaml
cat > "$TARGET_ROOT/etc/netplan/01-network-manager-all.yaml" << 'EOF'
network:
  version: 2
  renderer: NetworkManager
EOF
chmod 0600 "$TARGET_ROOT/etc/netplan/01-network-manager-all.yaml"

echo "[5/8] Populating mainline kernel modules (/lib/modules/7.3.1-fv04) & FV04 firmware..."
mkdir -p "$TARGET_ROOT/lib/modules" "$TARGET_ROOT/lib/firmware" "$TARGET_ROOT/boot"
if [ -d /lib/modules/7.3.1-fv04 ]; then
    cp -a /lib/modules/7.3.1-fv04 "$TARGET_ROOT/lib/modules/"
    chmod 0755 "$TARGET_ROOT/lib/modules/7.3.1-fv04"
    chroot "$TARGET_ROOT" depmod -a 7.3.1-fv04
fi
if [ -f /boot/vmlinuz-7.3.1-fv04 ]; then
    cp -af /boot/vmlinuz-7.3.1-fv04 "$TARGET_ROOT/boot/vmlinuz-7.3.1-fv04"
elif [ -f /boot/Image-7.3.1-fv04 ]; then
    cp -af /boot/Image-7.3.1-fv04 "$TARGET_ROOT/boot/vmlinuz-7.3.1-fv04"
fi
if [ -f /boot/qcs8550-fv04.dtb ]; then
    cp -af /boot/qcs8550-fv04.dtb "$TARGET_ROOT/boot/qcs8550-fv04.dtb"
fi
if [ -f "$STAGE_DIR/extlinux/extlinux.conf" ]; then
    install -d "$TARGET_ROOT/boot/extlinux"
    install -m 0644 "$STAGE_DIR/extlinux/extlinux.conf" "$TARGET_ROOT/boot/extlinux/extlinux.conf"
elif [ -f "$REPO_ROOT/uefi/esp-grub/fv04/extlinux.conf" ]; then
    install -d "$TARGET_ROOT/boot/extlinux"
    install -m 0644 "$REPO_ROOT/uefi/esp-grub/fv04/extlinux.conf" "$TARGET_ROOT/boot/extlinux/extlinux.conf"
fi

for fw_item in /lib/firmware/*; do
    [ -e "$fw_item" ] || continue
    base="$(basename "$fw_item")"
    [ "$base" = ".debug" ] && continue
    if [ -L "$fw_item" ]; then
        # Materialize /lib/firmware/qca instead of broken relative symlinks if needed
        mkdir -p "$TARGET_ROOT/lib/firmware/$base"
        cp -aL "$fw_item/." "$TARGET_ROOT/lib/firmware/$base/" 2>/dev/null || true
    elif [ -d "$fw_item" ]; then
        mkdir -p "$TARGET_ROOT/lib/firmware/$base"
        cp -a "$fw_item/." "$TARGET_ROOT/lib/firmware/$base/"
    elif [ ! -e "$TARGET_ROOT/lib/firmware/$base" ]; then
        cp -a "$fw_item" "$TARGET_ROOT/lib/firmware/$base"
    fi
done

# Overlay deterministic DevKit FV04 staged firmwares (including SECONDARY_MI2S_RX AudioReach tplg)
if [ -d "$FIRMWARE_STAGE_DIR" ]; then
    cp -af "$FIRMWARE_STAGE_DIR/." "$TARGET_ROOT/lib/firmware/"
fi

echo "[6/8] Building Qualcomm public FastRPC (adsprpcd, cdsprpcd, libcdsprpc) & Gunyah VMM..."
rm -rf "$TARGET_ROOT/tmp/fastrpc-build"
mkdir -p "$TARGET_ROOT/tmp/fastrpc-build"
cp -a "$USERSPACE_SRC_DIR/fastrpc-public" "$TARGET_ROOT/tmp/fastrpc-build/fastrpc-public"
cp -f "$USERSPACE_SRC_DIR/fastrpc-public-local.patch" "$TARGET_ROOT/tmp/fastrpc-build/"
cp -f "$USERSPACE_SRC_DIR/patch_fastrpc_listener_shutdown.py" "$TARGET_ROOT/tmp/fastrpc-build/"

chroot "$TARGET_ROOT" /bin/bash -c '
set -euo pipefail
umask 0022
find /tmp/fastrpc-build -path "*/.git" -prune -o -type f -exec sed -i "s/\r$//" {} +
cd /tmp/fastrpc-build/fastrpc-public
mkdir -p m4
patch -p1 --forward --batch < ../fastrpc-public-local.patch 2>/dev/null || true
python3 ../patch_fastrpc_listener_shutdown.py .
autoreconf -fi
./configure --prefix=/usr/local
make -j1
make install
echo "/usr/local/lib" > /etc/ld.so.conf.d/fastrpc-local.conf
ldconfig
'
rm -rf "$TARGET_ROOT/tmp/fastrpc-build"

if [ -d "$STAGE_DIR/gunyah-vmm" ]; then
    GUNYAH_VMM_DIR="$STAGE_DIR/gunyah-vmm"
else
    GUNYAH_VMM_DIR="$USERSPACE_SRC_DIR/gunyah-vmm"
fi
if [ -d "$GUNYAH_VMM_DIR" ]; then
    mkdir -p "$TARGET_ROOT/tmp/gunyah-build" "$TARGET_ROOT/opt/fv04-mainline/gunyah-vm"
    cp -a "$GUNYAH_VMM_DIR/." "$TARGET_ROOT/tmp/gunyah-build/"
    chroot "$TARGET_ROOT" gcc -O2 -Wall -Wextra -pthread -o /usr/local/bin/gunyah-vmm /tmp/gunyah-build/gunyah_vmm.c
    install -m 0755 "$GUNYAH_VMM_DIR/gunyah_pack_vm.py" "$TARGET_ROOT/usr/local/bin/gunyah-pack-vm"
    install -m 0644 "$GUNYAH_VMM_DIR/guest_vm.dts.in" "$TARGET_ROOT/opt/fv04-mainline/gunyah-vm/guest_vm.dts.in"
    rm -rf "$TARGET_ROOT/tmp/gunyah-build"
fi
if [ -d /opt/fv04-mainline/gunyah-vm ]; then
    cp -af /opt/fv04-mainline/gunyah-vm/. "$TARGET_ROOT/opt/fv04-mainline/gunyah-vm/"
fi

echo "[7/8] Installing shared overlay-base, FV04 board-packages, USB NCM+ADB+ACM gadget, and GNOME Wayland policies..."
install -d "$TARGET_ROOT/etc/modprobe.d" "$TARGET_ROOT/etc/modules-load.d" \
           "$TARGET_ROOT/etc/udev/rules.d" "$TARGET_ROOT/etc/sysctl.d" \
           "$TARGET_ROOT/etc/systemd/system" "$TARGET_ROOT/etc/systemd/logind.conf.d" \
           "$TARGET_ROOT/etc/systemd/system.conf.d" \
           "$TARGET_ROOT/usr/lib/systemd/system-sleep" \
           "$TARGET_ROOT/etc/NetworkManager/conf.d" "$TARGET_ROOT/usr/local/sbin" \
           "$TARGET_ROOT/usr/local/bin" "$TARGET_ROOT/var/lib/fv04-fan" \
           "$TARGET_ROOT/etc/dconf/profile" "$TARGET_ROOT/etc/dconf/db/local.d"

# Shared cross-board runtime overlays (rootfs/common/overlay-base)
install -m 0755 "$OVERLAY_DIR/systemd/system-sleep/qcom-fv-adbd-resume" \
    "$TARGET_ROOT/usr/lib/systemd/system-sleep/qcom-fv-adbd-resume"
install -m 0644 "$OVERLAY_DIR/modprobe.d/qcom-fv-tc956x.conf" \
    "$TARGET_ROOT/etc/modprobe.d/qcom-fv-tc956x.conf"
install -m 0644 "$OVERLAY_DIR/udev/61-qcom-vpu-dec.rules" \
    "$TARGET_ROOT/etc/udev/rules.d/61-qcom-vpu-dec.rules"
install -m 0644 "$OVERLAY_DIR/udev/90-qcom-fv-display-ondemand.rules" \
    "$TARGET_ROOT/etc/udev/rules.d/90-qcom-fv-display-ondemand.rules"
install -m 0644 "$OVERLAY_DIR/udev/99-z-qcom-fv-udc-nowants.rules" \
    "$TARGET_ROOT/etc/udev/rules.d/99-z-qcom-fv-udc-nowants.rules"
install -m 0644 "$OVERLAY_DIR/sysctl.d/60-qcom-fv-console-loglevel.conf" \
    "$TARGET_ROOT/etc/sysctl.d/60-qcom-fv-console-loglevel.conf"
install -m 0644 "$OVERLAY_DIR/sysctl.d/90-qcom-fv.conf" \
    "$TARGET_ROOT/etc/sysctl.d/90-qcom-fv.conf"
install -d "$TARGET_ROOT/etc/systemd/system/getty@tty1.service.d"
install -m 0644 "$OVERLAY_DIR/systemd/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf" \
    "$TARGET_ROOT/etc/systemd/system/getty@tty1.service.d/10-qcom-fv-tty1-hotplug.conf"
install -m 0644 "$OVERLAY_DIR/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf" \
    "$TARGET_ROOT/etc/NetworkManager/conf.d/90-qcom-fv-unmanaged.conf"
install -m 0644 "$OVERLAY_DIR/systemd/logind.conf.d/90-qcom-fv-powerkey.conf" \
    "$TARGET_ROOT/etc/systemd/logind.conf.d/90-qcom-fv-powerkey.conf"
install -d "$TARGET_ROOT/etc/systemd/system/udisks2.service.d"
install -m 0644 "$OVERLAY_DIR/systemd/udisks2.service.d/10-qcom-fv-path.conf" \
    "$TARGET_ROOT/etc/systemd/system/udisks2.service.d/10-qcom-fv-path.conf"
install -m 0755 "$OVERLAY_DIR/scripts/qcom-fv-display-ondemand.sh" \
    "$TARGET_ROOT/usr/local/sbin/qcom-fv-display-ondemand.sh"
install -m 0755 "$OVERLAY_DIR/scripts/qcom-fv-eject-wrapper.sh" \
    "$TARGET_ROOT/usr/local/bin/eject"
install -m 0755 "$OVERLAY_DIR/scripts/reboot_to_bootloader_clean" \
    "$TARGET_ROOT/usr/local/sbin/reboot_to_bootloader_clean"
install -m 0644 "$OVERLAY_DIR/systemd/qcom-fv-display-ondemand.service" \
    "$TARGET_ROOT/etc/systemd/system/qcom-fv-display-ondemand.service"

# FV04 board-specific policies & helpers (rootfs/board-packages/fv04)
install -m 0644 "$BOARD_DIR/modprobe.d/"*.conf "$TARGET_ROOT/etc/modprobe.d/"
install -m 0644 "$BOARD_DIR/udev/60-fastrpc.rules" "$TARGET_ROOT/etc/udev/rules.d/60-fastrpc.rules"
install -m 0644 "$BOARD_DIR/udev/71-fv04-wlan-powersave.rules" "$TARGET_ROOT/etc/udev/rules.d/71-fv04-wlan-powersave.rules"
install -m 0644 "$BOARD_DIR/udev/90-fv04-ufs-boot-luns.rules" "$TARGET_ROOT/etc/udev/rules.d/90-fv04-ufs-boot-luns.rules"
install -m 0644 "$BOARD_DIR/NetworkManager/conf.d/60-fv04-wifi-powersave.conf" \
    "$TARGET_ROOT/etc/NetworkManager/conf.d/60-fv04-wifi-powersave.conf"
install -d "$TARGET_ROOT/etc/tmpfiles.d"
install -m 0644 "$BOARD_DIR/tmpfiles.d/90-fv04-mm-tune.conf" \
    "$TARGET_ROOT/etc/tmpfiles.d/90-fv04-mm-tune.conf"
install -d "$TARGET_ROOT/etc/systemd/sleep.conf.d"
install -m 0644 "$BOARD_DIR/systemd/sleep.conf.d/90-fv04-s2idle.conf" \
    "$TARGET_ROOT/etc/systemd/sleep.conf.d/90-fv04-s2idle.conf"
install -m 0644 "$BOARD_DIR/systemd/system.conf.d/10-fv04-watchdog.conf" \
    "$TARGET_ROOT/etc/systemd/system.conf.d/10-fv04-watchdog.conf"
install -d "$TARGET_ROOT/etc/default"
install -m 0644 "$BOARD_DIR/default/fv04-wifi-regdom" "$TARGET_ROOT/etc/default/fv04-wifi-regdom"

install -m 0755 "$BOARD_DIR/scripts/fv04-network-loader.sh" "$TARGET_ROOT/usr/local/sbin/fv04-network-loader.sh"
install -m 0755 "$BOARD_DIR/scripts/fv04-status-led.sh" "$TARGET_ROOT/usr/local/sbin/fv04-status-led.sh"
install -m 0755 "$BOARD_DIR/scripts/fv04-bt-ready.sh" "$TARGET_ROOT/usr/local/sbin/fv04-bt-ready.sh"
install -m 0755 "$BOARD_DIR/scripts/fv04-wifi-regdom" "$TARGET_ROOT/usr/local/sbin/fv04-wifi-regdom"
install -m 0755 "$BOARD_DIR/scripts/fv04-usb-gadget-setup.sh" "$TARGET_ROOT/usr/local/sbin/fv04-usb-gadget-setup.sh"
install -m 0755 "$BOARD_DIR/scripts/fv04-usb-gadget-watch.sh" "$TARGET_ROOT/usr/local/sbin/fv04-usb-gadget-watch.sh"
install -m 0755 "$BOARD_DIR/scripts/fv04-fan-key-toggle-dual.py" "$TARGET_ROOT/usr/local/sbin/fv04-fan-key-toggle"
install -m 0755 "$BOARD_DIR/scripts/fv04-lscpu-wrapper.py" "$TARGET_ROOT/usr/local/bin/lscpu"
install -m 0755 "$BOARD_DIR/scripts/fv04-grd-setup.sh" "$TARGET_ROOT/usr/local/sbin/fv04-grd-setup.sh"

mkdir -p "$TARGET_ROOT/usr/local/lib"
chroot "$TARGET_ROOT" gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /usr/local/lib/qcom-fv-adbd-shell.so -x c - -ldl < "$OVERLAY_DIR/src/qcom-fv-adbd-shell.c"
chmod 0644 "$TARGET_ROOT/usr/local/lib/qcom-fv-adbd-shell.so"

sed -i \
  -e 's/^# "\\eOH": beginning-of-line/"\\eOH": beginning-of-line/' \
  -e 's/^# "\\eOF": end-of-line/"\\eOF": end-of-line/' \
  -e 's/^# "\\e\[H": beginning-of-line/"\\e[H": beginning-of-line/' \
  -e 's/^# "\\e\[F": end-of-line/"\\e[F": end-of-line/' \
  -e 's/^# "\\e\[5~": history-search-backward/"\\e[5~": history-search-backward/' \
  -e 's/^# "\\e\[6~": history-search-forward/"\\e[6~": history-search-forward/' \
  "$TARGET_ROOT/etc/inputrc"

if [ -f "$TARGET_ROOT/usr/share/misc/pci.ids" ]; then
    install -d "$TARGET_ROOT/usr/share/hwdata"
    ln -snf /usr/share/misc/pci.ids "$TARGET_ROOT/usr/share/hwdata/pci.ids"
fi

# Standard FastRPC / QAIRT DSP shell symlinks backed by /dsp (dsp_a partition)
install -d "$TARGET_ROOT/usr/lib/dsp" "$TARGET_ROOT/usr/lib/rfsa" \
           "$TARGET_ROOT/etc/profile.d" "$TARGET_ROOT/etc/ld.so.conf.d"
ln -snf /dsp/cdsp "$TARGET_ROOT/usr/lib/dsp/cdsp"
ln -snf /dsp/adsp "$TARGET_ROOT/usr/lib/dsp/adsp"
ln -snf /dsp/cdsp/fastrpc_shell_3 "$TARGET_ROOT/usr/lib/dsp/fastrpc_shell_3"
ln -snf /dsp/cdsp/fastrpc_shell_unsigned_3 "$TARGET_ROOT/usr/lib/dsp/fastrpc_shell_unsigned_3"
ln -snf /dsp/adsp/fastrpc_shell_0 "$TARGET_ROOT/usr/lib/dsp/fastrpc_shell_0"
ln -snf /usr/lib/dsp "$TARGET_ROOT/usr/lib/rfsa/adsp"
install -m 0644 "$BOARD_DIR/profile.d/fv04-qairt-dsp.sh" "$TARGET_ROOT/etc/profile.d/fv04-qairt-dsp.sh"
install -m 0644 "$OVERLAY_DIR/profile.d/qcom-fv-gpu-opencl.sh" "$TARGET_ROOT/etc/profile.d/qcom-fv-gpu-opencl.sh"
install -m 0644 "$BOARD_DIR/profile.d/fv04-vaapi.sh" "$TARGET_ROOT/etc/profile.d/fv04-vaapi.sh"
install -d "$TARGET_ROOT/etc/environment.d" "$TARGET_ROOT/usr/share/drirc.d"
install -m 0644 "$OVERLAY_DIR/drirc.d/10-qcom-fv-adreno.conf" "$TARGET_ROOT/usr/share/drirc.d/10-qcom-fv-adreno.conf"
install -m 0644 "$OVERLAY_DIR/environment.d/60-qcom-fv-gpu.conf" "$TARGET_ROOT/etc/environment.d/60-qcom-fv-gpu.conf"
install -m 0644 "$BOARD_DIR/environment.d/60-fv04-vaapi.conf" "$TARGET_ROOT/etc/environment.d/60-fv04-vaapi.conf"
if [ -f "$BOARD_DIR/chrome/chrome-flags.conf" ]; then
    install -d "$TARGET_ROOT/etc/opt/chrome"
    install -m 0644 "$BOARD_DIR/chrome/chrome-flags.conf" "$TARGET_ROOT/etc/opt/chrome/chrome-flags.conf"
fi
cat > "$TARGET_ROOT/etc/ld.so.conf.d/qairt.conf" << 'EOF'
/opt/qairt/lib/aarch64-oe-linux-gcc11.2
EOF

if [ -f "$OVERLAY_DIR/gnome/monitors.xml" ]; then
    install -d -m 0700 "$TARGET_ROOT/home/${DEFAULT_USER}/.config" "$TARGET_ROOT/var/lib/gdm3/.config"
    install -d -m 0755 "$TARGET_ROOT/etc/xdg"
    install -m 0644 "$OVERLAY_DIR/gnome/monitors.xml" "$TARGET_ROOT/home/${DEFAULT_USER}/.config/monitors.xml"
    install -m 0644 "$OVERLAY_DIR/gnome/monitors.xml" "$TARGET_ROOT/var/lib/gdm3/.config/monitors.xml"
    install -m 0644 "$OVERLAY_DIR/gnome/monitors.xml" "$TARGET_ROOT/etc/xdg/monitors.xml"
    chroot "$TARGET_ROOT" chown -R "${DEFAULT_USER}:${DEFAULT_USER}" "/home/${DEFAULT_USER}/.config"
    chroot "$TARGET_ROOT" chown -R gdm:gdm /var/lib/gdm3/.config 2>/dev/null || true
fi

for unit in fv04-network-loader.service fv04-status-led.service fv04-wifi-regdom.service \
            fv04-usb-gadget-setup.service fv04-usb-gadget-watch.service fv04-usb-ncm-dhcp.service \
            fv04-fan-key-toggle.service fv04-bt-ready.service fv04-firstboot-ssh.service \
            fv04-firstboot-grd.service adsprpcd.service cdsprpcd.service; do
    install -m 0644 "$BOARD_DIR/systemd/$unit" "$TARGET_ROOT/etc/systemd/system/$unit"
done

install -d "$TARGET_ROOT/etc/systemd/system/gnome-remote-desktop.service.d"
install -m 0644 "$BOARD_DIR/systemd/dropins/10-fv04-grd-enable.conf" \
    "$TARGET_ROOT/etc/systemd/system/gnome-remote-desktop.service.d/10-fv04-grd-enable.conf"

# Override Ubuntu adbd.service so fv04-usb-gadget-setup.service owns ConfigFS g1 (NCM + ADB + ACM)
# and interactive `adb shell` + `adb reboot bootloader` work natively via qcom-fv-adbd-shell.so.
rm -rf "$TARGET_ROOT/etc/systemd/system/adbd.service.d"
ADBD_BIN="/usr/lib/android-sdk/platform-tools/adbd"
if [ ! -x "$TARGET_ROOT$ADBD_BIN" ]; then
    ADBD_BIN="$(chroot "$TARGET_ROOT" which adbd || echo /usr/bin/adbd)"
fi
cat > "$TARGET_ROOT/etc/systemd/system/adbd.service" << EOF
[Unit]
Description=Android Debug Bridge Daemon (FV04 FunctionFS Composite NCM+ADB+ACM)
After=fv04-usb-gadget-setup.service
Requires=fv04-usb-gadget-setup.service
ConditionPathExists=/dev/usb-ffs/adb

[Service]
Type=notify
Environment="LD_PRELOAD=/usr/local/lib/qcom-fv-adbd-shell.so"
ExecStart=${ADBD_BIN}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$TARGET_ROOT/etc/systemd/system/adbd.service"

# Guard serial-getty@ttyGS0 so it only starts when ConfigFS acm.gs0 exists
mkdir -p "$TARGET_ROOT/etc/systemd/system/serial-getty@ttyGS0.service.d"
install -m 0644 "$BOARD_DIR/systemd/dropins/10-fv04-ttygs0-guard.conf" \
    "$TARGET_ROOT/etc/systemd/system/serial-getty@ttyGS0.service.d/10-fv04-ttygs0-guard.conf"

# Configure GDM3 Wayland login screen (AutomaticLogin disabled per user preference; started on-demand)
if [ -f "$TARGET_ROOT/etc/gdm3/custom.conf" ]; then
    cat > "$TARGET_ROOT/etc/gdm3/custom.conf" << 'EOF'
[daemon]
WaylandEnable=true
AutomaticLoginEnable=false

[security]

[xdmcp]

[chooser]

[debug]
EOF
fi

cat > "$TARGET_ROOT/etc/dconf/profile/user" << 'EOF'
user-db:user
system-db:local
EOF
if [ -f "$TARGET_ROOT/etc/dconf/profile/ibus" ] && ! grep -qx "system-db:local" "$TARGET_ROOT/etc/dconf/profile/ibus"; then
    echo "system-db:local" >> "$TARGET_ROOT/etc/dconf/profile/ibus"
fi
install -m 0644 "$OVERLAY_DIR/dconf/99-qcom-fv-power.gschema.override" \
    "$TARGET_ROOT/usr/share/glib-2.0/schemas/99-qcom-fv-power.gschema.override"
chroot "$TARGET_ROOT" glib-compile-schemas --strict /usr/share/glib-2.0/schemas
install -m 0644 "$OVERLAY_DIR/dconf/00-qcom-fv-power" \
    "$TARGET_ROOT/etc/dconf/db/local.d/00-qcom-fv-power"
chroot "$TARGET_ROOT" dconf update

# Disable background automatic APT/OS updates while keeping manual apt update/upgrade intact
cat > "$TARGET_ROOT/etc/apt/apt.conf.d/10periodic" << 'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Download-Upgradeable-Packages "0";
APT::Periodic::AutocleanInterval "0";
EOF
cat > "$TARGET_ROOT/etc/apt/apt.conf.d/20auto-upgrades" << 'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Download-Upgradeable-Packages "0";
APT::Periodic::AutocleanInterval "0";
APT::Periodic::Unattended-Upgrade "0";
EOF
install -m 0644 "$OVERLAY_DIR/apt/99-qcom-fv-no-auto-updates" \
    "$TARGET_ROOT/etc/apt/apt.conf.d/99-qcom-fv-no-auto-updates"
if [ -f "$TARGET_ROOT/etc/update-manager/release-upgrades" ]; then
    sed -i 's/^Prompt=.*/Prompt=never/' "$TARGET_ROOT/etc/update-manager/release-upgrades"
fi
if [ -f "$TARGET_ROOT/etc/xdg/autostart/update-notifier.desktop" ] && \
   ! grep -q '^X-GNOME-Autostart-enabled=' "$TARGET_ROOT/etc/xdg/autostart/update-notifier.desktop"; then
    echo "X-GNOME-Autostart-enabled=false" >> "$TARGET_ROOT/etc/xdg/autostart/update-notifier.desktop"
fi
echo "ENABLED=0" > "$TARGET_ROOT/etc/default/motd-news"

# Install dedicated FV04 ALSA AudioReach UCM2 profile (HDMI LT9611 + DP0 + WCD9385 Headphones/Headset)
install -d "$TARGET_ROOT/usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04" \
           "$TARGET_ROOT/usr/share/alsa/ucm2/conf.d/sm8550"
install -m 0644 "$BOARD_DIR/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf"
install -m 0644 "$BOARD_DIR/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/Qualcomm/sm8550/QCS8550-FV04/HiFi.conf"
ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/conf.d/sm8550/QCS8550-FV04.conf"
ln -snf "../../Qualcomm/sm8550/QCS8550-FV04/QCS8550-FV04.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/conf.d/sm8550/faiot-FAIOTFV04A8550PF1QCS8550.conf"

echo "[8/8] Enabling systemd services & on-demand desktop target (multi-user.target)..."
mkdir -p "$TARGET_ROOT/var/lib/systemd/timesync" "$TARGET_ROOT/var/lib/dbus"
touch "$TARGET_ROOT/var/lib/systemd/timesync/clock"
chroot "$TARGET_ROOT" chown -R systemd-timesync:systemd-timesync /var/lib/systemd/timesync 2>/dev/null || true
rm -f "$TARGET_ROOT/etc/ssh/"ssh_host_*
: > "$TARGET_ROOT/etc/machine-id"
chmod 0444 "$TARGET_ROOT/etc/machine-id"
ln -snf /etc/machine-id "$TARGET_ROOT/var/lib/dbus/machine-id"
echo "auto" > "$TARGET_ROOT/var/lib/fv04-fan/mode"

# On-demand display policy: default multi-user.target; qcom-fv-display-ondemand starts gdm when HDMI/DP connected
chroot "$TARGET_ROOT" systemctl set-default multi-user.target
chroot "$TARGET_ROOT" systemctl enable \
    NetworkManager.service \
    wpa_supplicant.service \
    systemd-timesyncd.service \
    systemd-resolved.service \
    bluetooth.service \
    fv04-bt-ready.service \
    fv04-wifi-regdom.service \
    fv04-firstboot-ssh.service \
    fv04-firstboot-grd.service \
    gnome-remote-desktop.service \
    fv04-network-loader.service \
    fv04-status-led.service \
    qcom-fv-display-ondemand.service \
    fv04-usb-gadget-setup.service \
    adbd.service \
    fv04-usb-gadget-watch.service \
    fv04-usb-ncm-dhcp.service \
    fv04-fan-key-toggle.service \
    adsprpcd.service \
    cdsprpcd.service \
    serial-getty@ttyGS0.service

chroot "$TARGET_ROOT" systemctl enable ssh.socket 2>/dev/null || chroot "$TARGET_ROOT" systemctl enable ssh.service || true
chroot "$TARGET_ROOT" systemctl disable \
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

if chroot "$TARGET_ROOT" systemctl list-unit-files qrtr-ns.service >/dev/null 2>&1; then
    chroot "$TARGET_ROOT" systemctl enable qrtr-ns.service || true
fi

chroot "$TARGET_ROOT" ldconfig
ln -snf ../run/systemd/resolve/stub-resolv.conf "$TARGET_ROOT/etc/resolv.conf"
sync
echo "PROVISION_FV04_UBUNTU2604_OK"

#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Provision Ubuntu 26.04 LTS (resolute) Official GNOME Wayland Rootfs for FV01 (QCS6490)
# Expects target rootfs mounted at $TARGET_ROOT (default: /mnt/nvme2604).
# Reads shared & FV01 overlays from $STAGE_DIR if staged there, or directly from the repo tree.
set -euo pipefail
umask 0022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOTFS="$(cd "$SCRIPT_DIR/../.." && pwd)"
REPO_ROOT="$(cd "$REPO_ROOTFS/.." && pwd)"

TARGET_ROOT="${TARGET_ROOT:-/mnt/nvme2604}"
STAGE_DIR="${STAGE_DIR:-/tmp/fv01-rootfs-stage}"
if [ -d "$STAGE_DIR/firmware" ]; then
    FIRMWARE_STAGE_DIR="${FIRMWARE_STAGE_DIR:-$STAGE_DIR/firmware}"
else
    FIRMWARE_STAGE_DIR="${FIRMWARE_STAGE_DIR:-$REPO_ROOT/firmware/staging/fv01}"
fi
if [ -d "$STAGE_DIR/overlay-base" ]; then
    OVERLAY_DIR="${OVERLAY_DIR:-$STAGE_DIR/overlay-base}"
else
    OVERLAY_DIR="${OVERLAY_DIR:-$REPO_ROOTFS/common/overlay-base}"
fi
if [ -d "$STAGE_DIR/fv01" ]; then
    BOARD_DIR="${BOARD_DIR:-$STAGE_DIR/fv01}"
else
    BOARD_DIR="${BOARD_DIR:-$REPO_ROOTFS/board-packages/fv01}"
fi
if [ -d "$STAGE_DIR/userspace-src" ]; then
    USERSPACE_SRC_DIR="${USERSPACE_SRC_DIR:-$STAGE_DIR/userspace-src}"
else
    USERSPACE_SRC_DIR="${USERSPACE_SRC_DIR:-$REPO_ROOTFS/common/userspace-src}"
fi

ROOT_UUID="${ROOT_UUID:-b9d1d9d9-51eb-4672-97ae-ec84ffcada54}"
SWAP_SPEC="${SWAP_SPEC:-none}"
DEFAULT_USER="${DEFAULT_USER:-ubuntu}"
DEFAULT_PASS="${DEFAULT_PASS:-password}"
MIGRATE_WIFI="${MIGRATE_WIFI:-0}"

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

echo "[2/8] Installing Ubuntu 26.04 GNOME Wayland & FV01 hardware packages..."
mkdir -p "$TARGET_ROOT/etc/apt/preferences.d"
cat > "$TARGET_ROOT/etc/apt/preferences.d/nosnap.pref" << 'EOF'
# Pure native .deb Ubuntu GNOME Wayland desktop on mainline ARM64 kernel
Package: snapd
Pin: release a=*
Pin-Priority: -10
EOF
chroot "$TARGET_ROOT" dpkg --purge --force-all snapd 2>/dev/null || true

# Defer file capability xattrs if host build kernel lacks CONFIG_EXT4_FS_SECURITY,
# then replay them automatically on first boot into mainline kernel (CONFIG_EXT4_FS_SECURITY=y).
if [ ! -f "$TARGET_ROOT/etc/fv01-firstboot-setcaps.sh" ]; then
    cat > "$TARGET_ROOT/etc/fv01-firstboot-setcaps.sh" << 'EOF'
#!/bin/sh
set -e
EOF
    chmod 0755 "$TARGET_ROOT/etc/fv01-firstboot-setcaps.sh"
fi
if [ -x "$TARGET_ROOT/usr/sbin/setcap" ] && [ ! -e "$TARGET_ROOT/usr/sbin/setcap.distrib" ]; then
    chroot "$TARGET_ROOT" dpkg-divert --local --rename --add /usr/sbin/setcap
    cat > "$TARGET_ROOT/usr/sbin/setcap" << 'EOF'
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
    chmod 0755 "$TARGET_ROOT/usr/sbin/setcap"
fi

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
    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav ffmpeg

install -m 0644 "$OVERLAY_DIR/apt/nokernel.pref" "$TARGET_ROOT/etc/apt/preferences.d/nokernel.pref"
rm -f "$TARGET_ROOT/usr/sbin/policy-rc.d"
if [ -e "$TARGET_ROOT/usr/sbin/setcap.distrib" ]; then
    rm -f "$TARGET_ROOT/usr/sbin/setcap"
    chroot "$TARGET_ROOT" dpkg-divert --local --rename --remove /usr/sbin/setcap
fi
chroot "$TARGET_ROOT" apt-get clean

echo "[3/8] Configuring locale, timezone, hostname, /etc/hosts, and /etc/fstab..."
echo "fv01-ubuntu" > "$TARGET_ROOT/etc/hostname"
cat > "$TARGET_ROOT/etc/hosts" << 'EOF'
127.0.0.1       localhost
127.0.1.1       fv01-ubuntu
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

mkdir -p "$TARGET_ROOT/dsp"
cat > "$TARGET_ROOT/etc/fstab" << EOF
# FV01 Ubuntu 26.04 LTS
UUID=${ROOT_UUID}  /     ext4  defaults,noatime,errors=remount-ro  0  1
/dev/disk/by-partlabel/dsp_a  /dsp  ext4  ro,nofail,x-systemd.device-timeout=5s  0  2
EOF
if [ -n "$SWAP_SPEC" ] && [ "$SWAP_SPEC" != "none" ]; then
    printf '%s  none  swap  sw,pri=100,discard=once,nofail,x-systemd.device-timeout=5s  0  0\n' "$SWAP_SPEC" >> "$TARGET_ROOT/etc/fstab"
fi

echo "[4/8] Creating default OEM admin user (${DEFAULT_USER})..."
chroot "$TARGET_ROOT" /bin/sh -c 'getent group fastrpc >/dev/null || groupadd -r fastrpc'
chroot "$TARGET_ROOT" /bin/sh -c "id -u ${DEFAULT_USER} >/dev/null 2>&1 || useradd -m -u 1000 -s /bin/bash ${DEFAULT_USER}"
for grp in adm dialout cdrom sudo video render audio plugdev netdev input fastrpc; do
    if chroot "$TARGET_ROOT" getent group "$grp" >/dev/null 2>&1; then
        chroot "$TARGET_ROOT" usermod -aG "$grp" "$DEFAULT_USER"
    fi
done
printf '%s:%s\n' "$DEFAULT_USER" "$DEFAULT_PASS" | chroot "$TARGET_ROOT" chpasswd
mkdir -p "$TARGET_ROOT/home/${DEFAULT_USER}/.config"
echo "yes" > "$TARGET_ROOT/home/${DEFAULT_USER}/.config/gnome-initial-setup-done"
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

# Ensure NetworkManager manages Ethernet and Wi-Fi on Ubuntu Desktop
mkdir -p "$TARGET_ROOT/etc/netplan"
rm -f "$TARGET_ROOT/etc/netplan/"*.yaml
cat > "$TARGET_ROOT/etc/netplan/01-network-manager-all.yaml" << 'EOF'
network:
  version: 2
  renderer: NetworkManager
EOF
chmod 0600 "$TARGET_ROOT/etc/netplan/01-network-manager-all.yaml"

echo "[5/8] Populating Qualcomm/FV01 firmware into /lib/firmware..."
mkdir -p "$TARGET_ROOT/lib/firmware/qcom/fv01" "$TARGET_ROOT/lib/firmware/qcom/vpu-2.0"
for fw_item in /lib/firmware/*; do
    [ -e "$fw_item" ] || continue
    base="$(basename "$fw_item")"
    [ "$base" = ".debug" ] && continue
    if [ -d "$fw_item" ]; then
        mkdir -p "$TARGET_ROOT/lib/firmware/$base"
        cp -a "$fw_item/." "$TARGET_ROOT/lib/firmware/$base/"
    elif [ ! -e "$TARGET_ROOT/lib/firmware/$base" ]; then
        cp -a "$fw_item" "$TARGET_ROOT/lib/firmware/$base"
    fi
done
if [ -d "$FIRMWARE_STAGE_DIR" ]; then
    cp -af "$FIRMWARE_STAGE_DIR/." "$TARGET_ROOT/lib/firmware/"
fi
for gfw in a660_sqe.fw a660_gmu.bin a660_zap.mdt a660_zap.b00 a660_zap.b01 a660_zap.b02 a660_zap.elf; do
    if [ -e "$TARGET_ROOT/lib/firmware/$gfw" ] && [ ! -e "$TARGET_ROOT/lib/firmware/qcom/$gfw" ]; then
        cp -a "$TARGET_ROOT/lib/firmware/$gfw" "$TARGET_ROOT/lib/firmware/qcom/$gfw"
    fi
done
if [ -e "$TARGET_ROOT/lib/firmware/a660_zap.elf" ] && [ ! -e "$TARGET_ROOT/lib/firmware/qcom/fv01/a660_zap.elf" ]; then
    cp -a "$TARGET_ROOT/lib/firmware/a660_zap.elf" "$TARGET_ROOT/lib/firmware/qcom/fv01/a660_zap.elf"
fi
if [ -e "$TARGET_ROOT/lib/firmware/K2026090.mem" ] && [ ! -e "$TARGET_ROOT/lib/firmware/renesas_usb_fw.mem" ]; then
    cp -a "$TARGET_ROOT/lib/firmware/K2026090.mem" "$TARGET_ROOT/lib/firmware/renesas_usb_fw.mem"
fi

echo "[6/8] Building Qualcomm public FastRPC (adsprpcd, cdsprpcd, libcdsprpc) natively in chroot..."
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
git apply --check ../fastrpc-public-local.patch 2>/dev/null && git apply ../fastrpc-public-local.patch || true
python3 ../patch_fastrpc_listener_shutdown.py .
autoreconf -fi
./configure --prefix=/usr/local
make -j"$(nproc)"
make install
echo "/usr/local/lib" > /etc/ld.so.conf.d/fastrpc-local.conf
ldconfig
'
rm -rf "$TARGET_ROOT/tmp/fastrpc-build"

echo "[7/8] Installing shared overlay-base, FV01 board-packages, USB NCM+ADB gadget, and GNOME Wayland policies..."
install -d "$TARGET_ROOT/etc/modprobe.d" "$TARGET_ROOT/etc/modules-load.d" \
           "$TARGET_ROOT/etc/udev/rules.d" "$TARGET_ROOT/etc/sysctl.d" \
           "$TARGET_ROOT/etc/systemd/system" "$TARGET_ROOT/etc/systemd/logind.conf.d" \
           "$TARGET_ROOT/etc/systemd/system.conf.d" \
           "$TARGET_ROOT/usr/lib/systemd/system-sleep" \
           "$TARGET_ROOT/etc/NetworkManager/conf.d" "$TARGET_ROOT/usr/local/sbin" \
           "$TARGET_ROOT/usr/local/bin" "$TARGET_ROOT/var/lib/fv01-fan" \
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

# FV01 board-specific policies & helpers (rootfs/board-packages/fv01)
install -m 0644 "$BOARD_DIR/modprobe.d/"*.conf "$TARGET_ROOT/etc/modprobe.d/"
install -m 0644 "$BOARD_DIR/modules-load.d/"*.conf "$TARGET_ROOT/etc/modules-load.d/"
install -m 0644 "$BOARD_DIR/udev/60-fastrpc.rules" "$TARGET_ROOT/etc/udev/rules.d/60-fastrpc.rules"
install -m 0644 "$BOARD_DIR/udev/90-fv01-ufs-boot-luns.rules" "$TARGET_ROOT/etc/udev/rules.d/90-fv01-ufs-boot-luns.rules"
install -m 0644 "$BOARD_DIR/systemd/system.conf.d/10-fv01-watchdog.conf" \
    "$TARGET_ROOT/etc/systemd/system.conf.d/10-fv01-watchdog.conf"
install -m 0644 "$BOARD_DIR/config/fv01-dtoverlay.conf" "$TARGET_ROOT/etc/fv01-dtoverlay.conf"

install -m 0755 "$BOARD_DIR/scripts/fv01-dtoverlay" "$TARGET_ROOT/usr/local/bin/fv01-dtoverlay"
install -m 0755 "$BOARD_DIR/scripts/fv01-eud" "$TARGET_ROOT/usr/local/sbin/fv01-eud"
install -m 0755 "$BOARD_DIR/scripts/fv01-network-loader.sh" "$TARGET_ROOT/usr/local/sbin/fv01-network-loader.sh"
install -m 0755 "$BOARD_DIR/scripts/fv01-status-led.sh" "$TARGET_ROOT/usr/local/sbin/fv01-status-led.sh"
install -m 0755 "$BOARD_DIR/scripts/fv01-usb-gadget-setup.sh" "$TARGET_ROOT/usr/local/sbin/fv01-usb-gadget-setup.sh"
install -m 0755 "$BOARD_DIR/scripts/fv01-usb-gadget-watch.sh" "$TARGET_ROOT/usr/local/sbin/fv01-usb-gadget-watch.sh"
install -m 0755 "$BOARD_DIR/scripts/fv01-fan-key-toggle" "$TARGET_ROOT/usr/local/sbin/fv01-fan-key-toggle"
install -m 0755 "$BOARD_DIR/scripts/fv01-lscpu-wrapper.py" "$TARGET_ROOT/usr/local/bin/lscpu"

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
install -m 0644 "$BOARD_DIR/profile.d/fv01-qairt-dsp.sh" "$TARGET_ROOT/etc/profile.d/fv01-qairt-dsp.sh"
install -m 0644 "$OVERLAY_DIR/profile.d/qcom-fv-gpu-opencl.sh" "$TARGET_ROOT/etc/profile.d/qcom-fv-gpu-opencl.sh"
install -d "$TARGET_ROOT/etc/environment.d" "$TARGET_ROOT/usr/share/drirc.d"
install -m 0644 "$OVERLAY_DIR/drirc.d/10-qcom-fv-adreno.conf" "$TARGET_ROOT/usr/share/drirc.d/10-qcom-fv-adreno.conf"
install -m 0644 "$OVERLAY_DIR/environment.d/60-qcom-fv-gpu.conf" "$TARGET_ROOT/etc/environment.d/60-qcom-fv-gpu.conf"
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

for unit in fv01-network-loader.service fv01-status-led.service \
            fv01-usb-gadget-setup.service fv01-usb-gadget-watch.service fv01-usb-ncm-dhcp.service \
            fv01-renesas-usb3.service fv01-fan-key-toggle.service fv01-bt-ready.service \
            fv01-dtoverlay.service adsprpcd.service cdsprpcd.service; do
    install -m 0644 "$BOARD_DIR/systemd/$unit" "$TARGET_ROOT/etc/systemd/system/$unit"
done

cat > "$TARGET_ROOT/etc/systemd/system/fv01-firstboot-setcaps.service" << 'EOF'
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

# Override Ubuntu adbd.service so fv01-usb-gadget-setup.service owns ConfigFS g1 (NCM + ADB)
# and interactive `adb shell` + `adb reboot bootloader` work natively via qcom-fv-adbd-shell.so.
rm -rf "$TARGET_ROOT/etc/systemd/system/adbd.service.d"
ADBD_BIN="/usr/lib/android-sdk/platform-tools/adbd"
if [ ! -x "$TARGET_ROOT$ADBD_BIN" ]; then
    ADBD_BIN="$(chroot "$TARGET_ROOT" which adbd || echo /usr/bin/adbd)"
fi
cat > "$TARGET_ROOT/etc/systemd/system/adbd.service" << EOF
[Unit]
Description=Android Debug Bridge Daemon (FV01 FunctionFS Composite NCM+ADB)
After=fv01-usb-gadget-setup.service
Requires=fv01-usb-gadget-setup.service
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

# Configure GDM3 Wayland login screen (AutomaticLogin disabled; started on-demand when display connected)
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

# Install dedicated FV01 ALSA UCM2 profile (WCD9385 3.5mm Headphones/Headset + VA DMIC)
install -d "$TARGET_ROOT/usr/share/alsa/ucm2/Qualcomm/qcs6490/QCS6490-FV01" \
           "$TARGET_ROOT/usr/share/alsa/ucm2/conf.d/sm8250"
install -m 0644 "$BOARD_DIR/ucm2/Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf"
install -m 0644 "$BOARD_DIR/ucm2/Qualcomm/qcs6490/QCS6490-FV01/HiFi.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/Qualcomm/qcs6490/QCS6490-FV01/HiFi.conf"
ln -snf "../../Qualcomm/qcs6490/QCS6490-FV01/QCS6490-FV01.conf" \
    "$TARGET_ROOT/usr/share/alsa/ucm2/conf.d/sm8250/QCS6490-FV01.conf"

echo "[8/8] Enabling systemd services & on-demand desktop target (multi-user.target)..."
mkdir -p "$TARGET_ROOT/var/lib/systemd/timesync"
touch "$TARGET_ROOT/var/lib/systemd/timesync/clock"
chroot "$TARGET_ROOT" chown -R systemd-timesync:systemd-timesync /var/lib/systemd/timesync 2>/dev/null || true
if ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
    cp -f /etc/ssh/ssh_host_*_key "$TARGET_ROOT/etc/ssh/"
    cp -f /etc/ssh/ssh_host_*_key.pub "$TARGET_ROOT/etc/ssh/"
    chmod 0600 "$TARGET_ROOT/etc/ssh/"ssh_host_*_key
    chmod 0644 "$TARGET_ROOT/etc/ssh/"ssh_host_*_key.pub
    chown root:root "$TARGET_ROOT/etc/ssh/"ssh_host_*_key*
else
    chroot "$TARGET_ROOT" ssh-keygen -A
fi

chroot "$TARGET_ROOT" systemctl set-default multi-user.target
chroot "$TARGET_ROOT" systemctl enable \
    NetworkManager.service \
    wpa_supplicant.service \
    systemd-timesyncd.service \
    systemd-resolved.service \
    bluetooth.service \
    fv01-bt-ready.service \
    fv01-dtoverlay.service \
    fv01-network-loader.service \
    fv01-status-led.service \
    qcom-fv-display-ondemand.service \
    fv01-usb-gadget-setup.service \
    adbd.service \
    fv01-usb-gadget-watch.service \
    fv01-usb-ncm-dhcp.service \
    fv01-renesas-usb3.service \
    fv01-fan-key-toggle.service \
    fv01-firstboot-setcaps.service \
    adsprpcd.service \
    cdsprpcd.service

chroot "$TARGET_ROOT" systemctl enable ssh.socket 2>/dev/null || chroot "$TARGET_ROOT" systemctl enable ssh.service || true
chroot "$TARGET_ROOT" systemctl disable \
    ModemManager.service \
    nvmf-autoconnect.service \
    pd-mapper.service \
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

ln -snf ../run/systemd/resolve/stub-resolv.conf "$TARGET_ROOT/etc/resolv.conf"
sync
echo "PROVISION_UBUNTU2604_OK"

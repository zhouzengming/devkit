# Ubuntu 26.04 根文件系统与用户态加速栈指南 (`rootfs/`)

遵循主线 Linux **「机制在内核，策略在用户态」** 原则，[`../../rootfs/`](../../rootfs/) 目录负责 **Ubuntu 26.04 LTS (`resolute`) ARM64 根文件系统构建、高通用户态加速组件集成（Mesa Freedreno/Turnip、公开 `fastrpc`、浏览器 VPU 硬件视频解码、QAIRT HTP）以及双板运行策略分层管理**。

---

## 1. 目录结构与分层职责

- `rootfs/common/`（**双板共用构建工具、用户态源码补丁与跨板通用策略**）：
  - `overlay-base/`：**双板完全一致的系统运行策略覆盖层**（共 24 项），包括 HDMI/DP 按需启停 GNOME 桌面服务（`qcom-fv-display-ondemand`）、`adbd` 交互式 `bash` 与 `adb reboot bootloader` 增强垫片（`qcom-fv-adbd-shell.c`）、单线重启脚本（`reboot_to_bootloader_clean`）、SD 卡安全弹出包装脚本、同源底板 TC956x+QCA8337 驱动参数、NetworkManager `swp*`/`usb0` 托管与断网遥测禁用策略、Adreno GPU 桌面/OpenCL 环境变量与 `drirc`、VPU 解码节点固定规则（`61-qcom-vpu-dec.rules`）、GNOME 电源按键与自动休眠禁用 `dconf`、APT 自动更新与内核包锁定策略（`nokernel.pref`）以及通用 `sysctl` 参数。
  - `image-builder/`：Ubuntu 26.04 ARM64 `chroot` 自动化装机脚本（`provision_fv01_ubuntu2604_chroot.sh`、`provision_fv04_ubuntu2604_chroot.sh`）、离线 OEM 脱敏清理脚本（`oem_prepare_rootfs.py`）及无损试用 `initramfs` 构建脚本（`build_fv04_loop_trial_initramfs.sh`）。
  - `chromium-qcom-fv/`：适配 FV01 `qcom-venus`（原生 V4L2 Stateful）与 FV04 `qcom-iris`（VA-API 零拷贝）的双板自适应 `ungoogled-chromium` 补丁脚本（`apply_qcom_fv_chromium_patches.py`）。
  - `userspace-src/`：公开 `fastrpc-public` 补丁、Gunyah 轻量级用户态虚拟机监视器源码（`gunyah-vmm/`）、双板自适应 GNOME `Resources` 硬件监控补丁（`qcom-fv-resources-arm64.patch`）及旧版系统原生 Mesa/FastRPC 编译脚本（`build-fv04-mainline-userspace.sh`、`mesa-build/`）。
- `rootfs/board-packages/`（**仅存放与具体 SoC / 板型强绑定的差异化运行配置**）：
  - `fv01/`（QCS6490 专属）：40-Pin 动态设备树叠加层管理器（`fv01-dtoverlay`）、EUD/CoreSight 调试控制工具（`fv01-eud`）、Type-C NCM+ADB 双功能 ConfigFS 守护、Renesas USB3 固件服务、单键风扇切换、Kryo 670 `lscpu` 拓扑显示、QAIRT Hexagon `v68` DSP 路径、WCD9385 耳机+DMIC ALSA UCM2 与 `qcom-venus` 模块加载策略。
  - `fv04/`（QCS8550 专属）：原厂 `5.15` 与主线双内核共存兼容安装器（`install-fv04-mainline-support.sh`、`fv04-mainline-generator` 及 `systemd/dropins/`）、Type-C NCM+ADB+ACM 三合一 ConfigFS 守护、开机白灯呼吸转绿灯 `brightness=1` 服务、音量双键 `25 kHz` PWM 风扇切换、WCN7850 国家码与蓝牙就绪服务、GNOME Remote Desktop 首次启动配置、Chrome/`qcom-iris` 零拷贝 VA-API 参数、QAIRT Hexagon `v73` DSP 路径、HDMI+DP+WCD9385 AudioReach UCM2 及 MGLRU 内存调优。

---

## 2. 在原厂 Ubuntu 系统上安装主线双内核兼容支持包

首次在原厂系统开发板上通过 `fastboot boot` 测试主线内核时，可将编译好的内核模块、`firmware/staging/fv04/` 固件、`rootfs/common/overlay-base/` 与 `rootfs/board-packages/fv04/` 上传至板端 `/var/tmp/devkit-work/fv04-staging/`（对应子目录 `rootfs/`、`firmware/`、`overlay-base/`、`board-package/`），执行安装脚本（所有新增 `systemd` 单元均检查内核版本，重启回原厂内核时自动跳过）：

```bash
# 1. 检查暂存目录完整性
sh /var/tmp/devkit-work/fv04-staging/board-package/scripts/install-fv04-mainline-support.sh --check

# 2. 安装内核模块、主线固件、跨板共用策略与 FV04 板级服务（传入 --uninstall 可卸载恢复）
sudo STAGE_BASE=/var/tmp/devkit-work/fv04-staging \
     sh /var/tmp/devkit-work/fv04-staging/board-package/scripts/install-fv04-mainline-support.sh --install
```

---

## 3. 从零构建全新 Ubuntu 26.04 LTS ARM64 根文件系统

在开发板原生 `aarch64` 环境（或配置了 `qemu-user-static` 的 ARM64 `chroot` 主机）中：

1. 将官方 Ubuntu 26.04 ARM64 `ubuntu-base` 解压至挂载的目标 `ext4` 分区（如 `/mnt/fv04-ubuntu2604`）。若直接在完整检出的仓库目录中运行构建脚本，脚本会自动定位 `rootfs/common/overlay-base/`、`rootfs/common/userspace-src/`、`rootfs/board-packages/<board>/` 与 `uefi/esp-grub/<board>/extlinux.conf`；若通过独立暂存目录 `STAGE_DIR` 运行，按子目录放入 `overlay-base/`、`fv01/`（或 `fv04/`）、`userspace-src/` 与提取好的 `firmware/` 即可；
2. 执行对应板型的自动化构建脚本：
   ```bash
   # FV04 (QCS8550)
   sudo TARGET_ROOT=/mnt/fv04-ubuntu2604 \
        STAGE_DIR=/tmp/fv04-rootfs-stage \
        ROOT_UUID=<target-ext4-uuid> \
        DEFAULT_USER=ubuntu \
        DEFAULT_PASS=password \
        bash rootfs/common/image-builder/provision_fv04_ubuntu2604_chroot.sh

   # FV01 (QCS6490)
   sudo TARGET_ROOT=/mnt/nvme2604 \
        STAGE_DIR=/tmp/fv01-rootfs-stage \
        ROOT_UUID=<target-ext4-uuid> \
        DEFAULT_USER=ubuntu \
        DEFAULT_PASS=password \
        bash rootfs/common/image-builder/provision_fv01_ubuntu2604_chroot.sh
   ```

### 离线打包分发前的 OEM 脱敏清理

在将根分区制作为通用刷机镜像前，对离线挂载目录运行以下脚本重置 `/etc/machine-id`、SSH 主机密钥、已保存的无线凭据、桌面会话与 APT 缓存：

```bash
python3 rootfs/common/image-builder/oem_prepare_rootfs.py --root /mnt/fv04-ubuntu2604 --board fv04
```

---

## 4. 编译用户态加速组件与浏览器硬件视频解码包

### 4.1 编译公开 FastRPC 库与守护进程

在 Ubuntu 26.04 构建流中，装机脚本会在 `chroot` 内自动编译安装 `fastrpc-public`；若需在旧版 Ubuntu 20.04 / 22.04 原厂系统上独立构建隔离的公开 FastRPC 与新版 Mesa 用户态栈，可参考 [`../../rootfs/common/userspace-src/build-fv04-mainline-userspace.sh`](../../rootfs/common/userspace-src/build-fv04-mainline-userspace.sh)，将 `rootfs/common/userspace-src/` 下的源码与补丁在板端原生编译安装。

### 4.2 编译双板自适应 `ungoogled-chromium` 硬件解码包

`rootfs/common/chromium-qcom-fv/apply_qcom_fv_chromium_patches.py` 可对 `ungoogled-chromium` Debian 源码树应用高通双板 VPU 硬解补丁：
- **运行时自动识别后端**：在 FV01（`qcom-venus`）上自动启用原生 `V4L2StatefulVideoDecoder`（支持 H.264 / HEVC，映射 `Q08C`/`Q10C` 压缩格式）；在 FV04（`qcom-iris`）检测到 `qcom_drv_video.so` 时自动启用 `VaapiVideoDecoder`（支持 H.264 / HEVC / VP9 / AV1 零拷贝硬解），也可通过 `--enable-features=PreferV4L2VideoAcceleration` 强制走原生 V4L2；
- **桌面 ARM64 沙箱适配**：放行 GPU 进程访问 `/dev/video-dec0..4`（由共用规则 `61-qcom-vpu-dec.rules` 固定符号链接）、`/dev/dma_heap/*` 与 `/dev/dri/renderD*`。

在 Ubuntu 26.04 ARM64 板端构建命令：

```bash
# 对解压后的 ungoogled-chromium 源码目录应用补丁
python3 rootfs/common/chromium-qcom-fv/apply_qcom_fv_chromium_patches.py <chromium-src-dir>

# 安装构建依赖并编译 .deb 安装包
cd <chromium-src-dir>
sudo apt-get update && sudo apt-get build-dep -y .
DEB_BUILD_OPTIONS="parallel=6 nocheck terse" dpkg-buildpackage -B -uc -us
```

### 4.3 编译与运行 Gunyah 轻量级虚拟机监视器（`gunyah-vmm/`）

[`../../rootfs/common/userspace-src/gunyah-vmm/`](../../rootfs/common/userspace-src/gunyah-vmm/) 提供面向 FV04 (`QCS8550`) `/dev/gunyah` 接口的最小用户态 VMM 与 `PIL_ELF` 元数据生成脚本（在 `provision_fv04_ubuntu2604_chroot.sh` 中已自动编译安装至 `/usr/local/bin/gunyah-vmm`）：
- `gunyah_vmm.c`：实现内存借出（`MEM_LEND`）、`QCOM_PIL_ELF` 认证、多核 vCPU 线程与共享内存无锁控制台（`earlycon=ghshm -> ttyGH0`）；
- `gunyah_pack_vm.py`：生成兼容只读 `SHMBridge` 认证的 `.mdt` 元数据；
- `guest_vm.dts.in`：适配 QCS8550 `0x40000` GICv4 Redistributor 步长的双核客户机设备树模板。

若需在板端手动重新编译并运行：

```bash
gcc -O2 -Wall -Wextra -pthread rootfs/common/userspace-src/gunyah-vmm/gunyah_vmm.c -o /usr/local/bin/gunyah-vmm
sudo install -m 0755 rootfs/common/userspace-src/gunyah-vmm/gunyah_pack_vm.py /usr/local/bin/gunyah-pack-vm
```

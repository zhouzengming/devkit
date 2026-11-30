# Ubuntu 26.04 根文件系统与用户态加速栈指南 (`rootfs/`)

遵循主线 Linux **「机制在内核，策略在用户态」** 原则，[`../../rootfs/`](../../rootfs/) 目录负责 **Ubuntu 26.04 LTS (`resolute`) ARM64 根文件系统构建、高通用户态加速组件集成（Mesa Freedreno/Turnip、公开 `fastrpc`、浏览器 VPU 硬件视频解码、QAIRT HTP）以及双板系统运行策略配置**。

---

## 1. 目录结构

- `rootfs/common/`：
  - `image-builder/`：Ubuntu 26.04 ARM64 `chroot` 自动化构建脚本（`provision_fv01_ubuntu2604_chroot.sh`、`provision_fv04_ubuntu2604_chroot.sh`）、离线 OEM 清理脚本（`oem_prepare_rootfs.py`）及无损试用 `initramfs` 脚本。
  - `chromium-qcom-fv/`：适配 FV01 `qcom-venus`（原生 V4L2 Stateful）与 FV04 `qcom-iris`（VA-API 零拷贝）的双板自适应 `ungoogled-chromium` 补丁脚本（`apply_qcom_fv_chromium_patches.py`）。
  - `userspace-src/`：公开 `fastrpc-public/`（`libadsprpc` / `libcdsprpc` 及守护进程补丁）与 `mesa-build/` 构建脚本。
- `rootfs/board-packages/`：
  - `fv01/`：QCS6490 板级配置包（HDMI 按需启停 GNOME Wayland 桌面、Type-C USB ConfigFS 复合设备守护、TC956x/QCA8337 网口初始化、WCD938x ALSA UCM2、Adreno `drirc` 与 UFS 启动 LUN 隐藏规则）。
  - `fv04/`：QCS8550 板级配置包（HDMI 按需桌面与默认 GNOME Remote Desktop 首次启动配置、Chrome 零拷贝 VA-API 参数、WCD9385 低底噪耳机与 HDMI 音频 UCM2、WCN7850 监管域与蓝牙就绪服务、`25 kHz` 温控风扇音量双键切换、MGLRU 内存调优及单线 `reboot_to_bootloader_clean` 工具）。

---

## 2. 在原厂 Ubuntu 系统上安装主线双内核兼容支持包

首次在原厂系统开发板上通过 `fastboot boot` 测试主线内核时，可将编译好的内核模块、`firmware/staging/fv04/` 固件与 `rootfs/board-packages/fv04/` 上传至板端 `/var/tmp/devkit-work/fv04-staging/`，执行安装脚本（所有新增 `systemd` 单元均检查内核版本，重启回原厂内核时自动跳过）：

```bash
# 1. 检查暂存目录完整性
sh /var/tmp/devkit-work/fv04-staging/board-package/scripts/install-fv04-mainline-support.sh --check

# 2. 安装内核模块、主线固件与板级服务（传入 --uninstall 可卸载恢复）
sudo STAGE_BASE=/var/tmp/devkit-work/fv04-staging \
     sh /var/tmp/devkit-work/fv04-staging/board-package/scripts/install-fv04-mainline-support.sh --install
```

---

## 3. 从零构建全新 Ubuntu 26.04 LTS ARM64 根文件系统

在开发板原生 `aarch64` 环境（或配置了 `qemu-user-static` 的 ARM64 `chroot` 主机）中：

1. 将官方 Ubuntu 26.04 ARM64 `ubuntu-base` 解压至挂载的目标 `ext4` 分区（如 `/mnt/fv04-ubuntu2604`），并将仓库 `rootfs/board-packages/`、主线内核 `/boot` + `/lib/modules` 及提取好的 `firmware/staging/<board>/` 准备至暂存目录（如 `/tmp/fv04-rootfs-stage`）；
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

参考 [`../../rootfs/board-packages/fv04/scripts/build-fv04-mainline-userspace.sh`](../../rootfs/board-packages/fv04/scripts/build-fv04-mainline-userspace.sh)，将 `rootfs/common/userspace-src/` 下的 `fastrpc-public` 源码与补丁在板端原生编译安装，生成 `libadsprpc.so`、`libcdsprpc.so`、`adsprpcd` 与 `cdsprpcd`。

### 4.2 编译双板自适应 `ungoogled-chromium` 硬件解码包

`rootfs/common/chromium-qcom-fv/apply_qcom_fv_chromium_patches.py` 可对 `ungoogled-chromium` Debian 源码树应用高通双板 VPU 硬解补丁：
- **运行时自动识别后端**：在 FV01（`qcom-venus`）上自动启用原生 `V4L2StatefulVideoDecoder`（支持 H.264 / HEVC，映射 `Q08C`/`Q10C` 压缩格式）；在 FV04（`qcom-iris`）检测到 `qcom_drv_video.so` 时自动启用 `VaapiVideoDecoder`（支持 H.264 / HEVC / VP9 / AV1 零拷贝硬解），也可通过 `--enable-features=PreferV4L2VideoAcceleration` 强制走原生 V4L2；
- **桌面 ARM64 沙箱适配**：放行 GPU 进程访问 `/dev/video-dec0..4`（由板级 `61-qcom-vpu-dec.rules` 固定符号链接）、`/dev/dma_heap/*` 与 `/dev/dri/renderD*`。

在 Ubuntu 26.04 ARM64 板端构建命令：

```bash
# 对解压后的 ungoogled-chromium 源码目录应用补丁
python3 rootfs/common/chromium-qcom-fv/apply_qcom_fv_chromium_patches.py <chromium-src-dir>

# 安装构建依赖并编译 .deb 安装包
cd <chromium-src-dir>
sudo apt-get update && sudo apt-get build-dep -y .
DEB_BUILD_OPTIONS="parallel=6 nocheck terse" dpkg-buildpackage -B -uc -us
```

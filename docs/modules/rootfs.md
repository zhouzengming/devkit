# Ubuntu 26.04 根文件系统与用户态加速栈指南 (`rootfs/`)

遵循主线 Linux **「机制在内核，策略在用户态」** 原则，[`../../rootfs/`](../../rootfs/) 目录集中存放部署至开发板系统内的**跨板通用运行策略、板端开源用户态源码补丁与单板差异化配置**；配套的 `chroot` 镜像装机、离线脱敏清理与原厂系统双内核安装工具统一维护在 [`../../tools/rootfs/`](../../tools/rootfs/)。

---

## 1. 目录结构与分层职责

- `rootfs/common/`（**双板共用系统运行策略与板端开源用户态补丁**）：
  - `overlay-base/`：**双板完全一致的系统运行策略覆盖层**，按功能划分为：
    - **显示、远程桌面与音频策略**：HDMI/DP 热插拔与 `:3389` RDP 套接字按需唤醒、无物理屏时抑制本地 `seat0` `gdm-greeter` 登录屏及注销空闲自动回收 GNOME 桌面服务（`qcom-fv-display-ondemand`、`72-qcom-fv-seat-headless.rules`、`qcom-fv-firstboot-grd`、`qcom-fv-rdp-proxy.{socket,service}`、`10-qcom-fv-reap-gdm.conf`）；电源键熄屏/双击启停桌面、触屏紧凑软键盘与 Mutter 分数缩放垫片（`qcom-fv-powerkey`、`qcom-fv-touch-osk@devkit`、`qcom-fv-mutter-scale.c`）；GDM 50 `gdm-session-worker` `fork()` 后 GObject 信号锁防死锁垫片（`qcom-fv-gdm-atfork.c`、`10-qcom-fv-gdm-atfork.conf`）；GNOME Remote Desktop 零拷贝 Vulkan + Venus/Iris VPU H.264 硬编直通与 `Fast-Path SurfaceBits` 回退桥接垫片（`qcom-fv-grd-rdpgfx.c`）及远程会话 Polkit 免重复鉴权规则（`polkit/40-qcom-fv-remote-desktop.rules`）；GDM 登录会话 `wireplumber -p video-only` 免抢占声卡、RDP 虚拟音频通道（`RDP Remote Audio`）与板载 `WCD9385` 防爆音策略（`10-qcom-fv-gdm-video-only.conf`、`50-qcom-fv-alsa-popfree.conf`、`qcom-fv-rdp-audio.lua`）；
    - **Type-C 复合接口、四网口与按需并发热点策略**：Type-C USB ConfigFS/UDC 守护与 `usb0` `172.16.42.1` DHCP 服务（`qcom-fv-usb-gadget-{setup,watch}`、`qcom-fv-usb-ncm-dhcp`）；`adbd` 交互式 `bash`、`adb reboot bootloader` 与 FunctionFS 断链自退出垫片（`qcom-fv-adbd-shell.c`）；免挂载只读读取 `factory` 出厂校准 MAC/序列号工具与四网口独立 MAC/Wi-Fi MAC 绑定规则（`qcom-fv-factory-id.py`、`70-qcom-fv-factory-mac.rules`）；多网口同网段双栈（IPv4/IPv6）物理端口隔离与源地址策略路由钩子（`qcom-fv-dsa-policy-route.py`、`20-qcom-fv-dsa-policy-routing`）、`TC956x+QCA8337` 通配驱动参数（`qcom-fv-tc956x.conf`）、NetworkManager `swp*`/`usb0`/`ap*` 托管策略、蓝牙 `/dev/rfkill` `netdev` 组权限规则（`62-qcom-fv-rfkill.rules`），以及初始关闭、按需动态创建/销毁 `ap0` 并跨重启记忆最后启停状态的并发无线热点管理工具（`scripts/fv-ap`、`config/fv-ap.conf`、`systemd/fv-ap.service`，支持 `auto` 异频自适应及手动指定 `2.4g` / `5g` / `6g`，自动联动 `hostapd`、`dnsmasq`、`nftables` 与 Docker `DOCKER-USER` 转发放行）；
    - **风扇温控、指示灯、重启与存储挂载**：基于 `/etc/fan-control.conf` 可热重载的纯 C 通用风扇温控曲线与音量双键切换守护服务（`fan-control.c` / `fan-control.service`）；开机三次白灯呼吸转低亮绿灯常亮服务（`qcom-fv-status-led`）；单线有序重启脚本（`reboot_to_bootloader_clean`）、SD 卡安全弹出包装脚本，以及按激活槽位（`androidboot.slot_suffix`）动态挂载 `/dsp`、`/firmware` 与 `/bt_firmware` 的 systemd 生成器（`qcom-fv-slot-mounts-generator`）；
    - **GPU / VPU / 浏览器加速与系统维护策略**：官方 Google Chrome `chrome-flags.conf` 自动加载 `dpkg-divert` 包装器与 APT 升级同步钩子（`qcom-fv-chrome-flags-sync`、`90qcom-fv-chrome-flags`）；Adreno GPU OpenCL 环境变量与 `drirc`；VPU 编解码与 DRM Render 节点权限及固定符号链接规则（`61-qcom-vpu-dec.rules`）；HDMI-IN 热插拔桥接服务（`qcom-fv-hdmi-in-bridge`）；屏蔽 `gnome-initial-setup` 首次/升级欢迎向导、禁用自动休眠 `dconf`、关闭后台 APT 自动更新并锁定内核包（`nokernel.pref`），以及 MGLRU / 透明大页内存调优（`tmpfiles.d/90-qcom-fv-mm-tune.conf`）与通用 `sysctl` 参数。
  - `userspace-src/`：公开 `fastrpc` 补丁（`fastrpc-public-local.patch`，对应上游 [`qualcomm/fastrpc`](https://github.com/qualcomm/fastrpc) 提交 `a56e9d4`）、`qcom-va-driver` VPU 硬件编码与 GNOME Remote Desktop 兼容补丁（`qcom-va-driver-grd-enc.patch`）、Gunyah 轻量级用户态虚拟机监视器源码（`gunyah-vmm/`）、双板自适应 GNOME `Resources` 硬件监控补丁（`qcom-fv-resources-arm64.patch`）、Mesa Turnip 非零 `baseMipLevel` 图像视图最小 LOD 修复补丁（`mesa-turnip-view-min-lod.patch`）以及 Steam Link Wayland PipeWire 共享内存采集垫片源码（`steam-link-pipewire-shm.c`）。
- `rootfs/board-packages/`（**仅存放与具体 SoC / 板型强绑定的差异化运行配置**）：
  - `fv01/`（QCS6490 专属）：40-Pin 动态设备树叠加层管理器（`fv01-dtoverlay`）、EUD/CoreSight 调试控制工具（`fv01-eud`）、Wi-Fi 6E 国家码与 2.4G 12-13 信道 / 6G 控制工具（`fv01-wifi-regdom`）、Type-C NCM+ADB+ACM 端点参数、Renesas USB3 固件服务、默认风扇传感器与曲线配置（`fan/fan-control.conf`）、Chrome/`qcom-venus` 零拷贝 VA-API 参数（`chrome/chrome-flags.conf`，启用原生局部重绘）、Kryo 670 `lscpu` 拓扑显示、QAIRT Hexagon `v68` DSP 路径、HDMI+DP+WCD9385 ALSA UCM2 与 `qcom-venus` 模块加载策略。
  - `fv04/`（QCS8550 专属）：原厂 `5.15` 与主线双内核隔离单元（`fv04-mainline-generator` 及 `systemd/dropins/`）、Type-C NCM+ADB+ACM 三合一端点参数、默认风扇传感器与曲线配置（`fan/fan-control.conf`）、WCN7850 Wi-Fi 7 国家码控制工具（`fv04-wifi-regdom`）与蓝牙就绪服务、Adreno 740 整屏重绘防闪烁环境变量（`environment.d/65-fv04-gpu-flicker.conf`）、Chrome/`qcom-iris` 零拷贝 VA-API 与整屏重绘参数、QAIRT Hexagon `v73` DSP 路径以及 HDMI+DP+WCD9385 AudioReach UCM2。
- `tools/rootfs/`（**根文件系统装机、脱敏与安装工具**）：
  - `provision_ubuntu2604_chroot.sh`：双板统一（`--board {fv01,fv04}`）Ubuntu 26.04 ARM64 `chroot` 自动化装机脚本；
  - `oem_prepare_rootfs.py`：离线根文件系统 OEM 分发前置脱敏清理工具；
  - `install_mainline_support.sh`：FV04 原厂系统主线双内核兼容支持包安装器；
  - `install_full_adb.py`：零系统污染完整版 mDNS `adb`（`android-tools 37.0.1`）隔离沙箱按需编译安装、自检与卸载工具；
  - `install_native_steam.py`：零 Snap 原生 ARM64 Steam + `FEX-Emu` + `fex-mesa` 按需一键安装、自检与卸载工具；
  - `build_fex_turnip.sh` / `manage_fex_turnip.py`：FEX Guest RootFS `x86_64` Turnip 补丁驱动隔离构建（配套 `fex-turnip.Dockerfile`、`fex-turnip-x86_64.cross`）与板端安装、状态检查、回滚工具；
  - `steam_headless_display.py` / `steam_link_wayland.py`：GNOME Wayland 无实体屏按需 `1920×1080@60` 虚拟显示器服务与 FV04 Steam Link PipeWire SHM 串流入口安装工具；
  - `build_loop_trial_initramfs.sh`：双板通用（`--board {fv01,fv04}`）零刷写 Loop 镜像试跑 `initramfs` 生成脚本。

---

## 2. 在原厂系统上无损试跑主线内核或新发行版镜像

### 2.1 安装主线双内核兼容支持包

首次在 FV04 原厂系统开发板上通过 `fastboot boot` 测试主线内核时，可将编译好的内核模块、`firmware/staging/fv04/` 固件、`rootfs/common/overlay-base/`、`rootfs/board-packages/fv04/` 及 [`../../tools/rootfs/install_mainline_support.sh`](../../tools/rootfs/install_mainline_support.sh) 上传至板端 `/var/tmp/devkit-work/fv04-staging/`（对应子目录 `rootfs/`、`firmware/`、`overlay-base/`、`board-package/`），执行安装脚本（所有新增 `systemd` 单元均检查内核版本，重启回原厂内核时自动跳过）：

```bash
# 1. 检查暂存目录完整性
sh /var/tmp/devkit-work/fv04-staging/install_mainline_support.sh --board fv04 --check

# 2. 安装内核模块、主线固件、跨板共用策略与 FV04 板级服务（传入 --uninstall 可卸载恢复）
sudo STAGE_BASE=/var/tmp/devkit-work/fv04-staging \
     sh /var/tmp/devkit-work/fv04-staging/install_mainline_support.sh --board fv04 --install
```

### 2.2 通过 Loop 镜像零刷写试跑完整新发行版（`build_loop_trial_initramfs.sh`）

若希望完全不改动原厂 UFS 根分区内容，直接体验完整的 Ubuntu 26.04 LTS 根文件系统镜像（例如将构建好的 `ext4` 镜像放在原厂根分区的 `/var/tmp/devkit-work/<board>-ubuntu2604.img`），可在安装了 `busybox-static` 的 Linux / WSL2 环境中生成最小 `initramfs`，封装入测试 `boot.img` 后通过 `fastboot boot` 启动：

```bash
# 生成挂载 UFS 宿主分区并自动 switch_root 至 Loop 镜像的 initramfs（支持 /dev/sdX、UUID= 或 PARTUUID=）
bash tools/rootfs/build_loop_trial_initramfs.sh \
  --board fv04 \
  --host-part /dev/sda4 \
  --loop-img var/tmp/devkit-work/fv04-ubuntu2604.img \
  --output scratch/fv04/images/initramfs-fv04-loop-trial.cpio.gz
```

---

## 3. 从零构建全新 Ubuntu 26.04 LTS ARM64 根文件系统

在开发板原生 `aarch64` 环境（或配置了 `qemu-user-static` 的 ARM64 `chroot` 主机）中：

1. 将官方 Ubuntu 26.04 ARM64 `ubuntu-base` 解压至挂载的目标 `ext4` 分区（如 `/mnt/fv04-ubuntu2604`）。若直接在完整检出的仓库目录中运行构建脚本，脚本会自动定位 `rootfs/common/overlay-base/`、`rootfs/common/userspace-src/`、`rootfs/board-packages/<board>/`、`firmware/staging/<board>/` 与 `uefi/extlinux/<board>.conf`；若通过独立暂存目录 `STAGE_DIR` 运行，按子目录放入 `overlay-base/`、`fv01/`（或 `fv04/`）、`userspace-src/` 与提取好的 `firmware/` 即可；
2. 执行统一装机脚本 [`../../tools/rootfs/provision_ubuntu2604_chroot.sh`](../../tools/rootfs/provision_ubuntu2604_chroot.sh)（可选通过 `QAIRT_SRC` 传入 QAIRT 解压目录、`.zip` 或 `.tar*` 压缩包，自动预置至 `/opt/qcom/aistack/qairt/<版本号>`）：
   ```bash
   # FV04 (QCS8550)
   sudo TARGET_ROOT=/mnt/fv04-ubuntu2604 \
        STAGE_DIR=/tmp/fv04-rootfs-stage \
        ROOT_UUID=<target-ext4-uuid> \
        QAIRT_SRC=/var/tmp/devkit-work/qairt-sdk.tar \
        DEFAULT_USER=ubuntu \
        DEFAULT_PASS=password \
        bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv04

   # FV01 (QCS6490)
   sudo TARGET_ROOT=/mnt/nvme2604 \
        STAGE_DIR=/tmp/fv01-rootfs-stage \
        ROOT_UUID=<target-ext4-uuid> \
        DEFAULT_USER=ubuntu \
        DEFAULT_PASS=password \
        bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv01
   ```

### 离线打包分发前的 OEM 脱敏清理与紧凑自动扩容封装

在将根分区制作为通用 9008 刷机镜像前，对离线挂载目录运行 [`../../tools/rootfs/oem_prepare_rootfs.py`](../../tools/rootfs/oem_prepare_rootfs.py) 重置 `/etc/machine-id`、SSH 主机密钥、已保存的无线凭据、桌面会话与 APT 缓存，并自动确保 `/etc/fstab` 的 `/`（`ext4`）挂载项包含 `x-systemd.growfs`（`provision_ubuntu2604_chroot.sh` 装机时亦默认写入该选项）：

```bash
python3 tools/rootfs/oem_prepare_rootfs.py --root /mnt/fv04-ubuntu2604 --board fv04
```

制作跨批次 UFS 容量自适应的离线 `ext4` 根分区镜像时（[`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) 第 4 阶段自动执行以下流程）：格式化时附加 `-E resize=67108864` 预留在线扩容块组描述符，卸载后通过 `e2fsck -fy` 与 `resize2fs` 将镜像离线收缩至实际数据最小体积加 `512 MiB` 余量（按 `128 MiB` 块组对齐并 `truncate` 截断）；烧录后首次启动进入系统时由 `systemd-growfs-root.service` 自动在线无损扩展至目标板根分区的 100% 实际容量。

---

## 4. 编译用户态加速组件与浏览器硬件视频解码包

### 4.1 编译公开 FastRPC 库与守护进程

在 Ubuntu 26.04 构建流中，`setup_env.py` 与 `build_9008_bundle.py` 会在宿主机侧预先拉取上游 [`qualcomm/fastrpc`](https://github.com/qualcomm/fastrpc)（固定提交 `a56e9d4`）至本地忽略目录 `rootfs/common/userspace-src/fastrpc-public/` 并随构建流下发至板端（板端无需直连 GitHub；离线分步运行 `provision_ubuntu2604_chroot.sh` 时也会直接复用该目录），随后在 `chroot` 内应用 [`../../rootfs/common/userspace-src/fastrpc-public-local.patch`](../../rootfs/common/userspace-src/fastrpc-public-local.patch)（含监听器安全退出同步与测试过滤修复），编译安装 `libcdsprpc.so`、`adsprpcd` 与 `cdsprpcd` 至 `/usr/local`。

### 4.2 编译双板自适应 `ungoogled-chromium` 硬件解码包

适配高通双板 VPU 硬件视频加速的 `ungoogled-chromium` 完整源码树独立维护在公开仓库 [`zhouzengming/ungoogled-chromium`](https://github.com/zhouzengming/ungoogled-chromium)（默认分支 `main`）：
- **运行时自动识别后端**：在 FV01（`qcom-venus`）上自动启用原生 `V4L2StatefulVideoDecoder`（支持 H.264 / HEVC，映射 `Q08C`/`Q10C` 压缩格式）；在 FV04（`qcom-iris`）检测到 `qcom_drv_video.so` 时自动启用 `VaapiVideoDecoder`（支持 H.264 / HEVC / VP9 / AV1 零拷贝硬解），也可通过 `--enable-features=PreferV4L2VideoAcceleration` 强制走原生 V4L2；
- **桌面 ARM64 沙箱适配**：放行 GPU 进程访问 `/dev/video-dec0..4`（由共用规则 `61-qcom-vpu-dec.rules` 固定符号链接）、`/dev/dma_heap/*` 与 `/dev/dri/renderD*`。

在 Ubuntu 26.04 ARM64 板端检出并构建 `.deb` 安装包：

```bash
git clone https://github.com/zhouzengming/ungoogled-chromium.git
cd ungoogled-chromium
sudo apt-get update && sudo apt-get build-dep -y .
DEB_BUILD_OPTIONS="parallel=6 nocheck terse" dpkg-buildpackage -B -uc -us
```

在 FV01（`qcom-venus`）与 FV04（`qcom-iris`）双板上供 Google Chrome、`ungoogled-chromium`、FFmpeg、GStreamer 与 GNOME Remote Desktop 调用的 `qcom-va-driver`（`qcom_drv_video.so` VA-API 硬编硬解后端）来自公开上游仓库 [`radxa-pkg/qcom-va-driver`](https://github.com/radxa-pkg/qcom-va-driver)（`1.2.0-1`），并打入 [`../../rootfs/common/userspace-src/qcom-va-driver-grd-enc.patch`](../../rootfs/common/userspace-src/qcom-va-driver-grd-enc.patch)（同时适配 `qcom-venus` 与 `iris_driver` V4L2 状态机，补齐 GNOME Remote Desktop 所需的 `VAConfigAttribEncPackedHeaders`、`VAEncPackedHeaderRawData` AUD 前缀封装、`VAEncMiscParameterTypeSubMbPartPel` 与分数帧率约分，同时保持 FFmpeg MP4 `avcC` 封装默认兼容）。运行 `setup_env.py` 或 [`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) 时，宿主机侧会自动预先拉取 `qcom-va-driver` 源码至 `scratch/shared/qcom-va-driver/`；若本地 `release/<board>/packages/` 下缺失定制版 `qcom-va-driver_*+<board>_*.deb` 或打入 [`../../rootfs/common/userspace-src/qcom-fv-resources-arm64.patch`](../../rootfs/common/userspace-src/qcom-fv-resources-arm64.patch) 的定制版 `resources` 软件包，脚本会自动将该源码与补丁推送上板并在临时 `overlayfs` 层中现编归档至 `release/<board>/packages/`（板端无需访问 GitHub；默认不现编耗时的 `ungoogled-chromium`，可加 `--install-google-chrome` 直接安装官方 Google Chrome 启用硬解）；也可在 Ubuntu 26.04 ARM64 板端手动编译打包：

```bash
git clone https://github.com/radxa-pkg/qcom-va-driver.git
cd qcom-va-driver
patch -p1 < /path/to/DevKit/rootfs/common/userspace-src/qcom-va-driver-grd-enc.patch
sed -i -E '1s/(\+[a-z0-9]+)?\)/+fv01)/' debian/changelog   # FV04 替换为 +fv04
sudo apt-get update && sudo apt-get build-dep -y .
DEB_BUILD_OPTIONS="parallel=$(nproc) nocheck" dpkg-buildpackage -B -uc -us
```

### 4.3 编译与运行 Gunyah 轻量级虚拟机监视器（`gunyah-vmm/`）

[`../../rootfs/common/userspace-src/gunyah-vmm/`](../../rootfs/common/userspace-src/gunyah-vmm/) 提供面向 FV04 (`QCS8550`) `/dev/gunyah` 接口的最小用户态 VMM 与 `PIL_ELF` 元数据生成脚本（在 `provision_ubuntu2604_chroot.sh --board fv04` 中已自动编译安装至 `/usr/local/bin/gunyah-vmm`，并自动合成 `/opt/fv04-mainline/gunyah-vm/{initrd.img,guest_vm.dtb,qtestsign_cert_chain.bin,svm_oemvm.mdt}` 自检载荷）：
- `gunyah_vmm.c`：实现内存借出（`MEM_LEND`）、`QCOM_PIL_ELF` 认证、多核 vCPU 线程与共享内存无锁控制台（`earlycon=ghshm -> ttyGH0`）；
- `gunyah_pack_vm.py`：内置零私钥公开测试证书链（`--dump-cert-chain`），生成兼容只读 `SHMBridge` 认证的 `.mdt` 元数据；
- `guest_vm.dts.in`：适配 QCS8550 `0x40000` GICv4 Redistributor 步长的双核客户机设备树模板。

若需在板端手动重新编译并运行：

```bash
gcc -O2 -Wall -Wextra -pthread rootfs/common/userspace-src/gunyah-vmm/gunyah_vmm.c -o /tmp/gunyah-vmm
sudo install -m 0755 /tmp/gunyah-vmm /usr/local/bin/gunyah-vmm
sudo install -m 0755 rootfs/common/userspace-src/gunyah-vmm/gunyah_pack_vm.py /usr/local/bin/gunyah-pack-vm
```

### 4.4 按需一键安装零 Snap 原生 ARM64 Steam 与 FEX-Emu（`install_native_steam.py`）

9008 分发镜像默认不预装 Steam 组件，并通过 `nosnap.pref` 禁用 `snapd`。如需在运行主线 Ubuntu 26.04 的开发板（满足 `4K` 页大小、`48-bit VA`、`/dev/ntsync` 与 Mesa `Turnip` Vulkan 1.3+；运行大型 x86 游戏前需配置 `>= 8 GiB` NVMe / 傲腾 Swap）上部署与 SteamOS ARM 同源的混合运行栈，可直接运行纯标准库脚本 [`../../tools/rootfs/install_native_steam.py`](../../tools/rootfs/install_native_steam.py)：
- 自动配置官方 `FEX-Emu` APT 源，按 CPU 指令集安装 `fex-emu-armv8.2`、`fex-emu-binfmt{32,64}`、`fex-emu-wine` 及 `/etc/udev/rules.d/70-steam-uinput.rules`；
- 下载 Ubuntu 24.04 多架构 SquashFS，校验镜像结构与 `x86_64`/`i386` 运行库目录后，以桌面用户身份安装至 `~/.local/share/fex-emu/RootFS/fex-mesa`（强制重建时自动在同级目录保留上一份备份），合并现有 FEX 配置并建立 `/usr/share/guestos/fex-mesa` 软链接供容器挂载；
- 从 Valve CDN 拉取 `steam_client_publicbeta_linuxarm64` 清单，逐包校验大小与 SHA-256 后解包至桌面用户目录：外层启动包装脚本先在宿主环境完成 Steam 客户端自更新，再通过 `pv-run.sh` 启动 `SteamRT3c` 容器；游戏启动包装器在宿主侧调用 FEX 或 Proton 并透传外部 Steam 库挂载路径，同时为启用 `V4L2VideoDecode` 的 `steamwebhelper` 注入 `V4L2FlatStatefulVideoDecoder`；
- `--check` 会在 Steam 容器内调用 FEX Guest RootFS 的 `x86_64` `vulkaninfo` 核验 Turnip 驱动可用性；已有安装可在退出 Steam 后运行 `--repair-launchers` 单独刷新启动包装脚本、SDK 软链接与桌面入口（保留已下载游戏、Guest RootFS 与用户设置）。

```bash
# 方式 A：在开发板本机终端直接一键安装、自检或干净卸载
sudo python3 tools/rootfs/install_native_steam.py --install
python3 tools/rootfs/install_native_steam.py --check
sudo python3 tools/rootfs/install_native_steam.py --uninstall
```

```powershell
# 方式 B：从宿主机经 USB ADB（或 --host ubuntu@<ip>）远程部署；传入 --proxy 时自动在宿主机预拉取海外 FEX 包与 RootFS 并校验推送上板
.\.venv\Scripts\python.exe tools\rootfs\install_native_steam.py --board fv04 --adb --proxy 7890 --install
.\.venv\Scripts\python.exe tools\rootfs\install_native_steam.py --board fv04 --adb --check
```

#### Wayland 桌面 Steam Link 远程串流与无显示器虚拟屏（可选）

- **PipeWire 桌面采集与 Steam（串流）专用入口（`steam_link_wayland.py`）**：
  - 在 GNOME Wayland 会话下使用 Steam Link 捕获画面时，可在退出 Steam 后执行 `~/.local/bin/steam -pipewire` 启动客户端；
  - 在 FV04 / 犀牛派 X1（GNOME Shell 50）上，若本机 HDMI 画面正常但远程 Steam Link 停留在启动帧，可安装 **Steam（串流）** 专用入口（在客户端运行期间将 Steam 视频采集切换为 PipeWire 共享内存缓冲，并由配套 GNOME Shell 扩展临时关闭直接扫描输出；本机游玩仍使用普通 **Steam** 入口即可）：
    ```bash
    sudo apt-get install gcc pkg-config libpipewire-0.3-dev python3-gi
    # 以下两条命令请以桌面用户（ubuntu）身份在退出 Steam 后执行
    python3 tools/rootfs/install_native_steam.py --repair-launchers
    python3 tools/rootfs/steam_link_wayland.py --install
    ```
    首次安装扩展后需注销并重新登录一次 GNOME 会话，再从应用菜单打开 **Steam（串流）**，并在系统弹窗中选择游戏所在屏幕及允许远程输入控制（卸载恢复可执行 `python3 tools/rootfs/steam_link_wayland.py --uninstall`）。远程客户端可将串流参数设为 **HEVC、30 FPS、10 Mbit/s**；若板端画面仍在更新而客户端画面停滞，断开 Steam Link 会话后重连即可恢复（板端游戏无需退出）。
- **无物理显示器按需虚拟屏服务（`steam_headless_display.py`）**：
  - 开发板未连接实体显示器且运行在 GNOME Wayland 会话时，可启用 [`../../tools/rootfs/steam_headless_display.py`](../../tools/rootfs/steam_headless_display.py) 用户级服务，自动维持一个 `1920×1080@60Hz` 虚拟显示器（接入物理显示器后自动释放，默认不改变现有多屏布局；如需与 RDP 虚拟屏镜像显示，可在安装时追加 `--mirror-rdp`）：
    ```bash
    sudo apt-get install python3-dbus python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-base
    python3 tools/rootfs/steam_headless_display.py --install
    systemctl --user status devkit-steam-headless-display.service
    # 卸载虚拟屏服务
    python3 tools/rootfs/steam_headless_display.py --uninstall
    ```

### 4.5 按需编译安装完整版 mDNS `adb` 主机客户端（`install_full_adb.py`）

Ubuntu/Debian 官方仓库打包的 `adb` 裁掉了内置 mDNS 服务发现后端。当需要将运行主线 Ubuntu 26.04 的开发板作为无线 ADB 宿主机（自动发现局域网 `_adb-tls-connect._tcp` 安卓设备并在 IP / 随机端口变化后自动 TLS 重连）时，可在已通过 `python tools/setup_env.py --prepare-board` 部署好 `/var/tmp/devkit-buildroot` 的开发板上按需运行 [`../../tools/rootfs/install_full_adb.py`](../../tools/rootfs/install_full_adb.py)：
- 全程在 `devkit-buildroot` 之上的**临时 `overlayfs` 层**内安装 Go / Rust / CMake / Protobuf 构建链并离线编译 `android-tools 37.0.1`（`-DANDROID_TOOLS_ADB_ENABLE_MDNS=ON`），既不修改开发板主系统的 `apt/dpkg` 数据库、系统 `/usr/bin/adb` 与板载 Type-C `adbd.service`，也不在持久化 `devkit-buildroot` 中残留构建依赖；
- 将 `adb` 与非 `glibc` 运行库（`$ORIGIN/../lib` `RUNPATH`）自包含安装至 `/usr/local/lib/adb-full/{bin,lib}` 并软链接 `/usr/local/bin/adb`；附加 `--enable-service` 时可同步配置开机常驻的 `adb-server.service`（`127.0.0.1:5037`）。

```bash
# 方式 A：在开发板本机终端编译安装（可选附加 --enable-service 开启常驻 adb-server.service）、自检或卸载
sudo python3 tools/rootfs/install_full_adb.py --install
python3 tools/rootfs/install_full_adb.py --check
sudo python3 tools/rootfs/install_full_adb.py --uninstall
```

```powershell
# 方式 B：从宿主机经 USB ADB（或 --host ubuntu@<ip>）远程触发；传入 --proxy 时由宿主机预拉取并校验源码包后推送上板
.\.venv\Scripts\python.exe tools\rootfs\install_full_adb.py --board fv04 --adb --proxy 7890 --install
.\.venv\Scripts\python.exe tools\rootfs\install_full_adb.py --board fv04 --adb --check
```

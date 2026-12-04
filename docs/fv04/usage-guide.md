# FV04 (`QCS8550`) 系统构建、引导切换与使用指南

本指南说明如何在 **FV04 (`A8550PF1` / `A8550BF1`，Qualcomm `QCS8550` / `KalamaP`)** 开发板上完成原厂分区备份、闭源固件提取、主线 Linux 内核临时引导、开源 `U-Boot 2026.10` 与 Ubuntu 26.04 LTS 持久化部署、9008 整包刷机以及各项板载硬件功能的日常使用。

> 详细的硬件规格、I2C/UART/SPI 总线地址及 GPIO 引脚定义请查阅 [`../hardware-reference.md`](../hardware-reference.md)。

---

## 1. 启动链路与硬件安全边界说明

FV04 完成开源引导链切换后的标准启动流程如下：

```text
PBL (Boot ROM)
 └─► XBL SBL1 (xbl_a) + AOP / SHRM / CPUCP
      └─► QSEE TrustZone (tz_a) + TME-L 硬件信任根验签
           └─► Gunyah EL2 Hypervisor (hyp_a，保持原厂签名镜像不动)
                └─► LUN4 uefi_a：开源 U-Boot 2026.10 (@ 0xa7000000，EL1 Host)
                     ├─ 通过 TrustZone PAS_ID = 19 预载 qupfw_a（初始化全片 QUPv3 固件）
                     ├─ 读取 PMK8550 SDAM2 重启标志，支持单线进入 USB Fastboot / 9008 EDL
                     └─ 从 UFS /dev/sda4 读取 /boot/extlinux/extlinux.conf
                          └─► 主线 Linux 7.3.1-fv04 + Ubuntu 26.04 LTS 根文件系统
```

> **重要安全约束（切勿改写 `hyp_a`）**：
> 即使板载 `OEM Secure Boot` 显示为 `Off`，量产 QCS8550 芯片内的 `TME-L` 硬件信任根仍强制校验 `hyp_a`（`sw_id = 0x15`）的高通根证书签名。**请勿向 `hyp_a` 分区刷入任何自编译未签名镜像**，否则会触发校验失败并直接落入 `9008` 模式。在保持原厂 `hyp_a` 不变的情况下，主线内核可直接通过 `/dev/gunyah` 接口运行多核 Linux 虚拟机。

---

## 2. 前置准备：备份原厂数据、底层分区与提取板载固件

> [!WARNING]
> **刷机前请先导出板内个人与业务数据**：后续执行 9008 整包刷写会重写主根分区与用户数据区，原系统内的用户文件、代码及容器数据（如 `/home`、`/data`、`/overlay`）会被**全部清空**。下方的 `backup_board.py` 仅备份全盘 GPT 与底层引导、固件及单板校准分区（默认跳过 `system`、`rootfs`、`userdata` 等大容量数据分区），**不会备份用户文件**；刷机前请先通过 `adb pull` 或 `scp` 将板内需保留的数据备份至宿主机。

首次连接运行原厂 Ubuntu（含同源犀牛派 X1 官方 Ubuntu）或原厂 Qualcomm Linux（`LE`）系统的 FV04 开发板时，可通过单根 USB ADB（或 `--host` SSH）完成全盘 8 个 UFS LUN 的主备 GPT 及全量底层固件分区备份，并提取运行主线内核所需的闭源固件：

```powershell
# 1. 流式只读备份全量底层引导分区与全盘 GPT（自动执行前后二次读取 SHA-256 校验）
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --adb

# 2. 只读提取并合并板载闭源固件及 HDMI AudioReach 音频拓扑（输出至 firmware/staging/fv04/）
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb
```

---

## 3. 方式一：在原厂系统上零刷写体验主线内核

若希望保留原厂 `uefi_a`、`abl_a`、`boot_a` 与 Ubuntu 22.04 根分区不变，仅通过内存加载测试主线 Linux 内核：

1. **编译主线内核、设备树与模块**（详见 [`../modules/kernel.md`](../modules/kernel.md)；若在刚刷入的公版 `A8550BF1-Ubuntu-2025112013` 原厂系统上首次使用 `apt` 安装编译依赖，请先执行一次 `sudo dpkg --configure -a` 处理出厂镜像残留触发器）：
   ```bash
   cd kernel/linux
   make ARCH=arm64 O=out/fv04 qcom_fv_defconfig fv04.config
   make ARCH=arm64 O=out/fv04 -j$(nproc) Image dtbs modules
   ```
2. **在原厂根文件系统上安装双内核兼容支持包**：
   将 `modules_install` 产物、`firmware/staging/fv04/` 固件、`rootfs/common/overlay-base/`、`rootfs/board-packages/fv04/` 及 [`../../tools/rootfs/install_mainline_support.sh`](../../tools/rootfs/install_mainline_support.sh) 上传至板端 `/var/tmp/devkit-work/fv04-staging/`（对应子目录 `rootfs/`、`firmware/`、`overlay-base/`、`board-package/`），执行：
   ```bash
   sudo STAGE_BASE=/var/tmp/devkit-work/fv04-staging \
        sh /var/tmp/devkit-work/fv04-staging/install_mainline_support.sh --board fv04 --install
   ```
   所有新增服务均带内核版本判断，重启回原厂 `5.15` 内核时自动跳过，互不干扰。
3. **封装带原厂 DTBO 符号隔离的 Android Boot `v2` 镜像并临时启动**：
   原厂 `abl_a` 会在启动时强制将 `dtbo_a` 叠加到 `boot.img` 的设备树上；默认不加 `--no-abl-quarantine` 时，打包脚本会自动读取 [`../../boards/fv04.yaml`](../../boards/fv04.yaml) 的完整内核参数（含 `scsi_mod.scan=sync` 固定 UFS `LUN 0 -> /dev/sda` 顺序），将全部四套原厂固件包的 `1,970` 个冲突符号隔离至禁用占位节点，同时保留 `/reserved-memory/*` 预留区激活状态并禁用无板载外设的空闲 40-pin 总线（兼容公版 `2025112013` 中旧版 `2025-07-25` `devcfg.mbn` 的 QUPv3 权限表）：
   ```powershell
   .\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
     --board fv04 `
     --gzip-kernel `
     --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
     --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
     --output scratch/fv04/images/boot-fv04-abl.img

   adb reboot bootloader
   fastboot boot scratch/fv04/images/boot-fv04-abl.img
   ```

---

## 4. 方式二：持久化部署开源 U-Boot `2026.10` 与 Ubuntu 26.04 LTS

### 4.1 编译并先从内存验证开源 U-Boot

1. 按 [`../../uefi/u-boot/README.md`](../../uefi/u-boot/README.md) 检出 `uefi/u-boot/src` 并运行 `bash tools/bootimg/build_uboot.sh --board fv04`，产出 `u-boot-fv04-chainload.img` 与 `u-boot-fv04-uefi.mbn`；
2. 在板端根分区 `/dev/sda4` 放置 `/boot/extlinux/extlinux.conf`（模板见 [`../../uefi/extlinux/fv04.conf`](../../uefi/extlinux/fv04.conf)）、主线内核 `/boot/vmlinuz-7.3.1-fv04`（同时保留一份 `/boot/vmlinuz-7.3.1-fv04.bak` 备用内核）与 `/boot/qcs8550-fv04.dtb`；
3. 先通过内存链式引导验证 U-Boot 能否正常读取 UFS 启动主线系统：
   ```powershell
   fastboot boot scratch/fv04/images/u-boot-fv04-chainload.img
   ```
4. 验证无误后，可将 `u-boot-fv04-uefi.mbn`（零填充对齐至 `5 MiB` 分区大小）写入 `LUN 4` `uefi_a`（`/dev/sde1`），并用 `dd iflag=direct` 回读校验 SHA-256（同时保持 `uefi_b` 原厂镜像不动作为双槽备份）。

### 4.2 构建 Ubuntu 26.04 LTS 系统与 9008 整包刷写

- **一键全链路构建 9008 刷机包**：开发板运行原厂 Ubuntu、原厂 Qualcomm Linux（`LE`）或主线 Ubuntu 并通过 USB ADB / SSH 在线时，直接运行 [`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) `--board fv04 --install-google-chrome`（宿主机需走代理访问海外站点时可附加 `--proxy 7890` 或 `--proxy <IP:端口>`，启动即校验端口连通性并由宿主机完成全部海外资源预拉取，板端保持境内直连或离线不变）即可自动完成实机全量分区只读备份（自动提权原厂非 root `adbd`）、固件提取、板端持久化隔离沙箱部署（默认 `/var/tmp/devkit-buildroot`；若遇到 Qualcomm Linux 等 `/var/tmp` 为 `tmpfs` 或根分区小于 `16 GiB` 的系统，自动切换至大容量 `userdata` 挂载点 `/overlay/devkit-buildroot` 并重挂载为 `rw,exec,suid,dev`，同时自动从本地 `release/shared/` 或 GitHub Releases 拉取预构建沙箱包并校验 SHA-256）、主线内核与 U-Boot 编译（检测到公版旧款 `2025-07-25` `devcfg.mbn` 时自动在运行态 DTB 中禁用未映射的 40-pin QUPv3 节点防止 XPU 中止）、临时 `overlayfs` 层自动现编 `qcom-va-driver` 硬解驱动与定制版 `resources` 监视器、Ubuntu 26.04 `ext4` 装机脱敏、`release/fv04/` 归档，以及自动从 `release/shared/` 或 GitHub Releases 获取 `xbl_s_devprg_ns.melf` 签名编程器并组装校验 6-LUN 9008 刷机包（无需准备原厂 9008 ROM 包且全程无需连接调试串口；默认开启 `--resume` 断点续跑与 `*-cache/` 软件包/源码缓存，中断后重跑原命令即可继续；详见 [`../modules/tools.md`](../modules/tools.md)）。
- **分步从零构建根文件系统**：按 [`../modules/rootfs.md`](../modules/rootfs.md) 运行 `bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv04`，默认管理员账户为 `ubuntu` / `password`（首次登录后请及时修改密码）；离线打包分发前运行 `python3 tools/rootfs/oem_prepare_rootfs.py --root <mountpoint> --board fv04` 清理机器标识与缓存，随后可通过 [`../../tools/release/assemble_9008_package.py`](../../tools/release/assemble_9008_package.py) 结合 [`../../firmware/manifests/9008/fv04/`](../../firmware/manifests/9008/fv04/) 仅依靠实机备份目录 `resources/fv04/recovery/device-backup-*` 组装不覆盖单板校准分区的 6-LUN 9008 刷机包（脚本自动从实机备份裁切全部 LUN 1..4 签名固件、从 `release/shared/` 或 GitHub Releases 校验获取 `xbl_s_devprg_ns.melf` 编程器，并校验 `devcfg.mbn` 的 40-pin QUPv3 总线权限表；详见 [`../modules/tools.md`](../modules/tools.md)）。
- **进入 9008 模式的两种方式**：
  - **系统在线免短接切入**：当开发板处于原厂 5.15 或主线 `7.3.1-fv04` 系统且 ADB 在线时，直接在宿主机调用 `flash_9008.py --auto-edl`（或在板端执行 `sudo systemctl --reboot-argument=edl reboot`），系统会自动保持 USB 中继供电并切入 `9008` 端口完成烧录。
  - **关机冷态按键切入（系统无法启动时）**：若从已加载过 `SHRM` 的引导阶段（如 U-Boot/UEFI）热复位进 `9008`，原厂签名编程器（`xbl_s_devprg_ns.melf`）初始化 DDR 时会自动硬复位退出；手工救砖时请先执行关机（`sudo poweroff`）或断开电源，再**按住板载 `EDL` 键的同时点按电源键（或上电）**进入冷态 `9008` 端口。
- **命令行一键烧录（Windows 宿主机安装 QPST 后执行）**：
  FV04 原厂 Ubuntu、Android（`T04_LA`）与 Linux（`LE`）固件共享一致的 `LUN 4 = 4 GiB`（`1,048,576` 个 4K 扇区）UFS 3.1 分区几何，常规机器无需执行 `Provision` 即可直接刷写；若更换空白 UFS 颗粒需附带 `--provision`，脚本会自动在提交 `provision_ufs31.xml` 前清零 `LUN 1/2` XBL 首部魔数，使硬复位后直接回落冷态 `9008` 完成无缝续刷：
  ```powershell
  # 先做离线包完整性与工具检查（不触碰硬件）
  .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv04 --pkg-dir <9008-pkg-dir> --dry-run

  # 系统 ADB 在线时：自动提权切入 9008、校验 LUN4 容量并全量刷入 LUN 0..5
  .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv04 --pkg-dir <9008-pkg-dir> --auto-edl

  # 已手工进入冷态 9008 模式后：直接校验 LUN4 容量并全量刷入 LUN 0..5
  .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv04 --pkg-dir <9008-pkg-dir>

  # 保留底层双槽固件，仅快速重置 LUN 0 Ubuntu 根分区
  .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv04 --pkg-dir <9008-pkg-dir> --system-only

  # 首次初始化空白/异构 UFS：一键完成 UFS 3.1 Provision + 冷态 9008 自动重进 + 全量刷入
  .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv04 --pkg-dir <9008-pkg-dir> --provision
  ```
- **QFIL 图形界面刷写要点**：
  - `Configuration -> FireHose Configuration`：`Device Type` 选 **`ufs`**，勾选 **`Reset After Download`**（取消勾选 `Provision`）；
  - 主界面选 **`Flat Build`**，`Select Programmer` 时将文件过滤器切换为 **`All Files (*.*)`** 选择 **`xbl_s_devprg_ns.melf`**，`Load XML...` 全选 `rawprogram_unsparse0.xml` + `rawprogram1..5.xml` 与 `patch0..5.xml` 后点击 `Download`。

---

## 5. 板载功能日常使用说明

### 5.1 USB 复合接口与单线模式切换

系统启动后，Type-C 口自动配置为复合设备，无需外接串口即可通过单根数据线维护：
- **USB ADB**：`adb shell`
- **USB CDC-NCM 虚拟网卡**：板端固定地址 `172.16.42.1/24`（接口 `usb0`，宿主机可配 `172.16.42.2/24` 直接 SSH）
- **USB CDC-ACM 虚拟串口**：板端 `/dev/ttyGS0`（`115200 8N1` 登录终端）

常用模式切换命令：
```bash
# 有序卸载 USB Gadget 后重启进入 U-Boot Fastboot 模式（18D1:D00D）
sudo /usr/local/sbin/reboot_to_bootloader_clean

# 免短接重启进入 9008 EDL 模式
sudo systemctl --reboot-argument=edl reboot

# 软关机（已关闭 PMIC 运输模式误触发，关机后不会自动重开，点按电源键即可唤醒开机）
sudo poweroff
```

### 5.2 散热风扇调频与快捷键控制

- **默认策略**：`qcs8550-fv04.dts` 默认配置 `25 kHz`（周期 `40,000 ns`）PWM 频率与 `35 / 50 / 70 / 80 °C` 四档自动温控曲线，且内核 `pwm-gpio` 高精度定时器自动绑定在最小能效核 `CPU0`（Cortex-A510）上运行，满速（`100%`）自动切换为常高电平零中断模式。
- **运行时查看或调整 PWM 频率**：
  ```bash
  # 查看当前 PWM 频率 (Hz) 与占空比 (0..255)
  cat /sys/class/hwmon/hwmon*/pwm1_freq /sys/class/hwmon/hwmon*/pwm1

  # 动态修改 PWM 频率（例如改为 20000 Hz）
  echo 20000 | sudo tee /sys/class/hwmon/hwmon*/pwm1_freq
  ```
- **物理组合键开关风扇**：同时按下板载 **音量加 + 音量减** 按键，可在「强制关闭风扇并断电」与「恢复自动温控（`auto`）」之间切换。

### 5.3 显示、远程桌面、音频与浏览器硬解

- **HDMI 高刷与按需桌面**：连接 HDMI 显示器时自动启动 GNOME Wayland（`LT9611` 支持 `1080p` `60 / 100 / 120 Hz` 切换与息屏唤醒恢复）；未接显示器开机时保持无头模式，节省内存。
- **RDP 远程桌面**：首次启动服务默认启用 GNOME Remote Desktop（端口 `3389`），无显示器时也可通过标准 RDP 客户端远程连接。
- **音频切换**：ALSA UCM2（`QCS8550-FV04`）同时支持 **HDMI 数字音频输出**（经定制 `QCS8550-FV04-tplg.bin` `SECONDARY_MI2S_RX`）与 **3.5mm / Type-C 耳机模拟音频**（默认启用 `CLS_H_LP` 低底噪模式与 `-12 dB` 对称增益）。
- **Chrome / Chromium 硬件视频解码**：安装 `qcom-va-driver` 后，官方 Google Chrome 与定制版 `ungoogled-chromium` 均可直接通过 VA-API 调用 `qcom-iris` VPU 零拷贝硬解 H.264 / HEVC / VP9 / AV1 视频（环境变量与启动参数已预置于 `rootfs/board-packages/fv04/`）。

### 5.4 运行 Gunyah 多核 Linux 虚拟机（`/dev/gunyah`）

板端可使用 [`../../rootfs/common/userspace-src/gunyah-vmm/`](../../rootfs/common/userspace-src/gunyah-vmm/) 提供的轻量级 VMM 在 `/dev/gunyah` 上启动多核 Secondary Linux 虚拟机（编译与打包参数见 [`../modules/rootfs.md`](../modules/rootfs.md)）：

```bash
gunyah-vmm \
  --kernel /boot/vmlinuz-7.3.1-fv04 \
  --initrd /opt/fv04-mainline/gunyah-vm/initrd.img \
  --dtb /opt/fv04-mainline/gunyah-vm/guest_vm.dtb \
  --mdt /opt/fv04-mainline/gunyah-vm/svm_oemvm.mdt \
  --cpus 2 \
  --mem-mib 64
```

# FV01 (`QCS6490`) 系统构建、引导切换与使用指南

本指南说明如何在 **FV01 (`A6490PF1` / `A6490BF1`，Qualcomm `QCS6490`)** 开发板上完成原厂备份、主线 Linux 内核临时引导、开源 EL2 引导链（`TF-A + OP-TEE + U-Boot 2026.10`）切换、Ubuntu 26.04 LTS 系统部署以及日常外设操作。

---

## 1. 硬件接口与基础参数速查

| 项目 | 参数与设备节点 | 使用注意事项 |
| :--- | :--- | :--- |
| **处理器与内存** | `QCS6490`（`4×Cortex-A55 + 4×Cortex-A78`），8 GiB LPDDR4X/5 | 主线设备树源码：`arch/arm64/boot/dts/qcom/qcs6490-fv01.dts` |
| **调试串口** | `qupv3_1` SE5 `uart@994000`（`ttyMSM0`，`115200 8N1`） | 内核早期串口参数：`earlycon=qcom_geni,0x994000 console=ttyMSM0,115200n8` |
| **主存储 (UFS)** | 128 GB UFS（6 个逻辑单元 `sda..sdf`，根分区通常为 `/dev/sda9`） | 不同启动次序下块设备名可能变化，内核 `root=` 参数应优先使用 `PARTUUID=` |
| **扩展存储** | M.2 Key-M NVMe（`PCIe1` 下游）+ microSD 卡槽（`mmc@8804000`，低有效卡检测 `GPIO91`） | NVMe 供电与复位由内核 `fv01_m2_pwr` 驱动管理 |
| **千兆交换网口** | `PCIe1` `TC956x` 主控 (`eth0`) + `QCA8337` DSA 交换口 (`swp1..swp4`) | 面板网口 `8`（WAN）对应 `swp1`，`9`、`10`、`11`（LAN）依次对应 `swp2`、`swp3`、`swp4` |
| **无线连接** | `PCIe0` `WCN6855`（Wi-Fi 6E，`ath11k_pci`）+ 蓝牙 `hci0`（高速 UART） | 需在 `/lib/firmware/ath11k/WCN6855/hw2.1/` 与 `/lib/firmware/qca/` 放置对应固件 |
| **音视频接口** | HDMI-OUT（`DSI-0` -> `LT9611` `1-0039`）、HDMI-IN（`LT6911C` `1-002b`）、3.5mm 耳机孔（`WCD938x`） | 桌面服务支持按 HDMI 热插拔自动启停，无显示器连接时不占用图形内存 |
| **原厂启动格式** | Android Legacy Boot `v0`（`gzip Image + appended DTB`） | 原厂 `abl_a` 仅读取前 512 字节 `cmdline`，且解压后内核上限约 45.5 MiB |

---

## 2. 前置准备：备份原厂数据、底层分区与准备固件

> [!WARNING]
> **刷机前请先导出板内个人与业务数据**：后续执行 9008 整包刷写会重写主根分区与用户数据区，原系统内的用户文件、代码及容器数据会被**全部清空**。下方的 `backup_board.py` 仅备份全盘 GPT 与底层引导、固件及单板校准分区（默认跳过 `system`、`rootfs`、`userdata` 等大容量数据分区），**不会备份用户文件**；刷机前请先通过 `adb pull` 或 `scp` 将板内需保留的数据备份至宿主机。

在对开发板执行任何配置修改前，先在运行原厂系统的开发板上通过单线 USB ADB（或 `--host` SSH）完成全盘 GPT 与底层固件分区的只读备份：

```powershell
# 1. 只读备份全量底层引导分区与全盘 GPT
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv01 --adb

# 2. 提取并合并板载闭源固件至标准化目录 firmware/staging/fv01/（详见 ../modules/firmware.md）
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --adb
```

---

## 3. 方式一：不刷写分区的内存临时引导（原厂 ABL 模式）

若希望在不改动任何板载分区的前提下测试自编译的主线 Linux 内核：

1. **编译主线内核与设备树**（详见 [`../modules/kernel.md`](../modules/kernel.md)）：
   ```bash
   cd kernel/linux
   make ARCH=arm64 O=out/fv01 qcom_fv_defconfig fv01.config
   make ARCH=arm64 O=out/fv01 -j$(nproc) Image dtbs modules
   ```
2. **封装 Legacy `v0` 启动镜像**（脚本会自动检查 512 字节 `cmdline` 长度并隔离原厂 `dtbo_a` 符号）：
   ```powershell
   .\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py `
     --board fv01 `
     --kernel kernel/linux/out/fv01/arch/arm64/boot/Image `
     --dtb kernel/linux/out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01.dtb `
     --cmdline "earlycon=qcom_geni,0x994000 console=ttyMSM0,115200n8 root=PARTUUID=<rootfs-partuuid> rootwait rw" `
     --output scratch/fv01/images/boot-fv01-test.img
   ```
3. **切入 Fastboot 并从内存启动**：
   ```bash
   # 在板端有序切入 Bootloader（勿直接使用原厂 /sbin/reboot 包装脚本，该脚本会丢弃 bootloader 参数）
   sudo systemctl --no-block reboot bootloader
   ```
   待宿主机识别到 `fastboot` 设备（`18D1:D00D`）后执行：
   ```powershell
   fastboot boot scratch/fv01/images/boot-fv01-test.img
   ```
   断电或普通重启后，设备会自动回到原有系统。

---

## 4. 方式二：切换至开源 EL2 引导链（`TF-A + OP-TEE + U-Boot 2026.10`）

FV01 未开启硬件 Secure Boot 熔丝锁，支持将启动链切换为开源 **TF-A (`BL2`/`BL31`) + OP-TEE (`BL32` PAS) + U-Boot `2026.10` (`BL33`)**，使 Linux 原生运行在 **ARM64 EL2 (`VHE`)** 模式并启用 `/dev/kvm` 硬件虚拟化，同时直接从 UFS 根分区读取 `/boot/extlinux/extlinux.conf`（不再受原厂 Legacy `v0` 镜像大小与 512 字节 `cmdline` 限制）。

### 4.1 所需补丁与配置文件

开源 U-Boot 源码统一维护于 [`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)（检出至 `uefi/u-boot/src/`，详见 [`../../uefi/u-boot/README.md`](../../uefi/u-boot/README.md) 与 [`../modules/bootloader.md`](../modules/bootloader.md)），配套 `TF-A` / `OP-TEE` 补丁位于 [`../../uefi/tfa-optee/`](../../uefi/tfa-optee/)，启动菜单模板位于 [`../../uefi/extlinux/fv01.conf`](../../uefi/extlinux/fv01.conf)：
- `uefi/tfa-optee/tfa-kodiak-fv01-disable-eud.patch`：Trusted Firmware-A `kodiak` 平台适配补丁；
- `uefi/tfa-optee/optee-kodiak-lpass-fv01-usb_eud.patch`：OP-TEE OS 高通 PAS 远端处理器认证与外设权限补丁；
- `uefi/u-boot`（`qcom_fv_defconfig` + `fv01.config`）：U-Boot `2026.10` EL2 SMMU、UFS 与 Type-C Fastboot 支持（通过 `bash tools/bootimg/build_uboot.sh --board fv01` 编译）；
- `uefi/extlinux/fv01.conf`：放置于板端根分区 `/boot/extlinux/extlinux.conf` 的引导菜单。

### 4.2 根分区预置与无损分区表调整要点

1. **先在根分区放好内核与菜单**：切换前确认 `/boot/Image-7.3.1-fv01`（及备用 `/boot/Image-7.3.1-fv01.bak`）、`/boot/qcs6490-fv01-el2.dtb`、`/boot/overlays/*.dtbo` 与 `/boot/extlinux/extlinux.conf` 已写入 UFS 根分区，且 `/lib/modules/7.3.1-fv01/` 已安装完毕。
2. **原地调整末尾空闲分区（不搬移任何已有分区）**：
   保持 `LUN 0`（`/dev/sda`）数据区、`LUN 2`（`/dev/sdc` 原厂 `xbl_b` 备份槽）、`LUN 3`（`/dev/sdd` `cdt`/`ddr`）、`LUN 5`（`/dev/sdf` 射频校准）以及 `LUN 4`（`/dev/sde`）前 68 个分区（`sde1..sde68`，LBA `6..435289`）起止扇区完全不动，仅利用末尾未分配扇区执行以下调整（均为 `4096 B/sector`）：

   | 所在 LUN | 分区号与名称 | 调整后 LBA 范围（容量） | Partition Type GUID | 属性标志 / 用途 |
   | :--- | :--- | :--- | :--- | :--- |
   | `LUN 0` (`/dev/sda`) | `#9 system` | `3154568..30441466`（位置不变） | `97D7B011-54DA-4835-B3C4-917AD6E73D74` | 置位 `legacy_bios_bootable`（`bit 2`），供 U-Boot `bootstd` 自动扫描 `/boot/extlinux/extlinux.conf` |
   | `LUN 1` (`/dev/sdb`) | `#2 xbl_config_a` | `907..1034`（`512 KiB`，原为 `907..964`） | `5A325AE4-4276-B66D-0ADD-3494DF27706A` | `0x0004000000000000`；原地向后扩容以容纳 `xbl_config_kvm.elf` |
   | `LUN 4` (`/dev/sde`) | `#69 uefi_a` | `435290..436569`（`5 MiB`） | `400FFDCD-22E0-47E7-9A23-F16ED9382388` | `0x1004000000000000`；刷入合成签名的 `fip.elf`（`TF-A BL31 + OP-TEE + U-Boot`） |
   | `LUN 4` (`/dev/sde`) | `#70 xbl_ramdump_a` | `436570..437081`（`2 MiB`） | `0382F197-E41F-4E84-B18B-0B564AEAD875` | `0x0004000000000000`；刷入 `XblRamdump.elf` |
   | `LUN 4` (`/dev/sde`) | `#71 uefi_b` | `437082..438361`（`5 MiB`） | `9F234B5B-0EFB-4313-8E4C-0AF1F605536B` | `0x1000000000000000`；预留 B 槽位引导分区 |

   在运行 Linux 的开发板上完成第 2 节全量备份后，对应的 `sgdisk` 命令如下：
   ```bash
   # 1. 为 LUN 0 根分区标记 legacy_bios_bootable (bit 2)
   sudo sgdisk -A 9:set:2 /dev/sda

   # 2. 在 LUN 1 原地扩容 #2 xbl_config_a 至 907..1034 (512 KiB)
   sudo sgdisk -d 2 \
     -n 2:907:1034 -t 2:5A325AE4-4276-B66D-0ADD-3494DF27706A -c 2:xbl_config_a -A 2:=:0x0004000000000000 \
     /dev/sdb

   # 3. 在 LUN 4 末尾未分配区间新增 #69 uefi_a、#70 xbl_ramdump_a、#71 uefi_b
   sudo sgdisk \
     -n 69:435290:436569 -t 69:400FFDCD-22E0-47E7-9A23-F16ED9382388 -c 69:uefi_a -A 69:=:0x1004000000000000 \
     -n 70:436570:437081 -t 70:0382F197-E41F-4E84-B18B-0B564AEAD875 -c 70:xbl_ramdump_a -A 70:=:0x0004000000000000 \
     -n 71:437082:438361 -t 71:9F234B5B-0EFB-4313-8E4C-0AF1F605536B -c 71:uefi_b -A 71:=:0x1000000000000000 \
     /dev/sde

   # 4. 校验主备 GPT CRC 一致性并通知内核刷新分区表
   sudo sgdisk -v /dev/sda && sudo sgdisk -v /dev/sdb && sudo sgdisk -v /dev/sde
   sudo partprobe /dev/sdb /dev/sde
   ```
3. **写入与回读校验**：将 `QCS6490` 开源引导配套底层加载器、`bl2.mbn`（写入 `tz_a`）及 `fip.elf`（写入 `uefi_a`）刷入 `_a` 槽位后，务必对每个分区执行 `dd iflag=direct` SHA-256 回读比对，全部一致后再执行重启。
4. **回退方法**：若需回退至原厂引导链，可通过 Fastboot 或 9008 模式将步骤 2 备份的 `LUN 1` 与 `LUN 4` 原始 `_a` 分区镜像写回即可恢复。

> 仓库中另保留了一份面向标准 EDK2 UEFI + **ACPI 6.4** 引导路线的离线设计草案（**待实现，尚未在 FV01 实机开发验证**），详见 [`project-mu-uefi-guide.md`](project-mu-uefi-guide.md)。

---

## 5. 部署 Ubuntu 26.04 LTS 根文件系统与 9008 整包刷写

### 5.1 从零构建根文件系统与一键生成 9008 刷机包

当开发板通过 USB ADB 或 SSH 在线时，直接调用 [`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) `--board fv01`（宿主机需走代理拉取海外资源时可附加 `--proxy 7890` 或 `--proxy <IP:端口>`，板端保持境内直连或离线不变）即可自动完成实机全量分区备份、固件提取、板端持久化隔离沙箱部署（默认 `/var/tmp/devkit-buildroot`，`/var/tmp` 为 `tmpfs` 时自动切换 `/overlay/devkit-buildroot`，并自动从本地 `release/shared/` 或 GitHub Releases 拉取预构建沙箱包校验 SHA-256）、主线内核与 U-Boot 编译、临时 `overlayfs` 层现编定制版 `resources` 监视器、Ubuntu 26.04 `ext4` 装机脱敏，以及自动从 `release/shared/` 或 GitHub Releases 获取 `prog_firehose_ddr.elf` 签名编程器并组装校验 6-LUN 9008 刷机包（无需准备原厂 9008 ROM 包，离线环境也可通过 `--programmer` 显式指定；不改动板端主系统环境，默认开启 `--resume` 断点续跑与 `*-cache/` 软件包/源码缓存，支持 `--dry-run` 预检与 `--skip-*` 阶段跳过）；若手动分步操作，可按 [`../modules/rootfs.md`](../modules/rootfs.md) 中的说明，使用 `bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv01` 在挂载的目标分区（UFS `/dev/sda9` 或 M.2 NVMe 分区）上构建集成 GNOME Wayland 桌面、Mesa Freedreno/Turnip、公开 FastRPC、音频 UCM2 与板级 `udev`/`systemd` 服务的 Ubuntu 26.04 LTS 系统。离线分发前执行 `python3 tools/rootfs/oem_prepare_rootfs.py --root <mountpoint> --board fv01` 脱敏清理后，使用 [`../../tools/release/assemble_9008_package.py`](../../tools/release/assemble_9008_package.py) 结合 [`../../firmware/manifests/9008/fv01/`](../../firmware/manifests/9008/fv01/) 组装不覆盖单板校准分区（`persist`/`factory`/`cdt`/`ddr`/`modemst*` 均保持 `filename=""`）的 6-LUN 9008 初始刷机包（详见 [`../modules/tools.md`](../modules/tools.md)）。

### 5.2 使用 9008 刷机包全量初始化或恢复系统

1. **判断是否需要执行 UFS 3.1 `Provision`**：
   - **原厂 Ubuntu 系统**（`FV01_V01.x` / `FV01_V02.x`）或已刷过开源固件包的机器：`LUN 4 = 3 GiB`（`786,432` 个 4K 扇区），**无需执行 `Provision`**，可直接刷写。
   - **原厂 Android 融合系统**（`T01_LA`）或 `T01_LE` 机器：`LUN 4 = 6 GiB` 并启用了 `LUN 6/7`，**首次切换时需先执行一次 `Provision`**（使用包内 `provision_ufs31.xml`）。
2. **命令行一键烧录（Windows 宿主机安装 QPST 后执行）**：
   ```powershell
   # 先做离线包完整性与工具检查（不触碰硬件）
   .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv01 --pkg-dir <9008-pkg-dir> --dry-run

   # 原厂 Ubuntu 机器：自动切入 9008、校验 LUN4 容量并全量刷入 LUN 0..5
   .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv01 --pkg-dir <9008-pkg-dir> --auto-edl

   # 原厂 Android / LE 机器首次切换：附带 --provision 自动完成 UFS 重划 + 复位重进 9008 + 全量刷入
   .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv01 --pkg-dir <9008-pkg-dir> --auto-edl --provision

   # 保留底层固件，仅快速重置 LUN 0 Ubuntu 根分区
   .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv01 --pkg-dir <9008-pkg-dir> --auto-edl --system-only
   ```
3. **QFIL 图形界面刷写要点**：
   - `Configuration -> FireHose Configuration`：`Device Type` 选 **`ufs`**，勾选 **`Reset After Download`**（常规刷机取消勾选 `Provision`）；
   - 主界面选 **`Flat Build`**，编程器选 **`prog_firehose_ddr.elf`**，`Load XML...` 依次全选 `rawprogram_unsparse0.xml` + `rawprogram1..5.xml` 与 `patch0..5.xml` 后点击 `Download`（若仅重置 Ubuntu 系统盘，只加载 `rawprogram_unsparse0.xml` 与 `patch0.xml` 即可）。

---

## 6. 日常功能使用与常见问题排障

### 6.1 单线重启进入 Fastboot 或 9008 EDL 模式

```bash
# 重启进入 U-Boot / ABL Fastboot 模式（USB VID:PID = 18D1:D00D）
sudo systemctl reboot bootloader

# 免拆机短接重启进入高通 9008 Emergency Download 模式（USB VID:PID = 05C6:9008）
sudo systemctl --reboot-argument=edl reboot
```

### 6.2 启用 40-Pin 排针扩展功能（`fv01-dtoverlay` 与 `FDTOVERLAYS`）

主线内核编译会同步产出扩展排针、DSI 与 CSI 的 `.dtbo` 叠加包并存放于板端 `/boot/overlays/`，可通过板端预装的 `/usr/local/bin/fv01-dtoverlay` 动态管理：
- **运行时免重启热加载 / 卸载（基于 `of_configfs`）**：
  ```bash
  # 查看可用叠加包、引脚分配与当前激活状态
  fv01-dtoverlay list
  fv01-dtoverlay pins

  # 立即热加载并在 /etc/fv01-dtoverlay.conf 中持久化（开机自动加载，运行期仍可随时 unload）
  sudo fv01-dtoverlay enable fv01-rpi-i2c0 --now
  sudo fv01-dtoverlay disable fv01-rpi-i2c0 --now
  ```
- **启动早期静态叠加（适用于 DSI 屏幕、CSI 相机等 `boot-enable` 设备）**：
  ```bash
  # 自动写入 /boot/extlinux/extlinux.conf 的 FDTOVERLAYS 行，下次重启生效
  sudo fv01-dtoverlay boot-enable fv01-can-mcp2517fd
  ```

### 6.3 散热风扇与状态指示灯控制

- **风扇温控与物理双键切换**：内核 `fv01-fan` 冷却设备已绑定 `cpu1-thermal` 自动温控（供电开关节点为 `/sys/devices/platform/faiot-fan/fan/fan_power`）；同时按下板载 **音量加 + 音量减** 按键，可在「关闭风扇供电（`off`）」与「恢复自动温控（`auto`）」之间切换，也可通过命令行控制：
  ```bash
  sudo /usr/local/sbin/fv01-fan-key-toggle status   # 支持 status | off | auto | toggle
  ```
- **RGB 状态灯**：位于 `/sys/class/leds/` 下（由 PM8350C LPG 驱动），板级服务默认在系统启动完成后点亮低亮度绿色常亮指示灯，关机时自动熄灭。

### 6.4 常见问题排查

1. **执行 `fastboot` 时设备管理器出现 `05C6:9501` 而非 `18D1:D00D`**：
   - 说明原厂 Bootloader 的 DWC3 USB 端点 0 因非有序热复位停留在异常状态；切勿反复写入 `soft_connect=disconnect`，直接对开发板执行一次**完整断电重上电**即可恢复正常枚举。
2. **拔掉 HDMI 显示器后希望确认桌面内存占用**：
   - 跨板共用的 `qcom-fv-display-ondemand`（`udev` 规则与 `systemd` 服务）会在检测到无显示输出连接时保持 `multi-user.target`（不启动 `gdm3`），插入 HDMI/DP 显示器后自动拉起图形登录界面。
3. **浏览器硬件视频解码**：
   - 安装双板定制版 `ungoogled-chromium`（构建方法见 [`../modules/rootfs.md`](../modules/rootfs.md)）并确认 `/dev/video-dec0` 符号链接存在，浏览器即可调用 `qcom-venus` V4L2 状态机接口硬解 H.264 / HEVC 视频。

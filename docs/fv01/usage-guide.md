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
| **千兆交换网口** | `PCIe1` `TC956x` 主控 (`eth0`) + `QCA8337` DSA 交换口 (`swp1..swp4`) | 板载 4 个千兆 RJ45 网口映射为 `swp1..swp4`（默认四口对称独立网卡与独立 MAC，支持按需桥接启用硬件二层交换） |
| **无线连接** | `PCIe0` `WCN6855`（Wi-Fi 6E，`ath11k_pci`）+ 蓝牙 `hci0`（高速 UART） | 需在 `/lib/firmware/ath11k/WCN6855/hw2.1/` 与 `/lib/firmware/qca/` 放置对应固件 |
| **音视频接口** | HDMI-OUT（`DSI-0` -> `LT9611` `1-0039`）、HDMI-IN（`LT6911C` `1-002b`）、3.5mm 耳机孔（`WCD938x`） | 桌面服务支持按 HDMI 热插拔自动启停，无显示器连接时不占用图形内存 |
| **原厂启动格式** | Android Legacy Boot `v0`（`gzip Image + appended DTB`） | 原厂 `abl_a` 仅读取前 512 字节 `cmdline`，且解压后内核上限约 45.5 MiB |

---

## 2. 前置准备：备份原厂数据、底层分区与准备固件

> [!WARNING]
> **刷机前请先导出板内个人与业务数据**：后续执行 9008 整包刷写会重写主根分区与用户数据区，原系统内的用户文件、代码及容器数据会被**全部清空**。下方的 `backup_board.py` 仅备份全盘 GPT 与底层引导、固件及单板校准分区（默认跳过 `system`、`rootfs`、`userdata` 等大容量数据分区），**不会备份普通用户文件**；刷机前请先通过 `adb pull` 或 `scp` 将板内需保留的数据备份至宿主机。若原系统带有 AidLux 激活凭证（位于 `/etc/opt/aidlux` 与 `/mmkv`），运行 `build_9008_bundle.py` 时会自动调用 `aidlux_license.py` 将其归档至 `resources/fv01/recovery/aidlux-license-<serial>/`（单独刷机前也可运行 `tools/audit/aidlux_license.py --board fv01 --backup`），日后刷回官方原厂系统后可通过 `tools/audit/aidlux_license.py --board fv01 --restore` 恢复。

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

1. **先在根分区放好内核与菜单**：切换前确认 `/boot/Image-7.3.1-kodiak`（及备用 `/boot/Image-7.3.1-kodiak.bak`）、`/boot/qcs6490-fv01-el2.dtb`、`/boot/overlays/*.dtbo` 与 `/boot/extlinux/extlinux.conf` 已写入 UFS 根分区，且 `/lib/modules/7.3.1-kodiak/` 已安装完毕。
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

- **一键全链路生成 9008 刷机包**：当开发板通过 USB ADB 或 SSH 在线时，直接运行 [`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) `--board fv01`（宿主机需走代理拉取海外资源时可附加 `--proxy 7890` 或 `--proxy <IP:端口>`，板端保持境内直连或离线不变）。脚本会自动完成实机全量分区备份、固件提取、板端持久化隔离沙箱部署（默认 `/var/tmp/devkit-buildroot`，`/var/tmp` 为 `tmpfs` 时自动切换 `/overlay/devkit-buildroot`，并自动从本地 `release/shared/` 或 GitHub Releases 拉取预构建沙箱包校验 SHA-256）、主线内核与 U-Boot 编译、临时 `overlayfs` 层现编 `qcom-va-driver` 与定制版 `resources` 监视器、Ubuntu 26.04 `ext4` 装机脱敏，以及从 `release/shared/` 或 GitHub Releases 获取 `prog_firehose_ddr.elf` 签名编程器并组装校验 6-LUN 9008 刷机包（无需准备原厂 9008 ROM 包，离线环境也可通过 `--programmer` 显式指定；全程不改动板端主系统环境，默认开启 `--resume` 断点续跑与 `*-cache/` 软件包/源码缓存，支持 `--dry-run` 预检与 `--skip-*` 阶段跳过）。
- **分步手动构建与组装**：也可按 [`../modules/rootfs.md`](../modules/rootfs.md) 中的说明，使用 `bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv01` 在挂载的目标分区（UFS `/dev/sda9` 或 M.2 NVMe 分区）上构建集成 GNOME Wayland 桌面、Mesa Freedreno/Turnip、公开 FastRPC、音频 UCM2 与板级 `udev`/`systemd` 服务的 Ubuntu 26.04 LTS 系统。离线分发前执行 `python3 tools/rootfs/oem_prepare_rootfs.py --root <mountpoint> --board fv01` 脱敏清理后，使用 [`../../tools/release/assemble_9008_package.py`](../../tools/release/assemble_9008_package.py) 结合 [`../../firmware/manifests/9008/fv01/`](../../firmware/manifests/9008/fv01/) 组装不覆盖单板校准分区（`persist`/`factory`/`cdt`/`ddr`/`modemst*` 均保持 `filename=""`）的 6-LUN 9008 初始刷机包（详见 [`../modules/tools.md`](../modules/tools.md)）。

### 5.2 使用 9008 刷机包全量初始化或恢复系统

1. **判断是否需要执行 UFS 3.1 `Provision`**：
   - **原厂 Ubuntu 系统**（`FV01_V01.x` / `FV01_V02.x`）或已刷过开源固件包的机器：`LUN 4 = 3 GiB`（`786,432` 个 4K 扇区），**无需执行 `Provision`**，可直接刷写。
   - **原厂 Android 融合系统**（`T01_LA`）或 `T01_LE` 机器：`LUN 4 = 6 GiB` 并启用了 `LUN 6/7`，**首次切换时需先执行一次 `Provision`**（使用包内 `provision_ufs31.xml`）。
2. **命令行一键烧录（Windows 宿主机安装 QPST 后执行，6-LUN 整包刷写默认清零 `ddr` 首部 `20 KiB` 触发内存重训练，可传 `--keep-ddr-training` 保留原缓存）**：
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

### 6.1 默认凭据、四种连接访问方式与单线模式切换

> [!IMPORTANT]
> **Type-C 接口三合一复合功能提示**：FV01 的 **Type-C 口**通过单根数据线连接电脑后，会自动枚举为同时包含 **USB ADB + USB 虚拟网卡（`usb0`）+ USB 虚拟串口（`/dev/ttyGS0`）** 的复合设备。无需接入网线、显示器或硬件调试串口，仅凭一根 USB 线即可通过 SSH、RDP、虚拟串口或 ADB 访问开发板。

- **系统默认账户与登录凭据**（默认主机名 **`kodiak-ubuntu`**）：
  - **本地桌面 / SSH / 串口终端 / `sudo` / RDP**：默认管理员用户名 **`ubuntu`**，初始密码 **`password`**（登录后执行 `passwd` 修改系统密码；启用 RDP 时可通过 `sudo grdctl --system rdp set-credentials <用户名> <密码>` 修改远程桌面凭据）；
  - **USB ADB（`adb shell`）**：免密直接进入 `root` 交互式 `bash`（内置 `qcom-fv-adbd-shell` 垫片，支持方向键与历史记录行编辑）。
- **四种连接与访问方式**：
  1. **SSH 终端访问（端口 `22`）**：
     - **经 USB 虚拟网卡单线直连**：板端 `usb0` 固定地址为 `172.16.42.1/24` 并内置自动 DHCP 服务，电脑接上 Type-C 线后自动获取 `172.16.42.x` 地址，直接执行 `ssh ubuntu@172.16.42.1`（若个别旧版网卡驱动未自动获取地址，手动为该 USB 网卡配置 `172.16.42.2/24` 即可）；
     - **经千兆网口或 Wi-Fi 访问**：板载 4 个千兆 RJ45 网口对应 `swp1..swp4`（四口功能对称、各自拥有独立固定 MAC，默认均为纯 DHCP 客户端，任意网口插入网线均可直接获取地址），无线网卡为 `wlan0`，接入局域网后执行 `ssh ubuntu@<局域网IP>`。
  2. **RDP 远程图形桌面（端口 `3389`）**：
     - 系统通过 `qcom-fv-rdp-proxy.socket` 默认监听 `:3389`（未接物理显示器且无 RDP 连接时不启动 `gdm` 以节省内存，客户端连入 `:3389` 时自动唤醒桌面并透明转发至内部 `127.0.0.1:3390`），支持使用 Windows `mstsc.exe`、macOS `Windows App` 或 Linux `Remmina` / `xfreerdp3` 直接连接 **`172.16.42.1:3389`**（USB 虚拟网卡直连）或 **`<局域网IP>:3389`**，登录凭据为 `ubuntu` / `password`。
  3. **USB 虚拟串口（CDC-ACM，`115200 8N1`）**：
     - Type-C 线接入电脑后免驱枚举出标准串口（Windows 设备管理器显示为 `USB 串行设备 (COMx)`，Linux 主机显示为 `/dev/ttyACM0`，对应板端 `/dev/ttyGS0`），按 `115200 8N1` 打开即可使用 `ubuntu` / `password` 登录终端（在 Linux 启动后生效；观察 U-Boot 菜单与早期内核日志请使用硬件串口 `ttyMSM0`）。
  4. **USB ADB（免密交互终端与文件传输）**：
     - 在电脑端执行 `adb devices` 查看在线设备，`adb shell` 免密进入板端 `root` 终端，`adb push <本地路径> <板端路径>` / `adb pull <板端路径> <本地路径>` 高速传输文件。

```bash
# 有序卸载 USB Gadget 后重启进入 U-Boot / ABL Fastboot 模式（USB VID:PID = 18D1:D00D）
sudo /usr/local/sbin/reboot_to_bootloader_clean

# 免拆机短接重启进入高通 9008 Emergency Download 模式（USB VID:PID = 05C6:9008）
sudo systemctl --reboot-argument=edl reboot
```

### 6.2 40-Pin 排针功能控制（`fv01-dtoverlay` 热加载、静态叠加与总线操作）

FV01 同时引出树莓派标准 40-Pin 排针与高通扩展 40-Pin 排针。主线内核编译产出的 `.dtbo` 叠加包存放于板端 `/boot/overlays/`，由预装的 `/usr/local/bin/fv01-dtoverlay` 统一执行引脚冲突检查、运行期免重启热切换与开机持久化管理：

| 叠加包名称 | 所属接口 | 占用引脚（TLMM） | 功能说明 | 加载方式 |
| :--- | :---: | :--- | :--- | :---: |
| `fv01-rpi-i2c0` | RPi 40-Pin | Pins 3/5（`gpio0/1`） | `QUP0_SE0` I2C0（`100 kHz`） | 热加载 / 静态 |
| `fv01-rpi-i2c2` | RPi 40-Pin | Pins 27/28（`gpio8/9`） | `QUP0_SE2` ID I2C2（`100 kHz`） | 热加载 / 静态 |
| `fv01-rpi-uart3` | RPi 40-Pin | Pins 8/10（`gpio14/15`） | `QUP0_SE3` 2 线串口 UART3 | 热加载 / 静态 |
| `fv01-rpi-spi12` | RPi 40-Pin | Pins 19/21/23/24（`gpio48..51`） | `QUP1_SE4` 硬件 SPI12（`/dev/spidev12.0`） | 热加载 / 静态 |
| `fv01-rpi-i2c12` / `fv01-rpi-uart12` | RPi 40-Pin | Pins 19/21 或 23/24 | 拆分复用 `QUP1_SE4` 为 I2C12 或 UART12（其余两脚保持 GPIO） | 热加载 / 静态 |
| `fv01-rpi-40pin-gpclk` | RPi 40-Pin | Pins 7/32/33（`gpio76..78`） | `GCC_GP1/2/3` 时钟输出 | `boot-enable` |
| `fv01-qcom-spi9` / `i2c9` / `uart9` | 高通 40-Pin | Pins 1/3/5/7（`gpio36..39`） | `QUP1_SE1` 硬件 SPI9（`/dev/spidev9.0`）、I2C9 或 UART9 | 热加载 / 静态 |
| `fv01-qcom-spi14` / `i2c14` / `uart14` | 高通 40-Pin | Pins 11/13/15/17（`gpio56..59`） | `QUP1_SE6` 硬件 SPI14（`/dev/spidev14.0`）、I2C14 或 UART14 | 热加载 / 静态 |
| `fv01-can-mcp2517fd` | 高通 40-Pin | Pins 37/39（`gpio16..19`, `irq=24`） | `QUP0_SE4` SPI4 + `MCP2517FD/2518FD` CAN-FD | 热加载 / `boot-enable` |
| `fv01-dsi-rpi-7inch` | DSI (1 号座) | 板载 22-Pin DSI0 座 | 树莓派 7 寸 DSI 屏幕（与 `LT9611` HDMI-OUT 互斥） | `boot-enable` |
| `fv01-csi0-port2-{imx219,ov5647,imx577}` | CSI (2 号座) | `CSIPHY0 + cci0_i2c0`（`gpio20`） | 2 号 22-Pin 树莓派 D-PHY 相机口（板载晶振 `fixed-clock`） | `boot-enable` |
| `fv01-csi2-port3-{imx219,ov5647,imx577}` | CSI (3 号座) | `CSIPHY2 + cci1_i2c0`（`gpio139`） | 3 号 22-Pin 树莓派 D-PHY 相机口（与 2 号座及 `CSIPHY3` HDMI-IN 互不冲突） | `boot-enable` |

常用排针管理与外设读写命令（系统已预装 `i2c-tools`、`gpiod` 与 `can-utils`）：
```bash
# 1. 查看全部叠加包状态与当前已生成的 I2C / SPI / UART 节点
fv01-dtoverlay list
fv01-dtoverlay pins

# 2. 运行时免重启单次热加载 / 热卸载（卸载后引脚立即释放回通用 GPIO）
sudo fv01-dtoverlay load fv01-rpi-spi12
sudo fv01-dtoverlay unload fv01-rpi-spi12

# 3. 写入 /etc/fv01-dtoverlay.conf 开机自动热加载并立即生效（开机后仍可随时 unload）
sudo fv01-dtoverlay enable fv01-rpi-i2c0 --now
sudo fv01-dtoverlay disable fv01-rpi-i2c0 --now

# 4. 启动早期 U-Boot FDTOVERLAYS 静态叠加（写入 /boot/extlinux/extlinux.conf，重启生效）
sudo fv01-dtoverlay boot-enable fv01-can-mcp2517fd
sudo fv01-dtoverlay boot-disable fv01-can-mcp2517fd

# 5. 使用 libgpiod 读写未复用的开放排针 GPIO（先通过 gpiodetect 查看 pinctrl 对应的 gpiochip）
gpiodetect
sudo gpioget -c /dev/gpiochip0 <gpio编号>
sudo gpioset -c /dev/gpiochip0 <gpio编号>=1
```

> **安全注意事项**：请勿在 `QCS6490` 上读取 `/sys/kernel/debug/gpio`（全量遍历会触碰受 TrustZone / XPU 保护的内部引脚并触发硬件异常复位）；查看排针状态与控制引脚请统一使用 `fv01-dtoverlay pins` 与字符设备工具 `gpioget` / `gpioset`。

### 6.3 散热风扇温控曲线编辑、物理双键与状态指示灯控制

- **系统内编辑温控曲线与物理双键切换**：风扇策略与 FV04 统一由 `/etc/fan-control.conf`（模板见 [`../../rootfs/board-packages/fv01/fan/fan-control.conf`](../../rootfs/board-packages/fv01/fan/fan-control.conf)）配置，设备树 `cpu1-thermal` 参数仅作为早期启动与服务退出时的内核级兜底。可直接编辑 `/etc/fan-control.conf` 修改控制方式（`control = userspace|kernel`）、任意多点温度—占空比曲线（`curve`，默认 `35:30%, 50:50%, 70:75%, 80:100%`，低于首点减 `stop_hysteresis_c` 自动切断 `GPIO82` 5V 供电停转）、调速模式（`step` 阶梯分档或 `linear` 线性无级插值）、降温与停转回差（默认 `2.0 °C` / `5.0 °C`）、PWM 频率（`pwm_freq_hz`，默认 `25000` Hz，范围 `100..100000`）及多热源最高温联动（`sensors`，默认 `cpu1-thermal`，支持扩展为 `cpu*-thermal, gpuss-*-thermal, nspss-*-thermal, nvme`），修改后热重载立即生效；同时按下板载 **音量加 + 音量减** 按键可在「关闭风扇并切断 5V 供电（`off`）」与「恢复自动温控（`auto`）」之间切换，状态跨重启持久化于 `/var/lib/fan-control/state`：
  ```bash
  sudo fan-control status   # 查看当前风扇驱动、曲线、峰值温度、占空比与 PWM 频率
  fan-control check-config  # 校验 /etc/fan-control.conf 语法与数值范围
  sudo fan-control reload   # 免重启热重载修改后的配置（等价于 sudo systemctl reload fan-control）
  sudo fan-control off      # 强制关闭风扇并切断 5V 供电
  sudo fan-control auto     # 恢复自定义曲线自动温控
  sudo fan-control toggle   # 在 off 与 auto 之间切换
  ```
- **RGB 状态指示灯**：位于 `/sys/class/leds/{red,green,blue}/` 下（由 PM8350C LPG 驱动），`qcom-fv-status-led` 服务在系统启动后执行三次同步白灯呼吸（约 `6.7s`），随后保持低亮度绿灯常亮（`green/brightness = 1`），关机时自动熄灭全部通道。

### 6.4 动态 EUD 硬件调试与 CoreSight 追踪控制（`fv01-eud`）

开源 `TF-A BL31` 在启动阶段默认关闭高通 Embedded USB Debugger（`EUD`），确保 U-Boot Fastboot 与普通 USB 2.0 数据线零冲突。系统运行期如需开启硬件调试口（`05C6:9500/9501`）或按需加载 CoreSight / STM 追踪模块，可直接调用 `/usr/local/sbin/fv01-eud`：

```bash
sudo fv01-eud status                    # 查看 EUD、Type-C USB 3.2 Gen 1 UDC 与 CoreSight 当前状态
sudo fv01-eud on                        # 动态开启 EUD（默认要求已连接 SuperSpeed 线缆，强制开启可加 --force）
sudo fv01-eud off                       # 动态关闭 EUD 并恢复常规 Type-C 通道
sudo fv01-eud coresight-on              # 按需加载 CoreSight / QDSS 与 STM 内核模块（coresight-off 卸载）
sudo fv01-eud trace-stm on              # 开启 CoreSight STM 追踪链路（关闭执行 trace-stm off）
```

### 6.5 Wi-Fi 6E 国家码（`fv01-wifi-regdom`）与按需并发无线热点（`fv-ap`）

- **无线监管域与 6 GHz 频段控制（`fv01-wifi-regdom`）**：板载 `WCN6855`（`ath11k`）支持 2.4 / 5 / 6 GHz 三频 Wi-Fi 6E，系统默认开机应用 `CN` 监管域（开启 2.4 GHz `1~13` 全信道与 5 GHz，关闭 6 GHz）。可通过预装的 `/usr/local/sbin/fv01-wifi-regdom` 查看状态、临时切换国家码或限制发射功率、以及持久化开机默认监管域：
  ```bash
  sudo fv01-wifi-regdom status                # 查看当前无线监管域、2.4 GHz 12-13 信道与 6 GHz 开启状态
  sudo fv01-wifi-regdom hk                    # 临时切换至 HK（同时开启 2.4 GHz 12-13 信道与 5945-6425 MHz 6 GHz 频段）
  sudo fv01-wifi-regdom us --limit-dbm 20     # 临时切换至 US（5925-7125 MHz 6 GHz 全开）并限制最大发射功率为 20 dBm
  sudo fv01-wifi-regdom cn                    # 切回 CN 默认合规模式（开启 2.4 GHz 12-13 信道，关闭 6 GHz）
  sudo fv01-wifi-regdom set-default HK        # 写入 /etc/default/fv01-wifi-regdom 开机持久化并立即应用
  ```
- **按需并发无线热点（`fv-ap`，边连 Wi-Fi 边释放热点）**：系统预置初始关闭（`disabled`）的 `/usr/local/bin/fv-ap`（配置文件 `/etc/fv-ap.conf`，模板见 [`../../rootfs/common/overlay-base/config/fv-ap.conf`](../../rootfs/common/overlay-base/config/fv-ap.conf)）。启动时动态创建独立 MAC 的虚拟接口 `ap0`（不影响 `wlan0` 现有连接），默认 `SSID=""` 自动派生为 `<当前主机名>-ap`（如 `kodiak-ubuntu-ap`），初始密码 `password123`（首次启用前请在 `/etc/fv-ap.conf` 中按需修改），默认 `BAND="auto"` 自动与 `wlan0` 异频错开并发（`wlan0` 在 5/6 GHz 时使用 2.4 GHz，其余情况使用 5 GHz `80 MHz`），也支持手动指定 `2.4g`、`5g` 或 `6g`（`6g` 需先切至开放 6 GHz 的监管域并自动启用纯 `WPA3-SAE`），并**自动将最后一次启停开关及手动频段/信道状态跨重启持久化**（开启状态下重启自动拉起热点，执行 `fv-ap stop` 停止后重启保持关闭，且彻底销毁 `ap0` 与 NAT/Docker 转发规则）：
  ```bash
  sudo fv-ap start                            # 按 /etc/fv-ap.conf 默认 BAND 启动并发热点
  sudo fv-ap start 2.4g                       # 本次手动指定 2.4 GHz 启动（可选 --channel 1..13）
  sudo fv-ap start 5g                         # 本次手动指定 5 GHz 启动（可选 --channel 36..48 / 149..165）
  sudo fv-ap start 6g                         # 本次手动指定 6 GHz 启动（需先开启 HK/US 监管域，可选 --channel 37/5/21...）
  sudo fv-ap set-band auto                    # 修改 /etc/fv-ap.conf 持久默认频段（auto | 2.4g | 5g | 6g）
  fv-ap status                                # 查看 wlan0 与 ap0 并发信道、频宽及已连接客户端
  sudo fv-ap stop                             # 停止热点并彻底销毁虚拟接口 ap0 与转发规则
  ```

### 6.6 四路千兆网口（`swp1..swp4`）独立网卡与硬件交换桥接配置

为兼顾无外壳丝印的裸板形态，板载 4 个千兆 RJ45 网口不预设固定 `WAN`/`LAN` 角色，由 `TC956x`（内部 DSA 主通道 `eth0`，系统自动保持无三层 IP 承载态并关闭冗余链路本地路由）与 `QCA8337N` 千兆交换芯片（`port@1/2/4/5` 对应 `swp1..swp4`）驱动：

- **系统默认策略（四口对称独立网卡 + 同网段双栈隔离）**：
  - **无预设角色与独立 DHCP 客户端**：`swp1..swp4` 四口地位完全对称，默认不绑定固定 `WAN`/`LAN` 角色，亦不在任何有线网口上启动 DHCP 服务端（仅 Type-C `usb0` 运行本地单线直连 DHCP 服务）。任意网口插入网线后均自动通过 DHCPv4 与 IPv6 SLAAC/DHCPv6 获取地址；可执行 `nmcli dev status` 或 `ip -br link` 根据 `connected` / `UP` 状态定位物理网口对应的 `swpN` 名称。
  - **每口独立固定 MAC 与 DHCP 身份**：`swp1` 使用单板 `factory` 分区校准 `LAN_MAC`（缺失时由 SoC 硬件序列号派生），`swp2..swp4` 基于单板 `soc_id`、芯片序列号与 `LAN_MAC` 确定性派生出唯一的本地管理单播 MAC（跨重启与重刷 9008 固件保持恒定）；NetworkManager 默认对 `swp*` 启用 `cloned-mac-address=preserve`、`ipv4.dhcp-client-id=mac` 与 `ipv6.dhcp-duid=ll`，使上游路由器将四个网口识别为四台独立主机。
  - **多口同网段双栈（IPv4 + IPv6）严格物理端口绑定**：系统默认启用 `arp_ignore=1`、`arp_announce=2`、`arp_filter=1`（配合内核 IPv6 NDP 原生接口严格匹配）及 `qcom-fv-dsa-policy-route` 三层源地址策略路由钩子。四个网口既可分别接入不同网段，也可**同时接入同一交换机 / 同一子网**——外部访问某一网口 IPv4/IPv6 地址的流量与该 IP 发出的流量严格绑定在对应物理网口收发，同时保持 `usb0`、`wlan0` 与 `docker0` 正常互通（本机主动发起连接时亦可通过 `ping -I swp2`、`curl --interface swp3` 或 `SO_BINDTODEVICE` 指定出口）。
  - **网口硬件卸载指示灯（`qca8k-0.0:0{0,1,3,4}:{green,amber}:swp{1..4}`）**：每个 RJ45 座上的绿灯（`green:swpN`）与黄灯（`amber:swpN`）默认绑定至对应 `swp1..swp4` 接口并启用 `QCA8337N` 芯片硬件级 `netdev` 卸载（`offloaded=1`，零 CPU 中断开销）：绿灯在 `10/100/1000 Mbps` 链路连通时常亮，黄灯随 `TX/RX` 收发流量闪烁。
- **按需切换 QCA8337 硬件二层交换桥接（免占用 CPU 带宽）**：
  `QCA8337N` 支持硬件二层线速交换（无三层硬件 NAT 引擎）。当两个或以上 `swp*` 网口加入同一 Linux 网桥（如 `br0`）时，内核 `qca8k` 驱动自动启用硬件桥接卸载（`offload`）：桥内物理网口之间的**同网段二层流量直接在交换芯片内部线速转发**，不经过 `SGMII` 总线与主控 CPU；跨网段三层路由与 NAT 转发仍由主控 CPU 内核网络栈处理。
  1. **硬件二层交换 + 保留开发板自身网络连通**（外部设备互访走芯片线速转发，同时通过 `br0` 与开发板互通；以下以桥接 `swp3`、`swp4` 为例，其余 `swp1`、`swp2` 保持独立网卡，四口全桥接同理追加 `swp1`、`swp2` 即可）：
     ```bash
     # 创建网桥 br0（关闭软件 STP 以避免阻塞硬件快速转发；默认由 br0 通过 DHCP 获取开发板 IP）
     sudo nmcli con add type bridge ifname br0 con-name br0 bridge.stp no
     # 如需改为开发板静态 IP：
     # sudo nmcli con mod br0 ipv4.addresses 192.168.1.10/24 ipv4.gateway 192.168.1.1 ipv4.dns "223.5.5.5" ipv4.method manual
     # 如需将 br0 作为下游局域网网关（自动在 br0 提供 DHCP 与 NAT，下游设备互访仍走硬件交换）：
     # sudo nmcli con mod br0 ipv4.addresses 192.168.50.1/24 ipv4.method shared

     # 将物理网口加入 br0（优先级高于默认有线连接，跨重启自动生效）
     sudo nmcli con add type ethernet ifname swp3 master br0 con-name br0-swp3 connection.autoconnect-priority 10
     sudo nmcli con add type ethernet ifname swp4 master br0 con-name br0-swp4 connection.autoconnect-priority 10
     sudo nmcli con up br0
     sudo nmcli con up br0-swp3
     sudo nmcli con up br0-swp4

     # 确认端口出现 master br0 与 offload 硬件卸载标志，并查看开发板 br0 地址
     bridge -d link show
     ip -br addr show br0
     ```
  2. **纯透明二层硬件交换**（桥接端口仅做线速交换透传，不对开发板本机暴露三层 IP）：
     ```bash
     sudo nmcli con mod br0 ipv4.method disabled ipv6.method disabled
     sudo nmcli con up br0
     ```
  3. **一键恢复默认四口独立网卡模式**：
     ```bash
     sudo nmcli con delete br0-swp3 br0-swp4 br0
     ```

### 6.7 显示、远程桌面、浏览器硬解、GPU/NPU/Docker 直通与系统维护策略

- **按需桌面与无物理屏抑制本地 `seat0` 登录屏 / RDP 套接字自动唤醒 / VPU H.264 硬编 / 注销回收**：未接物理显示器且无远程连接时保持 `gdm.service` 与 `gnome-remote-desktop.service` 停止（零图形内存占用）；当热插拔接入 HDMI/DP 显示器或收到 `:3389` RDP 连接请求（由 `qcom-fv-rdp-proxy.socket` 唤醒并转发至内部 `127.0.0.1:3390`）时自动拉起 GNOME Wayland 登录页（已全局屏蔽 `gnome-initial-setup` 首次/升级向导；无物理显示器仅通过 RDP 接入时自动将 `seat0` 置为 `CanGraphical=no` 抑制本地空闲 `gdm-greeter`，热插拔接入显示器时再动态拉起）。直接关闭 RDP 窗口时保留后台已登录桌面会话，点击「注销」且无显示器连接时自动停止 `gnome-remote-desktop` 与 `gdm` 回收内存（也可通过 `sudo /usr/local/sbin/qcom-fv-display-ondemand.sh status|start|stop` 手动查看或控制）。板端预装 `qcom-va-driver`（`>= 1.2.0-1+fv01`）后，`qcom-fv-grd-rdpgfx.so` 默认直连 **Turnip Vulkan 零拷贝 + `qcom-venus`（`/dev/video-enc0`）硬件 H.264（`AVC444v2` / `AVC420`）编码管线**（未装 VA-API 驱动或客户端不支持 H.264 时自动回退至 `Fast-Path SurfaceBits`），并由 `/etc/polkit-1/rules.d/40-qcom-fv-remote-desktop.rules` 免除活跃远程桌面会话的重复鉴权弹窗。
- **音频输出与外设切换**：ALSA UCM2（`QCS6490-FV01`）与内置 `snd-usb-audio` 同时支持 **HDMI 数字音频输出**（处于 7 寸 DSI 屏幕显示模式时自动跳过未激活的 `LT9611` HDMI 音频节点）、**3.5mm 耳机孔模拟音频**（启用 `LOHIFI` / `CLS_AB_HIFI` 恒定满摆幅高保真供电轨、`-2 dB` 数字裕量与 `-12 dB` 固定模拟增益，由 PipeWire 执行浮点软件音量控制）以及 **Type-C / USB 数字音频外设**（接入后自动优先切换）。
- **HDMI-IN 采集与热插拔自动同步（`/dev/video20`）**：`fv01-lt6911c` 驱动在上电与唤醒时自动向 `LT6911C` Shadow SRAM 装载 256 字节高刷 EDID（不改写芯片外挂 SPI Flash），支持 `3840×2160@30Hz`、`2560×1440@60Hz`、`1920×1080@120/100/75/60Hz` 及 `1280×720@120/100/60Hz` 等 HDMI 1.4b（`<= 340 MHz` TMDS）信号输入，并针对窄水平消隐（`HBLANK < 1.5 µs`，如 `1920×1080@120Hz` 与 `2560×1440@60Hz` CVT-RB）时序自动提升 MIPI D-PHY `byte_clk` 与行缓存读取延迟，消除奇数行丢弃导致的画面纵向压缩；后台 `qcom-fv-hdmi-in-bridge.service` 基于内核 `V4L2_EVENT_SOURCE_CHANGE` 事件自动同步 `CAMSS` 链路并映射为即选即用的 `/dev/video20`（设备名 `FV01 HDMI-IN`，`YUYV` 格式，`max_buffers=4` + `latest_frame=1` 零排队延迟防撕裂缓冲，OBS / Chrome / FFmpeg 可直接选用，无客户端采集时自动释放底层 `/dev/video0`）。
- **VA-API 硬件视频编解码、OBS 零拷贝高刷录制与播放器/浏览器硬解**：预装 `qcom-va-driver`（`1.2.0-1+fv01`）后，以下组件可直接调用 `/dev/video-dec0` 与 `/dev/video-enc0` 硬件编解码：
  - **OBS Studio**：支持 `ffmpeg_vaapi_tex` / `hevc_ffmpeg_vaapi_tex` OpenGL DMA-BUF 纹理零拷贝；在 OBS 录像编码器「FFmpeg 选项」中填入 `async_depth=6`，可在活跃 RDP 会话下以 `12 ~ 20 Mbps` 录制 `1920×1080@100fps` HEVC/H.264 画面；
  - **播放器与转码工具**：VLC / mpv / FFmpeg（`h264_vaapi` / `hevc_vaapi` / `-hwaccel vaapi`，高刷会话自动提升 VPU 频点与总线带宽）及 GStreamer（`vah264enc` / `vah265enc` / `vah264dec` / `vah265dec` / `vavp9dec`）；
  - **浏览器**：官方 Google Chrome（由 `qcom-fv-chrome-flags-sync` 自动加载 `/etc/opt/chrome/chrome-flags.conf` 与 `~/.config/chrome-flags.conf`）及双板定制版 `ungoogled-chromium`。
- **定制版 `Resources` 监控、GPU/NPU 与 Docker 容器直通**：桌面预装定制版 `resources`（`1.10.2-0ubuntu3.1+fv01`）实时监控 CPU、Adreno 643 GPU、Venus VPU 与 Hexagon `v68` NPU；全局已启用 `Freedreno` OpenGL 4.6、`Turnip` Vulkan 1.4、`RustiCL` OpenCL 3.0（`RUSTICL_ENABLE=freedreno`）及公开 FastRPC 服务（`cdsprpcd` / `adsprpcd`），支持在 Docker 容器内同时直通 GPU、VPU、NPU 与原生 EL2 `/dev/kvm`：
  ```bash
  docker run --rm -it \
    --device /dev/dri --device /dev/kvm \
    --device /dev/video-dec0 --device /dev/video-enc0 \
    --device /dev/dma_heap/system \
    --device /dev/fastrpc-cdsp --device /dev/fastrpc-adsp \
    -v /dsp:/dsp:ro -v /usr/local/lib:/usr/local/lib:ro \
    -e LD_LIBRARY_PATH=/usr/local/lib \
    -e RUSTICL_ENABLE=freedreno -e LIBVA_DRIVER_NAME=qcom \
    ubuntu:26.04 bash
  ```
- **静默运行与包锁定保护**：系统默认已关闭 `apt-daily`、`unattended-upgrades` 等全部后台自动更新定时器，并通过 `/etc/apt/preferences.d/nokernel.pref` 与 `apt-mark hold` 锁定主线内核、`qcom-va-driver` 及定制版 `resources` 软件包，防止 `apt upgrade` 覆盖板级组件。

### 6.8 常见问题排查

1. **执行 `fastboot` 时设备管理器出现 `05C6:9501` 而非 `18D1:D00D`**：
   - 说明原厂 Bootloader 的 DWC3 USB 端点 0 因非有序热复位停留在异常状态；切勿反复写入 `soft_connect=disconnect`，直接对开发板执行一次**完整断电重上电**即可恢复正常枚举。
2. **拔掉 HDMI 显示器后希望确认桌面内存占用**：
   - 执行 `systemctl status gdm.service` 或 `/usr/local/sbin/qcom-fv-display-ondemand.sh status` 可查看当前显示输出与本地桌面服务状态。
3. **同时接入 DC 12V 电源与电脑 Type-C（C-to-C PD）数据线时的取电优先级已知问题（待实机接入核验修复）**：
   - FV01 载板同样采用 `12V DC` 降压至约 `4.04 V` 接入 `PM7250B`（SPMI `SID 8`）`VBAT` 的模拟电池供电设计。原厂固件仅在 Linux 设备树禁用了 `pm7250b-smb5` / `qcom,charging-disabled`，但闭源 `adsp.mbn` 内的 `battman` 状态机（`SelectPlatform = 3`、`FloatVoltage = 4350 mV`、`EnSnk = 1`）仍保持激活，C-to-C 连接支持 PD 供电的电脑或扩展坞时会协商为 `sink` 并切换至 `USBIN` 取电。
   - 在跑满 CPU / GPU / NPU 重负载且电脑 Type-C 口限流较低时，建议优先使用 USB-A 转 Type-C 数据线（或避免接入低功率受限口）；类似 FV04 的内核自动电源路径仲裁（检测 `12V DC` 在位后置位 `PM7250B_USB_CMD_IL` `0-08 0x1354` `USBIN_SUSPEND=1`）待下次接入 FV01 实机核验寄存器后合入 `fv01-warm-reset.c`。

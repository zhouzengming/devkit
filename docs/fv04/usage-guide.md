# FV04 / 犀牛派 X1 (`QCS8550`) 系统构建、引导切换与使用指南

本指南说明如何在 **FV04 (`A8550PF1` / `A8550BF1`)** 与 **犀牛派 X1 (`RhinoPi-X1`)**（Qualcomm `QCS8550` / `KalamaP`，仓库脚本参数统一使用 `--board fv04`）开发板上完成原厂分区备份、闭源固件提取、主线 Linux 内核临时引导、开源 `U-Boot 2026.10` 与 Ubuntu 26.04 LTS 持久化部署、9008 整包刷机以及各项板载硬件功能的日常使用。

> 详细的硬件规格、I2C/UART/SPI 总线地址及 GPIO 引脚定义请查阅 [`../hardware-reference.md`](../hardware-reference.md)。

---

## 1. 启动链路与硬件安全边界说明

FV04 / 犀牛派 X1 完成开源引导链切换后的标准启动流程如下：

```text
PBL (Boot ROM)
 └─► XBL SBL1 (xbl_a) + AOP / SHRM / CPUCP
      └─► QSEE TrustZone (tz_a) + TME-L 硬件信任根验签
           └─► Gunyah EL2 Hypervisor (hyp_a，保持原厂签名镜像不动)
                └─► LUN4 uefi_a/uefi_b：开源 U-Boot 2026.10 (@ 0xa7000000，EL1 Host)
                     ├─ 从 SMEM 动态读取可用 RAM 表、8 位十六进制芯片序列号、SMBIOS 属性与 Partial Goods 核心/子系统屏蔽掩码
                     ├─ 自动识别 A/B 激活槽位，通过 TrustZone PAS_ID = 19 预载对应槽位 qupfw
                     ├─ 读取 PMK8550 SDAM2 重启标志，支持单线进入 USB Fastboot（跨 LUN 解析 + 校准分区写保护）/ 9008 EDL
                     └─ 按 GPT 分区名动态定位根分区（system -> /dev/sda4）读取 /boot/extlinux/extlinux.conf
                          └─► 主线 Linux 7.3.1-kalama + Ubuntu 26.04 LTS 根文件系统
```

> **重要安全约束（切勿改写 `hyp_a`）**：
> 即使板载 `OEM Secure Boot` 显示为 `Off`，量产 QCS8550 芯片内的 `TME-L` 硬件信任根仍强制校验 `hyp_a`（`sw_id = 0x15`）的高通根证书签名。**请勿向 `hyp_a` 分区刷入任何自编译未签名镜像**，否则会触发校验失败并直接落入 `9008` 模式。在保持原厂 `hyp_a` 不变的情况下，主线内核可直接通过 `/dev/gunyah` 接口运行多核 Linux 虚拟机。

---

## 2. 前置准备：备份原厂数据、底层分区与提取板载固件

> [!WARNING]
> **刷机前请先导出板内个人与业务数据**：后续执行 9008 整包刷写会重写主根分区与用户数据区，原系统内的用户文件、代码及容器数据（如 `/home`、`/data`、`/overlay`）会被**全部清空**。下方的 `backup_board.py` 仅备份全盘 GPT 与底层引导、固件及单板校准分区（默认跳过 `system`、`rootfs`、`userdata` 等大容量数据分区），**不会备份普通用户文件**；刷机前请先通过 `adb pull` 或 `scp` 将板内需保留的数据备份至宿主机。针对出厂预装 AidLux 软件栈且带有单板永久激活证书（位于根分区 `/etc/opt/aidlux` 与 `/mmkv`）的零售版犀牛派 X1 / FV04，运行 `build_9008_bundle.py` 时会自动调用 `aidlux_license.py` 检测并按序列号独立归档至 `resources/fv04/recovery/aidlux-license-<serial>/`（单独刷机前也可手动运行 `aidlux_license.py --board fv04 --backup`）。

首次连接运行原厂 Ubuntu 或原厂 Qualcomm Linux（`LE`）系统的 FV04 / 犀牛派 X1 开发板时，可通过单根 USB ADB（或 `--host` SSH）完成全盘 8 个 UFS LUN 的主备 GPT、全量底层固件分区及原厂 AidLux 激活授权备份，并提取运行主线内核所需的闭源固件：

```powershell
# 1. 流式只读备份全量底层引导分区与全盘 GPT（自动执行前后二次读取 SHA-256 校验）
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --adb

# （可选）若运行原厂 AidLux 系统，备份单板永久激活凭证；日后刷回官方原厂 AidLux 系统后传 --restore 一键恢复永久激活
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --backup
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --restore

# 2. 只读提取并合并板载闭源固件及 HDMI AudioReach 音频拓扑（输出至 firmware/staging/fv04/）
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb
```

---

## 3. 方式一：在原厂系统上零刷写体验主线内核

若希望保留原厂 `uefi_a`、`abl_a`、`boot_a` 与 Ubuntu 22.04 根分区不变，仅通过内存加载测试主线 Linux 内核：

1. **编译主线内核、设备树与模块**（详见 [`../modules/kernel.md`](../modules/kernel.md)；若在刚刷入的公版 `A8550BF1-Ubuntu-2025112013` 原厂系统上首次使用 `apt` 安装编译依赖，请先执行一次 `sudo dpkg --configure -a` 处理原厂镜像未完成的 `dpkg` 触发器）：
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
2. 在板端根分区 `/dev/sda4` 放置 `/boot/extlinux/extlinux.conf`（模板见 [`../../uefi/extlinux/fv04.conf`](../../uefi/extlinux/fv04.conf)）、主线内核 `/boot/vmlinuz-7.3.1-kalama`（同时保留一份 `/boot/vmlinuz-7.3.1-kalama.bak` 备用内核）与 `/boot/qcs8550-fv04.dtb`；
3. 先通过内存链式引导验证 U-Boot 能否正常读取 UFS 启动主线系统：
   ```powershell
   fastboot boot scratch/fv04/images/u-boot-fv04-chainload.img
   ```
4. 验证无误后，可将 `u-boot-fv04-uefi.mbn` 刷入 `LUN 4` `uefi_a`（及备用槽 `uefi_b`）并回读校验 SHA-256。持久化后 U-Boot Fastboot 枚举序列号与 ADB 保持一致（均为芯片 QFPROM 8 位小写十六进制 `serial_num`），支持直接按分区名跨 `scsi 0..5` 查询/刷写常规分区，并默认写保护 `persist`、`cdt`、`ddr`、`modemst*`、`fsg`、`secdata` 等单板校准分区。

### 4.2 构建 Ubuntu 26.04 LTS 系统与 9008 整包刷写

- **一键全链路构建 9008 刷机包**：开发板运行原厂 Ubuntu、原厂 Qualcomm Linux（`LE`）或主线 Ubuntu 并通过 USB ADB / SSH 在线时，直接运行 [`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) `--board fv04 --install-google-chrome`（宿主机需走代理访问海外站点时可附加 `--proxy 7890` 或 `--proxy <IP:端口>`，由宿主机预拉取海外资源，板端保持境内直连或离线不变）。脚本会自动串行完成：实机全量分区只读备份（原厂非 root `adbd` 下自动通过内置 `su` 获取读取权限）与原厂 AidLux 激活凭证自动检测归档（若存在则保存至 `resources/fv04/recovery/aidlux-license-<serial>/` 并打印恢复命令）、固件提取、板端持久化隔离沙箱部署（默认 `/var/tmp/devkit-buildroot`；若 `/var/tmp` 为 `tmpfs` 或根分区小于 `16 GiB` 则自动切换至 `/overlay/devkit-buildroot` 并重挂载为 `rw,exec,suid,dev`，同时自动从本地 `release/shared/` 或 GitHub Releases 拉取预构建沙箱包并校验 SHA-256）、主线内核与 U-Boot 编译（检测到公版旧款 `2025-07-25` `devcfg.mbn` 时自动在运行态 DTB 中禁用未映射的 40-pin QUPv3 节点防止 XPU 中止）、临时 `overlayfs` 层现编 `qcom-va-driver` 与定制版 `resources` 监视器（`ungoogled-chromium` 默认不装，仅在传入 `--install-ungoogled-chromium` 时打入）、Ubuntu 26.04 `ext4` 装机脱敏、`release/fv04/` 归档，以及自动获取 `xbl_s_devprg_ns.melf` 签名编程器并组装校验 6-LUN 9008 刷机包。默认开启 `--resume` 断点续跑与 `*-cache/` 缓存，中断后重跑原命令即可继续（详见 [`../modules/tools.md`](../modules/tools.md)）。
- **分步从零构建根文件系统**：按 [`../modules/rootfs.md`](../modules/rootfs.md) 运行 `bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv04`，默认管理员账户为 `ubuntu` / `password`（首次登录后请及时修改密码）；离线打包分发前运行 `python3 tools/rootfs/oem_prepare_rootfs.py --root <mountpoint> --board fv04` 清理机器标识与缓存，随后可通过 [`../../tools/release/assemble_9008_package.py`](../../tools/release/assemble_9008_package.py) 结合 [`../../firmware/manifests/9008/fv04/`](../../firmware/manifests/9008/fv04/) 仅依靠实机备份目录 `resources/fv04/recovery/device-backup-*` 组装不覆盖单板校准分区的 6-LUN 9008 刷机包（脚本自动从实机备份裁切全部 LUN 1..4 签名固件、从 `release/shared/` 或 GitHub Releases 校验获取 `xbl_s_devprg_ns.melf` 编程器，并校验 `devcfg.mbn` 的 40-pin QUPv3 总线权限表；详见 [`../modules/tools.md`](../modules/tools.md)）。
- **进入 9008 模式的两种方式**：
  - **系统在线免短接切入**：当开发板处于原厂 5.15 或主线 `7.3.1-kalama` 系统且 ADB 在线时，直接在宿主机调用 `flash_9008.py --auto-edl`（或在板端执行 `sudo systemctl --reboot-argument=edl reboot`），系统会自动保持 USB 中继供电并切入 `9008` 端口完成烧录。
  - **关机冷态按键切入（系统无法启动时）**：若从已加载过 `SHRM` 的引导阶段（如 U-Boot/UEFI）热复位进 `9008`，原厂签名编程器（`xbl_s_devprg_ns.melf`）初始化 DDR 时会自动硬复位退出；手工救砖时请先执行关机（`sudo poweroff`）或断开电源，再**按住板载 `EDL` 键的同时点按电源键（或上电）**进入冷态 `9008` 端口。
- **命令行一键烧录（Windows 宿主机安装 QPST 后执行）**：
  FV04 / 犀牛派 X1 原厂 Ubuntu、Android（`T04_LA`）与 Linux（`LE`）固件共享一致的 `LUN 4 = 4 GiB`（`1,048,576` 个 4K 扇区）UFS 3.1 分区几何，常规机器无需执行 `Provision` 即可直接刷写；6-LUN 整包刷写时脚本默认动态清零 `ddr` 分区前 5 扇区（`20 KiB`）触发 XBL 首启重新训练内存以适配不同批次颗粒与跨固件迁移（传入 `--keep-ddr-training` 可保留原训练缓存，`--system-only` 默认不触碰 `ddr`）；若更换空白 UFS 颗粒需附带 `--provision`，脚本会自动在提交 `provision_ufs31.xml` 前清零 `LUN 1/2` XBL 首部魔数，使硬复位后直接回落冷态 `9008` 完成无缝续刷：
  ```powershell
  # 先做离线包完整性与工具检查（不触碰硬件）
  .\.venv\Scripts\python.exe tools\release\flash_9008.py --board fv04 --pkg-dir <9008-pkg-dir> --dry-run

  # 系统 ADB 在线时：免短接自动切入 9008、校验 LUN4 容量并全量刷入 LUN 0..5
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
- **刷后上电供电要求（务必接入 DC 12V 电源）**：
  - 9008 Firehose 下载阶段功耗较低，仅插电脑 USB Type-C 数据口（`SDP` `5V / 500 mA`）也可能完成烧录；但撤除 EDL 短接正常启动 Linux 时，内核在 `mem auto-init` 后初始化全盘内存页（`memblock_free_all`）的瞬时功耗远超电脑 USB 口限流。若未接入 **DC 12V / 5A 独立电源**，PM8550B（`Azura`）会触发欠压锁定（`PM: UVLO|PMIC_RB on Azura` + `PON by SMPL`）并在 `mem auto-init` 处以约 `9.5 s` 为周期静默循环掉电重启。刷完重启前请确保 DC 12V 电源已正常供电。
  - 当 **DC 12V 电源** 与支持供电的电脑 **Type-C PD 数据线** 同时接入时，主线内核会在检测到 `12V DC` 在位（`PM8550 GPIO5`）后自动挂起 `PM8550B` 的 `USBIN` 取电与充电通路（`0-07 0x2954` `USBIN_SUSPEND=1`），确保整机始终由 `12V` 主电源供电、避免电脑 USB-C 口限流触发掉电，同时保持 Type-C 的 `ADB`、`usb0` 与虚拟串口数据通信正常在线；仅在未接入 `12V DC` 时才允许从 `Type-C USBIN` 取电。

---

## 5. 板载功能日常使用说明

### 5.1 默认凭据、四种连接访问方式与单线模式切换

> [!IMPORTANT]
> **Type-C 接口三合一复合功能提示**：FV04 / 犀牛派 X1 的 **Type-C 口**通过单根数据线连接电脑后，会自动枚举为同时包含 **USB ADB + USB 虚拟网卡（`usb0`）+ USB 虚拟串口（`/dev/ttyGS0`）** 的复合设备。无需接入网线、显示器或硬件调试串口，仅凭一根 USB 线即可使用下述全部四种方式访问开发板。

- **系统默认账户与登录凭据**（默认主机名 **`kalama-ubuntu`**）：
  - **本地桌面 / SSH / 串口终端 / `sudo`**：默认用户名 **`ubuntu`**，初始密码 **`password`**（登录后执行 `passwd` 修改系统密码）；
  - **RDP 远程桌面（端口 `3389`）**：默认用户名 **`ubuntu`**，初始密码 **`password`**（执行 `sudo grdctl --system rdp set-credentials <用户名> <密码>` 可单独修改 RDP 凭据）；
  - **USB ADB（`adb shell`）**：免密直接进入 `root` 交互式 `bash`（内置 `qcom-fv-adbd-shell` 垫片，支持方向键与历史记录行编辑）。
- **四种连接与访问方式**：
  1. **SSH 终端访问（端口 `22`）**：
     - **经 USB 虚拟网卡单线直连**：板端 `usb0` 固定地址为 `172.16.42.1/24` 并内置自动 DHCP 服务，电脑接上 Type-C 线后自动获取 `172.16.42.x` 地址，直接执行 `ssh ubuntu@172.16.42.1`（若个别旧版网卡驱动未自动获取地址，手动为该 USB 网卡配置 `172.16.42.2/24` 即可）；
     - **经千兆网口或 Wi-Fi 访问**：板载 4 个千兆 RJ45 网口对应 `swp1..swp4`（四口功能对称、各自拥有独立固定 MAC，默认均为纯 DHCP 客户端，任意网口插入网线均可直接获取地址），无线网卡为 `wlan0`，接入局域网后执行 `ssh ubuntu@<局域网IP>`。
  2. **RDP 远程图形桌面（端口 `3389`）**：
     - 系统通过 `qcom-fv-rdp-proxy.socket` 默认监听 `:3389`（未接显示器且无 RDP 连接时不启动 `gdm`，连入 `:3389` 时约 `0.3s` 自动唤醒桌面并透明转发至内部 `127.0.0.1:3390`），支持使用 Windows `mstsc.exe`、macOS / iOS `Windows App` 或 Linux `Remmina` / `xfreerdp3` 连接 **`172.16.42.1:3389`**（走 USB 虚拟网卡高带宽单线直连）或 **`<局域网IP>:3389`**，登录凭据为 `ubuntu` / `password`。
  3. **USB 虚拟串口（CDC-ACM，`115200 8N1`）**：
     - Type-C 线接入电脑后免驱枚举出标准串口（Windows 设备管理器显示为 `USB 串行设备 (COMx)`，Linux 主机显示为 `/dev/ttyACM0`，对应板端 `/dev/ttyGS0`），按 `115200 8N1` 打开即可使用 `ubuntu` / `password` 登录终端（在 Linux 启动后生效；观察 U-Boot 菜单与早期内核日志请使用硬件串口 `ttyMSM0`）。
  4. **USB ADB（免密交互终端与文件传输）**：
     - 在电脑端执行 `adb devices` 查看在线设备，`adb shell` 免密进入板端 `root` 终端，`adb push <本地路径> <板端路径>` / `adb pull <板端路径> <本地路径>` 高速传输文件。
- **开机状态指示灯**：系统启动后三色指示灯执行三次同步白灯呼吸（约 `6.7s`），随后保持低亮度绿灯常亮（`/sys/class/leds/green/brightness = 1`），关机时自动熄灭。
- **四路高亮白光补光/闪光 LED（`white:flash-0..3`）**：核心板边缘（散热金属块风扇下方矩形镂空处）贴装有 4 颗由 `PM8550` `led-controller@ee00`（`FLED1..FLED4`，`leds-qcom-flash` 驱动）独立驱动的高亮白光 LED，开机默认保持关闭（`0`），支持常亮连续调光（`brightness` `0..255` 对应 `0..500 mA`）与硬件定时大电流频闪（`flash_brightness` 最高 `1500000` μA、`flash_timeout` 最长 `1280000` μs）：
  ```bash
  # 常亮调光（以低亮度 32 ≈ 62 mA 点亮第 0 路为例，写 0 关闭）
  echo 32 | sudo tee /sys/class/leds/white:flash-0/brightness
  echo 0  | sudo tee /sys/class/leds/white:flash-0/brightness

  # 单次硬件定时频闪（以 1000 mA 持续 200 ms 为例，超时后由 PMIC 硬件自动关断）
  echo 1000000 | sudo tee /sys/class/leds/white:flash-0/flash_brightness
  echo 200000  | sudo tee /sys/class/leds/white:flash-0/flash_timeout
  echo 1       | sudo tee /sys/class/leds/white:flash-0/flash_strobe
  ```

常用模式切换命令：
```bash
# 有序卸载 USB Gadget 后重启进入 U-Boot Fastboot 模式（18D1:D00D）
sudo /usr/local/sbin/reboot_to_bootloader_clean

# 免短接重启进入 9008 EDL 模式
sudo systemctl --reboot-argument=edl reboot

# 软关机（已关闭 PMIC 运输模式误触发，关机后不会自动重开，点按电源键即可唤醒开机）
sudo poweroff
```

### 5.2 散热风扇温控曲线编辑、调频与快捷键控制

- **系统内直接编辑温控曲线（免改设备树）**：风扇运行策略由 `/etc/fan-control.conf`（模板见 [`../../rootfs/board-packages/fv04/fan/fan-control.conf`](../../rootfs/board-packages/fv04/fan/fan-control.conf)）控制，`qcs8550-fv04.dts` 中的阶梯参数仅作早期启动与守护服务退出时的内核级防过热兜底。内核 `pwm-gpio` 高精度定时器默认绑定在末位最小能效核 `CPU2`（Cortex-A510，带一阶 ΔΣ 闭环脉宽补偿并与 unbound 工作队列隔离）上运行，`0%` 停转（自动切断 `GPIO43` 5V 供电）与 `100%` 满速时均自动停表输出固定电平、不产生定时器中断。
- **`/etc/fan-control.conf` 核心配置项**：
  - `control`：`userspace`（默认，由守护进程按自定义曲线控制）或 `kernel`（交由内核 `step_wise` 控制）；
  - `curve`：任意多点「温度°C:占空比」曲线（支持百分比或 `0..255` 整数，默认 `35:35%, 50:50%, 70:75%, 80:100%`；低于首点温度减 `stop_hysteresis_c` 时自动停转并切断 5V 供电）；
  - `curve_mode`：`step`（阶梯分档，默认）或 `linear`（相邻节点线性无级插值）；
  - `hysteresis_c` / `stop_hysteresis_c`：档位降温回差（默认 `2.0 °C`）与最低档停转回差（默认 `5.0 °C`）；
  - `pwm_freq_hz`：PWM 频率（范围 `100..100000` Hz，默认 `25000` Hz；填 `default` 保持设备树周期）；
  - `sensors`：逗号分隔的温度传感器通配列表（每轮取峰值温度驱动风扇，默认 `cpu-thermal, cpuss*-thermal` 以兼容部分核心屏蔽的 6 核板型，支持扩展为 `cpu*-thermal, cpuss*-thermal, cpu*-bottom-thermal, gpuss-*-thermal, nspss-*-thermal, usb-thermal, nvme`）。
- **命令行与物理组合键控制**：同时按下板载 **音量加 + 音量减** 按键，可在「强制关闭风扇并切断 5V 供电（`off`）」与「恢复自定义曲线自动温控（`auto`）」之间切换，状态跨重启持久化于 `/var/lib/fan-control/state`：
  ```bash
  sudo fan-control status   # 查看当前温控曲线、峰值传感器温度、PWM 占空比与频率
  fan-control check-config  # 修改 /etc/fan-control.conf 后做语法与参数范围校验
  sudo fan-control reload   # 免重启热重载配置立即生效（等价于 sudo systemctl reload fan-control）
  sudo fan-control off      # 手动强制停转并切断风扇 5V 供电
  sudo fan-control auto     # 恢复自动温控模式
  sudo fan-control toggle   # 在 off 与 auto 之间切换
  ```

### 5.3 40-Pin 排针功能控制（I2C / SPI / UART / GPIO / CAN-FD）

在搭载标准 `devcfg.mbn` 的 FV04 / 犀牛派 X1 主线系统下，40-Pin 扩展排针的 I2C、SPI 与高速 UART 总线开机原生就绪（注：若底板运行公版 `2025112013` 旧款 `2025-07-25` `devcfg.mbn`，构建与打包工具会自动隔离未开放权限的 QUPv3 节点以防 XPU 异常）：

| 接口类型 | 系统设备节点 | 控制器基址（QUP 引擎） | 对应 TLMM 引脚 | 默认速率 / 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **I2C** | `/dev/i2c-6` | `0x00a80000`（`qupv3_1` SE0 `i2c0`） | `gpio28` (SDA), `gpio29` (SCL) | `400 kHz` |
| **I2C** | `/dev/i2c-7` | `0x00a84000`（`qupv3_1` SE1 `i2c1`） | `gpio32` (SDA), `gpio33` (SCL) | `400 kHz` |
| **I2C** | `/dev/i2c-8` | `0x00a8c000`（`qupv3_1` SE3 `i2c3`） | `gpio40` (SDA), `gpio41` (SCL) | `400 kHz` |
| **UART** | `/dev/ttyHS2` | `0x00a88000`（`qupv3_1` SE2 `uart2`） | `gpio38` (TX), `gpio39` (RX) | 2 线串口（`dialout` 组可读写） |
| **UART** | `/dev/ttyHS3` | `0x00a90000`（`qupv3_1` SE4 `uart4`） | `gpio46` (TX), `gpio47` (RX) | 2 线串口 |
| **UART** | `/dev/ttyHS4` | `0x00880000`（`qupv3_2` SE0 `uart8`） | `gpio56` (CTS), `gpio57` (RTS), `gpio58` (TX), `gpio59` (RX) | 4 线硬件流控串口 |
| **UART** | `/dev/ttyHS5` | `0x00884000`（`qupv3_2` SE1 `uart9`） | `gpio62` (TX), `gpio63` (RX) | 2 线串口 |
| **SPI** | `/dev/spidev0.0` | `0x00888000`（`qupv3_2` SE2 `spi10`） | `gpio64` (MISO), `gpio65` (MOSI), `gpio66` (CLK), `gpio67` (CS) | 用户态 `spidev`（最高 `12 MHz`） |
| **CAN-FD（可选）** | `can0` | `0x00a98000`（`qupv3_1` SE6 `spi6`） | `gpio48..51` + 中断 `gpio17` | 需外接 `MCP2517FD/2518FD` 子卡并启用叠加包 |

常用排针操作示例（系统已预装 `i2c-tools`、`gpiod` 与 `can-utils`）：
```bash
# 1. 扫描排针 I2C 总线外设（以 /dev/i2c-6 为例）
sudo i2cdetect -y -r 6

# 2. 通过字符设备 libgpiod 操作空闲排针 GPIO（先确认 f100000.pinctrl 对应的 gpiochip 编号，通常为 gpiochip8）
gpiodetect | grep f100000.pinctrl
sudo gpioget -c /dev/gpiochip8 <gpio编号>
sudo gpioset -c /dev/gpiochip8 <gpio编号>=1

# 3. 配置并使用排针高速串口（以 4 线串口 /dev/ttyHS4 为例）
stty -F /dev/ttyHS4 115200 cs8 -cstopb -parenb -crtscts

# 4. 接入 MCP2517FD/2518FD 扩展子卡时：在 /boot/extlinux/extlinux.conf 默认启动项下添加
#    FDTOVERLAYS /boot/overlays/fv04-can-mcp2517fd.dtbo 重启后拉起 CAN-FD 接口
sudo ip link set can0 up type can bitrate 500000 dbitrate 2000000 fd on
candump can0
```

### 5.4 显示、远程桌面、音频与 VPU 硬编硬解

- **HDMI 高刷与按需桌面启停（含无物理屏抑制本地 `seat0` 登录屏、RDP 套接字唤醒与注销回收）**：`LT9611` 支持 `1080p` `60 / 100 / 120 Hz` 刷新率切换与息屏唤醒恢复。系统默认停留在登录页（不自动登录桌面）并已全局屏蔽 `gnome-initial-setup` 首次/升级欢迎向导；开机未接显示器且无 RDP 连接时保持 `gdm.service` 与 `gnome-remote-desktop.service` 停止（节省约 `900 MiB` 内存），仅在**检测到 HDMI/DP 显示器插入**或**收到 `:3389` RDP 连接请求**（由 `qcom-fv-rdp-proxy.socket` 唤醒并通过 `systemd-socket-proxyd` 转发至内部 `127.0.0.1:3390`，实测冷唤醒约 `0.3s`）时自动启动桌面。当仅通过 RDP 连接而无物理显示器接入时，系统自动将本地 `seat0` 置为 `CanGraphical=no`（`72-qcom-fv-seat-headless.rules`），避免后台空跑本地 `gdm-greeter` 登录屏（额外节省约 `300 MiB` 内存与 GPU 显存），中途热插拔接入物理显示器时再动态拉起本地登录屏，拔出显示器且本地无登录会话时自动回收本地登录屏。直接关闭 RDP 窗口不点击注销时保留后台桌面会话以便重连恢复；点击「注销」退出全部图形用户会话（或未登录即断开）且无物理显示器连接时，系统会在短暂延迟后自动停止 `gnome-remote-desktop.service` 与 `gdm.service` 回收内存（也可通过 `sudo /usr/local/sbin/qcom-fv-display-ondemand.sh status|start|stop` 手动查看或控制）。
- **RDP 远程桌面 VPU H.264 硬编与免重复鉴权**：默认启用 GNOME Remote Desktop（端口 `3389`，默认凭据 `ubuntu` / `password`），并内置活跃远程会话 Polkit 授权规则（`/etc/polkit-1/rules.d/40-qcom-fv-remote-desktop.rules`），使 `sudo` / `netdev` 用户在远程桌面执行网络配置、色彩管理与软件源查询时免除重复密码弹窗。板端安装 `qcom-va-driver`（`>= 1.2.0-1+fv04`）后，所有支持 H.264 的 RDP 客户端（标准 x64 Windows `mstsc.exe`、Linux `xfreerdp3` / Remmina / GNOME Connections、macOS / iOS `Windows App` 等）默认直连 **Turnip Vulkan 零拷贝 + `qcom-iris-encoder`（`/dev/video-enc0`）硬件 H.264（`AVC444v2` / `AVC420`）编码管线**。
  - 若客户端为同时安装了 `IddCx` 虚拟显示驱动（如向日葵 `OrayIddDriver`）的 Windows 11 ARM64 主机，`mstsc.exe` 在默认 `EnableHardwareMode=1` 下可能触发客户端侧 D3D11 离屏交换链黑屏（仅显示鼠标）；可在该 Windows 客户端执行 `reg add "HKCU\Software\Microsoft\Terminal Server Client" /v EnableHardwareMode /t REG_DWORD /d 0 /f` 关闭 `mstsc` 本地 D3D11 呈现器（继续使用板端 VPU H.264 硬编），或在板端设置环境变量 `QCOM_FV_GRD_MODE=bridge` 切换至 Fast-Path `SurfaceBits`（`NSCodec` / `RemoteFX`）桥接模式。
- **音频切换**：ALSA UCM2（`QCS8550-FV04`）与内置 `snd-usb-audio` 同时支持 **HDMI / USB-C DP 数字音频输出**、**3.5mm 耳机孔模拟音频**（启用 `LOHIFI` / `CLS_AB_HIFI` 恒定满摆幅高保真供电轨、`-2 dB` 数字裕量与 `-12 dB` 固定模拟增益，由 PipeWire 执行浮点软件音量控制）以及 **Type-C / USB 数字音频外设**（接入后自动优先切换）。
- **浏览器零拷贝硬解与自定义参数扩展**：安装官方 Google Chrome 时，`qcom-fv-chrome-flags-sync`（配合 APT 钩子 `/etc/apt/apt.conf.d/90qcom-fv-chrome-flags`）通过 `dpkg-divert` 自动包装启动入口并在每次浏览器升级后自动保持，无论是从桌面图标还是命令行启动均自动加载系统级 `/etc/opt/chrome/chrome-flags.conf` 启用原生 Wayland 与 `DRM_PRIME_2` DMA-BUF 零拷贝硬解。如需追加个人浏览器参数，写入 `~/.config/chrome-flags.conf` 即可（每行一个参数，包装器会自动合并 `--enable-features` 与 `--disable-features`）。
- **VA-API 硬件视频编解码（浏览器 / FFmpeg / GStreamer）**：安装 `qcom-va-driver`（`1.2.0-1+fv04`）后：
  - **硬件解码**：官方 Google Chrome、定制版 `ungoogled-chromium`、FFmpeg 与 GStreamer 可通过 `/dev/video-dec0` 硬解 H.264 / HEVC / VP9 / AV1（最高 4K）；
  - **硬件编码**：FFmpeg（`h264_vaapi`、`hevc_vaapi`）与 GStreamer（`vah264enc`、`vah265enc`）可通过 `/dev/video-enc0` 硬编 H.264（8-bit）与 HEVC（`Main` 8-bit 及 `Main10` 10-bit `P010`，支持 `Main` / `High Tier`，实测 `1080p` 8-bit > 500 fps、10-bit > 460 fps、`4K` 8-bit > 150 fps、10-bit ~ 98 fps，支持 EGL/Vulkan DMA-BUF 零拷贝直通）：
    ```bash
    # FFmpeg H.264 8-bit / HEVC Main10 10-bit VA-API 硬编示例
    ffmpeg -vaapi_device /dev/dri/renderD128 -f lavfi -i testsrc2=size=1920x1080:rate=60 \
      -vf 'format=nv12,hwupload' -c:v h264_vaapi -b:v 10M -frames:v 300 out_h264.mp4
    ffmpeg -vaapi_device /dev/dri/renderD128 -f lavfi -i testsrc2=size=3840x2160:rate=30 \
      -vf 'format=p010,hwupload' -c:v hevc_vaapi -profile:v main10 -b:v 20M -frames:v 150 out_hevc10.mp4

    # GStreamer HEVC 8-bit / 10-bit VA-API 硬编示例
    gst-launch-1.0 videotestsrc num-buffers=300 ! video/x-raw,format=P010_10LE,width=1920,height=1080,framerate=60/1 \
      ! vah265enc bitrate=10000 ! h265parse ! mp4mux ! filesink location=out_hevc10.mp4
    ```

### 5.5 Wi-Fi 7 国家码、6 GHz 频段（`fv04-wifi-regdom`）与按需并发无线热点（`fv-ap`）

- **无线监管域与 6 GHz 频段切换（`fv04-wifi-regdom`）**：板载 `WCN7850`（`ath12k`）支持 2.4 / 5 / 6 GHz 三频 Wi-Fi 7，系统默认开机应用 `CN` 监管域（关闭 6 GHz）。可通过预装的 `/usr/local/sbin/fv04-wifi-regdom` 查看状态、临时切换国家码或限制发射功率、以及持久化开机默认监管域：
  ```bash
  sudo fv04-wifi-regdom status                # 查看当前无线监管域与 6 GHz 频段开启状态
  sudo fv04-wifi-regdom hk                    # 临时切换至 HK（解锁 5945-6425 MHz 6 GHz 频段）
  sudo fv04-wifi-regdom us --limit-dbm 20     # 临时切换至 US（5925-7125 MHz）并限制最大发射功率为 20 dBm
  sudo fv04-wifi-regdom cn                    # 切回 CN 默认合规模式并关闭 6 GHz
  sudo fv04-wifi-regdom set-default HK        # 写入 /etc/default/fv04-wifi-regdom 开机持久化并立即应用
  ```
- **按需并发无线热点（`fv-ap`，边连 Wi-Fi 边释放热点）**：由于单网卡客户端固件限制 `#{ managed } <= 1`，在 GNOME 桌面直接开启系统热点会断开 `wlan0` 当前连接的外部 Wi-Fi。系统预置初始关闭（`disabled`）的 `/usr/local/bin/fv-ap`（配置位于 `/etc/fv-ap.conf`，模板见 [`../../rootfs/common/overlay-base/config/fv-ap.conf`](../../rootfs/common/overlay-base/config/fv-ap.conf)），启动时动态创建独立本地管理 MAC 的虚拟接口 `ap0`（由 NetworkManager 忽略托管），联动 `hostapd`、绑定 `ap0` 的独立 `dnsmasq`、`nftables` NAT 表及 Docker `DOCKER-USER` 转发放行规则，并**自动将最后一次启停开关及手动频段/信道状态跨重启持久化**（开启状态下重启会自动恢复热点，执行 `fv-ap stop` 停止后重启保持关闭，且彻底销毁 `ap0` 与防火墙规则）：
  - **`/etc/fv-ap.conf` 核心配置项**：
    - `SSID`：热点名称（默认留空 `""`，自动取 `<当前主机名>-ap`，如 `kalama-ubuntu-ap`）；
    - `PASSPHRASE`：WPA 预共享密钥（`8..63` 位 ASCII 字符，初始值 `password123`，首次启用前请按需修改）；
    - `BAND`：默认频段策略，支持 `auto`（默认，当 `wlan0` 连接在 5/6 GHz Wi-Fi 时自动使用 2.4 GHz 异频全双工并发，其余情况使用 5 GHz `80 MHz`）、`2.4g`（固定 2.4 GHz）、`5g`（固定 5 GHz，`wlan0` 同在非 DFS 5 GHz 时自动对齐同信道并发）或 `6g`（固定 6 GHz，需先切至开放 6 GHz 的监管域并按 IEEE 802.11ax 规范强制启用纯 `WPA3-SAE`）；
    - `CHANNEL_2_4G` / `CHANNEL_5G` / `CHANNEL_6G`：对应频段未被 `wlan0` 锁定信道时的默认信道（默认 `6`、`149` 与 `37` PSC 优选扫描信道）；
    - `SECURITY`：`2.4g` / `5g` 模式下的加密协议，支持 `wpa2`（默认，WPA2-PSK CCMP）或 `wpa2+wpa3`（WPA2/WPA3-SAE 混合模式；`6g` 模式固定使用纯 `WPA3-SAE`）；
    - `SUBNET_CIDR`：`ap0` 热点网关与子网（默认 `10.42.0.1/24`）。
  ```bash
  sudo fv-ap start                            # 按 /etc/fv-ap.conf 默认 BAND 启动并发热点
  sudo fv-ap start 2.4g                       # 本次手动指定 2.4 GHz 启动（可选 --channel 1..13）
  sudo fv-ap start 5g                         # 本次手动指定 5 GHz 启动（可选 --channel 36..48 / 149..165）
  sudo fv-ap start 6g                         # 本次手动指定 6 GHz 启动（需先开启 HK/US 监管域，可选 --channel 37/5/21...）
  sudo fv-ap set-band auto                    # 修改 /etc/fv-ap.conf 持久默认频段（auto | 2.4g | 5g | 6g）
  fv-ap status                                # 查看 wlan0 与 ap0 并发信道、频宽及已连接客户端
  sudo fv-ap stop                             # 停止热点并彻底销毁虚拟接口 ap0 与转发规则
  ```

### 5.6 四路千兆网口（`swp1..swp4`）独立网卡与硬件交换桥接配置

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

### 5.7 GPU / Hexagon NPU 加速、Docker 容器直通与系统维护策略

- **定制版 GNOME `Resources` 硬件监控**：桌面预装打入高通 ARM64 补丁的 `resources`（`1.10.2-0ubuntu3.1+fv04`），图形化实时显示各 CPU 核心簇、**Adreno 740 GPU 频率与占用率、Iris VPU 视频引擎、Hexagon CDSP/NPU 状态**、NVMe/UFS 吞吐及板载热敏温区。
- **Adreno 740 GPU 与公开 FastRPC / QAIRT 环境**：系统全局预置 `Freedreno` OpenGL 4.6 / GLES 3.2、`Turnip` Vulkan 1.4、`RustiCL` OpenCL 3.0（`/etc/environment.d/60-qcom-fv-gpu.conf` 设置 `RUSTICL_ENABLE=freedreno`）及 Adreno 740 GTK4/Mutter 防局部重绘闪烁环境变量（`/etc/environment.d/65-fv04-gpu-flicker.conf`），默认运行 `adsprpcd` 与 `cdsprpcd` 守护进程（暴露 `/dev/fastrpc-adsp`、`/dev/fastrpc-cdsp`、`/dev/fastrpc-cdsp-secure` 与 `/usr/lib/dsp` 符号链接），并按高通官方 QPM3 标准路径 `/opt/qcom/aistack/qairt/<版本号>`（如 `/opt/qcom/aistack/qairt/2.52.0.261104`）自动加载 `QAIRT_SDK_ROOT`、`ADSP_LIBRARY_PATH` 与 `ldconfig` 运行库，开箱即可运行 Hexagon HTP `v73` 模型推理：
  ```bash
  vulkaninfo --summary                      # 验证 Turnip Adreno 740 Vulkan 1.4
  clinfo --list                             # 验证 RustiCL Adreno 740 OpenCL 3.0
  systemctl status cdsprpcd adsprpcd        # 查看 Hexagon CDSP / ADSP FastRPC 服务状态
  ```
- **Docker 容器直通 GPU + VPU + Hexagon NPU**：`ubuntu` 用户默认已加入 `docker`、`render`、`video`、`fastrpc` 组，可通过映射对应字符设备与只读库目录在容器内同时调用 Vulkan / OpenCL、VPU 硬编硬解与 Hexagon NPU：
  ```bash
  docker run --rm -it \
    --device /dev/dri \
    --device /dev/video17 --device /dev/video18 \
    --device /dev/dma_heap/system \
    --device /dev/fastrpc-cdsp --device /dev/fastrpc-cdsp-secure --device /dev/fastrpc-adsp \
    -v /dsp:/dsp:ro -v /usr/local/lib:/usr/local/lib:ro \
    -e LD_LIBRARY_PATH=/usr/local/lib \
    -e RUSTICL_ENABLE=freedreno -e LIBVA_DRIVER_NAME=qcom \
    ubuntu:26.04 bash
  ```
- **静默运行与包锁定保护**：系统默认已禁用 `apt-daily`、`unattended-upgrades` 等全部后台自动更新定时器，并通过 `/etc/apt/preferences.d/nokernel.pref` 与 `apt-mark hold` 锁定主线内核、`qcom-va-driver` 及定制版 `resources` 软件包，日常执行 `sudo apt update && sudo apt upgrade` 不会覆盖板级内核与硬件加速驱动。

### 5.8 运行 Gunyah 多核 Linux 虚拟机（`/dev/gunyah`）

板端可使用 [`../../rootfs/common/userspace-src/gunyah-vmm/`](../../rootfs/common/userspace-src/gunyah-vmm/) 提供的轻量级 VMM 在 `/dev/gunyah` 上启动多核 Secondary Linux 虚拟机（编译与打包参数见 [`../modules/rootfs.md`](../modules/rootfs.md)）：

```bash
gunyah-vmm \
  --kernel /boot/vmlinuz-7.3.1-kalama \
  --initrd /opt/fv04-mainline/gunyah-vm/initrd.img \
  --dtb /opt/fv04-mainline/gunyah-vm/guest_vm.dtb \
  --mdt /opt/fv04-mainline/gunyah-vm/svm_oemvm.mdt \
  --cpus 2 \
  --mem-mib 64
```

### 5.9 按需一键部署零 Snap 原生 ARM64 Steam 与 FEX-Emu

FV04 / 犀牛派 X1 主线内核已默认启用 `4K` 页大小、`48-bit` 虚拟地址空间、`CONFIG_NTSYNC=y`（`/dev/ntsync`）与 Adreno 740 `Turnip` Vulkan 1.4 驱动。系统默认不预装 Steam 以保持分发镜像精简；需要部署时无需启用 `snapd`，可直接调用 [`../../tools/rootfs/install_native_steam.py`](../../tools/rootfs/install_native_steam.py) 一键安装 Valve 官方 `steam_client_publicbeta_linuxarm64` 原生客户端、`FEX-Emu`（`fex-emu-armv8.2` + `binfmt32/64` + `wine`）与映射到 `/usr/share/guestos/fex-mesa` 的多架构 Guest RootFS（运行大型 x86/Proton 游戏前需先配置 `>= 8 GiB` NVMe / 傲腾 Swap，根分区需预留至少 `5.5 GiB` 可用空间）：

```bash
# 方式一：在开发板终端直接运行（国内 Valve CDN 直连 + 官方 FEX PPA）
sudo python3 tools/rootfs/install_native_steam.py --install
python3 tools/rootfs/install_native_steam.py --check
sudo python3 tools/rootfs/install_native_steam.py --uninstall   # 一键干净卸载并恢复原状
```

```powershell
# 方式二：在宿主机通过单根 USB ADB（或 --host ubuntu@<IP>）远程安装；附加 --proxy 时由宿主机代理高速预拉取海外 FEX 包与 RootFS 并校验推送上板
.\.venv\Scripts\python.exe tools\rootfs\install_native_steam.py --board fv04 --adb --proxy 7890 --install
.\.venv\Scripts\python.exe tools\rootfs\install_native_steam.py --board fv04 --adb --check
```

安装完成后可直接在 GNOME 应用列表点击 **Steam**（或桌面终端运行 `~/.local/bin/steam`）启动客户端，在 Steam `Settings -> Compatibility` 中勾选 `Enable Steam Play for all other titles` 即可结合 Proton 与 FEX 运行游戏；如需在 GNOME Wayland 下启用平板/远程 Steam Link 串流（[`../../tools/rootfs/steam_link_wayland.py`](../../tools/rootfs/steam_link_wayland.py)）或无实体显示器虚拟屏服务（[`../../tools/rootfs/steam_headless_display.py`](../../tools/rootfs/steam_headless_display.py)），详见 [`../modules/rootfs.md`](../modules/rootfs.md)。

#### FEX `x86_64` Turnip 补丁驱动构建与 CS2 渲染修复

在 Adreno 740 上通过 FEX 运行 `x86_64` Mesa Turnip 时，部分上游 Mesa 版本会将非零 `baseMipLevel` 图像视图的默认最小 LOD（`min_lod`）打包为错误的无符号值，导致着色器采样对应 mip 层级时返回全零（表现为 CS2 地图背光墙面与地面大面积黑块）。仓库提供的 [最小 LOD 补丁](../../rootfs/common/userspace-src/mesa-turnip-view-min-lod.patch) 针对 Mesa `26.3.2` 修正了该问题。

可在开发板本机 Docker 环境或 ARM64 Linux / WSL2 主机（`x86_64` Linux / WSL2 主机需先启用 Docker `binfmt` / QEMU `linux/arm64` 支持）中从仓库根目录构建补丁版 `x86_64` Turnip 驱动（容器基于 Ubuntu 24.04 `amd64` 交叉工具链与依赖库对齐 FEX Guest RootFS，并自动校验源码包 SHA-256 与输出驱动清单）：

```bash
out=scratch/fv04/images/fex-turnip-26.3.2
mkdir -p "$out"
curl --fail --location --connect-timeout 10 --max-time 180 \
  https://archive.mesa3d.org/mesa-26.3.2.tar.xz -o "$out/mesa-26.3.2.tar.xz"
timeout 900s docker build --platform linux/arm64 -t devkit-fex-turnip:noble \
  - < tools/rootfs/fex-turnip.Dockerfile
timeout 1200s docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD:/src:ro" -v "$PWD/$out:/out" devkit-fex-turnip:noble \
  bash /src/tools/rootfs/build_fex_turnip.sh /out/mesa-26.3.2.tar.xz /out \
  /src/tools/rootfs/fex-turnip-x86_64.cross
```

将构建产出的 `libvulkan_freedreno.so` 与 `SHA256SUMS.txt` 放入板端同一目录，退出正在运行的 Steam 游戏后，以桌面用户身份执行 [`../../tools/rootfs/manage_fex_turnip.py`](../../tools/rootfs/manage_fex_turnip.py) 安装（脚本仅替换 FEX Guest RootFS 内的 `x86_64` Turnip 库并在首次安装时自动备份原驱动；若此前手动替换过该文件，首次接管时可通过 `--original` 指定原驱动备份路径）：

```bash
python3 tools/rootfs/manage_fex_turnip.py --install /var/tmp/fex-turnip-26.3.2
python3 tools/rootfs/manage_fex_turnip.py --check
# 退出游戏后可随时回退至原始驱动
python3 tools/rootfs/manage_fex_turnip.py --rollback
```

> **提示**：
> - 使用 `install_native_steam.py --force` 重建 FEX Guest RootFS 后，需重新执行一次 `manage_fex_turnip.py --install` 应用补丁驱动；
> - 在 GNOME Wayland 会话下运行 CS2 时，若地图光照已恢复正常但第一人称持枪模型或手臂仍显示为黑色，可在 Steam 的 CS2「属性 -> 启动选项」中填入 `SDL_VIDEO_DRIVER=wayland %command%` 启用原生 Wayland 渲染。

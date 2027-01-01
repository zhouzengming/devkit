# 宿主机打包审计与板端调试工具目录 (`tools/`)

本目录存放跨模块、跨板复用的**只读分区备份与静态校验工具（`audit/`）、引导器构建与启动镜像封装器（`bootimg/`）、板载固件提取与拓扑生成工具（`firmware/`）、根文件系统装机与脱敏工具（`rootfs/`）、定型产物归档工具（`release/`）以及串口守护控制与实机压力验收脚本（`target/`）**，统一通过 `--board {fv01,fv04}`（其中 `fv04` 原生对应 FV04 与犀牛派 X1 `RhinoPi-X1`）读取 [`../boards/`](../boards/) 下的 YAML 配置解耦板型差异。

---

## 1. 目录内容

```text
tools/
├── setup_env.py                     # 一键初始化宿主机 .venv、NTFS 大小写敏感子仓检出及板端持久化隔离编译沙箱 (--prepare-board)
├── audit/
│   ├── backup_board.py              # 通过 USB ADB 或 SSH 流式只读备份全量底层引导分区与主备 GPT（含二次读取 SHA-256 校验）
│   ├── aidlux_license.py            # 原厂 AidLux 激活授权凭证只读检查、按序列号独立归档备份与刷回原厂后一键恢复工具
│   ├── prepare_firehose_recovery.py # 从原厂 ROM 包提取 Firehose programmer 并核对 rawprogram XML 与 GPT 扇区几何
│   └── validate_board_port.py       # 双板通用离线校验设备树保留内存、外设绑定、固件完备性及原厂 DTBO 隔离效果
├── bootimg/
│   ├── build_uboot.sh               # 双板统一开源 U-Boot 2026.10 构建与镜像封装脚本 (--board {fv01,fv04})
│   ├── pack_legacy_boot.py          # 封装 Android Legacy Boot v0 镜像（支持 FV01 主线 --dtb 与二级引导 --preserve-base-dtbs）
│   ├── pack_android_boot_v2.py      # 封装 Android Boot v2 镜像（支持 FV04 原厂 ABL 符号隔离模式与开源 U-Boot 模式）
│   ├── pack_mbn_v7.py               # 封装高通 MBNv7 (Hash Table Segment v7) 64 位 ELF 镜像
│   └── audit_boot_payloads.py       # 静态解析任意 boot.img (v0..v4)、vendor_boot.img 与内嵌 FDT 结构
├── firmware/
│   ├── stage_board_firmware.py      # 双板统一全量私有固件提取与合成工具 (--board {fv01,fv04}，支持 --adb / --host / --from-backup)
│   └── build_audioreach_tplg.py     # Qualcomm AudioReach 音频拓扑构建工具（扩展合成 SECONDARY_MI2S_RX HDMI 音频后端）
├── rootfs/
│   ├── provision_ubuntu2604_chroot.sh # 双板统一 Ubuntu 26.04 LTS GNOME Wayland chroot 自动化装机脚本 (--board {fv01,fv04})
│   ├── oem_prepare_rootfs.py        # 离线根分区 OEM 分发前置脱敏清理工具 (--root <dir> --board {auto,fv01,fv04})
│   ├── install_mainline_support.sh  # 原厂系统与主线内核双共存兼容支持包安装器 (--board fv04 --check/--install/--uninstall)
│   ├── install_full_adb.py          # 零系统污染完整版 mDNS ADB 客户端 (android-tools 37.0.1) 沙盒按需编译安装、自检与卸载工具 (--install/--check/--uninstall)
│   ├── install_native_steam.py      # 零 Snap 原生 ARM64 Steam + FEX-Emu + fex-mesa 一键按需安装、自检与卸载工具 (--install/--check/--uninstall)
│   ├── build_fex_turnip.sh          # 构建 FEX Guest RootFS x86_64 Turnip 补丁驱动（配套 fex-turnip.Dockerfile / fex-turnip-x86_64.cross）
│   ├── manage_fex_turnip.py         # 板端 FEX Guest RootFS x86_64 Turnip 驱动安装、校验与回滚工具 (--install/--check/--rollback)
│   ├── steam_headless_display.py    # GNOME Wayland 无实体屏按需 1080p60 虚拟显示器用户服务安装与卸载工具
│   ├── steam_link_wayland.py        # FV04 Steam Link Wayland PipeWire SHM 采集与串流桌面入口安装工具
│   └── build_loop_trial_initramfs.sh # 双板通用零刷写 Loop 镜像试跑 initramfs 生成脚本 (--board {fv01,fv04})
├── release/
│   ├── build_9008_bundle.py         # 双板通用一键全链路构建与 6-LUN 9008 刷机包生成脚本 (--board {fv01,fv04})
│   ├── stage_board_release.py       # 双板通用定型产物归档工具（强制 release/<board>/{kernel,bootloader,packages} 固定结构并生成 SHA256SUMS.txt）
│   ├── assemble_9008_package.py     # 双板通用 9008 刷机包组装与离线安全/GPT 补丁仿真校验工具 (--board {fv01,fv04})
│   └── flash_9008.py                # 双板通用 9008 (Sahara + Firehose) 命令行烧录与 UFS Provision 工具 (--board {fv01,fv04})
└── target/
    ├── serial_capture.py            # 独占串口日志流捕获守护进程（写入 scratch/<board>/logs/，可选开启原子发送队列）
    ├── serial_control.py            # 通过原子队列向已捕获串口安全注入登录、Shell 命令、SysRq 或重启至 Fastboot
    ├── serial_upload.py             # 无网络/USB 时通过串口 Base64 分块上传小文件并自动校验远端 SHA-256
    ├── verify_debug_stress.py       # 双板通用 (--board {fv01,fv04}) 全外设功能自检与 Docker 并发压力烤机脚本
    └── hw-checks/                   # GPU (GLES / Vulkan / OpenCL) 与 Hexagon HTP 最小算子检测源码及 ADB 执行包装器
```

---

## 2. 快速使用方法

首次克隆后运行 `python tools/setup_env.py` 一键初始化宿主机 `.venv` 与 `kernel/linux`、`uefi/u-boot/src` 子仓（宿主机访问海外资源需走代理时可加 `--proxy 7890` 或 `--proxy <IP:端口>`，板端保持境内直连或离线不变；子仓拉取与 Release 大体积归档下载均支持中断后原地续传）。当开发板在线时，附加 `--prepare-board` 可在 `/var/tmp/devkit-buildroot` 建立与主系统隔离且持久保留的 Ubuntu 26.04 编译环境（遇到 Qualcomm Linux 等 `/var/tmp` 为 `tmpfs` 或根分区小于 `16 GiB` 的系统时自动切换至 `/overlay/devkit-buildroot`）。

`build_9008_bundle.py` 默认启用断点续跑与指纹校验（`--resume`，强制全量重编可传 `--no-resume`），并在板端 `*-cache/` 目录持久化缓存 APT `.deb` 归档与上游源码以避免失败重试时的重复网络拉取。随后按需调用（任何工具均可加 `--help` 查看完整参数）：

```powershell
# 0. 一键检查、初始化或脱敏导出开发板持久化隔离编译沙箱（支持从 release/shared/ 或 GitHub Releases 直接加载预构建沙箱包；可选 --proxy <端口或地址:端口>）
python tools/setup_env.py --check-only --prepare-board
python tools/setup_env.py --prepare-board
.\.venv\Scripts\python.exe tools\setup_env.py --skip-venv --skip-kernel-repo --skip-uboot-repo --export-buildroot

# 1. 只读备份开发板全量底层分区、备份/恢复原厂 AidLux 永久激活凭证及提取板载固件
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --adb
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --backup
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --restore
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb

# 2. 离线校验编译生成的设备树、固件暂存区与原厂 DTBO 叠加安全性
.\.venv\Scripts\python.exe tools\audit\validate_board_port.py --board fv01 --dtb scratch/fv01/images/qcs6490-fv01.dtb --run-fdtoverlay
.\.venv\Scripts\python.exe tools\audit\validate_board_port.py --board fv04 --dtb scratch/fv04/images/qcs8550-fv04.dtb --run-fdtoverlay

# 3. 构建开源 U-Boot 或封装启动镜像以供 `fastboot boot` 零刷写内存引导测试
wsl -e bash tools/bootimg/build_uboot.sh --board fv04
.\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py --board fv01 --kernel <Image> --dtb <qcs6490-fv01.dtb> --output scratch/fv01/images/boot.img
.\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py --board fv04 --kernel <Image> --dtb <qcs8550-fv04.dtb> --no-abl-quarantine --gzip-kernel --output scratch/fv04/images/boot.img

# 4. 在 ARM64 环境自动化构建 Ubuntu 26.04 LTS 根分区并在分发前执行脱敏清理
# (Linux/ARM64): sudo TARGET_ROOT=/mnt/fv04-ubuntu2604 ROOT_UUID=<uuid> bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv04
# (Linux/ARM64): python3 tools/rootfs/oem_prepare_rootfs.py --root /mnt/fv04-ubuntu2604 --board fv04

# 5. 验证通过后归档定型产物至 release/<board>/，或一键全链路构建并组装 9008 刷机包
.\.venv\Scripts\python.exe tools\release\stage_board_release.py --board fv04 --from-build
.\.venv\Scripts\python.exe tools\release\build_9008_bundle.py --board fv04 --dry-run
.\.venv\Scripts\python.exe tools\release\build_9008_bundle.py --board fv04

# 6. 后台捕获串口日志并通过队列执行受控命令
.\.venv\Scripts\python.exe tools\target\serial_capture.py scratch/fv04/logs/uart.binlog 0 --board fv04 --port COM6 --allow-tx
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv04/logs/uart.binlog --board fv04 command "uname -a" --login
```

在运行主线系统的开发板上执行全板验收压测（支持在宿主机侧通过 USB ADB 直接远程触发，或在板端本机运行）：

```powershell
# Windows 宿主机通过 USB ADB 直接触发压测（Linux/macOS 宿主机附加 --adb）
.\.venv\Scripts\python.exe tools\target\verify_debug_stress.py --board fv04 --duration 60 --allow-production-kernel
```

```bash
# 或在开发板本机终端执行
sudo python3 tools/target/verify_debug_stress.py --board fv04 --duration 300 --allow-production-kernel

# 按需一键安装/自检/卸载零 Snap 原生 ARM64 Steam + FEX-Emu（板端直跑，或在宿主机传 --board fv04 --adb [--proxy 7890]）
sudo python3 tools/rootfs/install_native_steam.py --install
python3 tools/rootfs/install_native_steam.py --check

# 按需在板端隔离沙箱编译安装带内置 Rust mDNS 无线自动发现/重连的完整版 ADB 至 /usr/local（不修改系统包与板载 adbd）
sudo python3 tools/rootfs/install_full_adb.py --install
python3 tools/rootfs/install_full_adb.py --check
```

---

## 3. 详细说明

各工具的完整命令行参数示例与注意事项请参阅 [`../docs/modules/tools.md`](../docs/modules/tools.md)。

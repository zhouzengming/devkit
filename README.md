# FV01 & FV04 开源固件与主线 Linux 移植

本仓库提供 **FV01 (`QCS6490`)** 与 **FV04 (`QCS8550`)** 两款同源载板边缘计算开发板的完整系统构建与配置工具链，包含主线 Linux 内核构建指引、板载闭源固件提取脚本、开源引导加载器（U-Boot / TF-A，以及待实机开发验证的 Project Mu UEFI 草案）及 Ubuntu 26.04 LTS ARM64 根文件系统配置包。

---

## 1. 适用硬件概览

| 项目 | FV01 (`fv01`) | FV04 (`fv04`) |
| :--- | :--- | :--- |
| **整机 / 裸板型号** | `A6490BF1` / `A6490PF1` | `A8550BF1` / `A8550PF1` |
| **处理器 (SoC)** | Qualcomm `QCS6490` (`sc7280` / `kodiak`) | Qualcomm `QCS8550` (`sm8550` / `kalama`) |
| **CPU / 内存** | `4×A55 + 4×A78`（8 GiB LPDDR4X/5） | `3×A510 + 2×A715 + 2×A710 + 1×X3`（16 GiB LPDDR5X） |
| **GPU / VPU / NPU** | Adreno 643 / `qcom-venus` / Hexagon HTP `v68` | Adreno 740 / `qcom-iris` / Hexagon HTP `v73` |
| **无线连接** | `WCN6855`（Wi-Fi 6E + BT 5.2） | `WCN7850`（Wi-Fi 7 + BT 5.4） |
| **载板公共外设** | `PCIe1` 扩展 M.2 NVMe、Renesas USB 3.0 与 `TC956x + QCA8337` 千兆交换网口；`LT9611` HDMI-OUT、`LT6911C` HDMI-IN、全功能 Type-C、`WCD938x` 音频及 40-Pin 排针 | 同左 |
| **目标引导与系统** | 开源 `TF-A + OP-TEE + U-Boot 2026.10`（EL2 `/dev/kvm`）+ 主线 `Linux 7.3.1` + Ubuntu 26.04 LTS | 开源 `U-Boot 2026.10`（`uefi_a`）+ 主线 `Linux 7.3.1` + Ubuntu 26.04 LTS |

> 详细的双板硬件差异、I2C/UART/SPI 总线地址及 GPIO 引脚速查表请参阅 [docs/hardware-reference.md](docs/hardware-reference.md)。

---

## 2. 文档导航 (`docs/`)

全仓所有文档统一集中于 [`docs/`](docs/) 目录下，请按目标跳转对应指南：

| 类别 | 文档入口 | 适用内容 |
| :--- | :--- | :--- |
| **板级完整使用指南** | [FV01 使用指南](docs/fv01/usage-guide.md) | FV01 原厂备份、`fastboot boot` 临时引导、开源 EL2 U-Boot 切换、9008 刷机、DTBO 排针叠加层与日常维护 |
| | [FV04 使用指南](docs/fv04/usage-guide.md) | FV04 原厂备份、双内核无损试跑、开源 `uefi_a` U-Boot 与 Ubuntu 26.04 部署、9008 刷机、风扇/音频/硬解/Gunyah VM 使用 |
| | [FV01 Project Mu UEFI 指南（待实现）](docs/fv01/project-mu-uefi-guide.md) | **待实现（尚未实机验证）**：EDK2 二级 UEFI + ACPI 6.4 桌面引导离线草案与后续联调说明 |
| | [双板硬件与引脚速查手册](docs/hardware-reference.md) | FV04 vs FV01 全子系统对照、总线地址、GPIO 映射与原厂固件包结构说明 |
| **分模块构建手册** | [内核构建指南](docs/modules/kernel.md) | 检出 [`zhouzengming/linux`](https://github.com/zhouzengming/linux)（`qcom-fv/7.3.1`）与编译 `Image` / `.dtb` / `.deb` |
| | [固件提取指南](docs/modules/firmware.md) | 从开发板只读提取并合并闭源 `.mbn` 固件、射频校准 `board-2.bin` 与 AudioReach 音频拓扑 |
| | [引导器构建指南](docs/modules/bootloader.md) | 编译开源 U-Boot `2026.10`、封装 MBN v7 镜像（及待实机验证的 Project Mu UEFI 草案） |
| | [根文件系统指南](docs/modules/rootfs.md) | 安装板级支持包、从零构建 Ubuntu 26.04 LTS 镜像、编译 FastRPC / Chromium 硬解包 / Gunyah VMM |
| | [宿主机与板端工具](docs/modules/tools.md) | 分区备份、固件提取、U-Boot 构建与 `boot.img` 封装、根文件系统装机、定型归档、串口控制与并发烤机 |

---

## 3. 五步快速上手

由于闭源固件、子仓源码与编译产物不随本仓库直接分发（`kernel/linux/`、`firmware/staging/`、`release/` 均在 `.gitignore` 中），首次克隆后按以下顺序操作：

### 第 1 步：一键初始化工作区环境并检出子仓源码

首次克隆本仓库后，可直接运行 [`tools/setup_env.py`](tools/setup_env.py) 自动创建 `.venv`、安装依赖、配置 Windows NTFS 大小写敏感目录并检出主线 Linux 内核（`kernel/linux`）、开源 U-Boot（`uefi/u-boot/src`）及用户态公开源码；当开发板运行原厂 Ubuntu、原厂 Qualcomm Linux（`LE`）或主线 Ubuntu 并通过 USB ADB / SSH 在线时，附加 `--prepare-board` 可在板端建立与主系统完全隔离且持久复用的 Ubuntu 26.04 编译沙箱（默认位于 `/var/tmp/devkit-buildroot`，`LE` 等 `/var/tmp` 为 `tmpfs` 的系统自动切换至 `/overlay/devkit-buildroot`；优先自动加载本地 `release/shared/` 或 GitHub Releases 预构建沙箱压缩包，免去板端 `apt` 下载安装；注：原厂 Android 系统不支持直接在线构建起步，可直接通过 9008 刷入成品刷机包）：

```powershell
git clone https://github.com/zhouzengming/devkit.git
cd devkit

# 一键初始化宿主机 .venv 与内核/U-Boot 子仓（仅做只读体检可加 --check-only；板端在线可加 --prepare-board；宿主机走代理可加 --proxy 7890 或 --proxy 192.168.1.10:7890）
python tools/setup_env.py
```

若手动分步初始化，对应命令如下：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

New-Item -ItemType Directory -Force kernel\linux | Out-Null
fsutil.exe file setCaseSensitiveInfo "$PWD\kernel\linux" enable
git -c core.autocrlf=false -c core.symlinks=false clone -b qcom-fv/7.3.1 https://github.com/zhouzengming/linux.git kernel/linux
```

### 第 2 步：备份原厂分区并提取板载固件

开发板运行原厂系统并接入 USB ADB（或连通 SSH）时，先完成只读全量分区备份与固件提取（以 `fv04` 为例，`fv01` 详见 [FV01 使用指南](docs/fv01/usage-guide.md)；若后续直接运行 `build_9008_bundle.py`，脚本在检测到无备份时也会自动先执行备份）：

```powershell
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --adb
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb
```

### 第 3 步：编译主线内核并在内存中零刷写试跑

在开发板原生 `aarch64` 环境或 Linux / WSL2 交叉编译环境中编译内核（详见 [内核构建指南](docs/modules/kernel.md)）：

```bash
cd kernel/linux
# FV01 将 fv04.config 替换为 fv01.config；交叉编译追加 CROSS_COMPILE=aarch64-linux-gnu-
make ARCH=arm64 O=out/fv04 qcom_fv_defconfig fv04.config
make ARCH=arm64 O=out/fv04 -j$(nproc) Image dtbs modules
```

使用 [`tools/bootimg/`](docs/modules/tools.md) 打包 `boot.img` 后，通过 `fastboot boot` 在内存中临时启动验证（不写任何分区，断电重启即恢复原系统）：

```powershell
# FV01（Android Legacy Boot v0）
.\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py `
  --board fv01 `
  --kernel kernel/linux/out/fv01/arch/arm64/boot/Image `
  --dtb kernel/linux/out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01.dtb `
  --cmdline "earlycon=qcom_geni,0x994000 console=ttyMSM0,115200n8 root=PARTUUID=<rootfs-partuuid> rootwait rw" `
  --output scratch/fv01/images/boot-fv01-test.img
fastboot boot scratch/fv01/images/boot-fv01-test.img

# FV04（Android Boot v2，默认读取 boards/fv04.yaml 完整命令行并隔离原厂 ABL DTBO 符号；开源 U-Boot 模式追加 --no-abl-quarantine --gzip-kernel）
.\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
  --board fv04 `
  --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
  --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
  --output scratch/fv04/images/boot-fv04-test.img
fastboot boot scratch/fv04/images/boot-fv04-test.img
```

### 第 4 步：编译开源引导器（可选）

检出双板融合的 [`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)（`qcom-fv/2026.10`）至 `uefi/u-boot/src/`（详见 [uefi/u-boot/README.md](uefi/u-boot/README.md)），按 [引导器构建指南](docs/modules/bootloader.md) 运行 `bash tools/bootimg/build_uboot.sh --board {fv01,fv04}` 构建开源 U-Boot `2026.10` 镜像，先通过 `fastboot boot` 从内存验证 `/boot/extlinux/extlinux.conf` 启动流程，再按单板指南做持久化部署。

### 第 5 步：安装板级支持包或一键构建完整 9008 刷机包

按 [根文件系统指南](docs/modules/rootfs.md) 与 [宿主机与板端工具](docs/modules/tools.md) 调用对应工具：可在原厂系统上安装双内核兼容支持包（`sh tools/rootfs/install_mainline_support.sh --board fv04 --install`），分步运行 `bash tools/rootfs/provision_ubuntu2604_chroot.sh --board {fv01,fv04}` 构建 Ubuntu 26.04 LTS 根文件系统，或直接运行 [`tools/release/build_9008_bundle.py`](tools/release/build_9008_bundle.py) 调度在线开发板持久化隔离沙箱（`/var/tmp/devkit-buildroot` 或 `/overlay/devkit-buildroot`）完成「实机分区只读备份与固件提取 → 内核、U-Boot 与定制用户态 `.deb` 隔离编译 → Ubuntu 26.04 根分区构建脱敏 → 自动拉取 GitHub Releases 签名 9008 编程器并组装校验 6-LUN 刷机包」全流程（无需准备原厂 9008 ROM 包且全程无需连接调试串口；默认开启阶段断点续跑与持久化包/源码缓存，中断后原命令重跑即可续传）：

```powershell
# 宿主机需走代理拉取海外资源时可附加 --proxy <[协议://][地址:]端口>（如 --proxy 7890 或 --proxy 192.168.1.10:7890；板端保持境内直连/离线不变）
.\.venv\Scripts\python.exe tools\release\build_9008_bundle.py --board fv04 --install-google-chrome
```

---

## 4. 目录结构说明

```text
DevKit/             # 每个一级目录下均附有 README.md 说明当前目录内容与使用方法
├── docs/           # 全仓文档中心（双板完整指南、硬件引脚手册与各模块详细手册）
├── boards/         # 板级连接与打包参数配置 (fv01.yaml / fv04.yaml)
├── kernel/         # 主线 Linux 内核子仓检出位置 (zhouzengming/linux @ qcom-fv/7.3.1)
├── firmware/       # 双板对称固件 SHA-256 清单、ABL DTBO 符号隔离表与本地暂存固件树
├── uefi/           # 开源 U-Boot 子仓检出位置 (zhouzengming/u-boot @ qcom-fv/2026.10)、extlinux 模板与 TF-A/OP-TEE 补丁
├── rootfs/         # 跨板通用运行策略层、板端开源用户态源码补丁与单板配置包
├── tools/          # 宿主机全套双板通用工具（分区备份、固件提取、引导与镜像封装、根文件系统装机、定型发布、串口与压测）
├── release/        # 本地已验证定型镜像归档目录（二进制产物忽略不入仓）
├── resources/      # 本地只读原厂刷机包、资料与实机分区备份目录（备份内容忽略不入仓）
└── scratch/        # 本地临时日志、候选测试镜像与过程报告目录（临时内容忽略不入仓）
```

---

## 5. 开源许可与固件说明

- 本仓库内的原创脚本、设备树源码、系统配置与内核/引导器补丁遵循各自文件头声明的开源协议（如 `GPL-2.0-only`、`BSD-3-Clause` 或 `MIT`）。
- 本仓库**不包含也不分发任何高通或板卡厂商的闭源专有二进制固件**（如 `.mbn`、`.elf`、`.bin` 或完整刷机镜像）；运行所需的专有固件请按 [固件提取指南](docs/modules/firmware.md) 从合法持有的设备或官方固件包中自行提取。

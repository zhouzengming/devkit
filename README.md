# AidLux Qualcomm DevKit (`FV01` & `FV04`)

本仓库是面向 AidLux 同源底板边缘计算硬件家族——**FV01 (`QCS6490`)** 与 **FV04 (`QCS8550`)**——的一体化系统软件工程仓库，覆盖 **主线 Linux 内核（Multiplatform）、高通固件修补流水线、Project Mu UEFI 引导器与现代 Ubuntu ARM64 Rootfs** 的研发与发布。

---

## 1. 目标硬件规格对照

两款开发板采用高度同源的载板设计（千兆多网口交换、M.2 Key-M 扩展、HDMI IN/OUT、全功能 Type-C、树莓派兼容排针/CSI/DSI 等），核心差异在于 SoC 代际升级及部分外围接口演进：

| 维度 | FV01 (`fv01`) | FV04 (`fv04`) |
| :--- | :--- | :--- |
| **整机 / 裸板型号** | `A6490BF1` / `A6490PF1` | `A8550BF1` / `A8550PF1` |
| **处理器 (SoC)** | Qualcomm `QCS6490` (`sc7280` / `kodiak`) | Qualcomm `QCS8550` (`sm8550` / `kalama`) |
| **GPU / NPU** | Adreno 643 (`a660`) / Hexagon HTP `v68` (12 TOPS) | Adreno 740 (`a740`) / Hexagon HTP `v73` (48 TOPS) |
| **视频硬编解码** | 主线 `qcom-venus` (`vpu20_1v.mbn`) | 主线 `qcom-iris` (`vpu30_4v.mbn`) |
| **出厂系统基线** | Ubuntu 20.04.6 LTS (`Linux 5.4.259`) | Ubuntu 22.04.5 LTS (`Linux 5.15.148-qki-android13`) |
| **原厂启动链封装** | Android Legacy Boot `v0`（单 `boot.img` 尾随 DTB） | Android 13 GKI `v4`（`boot` + `vendor_boot` + `dtbo`） |
| **UEFI 平台基类** | `Mu-Silicium` `KodiakPkg` (`Fv01Pkg`) | `Mu-Silicium` `KailuaPkg` (`Fv04Pkg`) |

---

## 2. 子系统进展看板

| 工程模块 | FV01 (`QCS6490`) 当前状态 | FV04 (`QCS8550`) 当前状态 |
| :--- | :--- | :--- |
| **Kernel** (`kernel/`) | **Linux `7.3.1` (`v17`) 实机验证通过**：CPU/SMMU/UFS/SDXC/NVMe、TC956x+QCA8337 四口千兆 DSA、WCN6855 Wi-Fi/BT、Adreno 643 DRM/Turnip、ADSP/CDSP FastRPC HTP `v68`、Venus H.264 编解码、LT9611 HDMI-OUT 动态切换、Type-C USB 3.0 + `s2idle` 免重插恢复、温控风扇/呼吸灯/按键均已跑通；待收敛入统一主线树 `linux-aidlux`。 | 待启动：基于原厂 `5.15.148` 运行态与设备树开展外围硬件差异摸底，并在同一棵 `linux-aidlux` 主线树上建立 `qcs8550-aidlux-fv04.dts` 与 `fv04.config`。 |
| **Firmware** (`firmware/`) | 已完成原厂 ADSP / CDSP / Venus / GPU ZAP 固件提取与校验清单；待统一转为 `pil-squasher` 单文件 `.mbn` 布局。 | 三套原厂固件包（`LA` / `LE` / `Ubuntu`）已归档就位，待提取 `a740` / `adsp` / `cdsp` / `iris` / `board-2.bin` 固件。 |
| **UEFI** (`uefi/`) | **Phase 5 离线构建与审计完成**：支持 HDMI + UART 双端 3 秒热键菜单、一键写 PMIC SDAM 回 Fastboot、9 表 `ACPI 6.4`（零异常通过 `acpiexec`）及独立版 `GRUB2` ESP 引导套件（`minimal` / `full` / `full-acpi` 三镜像），待实机联调。 | 待启动：逆向 FV04 `xbl` / `uefi.elf`（`LE` 包）内存映射与 DXE 列表，基于 `KailuaPkg` 构建 `Fv04Pkg`。 |
| **Rootfs** (`rootfs/`) | 已完成主线 Mesa (`24.3.4`)、公开 `libcdsprpc` 及 USB/FastRPC 守护服务适配；规划升级至 Ubuntu 26.04 ARM64 + 原生 QAIRT。 | 已梳理板级调优项（开机绿灯亮度、PWM 风扇阈值、Optane Swap 与 MGLRU）；规划与 FV01 共用 Ubuntu ARM64 + QAIRT 主线构建流。 |

---

## 3. 仓库模块导航

```text
DevKit/
├── boards/         # 双板硬件规格描述 (fv01.yaml / fv04.yaml) 与核心移植技术文档
├── kernel/         # 主线 Linux 多平台内核树 (linux-aidlux) 与原厂只读参考树
├── firmware/       # 高通闭源固件提取、pil-squasher 压制、射频/拓扑修补流水线
├── uefi/           # Project Mu 平台包 (AidLuxCommonPkg / Fv01Pkg / Fv04Pkg) 与 GRUB2 配置
├── rootfs/         # Ubuntu ARM64 根文件系统构建、开源加速组件与板级服务配置包
├── tools/          # 宿主机通用工具（bootimg 封装、FDT/分区逆向审计、串口与硬件冒烟验证）
├── release/        # 各阶段实机验收通过的黄金镜像与 SHA256SUMS.txt
├── resources/      # 只读原厂刷机包、硬件手册、Firehose 与实机分区备份（gitignore 忽略）
├── diagnostics/    # 原厂硬件基线快照与各里程碑验收报告
└── scratch/        # 本地临时调试工作区（gitignore 忽略）
```

> 面向 AI 协作助手的目录存放路由、代码卫生与实机操作红线，请参见 [AGENTS.md](AGENTS.md)。

---

## 4. 快速开始与核心文档

### 4.1 宿主机工具环境

在 Windows PowerShell 下使用工作区内置虚拟环境运行 `tools/` 中的审计、打包与串口工具：

```powershell
# 查看环境或补装依赖
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 4.2 临时引导已发布黄金镜像（非破坏性）

所有已验收镜像位于 `release/<board>/`，可通过 Fastboot 在内存中安全临时启动（断电重启即恢复原厂系统）：

```powershell
# 临时引导 FV01 Linux 7.3.1 v17 黄金镜像
fastboot boot release/fv01/kernel-v17/boot-7.3.1-unified-v17.img
```

### 4.3 关键文档索引

- **FV01 硬件手册（离线归档）**：`resources/fv01/docs/A6490PF1/A6490PF1-user-manual-text.md`
- **FV01 内核移植进度与经验**：[FV01-kernel-porting-progress-20261108.md](boards/docs/fv01/FV01-kernel-porting-progress-20261108.md)、[FV01-kernel-porting-experience-20261108.md](boards/docs/fv01/FV01-kernel-porting-experience-20261108.md)
- **FV01 Project Mu UEFI 构建与上板指南**：[uefi-04-build-and-boot-test-guide.md](boards/docs/fv01/uefi-04-build-and-boot-test-guide.md)
- **串口自动化控制说明**：[SERIAL_CONTROL.md](tools/target/SERIAL_CONTROL.md)

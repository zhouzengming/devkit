# AidLux Qualcomm DevKit Workspace (FV01 & FV04)

本工作区统一承载 **FV01 (`A6490PF1` / `A6490BF1`, Qualcomm QCS6490)** 与 **FV04 (`A8550PF1` / `A8550BF1`, Qualcomm QCS8550)** 两块同源底板开发板的 **主线 Linux 内核移植、Project Mu UEFI 移植、私有固件修补与 Ubuntu ARM64 Rootfs 构建**。

## 1. 硬件矩阵概览

| 属性 | FV01 (`fv01`) | FV04 (`fv04`) |
| :--- | :--- | :--- |
| **整机 / 裸板代号** | `A6490BF1` / `A6490PF1` | `A8550BF1` / `A8550PF1` |
| **SoC / 主线平台** | Qualcomm `QCS6490` (`sc7280` / `kodiak`) | Qualcomm `QCS8550` (`sm8550` / `kalama`) |
| **GPU / NPU** | Adreno 643 (`a660`) / Hexagon HTP `v68` | Adreno 740 (`a740`) / Hexagon HTP `v73` |
| **视频硬编解码** | 主线 `qcom-venus` (`vpu20_1v.mbn`) | 主线 `qcom-iris` (`vpu30_4v.mbn`) |
| **出厂基线系统** | Ubuntu 20.04.6 LTS (`5.4.259`) | Ubuntu 22.04.5 LTS (`5.15.148-qki-consolidate-android13`) |
| **Boot 镜像格式** | Legacy Android Boot `v0` (`cmdline <= 511B`, `Image <= 45.5MiB`) | Android 13 GKI `boot` (`v4`) + `vendor_boot` + `dtbo` |
| **UEFI 平台基类** | `KodiakPkg/KodiakPkg.dsc.inc` (`Fv01Pkg`) | `KailuaPkg/KailuaPkg.dsc.inc` (`Fv04Pkg`) |

## 2. 顶层目录架构（10 大功能域）

- `boards/`：双板硬件参数定义（`fv01.yaml` / `fv04.yaml`）与总体移植里程碑文档。
- `kernel/`：标准主线多平台 Linux Git 仓库（`linux-aidlux`，单树双板，不含闭源固件）及只读参考树 `vendor-ref/`。
- `firmware/`：高通私有固件与闭源 Blob 提取、`pil-squasher` 压制、`board-2.bin` 射频修补、AudioReach 拓扑与 UEFI DXE 二进制准备流水线（输出至 `staging/{fv01,fv04}/`）。
- `uefi/`：Project Mu (`Mu-Silicium`) 平台源码 `Platforms/AidLux/{AidLuxCommonPkg,Fv01Pkg,Fv04Pkg}` 与独立版 ARM64 `GRUB2` ESP 引导套件。
- `rootfs/`：Ubuntu (24.04/26.04) ARM64 根文件系统构建流水线、公开用户态组件源码（`fastrpc-public` 等）与板级运行策略包（遵循主线“机制在内核，策略在用户态”）。
- `tools/`：宿主机通用工具链（`bootimg/` 双格式打包器、`audit/` FDT/分区逆向审计、`target/` 串口与 `fastboot boot` 自动化验证）。
- `release/`：经实机验证通过的各阶段黄金交付物（镜像 + `SHA256SUMS.txt`）。
- `resources/`：只读原厂 9008 刷机包、离线手册、Firehose programmer 与实机原始分区备份（按板严格物理隔离）。
- `diagnostics/`：轻量级原厂硬件摸底基线数据与里程碑验收报告（纯文本/JSON，严禁存放二进制镜像）。
- `scratch/`：日常高频调试临时沙盒（一次性探测脚本、后台串口原始流日志、二分试错临时 `.img`），阶段收尾可随时一键清空。

## 3. Python 环境使用

所有宿主机 Python 工具统一使用工作区虚拟环境 `.venv`（请勿污染系统 Python）：

```powershell
.\.venv\Scripts\python.exe --version
```

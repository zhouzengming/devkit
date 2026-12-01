# 全仓文档中心 (`docs/`)

本目录集中维护 DevKit 仓库的**硬件速查手册、单板完整使用指南与各工程模块构建手册**。

---

## 1. 目录结构与阅读导航

### 硬件参考手册
- [`hardware-reference.md`](hardware-reference.md)：FV01 (`QCS6490`) 与 FV04 (`QCS8550`) 硬件规格对照表、存储分区布局、I2C/UART/SPI 总线地址、40-Pin 排针及关键外设 GPIO 速查表。

### 板级端到端使用指南（按目标开发板查阅）
- [`fv01/usage-guide.md`](fv01/usage-guide.md)：FV01 原厂分区备份、`fastboot boot` 内存引导、开源 `TF-A + OP-TEE + U-Boot 2026.10`（原生 EL2 `/dev/kvm`）部署、`fv01-dtoverlay` 40-Pin 扩展配置与日常调试说明。
- [`fv01/project-mu-uefi-guide.md`](fv01/project-mu-uefi-guide.md)：**（待实现 / 尚未在 FV01 实机开发验证）** 基于 `Mu-Silicium` 的二级 EDK2 UEFI + ACPI 6.4 桌面引导离线设计草案与后续上板联调计划。
- [`fv04/usage-guide.md`](fv04/usage-guide.md)：FV04 原厂分区备份、原厂 `5.15` 与主线双内核无损试跑、开源 `U-Boot 2026.10`（`uefi_a`）与 Ubuntu 26.04 LTS 部署、音频/风扇/浏览器 VPU 硬解与 Gunyah 虚拟机使用说明。

### 工程模块构建与工具指南（按子系统查阅）
- [`modules/kernel.md`](modules/kernel.md)：检出 [`zhouzengming/linux`](https://github.com/zhouzengming/linux)（`qcom-fv/7.3.1`）及编译双板主线内核、设备树与 `.deb` 包。
- [`modules/firmware.md`](modules/firmware.md)：只读提取板载闭源固件、合并拆分式 PIL `.mbn`、合成 WCN7850 `board-2.bin` 与 FV04 HDMI AudioReach 音频拓扑。
- [`modules/bootloader.md`](modules/bootloader.md)：构建开源 U-Boot `2026.10`、EL2 Stub 及高通 MBNv7 验签边界说明。
- [`modules/rootfs.md`](modules/rootfs.md)：安装双板共用策略层（`overlay-base/`）与板级支持包、从零构建 Ubuntu 26.04 LTS ARM64 根文件系统、编译公开 FastRPC / Chromium 硬解包 / Gunyah VMM。
- [`modules/tools.md`](modules/tools.md)：宿主机分区备份、`boot.img`（`v0` / `v2`）与 `mbn` 打包、串口守护与命令注入、全外设压力验收工具用法。

---

## 2. 使用与维护约定

- **面向首次上手用户**：建议先阅读仓库根目录 [`../README.md`](../README.md) 了解整体五步流程，再进入上方对应的 [`fv01/usage-guide.md`](fv01/usage-guide.md) 或 [`fv04/usage-guide.md`](fv04/usage-guide.md) 按步骤操作。
- **文档维护原则**：本目录仅存放平实可复现的「使用指南」与「参考手册」；排障过程中的阶段测试记录、实验流水账与临时日志一律放入本地忽略目录 `scratch/reports/`，不提交进版本库。

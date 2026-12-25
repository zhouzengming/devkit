# 原厂刷机包、离线资料与分区备份目录 (`resources/`)

本目录存放官方原厂刷机包、硬件手册、原厂运行态基线快照以及开发板原始分区与 GPT 备份（除本 `README.md` 外，目录内文件均由 `.gitignore` 忽略，仅供工具脚本以只读方式读取）。

---

## 1. 目录结构

```text
resources/
├── shared/                    # 跨板共用芯片手册、公共离线归档与可选 QAIRT SDK 投放目录
│   └── qairt/                 # （可选）放入高通 QAIRT <版本号>/ 目录或 .zip/.tar* 包，build_9008_bundle.py 自动打入系统
├── fv01/
│   ├── baseline-dumps/        # 原厂系统运行态设备树 (factory-live-fdt.dts) 与固件基线快照
│   ├── docs/                  # FV01 硬件手册、原理图与引脚表
│   ├── roms/                  # 原厂 Ubuntu / Android / Linux 刷机压缩包
│   └── recovery/              # backup_board.py 分区备份、aidlux_license.py 授权归档与提取的 programmer
└── fv04/                      # FV04 与犀牛派 X1 (RhinoPi-X1) 共用归档区
    ├── baseline-dumps/        # 原厂系统运行态设备树 (factory-live-fdt.dts) 与固件基线快照
    ├── docs/                  # FV04 / 犀牛派 X1 硬件手册与参考文档
    ├── roms/                  # 原厂 Ubuntu / Android / Linux 刷机压缩包
    └── recovery/              # backup_board.py 分区备份、aidlux_license.py 授权归档与提取的 programmer
```

---

## 2. 生成备份与提取恢复加载器

```powershell
# 1. 通过 USB ADB（或 --host SSH）流式只读备份全量底层分区与全盘主备 GPT（自动执行二次读取 SHA-256 校验）
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --adb

# （可选）若运行原厂 AidLux 系统，单独归档单板激活凭证；刷回官方原厂 AidLux 系统后传 --restore 恢复永久激活状态
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --backup
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --restore

# 2. 从 resources/<board>/roms/ 下的原厂刷机包提取 Firehose 9008 programmer 并核对 GPT 扇区几何一致性
.\.venv\Scripts\python.exe tools\audit\prepare_firehose_recovery.py `
  --board fv04 `
  --backup-dir resources/fv04/recovery/device-backup
```

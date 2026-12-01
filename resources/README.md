# 原厂刷机包、离线资料与分区救砖备份目录 (`resources/`)

本目录作为宿主机本地的**只读原始资产保护区**，存放官方原厂刷机包、硬件原理图/数据手册、Firehose programmer 以及开发板首次改造前提取的原始分区与 GPT 备份（除本 `README.md` 外，目录内所有大体积文件与备份均由 `.gitignore` 忽略，不进入 Git 仓库）。

---

## 1. 目录结构

```text
resources/
├── shared/                    # 跨板共用芯片手册或公共参考包
├── fv01/
│   ├── docs/                  # FV01 硬件手册、原理图与引脚表
│   ├── roms/                  # 原厂 Ubuntu / Android / Linux 刷机压缩包
│   └── recovery/
│       ├── device-backup/     # backup_board.py 生成的实机原始引导分区与主备 GPT 备份
│       └── programmers/       # prepare_firehose_recovery.py 提取的 9008 Firehose programmer
└── fv04/
    ├── docs/                  # FV04 硬件手册与参考文档
    ├── roms/                  # 原厂 Ubuntu / Android 刷机压缩包
    └── recovery/
        ├── device-backup/     # backup_board.py 生成的实机原始引导分区与主备 GPT 备份
        └── programmers/       # 9008 Firehose programmer
```

---

## 2. 使用方法与只读红线

1. **首次持久化改造前生成救砖备份**：
   ```powershell
   # 通过 SSH 流式只读备份引导分区与全盘主备 GPT（自动做二次读取 SHA-256 校验）
   .\.venv\Scripts\python.exe tools\audit\backup_board.py `
     --board fv04 `
     --host <board-ip> `
     --user <ssh-user> `
     --out-dir resources/fv04/recovery/device-backup

   # 从 resources/<board>/roms/ 提取 Firehose programmer 并核对 GPT 几何一致性
   .\.venv\Scripts\python.exe tools\audit\prepare_firehose_recovery.py `
     --board fv04 `
     --backup-dir resources/fv04/recovery/device-backup
   ```
2. **只读保护原则**：切勿直接修改、重打包或覆盖 `roms/` 与 `recovery/device-backup/` 下的原始文件；所有加工提取操作应以只读方式读取本目录，并将输出写入 [`../firmware/staging/`](../firmware/) 或 [`../scratch/`](../scratch/)。

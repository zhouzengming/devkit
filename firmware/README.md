# 板载固件资产与校验清单目录 (`firmware/`)

本目录存放 FV01 (`QCS6490`) 与 FV04 / 犀牛派 X1 (`QCS8550`) 主线 Linux 运行所需的**对称 SHA-256 固件清单、原厂 ABL DTBO 符号隔离表以及本地提取出的 `/lib/firmware/` 标准目录树**。宿主机侧的固件提取与音频拓扑生成工具统一位于 [`../tools/firmware/`](../tools/firmware/)。

---

## 1. 目录结构

```text
firmware/
├── manifests/                         # (Git 追踪) 对称清单、原厂 DTBO 符号隔离表与纯文本 9008 分区模板
│   ├── fv01-firmware-staging.json     # FV01 暂存固件树 SHA-256 清单 (113 项)
│   ├── fv04-firmware-staging.json     # FV04 暂存固件树 SHA-256 清单 (97 项)
│   ├── fv01-abl-dtbo-symbol-map.json  # FV01 原厂 ABL 模式下游 DTBO 冲突符号隔离映射表
│   ├── fv04-abl-dtbo-symbol-map.json  # FV04 原厂 ABL 模式下游 DTBO 冲突符号隔离映射表
│   └── 9008/{fv01,fv04}/              # 双板 6-LUN GPT 布局 JSON、provision_ufs31.xml、rawprogram 与修复版 patch0..5.xml
└── staging/                           # (.gitignore 忽略) 1:1 对应目标根分区 /lib/firmware/ 的纯净目录树
    ├── fv01/                          # Adreno 643、Venus 2.0、ADSP/CDSP (.mbn/.mdt)、QUPv3、WCN6855 Wi-Fi/BT、Renesas USB3
    └── fv04/                          # Adreno 740、Iris 3.0、ADSP/CDSP/IPA (.mbn)、AudioReach tplg、QUPv3、WCN7850 Wi-Fi 7/BT、Renesas USB3
```

---

## 2. 如何生成固件目录树

在仓库根目录使用 [`../tools/firmware/stage_board_firmware.py`](../tools/firmware/stage_board_firmware.py) 提取生成 `firmware/staging/<board>/`：

### 方式一：从在线的原厂开发板流式只读提取（`--adb` / `--host`）

```powershell
# 通过单根 USB Type-C 数据线 (ADB) 直接免密提取（宿主机需走代理拉取上游 linux-firmware 时可加 --proxy 7890）
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --adb
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb

# 或通过 SSH 流式提取
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --host <fv01-ip> --user <ssh-user>
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --host <fv04-ip> --user <ssh-user>
```

### 方式二：从本地 `resources/<board>/recovery/` 备份分区离线重建（`--from-backup`）

```powershell
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --from-backup
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --from-backup
```

生成的 `firmware/staging/<board>/` 目录树可直接覆盖至目标系统 `/lib/firmware/`，或由 [`../tools/rootfs/`](../tools/rootfs/) 下的装机与安装脚本自动部署。

---

## 3. 详细说明

各子系统固件路径对照、PIL 分片合并及 Wi-Fi `board-2.bin` / AudioReach 拓扑生成说明请参阅 [`../docs/modules/firmware.md`](../docs/modules/firmware.md)。

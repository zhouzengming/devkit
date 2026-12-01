# 板载闭源固件提取与音频拓扑目录 (`firmware/`)

本目录存放 FV01 (`QCS6490`) 与 FV04 (`QCS8550`) 主线 Linux 运行所需的**统一全量私有固件提取脚本、AudioReach 音频拓扑合成器与对称 SHA-256 校验清单**，使主线内核仓库与顶层仓库无需存储任何高通专有二进制固件文件。

---

## 1. 对称目录结构

```text
firmware/
├── scripts/
│   ├── stage_board_firmware.py        # 双板统一全量固件提取脚本 (--board {fv01,fv04}，支持 --host 在线或 --from-backup 离线)
│   └── build_fv04_audioreach_tplg.py  # QCS8550 AudioReach 架构专属：扩展合成带 SECONDARY_MI2S_RX (HDMI) 的音频拓扑
├── manifests/
│   ├── fv01-firmware-staging.json     # FV01 标准化暂存固件树 SHA-256 清单 (112 项)
│   ├── fv04-firmware-staging.json     # FV04 标准化暂存固件树 SHA-256 清单 (96 项)
│   ├── fv01-abl-dtbo-symbol-map.json  # FV01 原厂 ABL 模式下游 DTBO 冲突符号隔离映射表
│   └── fv04-abl-dtbo-symbol-map.json  # FV04 原厂 ABL 模式下游 DTBO 冲突符号隔离映射表
└── staging/                           # (.gitignore 忽略) 1:1 对应目标根分区 /lib/firmware/ 的纯净覆盖层
    ├── fv01/                          # Adreno 643、Venus 2.0、ADSP/CDSP (.mbn/.mdt)、QUPv3、WCN6855 Wi-Fi/BT、Renesas USB3
    └── fv04/                          # Adreno 740、Iris 3.0、ADSP/CDSP/IPA (.mbn)、AudioReach tplg、QUPv3、WCN7850 Wi-Fi 7/BT、Renesas USB3
```

---

## 2. 快速使用方法

在仓库根目录激活 Python 虚拟环境后执行：

### 方式一：从在线的原厂开发板流式只读提取（`--host`）

```powershell
# 提取并合成 FV01 (QCS6490) 全套私有固件至 firmware/staging/fv01/
.\.venv\Scripts\python.exe firmware\scripts\stage_board_firmware.py --board fv01 --host <fv01-ip> --user <ssh-user>

# 提取并合成 FV04 (QCS8550) 全套私有固件（自动内置合成 HDMI AudioReach 拓扑）至 firmware/staging/fv04/
.\.venv\Scripts\python.exe firmware\scripts\stage_board_firmware.py --board fv04 --host <fv04-ip> --user <ssh-user>
```

### 方式二：从本地 `resources/<board>/recovery/` 救砖备份纯离线重建（`--from-backup`）

```powershell
.\.venv\Scripts\python.exe firmware\scripts\stage_board_firmware.py --board fv01 --from-backup
.\.venv\Scripts\python.exe firmware\scripts\stage_board_firmware.py --board fv04 --from-backup
```

生成的 `firmware/staging/<board>/` 目录树不含任何非固件杂项，可直接 `cp -af` 覆盖至目标系统 `/lib/firmware/`，或由 [`../rootfs/`](../rootfs/) 下的装机脚本自动识别部署。

---

## 3. 详细说明

各子系统固件映射关系、PIL 分片无损合并与 Wi-Fi `board-2.bin` / AudioReach 拓扑合成原理请参阅 [`../docs/modules/firmware.md`](../docs/modules/firmware.md)。

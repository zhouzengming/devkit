# 板载闭源固件提取与音频拓扑目录 (`firmware/`)

本目录存放 FV01 (`QCS6490`) 与 FV04 (`QCS8550`) 主线 Linux 运行所需的**闭源固件提取加工脚本与 SHA-256 校验清单**，使主线内核仓库与顶层仓库无需存储任何高通专有二进制固件文件。

---

## 1. 目录内容

```text
firmware/
├── scripts/
│   ├── stage_fv04_firmware.py         # 从原厂 FV04 只读提取并合并 .mbn、Wi-Fi 7 board-2.bin 与 DTBO 符号表
│   ├── build_fv04_audioreach_tplg.py  # 为 FV04 扩展生成带 SECONDARY_MI2S_RX (HDMI 音频) 的 AudioReach 拓扑
│   └── stage_fv01_gpu_firmware.py     # 从 FV01 只读提取并校验 Adreno 643 签名 GPU 固件 (a660_zap.elf 等)
├── manifests/
│   ├── fv01-gpu-firmware-staging.json # FV01 GPU 暂存固件 SHA-256 与 ELF32 段参考清单
│   ├── fv01-abl-dtbo-symbol-map.json  # FV01 原厂 ABL 模式下游 DTBO 冲突符号隔离映射表
│   ├── fv04-firmware-staging.json     # FV04 暂存固件 SHA-256 校验清单
│   └── fv04-abl-dtbo-symbol-map.json  # FV04 原厂 ABL 模式下游 DTBO 冲突符号隔离映射表
└── staging/                           # (.gitignore 忽略) 脚本生成的标准化 /lib/firmware/<board> 产物目录
```

---

## 2. 快速使用方法

在仓库根目录激活 Python 虚拟环境后执行：

### FV04 (`QCS8550`) 提取板载固件并生成 HDMI 音频拓扑

```powershell
# 1. 从在线的原厂 FV04 开发板只读提取并合并全套固件至 firmware/staging/fv04/
.\.venv\Scripts\python.exe firmware\scripts\stage_fv04_firmware.py --host <fv04-ip> --user <ssh-user>

# 2. 基于上游 SM8550-HDK-tplg.bin 合成带 HDMI 音频通路的 QCS8550-FV04-tplg.bin
.\.venv\Scripts\python.exe firmware\scripts\build_fv04_audioreach_tplg.py
```

### FV01 (`QCS6490`) 提取并校验板载 GPU 固件

```powershell
# 通过 SSH（或改用 --adb）提取 Adreno 643 固件至 firmware/staging/fv01/
.\.venv\Scripts\python.exe firmware\scripts\stage_fv01_gpu_firmware.py --host <fv01-ip> --user <ssh-user>
```

生成的 `firmware/staging/<board>/` 目录树可直接拷入目标根文件系统的 `/lib/firmware/`，或交由 [`../rootfs/`](../rootfs/) 下的装机脚本自动部署。

---

## 3. 详细说明

各固件子项的来源路径、PIL 合并细节与音频子图参数请参阅 [`../docs/modules/firmware.md`](../docs/modules/firmware.md)。

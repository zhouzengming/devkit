# 板级参数配置目录 (`boards/`)

本目录存放 DevKit 各目标开发板的标准化硬件参数、引导格式约束与连接默认配置文件，供 [`../tools/`](../tools/) 下的打包、备份与串口工具统一读取，避免在脚本中硬编码单板地址或序列号。

---

## 1. 目录内容

| 文件 | 适用开发板 | 说明 |
| :--- | :--- | :--- |
| [`fv01.yaml`](fv01.yaml) | AidLux / FAIOT **FV01** (`QCS6490` / `A6490PF1` / `A6490BF1`) | 定义 `kodiak` SoC 标识、Legacy Boot `v0` 装载地址与 XPU 窗口上限、默认 `cmdline`、内核/U-Boot 子仓配置及连接默认值 |
| [`fv04.yaml`](fv04.yaml) | AidLux / FAIOT **FV04 & 犀牛派 X1** (`QCS8550` / `RhinoPi-X1` / `A8550PF1` / `A8550BF1`) | 定义 `kalama` SoC 标识、Android Boot `v2` / GKI `v4` 参数、默认 `cmdline`、内核/U-Boot 子仓配置及连接默认值 |

> 两份 YAML 严格保持 **8 个顶级段落、58 个字段名与键顺序 100% 一致**（仅字段取值随硬件平台变化），方便工具统一解析与新增板型扩展。

---

## 2. 字段段落结构

1. **`board_id` / `vendor` / `models`**：板型代号、厂商及裸板/整机型号；
2. **`soc`**：芯片型号、`soc_id`、`msm_id`、CPU/GPU/NPU/VPU/Wi-Fi 硬件拓扑与主线设备树基线（`kodiak.dtsi` / `sm8550.dtsi`）；
3. **`boot`**：当前引导器与系统版本（`active_bootloader` / `active_os`）、启动镜像格式（`android_legacy_v0` / `android_boot_v2`）、页大小、装载基址、`cmdline` 长度上限、调试串口物理地址与默认根分区；
4. **`kernel`**：主线内核仓库地址、分支（`qcom-fv/7.3.1`）、`defconfig` 与板级配置片段；
5. **`bootloader`**：U-Boot 仓库地址、分支（`qcom-fv/2026.10`）、`defconfig`、板级配置片段、`extlinux` 菜单模板、Project Mu 离线包名（FV01 待实现）与帧缓冲参数；
6. **`connection_defaults`**：ADB / Fastboot / EDL USB VID:PID、可选设备序列号、默认串口号与波特率（`115200`）。

---

## 3. 使用方法

1. **配合宿主机工具自动解耦板型**：在运行打包、备份或串口工具时传入 `--board fv01` 或 `--board fv04`，工具即自动加载对应配置：
   ```powershell
   # 读取 boards/fv01.yaml 封装 FV01 Legacy v0 启动镜像
   .\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py --board fv01 --kernel <Image> --dtb <dtb> --output scratch/fv01/images/boot.img

   # 读取 boards/fv04.yaml 封装 FV04 Android Boot v2 启动镜像
   .\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py --board fv04 --kernel <Image> --dtb <dtb> --output scratch/fv04/images/boot.img

   # 读取板级连接配置执行只读分区与 GPT 备份
   .\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --host <board-ip> --user <ssh-user>
   ```
2. **多机并存时的本地连接预设**：`connection_defaults` 中的 `adb_serial`、`fastboot_serial` 与 `uart_port` 默认留空字符串 `""`；宿主机同时连接多台设备时可在本地填入对应序列号或串口名。

完整硬件引脚与双板参数对照请参阅 [`../docs/hardware-reference.md`](../docs/hardware-reference.md)。

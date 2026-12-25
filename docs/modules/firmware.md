# 板载闭源固件提取与音频拓扑生成指南 (`firmware/`)

仓库 [`../../firmware/`](../../firmware/) 目录存放 FV01 (`QCS6490`) 与 FV04 / 犀牛派 X1 (`QCS8550`) **对称统一的暂存固件清单、原厂 DTBO 符号隔离表及生成的 `/lib/firmware/` 标准目录树**；配套的宿主机固件提取与音频拓扑构建工具位于 [`../../tools/firmware/`](../../tools/firmware/)，使 `kernel/linux` 主线源码仓完全不包含任何专有二进制文件。

> **合规说明**：本仓库 Git 源码树内不存储高通或板卡厂商的运行态闭源固件二进制，亦不分发完整商业刷机 ROM 镜像；`firmware/staging/` 已在 `.gitignore` 中忽略，由使用者从合法持有的原厂开发板或本地备份分区中运行脚本确定性提取生成。

---

## 1. 目录与工具结构

- `firmware/manifests/`：
  - `fv01-firmware-staging.json` / `fv04-firmware-staging.json`：对称结构的全量暂存固件 SHA-256 清单；
  - `fv01-abl-dtbo-symbol-map.json` / `fv04-abl-dtbo-symbol-map.json`：原厂 ABL 引导模式下的下游 DTBO 冲突符号隔离映射表（其中 `fv04` 已覆盖公版 Ubuntu `2025112013`、预装 `2026052015`、Android `T04_LA` 与 LE `0730` 四套原厂固件包的全部 `1,970` 个符号并集，并内置 `disable_nodes_for_abl` 以兼容早期 `2025-07-25` 版 `devcfg.mbn` 下的内存临时引导）；
  - `9008/{fv01,fv04}/`：供 [`../../tools/release/assemble_9008_package.py`](../../tools/release/assemble_9008_package.py) 使用的纯文本 6-LUN GPT 规格（`gpt-layout.json`）、UFS 3.1 `provision_ufs31.xml`、校准分区留空保护的 `rawprogram` 模板及修复版 `patch0..5.xml`（不含任何闭源二进制文件）。
- `firmware/staging/{fv01,fv04}/`：（`.gitignore` 忽略）生成的纯净 `/lib/firmware/` 覆盖目录树。
- 配套宿主机工具（[`../../tools/firmware/`](../../tools/firmware/)）：
  - [`stage_board_firmware.py`](../../tools/firmware/stage_board_firmware.py)：双板统一全量固件提取与合成工具（`--board {fv01,fv04}`，支持 `--adb` 单根 USB 线免密提取、`--host` 在线 SSH 流式提取与 `--from-backup` 从 `resources/<board>/recovery/` 离线重建）；
  - [`build_audioreach_tplg.py`](../../tools/firmware/build_audioreach_tplg.py)：Qualcomm AudioReach 音频拓扑构建工具（由 `stage_board_firmware.py --board fv04` 自动调用，也可通过 `--board fv04` 独立运行）。

---

## 2. 一键提取生成标准化固件树

### 2.1 从运行原厂或主线系统的开发板在线提取（`--adb` / `--host`）

当开发板通过 USB ADB 或 SSH 在线时，脚本只读提取原厂固件并完成合成（不修改开发板持久化分区）：

```powershell
# 通过单根 USB Type-C 数据线 (ADB) 直接免密提取
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --adb
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb

# 或通过 SSH 流式提取：FV01 -> firmware/staging/fv01/；FV04 -> firmware/staging/fv04/
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --host <fv01-ip> --user <ssh-user>
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --host <fv04-ip> --user <ssh-user>
```

### 2.2 从本地备份分区纯离线重建（`--from-backup`）

若已按 [`tools.md`](tools.md) 执行过 `backup_board.py` 保存原始分区至 `resources/<board>/recovery/`，无需连接开发板即可纯离线解析 FAT16 `modem_a.bin`、`bluetooth_a.bin`、`qupfw_a.bin` 与基线归档生成完整固件树：

```powershell
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv01 --from-backup
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --from-backup
```

---

## 3. 双板标准化产物对照表（`firmware/staging/<board>/`）

| 硬件子系统 | FV01 (`firmware/staging/fv01/`) | FV04 (`firmware/staging/fv04/`) | 加工说明 |
| :--- | :--- | :--- | :--- |
| **GPU 微码与签名 Shader** | `qcom/{a660_sqe.fw,a660_gmu.bin}`<br>`qcom/fv01/a660_zap.elf` | `qcom/{a740_sqe.fw,gmu_gen70200.bin}`<br>`qcom/qcs8550/a740_zap.mbn` | 校验 ELF 段完整性并做 PIL 合并自检 |
| **视频编解码器 (VPU)** | `qcom/vpu-2.0/venus.mbn` | `qcom/qcs8550/vpu30_4v.mbn`<br>`qcom/vpu/vpu30_p4.mbn` | 匹配主线 `qcom-venus` 与 `qcom-iris` 固件路径 |
| **ADSP / CDSP / IPA 与 PD 配置** | `qcom/qcs6490/{adsp,cdsp}.mbn`<br>`adsp.mdt` / `cdsp.mdt`（单文件兼容）<br>`qcom/qcs6490/{adspr,adsps,adspua,battmgr,cdspr}.jsn` | `qcom/qcs8550/{adsp,adsp_dtb,cdsp,cdsp_dtb,ipa_fws}.mbn`<br>`qcom/sm8550/ipa_fws.mbn`<br>`qcom/{qcs8550,sm8550}/{adspr,adsps,adspua,battmgr,cdspr}.jsn` | 将原厂拆分式 `.mdt + .bXX` 无损合并为单文件 `.mbn` 镜像，消除 `/lib/firmware` 下的数十个 `.bXX` 碎片 |
| **QUPv3 串行引擎固件** | `qcom/qcs6490/qupv3fw.elf` | `qcom/qcs8550/qupv3fw.elf` | 从 `qupfw_a` 裁剪尾部全零填充后的标准 ELF |
| **Wi-Fi 固件与板载射频校准** | `ath11k/WCN6855/hw2.1/{amss.bin,m3.bin,board-2.bin,board.bin,regdb.bin}` | `ath12k/WCN7850/hw2.0/{amss.bin,m3.bin,board-2.bin,board.bin,regdb.bin}` | 将原厂 `NON-HLOS.bin` 全量 `bdwlan*.e*` 多批次校准表按完整 PCI + `qmi-board-id` 键注入 `board-2.bin`，并同步产出 `board.bin` 通配回退镜像 |
| **蓝牙固件与校准表** | `qca/hpbtfw21.tlv`、`qca/hpnv21.*` | `qca/hmtbtfw*.tlv`、`qca/hmtnv*` | 只读解析 `bluetooth_a` 分区提取 |
| **音频拓扑（AudioReach）** | *无需拓扑文件（`snd-soc-sc7280` 硬件直控）* | `qcom/{qcs8550,sm8550}/QCS8550-FV04-tplg.bin` | 在上游 `SM8550-HDK-tplg.bin` 基础上扩展注入 `SECONDARY_MI2S_RX`（DAI 18，`LT9611` HDMI 音频）子图 |
| **PCIe USB 3.0 控制器** | `renesas_usb_fw.mem` | `renesas_usb_fw.mem` | 载板同源 Renesas `uPD720201` 固件 |

# 板载闭源固件提取与音频拓扑生成指南 (`firmware/`)

仓库 [`../../firmware/`](../../firmware/) 目录提供高通闭源签名固件的只读提取、分段合并（`pil-squasher`）、射频校准文件封装与 AudioReach 音频拓扑生成脚本，使 `kernel/linux` 主线源码仓完全不包含任何专有二进制文件。

> **合规说明**：本仓库不存储也不分发高通或板卡厂商的闭源固件二进制；`firmware/staging/` 已在 `.gitignore` 中忽略，需由使用者从合法持有的原厂开发板或官方固件包中提取生成。

---

## 1. 目录结构

- `firmware/scripts/`：固件提取、分段压制、射频校准合并与音频拓扑构建脚本。
- `firmware/manifests/`：固件暂存 SHA-256 校验清单（`*-firmware-staging.json`）与原厂 ABL DTBO 符号隔离映射表（`*-abl-dtbo-symbol-map.json`）。
- `firmware/staging/{fv01,fv04}/`：（`.gitignore` 忽略）生成的标准化 `/lib/firmware/` 目录树，供板端根文件系统直接安装。

---

## 2. FV04 (`QCS8550`) 固件提取与音频拓扑构建

### 2.1 从原厂 FV04 开发板提取并合并固件

当 FV04 运行原厂 Ubuntu 系统并连通 SSH 时，在宿主机仓库根目录执行：

```powershell
.\.venv\Scripts\python.exe firmware\scripts\stage_fv04_firmware.py --host <fv04-ip> --user <ssh-user>
```

脚本以纯只读方式从板端 `/firmware/image`、`/bt_firmware/image` 与 `/lib/firmware` 拉取固件并输出至 `firmware/staging/fv04/`，自动完成：
1. 将拆分式 PIL 固件（`.mdt` + `.bXX`）无损合并为单文件 `.mbn`（不破坏原有签名与哈希表，供主线 `qcom_mdt_load()` 加载），涵盖 `adsp.mbn`、`adsp_dtb.mbn`、`cdsp.mbn`、`cdsp_dtb.mbn`、DSP JSON 配置与 `ipa_fws.mbn`；
2. 归集 Adreno 740 GPU（`a740_sqe.fw`、`gmu_gen70200.bin`）、Iris VPU 3.0（`qcom/vpu/vpu30_4v.mbn`）、Renesas USB 3.0（`renesas_usb_fw.mem`）及 WCN7850 蓝牙固件（`qca/hmt*`）；
3. 将板载 WCN7850 `bdwlan.e*` 射频校准条目合并进上游 `ath12k/WCN7850/hw2.0/board-2.bin`；
4. 解析板端 `dtbo_a` 生成 `firmware/manifests/fv04-abl-dtbo-symbol-map.json`（供原厂 ABL 模式下隔离冲突的下游 DTBO 符号）。

### 2.2 构建 FV04 AudioReach 音频拓扑（`QCS8550-FV04-tplg.bin`）

上游 `linux-firmware` 中的 `qcom/sm8550/SM8550-HDK-tplg.bin` 仅包含 `PRIMARY_MI2S_RX`（DAI 16）、`DISPLAY_PORT_RX_0`（DAI 104，Type-C DP 音频）及 `WCD9385` 编解码器 DMA 后端（DAI 113 / 120），未包含 FV04 板载 Lontium `LT9611` HDMI-OUT 所使用的 **Secondary MI2S**（`SECONDARY_MI2S_RX`，DAI ID `18`，TLMM `GPIO121..124`）。

运行以下脚本在二进制 UAPI 拓扑结构上扩展 `SECONDARY_MI2S_RX` 子图（Sub-Graph/Container `0x4012`，模块 `0x60c0` / `0x60c1`，路由 `MultiMedia1/2/5 -> SECONDARY_MI2S_RX Audio Mixer -> Secondary MI2S Playback`）：

```powershell
# 若未指定 --base-tplg，脚本会自动从 kernel.org 拉取基准 SM8550-HDK-tplg.bin 并校验 SHA-256
.\.venv\Scripts\python.exe firmware\scripts\build_fv04_audioreach_tplg.py
```

输出文件 `firmware/staging/fv04/qcom/sm8550/QCS8550-FV04-tplg.bin` 需安装至板端 `/lib/firmware/qcom/sm8550/QCS8550-FV04-tplg.bin`。

---

## 3. FV01 (`QCS6490`) 固件准备说明

1. **GPU 固件提取与校验**：当 FV01 在线时，可在宿主机运行 [`../../firmware/scripts/stage_fv01_gpu_firmware.py`](../../firmware/scripts/stage_fv01_gpu_firmware.py)（支持 `--host <fv01-ip>`、`--adb` 或板端本地 `--source-dir /lib/firmware`），只读提取 `a660_sqe.fw`、`a660_gmu.bin` 与 `a660_zap.elf` 至 `firmware/staging/fv01/` 并校验 ELF32 段完整性（参考清单见 `firmware/manifests/fv01-gpu-firmware-staging.json`）：
   ```powershell
   .\.venv\Scripts\python.exe firmware\scripts\stage_fv01_gpu_firmware.py --host <fv01-ip> --user <ssh-user>
   ```
2. **DSP / VPU / Wi-Fi / USB3 固件部署**：
   - 将原厂 `/firmware/image`（或官方固件包 `NON-HLOS.bin` / `dspso.bin`）中的 `adsp.mdt+.b*`、`cdsp.mdt+.b*`、`venus.mdt+.b*` 合并为单文件 `.mbn`，放入板端 `/lib/firmware/qcom/qcs6490/`（及 `vpu-2.0/venus.mbn`）；
   - 从上游 `linux-firmware` 安装 `ath11k/WCN6855/hw2.1/`、`qca/`（蓝牙）及 `renesas_usb_fw.mem`；
   - 原厂 ABL 引导模式下的下游 DTBO 符号隔离清单已预置于 `firmware/manifests/fv01-abl-dtbo-symbol-map.json`。

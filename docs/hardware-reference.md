# FV04 / 犀牛派 X1 (`QCS8550`) 与 FV01 (`QCS6490`) 硬件规格对照及引脚速查手册

本手册汇总 **FV04 / 犀牛派 X1 (`RhinoPi-X1` / `A8550PF1` / `A8550BF1`)** 与 **FV01 (`A6490PF1` / `A6490BF1`)** 同源载板开发板的硬件参数差异、总线地址分配、关键控制 GPIO 以及原厂固件包结构，供编写设备树、扩展外设与硬件排障时查阅。

- FV01 构建与日常操作说明见 [`fv01/usage-guide.md`](fv01/usage-guide.md)
- FV04 / 犀牛派 X1 构建与日常操作说明见 [`fv04/usage-guide.md`](fv04/usage-guide.md)

---

## 1. 双板全维度硬件规格对照表

两套硬件平台（QCS6490 / QCS8550）共享相同的载板外围拓扑（`PCIe1` `TC9563` 交换机扩展 M.2 NVMe、`Renesas uPD720201` USB 3.0 与 `TC956x + QCA8337` 千兆交换网口；`LT9611` HDMI-OUT、`LT6911C` HDMI-IN、`S-35390A` 外置 RTC 及 `WCD938x` 音频编解码器），核心模组与引脚连接差异如下：

| 子系统 / 维度 | FV01 (`A6490PF1` / `A6490BF1`) | FV04 / 犀牛派 X1 (`RhinoPi-X1` / `A8550PF1` / `A8550BF1`) | 开发与配置注意事项 |
| :--- | :--- | :--- | :--- |
| **SoC 型号与主线基线** | Qualcomm `QCS6490` (`kodiak.dtsi`) | Qualcomm `QCS8550` (`sm8550.dtsi`) | 板级共性节点抽取于 `qcom-fv-common.dtsi` |
| **SoC / Board ID** | `soc_id=498` (`0x1f2`, rev 1.0)<br>`board-id=<0x10120 0x0>` | `soc_id=603` (`0x25b`, rev 2.0)<br>`board-id=<0x1001f 0x0>` | 原厂 `abl_a` 匹配 DTB/DTBO 时校验上述 ID |
| **CPU 架构与核心配置** | ARMv8.2 八核：<br>• `CPU0-3`：4× Cortex-A55 @ 1.96 GHz<br>• `CPU4-6`：3× Cortex-A78 @ 2.40 GHz<br>• `CPU7`：1× Cortex-A78 @ 2.71 GHz | ARMv9.0 八核（或 6 核 Partial Goods 规格）：<br>• `CPU0-2`：3× Cortex-A510 @ 2.02 GHz<br>• `CPU3-4`：2× Cortex-A715 @ 2.80 GHz<br>• `CPU5-6`：2× Cortex-A710 @ 2.80 GHz<br>• `CPU7`：1× Cortex-X3 @ 3.19 GHz | 支持 `bf16`、`i8mm`、`bti`；`qcom-cpufreq-hw` 默认开启超大核睿频档（`/sys/devices/system/cpu/cpufreq/boost=1`，可动态写 `0` 切回基础上限）；开源 U-Boot 读取 SMEM `socinfo` 自动屏蔽熔断核、裁剪对应 GIC/PMU/温区并将 `cpu-map` 重新连续编号 |
| **内存 (RAM)** | 8 GiB LPDDR4X/5 | 16 GiB / 24 GiB LPDDR5X | 开源 U-Boot 从 SMEM `402` 动态解析实际内存容量，主线设备树已回收未使用的基带/Splash 预留区 |
| **Hypervisor 与虚拟化** | 原厂 QHEE；开源引导下直入原生 **EL2 (`/dev/kvm`)** | 原厂签名 **Gunyah 1.0**（主线通过 `/dev/gunyah` 启动虚拟机） | FV04 量产芯片 `hyp_a` 受硬件信任根验签保护，保持原厂镜像不改 |
| **原厂启动镜像格式** | Android Legacy `v0`（无独立 `uefi_a` 分区） | 独立 `uefi_a/b` (5 MiB) + Android Boot `v2`（Ubuntu/LE 包） | FV04 仅 Android 包使用 GKI `v4 + vendor_boot`，Ubuntu 包无 `vendor_boot` |
| **预启动帧缓冲基址** | `0xE1000000` (`36 MiB`, `1920×1080`) | `0xB8000000` (`43 MiB`, `splash_region`) | 二级引导或 `SimpleDRM` 接管帧缓冲时需对应各自基址 |
| **UFS 主存储** | 128 GB（6 个 LUN `sda..sdf`，根分区 `sda9`） | 128 GB UFS 3.1（8 个 LUN `sda..sdh`，根分区 `sda4`） | FV04 UFS 硬件复位脚为 `tlmm gpio210`（低有效），支持 `qcom-ice` |
| **microSD 卡槽** | `sdhci@8804000`，`cd-gpios = <&tlmm 91>` | `sdhci@8804000`，`cd-gpios = <&pm8550_gpios 12>` | FV04 卡检测脚改接在 PM8550 GPIO12 |
| **PMIC 电源管理芯片** | `PMK8350@0` + `PM7325@1` + `PM8350C@2` + `PM7250B@3` | `PMK8550@0` + `PM8550@1` + `PM8550VS@2,3,4,6` + `PM8550VE@5` + `PM8550B@7` | 公版 DT 中的 `PMR735A/D`、`PM8008`、`PM8010` 在各板上均未贴装；FV04 检测到 `12V DC` 在位（`PM8550 GPIO5`）时自动挂起 `PM8550B USBIN` 取电，优先使用 `12V` 主电源供电；FV01（`PM7250B` SPMI `SID 8`）的 `adsp.mbn` 默认同样开启了 Type-C PD 受电（待实机接入后核验 `12V` 检测位与 `0-08 0x1354` `USBIN_SUSPEND` 并同步接入自动仲裁） |
| **GPU / VPU / NPU** | • GPU：Adreno 643 (`a660`)<br>• VPU：Venus (`qcom/vpu-2.0/venus.mbn`)<br>• NPU：Hexagon HTP `v68` (12 TOPS) | • GPU：Adreno 740 (`a740`)<br>• VPU：Iris 3 (`qcom/qcs8550/vpu30_4v.mbn`)<br>• NPU：Hexagon HTP `v73` (48 TOPS) | FV04 的 `qcom_q6v5_pas` 加载 ADSP/CDSP 时除主 `.mbn` 外还需配套 `adsp_dtb.mbn` / `cdsp_dtb.mbn` |
| **Wi-Fi 与蓝牙** | `PCIe0` `WCN6855` (`17cb:1103`, `ath11k`) + BT `uart7` (`gpio28..31`, `en=84/85`) | `PCIe0` `WCN7850` (`17cb:1107`, `ath12k`) + BT `uart@898000` (`gpio76..79`, `en=80/81`) | FV04 需将板级 `bdwlan.e*` 校准表合并入 `ath12k/WCN7850/hw2.0/board-2.bin` |
| **PCIe1 交换与网口** | `PCIe1` -> `TC9563` (`i2c-1` `0x77`) -> NVMe + Renesas USB3 + `TC956x/QCA8337` (`swp1..4`) | `PCIe1` -> `TC9563` (`i2c-0` `0x77`) -> NVMe + Renesas USB3 + `TC956x/QCA8337` (`swp1..4`) | 各板均禁用未引出的 QCA8337 `port@3`，4 个板载千兆 RJ45 网口统一映射为 `swp1..swp4`（默认四口对称独立网卡，支持按需桥接启用硬件二层交换） |
| **原生 USB 与 Type-C** | 双控制器：`a600000` (Type-C, 3.3V QUSB2 + GPIO mux `pi3usb102`) + `8c00000` (Host) | 单控制器：`a600000` (Type-C, 1.2V SNPS eUSB2 + `pm8550b` repeater + I2C `fsa4480@42`) | FV04 在 U-Boot 与 Linux 中均需启用 `pm8550b` eUSB2 电平中继器驱动 |
| **HDMI 输出与输入** | • HDMI-OUT：**`DSI-0`** -> `LT9611` (`1-0039`)<br>• HDMI-IN：`LT6911C` (`1-002b`) | • HDMI-OUT：**`DSI-1`** (`ae96000`) -> `LT9611` (`0-0039`)<br>• HDMI-IN：`LT6911C` (`0-002b`) | FV04 的 `LT9611` 接在 `DSI-1`（而非 `DSI-0`），音频走 `SECONDARY_MI2S_RX` (`gpio121..124`) |
| **调试串口** | `uart5` @ `0x00994000` (`gpio22/23`) | `qupv3_1` SE7 `uart@00a9c000` (`gpio26/27`) | 配置 `earlycon` 时切勿混用两套平台的串口基址 |
| **风扇、指示灯与按键** | • 风扇：`pm8350c` LPG PWM + `gpio82` 供电<br>• 指示灯：`pm8350c` LPG 三色状态灯<br>• 按键：`pwrkey` + `resin` + `pm7325_gpio6` | • 风扇：`tlmm gpio9` (`pwm-gpio`) + `gpio43` 供电<br>• 指示灯：`pm8550` LPG 三色状态灯 + `pm8550_flash`（`0xee00`，`FLED1..4`）4 路高亮白光 LED（`white:flash-0..3`）<br>• 按键：`pwrkey` + `resin` + `pm8550_gpio6` | 各板风扇默认均运行在 `25 kHz`（FV04 / 犀牛派 X1 的 `pwm-gpio` 固定绑定末位能效核 `CPU2`）；4 路白光 LED 支持常亮调光（上限 `500 mA`/路）与硬件定时频闪（上限 `1500 mA`/路） |

---

## 2. FV04 / 犀牛派 X1 板级总线与引脚速查表

### 2.1 I2C 外设地址表（QUPv3 I2C Hub SE2：`i2c@988000`，`SDA=gpio20` / `SCL=gpio21`）

| I2C 地址 | 外设芯片 | 用途与关联引脚 |
| :---: | :--- | :--- |
| `0x2b` | Lontium `LT6911C` | HDMI-IN 转 MIPI-CSI 桥接（`enable=gpio3`, `irq=gpio8`, `reset=gpio35`, `det=gpio155`） |
| `0x30` | SII `S-35390A` | 外置纽扣电池实时时钟（注册为 `rtc0`） |
| `0x39` | Lontium `LT9611` | MIPI `DSI-1` 转 HDMI-OUT 桥接（`reset=gpio7`, `1v8_en=gpio13`, `3v3_en=gpio52`, `irq=gpio156`） |
| `0x42` | Onsemi `FSA4480` | Type-C SBU 通道与模拟音频复用开关 |
| `0x77` | Toshiba `TC9563` | PCIe 交换芯片侧带配置接口（释放下游 M.2 NVMe 与 Renesas USB3 复位） |

### 2.2 QUPv3 排针 I2C、串口与 SPI 映射表

| 控制器基址 | QUP 引擎 | 系统节点 | TLMM 引脚 | 板级用途 |
| :--- | :--- | :--- | :--- | :--- |
| `0x00a9c000` | `qupv3_1` SE7 | `/dev/ttyMSM0` | `gpio26` (TX), `gpio27` (RX) | 板载主调试串口（`115200 8N1`） |
| `0x00898000` | `qupv3_2` SE6 | `hci0` | `gpio76` (CTS), `gpio77` (RTS), `gpio78` (TX), `gpio79` (RX) | WCN7850 蓝牙 5.4 HCI 高速串口 |
| `0x00a80000` | `qupv3_1` SE0 | `/dev/i2c-6` | `gpio28` (SDA), `gpio29` (SCL) | 40-Pin 排针扩展 I2C（`400 kHz`） |
| `0x00a84000` | `qupv3_1` SE1 | `/dev/i2c-7` | `gpio32` (SDA), `gpio33` (SCL) | 40-Pin 排针扩展 I2C（`400 kHz`） |
| `0x00a8c000` | `qupv3_1` SE3 | `/dev/i2c-8` | `gpio40` (SDA), `gpio41` (SCL) | 40-Pin 排针扩展 I2C（`400 kHz`） |
| `0x00a88000` | `qupv3_1` SE2 | `/dev/ttyHS2` | `gpio38` (TX), `gpio39` (RX) | 40-Pin 排针 2 线扩展串口 |
| `0x00a90000` | `qupv3_1` SE4 | `/dev/ttyHS3` | `gpio46` (TX), `gpio47` (RX) | 40-Pin 排针 2 线扩展串口 |
| `0x00880000` | `qupv3_2` SE0 | `/dev/ttyHS4` | `gpio56` (CTS), `gpio57` (RTS), `gpio58` (TX), `gpio59` (RX) | 40-Pin 排针 4 线扩展串口 |
| `0x00884000` | `qupv3_2` SE1 | `/dev/ttyHS5` | `gpio62` (TX), `gpio63` (RX) | 40-Pin 排针 2 线扩展串口 |
| `0x00888000` | `qupv3_2` SE2 | `/dev/spidev0.0` | `gpio64` (MISO), `gpio65` (MOSI), `gpio66` (CLK), `gpio67` (CS) | 40-Pin 排针用户态 SPI（最高 `12 MHz`） |
| `0x00a98000` | `qupv3_1` SE6 | `can0`（叠加包） | `gpio48` (MISO), `gpio49` (MOSI), `gpio50` (CLK), `gpio51` (CS) | SPI-CAN 扩展子卡接口（`mcp2517fd`，`irq=gpio17`，叠加 `fv04-can-mcp2517fd.dtbo`） |

### 2.3 关键电源与复位 GPIO 速查表（FV04 / 犀牛派 X1）

| 引脚 | 有效电平 | 功能说明 |
| :--- | :---: | :--- |
| `tlmm gpio2` | Active Low | 底板 USB Hub 复位控制（`usb-hub-reset-gpios`，由 `/m2-power-ctrl` 管理） |
| `tlmm gpio10 -> gpio34 -> gpio55` | Active High | 载板公共电源 -> `TC9563` `0.9V` -> `TC9563` `1.8V` 级联供电链 |
| `tlmm gpio18 / gpio4 / gpio87` | Low / High / High | M.2 Key-B 5G 模组复位与两路 `1.8V` 供电轨 |
| `tlmm gpio9 / gpio43` | PWM / High | 散热风扇 PWM 调速输出与 5V 供电开关 |
| `tlmm gpio80 / gpio81 / gpio82 / gpio83` | Active High | WCN7850 Wi-Fi 使能、蓝牙使能与共存控制引脚 |
| `tlmm gpio90 / gpio159` | Out | Type-C DisplayPort AltMode AUX 极性选择与通道使能 |
| `tlmm gpio93` | Active High | QCA8337 千兆网口指示灯 `1.8V` 供电使能 |
| `tlmm gpio94..96` / `gpio97..99` | Low / Fn / In | `PCIe0`（Wi-Fi 7）与 `PCIe1`（TC9563 交换机）`PERST#` / `CLKREQ#` / `WAKE#` |
| `tlmm gpio210` | Active Low | 板载 UFS 3.1 存储芯片硬件复位 |
| `pm8550 gpio6` / `pm8550 gpio12` | Low / High | 板载音量加按键（`KEY_VOLUMEUP`）与 microSD 卡在位检测 |

---

## 3. FV04 / 犀牛派 X1 三类原厂固件包结构对照

使用官方固件包提取底层固件或救砖恢复时，请注意区分三种包型的分区与启动头差异：

| 固件包类型 | 软件基线 | 启动镜像格式 | `LUN 0` 根存储布局与起步支持说明 |
| :--- | :--- | :--- | :--- |
| **Ubuntu 原厂包** (`RhinoPi-X1` / `A8550BF1-Ubuntu-*`) | `QCS8550.LE.1.0` | Android Boot `v2`（无 `vendor_boot`） | 单一 `sda4` `system` 分区（约 `106.9 GiB` `ext4`），`abl_a` 支持免签加载自定义 `boot.img`；支持在线分区备份、固件提取、`/var/tmp/devkit-buildroot` 一键构建与免短接 9008 刷机 |
| **Linux LE 包** (`A8550BF1_LE_*`) | `QCS8550.LE.1.0` | Android Boot `v2`（无 `vendor_boot`） | Yocto（`qti-distro-rb-perf`）系统，底层签名固件与 Ubuntu 包同源，根分区拆分为小容量 `system_a/b`（约 `3.45 GiB`）+ 大容量 `userdata`（`/overlay`）且原厂 `abl` 强制验签；支持在线分区备份、固件提取、一键构建（自动切换 `/overlay/devkit-buildroot`）与免短接 9008 刷入开源引导 Ubuntu 26.04 |
| **Android LA 包** (`T04_LA.*`) | `QCM8550.LA.1.0` | Android GKI `v4 + init_boot + vendor_boot` | Android 动态分区 `super` + `userdata`（`LUN 1..5` 底层几何与 Ubuntu/LE 一致，但受 Android SELinux 域切换限制不支持在线 `chroot` 构建起步；可直接进入 9008 刷入成品 9008 包） |

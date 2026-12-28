# FV01 / FV04 / 犀牛派 X1 开源固件与主线 Linux 移植

本仓库提供 **FV01 (`QCS6490`)** 与 **FV04 / 犀牛派 X1 (`QCS8550`，对应型号 `RhinoPi-X1` / `A8550BF1` / `A8550PF1`，构建与刷机参数统一使用 `--board fv04`)** 同源载板边缘计算开发板的完整系统构建与配置工具链，包含主线 Linux 内核构建指引、板载闭源固件提取脚本、开源引导加载器（U-Boot / TF-A，以及待实机开发验证的 Project Mu UEFI 草案）及 Ubuntu 26.04 LTS ARM64 根文件系统配置包。

---

## 1. 适用硬件概览

| 项目 | FV01 (`fv01`) | FV04 / 犀牛派 X1 (`fv04`) |
| :--- | :--- | :--- |
| **整机 / 裸板型号** | `A6490BF1` / `A6490PF1` | `RhinoPi-X1`（犀牛派 X1）/ `A8550BF1` / `A8550PF1` |
| **处理器 (SoC)** | Qualcomm `QCS6490` (`sc7280` / `kodiak`) | Qualcomm `QCS8550` (`sm8550` / `kalama`) |
| **CPU / 内存** | `4×A55 + 4×A78`（8 GiB LPDDR4X/5） | `3×A510 + 2×A715 + 2×A710 + 1×X3`（U-Boot 按芯片 SMEM 原生适配 8 核 / 6 核规格与 16 / 24 GiB LPDDR5X） |
| **GPU / VPU / NPU** | Adreno 643 / `qcom-venus` / Hexagon HTP `v68` | Adreno 740 / `qcom-iris` / Hexagon HTP `v73` |
| **无线连接** | `WCN6855`（Wi-Fi 6E + BT 5.2） | `WCN7850`（Wi-Fi 7 + BT 5.4） |
| **载板公共外设** | `PCIe1` 扩展 M.2 NVMe、Renesas USB 3.0 与 `TC956x + QCA8337` 千兆交换网口；`LT9611` HDMI-OUT、`LT6911C` HDMI-IN、全功能 Type-C、`WCD938x` 音频及 40-Pin 排针 | 同左 |
| **目标引导与系统** | 开源 `TF-A + OP-TEE + U-Boot 2026.10`（EL2 `/dev/kvm`）+ 主线 `Linux 7.3.1-kodiak` + Ubuntu 26.04 LTS（默认主机名 `kodiak-ubuntu`） | 开源 `U-Boot 2026.10`（`uefi_a`）+ 主线 `Linux 7.3.1-kalama` + Ubuntu 26.04 LTS（默认主机名 `kalama-ubuntu`） |

> 详细的双板硬件差异、I2C/UART/SPI 总线地址及 GPIO 引脚速查表请参阅 [docs/hardware-reference.md](docs/hardware-reference.md)。

---

## 2. 系统默认凭据、连接访问与定制功能总览

### 2.1 默认账户与登录凭据

| 登录通道 | 默认用户名 | 默认密码 | 说明 |
| :--- | :--- | :--- | :--- |
| **本地桌面 / SSH / 串口终端 / `sudo`** | `ubuntu` | `password` | 适用于 GNOME 登录页、OpenSSH、板载硬件串口 `ttyMSM0` 及 Type-C 虚拟串口 `ttyGS0`；登录后可执行 `passwd` 修改密码 |
| **RDP 远程桌面（端口 `3389`）** | `ubuntu` | `password` | 双板均由 `:3389` 套接字按需自动唤醒桌面；执行 `sudo grdctl --system rdp set-credentials <用户名> <密码>` 可单独修改凭据 |
| **USB ADB（`adb shell`）** | `root` | 免密直连 | 内置 `qcom-fv-adbd-shell` 交互增强垫片，默认进入支持方向键与历史记录编辑的交互式 `bash` |

### 2.2 开发板连接与访问方式（SSH / RDP / USB 虚拟串口 / ADB）

> [!IMPORTANT]
> **Type-C 接口三合一复合功能提示**：开发板上的 **Type-C 口**通过单根数据线连接电脑后，系统会自动将其枚举为同时包含 **USB ADB + USB 虚拟网卡（`usb0`）+ USB 虚拟串口（`/dev/ttyGS0`）** 的多功能复合设备。即使不连接网线、Wi-Fi、HDMI 显示器或硬件调试串口，也可仅凭单根 USB 数据线直接使用下述全部四种访问方式。

| 访问方式 | 连接地址 / 端口参数 | 操作说明 |
| :--- | :--- | :--- |
| **1. SSH 终端与文件传输** | • **USB 虚拟网卡**：`172.16.42.1:22`<br>• **有线 / Wi-Fi**：`<局域网IP>:22` | 开发板 `usb0` 固定地址为 `172.16.42.1/24` 并开启自动 DHCP，电脑接上 Type-C 线后自动获取 `172.16.42.x` 地址，直接执行 `ssh ubuntu@172.16.42.1` 或 `scp` 传输文件（若旧款主机驱动未自动获取 IP，手动将该 USB 网卡设为 `172.16.42.2/24` 即可）；接入板载千兆网口 `swp1..swp4` 或连接 `wlan0` 后亦可通过局域网 IP 访问。 |
| **2. RDP 远程图形桌面** | • **USB 虚拟网卡**：`172.16.42.1:3389`<br>• **有线 / Wi-Fi**：`<局域网IP>:3389` | 使用 Windows「远程桌面连接」（`mstsc.exe`）、macOS / iOS `Windows App` 或 Linux `Remmina` / `xfreerdp3` 输入 `172.16.42.1`（单线低延迟直连）或局域网 IP，凭据填 `ubuntu` / `password`。双板开机无显示器且无 RDP 连接时均不拉起 `gdm`（零桌面内存占用），客户端连入 `:3389` 时约 `0.3s` 自动拉起桌面并转发，注销且无物理显示器时自动停回无头态。 |
| **3. USB 虚拟串口** | • **电脑端**：`COMx`（Windows）/ `/dev/ttyACM0`（Linux）<br>• **参数**：`115200 8N1` | Type-C 线接入电脑后免驱枚举出标准 CDC-ACM 串口（对应板端 `/dev/ttyGS0`），使用任意串口终端打开并输入 `ubuntu` / `password` 即可登录。该串口在 Linux 内核启动后生效；如需查看 U-Boot 引导菜单或早期启动日志，请连接板载硬件串口 `ttyMSM0`。 |
| **4. USB ADB** | USB 直连（`adb devices`） | 电脑安装 Android Platform Tools 后执行 `adb shell` 免密直入板端 `root` 交互式 `bash`，支持 `adb push <本地> <板端>` 与 `adb pull <板端> <本地>` 高速传输文件。 |

### 2.3 定制版 Ubuntu 26.04 LTS 独有功能速查

相比上游公版镜像与原厂旧版系统，本仓库构建的 Ubuntu 26.04 LTS 系统内置以下板级增强能力（操作细节见对应单板使用指南）：

| 功能模块 | 双板共用特性（FV01 & FV04） | 单板专属特性 |
| :--- | :--- | :--- |
| **Type-C 单线复合运维** | 单根数据线同时提供 **USB ADB + `usb0` CDC-NCM 虚拟网卡（板端固定 `172.16.42.1/24` 并开启自动 DHCP）+ `/dev/ttyGS0` 虚拟串口**；支持命令行免短接切入 Fastboot 或 `9008` EDL | — |
| **四路千兆网口独立网卡与硬件交换** | 板载 4 个千兆 RJ45 网口（`swp1..swp4`）默认设为对称独立网卡，各自绑定确定性固定单播 MAC 与独立 DHCPv4/DHCPv6 客户端身份，内置 IPv4/IPv6 同网段严格端口隔离与源地址策略路由；亦可通过 `nmcli` 一键创建 `br0` 启用 `QCA8337N` 芯片级二层线速硬件交换卸载 | — |
| **可热重载风扇温控与双键开关** | 直接编辑 `/etc/fan-control.conf` 自定义任意多点温度曲线、`step`/`linear` 调速、回差、默认 `25 kHz` PWM 频率及多传感器最高温联动，`sudo fan-control reload` 免重启热生效；同时按下**音量加 + 音量减**物理按键一键切换风扇开关并切断 5V 供电（跨重启保留） | • **FV01**：默认 `35°C` 起转（首档 `30%` 低噪转速，`<30°C` 停转断电）<br>• **FV04**：默认 `35°C` 起转（首档 `35%`），内核 `pwm-gpio` 定时器固定亲和末位能效核 `CPU2`（带一阶 ΔΣ 闭环脉宽补偿与工作队列隔离） |
| **40-Pin 排针与扩展接口控制** | 原生暴露 `libgpiod` 字符设备（`gpiodetect` / `gpioget` / `gpioset`）、`i2c-dev`、`spidev` 与 `ttyHS*` 高速串口，预装 `i2c-tools`、`gpiod` 与 `can-utils` | • **FV01**：通过 `fv01-dtoverlay` 免重启热加载 / 卸载 RPi 40-Pin 与高通 40-Pin 的 I2C/SPI/UART 叠加包，或配置启动静态叠加（CAN / DSI / CSI）<br>• **FV04**：40-Pin 三路 I2C（`i2c-6..8`）、四路 UART（`ttyHS2..5`）与 `spidev0.0` 开机原生就绪，另附 `fv04-can-mcp2517fd.dtbo` CAN-FD 叠加包 |
| **硬件视频编解码与浏览器零拷贝** | 官方 Google Chrome 通过 `qcom-fv-chrome-flags-sync`（`dpkg-divert` + APT 升级钩子）自动加载 `/etc/opt/chrome/chrome-flags.conf` 与 `~/.config/chrome-flags.conf`；亦支持双板自适应 [`zhouzengming/ungoogled-chromium`](https://github.com/zhouzengming/ungoogled-chromium) | • **FV04**：`qcom-va-driver`（`qcom-iris`）支持 4K H.264/HEVC/VP9/AV1 零拷贝硬解及 H.264 / **HEVC `Main10`（10-bit `P010`）** VA-API 硬编<br>• **FV01**：`qcom-va-driver`（`qcom-venus`）支持 H.264/HEVC/VP9 零拷贝硬解及 H.264 / HEVC VA-API 硬编 |
| **按需桌面与 RDP 远程加速** | 无物理显示器且无远程连接时默认不拉起 `gdm`（节省约 `900 MiB` 内存），**插入 HDMI/DP 显示器或收到 `:3389` RDP 连接请求时自动唤醒**；直接关闭 RDP 窗口保留后台桌面会话，点击「注销」且无显示器后自动回收 `gdm`；内置远程桌面 Polkit 免重复鉴权规则并全局屏蔽 `gnome-initial-setup` | 双板 `qcom-fv-grd-rdpgfx.so` 默认直通 Turnip Vulkan 零拷贝 + Venus / Iris VPU H.264 硬编（未装 VA-API 驱动时自动回退至 `Fast-Path SurfaceBits`） |
| **GPU / NPU / 容器直通与硬件监控** | 默认启用 Adreno OpenGL 4.6 / Turnip Vulkan 1.4 / **RustiCL OpenCL 3.0**（`RUSTICL_ENABLE=freedreno`）与公开 FastRPC（`cdsprpcd` / `adsprpcd`）；支持 Docker 容器同时直通 GPU + VPU + Hexagon NPU；桌面预装定制版 **`Resources`** 实时监控 GPU、VPU、NPU 与各温区 | • **FV01**：Adreno 643 + Hexagon HTP `v68`<br>• **FV04**：Adreno 740 + Hexagon HTP `v73` |
| **无线热点、虚拟化与调试/射频工具** | 内置初始关闭、按需启停并跨重启记忆最后状态的 **`fv-ap` 并发无线热点**（动态创建虚拟接口 `ap0`，在 `wlan0` 保持连接外部 Wi-Fi 的同时释放热点，支持 `auto` 异频自适应及手动指定 `2.4g` / `5g` / `6g`，停止时自动销毁 `ap0` 与转发规则）；开机执行三次白灯呼吸后转低亮绿灯常亮（`brightness=1`），关机自动熄灭；默认关闭后台 APT 自动更新并锁定内核与定制包防误覆盖 | • **FV01**：原生 ARM64 EL2 `/dev/kvm`；`fv01-wifi-regdom` Wi-Fi 6E 国家码与 2.4G 12-13 信道 / 6G 切换工具；`fv01-eud` 动态 EUD 与 CoreSight/STM 调试控制器<br>• **FV04**：`gunyah-vmm` `/dev/gunyah` 多核虚拟机监视器；`fv04-wifi-regdom` Wi-Fi 7 国家码与 6 GHz 频段切换工具 |
| **原生 ARM64 Steam 与 x86 游戏（按需）** | 系统镜像默认禁用 Snap，不预装游戏运行库 | • **FV04**：支持通过 `install_native_steam.py` 一键按需部署零 Snap 原生 ARM64 Steam + `FEX-Emu` + Turnip `x86_64` 补丁驱动与 Wayland Steam Link 串流（详见 [FV04 / 犀牛派 X1 使用指南](docs/fv04/usage-guide.md)） |

### 2.4 板端常用控制命令速查

```bash
# 1. 散热风扇状态查询、模式切换与 /etc/fan-control.conf 修改后热重载（亦可同时按下板载「音量加 + 音量减」切换）
sudo fan-control status             # 查看当前曲线、传感器峰值温度、占空比与 PWM 频率（默认 25000 Hz）
sudo fan-control off                # 强制停转风扇并切断 5V 供电（恢复自动温控执行 sudo fan-control auto 或 toggle）
fan-control check-config && sudo fan-control reload

# 2. 40-Pin 排针控制（FV01 使用 fv01-dtoverlay 免重启热切换复用功能；FV04 总线开机原生常开）
fv01-dtoverlay list && fv01-dtoverlay pins               # [FV01] 查看可用 40-Pin 叠加包与当前激活引脚节点
sudo fv01-dtoverlay enable fv01-rpi-spi12 --now          # [FV01] 立即热加载 SPI12 并写入开机自启（disable --now 热卸载）
i2cdetect -l && ls /dev/spidev* /dev/ttyHS*              # [双板] 查看已启用的排针 I2C、SPI 与高速 UART 节点

# 3. 按需并发无线热点 / 射频监管域 / 调试 / 单线切模式工具
sudo fv-ap start                    # [双板] 按 /etc/fv-ap.conf 启动并发无线热点 ap0（可手动指定 auto | 2.4g | 5g | 6g，停止用 sudo fv-ap stop）
sudo fv01-wifi-regdom status        # [FV01] 查看或切换 Wi-Fi 6E 国家码、2.4G 12-13 信道与 6 GHz 频段（支持 cn | hk | us | set-default）
sudo fv04-wifi-regdom status        # [FV04] 查看或切换 Wi-Fi 7 国家码与 6 GHz 频段（支持 cn | hk | us | set-default）
sudo fv01-eud status                # [FV01] 查看或动态启停高通 EUD 调试口与 CoreSight 追踪（支持 on | off | trace-stm）
sudo /usr/local/sbin/reboot_to_bootloader_clean          # [双板] 单线有序重启进入 Fastboot（进 9008 用 systemctl --reboot-argument=edl reboot）
```

---

## 3. 文档导航 (`docs/`)

全仓所有文档统一集中于 [`docs/`](docs/) 目录下，请按目标跳转对应指南：

| 类别 | 文档入口 | 适用内容 |
| :--- | :--- | :--- |
| **板级完整使用指南** | [FV01 使用指南](docs/fv01/usage-guide.md) | FV01 原厂备份、`fastboot boot` 临时引导、开源 EL2 U-Boot 切换、9008 刷机、风扇控制、`fv01-dtoverlay` 排针控制、`fv01-wifi-regdom`、`fv01-eud` 与日常维护 |
| | [FV04 / 犀牛派 X1 使用指南](docs/fv04/usage-guide.md) | FV04 与犀牛派 X1 原厂备份、双内核无损试跑、开源 `uefi_a` U-Boot 与 Ubuntu 26.04 部署、9008 刷机、风扇控制、40-Pin 排针、RDP/VA-API、`fv04-wifi-regdom` 与 Gunyah VM 使用 |
| | [FV01 Project Mu UEFI 指南（待实现）](docs/fv01/project-mu-uefi-guide.md) | **待实现（尚未实机验证）**：EDK2 二级 UEFI + ACPI 6.4 桌面引导离线草案与后续联调说明 |
| | [双板硬件与引脚速查手册](docs/hardware-reference.md) | FV04 vs FV01 全子系统对照、总线地址、GPIO 映射与原厂固件包结构说明 |
| **分模块构建手册** | [内核构建指南](docs/modules/kernel.md) | 检出 [`zhouzengming/linux`](https://github.com/zhouzengming/linux)（`qcom-fv/7.3.1`）与编译 `Image` / `.dtb` / `.deb` |
| | [固件提取指南](docs/modules/firmware.md) | 从开发板只读提取并合并闭源 `.mbn` 固件、射频校准 `board-2.bin` 与 AudioReach 音频拓扑 |
| | [引导器构建指南](docs/modules/bootloader.md) | 编译开源 U-Boot `2026.10`、封装 MBN v7 镜像（及待实机验证的 Project Mu UEFI 草案） |
| | [根文件系统指南](docs/modules/rootfs.md) | 安装板级支持包、从零构建 Ubuntu 26.04 LTS 镜像、编译 FastRPC / Chromium 硬解包 / Gunyah VMM |
| | [宿主机与板端工具](docs/modules/tools.md) | 分区备份、固件提取、U-Boot 构建与 `boot.img` 封装、根文件系统装机、定型归档、串口控制与并发烤机 |

---

## 4. 快速上手：全流程自动构建刷入与分步调试

> [!WARNING]
> **刷机前请务必备份原机内数据**：
> 1. **导出用户个人与业务文件**：执行 9008 整包刷写会重写主根分区与用户数据区，原机系统内的个人文件、项目代码、环境配置及容器数据（如 `/home`、`/data`、`/overlay`）会被**全部清空**。仓库提供的 [`tools/audit/backup_board.py`](tools/audit/backup_board.py) 仅只读备份全盘 GPT 与底层引导、固件及单板校准分区（默认跳过 `system`、`rootfs`、`userdata` 等大容量数据分区），**不会备份原系统内的用户个人文件**；刷机前请先通过 `adb pull` 或 `scp` 将板内需保留的数据拷贝至宿主机。
> 2. **留存本机底层分区与原厂 AidLux 授权备份**：首次执行持久化引导切换或 9008 刷机前，请确认 `resources/<board>/recovery/` 下已留存本机全盘 GPT 与底层分区备份（运行 `build_9008_bundle.py` 时若检测到本地尚无备份会自动先行备份）。针对出厂预装 AidLux 软件栈的零售板（如犀牛派 X1），其绑定芯片序列号与有线 MAC 的永久激活证书存放在根分区 `/etc/opt/aidlux` 与 `/mmkv` 下，`build_9008_bundle.py` 在连接在线开发板时会自动调用 [`tools/audit/aidlux_license.py`](tools/audit/aidlux_license.py) 检测并归档至 `resources/<board>/recovery/aidlux-license-<serial>/`（单独刷机前也可手动运行 `.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board <board> --backup`）；日后刷回官方原厂 AidLux 系统后，执行 `.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board <board> --restore` 即可恢复永久激活状态。生成的 9008 刷机包会将 `persist`、`factory`、`cdt`、`ddr`、`modemst*`、`fsg`、`secdata` 等单板出厂校准与身份分区保持 `filename=""` 留空保护不覆写（6-LUN 整包刷写时 `flash_9008.py` 默认仅清零 `ddr` 首部 `20 KiB` 触发内存重训练，传 `--keep-ddr-training` 可原样保留），留存本地原始备份可用于后续随时回退原厂引导链。

由于闭源固件、子仓源码与编译产物不随本仓库直接分发（`kernel/linux/`、`firmware/staging/`、`release/` 均在 `.gitignore` 中），可根据需求选择**全流程一键脚本**或**分模块手动构建试跑**。

### 4.1 全流程脚本一键构建与 9008 刷入（从克隆到上板）

当宿主机（Windows）已安装 Python 3.10+、Git、ADB/Fastboot 与高通 QPST（含 `QSaharaServer.exe` 与 `fh_loader.exe`），且开发板运行原厂 Ubuntu（FV01 / FV04 / 犀牛派 X1）、原厂 Qualcomm Linux（`LE`）或主线 Ubuntu 并通过单根 USB 数据线接入 ADB（或连通 SSH）时，可按以下 4 条命令完成端到端环境准备、隔离构建、干跑校验与纯 USB 9008 刷入（下方以 `fv04` 为例，FV04 与犀牛派 X1 均使用 `--board fv04`；`fv01` 将 `--board fv04` 替换为 `--board fv01` 即可；注：原厂 Android 系统不支持直接在线构建起步，可直接跳至第 3、4 步刷入已构建好的 9008 刷机包）：

```powershell
git clone https://github.com/zhouzengming/devkit.git
cd devkit

# 1. 初始化宿主机 .venv、检出内核/U-Boot 子仓，并在板端部署持久化隔离编译环境
#    （默认位于 /var/tmp/devkit-buildroot，/var/tmp 为 tmpfs 时自动切换至 /overlay/devkit-buildroot；
#     宿主机访问海外站点需走代理时可附加 --proxy 7890 或 --proxy 127.0.0.1:10808，板端保持境内直连/离线不变）
python tools/setup_env.py --board fv04 --prepare-board

# 2. 一键完成实机分区只读备份、固件提取、内核/U-Boot/用户态 .deb 隔离编译、Ubuntu 26.04 装机脱敏与 9008 组包校验
#    （默认输出至 scratch/fv04/images/FV04_OpenFW_Ubuntu2604_9008，fv01 对应 FV01_OpenFW_Ubuntu2604_9008；
#     若在运行前将高通 QAIRT SDK 解压版本目录或 .zip/.tar* 包放入 resources/shared/qairt/，脚本会自动将其预置至
#     系统 /opt/qcom/aistack/qairt/<版本号>，也可通过 --qairt-src <路径> 显式指定或 --no-qairt 跳过；
#     默认开启阶段断点续跑与本地包缓存，中断后重跑原命令即可续传；宿主机需代理时同样附加 --proxy <端口或地址>）
.\.venv\Scripts\python.exe tools\release\build_9008_bundle.py --board fv04 --install-google-chrome --clean-temp-rootfs

# 3. 刷机前离线干跑校验（不触碰硬件，核验分区表 XML、签名编程器与单板校准分区留空保护）
.\.venv\Scripts\python.exe tools\release\flash_9008.py `
  --board fv04 `
  --pkg-dir scratch\fv04\images\FV04_OpenFW_Ubuntu2604_9008 `
  --dry-run

# 4. 纯 USB 免短接自动切入 9008 EDL 模式并全量刷入（全程无需连接调试串口或手动短接按键）
#    （注：fv01 若从原厂 Android / LE 系统首次切换，需额外附加 --provision 重划 UFS LUN 几何，详见 docs/fv01/usage-guide.md；
#     刷入启动后可运行 tools\target\verify_debug_stress.py --board fv04 --duration 60 --allow-production-kernel 一键验收全板外设与 Hexagon HTP NPU）
.\.venv\Scripts\python.exe tools\release\flash_9008.py `
  --board fv04 `
  --pkg-dir scratch\fv04\images\FV04_OpenFW_Ubuntu2604_9008 `
  --auto-edl
```

刷入完成后开发板会自动重启进入开源 `U-Boot 2026.10` + 主线 `Linux 7.3.1` + `Ubuntu 26.04 LTS`（默认管理员账户 `ubuntu`，初始密码 `password`，首次登录后请及时修改密码）。

---

### 4.2 分模块手动构建与内存零刷写试跑

若仅需单独编译内核、在不改动板载分区的条件下通过内存临时引导试跑，或分步定制各工程模块，可按以下步骤执行：

#### （1）初始化工作区与源码子仓

不连接开发板仅初始化宿主机环境时运行 `python tools/setup_env.py`（仅做只读环境体检可加 `--check-only`）；若完全手动检出，Windows NTFS 下需先对空目录开启大小写敏感：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

New-Item -ItemType Directory -Force kernel\linux | Out-Null
fsutil.exe file setCaseSensitiveInfo "$PWD\kernel\linux" enable
git -c core.autocrlf=false -c core.symlinks=false clone -b qcom-fv/7.3.1 https://github.com/zhouzengming/linux.git kernel/linux
```

#### （2）单独备份原厂底层分区并提取板载固件

开发板接入 USB ADB（或通过 `--host <ip>` 走 SSH）时执行（`fv01` 详见 [FV01 使用指南](docs/fv01/usage-guide.md)）：

```powershell
.\.venv\Scripts\python.exe tools\audit\backup_board.py --board fv04 --adb
.\.venv\Scripts\python.exe tools\firmware\stage_board_firmware.py --board fv04 --adb
```

#### （3）编译主线内核并在内存中零刷写试跑

在开发板原生 `aarch64` 环境或 Linux / WSL2 交叉编译环境中编译内核（详见 [内核构建指南](docs/modules/kernel.md)）：

```bash
cd kernel/linux
# FV01 将 fv04.config 替换为 fv01.config；交叉编译追加 CROSS_COMPILE=aarch64-linux-gnu-
make ARCH=arm64 O=out/fv04 qcom_fv_defconfig fv04.config
make ARCH=arm64 O=out/fv04 -j$(nproc) Image dtbs modules
```

使用 [`tools/bootimg/`](docs/modules/tools.md) 打包 `boot.img` 后，通过 `fastboot boot` 在内存中临时启动验证（不写任何分区，断电重启即恢复原系统）：

```powershell
# FV01（Android Legacy Boot v0）
.\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py `
  --board fv01 `
  --kernel kernel/linux/out/fv01/arch/arm64/boot/Image `
  --dtb kernel/linux/out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01.dtb `
  --cmdline "earlycon=qcom_geni,0x994000 console=ttyMSM0,115200n8 root=PARTUUID=<rootfs-partuuid> rootwait rw" `
  --output scratch/fv01/images/boot-fv01-test.img
fastboot boot scratch/fv01/images/boot-fv01-test.img

# FV04（Android Boot v2，默认读取 boards/fv04.yaml 完整命令行并隔离原厂 ABL DTBO 符号；开源 U-Boot 模式追加 --no-abl-quarantine --gzip-kernel）
.\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
  --board fv04 `
  --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
  --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
  --output scratch/fv04/images/boot-fv04-test.img
fastboot boot scratch/fv04/images/boot-fv04-test.img
```

#### （4）分步编译开源引导器与根文件系统（可选）

- **开源引导器**：检出 [`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)（`qcom-fv/2026.10`）至 `uefi/u-boot/src/`（详见 [uefi/u-boot/README.md](uefi/u-boot/README.md)），按 [引导器构建指南](docs/modules/bootloader.md) 运行 `bash tools/bootimg/build_uboot.sh --board {fv01,fv04}` 构建开源 U-Boot `2026.10` 镜像，先通过 `fastboot boot` 从内存验证 `/boot/extlinux/extlinux.conf` 启动流程，再按单板指南做持久化部署。
- **双内核支持包与根文件系统**：按 [根文件系统指南](docs/modules/rootfs.md) 与 [宿主机与板端工具](docs/modules/tools.md) 调用对应脚本，可在原厂系统上安装双内核兼容支持包（`sh tools/rootfs/install_mainline_support.sh --board fv04 --install`），或分步运行 `bash tools/rootfs/provision_ubuntu2604_chroot.sh --board {fv01,fv04}` 构建 Ubuntu 26.04 LTS 根文件系统后通过 [`tools/release/assemble_9008_package.py`](tools/release/assemble_9008_package.py) 离线组装 9008 刷机包。

---

## 5. 目录结构说明

```text
DevKit/             # 每个一级目录下均附有 README.md 说明当前目录内容与使用方法
├── docs/           # 全仓文档中心（双板完整指南、硬件引脚手册与各模块详细手册）
├── boards/         # 板级连接与打包参数配置 (fv01.yaml / fv04.yaml)
├── kernel/         # 主线 Linux 内核子仓检出位置 (zhouzengming/linux @ qcom-fv/7.3.1)
├── firmware/       # 双板对称固件 SHA-256 清单、ABL DTBO 符号隔离表与本地暂存固件树
├── uefi/           # 开源 U-Boot 子仓检出位置 (zhouzengming/u-boot @ qcom-fv/2026.10)、extlinux 模板与 TF-A/OP-TEE 补丁
├── rootfs/         # 跨板通用运行策略层、板端开源用户态源码补丁与单板配置包
├── tools/          # 宿主机全套双板通用工具（分区备份、固件提取、引导与镜像封装、根文件系统装机、定型发布、串口与压测）
├── release/        # 本地已验证定型镜像归档目录（二进制产物忽略不入仓）
├── resources/      # 本地只读原厂刷机包、资料与实机分区备份目录（备份内容忽略不入仓）
└── scratch/        # 本地临时日志、候选测试镜像与过程报告目录（临时内容忽略不入仓）
```

---

## 6. 开源许可与固件说明

- 本仓库采用 **`GPL-2.0-only`** 开源协议（详见根目录 [`LICENSE`](LICENSE)）；其中针对特定上游生态编写的子模块与补丁（如 `uefi/project-mu/` 的 `BSD-2-Clause-Patent`、`uefi/tfa-optee/` 与 `pack_mbn_v7.py` 的 `BSD-3-Clause` / `BSD-2-Clause`，以及 `rootfs/common/userspace-src/` 下与对应上游软件包同源的 `MIT` / `BSD` / `GPL` 补丁）遵循各自文件头声明的 `SPDX-License-Identifier`。
- 本仓库 **Git 源码树内不存储任何高通或板卡厂商的闭源专有二进制固件**，亦不分发完整商业刷机 ROM 镜像；目标系统运行所需的 `/lib/firmware/` 专有固件请按 [固件提取指南](docs/modules/firmware.md) 从合法持有的设备或官方固件包中只读提取生成。GitHub Releases 仅托管跨板开源编译沙箱镜像及一键构建 / 9008 烧录所需的最小引导辅助组件（离线环境亦可通过命令行参数显式指定本地文件）。

---

## 7. 致谢

- 感谢阿加犀工程师**陈工**在项目早期尚未取得犀牛派 X1 实机时，远程协助完成 X1 真机兼容性测试。
- 感谢**阿加犀**提供犀牛派 X1（`RhinoPi-X1`）开发板用于本项目的本地实机测试与验证。

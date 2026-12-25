# AGENTS.md — DevKit 工作区规范与存放准则

本文件定义 AI Agent 在 `DevKit` 工作区开展 `fv01`（QCS6490）与 `fv04`（QCS8550，原生覆盖 FV04 与犀牛派 X1 `RhinoPi-X1`）开发、调试与文档维护时必须遵守的**目录存放逻辑、架构约束、实机安全红线与环境规程**。工作区提示词规则文件仅保留本 `AGENTS.md`（请勿新建重复的 `AGENT.md` 或 `CLAUDE.md`）。

---

## 1. 目录存放逻辑与文件路由表

任何新建、提取或生成的文件，必须严格按以下职责归位，**严禁在工作区根目录散落脚本、日志或镜像，严禁在各源码子目录散落 `.md` 文档，严禁将过程研发报告或调试日志提交进 Git 仓库**：

| 目录 | 准入内容（放什么） | 禁入红线（严禁放什么） | Git 策略 |
| :--- | :--- | :--- | :---: |
| `docs/` | **全仓文档中心**：入口 `README.md`、`hardware-reference.md` 硬件参考手册、`{fv01,fv04}/` 板级使用指南、`modules/` 各工程模块构建与工具指南 | 过程验收报告、阶段状态流水账、调试日志、源码或二进制文件 | 追踪 |
| `boards/` | 入口 `README.md`；`<board>.yaml` 板级连接与镜像打包参数配置 | 二级散落文档、源码、二进制文件 | 追踪 |
| `kernel/` | 入口 `README.md`；`linux/`（主线多平台内核 Git 仓）；`vendor-ref/`（只读下游参考树） | 闭源固件二进制、宿主机打包脚本、临时 `.img`、二级散落文档 | 追踪 `README.md`，忽略子仓工作树 |
| `firmware/` | 入口 `README.md`；`manifests/`（固件 SHA-256 清单、原厂 DTBO 符号隔离表及 `9008/<board>/` 纯文本 GPT 布局与 Firehose XML 模板）；提取产物输出至 `staging/<board>/` | 宿主机提取脚本（应放 `tools/firmware/`）；`gpt_*.bin` 等二进制分区表（应由脚本动态合成）；未经清单记录的随机手工改包；禁止将 `staging/` 二进制提交进顶层 Git | 追踪 `README.md` 与清单，忽略 `staging/` |
| `uefi/` | 入口 `README.md`；`u-boot/`（保留入口 `README.md`，子仓检出至 `u-boot/src/`）；`extlinux/` 启动菜单模板；`tfa-optee/` FV01 EL2 配套补丁；`project-mu/` Project Mu UEFI 离线草案（待实机实现验证） | 宿主机构建与封装脚本（应放 `tools/bootimg/`）；编译中间目录 `Build/`、已证伪实验代码、原厂闭源 `.efi` 二进制、成品 `.img` | 追踪配置/补丁，忽略 `u-boot/src/` |
| `rootfs/` | 入口 `README.md`；`common/`（`overlay-base/` 共用运行策略、`userspace-src/` 板端开源用户态源码与补丁）；`board-packages/<board>/`（单板专属运行配置与守护脚本） | 宿主机构建与安装工具（应放 `tools/rootfs/`）；大体积 `.deb` 缓存、闭源 QAIRT SDK 全量压缩包或生成的 `rootfs.img` | 追踪 `README.md`、板端脚本、补丁与配置 |
| `tools/` | 入口 `README.md`；跨板可复用定型工具：`bootimg/` 引导器构建与镜像封装、`firmware/` 固件提取与拓扑合成、`rootfs/` 根文件系统装机、脱敏安装与试用 `initramfs` 构建、`release/` 定型产物归档、9008 刷机包组装校验与烧录、`audit/` 分区备份与静态校验、`target/` 串口与硬件自检脚本（须通过参数或 `boards/*.yaml` 解耦板型） | 一次性二分排障脚本（应放 `scratch/`） | 追踪 |
| `release/` | 入口 `README.md`；由 `tools/release/` 生成的 `<board>/{kernel,bootloader,packages}/` 固定目录结构，本地归档已验证黄金镜像与 `SHA256SUMS.txt`（对外分发走 GitHub Releases） | 未经验证的候选测试镜像、手工随机命名的版本子目录、源码补丁副本或二级散落文档 | 仅追踪 `README.md`，其余忽略 |
| `resources/` | 入口 `README.md`；`shared/` 公共资料；`<board>/{baseline-dumps,docs,roms,recovery}/` 只读原厂运行态基线快照、离线手册、刷机包、Firehose programmer 与实机原始分区备份 | **只读保护区**：严禁直接修改或覆盖其中的原厂包与实机分区备份 | 仅追踪 `README.md`，其余忽略 |
| `scratch/` | 入口 `README.md`；**一切过程与临时产物**：`<board>/{probes,logs,images}/`（一次性探测脚本、串口/dmesg 日志、候选镜像）及 `reports/`（过程测试与验收报告） | 不可再生的唯一正式源码或救砖备份（定型后须提炼合入主工程域与 `docs/`） | 仅追踪 `README.md`，其余忽略 |

### 文档编写与文件流转四步闭环
1. **仓库文档定位**：根目录保留入口 `README.md` 与本 `AGENTS.md`，**每个一级目录下均保留一份入口 `README.md`（说明本目录内容与快速用法）**，详细手册统一维护在 `docs/` 下（二级及更深源码子目录不再散落 `.md` 文档），一律采用**平实清晰的「使用指南 / 参考手册」形式**；过程性的阶段状态汇报与测试验收报告一律放入 `scratch/reports/`，不进入版本库。
2. **排障期**：所有临时代码、实时串口流日志、二分试错镜像与测试报告一律写入 `scratch/`。
3. **收敛期**：验证通过后，立即将驱动/DTS/配置合入 `kernel/`、`firmware/`、`uefi/` 或 `rootfs/`，通用脚本脱敏后晋升至 `tools/`，并将新增功能的操作用法同步更新至 `docs/` 对应指南。
4. **清理期**：通过 `tools/release/stage_board_release.py` 将黄金镜像归入 `release/<board>/` 固定目录并自动生成 `SHA256SUMS.txt` 后，主动清理（或提示用户清理）`scratch/<board>/` 下的大体积临时镜像与原始日志，释放本地磁盘空间。

---

## 2. 四大工程域代码与架构规范

1. **主线内核维护准则（`kernel/linux/`）**：
   - 严格遵循主线 Linux `arch/arm64` Multiplatform 单仓多板规范：`fv01`（`kodiak.dtsi`）与 `fv04`（`sm8550.dtsi`）共处同一主线分支，共享底板修复提交。
   - **设备树**：必须使用基于主线 `.dtsi` 的符号化 `#include` 与 `&label` 引用（同源底板共性节点抽入 `qcom-fv-common.dtsi`），禁止新增 `dtc` 反编译的裸十六进制 `phandle` 扁平大文件。
   - **配置与构建**：使用 `arch/arm64/configs/` 下的 `qcom_fv_defconfig` 基线与配置片段（`fv01.config` / `fv04.config` / `debug.config` / `uefi.config`），所有树外驱动转正入树配齐 `Kconfig`/`Makefile`；严禁在内核仓库中提交闭源固件或硬编码本地 `CONFIG_EXTRA_FIRMWARE_DIR` 绝对路径。
   - **Windows 文件系统防呆**：若在 Windows NTFS 下直接检出完整 Linux 内核或 U-Boot 工作树，克隆/解压前必须先对空目录开启大小写敏感（`fsutil.exe file setCaseSensitiveInfo <dir> enable`），并附加 `-c core.autocrlf=false -c core.symlinks=false` 检出（WSL2 构建时在隔离临时目录内展开符号链接）。
2. **机制与策略分离（Kernel vs Rootfs）**：
   - 内核只暴露标准硬件机制（LED sysfs、PWM cooling device、NVMe/Swap、USB ConfigFS）；诸如开机指示灯状态、按需桌面启停、自定义温控阈值、Swap/`sysctl` 调优、ADB/USB 守护等运行策略，**双板完全通用的部分统一放入 `rootfs/common/overlay-base/`，仅与特定 SoC/板型强绑定的差异化配置放入 `rootfs/board-packages/<board>/`**（禁止跨板重复拷贝相同单元）。

---

## 3. 实机安全红线与硬件调试规程

1. **禁止擅自刷写分区与保护单板校准数据（最高红线）**：
   - 测试任何新内核或新 UEFI 镜像时，**默认仅允许使用 `fastboot boot <img_path>` 临时启动**。未经用户当次明确指令，**严禁执行 `fastboot flash`、`dd` 写分区或 9008 EDL 烧录**。
   - 组装或修改 9008 刷机包（`assemble_9008_package.py` / `firmware/manifests/9008/`）时，`persist`、`factory`、`cdt`、`ddr`、`modemst*`、`fsg`、`secdata` 等单板校准与身份分区必须保持 `filename=""` 留空，**严禁打包覆写单板出厂校准数据**；调用 `flash_9008.py` 实机烧录前须先执行 `--dry-run` 校验。
2. **持久化改造前置备份与免 9008 原则**：
   - 在首次对任一开发板执行底层持久化变更前，必须核实 `resources/<board>/recovery/` 已存在该设备完整的 GPT 与关键分区原始备份，并先给出含完整回退路径的分步计划；方案设计应具备软件自愈/回退能力，避免依赖手动短接进入 9008 模式。
3. **跨板隔离核验**：
   - 执行 `fastboot`、`adb`、SSH 或串口指令前，先核对 `boards/<board>.yaml` 中的设备序列号、端口与镜像格式（FV01 原厂为 Legacy `v0`，FV04 原厂 Ubuntu 为 Boot `v2`、Android 为 GKI `v4 + vendor_boot`），严禁跨板混用镜像或 Firehose programmer。
4. **调试通道与测试效率**：
   - 开发板系统在线时，优先使用 **SSH 或 ADB** 进行交互、传输和长耗时编译；**串口**主要用于 Bootloader 交互、崩溃现场与早期启动捕获。
   - 后台监控串口时，将原始流静默写入 `scratch/<board>/logs/`，不要持续刷屏终端占用宿主机资源。
   - 测试同一交换芯片（DSA `swp*`）下的等效物理网口时，仅抽测单个代表性网口即可，避免无意义的重复遍历测试。

---

## 4. 构建环境与 Git 卫生

- **编译环境优先级**：开发板在线时优先在板端原生 `aarch64` 环境编译依赖与测试程序；板端不便或编译 UEFI 时，使用宿主机独立隔离的 WSL2 工作目录（如 `/var/tmp/devkit-work/`）与独立 Python `venv`，严禁修改 WSL 全局系统环境，构建完产物回拷后立即清理 `Build/` 等大型中间目录。
- **宿主机 Python 隔离**：Windows 侧所有脚本一律使用 `.\.venv\Scripts\python.exe` 执行，新增依赖同步更新至 `requirements.txt`，严禁污染宿主机全局 Python。
- **命令超时保护与进度监控**：所有外部网络、解包、跨机传输与构建命令必须显式配置硬超时（如 PowerShell `WaitForExit(<ms>)` 或 Linux `timeout <sec>s`），严禁无超时阻塞；当命令转入后台任务运行时，必须同步配合 `schedule` 定时器（绑定 `TimerCondition`）主动巡检进度，避免长时间静默干等。
- **换行符规范**：顶层仓库通过 `.gitattributes`（`* text=auto eol=lf`）强制文本文件换行符，顶层与子项目 Git 仓库均保持 `core.autocrlf=false`，确保同步至开发板、WSL 或 9008 工具链的 `.sh`、`.patch`、`.dts`、`.xml`、`grub.cfg` 严格维持 `LF` 换行。

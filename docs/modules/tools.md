# 宿主机打包审计与板端调试工具指南 (`tools/`)

仓库 [`../../tools/`](../../tools/) 目录存放跨模块、跨板复用的**分区备份与静态校验工具（`audit/`）、引导器构建与镜像封装器（`bootimg/`）、固件提取与拓扑生成工具（`firmware/`）、根文件系统装机与脱敏工具（`rootfs/`）、定型产物归档工具（`release/`）以及宿主机串口控制与实机全量验收套件（`target/`）**，统一通过 `--board {fv01,fv04}`（其中 `fv04` 原生支持 FV04 与犀牛派 X1 `RhinoPi-X1`）或读取 [`../../boards/`](../../boards/) 下的板级 YAML 解耦硬件差异。

宿主机侧可运行纯标准库脚本 [`../../tools/setup_env.py`](../../tools/setup_env.py) 一键初始化根目录 `.venv`、检查宿主机工具链（`git` / `adb` / `fastboot` / QPST）、自动开启 Windows NTFS 大小写敏感并检出 `kernel/linux` 与 `uefi/u-boot/src` 子仓。

附加 `--prepare-board` 时，脚本会在在线开发板的 `/var/tmp/devkit-buildroot` 下建立**与板端主系统完全隔离且持久保留的 Ubuntu 26.04 编译沙箱**（遇到原厂 Qualcomm Linux 等 `/var/tmp` 为 `tmpfs` 或根分区可用空间小于 `16 GiB` 的系统时，自动切换至 `/overlay/devkit-buildroot` 或 `/data/devkit-buildroot` 并重挂载为 `rw,exec,suid,dev`）。沙箱镜像按「`--buildroot-archive` 显式路径/URL → 本地 `release/shared/` 或 `resources/shared/` → GitHub Releases 预构建包 `devkit-buildroot-ubuntu26.04-arm64.tar.gz` → 官方 `ubuntu-base` + `apt-get`」顺序解析，使用预构建包时即使开发板未联网也能直接部署并开始编译；全程不修改开发板原有的 `/`、`apt/dpkg` 数据库或系统库，每次命令执行完毕仅卸载 `/proc`、`/sys`、`/dev` 临时挂载点，沙箱目录保留复用（仅在显式传入 `--clean-board-buildroot` 时删除）：

```powershell
# 只读检查宿主机环境与板端隔离沙箱状态
python tools/setup_env.py --check-only --prepare-board

# 一键完成宿主机 .venv 初始化、子仓检出与板端 /var/tmp/devkit-buildroot 隔离编译沙箱部署（宿主机可显式指定 --proxy 7890 / 192.168.1.10:7890 / socks5h://127.0.0.1:10808 / none）
python tools/setup_env.py --prepare-board

# 将板端已就绪的隔离编译沙箱脱敏打包导出至 release/shared/devkit-buildroot-ubuntu26.04-arm64.tar.gz（附带 manifest 与 SHA256SUMS.txt，可直接上传 GitHub Releases）
.\.venv\Scripts\python.exe tools\setup_env.py --skip-venv --skip-kernel-repo --skip-uboot-repo --export-buildroot
```

---

## 1. 目录结构

- `tools/setup_env.py`：一键初始化宿主机 `.venv`、Git `LF` 配置、Windows NTFS 大小写敏感子仓检出及在线开发板 `/var/tmp/devkit-buildroot` 持久化隔离编译沙箱工具（支持 `--check-only` 只读审计）；
- `tools/audit/`：
  - `backup_board.py`：通过单根 USB ADB（`--adb`）或 SSH（`--host`）从运行中的开发板流式只读备份全量底层引导分区（含 `320 MiB` `modem_a/b`、`dtbo_a/b`、`logfs`、`devcfg_a/b` 等）与全盘主备 GPT，自动做前后二次读取 SHA-256 校验；
  - `aidlux_license.py`：双板通用（`--board {fv01,fv04}`）原厂 AidLux 激活授权只读检查（`--check`）、按单板序列号独立归档备份（`--backup`，输出至 `resources/<board>/recovery/aidlux-license-<serial>/`）及刷回原厂 AidLux 系统后的一键核验恢复工具（`--restore`）；
  - `prepare_firehose_recovery.py`：从原厂刷机包提取 Firehose programmer（`prog_firehose_*.elf` / `xbl_s_devprg_*.melf`）并核对 `rawprogram*.xml` 与实机 GPT 扇区几何一致性；
  - `validate_board_port.py`：双板通用（`--board {fv01,fv04}`）离线校验设备树保留内存覆盖、外设绑定、固件完备性及原厂 `dtbo_a` `fdtoverlay` 符号隔离叠加。
- `tools/bootimg/`：
  - `build_uboot.sh`：双板统一（`--board {fv01,fv04}`）开源 U-Boot `2026.10` 隔离构建、PIE 头补丁及启动镜像/MBNv7 封装脚本（详细说明见 [`bootloader.md`](bootloader.md)）；
  - `pack_legacy_boot.py`：Android Legacy `v0` 启动镜像封装器（支持主线 `--dtb` 自动隔离原厂 DTBO 符号，以及 `--preserve-base-dtbs` 保留原厂尾部 DTB 封装二级引导器）；
  - `pack_android_boot_v2.py`：Android Boot `v2` 启动镜像封装器（支持未压缩或 `--gzip-kernel` 内核及原厂 ABL DTBO 符号隔离）；
  - `pack_mbn_v7.py`：高通 MBNv7（Hash Table Segment v7）64 位 ELF 容器封装器；
  - `audit_boot_payloads.py`：`boot.img`（`v0..v4`）、`vendor_boot.img`、`Image.gz` 与内嵌 FDT 结构静态解析检查工具。
- `tools/firmware/`（详细说明见 [`firmware.md`](firmware.md)）：
  - `stage_board_firmware.py`：双板统一（`--board {fv01,fv04}`）全量私有固件只读提取、PIL 合并与 `board-2.bin` 合成工具，支持 `--adb`（单根 USB 线免密提取）、`--host`（SSH 流式提取）与 `--from-backup`（本地备份离线重建）；
  - `build_audioreach_tplg.py`：Qualcomm AudioReach 音频拓扑构建工具（扩展注入 `SECONDARY_MI2S_RX` HDMI 音频后端）。
- `tools/rootfs/`（详细说明见 [`rootfs.md`](rootfs.md)）：
  - `provision_ubuntu2604_chroot.sh`：双板统一（`--board {fv01,fv04}`）Ubuntu 26.04 LTS GNOME Wayland `chroot` 自动化装机脚本；
  - `oem_prepare_rootfs.py`：离线根文件系统机器标识、无线凭据与缓存脱敏清理工具（`--root <dir> --board {auto,fv01,fv04}`）；
  - `install_mainline_support.sh`：FV04 原厂 `5.15` 与主线内核共存兼容支持包安装与卸载脚本（`--board fv04 --check|--install|--uninstall`）；
  - `install_full_adb.py`：在板端 `/var/tmp/devkit-buildroot` 临时 `overlayfs` 层内编译安装完整版 `adb`（`android-tools 37.0.1`，开启内置 Rust `adbmdns` 无线自动发现与 TLS 自动重连，自包含安装至 `/usr/local/lib/adb-full` 与 `/usr/local/bin/adb`，不触碰宿主机 `apt/dpkg`、系统 `/usr/bin/adb` 及板载 USB Gadget `adbd.service`；支持板端直跑与宿主机 `--adb` / `--host` + `--proxy` 预拉取推送）；
  - `install_native_steam.py`：零 Snap 原生 ARM64 Steam（`steam_client_publicbeta_linuxarm64`）+ `FEX-Emu` + `fex-mesa` 多架构 Guest RootFS 按需一键安装、容器冒烟自检与干净卸载工具（支持板端直跑与宿主机 `--adb` / `--host` + `--proxy` 预拉取推送）；
  - `build_fex_turnip.sh` / `manage_fex_turnip.py`：面向 FEX Guest RootFS 的 `x86_64` Turnip 补丁驱动容器构建脚本（配套 `fex-turnip.Dockerfile`、`fex-turnip-x86_64.cross`）及板端安装、状态核验与回滚管理工具；
  - `steam_headless_display.py` / `steam_link_wayland.py`：GNOME Wayland 无实体屏按需 `1920×1080@60` 虚拟显示器用户服务管理脚本及 FV04 Steam Link PipeWire SHM 采集串流入口安装工具；
  - `build_loop_trial_initramfs.sh`：双板通用（`--board {fv01,fv04}`）零刷写 Loop 镜像试跑 `initramfs` 构建脚本。
- `tools/release/`（目录规范见 [`../../release/README.md`](../../release/README.md)）：
  - `build_9008_bundle.py`：双板通用（`--board {fv01,fv04}`）端到端一键 9008 刷机包总控构建工具，若 `resources/<board>/recovery/` 尚无实机分区备份会自动先调用 `backup_board.py` 完成只读备份，且每次连接在线开发板时均会自动检测是否存有原厂 AidLux 栈与激活证书（若存在则按序列号归档至 `resources/<board>/recovery/aidlux-license-<serial>/` 并在构建开始与结束摘要处打印恢复命令），随后在在线开发板的 `/var/tmp/devkit-buildroot` 持久化隔离沙箱内完成主线内核编译、开源 U-Boot 编译、缺失基础用户态 `.deb`（`qcom-va-driver` 与定制版 `resources`，运行在临时 `overlayfs` 层不污染持久沙箱；`release/<board>/packages/` 中的 `ungoogled-chromium` 归档包默认不装，仅在显式传入 `--install-ungoogled-chromium` 时打入）自动现编、Ubuntu 26.04 `ext4` 根分区装机脱敏与 `e2fsck` 校验，按 `SEEK_DATA` 仅回传实际已分配区间后归档更新 `release/<board>/` 并组装校验 6-LUN 9008 刷机包（支持 `--dry-run` 与 `--skip-*` 分阶段复用）；
  - `stage_board_release.py`：双板通用定型产物归档工具，按 `release/<board>/{kernel,bootloader,packages}/` 固定结构归位构建产物、联动校验 `.dtb` 并自动生成 `SHA256SUMS.txt`；
  - `assemble_9008_package.py`：双板通用 9008 初始刷机包组装与离线校验工具，基于 `firmware/manifests/9008/<board>/` 纯文本清单合成 GPT、从实机备份（`*_a.bin` / `logfs.bin`）直接裁切提取全量底层分区镜像、按清单锁定的 SHA-256 自动从本地 `release/shared/` 或 GitHub Releases 获取 9008 签名 RAM 编程器（`xbl_s_devprg_ns.melf` / `prog_firehose_ddr.elf`，也支持 `--programmer` 离线覆盖，无需下载解压多 GB 原厂 ROM 目录）、按块分配位图切分 `ext4` 根分区并保护全部单板校准分区；
  - `flash_9008.py`：双板通用 9008（Sahara + Firehose）命令行烧录与 UFS 3.1 `Provision` 工具（支持独立随包分发；包内 `rawprogram*.xml` 保持全部单板校准分区留空保护，6-LUN 整包刷写时脚本默认动态清零 `ddr` 分区前 5 扇区 20 KiB 触发 XBL 重新训练内存以适配不同批次颗粒与跨固件迁移，也可传入 `--keep-ddr-training` 保留原训练缓存，`--system-only` 模式默认不触碰 `ddr`）。
- `tools/target/`：
  - `serial_capture.py` / `serial_control.py` / `serial_upload.py`：单进程独占串口日志捕获与原子队列命令注入、SysRq 触发及小文件 Base64 校验传输套件；
  - `verify_debug_stress.py`：双板通用（`--board {fv01,fv04}`）全外设功能验收与 Docker 并发烤机压力测试脚本；
  - `hw-checks/`：GPU（Freedreno GLES 3.1 / Turnip Vulkan / OpenCL）与 Hexagon HTP 最小算子自检源码及 ADB 远程执行包装器 `run_accelerator_checks.py`。

---

## 2. 原厂分区备份、AidLux 授权归档与移植静态校验（`tools/audit/`）

在对开发板执行首次底层持久化变更前，通过单线 USB ADB（或 `--host` SSH）从运行中的开发板流式只读备份全量底层分区与全盘 GPT（不对目标块设备做任何写操作）：

```powershell
.\.venv\Scripts\python.exe tools\audit\backup_board.py `
  --board fv04 `
  --adb

# 若板上运行原厂 AidLux 系统，单独只读核查或按序列号归档根分区内的激活凭证（build_9008_bundle.py 会自动调用）；刷回原厂系统后传 --restore 恢复永久授权
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --check
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --backup
.\.venv\Scripts\python.exe tools\audit\aidlux_license.py --board fv04 --restore
```

从 `resources/<board>/roms/` 下的原厂刷机包提取 Firehose programmer 并与备份 GPT 交叉核对分区扇区范围：

```powershell
.\.venv\Scripts\python.exe tools\audit\prepare_firehose_recovery.py `
  --board fv01 `
  --backup-dir resources/fv01/recovery/device-backup
```

在打包或 `fastboot boot` 实机测试前，离线校验编译生成的设备树、保留内存 XPU 安全覆盖、`firmware/staging/<board>/` 固件完备性及原厂 `dtbo_a` `fdtoverlay` 符号隔离效果：

```powershell
.\.venv\Scripts\python.exe tools\audit\validate_board_port.py `
  --board fv01 `
  --dtb scratch/fv01/images/qcs6490-fv01.dtb `
  --run-fdtoverlay

.\.venv\Scripts\python.exe tools\audit\validate_board_port.py `
  --board fv04 `
  --dtb scratch/fv04/images/qcs8550-fv04.dtb `
  --run-fdtoverlay
```

---

## 3. 启动镜像与 MBNv7 封装工具（`tools/bootimg/`）

### 3.1 封装 FV01 启动镜像（Android Legacy Boot `v0`）

将编译生成的 `Image` 与 `qcs6490-fv01.dtb` 封装为 FV01 原厂 `abl_a` 可引导的 `gzip Image + appended DTB` Legacy `v0` 镜像（自动校验 511 字节 `cmdline` 上限并隔离原厂 DTBO 冲突符号）：

```powershell
.\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py `
  --board fv01 `
  --kernel kernel/linux/out/fv01/arch/arm64/boot/Image `
  --dtb kernel/linux/out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01.dtb `
  --cmdline "earlycon=qcom_geni,0x994000 console=ttyMSM0,115200n8 root=PARTUUID=<rootfs-partuuid> rootwait rw" `
  --output scratch/fv01/images/boot-fv01-test.img `
  --manifest scratch/fv01/images/boot-fv01-test.manifest.json
```

### 3.2 封装 FV04 启动镜像（Android Boot `v2`）

默认自动读取 [`../../boards/fv04.yaml`](../../boards/fv04.yaml) 的头部地址与完整 `default_cmdline`（含 `scsi_mod.scan=sync`、`pcie_aspm=off pcie_port_pm=off`、`skip_initramfs` 等参数，无需手写截断版 `--cmdline` 或传入原厂 `--base-boot`）：

- **面向开源 U-Boot `fastboot boot` 临时引导或 9008 包 `boot.img`**（追加 `--no-abl-quarantine --gzip-kernel` 满足 U-Boot 2 MiB 对齐槽位）：
  ```powershell
  .\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
    --board fv04 `
    --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
    --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
    --no-abl-quarantine `
    --gzip-kernel `
    --output scratch/fv04/images/boot-fv04-ufs.img
  ```
- **面向原厂 `abl_a` `fastboot boot` 临时引导**（默认读取 `firmware/manifests/fv04-abl-dtbo-symbol-map.json` 隔离四套原厂包的 `1,970` 个 `dtbo_a` 符号）：
  ```powershell
  .\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
    --board fv04 `
    --gzip-kernel `
    --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
    --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
    --output scratch/fv04/images/boot-fv04-abl.img
  ```

### 3.3 封装高通 MBNv7 镜像与解析现有启动镜像

```powershell
# 将 64 位 ELF（如 U-Boot 或 EL2 Stub）封装为高通 MBNv7 镜像
.\.venv\Scripts\python.exe tools\bootimg\pack_mbn_v7.py `
  --input build/payload.elf `
  --output build/payload.mbn `
  --sw-id 0x09

# 静态解析任意 boot.img / vendor_boot.img 的头部参数与内嵌 FDT 列表
.\.venv\Scripts\python.exe tools\bootimg\audit_boot_payloads.py scratch/fv04/images/boot-fv04-ufs.img
```

### 3.4 定型产物归档与哈希清单生成（`tools/release/stage_board_release.py`）

候选镜像完成实机验收后，统一使用 `stage_board_release.py` 归入 `release/<board>/{kernel,bootloader,packages}/` 固定目录树并自动生成 `SHA256SUMS.txt`：

```powershell
# 自动收集 kernel/linux/out/<board> 与 scratch/<board>/images 下的最新构建产物并校验归档
.\.venv\Scripts\python.exe tools\release\stage_board_release.py --board fv04 --from-build

# 或显式指定待归档产物（归档新 DTB 时默认自动运行 validate_board_port.py 静态检查）
.\.venv\Scripts\python.exe tools\release\stage_board_release.py `
  --board fv04 `
  --kernel scratch/fv04/images/boot-fv04-7.3.1-ufs.img kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
  --bootloader scratch/fv04/images/u-boot-fv04-uefi.mbn
```

### 3.5 端到端一键构建与组装 9008 刷机包（`build_9008_bundle.py` / `assemble_9008_package.py` / `flash_9008.py`）

当开发板通过 USB ADB 或 SSH 在线时（兼容原厂 Ubuntu、原厂 Qualcomm Linux `LE` 及主线 Ubuntu，宿主机侧脚本均按 POSIX / BusyBox 参数规范编写），可使用 [`../../tools/release/build_9008_bundle.py`](../../tools/release/build_9008_bundle.py) 一键串行完成「板载固件提取 → 板端持久化隔离沙箱（默认 `/var/tmp/devkit-buildroot`，`/var/tmp` 为 `tmpfs` 或小于 `16 GiB` 时自动回退至 `/overlay/devkit-buildroot`）内编译主线内核与开源引导固件栈（FV04 编译开源 U-Boot 2026.10；FV01 现场从源码编译 TF-A v2.15 `bl2.mbn`/`bl31.bin`、OP-TEE v4.11 `tee-raw.bin` 与 U-Boot 2026.10 并封装 `fip.elf`）→ 隔离沙箱内从零构建、脱敏并通过 `resize2fs` 离线收缩紧凑型自动扩容 Ubuntu 26.04 `ext4` 根分区（首启由 `x-systemd.growfs` 自动在线扩满目标板真实 `LUN 0` 容量；仅按 `SEEK_DATA` 拉取实际已分配区间，板端沙箱持久保留不自动删除）→ 归档更新 `release/<board>/` → 组装并通过离线校验的 6-LUN 9008 刷机包」。

脚本默认开启**自动断点续跑与输入指纹校验（`--resume`）**：内核、U-Boot 与用户态 `.deb` 每完成一阶段即落盘归档至 `release/<board>/`，板端源码目录按 Git 树指纹免重复推送，且板端 `/var/tmp/devkit-buildroot-cache/` 持久保留 `ubuntu-base`、APT `.deb` 包缓存（装机结束在生成最终镜像前自动卸载，不占根分区空间）、`google-chrome` 安装包及用户态源码仓库。中途因网络抖动或手动中断退出后，直接以原参数重新运行即可从中断阶段继续（强制全量重编可传 `--no-resume` 或 `--force-rebuild`；也可通过 `--skip-firmware`、`--skip-kernel`、`--skip-uboot`、`--skip-rootfs` 跳过指定阶段）。

宿主机侧 `setup_env.py` 与 `build_9008_bundle.py` 同时支持通过 `--proxy <[协议://][地址:]端口|none>`（如 `--proxy 7890`、`--proxy 192.168.1.10:7890`、`--proxy socks5h://127.0.0.1:10808` 或强制直连 `--proxy none`）配合 `--proxy-mode {auto,force,off}`（默认 `auto`），在启动阶段对各目标域名**逐个串行**检测直连与代理的可达性、延迟和吞吐率，为每个域名独立选定直连或代理（国内镜像直连正常时不消耗代理流量），并通过环境变量传递给子脚本 `stage_board_firmware.py`、`assemble_9008_package.py` 以及离线板卡的 `adb reverse` 临时桥接通道复用；GitHub Releases 大文件下载与子仓克隆均支持断点续传：

```powershell
# 0. 离线预检并打印完整的 6 阶段执行计划（不改动任何文件或硬件；自动检测 resources/shared/qairt/ 下的 QAIRT SDK）
.\.venv\Scripts\python.exe tools\release\build_9008_bundle.py --board fv04 --dry-run

# 1. 通过 USB ADB 一键从源码完整构建并产出 FV04 9008 刷机包
#    - 若运行前已将高通 QAIRT SDK（<版本号>/ 目录或 .zip/.tar* 压缩包）放入 resources/shared/qairt/，脚本会自动发现并预置至
#      镜像内 /opt/qcom/aistack/qairt/<版本号>（多版本并存时自动选取最高版本；也可通过 --qairt-src 指定外部路径，或传 --no-qairt 跳过）
.\.venv\Scripts\python.exe tools\release\build_9008_bundle.py `
  --board fv04 `
  --install-google-chrome `
  --clean-temp-rootfs
```

若已单独准备好脱敏 `ext4` 根分区镜像，也可直接调用 `assemble_9008_package.py` 结合 [`../../firmware/manifests/9008/`](../../firmware/manifests/9008/) 下的双板纯文本 XML/GPT 清单组装 6-LUN Firehose 9008 刷机包（直接从 `resources/<board>/recovery/device-backup-*` 下的 `*_a.bin` / `logfs.bin` 原始分区备份自动裁切提取全部底层固件，并按 `gpt-layout.json` 锁定的 SHA-256 自动从本地 `release/shared/` 或 GitHub Releases 获取签名 RAM 编程器 `xbl_s_devprg_ns.melf` / `prog_firehose_ddr.elf`，离线环境也可通过 `--programmer` 显式指定；默认通过 `--coalesce-gap-blocks 256` 将不超过 `1 MiB` 的相邻空闲块间隙全零填充合并；所有校准/身份分区自动强制 `filename=""`，模拟 Firehose `patch0..5.xml` 校验主备 GPT CRC32，并在 FV04 上自动校验 `devcfg.mbn` 的 40-pin QUPv3 总线权限表）：

```powershell
# 2. 仅依靠实机分区备份单独组装完整 9008 刷机包（编程器自动从 release/shared/ 或 GitHub Releases 校验获取）
.\.venv\Scripts\python.exe tools\release\assemble_9008_package.py `
  --board fv04 `
  --rootfs-img scratch/fv04/images/fv04-ubuntu2604.ext4 `
  --firmware-source resources/fv04/recovery/<device-backup-dir> `
  --out-dir scratch/fv04/images/FV04_OpenFW_Ubuntu2604_9008

# 3. 对任意已有 9008 刷机包单独运行离线安全、边界与 GPT 补丁仿真审计
.\.venv\Scripts\python.exe tools\release\assemble_9008_package.py `
  --board fv04 `
  --verify-only scratch/fv04/images/FV04_OpenFW_Ubuntu2604_9008

# 4. 烧录前先执行 dry-run 核验，确认设备与备份无误后再执行 9008 烧录（整包刷写默认触发 DDR 重训练；支持 --auto-edl / --provision / --system-only / --keep-ddr-training）
.\.venv\Scripts\python.exe tools\release\flash_9008.py `
  --board fv04 `
  --pkg-dir scratch/fv04/images/FV04_OpenFW_Ubuntu2604_9008 `
  --dry-run

.\.venv\Scripts\python.exe tools\release\flash_9008.py `
  --board fv04 `
  --pkg-dir scratch/fv04/images/FV04_OpenFW_Ubuntu2604_9008
```

---

## 4. 板端全外设与并发压力测试（`tools/target/verify_debug_stress.py`）

可在运行主线内核的 FV01 或 FV04 开发板上直接执行，或在宿主机侧通过 USB ADB 直接调用（Windows 下自动识别并推送至板端通过独立 `systemd-run` 单元运行、支持 USB 瞬时重连自动续读日志，Linux/macOS 宿主机附加 `--adb`；自动涵盖存储、DSA 千兆网口、Wi-Fi/蓝牙、GPU/NPU/VPU、音频、温控、看门狗、虚拟化与 Docker 容器并发测试；当系统已安装 `/opt/qcom/aistack/qairt/<版本号>` 时，自动一并执行 QNN 与 SNPE 的 Hexagon HTP NPU 硬件单元测试及容器 NPU 直通测试）：

```powershell
# 宿主机通过 USB ADB 直接触发 FV04 全板子系统 + Docker 并发烤机验收
.\.venv\Scripts\python.exe tools\target\verify_debug_stress.py --board fv04 --duration 60 --allow-production-kernel
```

```bash
# 或在开发板本机终端直接执行（生产内核附加 --allow-production-kernel；未插 M.2 NVMe 时自动识别空槽位，强制要求已插 NVMe 可附加 --require-nvme）
sudo python3 tools/target/verify_debug_stress.py --board fv04 --duration 300 --allow-production-kernel

# FV01 全板子系统验收
sudo python3 tools/target/verify_debug_stress.py --board fv01 --duration 300 --allow-production-kernel
```

---

## 5. 调试串口守护与受控命令注入（`serial_capture.py` / `serial_control.py`）

串口同一时刻只能由单个进程打开。先在后台启动 `serial_capture.py` 独占串口（可通过 `--port` 指定端口，或在 `boards/<board>.yaml` 的 `connection_defaults.uart_port` 中预设）并将原始流写入 `scratch/<board>/logs/`，再通过队列文件安全注入命令：

```powershell
# 1. 启动持续串口日志捕获并开启写入队列 (--allow-tx)
.\.venv\Scripts\python.exe tools\target\serial_capture.py `
  scratch/fv01/logs/uart-session.binlog 0 `
  --board fv01 `
  --port COM6 `
  --allow-tx

# 2. 如需密码登录，可在当前终端环境变量设置 DEVKIT_SERIAL_PASSWORD，再发送登录或远程命令
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog --board fv01 login
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog --board fv01 command "uname -a; systemctl is-system-running" --login
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog sysrq h
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog --board fv01 reboot-bootloader

# 3. 无网络/USB 时按 512 字节 Base64 分块上传小文件（自动核对远端 SHA-256）
.\.venv\Scripts\python.exe tools\target\serial_upload.py --log scratch/fv01/logs/uart-session.binlog <local-src> <remote-dst>
```

> **提示**：板端 Gunyah 轻量级虚拟机监视器源码已归入用户态源码目录 [`../../rootfs/common/userspace-src/gunyah-vmm/`](../../rootfs/common/userspace-src/gunyah-vmm/)，编译与运行方法见 [`rootfs.md`](rootfs.md)。

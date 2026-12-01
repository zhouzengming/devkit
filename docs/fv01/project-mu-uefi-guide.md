# FV01 (`QCS6490`) Project Mu UEFI 与 ACPI 引导指南（待实现）

> **当前状态：待实现（尚未在 FV01 实机开发验证）**
>
> 本指南对应的 [`../../uefi/project-mu/Platforms/AidLux/Fv01Pkg/`](../../uefi/project-mu/Platforms/AidLux/Fv01Pkg/) 平台包、ACPI 表与 GRUB2 启动盘菜单模板（[`../../uefi/project-mu/grub.cfg`](../../uefi/project-mu/grub.cfg)）目前**仅完成了基于原厂固件解包的离线静态准备，尚未在 FV01 实体开发板上开展实机联调与启动验证**。
>
> FV01 日常主线 Linux 与 Ubuntu 26.04 LTS 引导请直接使用已完成实机验证的 **开源 `TF-A + OP-TEE + U-Boot 2026.10`（原生 EL2 `/dev/kvm`）路线**（详见 [`usage-guide.md`](usage-guide.md)）；本文档保留作为后续推进标准 EDK2 UEFI + ACPI 6.4 桌面引导时的设计参考与联调步骤草案。

---

## 1. 离线设计方案与预设适配要点

`Fv01Pkg` 基于 `Mu-Silicium` (`KodiakPkg`) 针对 FV01 (`V02.07` 底包基线) 进行离线静态构建设计，目标封装为原厂 `abl_a` 可内存引导的 Android Legacy `v0` 二级链式 UEFI 镜像：

1. **8 GiB 物理内存映射规划（`MemoryMap.h`）**：
   - 依据原厂 QHEE Hypervisor 的三段可用物理内存划分（`0x80000000..0xB9300000`、`0xC0000000..0x180000000`、`0x180000000..0x280000000`）与 `0xB9300000..0xC0000000` 保护挖空区编写。
   - 预设固件装载基址为 `FD_BASE = 0x9FD00000`（`2 MiB`），并对 `no-map` 受保护区间（`HYP`、`PIL Reserved`、`TZ Removed`、`Guest VM` 等）配置 `HobOnlyNoCacheSetting`，后续实机调试时需重点核验是否存在未覆盖的 Stage-2 保护页。
2. **HDMI 与串口双端控制台设计**：
   - **HDMI 输出（`1920×1080`）**：计划复用一阶段 XBL `DisplayDxe` 初始化的 `LT9611` 连续扫描帧缓冲（`0xE1000000`，`36 MiB`），由开源 `SimpleFbDxe` 注册 `EFI_GRAPHICS_OUTPUT_PROTOCOL`（GOP）与 ACPI `BGRT`。
   - **打包约束**：封装 Legacy `v0` 镜像时需使用 [`../../tools/bootimg/pack_legacy_boot.py`](../../tools/bootimg/pack_legacy_boot.py) 传入 `--base-boot <boot_a.bin> --preserve-base-dtbs --preserve-header-id`，保留原厂 `boot_a` 尾部的 base DTB（内含 `/reserved-memory/splash_region` 节点），避免原厂 `abl_a` 跳转前关闭显示电源域。
   - **调试串口（`0x00994000`）**：由 `Fv01GeniSerialPortLib` 配合 `SerialDxe` + `TerminalDxe` 驱动，实机首次启动需通过串口确认 FIFO 收发与热键响应。
3. **原厂 DXE 模块筛选方案（用于 `full` / `full-acpi` 模式）**：
   - 计划从本机同源 `V02.07` `xbl_a` 提取 `UFSDxe`、`SdccDxe`、`UsbPwrCtrlDxe`、`UsbConfigDxe`、`XhciPciEmulationDxe`、`XhciDxe`、`PmicDxeLa` 等存储与 USB 驱动（`AcpiTableDxe` 排在 `UsbConfigDxe` 之前以满足 `DEPEX` 依赖）。
   - **排除列表**：剔除可能触碰 TrustZone 保护区或手机专属硬件的 `SPI`、`GpiDxe`、`FeatureEnablerDxe`、`SoftSKUDxe`、`MinidumpTADxe`、`QcomWDogDxe`、`QcomCharger*` 与 `VerifiedBootDxe`。
4. **ACPI 6.4 静态表草案（`AcpiTables/`）**：
   - 包含 `FACP`、`DSDT`、`SSDT`、`APIC`、`GTDT`、`PPTT`、`SPCR`、`DBG2` 与 `IORT`（映射 APSS SMMUv2 `0x15000000` 至 `UFS0`、`URS0`、`XHC1`、`SDC2`），已通过离线 `acpiexec` 语法加载检查，待实机验证 Linux ACPI 枚举。
5. **返回 Fastboot 辅助应用（`RebootToFastboot.c`）**：
   - 设计通过 `EFI_QCOM_PMIC_PON_PROTOCOL` 向 SPMI SDAM `0x7148` 写入 `0x04` 并执行冷复位返回 Fastboot，待实机核验协议调用行为。

---

## 2. 离线构建步骤（Linux / WSL2）

1. 在隔离的 Linux / WSL2 目录中拉取 [`Mu-Silicium`](https://github.com/Project-Silicium/Mu-Silicium) 仓库并配置 `aarch64` Clang/GCC 交叉工具链与 Python 虚拟环境；
2. 将 [`../../uefi/project-mu/Platforms/AidLux/Fv01Pkg/`](../../uefi/project-mu/Platforms/AidLux/Fv01Pkg/) 软链接或复制到 `Mu-Silicium/Platforms/AidLux/Fv01Pkg/`（若构建 `-m 1` / `-m 2` 模式，需从本机 `xbl_a` 提取并按上节规则筛选 `.efi` 模块放入 `Binaries/fv01/`）；
3. 构建三种模式并通过 [`../../tools/bootimg/pack_legacy_boot.py`](../../tools/bootimg/pack_legacy_boot.py)（传入 `--base-boot resources/fv01/recovery/device-backup/boot_a.bin --preserve-base-dtbs --preserve-header-id`）封装为 Legacy `v0` 候选镜像输出至 `scratch/fv01/images/`：
   - `uefi-fv01-minimal.img`（`-m 0`）：纯开源最小镜像（不含原厂闭源 DXE），用于实机首轮验证串口、HDMI 帧缓冲与内置 UEFI Shell；
   - `uefi-fv01-full.img`（`-m 1`）：加入 UFS / USB / microSD 驱动，默认传递设备树（DTB）；
   - `uefi-fv01-full-acpi.img`（`-m 2`）：加入存储与 USB 驱动，默认发布 ACPI 6.4 表。

---

## 3. 后续实机联调与外部 ESP 启动盘准备（零刷写内存引导）

> **安全要求**：后续开展实机验证时，须在保留原厂 `abl_a` 的前提下**全程仅使用 `fastboot boot` 从内存加载候选镜像**，切勿直接刷写任何引导分区。

### 3.1 FAT32 外部 ESP 启动盘目录结构

将 U 盘或 microSD/TF 卡格式化为 **GPT 分区表 + FAT32 文件系统** 后，按以下结构放置引导器与开启 `uefi.config` 编译的 `EFI_STUB` 测试内核（菜单模板见 [`../../uefi/project-mu/grub.cfg`](../../uefi/project-mu/grub.cfg)）：

```text
<FAT32 分区根目录>/
├── EFI/
│   ├── BOOT/
│   │   └── BOOTAA64.EFI              # 独立全模块版 ARM64 GRUB2 (预设同步输出至 HDMI 与调试串口)
│   └── TOOLS/
│       ├── Shell.efi                 # 内置 acpiview / bcfg / map 的 EDK2 UEFI Shell
│       └── RebootToFastboot.efi      # 写入 PMIC SDAM 0x7148 = 0x04 重启进入 Fastboot (待实机验证)
└── boot/
    ├── vmlinuz-fv01-uefi.efi         # 开启 EFI_STUB + ACPI 6.4 + DTB + SimpleDRM 的测试内核
    ├── dtbs/
    │   └── qcs6490-fv01.dtb          # 主线编译设备树
    └── grub/
        └── grub.cfg                  # 双控制台 GRUB2 测试菜单模板
```

> 引导内核时如需挂载 UFS 根文件系统，可在 GRUB 界面按 `e` 在 `linux` 行末尾追加 `root=PARTUUID=<根分区PARTUUID>`。

### 3.2 分步上板验证顺序

连接调试串口（`115200 8N1`）后，按由简到繁的顺序分阶段加载验证：

```powershell
# 第 1 阶段：先验证无闭源 DXE 的最小镜像能否正常输出串口与 HDMI 画面并进入内置 Shell
fastboot boot scratch/fv01/images/uefi-fv01-minimal.img

# 第 2 阶段：最小镜像通过后，再验证 UFS / USB / microSD 枚举与 RebootToFastboot 功能
fastboot boot scratch/fv01/images/uefi-fv01-full.img

# 第 3 阶段：最后验证 ACPI 6.4 表发布（Shell 内运行 acpiview -l）及纯 ACPI 内核引导
fastboot boot scratch/fv01/images/uefi-fv01-full-acpi.img
```

预设的开机 3 秒热键定义（待实机验证）：
- **`[ESC]` / `[F2]`**：进入 `Boot Manager` 菜单；
- **`[S]`**：进入内置 `UEFI Shell`；
- **`[F]`**：运行 `RebootToFastboot` 返回 Fastboot；
- **`[Enter]`**：立即引导默认启动项。

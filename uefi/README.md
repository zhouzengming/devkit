# 开源引导加载器与 UEFI 目录 (`uefi/`)

本目录作为双板共用的 **开源 U-Boot `2026.10` 子仓检出目录**（[`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)，分支 `qcom-fv/2026.10`），并集中维护根分区 `/boot/extlinux/extlinux.conf` 启动菜单模板、FV01 原生 EL2 配套 `TF-A` / `OP-TEE` 补丁及一份待实机验证的 FV01 Project Mu UEFI 离线草案。

---

## 1. 目录结构

```text
uefi/
├── u-boot/                        # U-Boot 子仓目录（保留 u-boot/README.md，源码检出至 u-boot/src/）
├── extlinux/                      # 根分区 /boot/extlinux/extlinux.conf 启动菜单模板（均含 .bak 回退启动项）
│   ├── fv01.conf                  # FV01 原生 EL2 (/dev/kvm) 主线内核与 .bak 回退菜单模板
│   └── fv04.conf                  # FV04 UFS 主线内核与 .bak 回退启动菜单模板
├── tfa-optee/                     # FV01 原生 EL2 路线配套的上游 Trusted Firmware-A 与 OP-TEE 补丁
│   ├── tfa-kodiak-fv01-disable-eud.patch
│   └── optee-kodiak-lpass-fv01-usb_eud.patch
└── project-mu/                    # 【待实现 / 尚未在 FV01 实机验证】EDK2 Project Mu + ACPI 6.4 离线草案隔离区
    ├── grub.cfg                   # 外部 FAT32 启动盘 GRUB2 菜单模板
    └── Platforms/AidLux/Fv01Pkg/  # 基于 Mu-Silicium (KodiakPkg) 的平台包源码草案
```

---

## 2. 快速使用方法

### 第 1 步：首次检出双板融合 U-Boot 仓库

详见 [`u-boot/README.md`](u-boot/README.md)：

- **在 Linux / WSL2 或开发板原生 `aarch64` 环境中**：
  ```bash
  git clone -b qcom-fv/2026.10 https://github.com/zhouzengming/u-boot.git uefi/u-boot/src
  ```
- **在 Windows NTFS 文件系统中**（克隆前先对空目录开启大小写敏感）：
  ```powershell
  New-Item -ItemType Directory -Force uefi\u-boot\src | Out-Null
  fsutil.exe file setCaseSensitiveInfo "$PWD\uefi\u-boot\src" enable
  git -c core.autocrlf=false -c core.symlinks=false clone -b qcom-fv/2026.10 https://github.com/zhouzengming/u-boot.git uefi/u-boot/src
  ```

### 第 2 步：构建双板开源 U-Boot 镜像（开发板原生环境 / Linux / WSL2）

统一构建与镜像封装脚本位于 [`../tools/bootimg/build_uboot.sh`](../tools/bootimg/build_uboot.sh)：

```bash
# 构建 FV04 内存链式引导镜像 (.img) 与原生 uefi_a 镜像 (.mbn) -> scratch/fv04/images/
bash tools/bootimg/build_uboot.sh --board fv04

# 构建 FV01 原生 EL2 U-Boot 载荷 -> scratch/fv01/images/
# （若同时设置 TFA_SRC 与 OPTEE_SRC，将一并编译合成 bl2.mbn 与 fip.elf）
bash tools/bootimg/build_uboot.sh --board fv01
```

也可直接在 `uefi/u-boot/src` 源码树中按与 `kernel/linux` 一致的 Kbuild 配置片段方式编译（x86_64 交叉编译时追加 `CROSS_COMPILE=aarch64-linux-gnu-`）：

```bash
cd uefi/u-boot/src
make O=out/fv01 qcom_fv_defconfig fv01.config && make O=out/fv01 -j$(nproc)
make O=out/fv04-chainload qcom_fv_defconfig fv04.config && make O=out/fv04-chainload -j$(nproc)
make O=out/fv04-uefi qcom_fv_defconfig fv04.config uefi-mbn.config && make O=out/fv04-uefi -j$(nproc) && make O=out/fv04-uefi u-boot.mbn
```

> **安全提醒**：测试新构建的引导镜像时，请先使用 `fastboot boot` 在内存中零刷写验证；完成 [`../tools/audit/backup_board.py`](../tools/audit/backup_board.py) 全盘备份后再按单板指南做持久化部署。

---

## 3. 详细说明

完整的 U-Boot 子仓配置架构、FV01 `TF-A + OP-TEE + U-Boot` 合成步骤与 Project Mu 离线草案说明请参阅 [`../docs/modules/bootloader.md`](../docs/modules/bootloader.md) 与 [`../docs/fv01/project-mu-uefi-guide.md`](../docs/fv01/project-mu-uefi-guide.md)。

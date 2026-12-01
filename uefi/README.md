# 开源引导加载器与 UEFI 源码目录 (`uefi/`)

本目录维护 FV01 (`QCS6490`) 与 FV04 (`QCS8550`) 的**上游开源 U-Boot `2026.10` 适配源码与补丁、`/boot/extlinux/extlinux.conf` 启动菜单模板、构建脚本，以及一份待实机开发验证的 FV01 Project Mu UEFI (`Fv01Pkg`) 离线草案**。

---

## 1. 目录内容

```text
uefi/
├── u-boot/
│   ├── fv01/                      # FV01 开源 TF-A + OP-TEE + U-Boot 2026.10 (原生 EL2 /dev/kvm) 补丁、DTS 与配置片段
│   └── fv04/                      # FV04 开源 U-Boot 2026.10 移植源码 (DTS、chainload/uefi 双 defconfig、eUSB2 驱动与补丁)
├── esp-grub/
│   ├── fv01/                      # FV01 U-Boot extlinux.conf 引导菜单模板（及待实机验证的 UEFI grub.cfg 模板）
│   └── fv04/                      # FV04 U-Boot extlinux.conf 引导菜单模板（含主内核与 .bak 回退菜单项）
├── scripts/
│   ├── build_fv04_uboot.sh        # 在隔离目录一键构建 FV04 内存链式 (.img) 与原生 uefi_a (.mbn) 双形态 U-Boot 镜像
│   └── build_fv04_el2_stub.sh     # 编译并调用 tools/bootimg/pack_mbn_v7.py 封装 FV04 EL2 汇编研究镜像
├── el2-stub/fv04/                 # FV04 hyp_a (sw_id=0x15) 最小 EL2 透传汇编研究代码（量产融合芯片禁刷，见下）
└── Platforms/AidLux/Fv01Pkg/      # 【待实现 / 尚未在 FV01 实机开发验证】基于 Mu-Silicium 的 Project Mu UEFI 与 ACPI 6.4 离线草案
```

---

## 2. 快速使用方法

### 构建与测试 FV04 开源 U-Boot `2026.10`（Linux / WSL2）

```bash
# 1. 在隔离工作目录准备上游 U-Boot 基准源码
mkdir -p /var/tmp/devkit-work/fv04-uboot
git clone https://source.denx.de/u-boot/custodians/u-boot-snapdragon.git /var/tmp/devkit-work/fv04-uboot/u-boot
git -C /var/tmp/devkit-work/fv04-uboot/u-boot checkout 331595c5af3baf383c482b24538ce2a717be5e49

# 2. 一键构建链式测试镜像与 uefi_a MBNv7 镜像（输出至 scratch/fv04/images/）
UBOOT_SRC=/var/tmp/devkit-work/fv04-uboot/u-boot bash uefi/scripts/build_fv04_uboot.sh
```

构建完成后，**先使用 `fastboot boot scratch/fv04/images/u-boot-fv04-chainload.img` 在内存中零刷写验证**；确认无误且已完成 [`../tools/audit/backup_board.py`](../tools/audit/backup_board.py) 全盘备份后，再按板级指南部署 `u-boot-fv04-uefi.mbn`。

> **安全提醒**：
> 1. **FV04 `el2-stub`**：量产 QCS8550 芯片硬件信任根（TME-L）对 `hyp_a` 强制校验高通根证书签名，**严禁在量产板上将 `qcs8550-el2-stub.mbn` 刷入 `hyp_a`**（硬件虚拟化请直接使用主线 `/dev/gunyah`）。
> 2. **FV01 `Platforms/AidLux/Fv01Pkg/`**：当前处于**待实现（尚未在 FV01 实机开发验证）**阶段，FV01 日常引导请使用已验证的 `u-boot/fv01/` 开源 EL2 路线。

---

## 3. 详细说明

完整的引导器构建依赖、FV01 `TF-A + OP-TEE + U-Boot` 合成步骤与 Project Mu 离线草案说明请参阅 [`../docs/modules/bootloader.md`](../docs/modules/bootloader.md) 与 [`../docs/fv01/project-mu-uefi-guide.md`](../docs/fv01/project-mu-uefi-guide.md)。

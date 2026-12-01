# 开源引导加载器与 UEFI 构建指南 (`uefi/`)

仓库 [`../../uefi/`](../../uefi/) 目录维护 FV01 (`QCS6490`) 与 FV04 (`QCS8550`) 的引导加载器移植源码、补丁、启动菜单模板与打包脚本。当前两款开发板的实机生产引导均采用 **上游开源 U-Boot (`openfw`)**，同时保留一份**待实机开发验证的 FV01 Project Mu UEFI (`Fv01Pkg`) 离线草案**。

---

## 1. 目录结构

- `uefi/u-boot/fv01/`：FV01 (`QCS6490`) 开源 `TF-A + OP-TEE + U-Boot 2026.10`（原生 EL2 `/dev/kvm`）适配补丁、设备树（`dts/qcs6490-fv01.dts`）与配置片段（`configs/uboot-fv01-extra.cfg`）。
- `uefi/u-boot/fv04/`：FV04 (`QCS8550`) 开源 `U-Boot 2026.10` 移植源码与补丁（设备树 `dts/qcs8550-fv04.dts`、环境变量 `board/fv04.env`、内存链式 `chainload` 与原生 `uefi_a` MBN v7 双 `defconfig`、PM8550B eUSB2 Repeater 驱动、TrustZone `PAS_ID = 19` QUPv3 固件预载及 UFS HS-G4 / USB 时钟补丁）。
- `uefi/esp-grub/{fv01,fv04}/`：双板 U-Boot `/boot/extlinux/extlinux.conf` 引导菜单模板（及 FV01 待验证的 UEFI `grub.cfg` 模板）。
- `uefi/scripts/`：FV04 U-Boot 一键构建脚本 `build_fv04_uboot.sh` 与 EL2 Stub 构建脚本 `build_fv04_el2_stub.sh`（底层调用通用封装工具 [`../../tools/bootimg/pack_mbn_v7.py`](../../tools/bootimg/pack_mbn_v7.py)）。
- `uefi/Platforms/AidLux/Fv01Pkg/`：**（待实现 / 尚未在 FV01 实机验证）** 基于 `Mu-Silicium` (`KodiakPkg`) 的 Project Mu UEFI 离线平台包草案（详见 [`../fv01/project-mu-uefi-guide.md`](../fv01/project-mu-uefi-guide.md)）。
- `uefi/el2-stub/fv04/`：FV04 `hyp_a` (`sw_id = 0x15`) 最小 AArch64 EL2 透传汇编研究代码（仅适用于未启用硬件根证书强制验签的工程样片，量产芯片切勿刷入，见下文第 4 节）。

---

## 2. 构建 FV04 开源 U-Boot `2026.10`（Linux / WSL2）

1. 在隔离工作目录准备上游 U-Boot 源码并检出基准提交（需安装 `gcc-aarch64-linux-gnu`、`bison`、`flex`、`swig`、`python3-pyelftools`、`gnutls-bin`）：
   ```bash
   mkdir -p /var/tmp/devkit-work/fv04-uboot
   git clone https://source.denx.de/u-boot/custodians/u-boot-snapdragon.git /var/tmp/devkit-work/fv04-uboot/u-boot
   git -C /var/tmp/devkit-work/fv04-uboot/u-boot checkout 331595c5af3baf383c482b24538ce2a717be5e49
   ```
2. 在仓库根目录执行构建脚本：
   ```bash
   UBOOT_SRC=/var/tmp/devkit-work/fv04-uboot/u-boot \
   OUT_DIR=$PWD/scratch/fv04/images \
   bash uefi/scripts/build_fv04_uboot.sh
   ```
   构建输出包含两份镜像：
   - `u-boot-fv04-chainload.img`：Android Boot `v2` 格式，可在不修改任何分区的情况下通过 `fastboot boot scratch/fv04/images/u-boot-fv04-chainload.img` 在内存中链式引导验证；
   - `u-boot-fv04-uefi.mbn`：MBN v7 格式（装载基址 `0xa7000000`），用于在完成全盘备份后写入 `uefi_a` 分区实现原生引导（读取根分区 `/boot/extlinux/extlinux.conf`）。

---

## 3. 构建 FV01 引导固件

- **开源 EL2 `/dev/kvm` 路线（实机推荐）**：使用 `uefi/u-boot/fv01/patches/` 下的补丁分别应用至上游 Trusted Firmware-A、OP-TEE OS 与 U-Boot `2026.10`，合成 `bl2.mbn`（对应 `tz_a`）与 `fip.elf`（包含 `BL31 + OP-TEE + U-Boot`，对应 `uefi_a`）。完整的分区调整与部署步骤见 [`../fv01/usage-guide.md`](../fv01/usage-guide.md)。
- **Project Mu EDK2 UEFI 路线（待实现 / 尚未实机验证）**：离线构建方法与后续上板测试计划见 [`../fv01/project-mu-uefi-guide.md`](../fv01/project-mu-uefi-guide.md)。

---

## 4. MBN v7 打包与 FV04 `hyp_a` 硬件验签约束

### 4.1 封装 MBN v7 镜像（`tools/bootimg/pack_mbn_v7.py`）

在未熔断 OEM Secure Boot 的软件槽位（如 `sw_id = 0x09` `APPSBL/uefi_a`）上，可使用通用封装脚本将 64 位 ELF 打包为无签名 MBN v7 镜像：

```powershell
.\.venv\Scripts\python.exe tools\bootimg\pack_mbn_v7.py --input build/payload.elf --output build/payload.mbn --sw-id 0x09
```

### 4.2 FV04 `el2-stub` 使用限制说明

`uefi/el2-stub/fv04/`（可通过 `bash uefi/scripts/build_fv04_el2_stub.sh` 编译生成 `scratch/fv04/images/qcs8550-el2-stub.mbn`）实现了 `QSEE -> EL2h -> 0xa7000000` 冷启动握手与 `+0xf8` 从核唤醒跳板。

> **切勿在量产 FV04 开发板上将 `qcs8550-el2-stub.mbn` 刷入 `hyp_a` 分区！**
> 量产 QCS8550 芯片内的 RISC-V `TME-L` 硬件信任根对 `hyp_a`（`sw_id = 0x15`）等 10 个底层固件强制校验高通 `SRoT Root CA 6` 根证书签名（不受 `OEM Secure Boot = Off` 影响）。刷入未获高通根证书签名的 `hyp_a` 会导致 `SBL1` 阶段验签失败并进入 `9008` 模式。在量产 FV04 上请保持原厂 `hyp_a` 不动，直接通过主线 `/dev/gunyah` 接口使用硬件虚拟化（参见 [`../fv04/usage-guide.md`](../fv04/usage-guide.md)）。

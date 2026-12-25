# 开源引导加载器与 UEFI 构建指南 (`uefi/`)

仓库 [`../../uefi/`](../../uefi/) 目录采用与 `kernel/` 一致的**单仓多板架构**：FV01 (`QCS6490`) 与 FV04 / 犀牛派 X1 (`QCS8550`) 共用的上游开源 U-Boot `2026.10` 统一维护在独立子仓 [`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)（默认分支 `qcom-fv/2026.10`，基于 `qualcomm-linux/u-boot` `qcom-next-v2026.10-20261115`），并在本目录配套维护 `/boot/extlinux/extlinux.conf` 模板、FV01 `TF-A` / `OP-TEE` 补丁以及一份待实机验证的 FV01 Project Mu UEFI 离线草案；统一构建与镜像封装脚本位于 [`../../tools/bootimg/build_uboot.sh`](../../tools/bootimg/build_uboot.sh)。

---

## 1. 目录与子仓结构

- `uefi/u-boot/`（仅追踪 [`README.md`](../../uefi/u-boot/README.md)，子仓工作树检出至 `uefi/u-boot/src/` 并由 `.gitignore` 忽略）：维护 [`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)（`qcom-fv/2026.10`），内部按标准主线目录组织双板支持：
  - 公共基础配置：`configs/qcom_fv_defconfig`（基于 `qcom_defconfig`，统一开启 `18d1:d00d` USB Fastboot、`sysboot`、`CONFIG_SYS_FDT_PAD=0x10000` 64 KiB FDT 动态叠加预留空间、`CONFIG_SYS_CBSIZE=2048` 完整内核命令行宏展开缓冲、PSCI 复位与 Android Boot 镜像支持）；
  - 板级配置片段：`board/qualcomm/fv01.config`、`board/qualcomm/fv04.config`、`board/qualcomm/uefi-mbn.config`；
  - 板级环境与设备树：`board/qualcomm/{fv01,fv04}.env`（含 `fdt_high=0xffffffff` 保障 `fastboot boot` FDT 重定位安全）、`dts/upstream/src/arm64/qcom/{qcs6490-fv01,qcs8550-fv04}.dts`、`arch/arm/dts/qcs6490-fv01-u-boot.dtsi`；
  - 子系统驱动与平台适配：
    - **内存、出厂校准与多板型识别**：SMEM `402` 可用 RAM 分区表动态解析、64 位保留内存映射保护与 SMEM `603`（`SMEM_DDR_INFO_ID`）颗粒类型/通道/最高频率导出（`dram.c`/`mem_map.c`/`board.c`）；`factory` 出厂校准分区只读解析（`sn.txt`/`phoneSN.txt`/`lanmac.txt`/`wifimac.txt`/`btmac.txt`/`board.txt`/`model.txt`，缺失 MAC 时按 SoC 身份哈希派生本地管理单播 MAC）并向设备树注入 `local-mac-address`、`local-bd-address` 与 `/chosen/qcom,{msm-id,board-id,ddr-*}`（`board.c`/`of_fixup.c`）；按 SMEM `socinfo` + `CDT` `board_id`/`subtype` 与 `factory` 板型标识动态检索 `/boot/dtb-*.dtb`、`/boot/overlays/*.dtbo` 及 FIT 多 DTB 镜像；导出 SMEM `137` 8 位小写十六进制芯片唯一 `serial#` 与动态 SMBIOS Type 1/2/3 硬件信息（`sysinfo.c`）；按 Partial Goods 屏蔽掩码动态裁剪未启用的 CPU 核心、将剩余 `/cpus/cpu-map` 核心与簇节点重新连续编号以保持 Linux 异构算力容量（`cpu_capacity`）与 EAS 能效模型完整，并同步裁剪 GICv3 `ppi-partitions`、空簇 `pmu-*`、温区、无头子系统节点及重定位越界 `ramoops`（`of_fixup.c`）；
    - **槽位引导与跨 LUN Fastboot 保护**：高通 GPT A/B 激活槽位识别、根分区 `PARTUUID` 自动定位与 `bootargs` 槽位注入（同步 FDT 与 EFI `LoadOptions`）；跨 UFS 多 LUN（`scsi 0..5`）Fastboot 分区解析与单板校准分区写保护（`fb_block.c`/`fb_getvar.c`）；
    - **底层总线与外设驱动**：FV01 EL2 SMMU 旁路（`qcom-hyp-smmu.c`）、FV04 EL1 TrustZone `PAS_ID = 19` QUPv3 固件预载（`qcom_geni.c`）、PM8550B eUSB2 中继驱动（`phy-qcom-eusb2-repeater.c`）与 SM8550 UFS HS-G4 时钟/复位适配。
- `uefi/extlinux/{fv01,fv04}.conf`：部署于目标根分区 `/boot/extlinux/extlinux.conf` 的启动菜单模板。
- `uefi/tfa-optee/`：FV01 原生 EL2（`/dev/kvm`）路线配套的上游 Trusted Firmware-A 与 OP-TEE OS 补丁。
- `tools/bootimg/build_uboot.sh`：双板统一构建与镜像封装脚本（`--board {fv01,fv04}`）。
- `uefi/project-mu/`：**（待实现 / 尚未在 FV01 实机验证）** 基于 `Mu-Silicium` (`KodiakPkg`) 的 Project Mu UEFI 离线草案与外部启动盘 `grub.cfg`（详见 [`../fv01/project-mu-uefi-guide.md`](../fv01/project-mu-uefi-guide.md)）。

---

## 2. 检出源码与一键构建（开发板原生环境 / Linux / WSL2）

1. **首次检出 `zhouzengming/u-boot` 仓库**（需安装 `gcc-aarch64-linux-gnu`、`bison`、`flex`、`swig`、`dtc`、`xxd`、`python3-pyelftools`、`python3-cryptography`）：
   ```bash
   git clone -b qcom-fv/2026.10 https://github.com/zhouzengming/u-boot.git uefi/u-boot/src
   ```
   *（若在 Windows NTFS 下检出，请先对空的 `uefi\u-boot\src` 目录执行 `fsutil.exe file setCaseSensitiveInfo "$PWD\uefi\u-boot\src" enable`，并加 `-c core.autocrlf=false -c core.symlinks=false` 克隆；`build_uboot.sh` 在 WSL2 中运行时会自动在临时目录展开符号链接并完成隔离编译。）*

2. **构建 FV04 开源 U-Boot 镜像**：
   ```bash
   bash tools/bootimg/build_uboot.sh --board fv04
   ```
   输出至 `scratch/fv04/images/`：
   - `u-boot-fv04-chainload.img`：Android Boot `v2` 格式，可通过 `fastboot boot scratch/fv04/images/u-boot-fv04-chainload.img` 在内存中零刷写链式验证；
   - `u-boot-fv04-uefi.mbn`：MBN v7 格式（装载地址 `0xa7000000`），完成全盘备份后可写入 `uefi_a` 分区实现原生引导（读取 `/boot/extlinux/extlinux.conf`）。

3. **构建 FV01 开源 EL2 引导链（`TF-A + OP-TEE + U-Boot`）**：
   - 运行 `setup_env.py --board fv01` 或 `build_9008_bundle.py --board fv01` 时，宿主机侧自动拉取上游 `qualcomm-linux/trusted-firmware-a`（标签 `qcom-next-2.15-20261117`）、`qualcomm-linux/optee_os`（标签 `qcom-next-4.11-20261116`）与公开 `sc7280/kodiak` 链接库 `libqtisec.a`（`coreboot/qc_blobs`，校验 SHA-256）至 `scratch/shared/`，并在板端隔离沙箱内打入 `uefi/tfa-optee/tfa-kodiak-fv01-disable-eud.patch` 与 `uefi/tfa-optee/optee-kodiak-lpass-fv01-usb_eud.patch`，现场原生编译产出 `bl2.mbn`（对应 `tz_a`，MBNv6 `sw_id = 0x07`）、`bl31.bin`、`tee-raw.bin` 与 `fip.elf`（对应 `uefi_a`）：
     ```bash
     bash tools/bootimg/build_uboot.sh --board fv01
     ```
   - 也可通过环境变量显式指定自定义的 `TF-A` / `OP-TEE` 本地源码目录与 `libqtisec.a` 路径：
     ```bash
     TFA_SRC=/var/tmp/devkit-work/trusted-firmware-a \
     OPTEE_SRC=/var/tmp/devkit-work/optee_os \
     QTISECLIB_PATH=/var/tmp/devkit-work/libqtisec.a \
     bash tools/bootimg/build_uboot.sh --board fv01
     ```
   完整的 FV01 分区原地扩容与回读校验步骤见 [`../fv01/usage-guide.md`](../fv01/usage-guide.md)。

---

## 3. MBN v7 封装说明与高通硬件验签边界

- **通用 MBN v7 封装**：除 U-Boot 内置 `mkmbn.py` 外，也可使用宿主机纯 Python 工具 [`../../tools/bootimg/pack_mbn_v7.py`](../../tools/bootimg/pack_mbn_v7.py) 封装无签名 MBN v7 ELF（适用于未熔断 OEM Secure Boot 的软件槽位如 `sw_id = 0x09` `uefi_a`）。
- **FV04 `hyp_a` 安全边界**：量产 QCS8550 芯片内的 `TME-L` 硬件信任根对 `hyp_a`（`sw_id = 0x15`）强制校验高通根证书签名（不受 `OEM Secure Boot = Off` 影响），**严禁向 `hyp_a` 刷入任何自编译镜像**；在 FV04 上请保持原厂 `hyp_a` 不动，直接通过主线 `/dev/gunyah` 接口使用硬件虚拟化。

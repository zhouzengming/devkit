# 开源 U-Boot 工作目录 (`uefi/u-boot/`)

本目录作为共用开源 U-Boot 源码仓（[`zhouzengming/u-boot`](https://github.com/zhouzengming/u-boot)）的本地检出目录，在同一套代码中同时维护 **FV01 (`QCS6490` / `kodiak`)** 与 **FV04 / 犀牛派 X1 (`QCS8550` / `kalama`)** 的引导支持。

---

## 1. 目录内容

```text
uefi/u-boot/
├── README.md    # 本说明文件（Git 追踪）
└── src/         # (.gitignore 忽略子仓工作树) U-Boot 仓库检出目录 (分支: qcom-fv/2026.10)
```

---

## 2. 快速使用方法

### 第 1 步：首次检出双板融合 U-Boot 仓库

- **在 Linux / WSL2 或开发板原生 `aarch64` 环境中**：
  ```bash
  git clone -b qcom-fv/2026.10 https://github.com/zhouzengming/u-boot.git uefi/u-boot/src
  ```
- **在 Windows NTFS 文件系统中**（克隆前对空目录开启大小写敏感）：
  ```powershell
  New-Item -ItemType Directory -Force uefi\u-boot\src | Out-Null
  fsutil.exe file setCaseSensitiveInfo "$PWD\uefi\u-boot\src" enable
  git -c core.autocrlf=false -c core.symlinks=false clone -b qcom-fv/2026.10 https://github.com/zhouzengming/u-boot.git uefi/u-boot/src
  ```

### 第 2 步：编译双板 U-Boot 镜像

从仓库根目录调用统一构建脚本（[`../../tools/bootimg/build_uboot.sh`](../../tools/bootimg/build_uboot.sh)，产物输出至 `scratch/<board>/images/`）：

```bash
bash tools/bootimg/build_uboot.sh --board fv01
bash tools/bootimg/build_uboot.sh --board fv04
```

也可进入 `uefi/u-boot/src` 按 Kbuild 配置片段手动编译（x86_64 交叉编译时追加 `CROSS_COMPILE=aarch64-linux-gnu-`）：

```bash
cd uefi/u-boot/src

# FV01 原生 EL2 引导 (BL33 U-Boot)
make O=out/fv01 qcom_fv_defconfig fv01.config
make O=out/fv01 -j$(nproc)

# FV04 内存链式引导 / 原生 uefi_a MBNv7 引导
make O=out/fv04-chainload qcom_fv_defconfig fv04.config
make O=out/fv04-chainload -j$(nproc)

make O=out/fv04-uefi qcom_fv_defconfig fv04.config uefi-mbn.config
make O=out/fv04-uefi -j$(nproc)
make O=out/fv04-uefi u-boot.mbn
```

---

## 3. 详细说明

完整的配置结构、FV01 `TF-A + OP-TEE + U-Boot` 合成步骤与内存安全测试方法请参阅 [`../../docs/modules/bootloader.md`](../../docs/modules/bootloader.md)。

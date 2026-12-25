# 主线 Linux 内核工作目录 (`kernel/`)

本目录作为主线多平台 Linux 内核源码仓的本地挂载位置，在同一套 `arch/arm64` 代码树中同时维护 **FV01 (`QCS6490` / `kodiak`)** 与 **FV04 / 犀牛派 X1 (`QCS8550` / `kalama`)** 的主线支持。

---

## 1. 目录内容

```text
kernel/
├── linux/       # (.gitignore 忽略子仓工作树) 主线 Linux 内核仓库检出目录 (分支: qcom-fv/7.3.1)
└── vendor-ref/  # (.gitignore 忽略、可选) 本地只读存放的原厂下游参考内核源码，不参与主线构建
```

---

## 2. 快速使用方法

### 第 1 步：首次检出主线内核仓库

- **在 Linux / WSL2 或开发板原生 `aarch64` 环境中**：
  ```bash
  git clone -b qcom-fv/7.3.1 https://github.com/zhouzengming/linux.git kernel/linux
  ```
- **在 Windows NTFS 文件系统中**（克隆前必须对空目录开启大小写敏感，防止 `xt_MARK.h` / `xt_mark.h` 等同名文件覆盖冲突）：
  ```powershell
  New-Item -ItemType Directory -Force kernel\linux | Out-Null
  fsutil.exe file setCaseSensitiveInfo "$PWD\kernel\linux" enable
  git -c core.autocrlf=false -c core.symlinks=false clone -b qcom-fv/7.3.1 https://github.com/zhouzengming/linux.git kernel/linux
  ```

### 第 2 步：配置与编译内核

在板端原生 `aarch64` 环境或 Linux / WSL2 交叉编译环境（交叉编译追加 `CROSS_COMPILE=aarch64-linux-gnu-`）中执行：

```bash
cd kernel/linux

# 编译 FV01 (QCS6490) 内核、设备树 (.dtb / .dtbo) 与模块
make ARCH=arm64 O=out/fv01 qcom_fv_defconfig fv01.config
make ARCH=arm64 O=out/fv01 -j$(nproc) Image dtbs modules

# 编译 FV04 (QCS8550) 内核、设备树与模块（或使用 bindeb-pkg 生成 .deb 安装包）
make ARCH=arm64 O=out/fv04 qcom_fv_defconfig fv04.config
make ARCH=arm64 O=out/fv04 -j$(nproc) Image dtbs modules
```

编译完成后，可使用 [`../tools/bootimg/`](../tools/bootimg/) 封装 `boot.img` 并通过 `fastboot boot` 在内存中无损验证，或部署至开源 U-Boot 读取的 `/boot/` 目录。

---

## 3. 详细说明

源码树内的公共设备树（`qcom-fv-common.dtsi`）、Kbuild 配置片段与板载驱动路径索引请参阅 [`../docs/modules/kernel.md`](../docs/modules/kernel.md)。

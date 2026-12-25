# 主线 Linux 内核检出与构建指南 (`kernel/`)

仓库 `kernel/` 目录遵循 **主线 Linux `arch/arm64` Multiplatform 单仓多板维护规范**，在同一代码分支中统一维护 FV01 (`QCS6490` / `sc7280`) 与 FV04 / 犀牛派 X1 (`QCS8550` / `sm8550`) 的主线内核支持。

---

## 1. 目录分工

- `kernel/linux/`：（顶层 `.gitignore` 忽略子仓工作树）主线 Linux 内核 Git 仓库，远端为 [`https://github.com/zhouzengming/linux`](https://github.com/zhouzengming/linux)，默认开发分支为 `qcom-fv/7.3.1`。
- `kernel/vendor-ref/`：（本地可选、只读）原厂下游内核参考树（如 `msm-5.4`、`qcs8550-5.15`），仅用于寄存器与上电时序对照，不参与任何主线构建。

---

## 2. 首次克隆与源码树初始化

由于 Linux 内核源码中存在大小写同名头文件（如 `xt_MARK.h` 与 `xt_mark.h`），不同宿主系统按以下方式检出 `kernel/linux`：

### 在 Linux / WSL2 或开发板原生环境检出

```bash
git clone -b qcom-fv/7.3.1 https://github.com/zhouzengming/linux.git kernel/linux
```

### 在 Windows NTFS 文件系统下检出

克隆前必须先创建空的 `kernel\linux` 目录并开启 NTFS 目录级大小写敏感属性：

```powershell
New-Item -ItemType Directory -Force kernel\linux | Out-Null
fsutil.exe file setCaseSensitiveInfo "$PWD\kernel\linux" enable
git -c core.autocrlf=false -c core.symlinks=false clone -b qcom-fv/7.3.1 https://github.com/zhouzengming/linux.git kernel/linux
```

---

## 3. 标准构建命令

在 **开发板原生 `aarch64` 环境** 或 **Linux / WSL2 交叉编译环境**（交叉编译时追加 `CROSS_COMPILE=aarch64-linux-gnu-`）中执行：

```bash
cd kernel/linux

# 1. 构建 FV01 (QCS6490) 内核、设备树、扩展叠加层 (.dtbo) 与模块
make ARCH=arm64 O=out/fv01 qcom_fv_defconfig fv01.config
make ARCH=arm64 O=out/fv01 -j$(nproc) Image dtbs modules

# 2. 构建 FV04 (QCS8550) 内核、设备树与模块
make ARCH=arm64 O=out/fv04 qcom_fv_defconfig fv04.config
make ARCH=arm64 O=out/fv04 -j$(nproc) Image dtbs modules

# （可选）直接生成 Debian 内核安装包 (.deb)
make ARCH=arm64 O=out/fv04 -j$(nproc) bindeb-pkg

# 3. 叠加 UEFI / ACPI 双模引导支持（待实现：配套 FV01 Project Mu 离线草案，尚未实机验证）
make ARCH=arm64 O=out/fv01-uefi qcom_fv_defconfig fv01.config uefi.config
make ARCH=arm64 O=out/fv01-uefi -j$(nproc) Image dtbs modules
```

主要构建产物路径：
- **FV01**：`out/fv01/arch/arm64/boot/Image`、`out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01.dtb`（原厂 ABL 模式）、`out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01-el2.dtb`（叠加 `kodiak-el2.dtbo` 的开源 EL2 `/dev/kvm` U-Boot 模式，以及 `fv01-*.dtso` 对应的 `.dtbo`）
- **FV04**：`out/fv04/arch/arm64/boot/Image`、`out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb`（及 `fv04-can-mcp2517fd.dtbo`）

---

## 4. 封装启动镜像与部署

编译得到 `Image` 与 `.dtb` 后：
- 若开发板已切换至开源 U-Boot（读取 `/boot/extlinux/extlinux.conf`），将 `Image`、`.dtb` 与 `modules_install` 产物部署至根分区 `/boot/` 与 `/lib/modules/<uname -r>/`（双板启动菜单模板均已预置 `.bak` 备用内核回退启动项）；
- 若需在不改动任何分区的前提下通过 `fastboot boot` 在内存中临时验证新内核，请参见 [`tools.md`](tools.md) 使用 `pack_legacy_boot.py`（FV01）或 `pack_android_boot_v2.py`（FV04）打包 `boot.img`。

---

## 5. 关键源码树内路径索引（`qcom-fv/7.3.1`）

- **公共与板级设备树**：
  - `arch/arm64/boot/dts/qcom/qcom-fv-common.dtsi`
  - `arch/arm64/boot/dts/qcom/qcs6490-fv01.dts`、`fv01-{memory,regulators}.dtsi` 及 `fv01-*.dtso` 扩展叠加层
  - `arch/arm64/boot/dts/qcom/qcs8550-fv04.dts`、`fv04-{memory,regulators}.dtsi` 及 `fv04-can-mcp2517fd.dtso` 扩展叠加层
- **配置基线与片段**：
  - `arch/arm64/configs/qcom_fv_defconfig`
  - `arch/arm64/configs/{fv01.config, fv04.config, debug.config, uefi.config}`
- **入树的板载外设与虚拟化驱动**：
  - `drivers/net/ethernet/toshiba/tc956x/`（`CONFIG_TC956X_NET`）
  - `drivers/hwmon/fv01-fan.c`（`CONFIG_FV01_FAN`）
  - `drivers/pci/pwrctrl/fv01_m2_pwr.c`（`CONFIG_PCI_PWRCTRL_FV01_M2`）
  - `drivers/regulator/fv01_pcie_power.c`（`CONFIG_REGULATOR_FV01_PCIE_POWER`）
  - `drivers/media/i2c/fv01-lt6911c.c`（`CONFIG_VIDEO_FV01_LT6911C`，双板 `LT6911C` HDMI-IN 桥接驱动：无信号低功耗待机、上电自动向 Shadow SRAM 装载 256 字节高刷 EDID，以及窄水平消隐时序下的自适应 MIPI `byte_clk` 与行缓存读取延迟补偿，支持 `3840×2160@30Hz`、`2560×1440@60Hz`、`1920×1080@120/100/75/60Hz` 与 `1280×720@120/100/60Hz` 满幅输入）
  - `drivers/soc/qcom/fv01_hh_wdt.c`（`CONFIG_FV01_HH_WDT`）
  - `drivers/power/reset/fv01-warm-reset.c`（双板热复位标志、FV04 非运输模式软关机与免短接 USB EDL）
  - `drivers/virt/gunyah/` 与 `drivers/mailbox/gunyah-msgq.c`（`CONFIG_GUNYAH`，FV04 `/dev/gunyah` 虚拟化栈）
  - `drivers/media/platform/qcom/iris/`（`CONFIG_VIDEO_QCOM_IRIS`，FV04 Iris VPU3x 硬件编解码：支持 HEVC `Main10` 10-bit `P010` / `QC10C` 编码、`HEVC Tier` 控制及下电/卸载中断同步保护）

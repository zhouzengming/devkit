# 本地定型镜像归档目录 (`release/`)

本目录用于在宿主机本地归档**已完成实机验收的定型二进制镜像与统一校验清单**，目录结构由 [`../tools/release/stage_board_release.py`](../tools/release/stage_board_release.py) 按固定规范自动生成（除本 `README.md` 外，目录内二进制产物均由 `.gitignore` 忽略）。

---

## 1. 固定目录结构

`shared` 跨板公共资产与 `fv01`、`fv04` 单板产物统一采用固定归档结构：

```text
release/
├── shared/                            # 跨板与 GitHub Releases 公共发布资产（脚本缺失时自动从 GitHub Releases 下载并校验 SHA-256）
│   ├── devkit-buildroot-ubuntu26.04-arm64.tar.gz
│   ├── devkit-buildroot-ubuntu26.04-arm64.manifest.json
│   ├── fv01-openfw-el2-bootchain.tar.gz  # FV01 (QCS6490) OpenFW EL2 底层 12 项闭源芯片引导固件与 libqtisec.a 链接库归档
│   ├── prog_firehose_ddr.elf          # FV01 (QCS6490) 9008 Sahara/Firehose 签名编程器
│   ├── xbl_s_devprg_ns.melf           # FV04 (QCS8550) 9008 Sahara/Firehose 签名编程器
│   └── SHA256SUMS.txt
├── fv01/                              # FV01 (QCS6490) 定型产物
│   ├── kernel/                        # Image*、*.dtb、boot*.img、*.manifest.json 及 overlays/*.dtbo
│   ├── bootloader/                    # 板端源码现编开源 EL2 引导链产物（bl2.mbn / bl31.bin / tee-raw.bin / fip.elf）
│   ├── packages/                      # 板端定制 .deb 软件包（qcom-va-driver、resources、ungoogled-chromium 等）
│   └── SHA256SUMS.txt                 # 脚本自动生成的统一 SHA-256 校验清单
└── fv04/                              # FV04 / 犀牛派 X1 (QCS8550) 定型产物
    ├── kernel/                        # Image*、*.dtb、boot*.img、*.manifest.json 及 overlays/*.dtbo
    ├── bootloader/                    # 开源 U-Boot 2026.10 产物（u-boot-fv04-{uefi.mbn,chainload.img}）
    ├── packages/                      # 板端定制 .deb 软件包（qcom-va-driver、resources、ungoogled-chromium 等）
    └── SHA256SUMS.txt                 # 脚本自动生成的统一 SHA-256 校验清单
```

---

## 2. 归档生成与校验方法

使用 [`../tools/release/stage_board_release.py`](../tools/release/stage_board_release.py) 收集单板构建产物，或使用 [`../tools/setup_env.py`](../tools/setup_env.py) `--export-buildroot` 脱敏导出跨板共用的隔离编译沙箱镜像，自动生成对应的 `SHA256SUMS.txt`：

```powershell
# 0. 从在线开发板脱敏导出预构建 ARM64 隔离编译沙箱镜像至 release/shared/（可直接发布至 GitHub Releases）
.\.venv\Scripts\python.exe tools\setup_env.py --skip-venv --skip-kernel-repo --skip-uboot-repo --export-buildroot

# 1. 自动从 kernel/linux/out/<board> 与 scratch/<board>/images 收集已构建产物并校验归档
.\.venv\Scripts\python.exe tools\release\stage_board_release.py --board fv04 --from-build

# 2. 或显式指定待归档的内核、引导器与 .deb 软件包（归档新 DTB 时自动调用 validate_board_port.py 校验）
.\.venv\Scripts\python.exe tools\release\stage_board_release.py `
  --board fv04 `
  --kernel scratch/fv04/images/boot-fv04-7.3.1-ufs.img kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
  --bootloader scratch/fv04/images/u-boot-fv04-uefi.mbn `
  --package scratch/fv04/qcom-va-driver_1.2.0-1+fv04_arm64.deb
```

在 Linux / WSL2 或开发板上核对本地归档产物完整性：

```bash
cd release/fv04 && sha256sum -c SHA256SUMS.txt
```

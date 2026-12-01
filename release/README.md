# 本地定型镜像归档目录 (`release/`)

本目录用于在宿主机本地归档**已完成实机验收的定型二进制镜像与统一校验清单**，目录结构由 [`../tools/release/stage_board_release.py`](../tools/release/stage_board_release.py) 按固定规范自动生成（除本 `README.md` 外，目录内二进制产物均由 `.gitignore` 忽略，不提交进源码 Git 仓库；对外分发成品镜像请通过 GitHub Releases 发布）。

---

## 1. 固定目录结构

`fv01` 与 `fv04` 统一采用完全对称的三层固定归档结构：

```text
release/
├── fv01/                              # FV01 (QCS6490) 定型产物
│   ├── kernel/                        # Image*、*.dtb、boot*.img、*.manifest.json 及 overlays/*.dtbo
│   ├── bootloader/                    # 开源 EL2 引导链产物（bl2.mbn / fip.elf / *manifest.json）
│   ├── packages/                      # 板端定制 .deb 软件包（resources、ungoogled-chromium 等）
│   └── SHA256SUMS.txt                 # 脚本自动生成的统一 SHA-256 校验清单
└── fv04/                              # FV04 (QCS8550) 定型产物
    ├── kernel/                        # Image*、*.dtb、boot*.img、*.manifest.json 及 overlays/*.dtbo
    ├── bootloader/                    # 开源 U-Boot 2026.10 产物（u-boot-fv04-{uefi.mbn,chainload.img}）
    ├── packages/                      # 板端定制 .deb 软件包（qcom-va-driver、resources、ungoogled-chromium 等）
    └── SHA256SUMS.txt                 # 脚本自动生成的统一 SHA-256 校验清单
```

---

## 2. 归档生成与校验方法

切勿在 `release/<board>/` 下手动新建带版本号或日期后缀的临时子目录；定型产物一律通过 [`../tools/release/stage_board_release.py`](../tools/release/stage_board_release.py) 归位并自动更新 `SHA256SUMS.txt`：

```powershell
# 1. 自动从 kernel/linux/out/<board> 与 scratch/<board>/images 收集已构建产物并校验归档
.\.venv\Scripts\python.exe tools\release\stage_board_release.py --board fv04 --from-build

# 2. 或显式指定待归档的内核、引导器与 .deb 软件包（归档新 DTB 时自动调用 validate_board_port.py 校验）
.\.venv\Scripts\python.exe tools\release\stage_board_release.py `
  --board fv04 `
  --kernel scratch/fv04/images/boot-fv04-7.3.1-ufs.img kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
  --bootloader scratch/fv04/images/u-boot-fv04-uefi.mbn `
  --package scratch/fv04/qcom-va-driver_1.1.0-1_arm64.deb
```

在 Linux / WSL2 或开发板上核对本地归档产物完整性：

```bash
cd release/fv04 && sha256sum -c SHA256SUMS.txt
```

---

## 3. 维护准则

1. **先验证、后归档**：未验证的候选测试镜像与离线草案一律放在 [`../scratch/`](../scratch/) 并通过 `fastboot boot` 测试；确认全功能与压力测试（[`../tools/target/verify_debug_stress.py`](../tools/target/verify_debug_stress.py)）通过后，再调用 `stage_board_release.py` 归入本目录。
2. **禁止混放源码与散落文档**：补丁（`.patch`）、设备树源码（`.dts`）与配置片段归口于 `kernel/`、`uefi/`、`rootfs/` 源码目录，`release/` 内不再重复放置源码或二级 `README.md`。

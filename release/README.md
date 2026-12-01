# 本地黄金镜像归档目录 (`release/`)

本目录用于在宿主机本地归档**已完成实机全功能验收的定型二进制镜像与校验清单**（除本 `README.md` 外，目录内二进制产物均由 `.gitignore` 忽略，不提交进源码 Git 仓库；如需对外发布成品镜像，建议通过 GitHub Releases 分发）。

---

## 1. 推荐目录结构

```text
release/
├── fv01/                      # FV01 (QCS6490) 已验证定型产物
│   ├── boot.img / *.dtb       # 定型主线内核启动镜像与设备树
│   ├── bl2.mbn / fip.elf      # 定型开源 TF-A + OP-TEE + U-Boot 引导镜像
│   └── SHA256SUMS.txt         # 二进制产物 SHA-256 校验清单
└── fv04/                      # FV04 (QCS8550) 已验证定型产物
    ├── vmlinuz-* / *.dtb      # 定型主线内核、设备树与 linux-image-*.deb
    ├── u-boot-fv04-*.{img,mbn}# 定型开源 U-Boot 2026.10 镜像
    └── SHA256SUMS.txt         # 二进制产物 SHA-256 校验清单
```

---

## 2. 使用与维护规范

1. **先验证、后归档**：编译或打包过程中的未验证候选镜像一律先放入 [`../scratch/`](../scratch/) 并通过 `fastboot boot` 验证；确认全部外设与压力测试（[`../tools/target/verify_debug_stress.py`](../tools/target/verify_debug_stress.py)）通过后，再将定型版本拷入 `release/<board>/`。
2. **同步维护哈希清单**：每次更新归档镜像后，在对应板级子目录更新 `SHA256SUMS.txt`，便于后续部署或刷写前核对完整性。
3. **精简历史过渡包**：仅保留当前推荐基线与上一个稳定回退基线，及时清理早期过渡测试包以节省磁盘空间。

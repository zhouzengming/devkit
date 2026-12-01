# 临时调试产物、候选镜像与过程报告目录 (`scratch/`)

本目录集中存放研发排障过程中的**一次性探测脚本、串口与系统日志、候选测试镜像以及过程验收报告**（除本 `README.md` 外，目录内所有临时文件均由 `.gitignore` 忽略，严禁散落到工作区根目录或正式源码目录）。

---

## 1. 推荐目录结构

```text
scratch/
├── fv01/
│   ├── images/                # 待通过 `fastboot boot` 内存验证的候选 boot.img / uefi.img
│   ├── logs/                  # serial_capture.py 串口原始流 (.binlog) 与 dmesg / 压测日志
│   └── probes/                # 一次性二分排障脚本与已退役的历史探测工具归档
├── fv04/
│   ├── images/                # 待通过 `fastboot boot` 内存验证的候选 boot.img / u-boot.img
│   ├── logs/                  # 串口捕获日志与运行诊断输出
│   └── probes/                # 一次性排障脚本归档
└── reports/                   # 阶段性研发排查记录、对比实验表与测试验收报告草稿
```

---

## 2. 使用与清理流程

1. **排障与测试期**：
   - 打包候选启动镜像时将 `--output` 指向 `scratch/<board>/images/`，配合 `fastboot boot` 在内存中无损测试；
   - 后台监控串口时将日志输出至 `scratch/<board>/logs/`（参见 [`../tools/README.md`](../tools/README.md)）。
2. **功能定型收敛**：
   - 验证通过后，将正式驱动/设备树合入 [`../kernel/`](../kernel/)、[`../uefi/`](../uefi/) 或 [`../rootfs/`](../rootfs/)，可复用的通用脚本脱敏参数化后合入 [`../tools/`](../tools/)，操作方法更新至 [`../docs/`](../docs/)。
3. **空间释放**：
   - 定型镜像归档至 [`../release/`](../release/) 后，可随时清理 `scratch/<board>/images/` 与大体积旧日志以释放本地磁盘空间。

# 临时调试产物、候选镜像与过程报告目录 (`scratch/`)

本目录存放开发与验证过程中的**候选测试镜像、串口与系统日志、一次性探测脚本及过程测试报告**（除本 `README.md` 外，目录内文件均由 `.gitignore` 忽略）。

---

## 1. 目录结构

```text
scratch/
├── fv01/
│   ├── images/                # 供 `fastboot boot` 内存验证的候选启动镜像与编译中间产物
│   ├── logs/                  # serial_capture.py 串口原始流 (.binlog) 与运行诊断日志
│   └── probes/                # 单次硬件探测脚本与实验代码归档
├── fv04/
│   ├── images/                # 供 `fastboot boot` 内存验证的候选启动镜像与编译中间产物
│   ├── logs/                  # serial_capture.py 串口原始流 (.binlog) 与运行诊断日志
│   └── probes/                # 单次硬件探测脚本与实验代码归档
└── reports/                   # 阶段测试数据与校验输出报告
```

---

## 2. 使用方法

1. **生成与测试候选镜像**：构建脚本（如 [`../tools/bootimg/build_uboot.sh`](../tools/bootimg/build_uboot.sh)）及镜像打包工具默认将待测镜像输出至 `scratch/<board>/images/`，配合 `fastboot boot` 在内存中加载验证。
2. **捕获串口日志**：运行 [`../tools/target/serial_capture.py`](../tools/target/serial_capture.py) 时将输出路径指定在 `scratch/<board>/logs/` 下（详见 [`../docs/modules/tools.md`](../docs/modules/tools.md)）。

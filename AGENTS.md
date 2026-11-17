# DevKit Workspace Rules for AI Agents

在本工作区开展 `fv01`（QCS6490）或 `fv04`（QCS8550）内核、UEFI、固件与 Rootfs 开发调试时，必须严格遵守以下规范：

## 1. 实机安全红线（最高优先级）
1. **默认仅限临时引导**：验证新内核或新 UEFI 镜像时，**严禁未经用户明确指令执行 `fastboot flash`**（包括 `boot`、`vendor_boot`、`dtbo`、`xbl`、`abl`、`super` 等任何分区），全程仅使用非破坏性的 `fastboot boot <img_path>`。
2. **底层改造前置备份**：在对任何一块开发板执行首次底层持久化变更前，必须核实 `resources/<board>/recovery/` 下已存在该设备完整的 GPT 分区表与关键分区原始备份，并制定分步回退计划；严禁设计依赖频繁手动短接进入 9008 EDL 的方案。
3. **跨板隔离校验**：执行 `adb`、`fastboot`、SSH 或串口操作前，必须核对 `boards/<board>.yaml` 中的设备序列号、IP 与串口号，严禁将 `fv01` 与 `fv04` 的镜像或 Firehose programmer 混用。

## 2. 目录与代码卫生铁律
1. **临时产物强制归入 `scratch/<board>/`**：
   - 日常二分排障生成的候选镜像（`boot-test-*.img`、临时 `.dtb`/`.ko`）→ `scratch/<board>/images/`
   - 后台监控串口的原始流日志与单次调试输出 → `scratch/<board>/logs/`
   - 一次性寄存器探测、反汇编或实验脚本 → `scratch/<board>/probes/`
   - **严禁在工作区根目录、`kernel/` 或 `diagnostics/` 中散落临时脚本和大体积测试镜像**。阶段任务完成后，主动清理或提示清理 `scratch/<board>/` 以释放宿主机磁盘空间。
2. **主线内核纯净原则（`kernel/linux-aidlux/`）**：
   - 严格遵循主线 Linux `arch/arm64` 多平台维护规范：使用符号化 `#include` 设备树、`arch/arm64/configs/*.config` 配置片段与树内标准 Kbuild，不在内核 Git 树中硬编码宿主机/板端本地绝对路径（如 `CONFIG_EXTRA_FIRMWARE_DIR`）或提交闭源固件二进制。
   - **机制与策略分离**：LED 默认亮度、风扇自定义温控策略、Swap/MGLRU 参数、USB ConfigFS 守护等用户态策略一律放入 `rootfs/board-packages/<board>/`，不硬编码进内核驱动。
3. **唯一真源收敛**：
   - 子系统调通验收后，必须及时将有效源码/补丁合入 `kernel/`、`firmware/`、`uefi/` 或 `rootfs/`，黄金镜像归入 `release/<board>/`（更新 `SHA256SUMS.txt`），精简验收报告归入 `diagnostics/<board>/reports/`；`diagnostics/` 内不得留存孤本源码或二进制 `.img`。
4. **Python 与构建环境隔离**：
   - Windows 侧统一使用 `.\.venv\Scripts\python.exe`；WSL2 侧使用独立隔离工作目录与虚拟环境，严禁 `sudo pip` 或修改系统全局环境，构建完成后及时清理大型中间编译目录。

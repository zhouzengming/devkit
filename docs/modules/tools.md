# 宿主机打包审计与板端调试工具指南 (`tools/`)

仓库 [`../../tools/`](../../tools/) 目录存放跨板复用的宿主机镜像封装/分区备份工具与板端自动化验证、串口控制及虚拟化组件，通过 `--board {fv01,fv04}` 或读取 [`../../boards/`](../../boards/) 下的板级 YAML 解耦硬件差异。

宿主机侧 Python 脚本统一使用仓库根目录虚拟环境执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

---

## 1. 原厂分区与主备 GPT 只读备份（`tools/audit/backup_board.py`）

在对开发板执行首次底层持久化变更前，通过 SSH 从运行中的开发板流式只读备份关键引导分区与全盘 GPT（自动做前后二次读取 SHA-256 一致性校验，不对目标块设备做任何写操作）：

```powershell
.\.venv\Scripts\python.exe tools\audit\backup_board.py `
  --board fv04 `
  --host <board-ip> `
  --user <ssh-user> `
  --out-dir resources/fv04/recovery/device-backup
```

---

## 2. 启动镜像封装工具（`tools/bootimg/`）

### 2.1 封装 FV01 启动镜像（Android Legacy Boot `v0`）

将编译生成的 `Image` 与 `qcs6490-fv01.dtb` 封装为 FV01 原厂 `abl_a` 可引导的 `gzip Image + appended DTB` Legacy `v0` 镜像（自动校验 512 字节 `cmdline` 上限并隔离原厂 DTBO 冲突符号）：

```powershell
.\.venv\Scripts\python.exe tools\bootimg\pack_legacy_boot.py `
  --board fv01 `
  --kernel kernel/linux/out/fv01/arch/arm64/boot/Image `
  --dtb kernel/linux/out/fv01/arch/arm64/boot/dts/qcom/qcs6490-fv01.dtb `
  --cmdline "earlycon=qcom_geni,0x994000 console=ttyMSM0,115200n8 root=PARTUUID=<rootfs-partuuid> rootwait rw" `
  --output scratch/fv01/images/boot-fv01-test.img `
  --manifest scratch/fv01/images/boot-fv01-test.manifest.json
```

### 2.2 封装 FV04 启动镜像（Android Boot `v2`）

- **面向开源 U-Boot `fastboot boot` 临时引导**（追加 `--no-abl-quarantine --gzip-kernel` 满足 U-Boot 2 MiB 对齐槽位）：
  ```powershell
  .\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
    --board fv04 `
    --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
    --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
    --no-abl-quarantine `
    --gzip-kernel `
    --cmdline "earlycon=qcom_geni,0x00a9c000 console=ttyMSM0,115200n8 console=tty0 root=/dev/sda4 rootwait rw net.ifnames=0" `
    --output scratch/fv04/images/boot-fv04-ufs.img
  ```
- **面向原厂 `abl_a` `fastboot boot` 临时引导**（默认读取 `firmware/manifests/fv04-abl-dtbo-symbol-map.json` 隔离原厂 `dtbo_a` 符号）：
  ```powershell
  .\.venv\Scripts\python.exe tools\bootimg\pack_android_boot_v2.py `
    --board fv04 `
    --kernel kernel/linux/out/fv04/arch/arm64/boot/Image `
    --dtb kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb `
    --base-boot resources/fv04/recovery/device-backup/boot_a.bin `
    --cmdline "earlycon=qcom_geni,0x00a9c000 console=ttyMSM0,115200n8 root=/dev/sda4 rootwait rw net.ifnames=0" `
    --output scratch/fv04/images/boot-fv04-abl.img
  ```

---

## 3. 板端硬件自检与并发压力测试（`tools/target/`）

在运行主线内核的开发板上直接执行：

```bash
# FV04 全外设、GPU/NPU/VPU、网络与音频自动化自检
sudo python3 tools/target/verify_fv04_mainline.py

# 全板子系统 + Docker 并发烤机压力测试（生产内核附加 --allow-production-kernel，未插 NVMe 附加 --allow-no-nvme）
sudo python3 tools/target/verify_debug_stress.py --board fv04 --duration 300 --allow-production-kernel
```

---

## 4. 调试串口守护与受控命令注入（`capture_com6.py` / `serial_control.py`）

串口同一时刻只能由单个进程打开。先在后台启动 `capture_com6.py` 独占串口并将连续流日志写入 `scratch/<board>/logs/`，再通过队列文件注入命令或传输小文件：

```powershell
# 1. 启动持续串口日志捕获并开启写入队列 (--allow-tx)
.\.venv\Scripts\python.exe tools\target\capture_com6.py scratch/fv01/logs/uart-session.binlog 0 --allow-tx

# 2. 若需密码登录，先在当前终端环境变量设置 FV01_SERIAL_PASSWORD，再发送登录或远程命令
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog login
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog command "uname -a; systemctl is-system-running" --login
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog sysrq h
.\.venv\Scripts\python.exe tools\target\serial_control.py --log scratch/fv01/logs/uart-session.binlog reboot-bootloader

# 3. 无网络/USB 时按 512 字节 Base64 分块上传小文件（自动核对远端 SHA-256）
.\.venv\Scripts\python.exe tools\target\serial_upload.py --log scratch/fv01/logs/uart-session.binlog <local-src> <remote-dst>
```

> **注意**：在运行原厂系统的 FV01 上切入 Fastboot 请使用 `systemctl --no-block reboot bootloader`（不要使用会丢弃参数的原厂 `/sbin/reboot` 包装脚本），且切勿向 DWC3 控制器写 `soft_connect=disconnect`。

---

## 5. Gunyah 轻量级虚拟机工具（`tools/target/gunyah-vmm/`）

面向 FV04 (`QCS8550`) `/dev/gunyah` 虚拟化接口的最小用户态 VMM 与 `PIL_ELF` 签名元数据生成工具：
- `gunyah_vmm.c`：实现内存借出（`MEM_LEND`）、`QCOM_PIL_ELF` 认证、多核 vCPU 线程与共享内存无锁控制台（`earlycon=ghshm -> ttyGH0`）；
- `gunyah_pack_vm.py`：生成兼容只读 `SHMBridge` 认证的 `.mdt` 元数据；
- `guest_vm.dts.in`：适配 QCS8550 `0x40000` GICv4 Redistributor 步长的双核客户机设备树模板。

在板端（`aarch64`）编译并启动虚拟机示例：

```bash
gcc -O2 -Wall -Wextra -pthread tools/target/gunyah-vmm/gunyah_vmm.c -o /usr/local/bin/gunyah-vmm
sudo install -m 0755 tools/target/gunyah-vmm/gunyah_pack_vm.py /usr/local/bin/gunyah-pack-vm

STAGE=/opt/fv04-mainline/gunyah-vm
gunyah-vmm \
  --kernel /boot/vmlinuz-7.3.1-fv04 \
  --initrd "$STAGE/initrd.img" \
  --dtb "$STAGE/guest_vm.dtb" \
  --mdt "$STAGE/svm_oemvm.mdt" \
  --cpus 2 \
  --mem-mib 64
```

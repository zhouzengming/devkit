# Ubuntu 26.04 根文件系统与板级策略目录 (`rootfs/`)

本目录遵循 **「机制在内核，策略在用户态」** 原则，集中存放部署至 FV01 (`QCS6490`) 与 FV04 / 犀牛派 X1 (`QCS8550`) 目标系统内的**跨板通用运行策略层、板端开源用户态源码补丁及单板专属运行配置**；配套的 `chroot` 装机、离线脱敏清理与双内核安装脚本统一位于 [`../tools/rootfs/`](../tools/rootfs/)。

---

## 1. 目录内容

```text
rootfs/
├── common/                        # 双板共用系统策略覆盖层与板端用户态源码补丁
│   ├── overlay-base/              # 双板完全一致的系统策略 (动态 A/B 槽位固件挂载生成器、factory 出厂校准免挂载读取与 MAC 规则、HDMI/DP 与 :3389 RDP 按需桌面及注销回收、电源键熄屏/双击切桌面、触屏软键盘与分数缩放垫片、GDM 50 fork 防死锁垫片、GDM WirePlumber video-only 与 RDP 虚拟音频通道及 WCD9385 防爆音策略、开机指示灯、USB Gadget/DHCP、fv-ap 按需并发无线热点、纯 C 可热重载风扇曲线守护、adbd 与 RDPGFX 智能硬编/桥接垫片、RDP 远程桌面 Polkit 与蓝牙 rfkill 权限规则、Google Chrome flags 自动加载包装器、网络/GPU/VPU/dconf/APT/MGLRU+THP/sysctl)
│   └── userspace-src/             # 公开 fastrpc 补丁、qcom-va-driver VPU 硬编增强补丁、Gunyah 轻量级 VMM 源码、Resources 监控补丁、Mesa Turnip 最小 LOD 补丁与 Steam Link PipeWire SHM 采集垫片
└── board-packages/                # 仅存放安装至目标系统的单板差异化运行配置与硬件专属脚本
    ├── fv01/                      # QCS6490 专属：40-Pin fv01-dtoverlay、fv01-eud、fv01-wifi-regdom、fan-control.conf、NCM+ADB+ACM、Hexagon v68、HDMI+DP+WCD9385 UCM2
    └── fv04/                      # QCS8550 专属：5.15/主线双内核隔离单元、fv04-wifi-regdom、fan-control.conf、NCM+ADB+ACM、VA-API 硬编硬解、Hexagon v73、AudioReach UCM2
```

---

## 2. 快速使用方法

### 方式一：在 FV04 原厂系统上安装主线双内核兼容支持包

将主线模块、提取好的固件、`rootfs/common/overlay-base/`、`rootfs/board-packages/fv04/` 与 [`../tools/rootfs/install_mainline_support.sh`](../tools/rootfs/install_mainline_support.sh) 上传至板端 `/var/tmp/devkit-work/fv04-staging/`（子目录 `rootfs/`、`firmware/`、`overlay-base/`、`board-package/`）后执行：

```bash
sudo STAGE_BASE=/var/tmp/devkit-work/fv04-staging \
     sh /var/tmp/devkit-work/fv04-staging/install_mainline_support.sh --board fv04 --install
```

### 方式二：从零构建全新 Ubuntu 26.04 LTS ARM64 根文件系统

将官方 Ubuntu 26.04 ARM64 `ubuntu-base` 解压至目标挂载点后，在 ARM64 环境调用 [`../tools/rootfs/provision_ubuntu2604_chroot.sh`](../tools/rootfs/provision_ubuntu2604_chroot.sh)（在完整检出的仓库内运行时会自动定位 `rootfs/common/`、`rootfs/board-packages/`、`firmware/staging/` 与 `uefi/extlinux/`）：

```bash
# 构建 FV04 Ubuntu 26.04 根分区
sudo TARGET_ROOT=/mnt/fv04-ubuntu2604 ROOT_UUID=<ext4-uuid> \
     bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv04

# 构建 FV01 Ubuntu 26.04 根分区
sudo TARGET_ROOT=/mnt/nvme2604 ROOT_UUID=<ext4-uuid> \
     bash tools/rootfs/provision_ubuntu2604_chroot.sh --board fv01

# 离线打包分发镜像前执行 OEM 脱敏清理
python3 tools/rootfs/oem_prepare_rootfs.py --root /mnt/fv04-ubuntu2604 --board fv04
```

---

## 3. 详细说明

公开 FastRPC、`qcom-va-driver`、独立子仓 [`zhouzengming/ungoogled-chromium`](https://github.com/zhouzengming/ungoogled-chromium) 硬件视频解码 `.deb` 构建、Gunyah 虚拟机编译及按需部署原生 ARM64 Steam / FEX-Emu 的操作步骤请参阅 [`../docs/modules/rootfs.md`](../docs/modules/rootfs.md)。

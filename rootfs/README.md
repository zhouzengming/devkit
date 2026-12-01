# Ubuntu 26.04 根文件系统与板级策略目录 (`rootfs/`)

本目录遵循 **「机制在内核，策略在用户态」** 原则，维护 FV01 (`QCS6490`) 与 FV04 (`QCS8550`) 的 **Ubuntu 26.04 LTS (`resolute`) ARM64 镜像自动化构建流、跨板通用运行策略层、开源用户态加速补丁及单板专属运行配置**。

---

## 1. 目录内容

```text
rootfs/
├── common/                        # 双板共用构建流、源码补丁与通用策略覆盖层
│   ├── overlay-base/              # 双板完全一致的 24 项系统策略 (按需桌面、adbd 增强垫片、网络/GPU/VPU/dconf/APT/sysctl)
│   ├── image-builder/             # Ubuntu 26.04 chroot 装机脚本、OEM 脱敏清理脚本与无损试用 initramfs 构建器
│   ├── chromium-qcom-fv/          # 适配 FV01 Venus 与 FV04 Iris 的双板自适应 ungoogled-chromium VPU 硬解补丁器
│   └── userspace-src/             # 公开 fastrpc 补丁、Gunyah 轻量级 VMM 源码 (gunyah-vmm/)、Resources 监控补丁与旧版 Mesa 编译脚本
└── board-packages/                # 仅存放与具体 SoC / 硬件强绑定的差异化运行配置
    ├── fv01/                      # QCS6490 专属：40-Pin fv01-dtoverlay、fv01-eud、NCM+ADB、Hexagon v68、WCD9385+DMIC UCM2
    └── fv04/                      # QCS8550 专属：5.15/主线双内核兼容安装器、NCM+ADB+ACM、绿灯 brightness=1、双键风扇、VA-API、AudioReach UCM2
```

---

## 2. 快速使用方法

### 方式一：在 FV04 原厂系统上安装主线双内核兼容支持包

将主线模块、提取好的固件、`rootfs/common/overlay-base/` 与 `rootfs/board-packages/fv04/` 放到板端 `/var/tmp/devkit-work/fv04-staging/`（子目录 `rootfs/`、`firmware/`、`overlay-base/`、`board-package/`）后执行：

```bash
sudo STAGE_BASE=/var/tmp/devkit-work/fv04-staging \
     sh /var/tmp/devkit-work/fv04-staging/board-package/scripts/install-fv04-mainline-support.sh --install
```

### 方式二：从零构建全新 Ubuntu 26.04 LTS ARM64 根文件系统

将官方 Ubuntu 26.04 ARM64 `ubuntu-base` 解压至目标挂载点后，在 ARM64 环境运行对应装机脚本（在完整检出的仓库内运行时会自动定位 `common/` 与 `board-packages/`）：

```bash
# 构建 FV04 Ubuntu 26.04 根分区
sudo TARGET_ROOT=/mnt/fv04-ubuntu2604 ROOT_UUID=<ext4-uuid> \
     bash rootfs/common/image-builder/provision_fv04_ubuntu2604_chroot.sh

# 构建 FV01 Ubuntu 26.04 根分区
sudo TARGET_ROOT=/mnt/nvme2604 ROOT_UUID=<ext4-uuid> \
     bash rootfs/common/image-builder/provision_fv01_ubuntu2604_chroot.sh

# 离线打包分发镜像前执行 OEM 脱敏清理
python3 rootfs/common/image-builder/oem_prepare_rootfs.py --root /mnt/fv04-ubuntu2604 --board fv04
```

---

## 3. 详细说明

公开 FastRPC、`ungoogled-chromium` 硬件视频解码 `.deb` 构建与 Gunyah 虚拟机编译运行步骤请参阅 [`../docs/modules/rootfs.md`](../docs/modules/rootfs.md)。

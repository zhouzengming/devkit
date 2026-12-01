#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Reproducible U-Boot 2026.10 (qcom-next-v2026.10-20261115) builder for FV04 (QCS8550).
# Run inside WSL2 isolated workspace (/var/tmp/devkit-work/fv04-uboot).
#
# Outputs:
#   - u-boot-fv04-chainload.img (Android Boot v2 image for zero-flash `fastboot boot` or `boot_a`)
#   - u-boot-fv04-uefi.mbn      (MBN v7 ELF64 @ 0xa7000000 for Stage 2 `uefi_a` replacement)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEVKIT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PORT_DIR="${DEVKIT_ROOT}/uefi/u-boot/fv04"
UBOOT_SRC="${UBOOT_SRC:-/var/tmp/devkit-work/fv04-uboot/u-boot}"
OUT_DIR="${OUT_DIR:-${DEVKIT_ROOT}/scratch/fv04/images}"
CROSS_COMPILE="${CROSS_COMPILE:-aarch64-linux-gnu-}"

if [[ ! -d "${UBOOT_SRC}/.git" ]]; then
    echo "ERROR: U-Boot source tree not found at ${UBOOT_SRC}" >&2
    echo "Clone upstream U-Boot (commit 331595c5af3baf383c482b24538ce2a717be5e49) first." >&2
    exit 1
fi

cd "${UBOOT_SRC}"

echo "[1/5] Syncing FV04 U-Boot port files and patch..."
git checkout -- \
    arch/arm/lib/interrupts_64.c \
    arch/arm/mach-snapdragon/board.c \
    arch/arm/mach-snapdragon/dram.c \
    arch/arm/mach-snapdragon/mem_map.c \
    drivers/clk/qcom/clock-sm8550.c \
    drivers/fastboot/fb_command.c \
    drivers/firmware/psci.c \
    drivers/iommu/qcom-hyp-smmu.c \
    drivers/misc/qcom_geni.c \
    drivers/phy/qcom/Makefile \
    drivers/phy/qcom/phy-qcom-qmp-ufs.c \
    drivers/phy/qcom/phy-qcom-snps-eusb2.c \
    drivers/ufs/ufs-qcom.c \
    drivers/ufs/ufs-uclass.c \
    drivers/usb/gadget/f_fastboot.c \
    lib/hang.c \
    lib/panic.c

git apply "${PORT_DIR}/patches/0001-qcom-sm8550-fv04-gunyah-memmap-ufs-usb-fixes.patch"
cp "${PORT_DIR}/dts/qcs8550-fv04.dts" dts/upstream/src/arm64/qcom/qcs8550-fv04.dts
cp "${PORT_DIR}/board/fv04.env" board/qualcomm/fv04.env
cp "${PORT_DIR}/configs/qcom_fv04_chainload_defconfig" configs/qcom_fv04_chainload_defconfig
cp "${PORT_DIR}/configs/qcom_fv04_uefi_defconfig" configs/qcom_fv04_uefi_defconfig
cp "${PORT_DIR}/drivers/phy-qcom-eusb2-repeater.c" drivers/phy/qcom/phy-qcom-eusb2-repeater.c

echo "[2/5] Building chainloaded U-Boot (qcom_fv04_chainload_defconfig)..."
rm -rf out-chainload out-uefi
make O=out-chainload qcom_fv04_chainload_defconfig
make O=out-chainload CROSS_COMPILE="${CROSS_COMPILE}" -j"$(nproc)"

echo "[3/5] Building native MBN v7 U-Boot (qcom_fv04_uefi_defconfig)..."
make O=out-uefi qcom_fv04_uefi_defconfig
make O=out-uefi CROSS_COMPILE="${CROSS_COMPILE}" -j"$(nproc)"

echo "[4/5] Normalizing ARM64 PIE header and packing Android Boot v2 image..."
mkdir -p "${OUT_DIR}"
python3 - "${UBOOT_SRC}/out-chainload/u-boot.bin" "${OUT_DIR}/u-boot-fv04.bin" <<'PY'
import struct, sys
from pathlib import Path
data = bytearray(Path(sys.argv[1]).read_bytes())
_, isz, _ = struct.unpack_from("<QQQ", data, 8)
struct.pack_into("<QQQ", data, 8, 0x0, max(isz, 0x400000), 0xA)
Path(sys.argv[2]).write_bytes(data)
PY

DTB_PATH="${DTB_PATH:-}"
if [[ -z "${DTB_PATH}" ]]; then
    for cand in \
        "${DEVKIT_ROOT}/kernel/linux/out/fv04/arch/arm64/boot/dts/qcom/qcs8550-fv04.dtb" \
        "${DEVKIT_ROOT}/scratch/fv04/images/qcs8550-fv04.dtb" \
        "${DEVKIT_ROOT}/release/fv04/kernel/qcs8550-fv04.dtb"; do
        if [[ -f "${cand}" ]]; then
            DTB_PATH="${cand}"
            break
        fi
    done
fi
if [[ -z "${DTB_PATH}" || ! -f "${DTB_PATH}" ]]; then
    echo "ERROR: qcs8550-fv04.dtb not found; set DTB_PATH=<path>" >&2
    exit 1
fi

python3 "${DEVKIT_ROOT}/tools/bootimg/pack_android_boot_v2.py" \
    --board fv04 \
    --kernel "${OUT_DIR}/u-boot-fv04.bin" \
    --dtb "${DTB_PATH}" \
    --output "${OUT_DIR}/u-boot-fv04-chainload.img"

cp "${UBOOT_SRC}/out-uefi/u-boot.mbn" "${OUT_DIR}/u-boot-fv04-uefi.mbn"
rm -f "${OUT_DIR}/u-boot-fv04.bin"

echo "[5/5] Cleaning temporary U-Boot build directories..."
rm -rf out-chainload out-uefi
sha256sum "${OUT_DIR}/u-boot-fv04-chainload.img" "${OUT_DIR}/u-boot-fv04-uefi.mbn"

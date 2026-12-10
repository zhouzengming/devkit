#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Unified multi-board U-Boot 2026.10 builder for FV01 (QCS6490) and FV04 (QCS8550).
#
# Builds cleanly out-of-tree without modifying the uefi/u-boot Git working tree:
#   --board fv01: builds EL2 BL33 U-Boot (`qcom_fv_defconfig fv01.config`) ->
#                 scratch/fv01/images/{u-boot-fv01-nodtb.bin,qcs6490-fv01-uboot.dtb,u-boot-fv01.bin}
#                 (and optionally full bl2.mbn + fip.elf if TFA_SRC and OPTEE_SRC are set)
#   --board fv04: builds chainload Boot v2 image (`qcom_fv_defconfig fv04.config`) and
#                 native uefi_a MBNv7 image (`qcom_fv_defconfig fv04.config uefi-mbn.config`) ->
#                 scratch/fv04/images/{u-boot-fv04-chainload.img,u-boot-fv04-uefi.mbn}

set -euo pipefail

BOARD=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --board)
            BOARD="${2:-}"
            shift 2
            ;;
        -h|--help)
            sed -n '2,12p' "$0"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1 (expected --board {fv01|fv04})" >&2
            exit 1
            ;;
    esac
done

if [[ "${BOARD}" != "fv01" && "${BOARD}" != "fv04" ]]; then
    echo "Usage: bash tools/bootimg/build_uboot.sh --board {fv01|fv04}" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEVKIT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
UBOOT_SRC="${UBOOT_SRC:-${DEVKIT_ROOT}/uefi/u-boot/src}"
OUT_DIR="${OUT_DIR:-${DEVKIT_ROOT}/scratch/${BOARD}/images}"

if [[ "$(uname -m)" == "aarch64" ]]; then
    CROSS_COMPILE="${CROSS_COMPILE:-}"
else
    CROSS_COMPILE="${CROSS_COMPILE:-aarch64-linux-gnu-}"
fi

if [[ ! -d "${UBOOT_SRC}/.git" ]]; then
    echo "ERROR: U-Boot repository not found at ${UBOOT_SRC}" >&2
    echo "Clone it first: git clone -b qcom-fv/2026.10 https://github.com/zhouzengming/u-boot.git uefi/u-boot/src" >&2
    exit 1
fi

BUILD_TMP="$(mktemp -d /var/tmp/devkit-uboot-build.XXXXXX)"
trap 'rm -rf "${BUILD_TMP}"' EXIT

# If UBOOT_SRC was cloned on Windows NTFS with core.symlinks=false, materialize a
# fast temporary POSIX-symlinked checkout on native Linux filesystem.
WORK_SRC="${UBOOT_SRC}"
if [[ ! -L "${UBOOT_SRC}/include/ctype.h" ]]; then
    echo "[prep] Materializing POSIX symlinks in isolated temporary tree..."
    git -c core.symlinks=true clone -q --shared "${UBOOT_SRC}" "${BUILD_TMP}/src"
    git -C "${BUILD_TMP}/src" checkout -q "$(git -C "${UBOOT_SRC}" rev-parse HEAD)"
    WORK_SRC="${BUILD_TMP}/src"
fi

mkdir -p "${OUT_DIR}"

if [[ "${BOARD}" == "fv01" ]]; then
    echo "[1/2] Building FV01 EL2 U-Boot (qcom_fv_defconfig + fv01.config)..."
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-fv01" CROSS_COMPILE="${CROSS_COMPILE}" qcom_fv_defconfig fv01.config
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-fv01" CROSS_COMPILE="${CROSS_COMPILE}" -j"$(nproc)"

    cp -f "${BUILD_TMP}/out-fv01/u-boot-nodtb.bin" "${OUT_DIR}/u-boot-fv01-nodtb.bin"
    cp -f "${BUILD_TMP}/out-fv01/u-boot.dtb" "${OUT_DIR}/qcs6490-fv01-uboot.dtb"
    cp -f "${BUILD_TMP}/out-fv01/u-boot.bin" "${OUT_DIR}/u-boot-fv01.bin"

    if [[ -n "${TFA_SRC:-}" && -n "${OPTEE_SRC:-}" ]]; then
        echo "[2/2] Building TF-A BL2/BL31 + OP-TEE BL32 and assembling bl2.mbn & fip.elf..."
        make -C "${TFA_SRC}" BUILD_BASE="${BUILD_TMP}/tfa" CROSS_COMPILE="${CROSS_COMPILE}" \
            PLAT=qti_kodiak QTI_RUNTIME_UART=1 -j"$(nproc)" bl2 bl31 fiptool
        make -C "${OPTEE_SRC}" O="${BUILD_TMP}/optee" CROSS_COMPILE64="${CROSS_COMPILE}" \
            PLATFORM=qcom-kodiak CFG_ARM64_core=y -j"$(nproc)"
        "${BUILD_TMP}/tfa/qti_kodiak/release/fiptool" create \
            --soc-fw "${BUILD_TMP}/tfa/qti_kodiak/release/bl31.bin" \
            --tos-fw "${BUILD_TMP}/optee/core/tee-raw.bin" \
            --nt-fw "${OUT_DIR}/u-boot-fv01.bin" \
            "${OUT_DIR}/fip.bin"
        python3 "${WORK_SRC}/tools/qcom/mkmbn/mkmbn.py" -s -l 0x1c000000 -o "${OUT_DIR}/bl2.mbn" \
            "${BUILD_TMP}/tfa/qti_kodiak/release/bl2.bin"
        python3 "${WORK_SRC}/tools/qcom/mkmbn/mkmbn.py" -l 0x9fc00000 -o "${OUT_DIR}/fip.elf" \
            "${OUT_DIR}/fip.bin"
    else
        PREBUILT_BL31="${PREBUILT_BL31:-}"
        PREBUILT_BL32="${PREBUILT_BL32:-}"
        PREBUILT_BL2="${PREBUILT_BL2:-}"
        for bdir in \
            "${PREBUILT_EL2_DIR:-}" \
            "${DEVKIT_ROOT}/release/fv01/bootloader" \
            "${DEVKIT_ROOT}/resources/fv01/recovery/openfw-el2-20261119"; do
            [[ -n "${bdir}" && -d "${bdir}" ]] || continue
            [[ -n "${PREBUILT_BL31}" ]] || [[ ! -f "${bdir}/bl31.bin" ]] || PREBUILT_BL31="${bdir}/bl31.bin"
            [[ -n "${PREBUILT_BL32}" ]] || [[ ! -f "${bdir}/tee-raw.bin" ]] || PREBUILT_BL32="${bdir}/tee-raw.bin"
            [[ -n "${PREBUILT_BL2}" ]]  || [[ ! -f "${bdir}/bl2.mbn" ]] || PREBUILT_BL2="${bdir}/bl2.mbn"
        done

        if [[ -n "${PREBUILT_BL31}" && -f "${PREBUILT_BL31}" && -n "${PREBUILT_BL32}" && -f "${PREBUILT_BL32}" ]]; then
            echo "[2/2] Assembling FV01 EL2 fip.bin & test-signed fip.elf with newly built U-Boot..."
            python3 - "${PREBUILT_BL31}" "${PREBUILT_BL32}" "${OUT_DIR}/u-boot-fv01.bin" "${OUT_DIR}/fip.bin" <<'PY'
import struct, sys
from pathlib import Path

UUID_BL31 = bytes.fromhex("47d4086d4cfe98469b952950cbbd5a00")
UUID_BL32 = bytes.fromhex("05d0e18953dc13478d2b500a4b7a3e38")
UUID_BL33 = bytes.fromhex("d6d0eea7fcead54b97829934f234b6e4")

items = [
    (UUID_BL31, Path(sys.argv[1]).read_bytes()),
    (UUID_BL32, Path(sys.argv[2]).read_bytes()),
    (UUID_BL33, Path(sys.argv[3]).read_bytes()),
]
hdr = bytearray(struct.pack("<IIQ", 0xAA640001, 0x12345678, 0))
cur_off = 16 + (len(items) + 1) * 40
for u, data in items:
    hdr.extend(u)
    hdr.extend(struct.pack("<QQQ", cur_off, len(data), 0))
    cur_off += len(data)
hdr.extend(b"\x00" * 16)
hdr.extend(struct.pack("<QQQ", cur_off, 0, 0))
Path(sys.argv[4]).write_bytes(bytes(hdr) + b"".join(d for _, d in items))
PY
            python3 "${WORK_SRC}/tools/qcom/mkmbn/mkmbn.py" -l 0x9fc00000 -o "${OUT_DIR}/fip.elf" "${OUT_DIR}/fip.bin"
            if [[ -n "${PREBUILT_BL2}" && -f "${PREBUILT_BL2}" ]]; then
                cp -f "${PREBUILT_BL2}" "${OUT_DIR}/bl2.mbn"
            fi
        else
            echo "[2/2] Skipping TF-A/OP-TEE FIP assembly (provide bl31.bin + tee-raw.bin in release/fv01/bootloader/ or set TFA_SRC and OPTEE_SRC)."
        fi
    fi

    SHAS=("${OUT_DIR}/u-boot-fv01-nodtb.bin" "${OUT_DIR}/qcs6490-fv01-uboot.dtb" "${OUT_DIR}/u-boot-fv01.bin")
    [[ -f "${OUT_DIR}/bl2.mbn" ]] && SHAS+=("${OUT_DIR}/bl2.mbn")
    [[ -f "${OUT_DIR}/fip.elf" ]] && SHAS+=("${OUT_DIR}/fip.elf")
    sha256sum "${SHAS[@]}"
else
    echo "[1/3] Building FV04 chainload U-Boot (qcom_fv_defconfig + fv04.config)..."
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-chainload" CROSS_COMPILE="${CROSS_COMPILE}" qcom_fv_defconfig fv04.config
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-chainload" CROSS_COMPILE="${CROSS_COMPILE}" -j"$(nproc)"

    echo "[2/3] Building FV04 native uefi_a MBNv7 U-Boot (qcom_fv_defconfig + fv04.config + uefi-mbn.config)..."
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-uefi" CROSS_COMPILE="${CROSS_COMPILE}" qcom_fv_defconfig fv04.config uefi-mbn.config
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-uefi" CROSS_COMPILE="${CROSS_COMPILE}" -j"$(nproc)"
    make -C "${WORK_SRC}" O="${BUILD_TMP}/out-uefi" CROSS_COMPILE="${CROSS_COMPILE}" u-boot.mbn

    echo "[3/3] Packing FV04 chainload Android Boot v2 image and copying u-boot.mbn..."
    python3 - "${BUILD_TMP}/out-chainload/u-boot.bin" "${BUILD_TMP}/u-boot-fv04-pie.bin" <<'PY'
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
        --kernel "${BUILD_TMP}/u-boot-fv04-pie.bin" \
        --dtb "${DTB_PATH}" \
        --output "${OUT_DIR}/u-boot-fv04-chainload.img"

    cp -f "${BUILD_TMP}/out-uefi/u-boot.mbn" "${OUT_DIR}/u-boot-fv04-uefi.mbn"
    sha256sum "${OUT_DIR}/u-boot-fv04-chainload.img" "${OUT_DIR}/u-boot-fv04-uefi.mbn"
fi

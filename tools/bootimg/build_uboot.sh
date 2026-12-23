#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Unified multi-board U-Boot 2026.10 builder for FV01 (QCS6490) and FV04 (QCS8550).
#
# Builds cleanly out-of-tree without modifying the uefi/u-boot Git working tree:
#   --board fv01: builds EL2 TF-A v2.15 (`bl2.mbn` + `bl31.bin`), OP-TEE v4.11 (`tee-raw.bin`),
#                 and BL33 U-Boot (`qcom_fv_defconfig fv01.config`), assembling `fip.bin` + `fip.elf` ->
#                 scratch/fv01/images/{u-boot-fv01-nodtb.bin,qcs6490-fv01-uboot.dtb,u-boot-fv01.bin,bl31.bin,tee-raw.bin,bl2.mbn,fip.bin,fip.elf}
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
    HOST_GIT="git"
    if [[ "${UBOOT_SRC}" == /mnt/[a-z]/* ]] && command -v git.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1; then
        WIN_UBOOT_SRC="$(wslpath -w "${UBOOT_SRC}")"
        if git.exe -C "${WIN_UBOOT_SRC}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            HOST_GIT="win_git"
        fi
    fi
    if [[ "${HOST_GIT}" == "win_git" ]]; then
        git.exe -C "${WIN_UBOOT_SRC}" diff --binary HEAD > "${BUILD_TMP}/worktree.patch"
        git.exe -C "${WIN_UBOOT_SRC}" ls-files --others --exclude-standard | tr -d '\r' > "${BUILD_TMP}/untracked.list"
    else
        git -C "${UBOOT_SRC}" diff --binary HEAD > "${BUILD_TMP}/worktree.patch"
        git -C "${UBOOT_SRC}" ls-files --others --exclude-standard > "${BUILD_TMP}/untracked.list"
    fi
    if [[ -s "${BUILD_TMP}/worktree.patch" ]]; then
        echo "[prep] Applying uncommitted working-tree changes from ${UBOOT_SRC}..."
        git -C "${BUILD_TMP}/src" apply "${BUILD_TMP}/worktree.patch"
    fi
    if [[ -s "${BUILD_TMP}/untracked.list" ]]; then
        while IFS= read -r relpath; do
            [[ -n "${relpath}" && -f "${UBOOT_SRC}/${relpath}" ]] || continue
            mkdir -p "${BUILD_TMP}/src/$(dirname "${relpath}")"
            cp -f "${UBOOT_SRC}/${relpath}" "${BUILD_TMP}/src/${relpath}"
        done < "${BUILD_TMP}/untracked.list"
    fi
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

    if [[ -z "${TFA_SRC:-}" && -d "${DEVKIT_ROOT}/scratch/shared/trusted-firmware-a" ]]; then
        TFA_SRC="${DEVKIT_ROOT}/scratch/shared/trusted-firmware-a"
    fi
    if [[ -z "${OPTEE_SRC:-}" && -d "${DEVKIT_ROOT}/scratch/shared/optee_os" ]]; then
        OPTEE_SRC="${DEVKIT_ROOT}/scratch/shared/optee_os"
    fi
    if [[ -z "${QTISECLIB_PATH:-}" ]]; then
        for qcand in \
            "${DEVKIT_ROOT}/scratch/shared/libqtisec.a" \
            "${DEVKIT_ROOT}/release/shared/libqtisec.a" \
            "${DEVKIT_ROOT}/scratch/shared/fv01-openfw-el2-bootchain/libqtisec.a"; do
            if [[ -f "${qcand}" ]]; then
                QTISECLIB_PATH="${qcand}"
                break
            fi
        done
    fi

    if [[ -n "${TFA_SRC:-}" && -d "${TFA_SRC}" && -n "${OPTEE_SRC:-}" && -d "${OPTEE_SRC}" ]]; then
        if [[ -z "${QTISECLIB_PATH:-}" || ! -f "${QTISECLIB_PATH}" ]]; then
            echo "ERROR: QTISECLIB_PATH (sc7280/kodiak libqtisec.a) is required to build bootable FV01 TF-A BL31." >&2
            exit 1
        fi
        echo "[2/2] Building TF-A v2.15 (BL2/BL31) + OP-TEE v4.11 (BL32) from source and assembling bl2.mbn & fip.elf..."
        cp -a "${TFA_SRC}" "${BUILD_TMP}/tfa-src"
        cp -a "${OPTEE_SRC}" "${BUILD_TMP}/optee-src"

        TFA_PATCH="${DEVKIT_ROOT}/uefi/tfa-optee/tfa-kodiak-fv01-disable-eud.patch"
        if [[ -f "${TFA_PATCH}" ]]; then
            if ! (cd "${BUILD_TMP}/tfa-src" && tr -d '\r' < "${TFA_PATCH}" | patch -p1 -R --dry-run -s >/dev/null 2>&1); then
                (cd "${BUILD_TMP}/tfa-src" && tr -d '\r' < "${TFA_PATCH}" | patch -p1)
            fi
        fi
        OPTEE_PATCH="${DEVKIT_ROOT}/uefi/tfa-optee/optee-kodiak-lpass-fv01-usb_eud.patch"
        if [[ -f "${OPTEE_PATCH}" ]]; then
            if ! (cd "${BUILD_TMP}/optee-src" && tr -d '\r' < "${OPTEE_PATCH}" | patch -p1 -R --dry-run -s >/dev/null 2>&1); then
                (cd "${BUILD_TMP}/optee-src" && tr -d '\r' < "${OPTEE_PATCH}" | patch -p1)
            fi
        fi

        make -C "${BUILD_TMP}/tfa-src" BUILD_BASE="${BUILD_TMP}/tfa" CROSS_COMPILE="${CROSS_COMPILE}" \
            E=0 PLAT=rb3gen2 SPD=opteed QTISECLIB_PATH="${QTISECLIB_PATH}" QTI_RUNTIME_UART=1 \
            -j"$(nproc)" bl2 bl31 fiptool
        make -C "${BUILD_TMP}/optee-src" O="${BUILD_TMP}/optee" \
            CROSS_COMPILE="${CROSS_COMPILE}" CROSS_COMPILE64="${CROSS_COMPILE}" \
            PLATFORM=qcom-kodiak CFG_ARM64_core=y CFG_USER_TA_TARGETS=ta_arm64 CFG_WERROR=n \
            -j"$(nproc)"

        cp -f "${BUILD_TMP}/tfa/rb3gen2/release/bl31.bin" "${OUT_DIR}/bl31.bin"
        cp -f "${BUILD_TMP}/optee/core/tee-raw.bin" "${OUT_DIR}/tee-raw.bin"

        if [[ -x "${BUILD_TMP}/tfa-src/tools/fiptool/fiptool" ]]; then
            "${BUILD_TMP}/tfa-src/tools/fiptool/fiptool" create \
                --soc-fw "${OUT_DIR}/bl31.bin" \
                --tos-fw "${OUT_DIR}/tee-raw.bin" \
                --nt-fw "${OUT_DIR}/u-boot-fv01.bin" \
                "${OUT_DIR}/fip.bin"
        else
            python3 - "${OUT_DIR}/bl31.bin" "${OUT_DIR}/tee-raw.bin" "${OUT_DIR}/u-boot-fv01.bin" "${OUT_DIR}/fip.bin" <<'FIP_PY'
import struct, sys
from pathlib import Path

items = [
    (bytes.fromhex("47d4086d4cfe98469b952950cbbd5a00"), Path(sys.argv[1]).read_bytes()),
    (bytes.fromhex("05d0e18953dc13478d2b500a4b7a3e38"), Path(sys.argv[2]).read_bytes()),
    (bytes.fromhex("d6d0eea7fcead54b97829934f234b6e4"), Path(sys.argv[3]).read_bytes()),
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
FIP_PY
        fi

        python3 - "${WORK_SRC}/tools/qcom/mkmbn" "${BUILD_TMP}/tfa/rb3gen2/release/bl2/bl2.elf" "${OUT_DIR}/bl2.mbn" <<'PY'
import struct, sys
sys.path.insert(0, sys.argv[1])
import elf, hashseg

raw = open(sys.argv[2], "rb").read()
magic, ei_class, ei_data, ei_ver, os_abi, abi_ver = struct.unpack_from("<4s5B7x", raw, 0)
if magic != b"\x7fELF" or ei_class != 2 or ei_data != 1:
    raise SystemExit("bl2.elf is not a 64-bit little-endian ELF")
(
    e_type, e_machine, e_version, e_entry, e_phoff, _e_shoff,
    e_flags, _e_ehsize, e_phentsize, e_phnum, e_shentsize, _e_shnum, _e_shstrndx,
) = struct.unpack_from("<HHIQQQIHHHHHH", raw, 16)
eh = elf.Ehdr()
eh.ei_class, eh.ei_data, eh.ei_version, eh.ei_os_abi, eh.ei_abi_version = ei_class, ei_data, ei_ver, os_abi, abi_ver
eh.e_type, eh.e_machine, eh.e_version, eh.e_entry = e_type, e_machine, e_version, e_entry
eh.e_phoff, eh.e_shoff, eh.e_flags, eh.e_ehsize = 64, 0, e_flags, 64
eh.e_phentsize, eh.e_phnum, eh.e_shentsize = 56, e_phnum, e_shentsize
phdrs = []
view = memoryview(raw)
for i in range(e_phnum):
    ph = elf.Phdr.parse(raw, e_phoff + i * e_phentsize, ei_class)
    if ph.p_filesz and ph.p_offset:
        ph.data = bytes(view[ph.p_offset : ph.p_offset + ph.p_filesz])
    phdrs.append(ph)
mbn_elf = elf.Elf(eh, phdrs)
hashseg.generate(mbn_elf, 6, 0x07)  # MBNv6 SwId.tz = 0x07 for tz_a
with open(sys.argv[3], "wb") as out_fh:
    mbn_elf.save(out_fh)
PY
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
    [[ -f "${OUT_DIR}/bl31.bin" ]] && SHAS+=("${OUT_DIR}/bl31.bin")
    [[ -f "${OUT_DIR}/tee-raw.bin" ]] && SHAS+=("${OUT_DIR}/tee-raw.bin")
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

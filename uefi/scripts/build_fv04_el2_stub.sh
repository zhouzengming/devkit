#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-3-Clause
# Reproducible builder for FV04 (QCS8550) open-source hyp_a EL2 passthrough stub.
#
# Builds uefi/el2-stub/fv04 in an isolated temporary directory, packs a
# Qualcomm MBNv7 ELF64 image (entry = 0x80000000, sw_id = 0x15) into
# scratch/fv04/images/qcs8550-el2-stub.mbn, and cleans up intermediate objects.
#
# SAFETY WARNING:
#   DO NOT flash qcs8550-el2-stub.mbn to /dev/sde5 (hyp_a) on production-fused
#   QCS8550 (KalamaP) silicon! Hardware TME-L (`ImageAuthPblUtils.cpp` @
#   0x20440158) enforces Qualcomm SRoT Root CA 6 signature on sw_id = 0x15 even
#   when OEM Secure Boot is Off.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEVKIT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
STUB_SRC="${DEVKIT_ROOT}/uefi/el2-stub/fv04"
OUT_DIR="${OUT_DIR:-${DEVKIT_ROOT}/scratch/fv04/images}"
BUILD_TMP="$(mktemp -d /tmp/fv04-el2-stub.XXXXXX)"
trap 'rm -rf "${BUILD_TMP}"' EXIT

CROSS_COMPILE="${CROSS_COMPILE:-aarch64-linux-gnu-}"

echo "[1/3] Compiling QCS8550 EL2 passthrough stub (entry=0x80000000)..."
make -C "${STUB_SRC}" BUILD_DIR="${BUILD_TMP}" CROSS_COMPILE="${CROSS_COMPILE}" all

echo "[2/3] Packing MBNv7 ELF64 container (sw_id=0x15)..."
mkdir -p "${OUT_DIR}"
python3 "${DEVKIT_ROOT}/tools/bootimg/pack_mbn_v7.py" \
    --input "${BUILD_TMP}/qcs8550-el2-stub.elf" \
    --output "${OUT_DIR}/qcs8550-el2-stub.mbn" \
    --sw-id 0x15

cp "${BUILD_TMP}/qcs8550-el2-stub.disasm" "${OUT_DIR}/qcs8550-el2-stub.disasm"

echo "[3/3] Verifying ELF64 entry, secondary entry @ 0x800000f8, and SHA-256..."
grep -E "<_start>:|<_secondary_entry>:|<el2_cpu_init>:" "${OUT_DIR}/qcs8550-el2-stub.disasm"
sha256sum "${OUT_DIR}/qcs8550-el2-stub.mbn"

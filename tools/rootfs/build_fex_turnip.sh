#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
set -euo pipefail
export LC_ALL=C

if (( $# < 2 || $# > 3 )); then
    echo "Usage: $0 mesa-26.3.2.tar.xz OUTPUT_DIR [MESON_X86_64_CROSS_FILE]" >&2
    exit 2
fi

archive=$(realpath -e -- "$1")
output=$(realpath -m -- "$2")
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
patch_file="$repo/rootfs/common/userspace-src/mesa-turnip-view-min-lod.patch"
archive_sha256=a517285df253e605b5f5cb3ed600c2b2d44540e32ce46aa118d244bec89b103d

cross_args=()
strip_tool=strip
if (( $# == 3 )); then
    cross_args=(--cross-file "$(realpath -e -- "$3")")
    strip_tool=x86_64-linux-gnu-strip
elif [[ $(uname -m) != x86_64 ]]; then
    echo "Supply a Meson x86_64 cross file on non-x86_64 hosts" >&2
    exit 2
fi

printf '%s  %s\n' "$archive_sha256" "$archive" | sha256sum -c --
work=$(mktemp -d -- "${TMPDIR:-/var/tmp}/devkit-fex-turnip.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
timeout 90s tar --no-same-owner -xJf "$archive" -C "$work"
cd -- "$work/mesa-26.3.2"
git apply --check "$patch_file"
git apply "$patch_file"

protocols=wayland-protocols-1.49.tar.xz
protocol_sha256=ec4c8f74942d6dff7ace8b4ce4764f0ef9ff618a935d974ea77edee2ad240b14
protocol_cache="$PWD/subprojects/packagecache/$protocols"
mkdir -p -- "$(dirname -- "$protocol_cache")"
if [[ -n ${WAYLAND_PROTOCOLS_ARCHIVE:-} ]]; then
    cp -- "$WAYLAND_PROTOCOLS_ARCHIVE" "$protocol_cache"
else
    curl --fail --location --connect-timeout 10 --max-time 90 \
        "https://gitlab.freedesktop.org/wayland/wayland-protocols/-/releases/1.49/downloads/$protocols" \
        -o "$protocol_cache"
fi
printf '%s  %s\n' "$protocol_sha256" "$protocol_cache" | sha256sum -c --

timeout 180s meson setup build --wrap-mode=nodownload "${cross_args[@]}" \
    -Dbuildtype=release -Db_ndebug=true \
    -Dvulkan-drivers=freedreno -Dfreedreno-kmds=msm -Dgallium-drivers= \
    -Dplatforms=x11,wayland -Dglx=disabled -Degl=disabled -Dgbm=disabled -Dopengl=false \
    -Dgles1=disabled -Dgles2=disabled -Dllvm=disabled -Dvulkan-layers= -Dtools= \
    -Dvideo-codecs= -Dbuild-tests=false -Dzstd=enabled
library=src/freedreno/vulkan/libvulkan_freedreno.so
timeout 900s ninja -C build "$library"
"$strip_tool" -o "$work/libvulkan_freedreno.so" "build/$library"
header=$(readelf -h "$work/libvulkan_freedreno.so")
grep -qE 'Class:.*ELF64' <<< "$header"
grep -qE 'Machine:.*Advanced Micro Devices X86-64' <<< "$header"

mkdir -p -- "$output"
install -m 0644 -- "$work/libvulkan_freedreno.so" "$output/libvulkan_freedreno.so"
cd -- "$output"
sha256sum libvulkan_freedreno.so > SHA256SUMS.txt
cat SHA256SUMS.txt

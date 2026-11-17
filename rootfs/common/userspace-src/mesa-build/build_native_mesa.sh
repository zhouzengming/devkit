#!/bin/sh
set -eu
R=/data/fv01-build/gpu-userspace-20261107
P=$R/install
cd "$R"
trap 'result=$?; if [ "$result" -ne 0 ]; then printf "exit=%s\n" "$result" > failed; fi' EXIT
date -Is > started
uname -a > build-host.txt
sha256sum -c sources.sha256
export PATH=/opt/gcc-11.2/bin:$R/python-tools/bin:$PATH
export LD_LIBRARY_PATH=/opt/gcc-11.2/lib64:${LD_LIBRARY_PATH:-}
export PYTHONPATH=$R/python-tools${PYTHONPATH:+:$PYTHONPATH}
export PKG_CONFIG_PATH=$P/lib/pkgconfig:$P/share/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}
export CC=gcc CXX=g++
gcc --version >> build-host.txt
printf 'python-tools\n' > stage
if [ ! -x "$R/python-tools/bin/meson" ]; then
    python3 -m pip install --disable-pip-version-check --target "$R/python-tools" \
        'meson==1.3.2' 'ninja==1.11.1' 'packaging==24.2' > python-tools.log 2>&1
fi
[ -d libdrm-2.4.124 ] || tar xf libdrm-2.4.124.tar.xz
[ -d mesa-24.3.4 ] || tar xf mesa-24.3.4.tar.xz
python3 "$R/patch_mesa_gcc11.py" > mesa-patch.log 2>&1
printf 'libdrm-configure\n' > stage
if [ ! -f drm-build/build.ninja ]; then
  meson setup drm-build libdrm-2.4.124 --prefix="$P" --libdir=lib \
    -Dbuildtype=release -Dintel=disabled -Dradeon=disabled -Damdgpu=disabled \
    -Dnouveau=disabled -Dvmwgfx=disabled -Dvc4=disabled -Dfreedreno=enabled \
    -Detnaviv=disabled -Dtegra=disabled -Domap=disabled -Dexynos=disabled \
    -Dtests=false -Dman-pages=disabled -Dvalgrind=disabled > drm-configure.log 2>&1
fi
printf 'libdrm-build\n' > stage
ninja -C drm-build -j2 > drm-build.log 2>&1
ninja -C drm-build install >> drm-build.log 2>&1
printf 'mesa-configure\n' > stage
MESA_RECONFIGURE=
[ ! -f mesa-build/build.ninja ] || MESA_RECONFIGURE=--reconfigure
meson setup $MESA_RECONFIGURE mesa-build mesa-24.3.4 --prefix="$P" --libdir=lib \
    -Dbuildtype=release -Doptimization=2 -Db_ndebug=true \
    -Dplatforms= -Dgallium-drivers=freedreno -Dvulkan-drivers=freedreno \
    -Dfreedreno-kmds=msm -Degl=enabled -Dgles1=disabled -Dgles2=enabled \
    -Dglx=disabled -Dglvnd=disabled -Dgbm=enabled -Dllvm=disabled \
    -Ddraw-use-llvm=false -Dzstd=disabled -Dvalgrind=disabled \
    -Dlibunwind=disabled -Dlmsensors=disabled -Dgallium-va=disabled \
    -Dgallium-vdpau=disabled -Dgallium-opencl=disabled -Dgallium-rusticl=false \
    -Dbuild-tests=false -Dintel-clc=auto -Dvideo-codecs= \
    > mesa-configure.log 2>&1
printf 'mesa-build\n' > stage
ninja -C mesa-build -j2 > mesa-build.log 2>&1
ninja -C mesa-build install >> mesa-build.log 2>&1
find "$P" -type f -exec sha256sum '{}' + > installed.sha256
date -Is > finished
printf 'MESA_NATIVE_BUILD_OK\n' > stage
sync

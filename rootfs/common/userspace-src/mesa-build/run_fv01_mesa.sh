#!/bin/sh
set -eu
R=/data/fv01-build/gpu-userspace-20261107
P=$R/install
export LD_LIBRARY_PATH=$P/lib:/opt/gcc-11.2/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
export LIBGL_DRIVERS_PATH=$P/lib/dri
export MESA_LOADER_DRIVER_OVERRIDE=msm
export LIBGL_ALWAYS_SOFTWARE=false
export EGL_PLATFORM=${EGL_PLATFORM:-surfaceless}
ICD=$P/share/vulkan/icd.d/freedreno_icd.aarch64.json
if [ -f "$ICD" ]; then
    export VK_DRIVER_FILES=$ICD VK_ICD_FILENAMES=$ICD
fi
exec "$@"

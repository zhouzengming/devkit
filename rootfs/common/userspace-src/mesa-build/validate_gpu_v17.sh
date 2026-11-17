#!/bin/sh
set -u
R=/data/fv01-build/gpu-userspace-20261107
E=/data/fv01-build/gpu-ubwc-20261107
if [ "$(uname -r)" != 7.3.1-fv01-wip ]; then
    echo 'Expected the temporary 7.3.1 kernel; refusing to validate factory GPU'
    exit 42
fi
date -Is > "$E/v17-validation.started"
uname -a > "$E/v17-validation-uname.txt"
dmesg > "$E/v17-mesa24-before-dmesg.txt"
sh "$R/run_fv01_mesa.sh" stdbuf -oL -eL timeout 40s \
    "$R/gpu_gles31_check" "$E/v17-mesa24-render.ppm" > "$E/v17-mesa24-gles31.log" 2>&1
gles=$?
sh "$R/run_fv01_mesa.sh" stdbuf -oL -eL timeout 20s \
    python3 "$R/gpu_vulkan_probe.py" > "$E/v17-mesa24-vulkan.log" 2>&1
vulkan=$?
printf 'GLES_EXIT=%s\nVULKAN_ENUM_EXIT=%s\n' "$gles" "$vulkan" > "$E/v17-validation-exit.txt"
dmesg > "$E/v17-mesa24-after-dmesg.txt"
date -Is > "$E/v17-validation.finished"
sync
cat "$E/v17-validation-uname.txt" "$E/v17-validation-exit.txt" \
    "$E/v17-mesa24-gles31.log" "$E/v17-mesa24-vulkan.log"
[ "$gles" -eq 0 ] && [ "$vulkan" -eq 0 ]

#!/bin/sh
set -u
OUT=${1:?Usage: validate_gpu_regression.sh NEW_OUTPUT_DIRECTORY}
R=/data/fv01-build/gpu-userspace-20261107
if [ "$(uname -r)" != 7.3.1-fv01-wip ]; then
    echo 'Expected the temporary 7.3.1 kernel' >&2
    exit 42
fi
mkdir "$OUT" || exit 43
date -Is > "$OUT/started"
uname -a > "$OUT/uname.txt"
dmesg > "$OUT/dmesg-before.txt"
sh "$R/run_fv01_mesa.sh" stdbuf -oL -eL timeout 40s \
    "$R/gpu_gles31_check" "$OUT/render.ppm" > "$OUT/gles31.log" 2>&1
gles=$?
printf 'GLES_EXIT=%s\n' "$gles" > "$OUT/exit.txt"
dmesg > "$OUT/dmesg-after.txt"
date -Is > "$OUT/finished"
chmod -R a+rX "$OUT"
sync
cat "$OUT/uname.txt" "$OUT/exit.txt" "$OUT/gles31.log"
[ "$gles" -eq 0 ]

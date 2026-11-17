#!/bin/bash
set -euo pipefail

TASK=/data/fv01-build
VER=7.3.1
SRC=$TASK/linux-$VER-src-complete
PORT=$TASK/fv01-port
BUILD=$TASK/build-fv01-full-static-$VER
LOG=$TASK/build-fv01-full-static-$VER.log

test "$(uname -m)" = aarch64
test -f "$SRC/Makefile"
mkdir -p "$BUILD"

cp "$PORT/drivers/fv01-fan.c" "$SRC/drivers/hwmon/fv01-fan.c"
cp "$PORT/bindings/faiot,fv01-fan.yaml" "$SRC/Documentation/devicetree/bindings/hwmon/"
cp "$PORT/dts/"*.dts "$PORT/dts/"*.dtsi "$SRC/arch/arm64/boot/dts/qcom/"

python3 - "$SRC" <<'PY'
from pathlib import Path
import sys
src = Path(sys.argv[1])

path = src / 'drivers/net/Kconfig'
text = path.read_text()
if 'config FV01_TC956X_DEPS\n' not in text:
    text += '''\nconfig FV01_TC956X_DEPS\n\tbool "FV01 TC956x external driver prerequisites"\n\tdepends on PCI && NETDEVICES\n\tselect PHYLINK\n\tselect PTP_1588_CLOCK\n\tselect PAGE_POOL\n\thelp\n\t  Export APIs required by the separately built TC956x driver.\n'''
path.write_text(text)

path = src / 'drivers/hwmon/Kconfig'
text = path.read_text()
if 'config FV01_FAN\n' not in text:
    marker = 'config SENSORS_PWM_FAN\n'
    text = text.replace(marker, '''config FV01_FAN\n\ttristate "FV01 vendor fan ABI (experimental)"\n\tdepends on PWM && GPIOLIB && OF && THERMAL\n\thelp\n\t  FV01 power/duty attributes using the upstream PWM framework.\n\n''' + marker, 1)
path.write_text(text)

path = src / 'drivers/hwmon/Makefile'
text = path.read_text()
if 'CONFIG_FV01_FAN' not in text:
    path.write_text(text + '\nobj-$(CONFIG_FV01_FAN) += fv01-fan.o\n')

path = src / 'arch/arm64/boot/dts/qcom/Makefile'
text = path.read_text()
if 'qcs6490-fv01-wip.dtb' not in text:
    path.write_text(text + '\ndtb-$(CONFIG_ARCH_QCOM) += qcs6490-fv01-wip.dtb\n')
PY

if [ ! -f "$BUILD/.config" ]; then
  cp "$TASK/build-fv01-wip-7.3.1/.config" "$BUILD/.config"
fi

cd "$SRC"
scripts/kconfig/merge_config.sh -m -O "$BUILD" \
  "$BUILD/.config" "$PORT/fv01-core.config" "$PORT/fv01-full-static.config" \
  > "$LOG.config-merge" 2>&1
make O="$BUILD" ARCH=arm64 olddefconfig >> "$LOG" 2>&1

python3 - "$BUILD/.config" "$PORT/fv01-core.config" "$PORT/fv01-full-static.config" <<'PY'
from pathlib import Path
import json, sys
def parse(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if line.startswith('CONFIG_') and '=' in line:
            k, v = line.split('=', 1)
            out[k] = v
    return out
actual = parse(sys.argv[1])
requested = {}
for p in sys.argv[2:]:
    requested.update(parse(p))
bad = {}
for k, v in requested.items():
    if actual.get(k, 'n') != v:
        bad[k] = {'requested': v, 'actual': actual.get(k, 'n')}
Path(sys.argv[1] + '.requirements.json').write_text(json.dumps({'requested': len(requested), 'mismatches': bad}, indent=2))
if bad:
    raise SystemExit('Unresolved kernel config requirements: ' + json.dumps(bad, sort_keys=True))
PY

# Low parallelism is deliberate: keep the board quiet.
make -j2 O="$BUILD" ARCH=arm64 Image qcom/qcs6490-fv01-wip.dtb modules >> "$LOG" 2>&1
sha256sum "$BUILD/arch/arm64/boot/Image" \
  "$BUILD/arch/arm64/boot/dts/qcom/qcs6490-fv01-wip.dtb" \
  "$BUILD/.config" | tee "$TASK/build-fv01-full-static-$VER.sha256"
printf 'BUILD_OK\n' >> "$LOG"

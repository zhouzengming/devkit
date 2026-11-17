#!/bin/bash
# Run only on FV01. Builds an explicitly incomplete port; never installs it.
set -euo pipefail
TASK=/data/fv01-build
SRC=$TASK/linux-6.18.60-src
PORT=$TASK/fv01-port
BUILD=$TASK/build-fv01-wip
test "$(uname -m)" = aarch64
test -f "$SRC/arch/arm64/boot/dts/qcom/sc7280.dtsi"
mkdir -p "$BUILD"
cp "$PORT/drivers/fv01-fan.c" "$SRC/drivers/hwmon/fv01-fan.c"
cp "$PORT/bindings/faiot,fv01-fan.yaml" "$SRC/Documentation/devicetree/bindings/hwmon/"
cp "$PORT/dts/"*.dts "$PORT/dts/"*.dtsi "$SRC/arch/arm64/boot/dts/qcom/"
python3 - "$SRC" <<'PY'
from pathlib import Path
import sys
src=Path(sys.argv[1])
path=src/'drivers/net/Kconfig'
text=path.read_text()
if 'config FV01_TC956X_DEPS\n' not in text:
    text+='\nconfig FV01_TC956X_DEPS\n\tbool "FV01 TC956x external driver prerequisites"\n\tdepends on PCI && NETDEVICES\n\tselect PHYLINK\n\tselect PTP_1588_CLOCK\n\tselect PAGE_POOL\n\thelp\n\t  Export PHYlink, PTP and page pool APIs for the external TC956x driver.\n'
# Upgrade an earlier deployment of this local dependency selector in place.
text=text.replace('select PTP_1588_CLOCK\n\thelp\n\t  Export PHYlink and PTP APIs for the separately built TC956x driver.',
                  'select PTP_1588_CLOCK\n\tselect PAGE_POOL\n\thelp\n\t  Export PHYlink, PTP and page pool APIs for the external TC956x driver.')
path.write_text(text)
path=src/'drivers/hwmon/Kconfig'
text=path.read_text()
if 'config FV01_FAN\n' not in text:
    text=text.replace('config SENSORS_PWM_FAN\n','config FV01_FAN\n\ttristate "FV01 vendor fan ABI (experimental)"\n\tdepends on PWM && GPIOLIB && OF && THERMAL\n\thelp\n\t  FV01 power/duty attributes using the upstream PWM framework.\n\nconfig SENSORS_PWM_FAN\n')
    assert 'config FV01_FAN\n' in text
    path.write_text(text)
path=src/'drivers/hwmon/Makefile'
text=path.read_text()
if 'CONFIG_FV01_FAN' not in text:
    path.write_text(text+'\nobj-$(CONFIG_FV01_FAN) += fv01-fan.o\n')
path=src/'arch/arm64/boot/dts/qcom/Makefile'
text=path.read_text()
if 'qcs6490-fv01-wip.dtb' not in text:
    path.write_text(text+'\ndtb-$(CONFIG_ARCH_QCOM) += qcs6490-fv01-wip.dtb\n')
PY
if ! test -f "$BUILD/.config"; then
    cp "$TASK/build-min/.config" "$BUILD/.config"
fi
cd "$SRC"
scripts/kconfig/merge_config.sh -m -O "$BUILD" "$BUILD/.config" "$PORT/fv01-core.config"
make O="$BUILD" ARCH=arm64 olddefconfig
python3 - "$BUILD/.config" "$PORT/fv01-core.config" <<'PY'
from pathlib import Path
import json
import sys
def parse(path):
    return dict(line.split('=',1) for line in Path(path).read_text().splitlines() if line.startswith('CONFIG_') and '=' in line)
actual=parse(sys.argv[1])
requested=parse(sys.argv[2])
bad={key:{'requested':value,'actual':actual.get(key,'n')} for key,value in requested.items() if actual.get(key,'n')!=value}
Path(sys.argv[1]+'.requirements.json').write_text(json.dumps({'requested':len(requested),'mismatches':bad},indent=2))
if bad:
    raise SystemExit('Unresolved kernel config requirements: '+json.dumps(bad))
PY
make -j8 O="$BUILD" ARCH=arm64 Image qcom/qcs6490-fv01-wip.dtb modules
sha256sum "$BUILD/arch/arm64/boot/Image" "$BUILD/arch/arm64/boot/dts/qcom/qcs6490-fv01-wip.dtb" "$BUILD/.config"

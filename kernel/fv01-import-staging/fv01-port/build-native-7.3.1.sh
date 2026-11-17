#!/bin/bash
set -euo pipefail
TASK=/data/fv01-build
VER=7.3.1
SRC=$TASK/linux-$VER-src-complete
PORT=$TASK/fv01-port
BUILD=$TASK/build-fv01-wip-$VER
LOG=$TASK/build-fv01-wip-$VER.log

test "$(uname -m)" = aarch64
mkdir -p "$BUILD"
if [ ! -d "$SRC/.git" ] && [ ! -f "$SRC/Makefile" ]; then
  mkdir -p "$TASK/downloads"
  if [ ! -f "$TASK/downloads/linux-$VER.tar.xz" ]; then
    curl -L --fail --retry 3 -o "$TASK/downloads/linux-$VER.tar.xz" "https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-$VER.tar.xz"
  fi
  mkdir -p "$SRC"
  tar -xJf "$TASK/downloads/linux-$VER.tar.xz" --strip-components=1 -C "$SRC"
fi
test -f "$SRC/Makefile"
test -d "$SRC/drivers/hwmon"
test -d "$SRC/drivers/pwm"
test -d "$SRC/drivers/thermal"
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
    text += '\nconfig FV01_TC956X_DEPS\n\tbool "FV01 TC956x external driver prerequisites"\n\tdepends on PCI && NETDEVICES\n\tselect PHYLINK\n\tselect PTP_1588_CLOCK\n\tselect PAGE_POOL\n\thelp\n\t  Export APIs required by the separately built TC956x driver.\n'
path.write_text(text)
path=src/'drivers/hwmon/Kconfig'
text=path.read_text()
if 'config FV01_FAN\n' not in text:
    marker='config SENSORS_PWM_FAN\n'
    if marker not in text:
        raise SystemExit('SENSORS_PWM_FAN marker missing')
    text=text.replace(marker,'config FV01_FAN\n\ttristate "FV01 vendor fan ABI (experimental)"\n\tdepends on PWM && GPIOLIB && OF && THERMAL\n\thelp\n\t  FV01 power/duty attributes using the upstream PWM framework.\n\n'+marker,1)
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
if [ ! -f "$BUILD/.config" ]; then
  if [ -f "$TASK/build-fv01-wip/.config" ]; then cp "$TASK/build-fv01-wip/.config" "$BUILD/.config"; else make -C "$SRC" ARCH=arm64 defconfig O="$BUILD"; fi
fi
cd "$SRC"
scripts/kconfig/merge_config.sh -m -O "$BUILD" "$BUILD/.config" "$PORT/fv01-core.config"
make O="$BUILD" ARCH=arm64 olddefconfig
make -j8 O="$BUILD" ARCH=arm64 Image qcom/qcs6490-fv01-wip.dtb modules
sha256sum "$BUILD/arch/arm64/boot/Image" "$BUILD/arch/arm64/boot/dts/qcom/qcs6490-fv01-wip.dtb" "$BUILD/.config" | tee "$TASK/build-fv01-wip-$VER.sha256"

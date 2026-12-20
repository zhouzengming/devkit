# SPDX-License-Identifier: GPL-2.0-only
# FV04 (QCS8550) Qualcomm QAIRT / QNN / FastRPC DSP environment (Hexagon HTP v73)
export QNN_SDK_ROOT=/opt/qairt
export QAIRT_SDK_ROOT=/opt/qairt
export ADSP_LIBRARY_PATH="/opt/qairt/lib/hexagon-v73/unsigned;/dsp/cdsp;/usr/lib/dsp;/usr/local/share/fastrpc_test/v73"
export DSP_LIBRARY_PATH="/opt/qairt/lib/hexagon-v73/unsigned;/dsp/cdsp;/usr/lib/dsp;/usr/local/share/fastrpc_test/v73"
case ":$PATH:" in
    *":/opt/qairt/bin/aarch64-oe-linux-gcc11.2:"*) ;;
    *)
        if [ -d /opt/qairt/bin/aarch64-oe-linux-gcc11.2 ]; then
            export PATH="/opt/qairt/bin/aarch64-oe-linux-gcc11.2:$PATH"
        fi
        ;;
esac

# SPDX-License-Identifier: GPL-2.0-only
# Qualcomm FV01 / FV04 / Multi-SKU Dynamic QAIRT / QNN / FastRPC DSP Environment
export QNN_SDK_ROOT=/opt/qairt
export QAIRT_SDK_ROOT=/opt/qairt
export SNPE_ROOT=/opt/qairt

_qcom_fv_htp_ver=""
if [ -r /sys/devices/soc0/soc_id ]; then
    case "$(tr -d '\0\r\n ' < /sys/devices/soc0/soc_id 2>/dev/null)" in
        519|536|600|601|603) _qcom_fv_htp_ver="v73" ;;
        475|497|498|515)     _qcom_fv_htp_ver="v68" ;;
    esac
fi
if [ -z "$_qcom_fv_htp_ver" ] && [ -r /sys/devices/soc0/machine ]; then
    case "$(tr '[:lower:]' '[:upper:]' < /sys/devices/soc0/machine 2>/dev/null)" in
        *8550*)              _qcom_fv_htp_ver="v73" ;;
        *6490*|*7280*)       _qcom_fv_htp_ver="v68" ;;
    esac
fi
if [ -z "$_qcom_fv_htp_ver" ]; then
    for _qdir in /opt/qairt/lib/hexagon-v*/unsigned; do
        if [ -d "$_qdir" ]; then
            _qcom_fv_htp_ver="${_qdir%/unsigned}"
            _qcom_fv_htp_ver="${_qcom_fv_htp_ver##*hexagon-}"
            break
        fi
    done
fi

_qcom_fv_dsp_path=""
if [ -n "$_qcom_fv_htp_ver" ] && [ -d "/opt/qairt/lib/hexagon-${_qcom_fv_htp_ver}/unsigned" ]; then
    _qcom_fv_dsp_path="/opt/qairt/lib/hexagon-${_qcom_fv_htp_ver}/unsigned"
else
    for _qdir in /opt/qairt/lib/hexagon-v*/unsigned; do
        if [ -d "$_qdir" ]; then
            _qcom_fv_dsp_path="${_qcom_fv_dsp_path:+${_qcom_fv_dsp_path};}${_qdir}"
        fi
    done
fi
for _sdir in /dsp/cdsp /usr/lib/dsp ${_qcom_fv_htp_ver:+/usr/local/share/fastrpc_test/${_qcom_fv_htp_ver}} /dsp; do
    if [ -d "$_sdir" ]; then
        _qcom_fv_dsp_path="${_qcom_fv_dsp_path:+${_qcom_fv_dsp_path};}${_sdir}"
    fi
done
if [ -z "$_qcom_fv_dsp_path" ]; then
    _qcom_fv_dsp_path="/dsp/cdsp;/usr/lib/dsp"
fi
export ADSP_LIBRARY_PATH="$_qcom_fv_dsp_path"
export DSP_LIBRARY_PATH="$_qcom_fv_dsp_path"

if [ -d /opt/qairt/lib/python ]; then
    case ":${PYTHONPATH:-}:" in
        *":/opt/qairt/lib/python:"*) ;;
        *) export PYTHONPATH="/opt/qairt/lib/python${PYTHONPATH:+:$PYTHONPATH}" ;;
    esac
fi

for _qbin in /opt/qairt/bin/aarch64-oe-linux-gcc9* \
             /opt/qairt/bin/aarch64-ubuntu* \
             /opt/qairt/bin/aarch64-oe-linux-gcc1[1-9]*; do
    if [ -d "$_qbin" ]; then
        case ":$PATH:" in
            *":${_qbin}:"*) ;;
            *) export PATH="${_qbin}:$PATH" ;;
        esac
    fi
done
for _qbin in /opt/qairt/bin/aarch64-*linux* /opt/qairt/bin/aarch64-ubuntu*; do
    if [ -d "$_qbin" ]; then
        case "$_qbin" in
            *android*|*windows*) continue ;;
        esac
        case ":$PATH:" in
            *":${_qbin}:"*) ;;
            *) export PATH="$PATH:${_qbin}" ;;
        esac
    fi
done
unset _qcom_fv_htp_ver _qcom_fv_dsp_path _qdir _sdir _qbin

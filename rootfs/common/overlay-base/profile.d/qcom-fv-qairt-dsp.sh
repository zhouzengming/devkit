# SPDX-License-Identifier: GPL-2.0-only
# Qualcomm FV01 / FV04 / Multi-SKU Dynamic QAIRT / QNN / FastRPC DSP Environment
# Uses Qualcomm Package Manager (QPM3) canonical path: /opt/qcom/aistack/qairt/<version>

_qcom_fv_qairt_root=""
if [ -n "${QAIRT_SDK_ROOT:-}" ] && [ -d "${QAIRT_SDK_ROOT}" ]; then
    _qcom_fv_qairt_root="${QAIRT_SDK_ROOT%/}"
elif [ -d /opt/qcom/aistack/qairt ]; then
    _qcom_fv_qairt_root="$(
        find /opt/qcom/aistack/qairt -mindepth 1 -maxdepth 1 -type d 2>/dev/null \
            | LC_ALL=C sort -V \
            | tail -n 1
    )"
fi

if [ -n "$_qcom_fv_qairt_root" ] && [ -d "$_qcom_fv_qairt_root" ]; then
    export QAIRT_SDK_ROOT="$_qcom_fv_qairt_root"
    export QNN_SDK_ROOT="$_qcom_fv_qairt_root"
    export SNPE_ROOT="$_qcom_fv_qairt_root"
fi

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
if [ -z "$_qcom_fv_htp_ver" ] && [ -n "$_qcom_fv_qairt_root" ]; then
    for _qdir in "$_qcom_fv_qairt_root"/lib/hexagon-v*/unsigned; do
        if [ -d "$_qdir" ]; then
            _qcom_fv_htp_ver="${_qdir%/unsigned}"
            _qcom_fv_htp_ver="${_qcom_fv_htp_ver##*hexagon-}"
            break
        fi
    done
fi

_qcom_fv_dsp_path=""
if [ -n "$_qcom_fv_qairt_root" ]; then
    if [ -n "$_qcom_fv_htp_ver" ] && [ -d "${_qcom_fv_qairt_root}/lib/hexagon-${_qcom_fv_htp_ver}/unsigned" ]; then
        _qcom_fv_dsp_path="${_qcom_fv_qairt_root}/lib/hexagon-${_qcom_fv_htp_ver}/unsigned"
    else
        for _qdir in "$_qcom_fv_qairt_root"/lib/hexagon-v*/unsigned; do
            if [ -d "$_qdir" ]; then
                _qcom_fv_dsp_path="${_qcom_fv_dsp_path:+${_qcom_fv_dsp_path};}${_qdir}"
            fi
        done
    fi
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

if [ -n "$_qcom_fv_qairt_root" ]; then
    if [ -d "${_qcom_fv_qairt_root}/lib/python" ]; then
        case ":${PYTHONPATH:-}:" in
            *":${_qcom_fv_qairt_root}/lib/python:"*) ;;
            *) export PYTHONPATH="${_qcom_fv_qairt_root}/lib/python${PYTHONPATH:+:$PYTHONPATH}" ;;
        esac
    fi

    for _qbin in "${_qcom_fv_qairt_root}"/bin/aarch64-oe-linux-gcc9* \
                 "${_qcom_fv_qairt_root}"/bin/aarch64-ubuntu* \
                 "${_qcom_fv_qairt_root}"/bin/aarch64-oe-linux-gcc1[1-9]*; do
        if [ -d "$_qbin" ]; then
            case ":$PATH:" in
                *":${_qbin}:"*) ;;
                *) export PATH="${_qbin}:$PATH" ;;
            esac
        fi
    done
    for _qbin in "${_qcom_fv_qairt_root}"/bin/aarch64-*linux* "${_qcom_fv_qairt_root}"/bin/aarch64-ubuntu*; do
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
fi
unset _qcom_fv_qairt_root _qcom_fv_htp_ver _qcom_fv_dsp_path _qdir _sdir _qbin

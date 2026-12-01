#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Build board-specific Qualcomm AudioReach topology files (`*-tplg.bin`).

On QCS8550 (`--board fv04`), upstream `SM8550-HDK-tplg.bin` (`linux-firmware`
`qcom/sm8550/SM8550-HDK-tplg.bin`, 38,540 bytes) includes backend subgraphs for:
  - `PRIMARY_MI2S_RX`    (DAI 16, SG 0x4006, modules 0x6060/0x6061, intf_type=0)
  - `DISPLAY_PORT_RX_0`  (DAI 104, SG 0x4010)
  - `WSA_CODEC_DMA_RX_0` (DAI 105, SG 0x4005)
  - `VA_CODEC_DMA_TX_0`  (DAI 110, SG 0x4008)
  - `RX_CODEC_DMA_RX_0`  (DAI 113, SG 0x4007)
  - `TX_CODEC_DMA_TX_3`  (DAI 120, SG 0x4009)

FV04 routes Lontium LT9611 HDMI-OUT I2S audio over `SECONDARY_MI2S_RX` (DAI 18,
TLMM GPIO 121..124 `i2s1_sck/data0/ws/data1`, `LPAIF=0`, `I2S_INTF_TYPE_SECONDARY=1`,
`FIXED_POINT=1`, `I2S_SD0=1` per factory `/etc/resourcemanager_kalama_qrd.xml`).

Because `alsa-utils 1.2.6` `alsatplg -c` has an upstream `SectionData` tuple-binding
bug on AudioReach text dumps, this builder operates directly on the packed UAPI
`snd_soc_tplg_*` structures (`include/uapi/sound/asoc.h` + `snd_ar_tokens.h`),
cloning `PRIMARY_MI2S_RX` (DAI 16) into an additional `SECONDARY_MI2S_RX` (DAI 18)
backend subgraph (`SG 0x4012`, container `0x4012`, modules `0x60c0` + `0x60c1`)
while keeping `PRIMARY_MI2S_RX` and all existing DAI backends 100% intact.

On QCS6490 (`--board fv01`), `snd-soc-sc7280` uses direct LPASS hardware routing
without an AudioReach topology file, so `--board fv01` reports a clean no-op.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import struct
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[2]
UPSTREAM_HDK_TPLG_SHA256 = "66e01a76c413928c4e0934a6e3d993c948c4594db693b8dc0c490882e847b81b"
UPSTREAM_HDK_TPLG_URL = (
    "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git"
    "/plain/qcom/sm8550/SM8550-HDK-tplg.bin"
)

SND_SOC_TPLG_DAPM_GRAPH = 4
SND_SOC_TPLG_DAPM_WIDGET = 5
SND_SOC_TPLG_MANIFEST = 8

PRIMARY_MI2S_RX_ID = 16
SECONDARY_MI2S_RX_ID = 18
SEC_MI2S_SG_ID = 0x4012
SEC_MI2S_CONT_ID = 0x4012
SEC_MI2S_LOGGER_MOD_ID = 0x60C0
SEC_MI2S_I2S_MOD_ID = 0x60C1

# include/uapi/sound/snd_ar_tokens.h
AR_TKN_DAI_INDEX = 1
AR_TKN_U32_SUB_GRAPH_INSTANCE_ID = 2
AR_TKN_U32_CONTAINER_INSTANCE_ID = 100
AR_TKN_U32_MODULE_INSTANCE_ID = 201
AR_TKN_U32_MODULE_SRC_INSTANCE_ID = 208
AR_TKN_U32_MODULE_DST_INSTANCE_ID0 = 209
AR_TKN_U32_MODULE_HW_IF_IDX = 250
AR_TKN_U32_MODULE_HW_IF_TYPE = 251
AR_TKN_U32_MODULE_FMT_DATA = 253
AR_TKN_U32_MODULE_SD_LINE_IDX = 256


def _pack_cstr(text: str, length: int = 44) -> bytes:
    raw = text.encode("ascii")
    if len(raw) >= length:
        raise ValueError(f"string {text!r} exceeds {length - 1} bytes")
    return raw + b"\x00" * (length - len(raw))


def _patch_vendor_tuples(priv_raw: bytes, replacements: dict[int, int]) -> bytes:
    out = bytearray(priv_raw)
    pos = 0
    while pos < len(out):
        _ttype, _tsz, tcnt = struct.unpack_from("<3I", out, pos)
        pos += 12
        for _ in range(tcnt):
            tok, _val = struct.unpack_from("<2I", out, pos)
            if tok in replacements:
                struct.pack_into("<I", out, pos + 4, replacements[tok])
            pos += 8
    if pos != len(out):
        raise ValueError(f"vendor tuple size mismatch ({pos} != {len(out)})")
    return bytes(out)


def _pack_graph_elem(sink: str, control: str, source: str) -> bytes:
    return _pack_cstr(sink, 44) + _pack_cstr(control, 44) + _pack_cstr(source, 44)


def build_audioreach_secondary_mi2s_tplg(base_tplg: bytes) -> bytes:
    """Add `SECONDARY_MI2S_RX` (DAI 18) backend graph to `SM8550-HDK-tplg.bin`."""
    blocks: list[tuple[tuple[bytes, int, int, int, int, int, int, int, int], bytes]] = []
    pos = 0
    while pos < len(base_tplg):
        hdr = struct.unpack_from("<4s8I", base_tplg, pos)
        magic, _abi, _ver, _btype, hsize, _vtype, psize, _index, _count = hdr
        if magic != b"CoSA" or hsize != 36:
            raise ValueError(f"invalid ALSA topology block header at {pos:#x}")
        payload = base_tplg[pos + 36 : pos + 36 + psize]
        if len(payload) != psize:
            raise ValueError("truncated ALSA topology block")
        blocks.append((hdr, payload))
        pos += 36 + psize

    if any(h[3] == SND_SOC_TPLG_DAPM_WIDGET and h[7] == SECONDARY_MI2S_RX_ID for h, _ in blocks):
        raise ValueError("input topology already contains SECONDARY_MI2S_RX (index=18)")

    dev16_logger_raw: bytes | None = None
    dev16_i2s_raw: bytes | None = None
    pri_mixer_hdr: tuple[bytes, int, int, int, int, int, int, int, int] | None = None
    pri_mixer_payload: bytes | None = None

    for hdr, payload in blocks:
        btype, index, count = hdr[3], hdr[7], hdr[8]
        if btype == SND_SOC_TPLG_DAPM_WIDGET and index == 1:
            wpos = 0
            for _ in range(count):
                wsize, _wid = struct.unpack_from("<2I", payload, wpos)
                wname = payload[wpos + 8 : wpos + 52].split(b"\x00", 1)[0].decode("ascii")
                nkctl, priv_sz = struct.unpack_from("<2I", payload, wpos + wsize - 8)
                cur = wpos + wsize + priv_sz
                for _ in range(nkctl):
                    ctl_hdr_sz = struct.unpack_from("<I", payload, cur)[0]
                    mc_sz = struct.unpack_from("<I", payload, cur + ctl_hdr_sz)[0]
                    mc_priv_sz = struct.unpack_from("<I", payload, cur + mc_sz - 4)[0]
                    cur += mc_sz + mc_priv_sz
                if wname == "device16.logger1":
                    dev16_logger_raw = payload[wpos:cur]
                elif wname == "device16.i2s_rx1":
                    dev16_i2s_raw = payload[wpos:cur]
                wpos = cur
        elif btype == SND_SOC_TPLG_DAPM_WIDGET and index == PRIMARY_MI2S_RX_ID:
            pri_mixer_hdr = hdr
            pri_mixer_payload = payload

    if dev16_logger_raw is None or dev16_i2s_raw is None or pri_mixer_hdr is None or pri_mixer_payload is None:
        raise RuntimeError("PRIMARY_MI2S_RX template widgets not found in base topology")

    # 1. Construct `device18.logger1` widget
    wsize = struct.unpack_from("<I", dev16_logger_raw, 0)[0]
    dev18_logger = bytearray(dev16_logger_raw[:wsize])
    dev18_logger[8:52] = _pack_cstr("device18.logger1", 44)
    dev18_logger_priv = _patch_vendor_tuples(
        dev16_logger_raw[wsize:],
        {
            AR_TKN_U32_SUB_GRAPH_INSTANCE_ID: SEC_MI2S_SG_ID,
            AR_TKN_DAI_INDEX: SECONDARY_MI2S_RX_ID,
            AR_TKN_U32_CONTAINER_INSTANCE_ID: SEC_MI2S_CONT_ID,
            AR_TKN_U32_MODULE_INSTANCE_ID: SEC_MI2S_LOGGER_MOD_ID,
            AR_TKN_U32_MODULE_SRC_INSTANCE_ID: SEC_MI2S_LOGGER_MOD_ID,
            AR_TKN_U32_MODULE_DST_INSTANCE_ID0: SEC_MI2S_I2S_MOD_ID,
        },
    )
    dev18_logger.extend(dev18_logger_priv)

    # 2. Construct `device18.i2s_rx1` (`Secondary MI2S Playback` AIF_IN) widget
    wsize_i2s = struct.unpack_from("<I", dev16_i2s_raw, 0)[0]
    dev18_i2s = bytearray(dev16_i2s_raw[:wsize_i2s])
    dev18_i2s[8:52] = _pack_cstr("device18.i2s_rx1", 44)
    dev18_i2s[52:96] = _pack_cstr("Secondary MI2S Playback", 44)
    dev18_i2s_priv = _patch_vendor_tuples(
        dev16_i2s_raw[wsize_i2s:],
        {
            AR_TKN_U32_SUB_GRAPH_INSTANCE_ID: SEC_MI2S_SG_ID,
            AR_TKN_DAI_INDEX: SECONDARY_MI2S_RX_ID,
            AR_TKN_U32_CONTAINER_INSTANCE_ID: SEC_MI2S_CONT_ID,
            AR_TKN_U32_MODULE_INSTANCE_ID: SEC_MI2S_I2S_MOD_ID,
            AR_TKN_U32_MODULE_SRC_INSTANCE_ID: SEC_MI2S_I2S_MOD_ID,
            AR_TKN_U32_MODULE_HW_IF_TYPE: 0,  # LPAIF = 0
            AR_TKN_U32_MODULE_HW_IF_IDX: 1,   # I2S_INTF_TYPE_SECONDARY = 1
            AR_TKN_U32_MODULE_FMT_DATA: 1,    # FIXED_POINT = 1
            AR_TKN_U32_MODULE_SD_LINE_IDX: 1, # I2S_SD0 = 1
        },
    )
    dev18_i2s.extend(dev18_i2s_priv)

    # 3. Construct `SECONDARY_MI2S_RX Audio Mixer` widget block (index=18)
    wsize_mix = struct.unpack_from("<I", pri_mixer_payload, 0)[0]
    _nkctl_mix, priv_sz_mix = struct.unpack_from("<2I", pri_mixer_payload, wsize_mix - 8)
    sec_mixer_payload = bytearray(pri_mixer_payload[:wsize_mix])
    sec_mixer_payload[8:52] = _pack_cstr("SECONDARY_MI2S_RX Audio Mixer", 44)
    sec_mixer_priv = _patch_vendor_tuples(
        pri_mixer_payload[wsize_mix : wsize_mix + priv_sz_mix],
        {
            AR_TKN_U32_SUB_GRAPH_INSTANCE_ID: SEC_MI2S_SG_ID,
            AR_TKN_DAI_INDEX: SECONDARY_MI2S_RX_ID,
        },
    )
    sec_mixer_payload.extend(sec_mixer_priv)
    sec_mixer_payload.extend(pri_mixer_payload[wsize_mix + priv_sz_mix :])
    sec_mixer_hdr = (
        pri_mixer_hdr[0],
        pri_mixer_hdr[1],
        pri_mixer_hdr[2],
        SND_SOC_TPLG_DAPM_WIDGET,
        pri_mixer_hdr[4],
        pri_mixer_hdr[5],
        len(sec_mixer_payload),
        SECONDARY_MI2S_RX_ID,
        1,
    )

    # 4. Construct DAPM graph routes
    sec_be_routes = (
        _pack_graph_elem("device18.logger1", "", "SECONDARY_MI2S_RX Audio Mixer")
        + _pack_graph_elem("device18.i2s_rx1", "", "device18.logger1")
        + _pack_graph_elem("Secondary MI2S Playback", "", "device18.i2s_rx1")
    )
    sec_fe_routes = (
        _pack_graph_elem("SECONDARY_MI2S_RX Audio Mixer", "MultiMedia5", "stream4.logger1")
        + _pack_graph_elem("SECONDARY_MI2S_RX Audio Mixer", "MultiMedia2", "stream1.logger1")
        + _pack_graph_elem("SECONDARY_MI2S_RX Audio Mixer", "MultiMedia1", "stream0.logger1")
    )

    # 5. Reassemble blocks in order
    out = bytearray()
    for hdr, payload in blocks:
        magic, abi, ver, btype, hsize, vtype, _psize, index, count = hdr
        if btype == SND_SOC_TPLG_MANIFEST and index == 0:
            mp = bytearray(payload)
            msz, _c_el, w_el, g_el = struct.unpack_from("<4I", mp, 0)
            if msz < 16:
                raise ValueError(f"unexpected manifest size {msz}")
            struct.pack_into("<2I", mp, 8, w_el + 3, g_el + 6)
            out.extend(struct.pack("<4s8I", magic, abi, ver, btype, hsize, vtype, len(mp), index, count))
            out.extend(mp)
        elif btype == SND_SOC_TPLG_DAPM_WIDGET and index == 1:
            np = payload + bytes(dev18_logger) + bytes(dev18_i2s)
            out.extend(struct.pack("<4s8I", magic, abi, ver, btype, hsize, vtype, len(np), index, count + 2))
            out.extend(np)
        elif btype == SND_SOC_TPLG_DAPM_WIDGET and index == PRIMARY_MI2S_RX_ID:
            out.extend(struct.pack("<4s8I", *hdr))
            out.extend(payload)
            out.extend(struct.pack("<4s8I", *sec_mixer_hdr))
            out.extend(sec_mixer_payload)
        elif btype == SND_SOC_TPLG_DAPM_GRAPH and index == 1:
            np = payload + sec_be_routes
            out.extend(struct.pack("<4s8I", magic, abi, ver, btype, hsize, vtype, len(np), index, count + 3))
            out.extend(np)
        elif btype == SND_SOC_TPLG_DAPM_GRAPH and index == PRIMARY_MI2S_RX_ID:
            out.extend(struct.pack("<4s8I", *hdr))
            out.extend(payload)
            sec_g_hdr = (magic, abi, ver, btype, hsize, vtype, len(sec_fe_routes), SECONDARY_MI2S_RX_ID, 3)
            out.extend(struct.pack("<4s8I", *sec_g_hdr))
            out.extend(sec_fe_routes)
        else:
            out.extend(struct.pack("<4s8I", *hdr))
            out.extend(payload)
    return bytes(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", required=True, choices=("fv01", "fv04"), help="Target board ID")
    ap.add_argument(
        "--base-tplg",
        type=Path,
        help="Optional local SM8550-HDK-tplg.bin input (fetched from kernel.org if omitted)",
    )
    ap.add_argument(
        "--stage-root",
        type=Path,
        help="Target staging directory (default: firmware/staging/<board>)",
    )
    ap.add_argument(
        "--manifest",
        type=Path,
        help="Target staging JSON manifest (default: firmware/manifests/<board>-firmware-staging.json)",
    )
    args = ap.parse_args()

    if args.board == "fv01":
        print(
            json.dumps(
                {
                    "board": "fv01",
                    "status": "skipped",
                    "reason": "QCS6490 uses snd-soc-sc7280 direct LPASS DAI routing without an AudioReach topology file",
                },
                indent=2,
            )
        )
        return 0

    stage_root = args.stage_root or (REPO_ROOT / "firmware" / "staging" / args.board)
    manifest_path = args.manifest or (REPO_ROOT / "firmware" / "manifests" / f"{args.board}-firmware-staging.json")

    existing_staged = stage_root / "qcom" / "sm8550" / "QCS8550-FV04-tplg.bin"
    if args.base_tplg and args.base_tplg.is_file():
        base_bytes = args.base_tplg.read_bytes()
    elif existing_staged.is_file() and hashlib.sha256(existing_staged.read_bytes()).hexdigest() == UPSTREAM_HDK_TPLG_SHA256:
        base_bytes = existing_staged.read_bytes()
    else:
        req = urllib.request.Request(UPSTREAM_HDK_TPLG_URL, headers={"User-Agent": "DevKit/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            base_bytes = resp.read()

    base_sha = hashlib.sha256(base_bytes).hexdigest()
    if base_sha != UPSTREAM_HDK_TPLG_SHA256:
        raise RuntimeError(f"unexpected base SM8550-HDK-tplg.bin SHA-256: {base_sha}")

    out_bytes = build_audioreach_secondary_mi2s_tplg(base_bytes)
    out_sha = hashlib.sha256(out_bytes).hexdigest()

    rel_targets = (
        "qcom/sm8550/QCS8550-FV04-tplg.bin",
        "qcom/qcs8550/QCS8550-FV04-tplg.bin",
    )
    for rel in rel_targets:
        dst = stage_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(out_bytes)

    if manifest_path.is_file():
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in doc.get("files", []):
            if entry.get("staged") in rel_targets:
                entry["source"] = (
                    f"{UPSTREAM_HDK_TPLG_URL} + tools/firmware/build_audioreach_tplg.py "
                    "(+SECONDARY_MI2S_RX DAI 18)"
                )
                entry["bytes"] = len(out_bytes)
                entry["sha256"] = out_sha
        manifest_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")

    print(
        json.dumps(
            {
                "board": args.board,
                "base_bytes": len(base_bytes),
                "base_sha256": base_sha,
                "fv04_tplg_bytes": len(out_bytes),
                "fv04_tplg_sha256": out_sha,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

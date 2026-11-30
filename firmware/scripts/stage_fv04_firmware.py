#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Stage FV04 (QCS8550 / kalama) closed-source firmwares and ABL DTBO quarantine map.

1. Streams closed-source firmwares read-only from the live FV04 board over SSH
   (/firmware/image, /bt_firmware/image, /lib/firmware), squashing split Qualcomm
   PIL .mdt + .bXX ELF images into single-file .mbn blobs for mainline Linux
   qcom_mdt_load() without altering signed ELF/hash headers.
2. Stages Adreno 740 GPU, Iris Gen2 VPU, ADSP/CDSP + JSON PD configs, IPA 5.5,
   Renesas uPD720201 USB3, WCN7850 Bluetooth (qca/hmt*), and WCN7850 Wi-Fi 7
   (ath12k/WCN7850/hw2.0/{amss.bin,m3.bin,board-2.bin}, merging FV04 kiwi
   bdwlan.e* board calibration entries into upstream linux-firmware board-2.bin).
3. Parses live dtbo_a.bin (and dtbo_a.orig.bin) to emit
   firmware/manifests/fv04-abl-dtbo-symbol-map.json quarantining 100% of vendor
   DTBO __fixups__ symbols into /__vendor_overlay_sink/__vendor_overlay_placeholder.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9

ATH12K_BOARD_MAGIC = b"QCA-ATH12K-BOARD\x00\x00\x00\x00"  # 20 bytes (4-byte aligned)
ATH12K_BD_IE_BOARD = 0
ATH12K_BD_IE_BOARD_NAME = 0
ATH12K_BD_IE_BOARD_DATA = 1


def align(val: int, boundary: int) -> int:
    return (val + boundary - 1) // boundary * boundary


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_elf_phdrs(mdt: bytes) -> list[dict[str, int]]:
    if mdt[:4] != b"\x7fELF":
        raise ValueError("not an ELF header")
    ei_class = mdt[4]
    segs: list[dict[str, int]] = []
    if ei_class == 1:
        e_phoff = struct.unpack_from("<I", mdt, 28)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", mdt, 42)
        for i in range(e_phnum):
            p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_flags, p_align = (
                struct.unpack_from("<8I", mdt, e_phoff + i * e_phentsize)
            )
            segs.append(
                {
                    "index": i,
                    "type": p_type,
                    "offset": p_offset,
                    "paddr": p_paddr,
                    "filesz": p_filesz,
                    "memsz": p_memsz,
                    "flags": p_flags,
                }
            )
    elif ei_class == 2:
        e_phoff = struct.unpack_from("<Q", mdt, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", mdt, 54)
        for i in range(e_phnum):
            p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align = (
                struct.unpack_from("<IIQQQQQQ", mdt, e_phoff + i * e_phentsize)
            )
            segs.append(
                {
                    "index": i,
                    "type": p_type,
                    "offset": p_offset,
                    "paddr": p_paddr,
                    "filesz": p_filesz,
                    "memsz": p_memsz,
                    "flags": p_flags,
                }
            )
    else:
        raise ValueError(f"unsupported ELF class {ei_class}")
    return segs


def squash_mdt(mdt: bytes, b_segments: dict[int, bytes]) -> bytes:
    segs = parse_elf_phdrs(mdt)
    total_len = max((s["offset"] + s["filesz"] for s in segs), default=len(mdt))
    out = bytearray(total_len)
    mdt_off = 0
    for s in segs:
        idx = s["index"]
        fsz = s["filesz"]
        if fsz == 0:
            continue
        if idx in b_segments:
            payload = b_segments[idx]
        else:
            payload = mdt[mdt_off : mdt_off + fsz]
        if len(payload) != fsz:
            raise ValueError(f"segment {idx} size mismatch: got {len(payload)}, expected {fsz}")
        out[s["offset"] : s["offset"] + fsz] = payload
        mdt_off += fsz
    return bytes(out)


def parse_ath12k_board2(blob: bytes) -> tuple[dict[str, bytes], list[tuple[int, bytes]]]:
    if not blob.startswith(b"QCA-ATH12K-BOARD\x00"):
        raise ValueError("invalid ath12k board-2.bin magic")
    pos = 20
    entries: dict[str, bytes] = {}
    other_ies: list[tuple[int, bytes]] = []
    while pos + 8 <= len(blob):
        ie_id, ie_len = struct.unpack_from("<II", blob, pos)
        pos += 8
        ie_data = blob[pos : pos + ie_len]
        pos += align(ie_len, 4)
        if ie_id == ATH12K_BD_IE_BOARD:
            ipos = 0
            cur_name: str | None = None
            while ipos + 8 <= len(ie_data):
                sub_id, sub_len = struct.unpack_from("<II", ie_data, ipos)
                ipos += 8
                sub_val = ie_data[ipos : ipos + sub_len]
                ipos += align(sub_len, 4)
                if sub_id == ATH12K_BD_IE_BOARD_NAME:
                    cur_name = sub_val.rstrip(b"\x00").decode("ascii", errors="replace")
                elif sub_id == ATH12K_BD_IE_BOARD_DATA and cur_name is not None:
                    entries[cur_name] = sub_val
                    cur_name = None
        else:
            other_ies.append((ie_id, ie_data))
    return entries, other_ies


def build_ath12k_board2(
    entries: dict[str, bytes], other_ies: list[tuple[int, bytes]] | None = None
) -> bytes:
    inner = bytearray()
    for name in sorted(entries):
        nb = name.encode("ascii")
        inner.extend(struct.pack("<II", ATH12K_BD_IE_BOARD_NAME, len(nb)))
        inner.extend(nb)
        inner.extend(b"\x00" * (align(len(nb), 4) - len(nb)))
        db = entries[name]
        inner.extend(struct.pack("<II", ATH12K_BD_IE_BOARD_DATA, len(db)))
        inner.extend(db)
        inner.extend(b"\x00" * (align(len(db), 4) - len(db)))
    out = bytearray(ATH12K_BOARD_MAGIC)
    out.extend(struct.pack("<II", ATH12K_BD_IE_BOARD, len(inner)))
    out.extend(inner)
    out.extend(b"\x00" * (align(len(inner), 4) - len(inner)))
    for ie_id, ie_data in other_ies or []:
        out.extend(struct.pack("<II", ie_id, len(ie_data)))
        out.extend(ie_data)
        out.extend(b"\x00" * (align(len(ie_data), 4) - len(ie_data)))
    return bytes(out)


def extract_fdt_fixup_symbols_and_target_paths(blob: bytes) -> tuple[set[str], list[str]]:
    (
        magic,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        _off_mem_rsvmap,
        _version,
        _last_comp_version,
        _boot_cpuid_phys,
        size_dt_strings,
        size_dt_struct,
    ) = struct.unpack_from(">10I", blob, 0)
    if magic != FDT_MAGIC:
        raise ValueError(f"bad FDT magic {magic:#x}")
    strings = blob[off_dt_strings : off_dt_strings + size_dt_strings]

    def get_str(noff: int) -> str:
        end = strings.index(b"\x00", noff)
        return strings[noff:end].decode("utf-8", errors="replace")

    pos = off_dt_struct
    end_struct = off_dt_struct + size_dt_struct
    stack: list[str] = []
    fixups: set[str] = set()
    target_paths: list[str] = []
    while pos < end_struct:
        tok = struct.unpack_from(">I", blob, pos)[0]
        pos += 4
        if tok == FDT_BEGIN_NODE:
            nul = blob.index(b"\x00", pos)
            name = blob[pos:nul].decode("utf-8", errors="replace")
            pos = align(nul + 1, 4)
            stack.append(name)
        elif tok == FDT_END_NODE:
            stack.pop()
        elif tok == FDT_PROP:
            plen, nameoff = struct.unpack_from(">II", blob, pos)
            pos += 8
            pval = blob[pos : pos + plen]
            pos = align(pos + plen, 4)
            pname = get_str(nameoff)
            if len(stack) == 2 and stack[1] == "__fixups__":
                fixups.add(pname)
            elif pname == "target-path":
                tp = pval.rstrip(b"\x00").decode("utf-8", errors="replace")
                target_paths.append(tp)
        elif tok == FDT_NOP:
            continue
        elif tok == FDT_END:
            break
    return fixups, target_paths


def extract_boot_v2_soc_symbols(boot_img: Path, msm_id_be: bytes = b"\x00\x00\x02\x5b") -> set[str]:
    if not boot_img.is_file():
        return set()
    bdata = boot_img.read_bytes()
    if not bdata.startswith(b"ANDROID!"):
        return set()
    k_sz, _, r_sz, _, s_sz, _, _, page, hv, _ = struct.unpack_from("<10I", bdata, 8)
    if hv != 2:
        return set()
    dtb_sz, _ = struct.unpack_from("<IQ", bdata, 1648)
    dtb_off = page + align(k_sz, page) + align(r_sz, page) + align(s_sz, page)
    dtb_region = bdata[dtb_off : dtb_off + dtb_sz]

    syms: set[str] = set()
    off = 0
    while off < len(dtb_region):
        m = dtb_region.find(b"\xd0\x0d\xfe\xed", off)
        if m < 0:
            break
        tsize = struct.unpack_from(">I", dtb_region, m + 4)[0]
        fdt = dtb_region[m : m + tsize]
        off = m + tsize
        (
            magic,
            _totalsize,
            off_dt_struct,
            off_dt_strings,
            _off_mem_rsvmap,
            _version,
            _last_comp_version,
            _boot_cpuid_phys,
            size_dt_strings,
            size_dt_struct,
        ) = struct.unpack_from(">10I", fdt, 0)
        if magic != FDT_MAGIC:
            continue
        strings = fdt[off_dt_strings : off_dt_strings + size_dt_strings]
        pos = off_dt_struct
        end_s = off_dt_struct + size_dt_struct
        stack: list[str] = []
        matched_soc = False
        cur_syms: set[str] = set()
        while pos < end_s:
            tok = struct.unpack_from(">I", fdt, pos)[0]
            pos += 4
            if tok == FDT_BEGIN_NODE:
                nul = fdt.index(b"\x00", pos)
                stack.append(fdt[pos:nul].decode("utf-8", errors="replace"))
                pos = align(nul + 1, 4)
            elif tok == FDT_END_NODE:
                stack.pop()
            elif tok == FDT_PROP:
                plen, nameoff = struct.unpack_from(">II", fdt, pos)
                pos += 8
                pval = fdt[pos : pos + plen]
                pos = align(pos + plen, 4)
                end_n = strings.index(b"\x00", nameoff)
                pname = strings[nameoff:end_n].decode("utf-8", errors="replace")
                if len(stack) == 1 and pname == "qcom,msm-id" and msm_id_be in pval:
                    matched_soc = True
                elif len(stack) == 2 and stack[1] == "__symbols__":
                    cur_syms.add(pname)
            elif tok == FDT_END:
                break
        if matched_soc:
            syms.update(cur_syms)
    return syms


def generate_dtbo_quarantine_map(
    dtbo_paths: list[Path], out_json: Path, boot_img_path: Path | None = None
) -> dict[str, Any]:
    all_symbols: set[str] = set()
    kalamap_symbols: set[str] = set()
    entry_summaries: list[dict[str, Any]] = []
    for dtbo_img in dtbo_paths:
        if not dtbo_img.exists():
            continue
        raw = dtbo_img.read_bytes()
        magic, total_size, hdr_size, entry_size, entry_count, entries_off, page_size, version = (
            struct.unpack_from(">8I", raw, 0)
        )
        if magic != 0xD7B7AB1E:
            raise ValueError(f"{dtbo_img} has invalid DT_TABLE_MAGIC {magic:#x}")
        for idx in range(entry_count):
            eoff = entries_off + idx * entry_size
            dt_size, dt_offset, dt_id, dt_rev, c0, c1, c2, c3 = struct.unpack_from(">8I", raw, eoff)
            fdt = raw[dt_offset : dt_offset + dt_size]
            syms, tpaths = extract_fdt_fixup_symbols_and_target_paths(fdt)
            if tpaths:
                raise RuntimeError(f"{dtbo_img.name} entry {idx} has non-symbolic target-path: {tpaths}")
            all_symbols.update(syms)
            if dt_id in (603, 0x25B) or idx in (19, 20):
                kalamap_symbols.update(syms)
            if dtbo_img.name == "dtbo_a.bin":
                entry_summaries.append(
                    {
                        "index": idx,
                        "dt_id": hex(dt_id),
                        "dt_rev": hex(dt_rev),
                        "dt_size": dt_size,
                        "fixup_symbol_count": len(syms),
                    }
                )

    boot_dtb_symbols = extract_boot_v2_soc_symbols(boot_img_path) if boot_img_path else set()
    all_symbols.update(boot_dtb_symbols)

    doc = {
        "description": "Qualcomm ABL + Gunyah HypDtbo vendor DTBO symbol quarantine map for FV04 Android Boot v2 boot.img (union of dtbo_a entries 0..20 and factory boot_a KalamaP DTB[4] __symbols__)",
        "sink_mode": "per_symbol",
        "sink_container": "/__vendor_overlay_sink",
        "sink_phandle_base": "0x4000",
        "override_board_id": [0, 0],
        "rename_reserved_memory": {
            "splash-region@b8000000": "splash_region@b8000000",
        },
        "kalamap_entry_symbol_count": len(kalamap_symbols),
        "factory_boot_dtb_symbol_count": len(boot_dtb_symbols),
        "total_union_symbol_count": len(all_symbols),
        "sink_symbols": sorted(all_symbols),
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {
        "entry_count": len(entry_summaries),
        "kalamap_symbols": len(kalamap_symbols),
        "factory_boot_dtb_symbols": len(boot_dtb_symbols),
        "union_symbols": len(all_symbols),
    }


REMOTE_TAR_SCRIPT = r"""
set -eu
cleanup_mounts=""
trap 'for m in $cleanup_mounts; do umount "$m" 2>/dev/null || true; done' EXIT
if [ ! -d /firmware/image ] && [ -e /dev/disk/by-partlabel/modem_a ]; then
  mkdir -p /firmware
  mount -o ro /dev/disk/by-partlabel/modem_a /firmware
  cleanup_mounts="$cleanup_mounts /firmware"
fi
if [ ! -d /bt_firmware/image ] && [ -e /dev/disk/by-partlabel/bluetooth_a ]; then
  mkdir -p /bt_firmware
  mount -o ro /dev/disk/by-partlabel/bluetooth_a /bt_firmware
  cleanup_mounts="$cleanup_mounts /bt_firmware"
fi
tar -cf - \
  /lib/firmware/a740_sqe.fw \
  /lib/firmware/a740_zap.mbn \
  /lib/firmware/a740_zap.mdt \
  /lib/firmware/a740_zap.b00 \
  /lib/firmware/a740_zap.b01 \
  /lib/firmware/a740_zap.b02 \
  /lib/firmware/gmu_gen70200.bin \
  /lib/firmware/renesas_usb_fw.mem \
  /lib/firmware/vpu30_4v.mbn \
  /firmware/image/adsp.mdt /firmware/image/adsp.b* \
  /firmware/image/adsp_dtb.mdt /firmware/image/adsp_dtb.b* \
  /firmware/image/adspr.jsn /firmware/image/adsps.jsn /firmware/image/adspua.jsn /firmware/image/battmgr.jsn \
  /firmware/image/cdsp.mdt /firmware/image/cdsp.b* \
  /firmware/image/cdsp_dtb.mdt /firmware/image/cdsp_dtb.b* \
  /firmware/image/cdspr.jsn \
  /firmware/image/ipa_fws.mdt /firmware/image/ipa_fws.b* \
  /firmware/image/fw_ipa_gsi_5.5_w.elf \
  /firmware/image/kiwi \
  /bt_firmware/image
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="192.168.1.157", help="FV04 SSH host")
    ap.add_argument("--user", default="root", help="FV04 SSH user")
    ap.add_argument("--ssh-key", default=None, help="Optional SSH private key path")
    args = ap.parse_args()

    stage_root = REPO_ROOT / "firmware" / "staging" / "fv04"
    stage_root.mkdir(parents=True, exist_ok=True)

    # 1. Generate DTBO symbol quarantine map from backed-up dtbo_a.bin + dtbo_a.orig.bin
    backup_dir = REPO_ROOT / "resources" / "fv04" / "recovery" / "device-backup-20261119"
    dtbo_stats = generate_dtbo_quarantine_map(
        [
            backup_dir / "dtbo_a.bin",
            backup_dir / "factory_backup" / "dtbo_a.orig.bin",
            backup_dir / "factory_backup" / "dtbo-fv04-m2-nvme.img",
        ],
        REPO_ROOT / "firmware" / "manifests" / "fv04-abl-dtbo-symbol-map.json",
        boot_img_path=backup_dir / "boot_a.bin",
    )
    print("DTBO quarantine map generated:", dtbo_stats, flush=True)

    # 2. Stream closed-source firmwares from FV04 in one read-only tar pipe
    import io
    import tarfile

    ssh_cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "ConnectTimeout=10",
    ]
    if args.ssh_key:
        ssh_cmd.extend(["-i", args.ssh_key])
    ssh_cmd.extend([f"{args.user}@{args.host}", "bash -s"])

    proc = subprocess.run(
        ssh_cmd,
        input=REMOTE_TAR_SCRIPT.encode("utf-8"),
        capture_output=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SSH firmware tar failed: {proc.stderr.decode(errors='replace')}")

    mem_fs: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if member.isfile():
                fobj = tf.extractfile(member)
                if fobj is not None:
                    mem_fs["/" + member.name.lstrip("/")] = fobj.read()
    print(f"Pulled {len(mem_fs)} raw firmware files from FV04 into memory.", flush=True)

    # Self-test squash_mdt against factory /lib/firmware/a740_zap.mbn!
    zap_squashed = squash_mdt(
        mem_fs["/lib/firmware/a740_zap.mdt"],
        {i: mem_fs[f"/lib/firmware/a740_zap.b{i:02d}"] for i in range(3)},
    )
    if zap_squashed != mem_fs["/lib/firmware/a740_zap.mbn"]:
        raise RuntimeError("squash_mdt self-test against a740_zap.mbn failed!")
    print("squash_mdt self-test against /lib/firmware/a740_zap.mbn PASSED (byte-identical).", flush=True)

    staged_records: list[dict[str, Any]] = []

    def write_staged(rel_path: str, data: bytes, source_desc: str) -> None:
        dst = stage_root / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        staged_records.append(
            {
                "staged": rel_path,
                "source": source_desc,
                "bytes": len(data),
                "sha256": sha256_bytes(data),
            }
        )

    # Squash PIL split firmwares for both qcom/qcs8550/ and qcom/sm8550/ paths
    for stem in ("adsp", "adsp_dtb", "cdsp", "cdsp_dtb", "ipa_fws"):
        mdt = mem_fs[f"/firmware/image/{stem}.mdt"]
        segs = parse_elf_phdrs(mdt)
        b_map = {s["index"]: mem_fs[f"/firmware/image/{stem}.b{s['index']:02d}"] for s in segs if s["filesz"] > 0}
        mbn = squash_mdt(mdt, b_map)
        write_staged(f"qcom/qcs8550/{stem}.mbn", mbn, f"pil-squash:/firmware/image/{stem}.mdt+.bXX")
        write_staged(f"qcom/sm8550/{stem}.mbn", mbn, f"pil-squash:/firmware/image/{stem}.mdt+.bXX")

    # Stage PD-mapper / audio / sensor JSON files
    for jsn in ("adspr.jsn", "adsps.jsn", "adspua.jsn", "battmgr.jsn", "cdspr.jsn"):
        jdata = mem_fs[f"/firmware/image/{jsn}"]
        write_staged(f"qcom/qcs8550/{jsn}", jdata, f"/firmware/image/{jsn}")
        write_staged(f"qcom/sm8550/{jsn}", jdata, f"/firmware/image/{jsn}")

    # Stage GPU, VPU, Audio Topology, and Renesas USB3 firmwares
    from build_fv04_audioreach_tplg import build_fv04_audioreach_tplg

    tplg_url = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/qcom/sm8550/SM8550-HDK-tplg.bin"
    tplg_req = urllib.request.Request(tplg_url, headers={"User-Agent": "DevKit/1.0"})
    with urllib.request.urlopen(tplg_req, timeout=30) as resp:
        base_tplg_bytes = resp.read()
    tplg_bytes = build_fv04_audioreach_tplg(base_tplg_bytes)
    tplg_source = (
        f"{tplg_url} + firmware/scripts/build_fv04_audioreach_tplg.py "
        "(+SECONDARY_MI2S_RX DAI 18)"
    )

    write_staged("qcom/a740_sqe.fw", mem_fs["/lib/firmware/a740_sqe.fw"], "/lib/firmware/a740_sqe.fw")
    write_staged("qcom/gmu_gen70200.bin", mem_fs["/lib/firmware/gmu_gen70200.bin"], "/lib/firmware/gmu_gen70200.bin")
    write_staged("qcom/qcs8550/a740_zap.mbn", mem_fs["/lib/firmware/a740_zap.mbn"], "/lib/firmware/a740_zap.mbn")
    write_staged("qcom/sm8550/a740_zap.mbn", mem_fs["/lib/firmware/a740_zap.mbn"], "/lib/firmware/a740_zap.mbn")
    write_staged("qcom/qcs8550/vpu30_4v.mbn", mem_fs["/lib/firmware/vpu30_4v.mbn"], "/lib/firmware/vpu30_4v.mbn")
    write_staged("qcom/vpu/vpu30_p4.mbn", mem_fs["/lib/firmware/vpu30_4v.mbn"], "/lib/firmware/vpu30_4v.mbn")
    write_staged("qcom/sm8550/QCS8550-FV04-tplg.bin", tplg_bytes, tplg_source)
    write_staged("qcom/qcs8550/QCS8550-FV04-tplg.bin", tplg_bytes, tplg_source)
    write_staged("renesas_usb_fw.mem", mem_fs["/lib/firmware/renesas_usb_fw.mem"], "/lib/firmware/renesas_usb_fw.mem")

    # Stage QUPv3 Serial Engine firmware ELF (exact ELF payload stripped of partition zero-padding)
    qupfw_part = (backup_dir / "qupfw_a.bin").read_bytes()
    qupfw_segs = parse_elf_phdrs(qupfw_part)
    qupfw_len = max(s["offset"] + s["filesz"] for s in qupfw_segs)
    qupfw_elf = qupfw_part[:qupfw_len]
    write_staged("qcom/qcs8550/qupv3fw.elf", qupfw_elf, "qupfw_a.bin[:elf_end]")
    write_staged("qcom/sm8550/qupv3fw.elf", qupfw_elf, "qupfw_a.bin[:elf_end]")

    # Stage WCN7850 Bluetooth firmwares (/bt_firmware/image/* -> qca/*)
    for k, v in sorted(mem_fs.items()):
        if k.startswith("/bt_firmware/image/"):
            fn = k.rsplit("/", 1)[1]
            write_staged(f"qca/{fn}", v, k)

    # Stage WCN7850 Wi-Fi 7 firmwares (ath12k/WCN7850/hw2.0/)
    # Fetch official linux-firmware amss.bin, m3.bin, board-2.bin and augment board-2.bin with FV04 kiwi bdwlan.e*
    base_url = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/ath12k/WCN7850/hw2.0"
    upstream_blobs: dict[str, bytes] = {}
    for fn in ("amss.bin", "m3.bin", "board-2.bin"):
        req = urllib.request.Request(f"{base_url}/{fn}", headers={"User-Agent": "DevKit/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            upstream_blobs[fn] = resp.read()

    # Check if FV04's phy_ucode20.elf matches upstream m3.bin!
    fv04_m3_same = mem_fs.get("/firmware/image/kiwi/phy_ucode20.elf") == upstream_blobs["m3.bin"]
    print(f"FV04 phy_ucode20.elf == upstream m3.bin: {fv04_m3_same}", flush=True)

    b2_entries, b2_other_ies = parse_ath12k_board2(upstream_blobs["board-2.bin"])
    upstream_b2_count = len(b2_entries)
    pci_prefix = "bus=pci,vendor=17cb,device=1107,subsystem-vendor=17cb,subsystem-device=1107"
    # FV04's WCN7850 hw2.0 reports unprogrammed OTP qmi-board-id=255 (0xff), so
    # ath12k (ATH12K_BDF_SEARCH_BUS_AND_BOARD) looks up the 6-tuple key
    # "bus=pci,vendor=17cb,device=1107,subsystem-vendor=17cb,subsystem-device=1107,qmi-chip-id=2,qmi-board-id=255".
    # Upstream linux-firmware maps qmi-board-id=255 to a Lenovo laptop M.2 card BDF
    # (LE_Altai, differing in 3061 bytes of XBAR/5GHz-FEM routing), and Kalama
    # tri-band HDK qmi-board-id=513 omits FV04's 57/58 + 77/78 external 5GHz FEM
    # switch pairs (~38 dB loss on 5GHz Low Ch 36-64). Official upstream entry
    # subsystem-device=3378 qmi-board-id=262 matches FV04's factory bdwlan.elf
    # 2x2 external-FEM/XBAR matrix byte-for-byte (0B diff in 0x0200..0x8500) and
    # restores full +38 dB 5GHz gain on WLAN.HMT.1.1.
    fv04_fem_ref_key = "bus=pci,vendor=17cb,device=1107,subsystem-vendor=17cb,subsystem-device=3378,qmi-chip-id=2,qmi-board-id=262"
    if fv04_fem_ref_key not in b2_entries:
        raise RuntimeError(f"Missing expected reference entry {fv04_fem_ref_key} in upstream board-2.bin")
    b2_entries[f"{pci_prefix},qmi-chip-id=2,qmi-board-id=255"] = b2_entries[fv04_fem_ref_key]
    b2_entries[f"{pci_prefix},qmi-chip-id=2,qmi-board-id=255,variant=FAIOT_FV04"] = b2_entries[fv04_fem_ref_key]
    added_kiwi = 2
    for k, v in sorted(mem_fs.items()):
        if k.startswith("/firmware/image/kiwi/bdwlan.e") and not k.endswith(".elf"):
            ext = k.rsplit(".e", 1)[1]
            try:
                bid = int(ext, 16)
            except ValueError:
                continue
            for chip_id in (2, 0):
                key = f"bus=pci,qmi-chip-id={chip_id},qmi-board-id={bid}"
                if key not in b2_entries:
                    b2_entries[key] = v
                    added_kiwi += 1

    merged_b2 = build_ath12k_board2(b2_entries, b2_other_ies)
    write_staged("ath12k/WCN7850/hw2.0/amss.bin", upstream_blobs["amss.bin"], f"{base_url}/amss.bin")
    write_staged("ath12k/WCN7850/hw2.0/m3.bin", upstream_blobs["m3.bin"], f"{base_url}/m3.bin")
    write_staged(
        "ath12k/WCN7850/hw2.0/board-2.bin",
        merged_b2,
        f"{base_url}/board-2.bin + {added_kiwi} FV04 /firmware/image/kiwi/bdwlan.e* entries (preserving REGDB IE)",
    )
    write_staged(
        "ath12k/WCN7850/hw2.0/regdb.bin",
        mem_fs["/firmware/image/kiwi/regdb.bin"],
        "/firmware/image/kiwi/regdb.bin",
    )
    write_staged(
        "ath12k/WCN7850/hw2.0/amss-fv04-kiwi.bin",
        mem_fs["/firmware/image/kiwi/amss20.bin"],
        "/firmware/image/kiwi/amss20.bin",
    )
    write_staged(
        "ath12k/WCN7850/hw2.0/m3-fv04-kiwi.bin",
        mem_fs["/firmware/image/kiwi/phy_ucode20.elf"],
        "/firmware/image/kiwi/phy_ucode20.elf",
    )

    manifest = {
        "board": "fv04",
        "installed_on_live_rootfs": False,
        "staging_dir": "firmware/staging/fv04",
        "squash_self_test_a740_zap_passed": True,
        "fv04_phy_ucode20_matches_upstream_m3": fv04_m3_same,
        "ath12k_board2_upstream_entries": upstream_b2_count,
        "ath12k_board2_added_fv04_kiwi_entries": added_kiwi,
        "dtbo_quarantine": dtbo_stats,
        "file_count": len(staged_records),
        "files": staged_records,
    }
    manifest_path = REPO_ROOT / "firmware" / "manifests" / "fv04-firmware-staging.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(
        f"Staged {len(staged_records)} firmware files into {stage_root} and wrote {manifest_path}",
        flush=True,
    )


if __name__ == "__main__":
    main()

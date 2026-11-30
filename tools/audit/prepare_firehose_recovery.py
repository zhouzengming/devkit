"""Extract the package programmers and record recovery geometry; never talks to a device."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "scratch/fv01/firmware-analysis/boot-recovery"
OUT.mkdir(parents=True, exist_ok=True)
PACKAGES = [
    ROOT / "resources/fv01/roms/ubuntu/FV01_V02.07b01_debug.zip",
    ROOT / "resources/fv01/roms/ubuntu/aidlux_docs_aibox-6490_FV01_SDK_V01.11b01_debug-20240411.zip",
    ROOT / "resources/fv01/roms/android/aidlux_docs_aibox-6490_T01_LA_V01.12b01_20260122_user.zip",
    ROOT / "resources/fv01/roms/linux/T01_LE_V01.02b01_debug.zip",
]
backup_dir = ROOT / "scratch/fv01/firmware-analysis/device-backup-20261101"
backup = json.loads((backup_dir / "verified-manifest.json").read_text("utf-8"))
backups = {e["name"]: e for e in backup["partitions"]}
gpt_record = next(e for e in backup["gpt_edges"] if e["file"] == "sde-gpt-head.bin")
gpt = (backup_dir / gpt_record["file"]).read_bytes()
assert hashlib.sha256(gpt).hexdigest() == gpt_record["sha256"]
sector_size = 4096
assert gpt[sector_size:sector_size + 8] == b"EFI PART"
header_size, header_crc = struct.unpack_from("<II", gpt, sector_size + 12)
header = bytearray(gpt[sector_size:sector_size + header_size])
header[16:20] = b"\0" * 4
assert zlib.crc32(header) == header_crc
table_lba, count, entry_size, table_crc = struct.unpack_from("<QIII", gpt, sector_size + 72)
table = gpt[table_lba * sector_size:table_lba * sector_size + count * entry_size]
assert len(table) == count * entry_size and zlib.crc32(table) == table_crc
gpt_partitions = {}
for offset in range(0, len(table), entry_size):
    entry = table[offset:offset + entry_size]
    if entry[:16] == b"\0" * 16:
        continue
    start, end = struct.unpack_from("<QQ", entry, 32)
    label = entry[56:128].decode("utf-16-le").split("\0", 1)[0]
    gpt_partitions[label] = {"start_sector": start, "num_partition_sectors": end - start + 1}
result = {"date": "2026-11-01", "device_access": "none", "edl_handshake_tested": False, "packages": []}
for p in PACKAGES:
    with zipfile.ZipFile(p) as z:
        members = [n for n in z.namelist() if PurePosixPath(n).name == "prog_firehose_ddr.elf"]
        assert len(members) == 1
        data = z.read(members[0])
        assert data[:6] == b"\x7fELF\x02\x01", "Expected little-endian ELF64"
        target = ROOT / "resources/fv01/recovery/programmers" / p.stem / "prog_firehose_ddr.elf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        assert hashlib.sha256(target.read_bytes()).hexdigest() == sha
        row = {"package": p.relative_to(ROOT).as_posix(), "member": members[0],
               "file": target.relative_to(ROOT).as_posix(), "bytes": len(data), "sha256": sha,
               "elf_machine": struct.unpack_from("<H", data, 18)[0], "recovery_partitions": []}
        for n in z.namelist():
            if not re.fullmatch(r"rawprogram(?:_unsparse)?\d+\.xml", PurePosixPath(n).name):
                continue
            xml_bytes = z.read(n)
            for node in ET.fromstring(xml_bytes).iter("program"):
                attrs = dict(node.attrib)
                label = attrs.get("label", "")
                if label not in {"boot_a", "boot_b", "dtbo_a", "dtbo_b", "vbmeta_a", "vbmeta_b"}:
                    continue
                item = {"xml": n, "xml_sha256": hashlib.sha256(xml_bytes).hexdigest(), "attributes": attrs}
                # Geometry is compared only for the package running when the verified backup was made.
                if p.name == "FV01_V02.07b01_debug.zip":
                    b = backups[label]
                    f = backup_dir / b["file"]
                    assert f.stat().st_size == b["size"]
                    assert hashlib.sha256(f.read_bytes()).hexdigest() == b["sha256"]
                    item["backup"] = b
                    expected_bytes = int(attrs["num_partition_sectors"]) * int(attrs["SECTOR_SIZE_IN_BYTES"])
                    assert expected_bytes == b["size"], (label, expected_bytes, b["size"])
                    item["backup_partition_size_matches_xml"] = True
                    geometry = gpt_partitions[label]
                    assert geometry["start_sector"] == int(attrs["start_sector"])
                    assert geometry["num_partition_sectors"] == int(attrs["num_partition_sectors"])
                    assert int(attrs["physical_partition_number"]) == 4
                    item["verified_backup_gpt_geometry"] = geometry
                    item["gpt_header_and_table_crc_valid"] = True
                row["recovery_partitions"].append(item)
        result["packages"].append(row)
result["unique_programmer_sha256"] = sorted({r["sha256"] for r in result["packages"]})
(OUT / "programmers-and-recovery-map.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), "utf-8")
for r in result["packages"]:
    print(Path(r["package"]).name, r["bytes"], r["sha256"], "EM", r["elf_machine"])
    if Path(r["package"]).name == "FV01_V02.07b01_debug.zip":
        for m in r["recovery_partitions"]:
            a = m["attributes"]
            print(a["label"], "LUN", a["physical_partition_number"], "start", a["start_sector"],
                  "sectors", a["num_partition_sectors"], "sector_size", a["SECTOR_SIZE_IN_BYTES"])

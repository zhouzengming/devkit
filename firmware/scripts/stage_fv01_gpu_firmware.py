"""Run on FV01. Stage existing GPU firmware under /data only, never install it."""
import hashlib
import json
from pathlib import Path
import shutil
import struct

BASE = Path("/data/fv01-build/firmware-staging")
records = []
for name, relative in [("a660_sqe.fw", "qcom/a660_sqe.fw"),
                       ("a660_gmu.bin", "qcom/a660_gmu.bin"),
                       ("a660_zap.elf", "qcom/fv01/a660_zap.elf")]:
    source = Path("/lib/firmware") / name
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    target = BASE / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(source), str(target))
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    records.append({"source": str(source), "staged": str(target), "bytes": len(data), "sha256": digest})
data = (BASE / "qcom/fv01/a660_zap.elf").read_bytes()
assert data[:4] == b"\x7fELF" and data[5] == 1
# qcom_mdt_load accepts ELF32 MDT headers, including unsplit ELF files.
assert data[4] == 1
phoff = struct.unpack_from("<I", data, 28)[0]
phentsize, phnum = struct.unpack_from("<HH", data, 42)
segments = []
for index in range(phnum):
    ptype, offset, vaddr, paddr, filesz, memsz, flags, align = struct.unpack_from("<8I", data, phoff + index * phentsize)
    if ptype == 1:
        assert offset + filesz <= len(data), "ZAP ELF needs split segments, cannot stage only ELF"
        segments.append({"paddr": paddr, "filesz": filesz, "memsz": memsz, "flags": flags})
manifest = {"installed": False, "purpose": "Future isolated boot firmware staging; authentication remains untested",
            "files": records, "zap_elf32_load_segments": segments}
Path("/data/fv01-build/gpu-firmware-staging.json").write_text(json.dumps(manifest, indent=2))
print(json.dumps(manifest, indent=2))

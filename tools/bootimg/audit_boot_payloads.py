"""Audit boot headers, gzip boundaries and embedded FDTs without making images."""
import hashlib
import json
from pathlib import Path
import struct
import zlib
from extract_firmware_trees import parse_fdt

ROOT = Path(__file__).resolve().parent / "firmware-analysis"
MAGIC = b"\xd0\x0d\xfe\xed"


def scan_fdt(data):
    result = []
    offset = 0
    while (offset := data.find(MAGIC, offset)) >= 0:
        try:
            total = struct.unpack_from(">I", data, offset + 4)[0]
            nodes, _ = parse_fdt(data[offset:offset + total])
            result.append({"offset": offset, "size": total,
                           "sha256": hashlib.sha256(data[offset:offset+total]).hexdigest(),
                           "root": nodes["/"], "nodes": len(nodes)})
        except (ValueError, IndexError, struct.error):
            pass
        offset += 4
    return result


def audit(path):
    data = path.read_bytes()
    row = {"file": str(path.relative_to(ROOT)), "size": len(data),
           "sha256": hashlib.sha256(data).hexdigest()}
    if data.startswith(b"ANDROID!"):
        version = struct.unpack_from("<I", data, 40)[0]
        row["header_version"] = version
        if version < 3:
            size, address, ramdisk, raddr, second, saddr, tags, page = struct.unpack_from("<8I", data, 8)
            row.update(kernel_size=size, page_size=page, ramdisk_size=ramdisk, second_size=second,
                       kernel_addr=hex(address), tags_addr=hex(tags),
                       header_id=data[576:608].hex(),
                       cmdline=(data[64:576].split(b"\0")[0]+data[608:1632].split(b"\0")[0]).decode(errors="replace"))
            payload = data[page:page+size]
            row["outer_fdt"] = scan_fdt(data[page+size:])
        else:
            size, ramdisk, osver, hsize = struct.unpack_from("<4I", data, 8)
            row.update(kernel_size=size, page_size=4096, ramdisk_size=ramdisk, header_size=hsize)
            payload = data[4096:4096+size]
    elif data.startswith(b"VNDRBOOT"):
        version, page, kaddr, raddr, rsize = struct.unpack_from("<5I", data, 8)
        hsize, dtbsize, dtbaddr = struct.unpack_from("<IIQ", data, 2096)
        offset = ((hsize+page-1)//page+(rsize+page-1)//page)*page
        row.update(header_version=version, page_size=page, ramdisk_size=rsize,
                   dtb_size=dtbsize, dtb_offset=offset,
                   dtbs=scan_fdt(data[offset:offset+dtbsize]))
        return row
    else:
        payload = data
    row["payload_fdt"] = scan_fdt(payload)
    if payload.startswith(b"\x1f\x8b\x08"):
        decoder = zlib.decompressobj(31)
        raw = decoder.decompress(payload) + decoder.flush()
        assert decoder.eof, path
        row.update(gzip_consumed=len(payload)-len(decoder.unused_data),
                   gzip_unused=len(decoder.unused_data), uncompressed_size=len(raw),
                   uncompressed_sha256=hashlib.sha256(raw).hexdigest(),
                   uncompressed_fdt=scan_fdt(raw), trailing_fdt=scan_fdt(decoder.unused_data))
        if raw[56:60] == b"ARM\x64":
            text, image_size, flags = struct.unpack_from("<QQQ", raw, 8)
            row["arm64_header"] = {"text_offset": hex(text), "image_size": image_size,
                                   "flags": hex(flags)}
    return row


if __name__ == "__main__":
    paths = sorted(p for p in ROOT.glob("*/*") if p.is_file() and
                   (p.name.endswith("boot.img") or p.name == "Image"))
    paths += sorted((ROOT / "device-backup-20261101").glob("boot_?.bin"))
    results = [audit(p) for p in paths]
    out = ROOT / "boot-payload-audit.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for row in results:
        print(row["file"], "header", row.get("header_version"),
              "gzip trailing", row.get("gzip_unused"),
              "FDTs", {k: len(v) for k, v in row.items() if k.endswith("fdt") or k == "dtbs"})

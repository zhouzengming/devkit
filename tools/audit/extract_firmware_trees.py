"""Extract selected boot artifacts and decode validated FDT blobs locally."""

import concurrent.futures
import gzip
import hashlib
import json
import pathlib
import re
import shutil
import struct
import subprocess
import tarfile
import zipfile
import zlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "scratch" / "fv01" / "firmware-analysis"
MAGIC = b"\xd0\x0d\xfe\xed"


def parse_fdt(data):
    header = struct.unpack_from(">10I", data)
    magic, total, structure, strings, reserve, version, last, bootcpu, strsize, structsize = header
    if magic != 0xD00DFEED or not (40 <= total <= len(data)) or not (16 <= version <= 17):
        raise ValueError("Invalid FDT header")
    if strings + strsize > total or structure + structsize > total:
        raise ValueError("FDT bounds")
    names = data[strings:strings + strsize]
    nodes, stack, pos, rendered = {}, [], structure, ["/dts-v1/;", ""]
    reserve_pos = reserve
    while reserve_pos + 16 <= total:
        address, size = struct.unpack_from(">QQ", data, reserve_pos)
        reserve_pos += 16
        if address == 0 and size == 0:
            break
        rendered.append(f"/memreserve/ 0x{address:x} 0x{size:x};")
    while pos < structure + structsize:
        token = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        if token == 1:
            end = data.index(b"\0", pos)
            name = data[pos:end].decode("utf-8", "replace")
            pos = (end + 4) & ~3
            stack.append(name)
            path = "/" + "/".join(stack[1:])
            nodes[path] = {}
            rendered.append("\t" * (len(stack) - 1) + (name if name else "/") + " {")
        elif token == 2:
            rendered.append("\t" * (len(stack) - 1) + "};")
            stack.pop()
        elif token == 3:
            size, nameoff = struct.unpack_from(">II", data, pos)
            pos += 8
            if nameoff >= len(names) or pos + size > total or not stack:
                raise ValueError("Invalid FDT property")
            name = names[nameoff:names.index(b"\0", nameoff)].decode("utf-8", "replace")
            value = data[pos:pos + size]
            pos = (pos + size + 3) & ~3
            path = "/" + "/".join(stack[1:])
            is_string = value[:1] != b"\0" and value.endswith(b"\0") and all(b in (0, 9, 10, 13) or 32 <= b < 127 for b in value) and any(32 <= b < 127 for b in value)
            if is_string:
                decoded = value[:-1].decode("ascii").split("\0")
                nodes[path][name] = decoded
                literal = ", ".join(json.dumps(v) for v in decoded)
            elif value and len(value) % 4 == 0:
                decoded = list(struct.unpack(">" + "I" * (len(value) // 4), value))
                nodes[path][name] = decoded
                literal = "<" + " ".join(f"0x{x:x}" for x in decoded) + ">"
            else:
                nodes[path][name] = {"hex": value.hex()}
                literal = "[" + value.hex(" ") + "]"
            rendered.append("\t" * len(stack) + name + (" = " + literal if value else "") + ";")
        elif token == 4:
            continue
        elif token == 9:
            if stack:
                raise ValueError("Unbalanced FDT")
            return nodes, "\n".join(rendered) + "\n"
        else:
            raise ValueError(f"Invalid FDT token {token}")
    raise ValueError("Missing FDT END")


def carve(data, directory, origin):
    directory.mkdir(parents=True, exist_ok=True)
    found, seen, start = [], {}, 0
    while True:
        offset = data.find(MAGIC, start)
        if offset < 0:
            break
        start = offset + 4
        if offset + 40 > len(data):
            continue
        total = struct.unpack_from(">I", data, offset + 4)[0]
        if not (40 <= total <= 16 * 1024 * 1024 and offset + total <= len(data)):
            continue
        blob = data[offset:offset + total]
        try:
            nodes, dts = parse_fdt(blob)
        except (ValueError, IndexError, struct.error):
            continue
        digest = hashlib.sha256(blob).hexdigest()
        if digest not in seen:
            stem = f"{origin}-{len(seen):03d}"
            (directory / (stem + ".dtb")).write_bytes(blob)
            (directory / (stem + ".dts")).write_text(dts, encoding="utf-8")
            (directory / (stem + ".nodes.json")).write_text(json.dumps(nodes, ensure_ascii=False, indent=2), encoding="utf-8")
            seen[digest] = stem
        root = nodes.get("/", {})
        found.append({"offset": offset, "bytes": total, "sha256": digest, "file": seen[digest], "model": root.get("model"), "compatible": root.get("compatible"), "msm_id": root.get("qcom,msm-id"), "board_id": root.get("qcom,board-id"), "nodes": len(nodes), "is_overlay": any(k.startswith("/fragment@") for k in nodes)})
        start = offset + total
    return found


def kernel_info(data, directory, name):
    info = {"magic": data[:16].hex(), "bytes": len(data)}
    kernel = data
    if data.startswith(b"ANDROID!"):
        kernel_size = struct.unpack_from("<I", data, 8)[0]
        version = struct.unpack_from("<I", data, 40)[0]
        page = struct.unpack_from("<I", data, 36)[0] if version < 3 else 4096
        info.update({"format": "android-boot", "header_version": version, "page_size": page, "kernel_size": kernel_size})
        if 512 <= page <= 65536 and page + kernel_size <= len(data):
            kernel = data[page:page + kernel_size]
            (directory / (name + ".kernel")).write_bytes(kernel)
    elif data.startswith(b"VNDRBOOT"):
        info["format"] = "android-vendor-boot"
    if kernel.startswith(b"\x1f\x8b\x08"):
        try:
            inflater = zlib.decompressobj(31)
            kernel = inflater.decompress(kernel, 192 * 1024 * 1024)
            info["compression"] = "gzip"
        except zlib.error as exc:
            info["decompress_error"] = str(exc)
    info["linux_versions"] = [m.decode("ascii", "replace") for m in re.findall(rb"Linux version [^\x00\n\r]{1,350}", kernel)[:3]]
    pos = kernel.find(b"IKCFG_ST")
    end = kernel.find(b"IKCFG_ED", pos + 8) if pos >= 0 else -1
    if pos >= 0 and end > pos:
        try:
            config = gzip.decompress(kernel[pos + 8:end])
            (directory / (name + ".config")).write_bytes(config)
            info["config_file"] = name + ".config"
        except (OSError, zlib.error) as exc:
            info["config_error"] = str(exc)
    return info


def inspect_archive(path):
    label = path.stem
    directory = OUT / label
    directory.mkdir(parents=True, exist_ok=True)
    record = {"archive": str(path.relative_to(ROOT)), "label": label, "artifacts": [], "source_candidates": [], "nested": []}
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        for member in infos:
            name = pathlib.PurePosixPath(member.filename).name
            lower = name.lower()
            if re.search(r"\.(?:c|h|dts|dtsi)$|(?:kernel|linux).*(?:source|src).*\.(?:zip|gz|xz)$", lower):
                record["source_candidates"].append(member.filename)
            selected = lower.endswith(".xml") or lower in ("image", "dtb.bin", "dtbo.img", "vmlinux", "kernel-modules.tgz", "qcm6490_fw.zip", "qcm6490_dspso.zip", "qcm6490_bootbinaries.zip", "ap_version.txt") or ("boot" in lower and lower.endswith(".img"))
            if label == "6490aibox_rom_apk" and lower.startswith("fv01_a13_") and lower.endswith(".zip"):
                target = directory / name
                if not target.exists():
                    with archive.open(member) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
                nested = inspect_archive(target)
                record["nested"].append(nested)
                continue
            if not selected or member.is_dir():
                continue
            target = directory / name
            if not target.exists() or target.stat().st_size != member.file_size:
                with archive.open(member) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
            artifact = {"member": member.filename, "local": str(target.relative_to(ROOT)), "bytes": member.file_size}
            if lower in ("dtb.bin", "dtbo.img", "image", "vmlinux") or ("boot" in lower and lower.endswith(".img")):
                data = target.read_bytes()
                artifact["sha256"] = hashlib.sha256(data).hexdigest()
                artifact["device_trees"] = carve(data, directory / "device-trees", name.replace(".", "_"))
                artifact["kernel"] = kernel_info(data, directory, name)
            elif lower.endswith(".tgz"):
                with tarfile.open(target, "r:gz") as tar:
                    listing = [{"name": m.name, "bytes": m.size, "type": m.type.decode("ascii", "replace"), "link": m.linkname} for m in tar]
                (directory / (name + ".inventory.json")).write_text(json.dumps(listing, ensure_ascii=False, indent=2), encoding="utf-8")
                artifact["module_count"] = sum(m["name"].endswith(".ko") for m in listing)
                artifact["source_file_count"] = sum(m["name"].endswith((".c", ".h", ".dts", ".dtsi")) for m in listing)
            elif lower.endswith(".zip"):
                with zipfile.ZipFile(target) as nestedzip:
                    listing = [{"name": i.filename, "bytes": i.file_size} for i in nestedzip.infolist() if not i.is_dir()]
                (directory / (name + ".inventory.json")).write_text(json.dumps(listing, ensure_ascii=False, indent=2), encoding="utf-8")
                artifact["nested_file_count"] = len(listing)
            record["artifacts"].append(artifact)
    (directory / "analysis.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"archive": path.name, "artifacts": len(record["artifacts"]), "dtb_count": sum(len(a.get("device_trees", [])) for a in record["artifacts"]), "kernel_versions": [a["kernel"]["linux_versions"] for a in record["artifacts"] if a.get("kernel", {}).get("linux_versions")], "source_candidates": record["source_candidates"]}, ensure_ascii=False), flush=True)
    return record


def live():
    directory = OUT / "live"
    directory.mkdir(parents=True, exist_ok=True)
    adb = ["adb", "-s", "fv01-dev"]
    for remote, local in (("/sys/firmware/fdt", "running.dtb"), ("/proc/config.gz", "config.gz")):
        result = subprocess.run(adb + ["pull", remote, str(directory / local)], capture_output=True, timeout=30)
        if result.returncode:
            raise RuntimeError(result.stderr.decode("utf-8", "replace"))
    config = gzip.decompress((directory / "config.gz").read_bytes())
    (directory / "running.config").write_bytes(config)
    blob = (directory / "running.dtb").read_bytes()
    nodes, dts = parse_fdt(blob)
    (directory / "running.dts").write_text(dts, encoding="utf-8")
    (directory / "running.nodes.json").write_text(json.dumps(nodes, ensure_ascii=False, indent=2), encoding="utf-8")
    result = subprocess.run(adb + ["shell", "dtc -I fs -O dts /sys/firmware/devicetree/base"], capture_output=True, timeout=30)
    (directory / "running-dtc.dts").write_bytes(result.stdout.replace(b"\r", b""))
    (directory / "running-dtc.stderr.txt").write_bytes(result.stderr)
    command = "uname -a; cat /proc/cmdline; cat /sys/kernel/security/lockdown 2>/dev/null; ls -l /dev/adsprpc* /dev/fastrpc* /dev/cdsp* 2>/dev/null; cat /proc/modules; find /lib/firmware /usr/lib /opt /usr/local/lib -maxdepth 4 \\( -iname '*qnn*' -o -iname '*snpe*' -o -iname '*cdsp*' -o -iname '*fastrpc*' -o -iname '*adsprpc*' -o -iname '*kgsl*' \\) -type f 2>/dev/null | head -n 120"
    result = subprocess.run(adb + ["shell", command], capture_output=True, timeout=30)
    (directory / "runtime-evidence.txt").write_bytes(result.stdout.replace(b"\r", b""))
    print("live: running DTB/DTS/config and runtime evidence saved", flush=True)


if __name__ == "__main__":
    paths = sorted((ROOT / "resources").rglob("*.zip"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        records = list(pool.map(inspect_archive, paths))
    (OUT / "extraction-summary.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    live()

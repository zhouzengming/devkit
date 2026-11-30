"""Inventory vendor archives without unpacking root filesystems or writing to FV01."""

import collections
import json
import pathlib
import re
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "scratch" / "fv01" / "firmware-analysis"
OUT.mkdir(parents=True, exist_ok=True)
all_archives = []
pattern = re.compile(r"(^|/)([^/]*(?:boot|dtbo|dtb|kernel|source|src|defconfig|config\.gz|rawprogram|patch[0-9]|firehose|readme|manifest|vmlinux|Image|vendor_dlkm|modules|firmware)[^/]*$)|\.(?:ko|dts|dtsi|dtb|dtbo)$", re.I)
for path in sorted((ROOT / "resources").rglob("*.zip")):
    with zipfile.ZipFile(path) as archive:
        members = [{"name": i.filename, "bytes": i.file_size, "compressed": i.compress_size} for i in archive.infolist() if not i.is_dir()]
    record = {"archive": str(path.relative_to(ROOT)), "archive_bytes": path.stat().st_size, "members": members}
    all_archives.append(record)
    interesting = [m for m in members if pattern.search(m["name"])]
    print(json.dumps({"archive": record["archive"], "file_count": len(members), "uncompressed_bytes": sum(m["bytes"] for m in members), "top_level": dict(collections.Counter(m["name"].split("/")[0] for m in members)), "interesting": interesting[:100], "large_files": sorted(members, key=lambda m:m["bytes"], reverse=True)[:8]}, ensure_ascii=False, indent=2))
(OUT / "archive-inventory.json").write_text(json.dumps(all_archives, ensure_ascii=False, indent=2), encoding="utf-8")

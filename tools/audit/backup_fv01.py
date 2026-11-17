"""Read-only ADB backup with device hash comparison; never writes block devices."""
import hashlib
import json
from pathlib import Path
import shlex
import subprocess

ROOT = Path(__file__).resolve().parent / "firmware-analysis/device-backup-20261101"
ADB = ["adb", "-s", "fv01-dev"]


def shell(command, timeout=120):
    p = subprocess.run(ADB+["shell", command], capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors="replace"))
    return p.stdout.decode(errors="replace").replace("\r", "").strip()


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(4 << 20), b""):
            h.update(block)
    return h.hexdigest()


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    code = "import os,json; p='/dev/block/bootdevice/by-name'; print(json.dumps({n:{'device':os.path.realpath(p+'/'+n),'size':os.stat(p+'/'+n).st_size} for n in os.listdir(p)}))"
    parts = json.loads(shell("python3 -c "+shlex.quote(code)))
    # Block st_size is zero; blockdev returns actual byte count.
    for name, p in parts.items():
        p["size"] = int(shell("blockdev --getsize64 "+shlex.quote(p["device"])))
    (ROOT / "partition-inventory.json").write_text(json.dumps(parts, indent=2), encoding="utf-8")
    skip = {"system", "userdata", "logdump", "logfs", "mdcompress", "vm-data", "rtice", "splash"}
    selected = {n:p for n,p in parts.items() if n not in skip and p["size"] <= 128*1024*1024}
    manifest = {"serial": "fv01-dev", "date": "2026-11-01", "partitions": [],
                "note": "Live read-only partition capture, not a whole-storage/rootfs backup. Mutable partitions may change; matched_before_after records observed consistency."}
    for name, p in sorted(selected.items()):
        src = "/dev/block/bootdevice/by-name/"+name
        dst = ROOT / (name+".bin")
        before = shell("sha256sum "+shlex.quote(src)).split()[0]
        if not dst.exists() or dst.stat().st_size != p["size"] or sha(dst) != before:
            proc = subprocess.run(ADB+["pull", src, str(dst)], capture_output=True, timeout=180)
            if proc.returncode:
                raise RuntimeError(proc.stderr.decode(errors="replace"))
        local = sha(dst)
        after = shell("sha256sum "+shlex.quote(src)).split()[0]
        row = dict(name=name, **p, file=dst.name, sha256=local, remote_before=before, remote_after=after,
                   matched_before_after=(before == local == after))
        manifest["partitions"].append(row)
        (ROOT / "verified-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print(name, p["size"], "VERIFIED" if row["matched_before_after"] else "CHANGED", flush=True)
    gpt = []
    for disk in ("sda", "sdb", "sdc", "sdd", "sde", "sdf"):
        dev = "/dev/"+disk
        size = int(shell("blockdev --getsize64 "+dev))
        for end, skip_blocks in (("head", 0), ("tail", size//4096-64)):
            remote = "/data/fv01-build/backup-"+disk+"-"+end+".bin"
            shell(f"dd if={dev} of={remote} bs=4096 count=64 skip={skip_blocks} status=none")
            dst = ROOT / (disk+"-gpt-"+end+".bin")
            subprocess.run(ADB+["pull", remote, str(dst)], check=True, capture_output=True, timeout=30)
            remote_hash = shell("sha256sum "+remote).split()[0]
            gpt.append({"file":dst.name,"disk":dev,"disk_size":size,"offset":skip_blocks*4096,
                        "bytes":dst.stat().st_size,"sha256":sha(dst),"verified":sha(dst)==remote_hash})
    manifest["gpt_edges"] = gpt
    (ROOT / "verified-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print("Complete:",len(manifest["partitions"]),"partitions and",len(gpt),"GPT edges")

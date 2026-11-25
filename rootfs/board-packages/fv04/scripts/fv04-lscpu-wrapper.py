#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""
FV04 (QCS8550) ARMv9 heterogeneous 4-cluster + Gunyah/KVM lscpu normalizer for GNOME Resources.

Any invocation with CLI flags (e.g. `lscpu -J`, `lscpu -p`, `lscpu -e`) execs
`/usr/bin/lscpu` directly with zero modification. Bare `lscpu` aggregates
heterogeneous cluster physical core counts (8 physical cores across Cortex-X3 +
A715 + A710 + A510), reports the true SoC peak cpufreq (3.19 GHz), and surfaces
`Virtualization:` for Gunyah (`/dev/gunyah`) or KVM (`/dev/kvm`).
"""
import glob
import os
import re
import subprocess
import sys

REAL_LSCPU = "/usr/bin/lscpu"

if len(sys.argv) > 1:
    os.execv(REAL_LSCPU, [REAL_LSCPU] + sys.argv[1:])

res = subprocess.run([REAL_LSCPU], capture_output=True, text=True)
if res.returncode != 0:
    sys.stderr.write(res.stderr)
    sys.exit(res.returncode)

out = res.stdout
lines = out.splitlines()

cores_matches = [int(m) for m in re.findall(r"^\s*Core\(s\) per socket:\s*(\d+)\s*$", out, re.M)]
total_cores_per_socket = sum(cores_matches) if len(cores_matches) > 1 else (cores_matches[0] if cores_matches else None)

models = []
for m in re.findall(r"^\s*Model name:\s*(.+?)\s*$", out, re.M):
    if m not in models:
        models.append(m)

machine = "QCS8550"
try:
    raw_m = open("/sys/devices/soc0/machine", encoding="utf-8").read().strip()
    if raw_m:
        machine = raw_m
except OSError:
    pass

# Order Prime (X3) -> Gold+ (A715) -> Gold (A710) -> Silver (A510)
def _tier_key(name: str) -> int:
    u = name.upper()
    if "X3" in u or "X4" in u or "X2" in u:
        return 0
    if "A715" in u or "A720" in u or "A78" in u:
        return 1
    if "A710" in u:
        return 2
    return 3

models_sorted = sorted(models, key=_tier_key)
combined_model = f"Qualcomm {machine} (" + " + ".join(models_sorted) + ")" if len(models_sorted) > 1 else None

max_khz = 0
for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"):
    try:
        v = int(open(p, encoding="utf-8").read().strip())
        if v > max_khz:
            max_khz = v
    except OSError:
        pass

virt_label = None
if os.path.exists("/dev/kvm"):
    virt_label = "KVM (ARMv9.0-A EL2 VHE)"
elif os.path.exists("/dev/gunyah") or os.path.isdir("/sys/firmware/devicetree/base/hypervisor"):
    virt_label = "Qualcomm Gunyah Hypervisor 1.0"

has_virt_line = bool(re.search(r"^\s*Virtualization:", out, re.M))

new_lines = []
replaced_model = False
replaced_cores = False
replaced_max = False
inserted_virt = False

for line in lines:
    if not replaced_model and combined_model and re.match(r"^(\s*Model name:\s*).+$", line):
        prefix = re.match(r"^(\s*Model name:\s*)", line).group(1)
        new_lines.append(f"{prefix}{combined_model}")
        replaced_model = True
        continue
    if not replaced_cores and total_cores_per_socket and re.match(r"^(\s*Core\(s\) per socket:\s*)\d+\s*$", line):
        prefix = re.match(r"^(\s*Core\(s\) per socket:\s*)", line).group(1)
        new_lines.append(f"{prefix}{total_cores_per_socket}")
        replaced_cores = True
        continue
    if not replaced_max and max_khz > 0 and re.match(r"^(\s*CPU max MHz:\s*)[0-9.]+\s*$", line):
        prefix = re.match(r"^(\s*CPU max MHz:\s*)", line).group(1)
        new_lines.append(f"{prefix}{max_khz / 1000.0:.4f}")
        replaced_max = True
        continue
    if virt_label and not has_virt_line and not inserted_virt and line.startswith("Vulnerabilities:"):
        new_lines.append(f"Virtualization:              {virt_label}")
        inserted_virt = True
    new_lines.append(line)

if virt_label and not has_virt_line and not inserted_virt:
    new_lines.append(f"Virtualization:              {virt_label}")

sys.stdout.write("\n".join(new_lines) + "\n")

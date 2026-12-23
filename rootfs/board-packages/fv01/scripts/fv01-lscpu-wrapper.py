#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""
FV01 ARM64 big.LITTLE + EL2 KVM lscpu normalizer for GNOME Resources.

Any invocation with CLI flags (e.g. `lscpu -J`, `lscpu -p`, `lscpu -e`) execs
`/usr/bin/lscpu` directly with zero modification. Bare `lscpu` aggregates
heterogeneous cluster physical core counts, reports the true SoC peak cpufreq,
and surfaces `Virtualization: KVM (ARMv8.2-A EL2 VHE)` when `/dev/kvm` is active.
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

# Sum physical cores across heterogeneous ARM64 CPU blocks within socket(s)
cores_matches = [int(m) for m in re.findall(r"^\s*Core\(s\) per socket:\s*(\d+)\s*$", out, re.M)]
total_cores_per_socket = sum(cores_matches) if len(cores_matches) > 1 else (cores_matches[0] if cores_matches else None)

# Collect unique heterogeneous core model names (Prime/Gold first) and dynamic SoC machine name
soc_machine = "QCS6490"
try:
    mtxt = open("/sys/devices/soc0/machine").read().strip()
    if mtxt:
        soc_machine = mtxt
except OSError:
    pass

models = []
for m in re.findall(r"^\s*Model name:\s*(.+?)\s*$", out, re.M):
    if m not in models:
        models.append(m)
combined_model = f"Qualcomm {soc_machine} (" + " + ".join(reversed(models)) + ")" if len(models) > 1 else None

# Read true peak frequency across all online CPUs from cpufreq sysfs
max_khz = 0
for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"):
    try:
        v = int(open(p).read().strip())
        if v > max_khz:
            max_khz = v
    except OSError:
        pass

has_kvm = os.path.exists("/dev/kvm")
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
    if has_kvm and not has_virt_line and not inserted_virt and line.startswith("Vulnerabilities:"):
        new_lines.append("Virtualization:              KVM (ARMv8.2-A EL2 VHE)")
        inserted_virt = True
    new_lines.append(line)

if has_kvm and not has_virt_line and not inserted_virt:
    new_lines.append("Virtualization:              KVM (ARMv8.2-A EL2 VHE)")

sys.stdout.write("\n".join(new_lines) + "\n")

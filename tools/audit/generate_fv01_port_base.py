"""Generate audited memory/regulator inputs for an explicitly incomplete FV01 port.

Board peripherals live in the handwritten DTS. This generator does not promote
the result to a complete FV01 device tree or make a boot image.
"""
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[2]
SOURCE=ROOT/"kernel-work/linux-6.18.60/arch/arm64/boot/dts/qcom"
OUT=ROOT/"kernel-work/fv01-port/dts"
OUT.mkdir(parents=True,exist_ok=True)
live=json.loads((ROOT/"scratch/fv01/firmware-analysis/live/running.nodes.json").read_text())


def block(text,marker):
    start=text.index(marker)
    brace=text.index("{",start)
    depth=1
    end=brace+1
    while depth:
        depth+=(text[end]=="{")-(text[end]=="}")
        end+=1
    return text[start:end+1]


def literal(v):
    if isinstance(v,dict):
        return "" if not v["hex"] else " = ["+bytes.fromhex(v["hex"]).hex(" ")+"]"
    if isinstance(v[0],str):
        return " = "+", ".join(json.dumps(x) for x in v)
    return " = <"+" ".join(f"0x{x:x}" for x in v)+">"


header="// SPDX-License-Identifier: BSD-3-Clause\n// FV01 local WIP port, generated from the V02.07 running tree.\n"
soc=(SOURCE/"sc7280.dtsi").read_text()
old_labels=re.findall(r"\b([a-z0-9_]+):\s+[a-z0-9,-]+@[a-f0-9]+\s*\{",block(soc,"\treserved-memory {"))
lines=[header,"// Preserve firmware-owned ranges; consumers must use the labels below."]
lines += [f"/delete-node/ &{name};" for name in old_labels if name != "wlan_ce_mem"]
lines += ["", "/ {", "\treserved-memory {"]
labels={"hyp@80000000":"hyp_mem", "xbl_aop_mem@80700000":"xbl_mem: aop_mem",
        "cmd_db@80860000":"aop_cmd_db_mem", "reserved_xbl_uefi@80880000":"reserved_xbl_uefi_log",
        "secdata_apss@808ff000":"sec_apps_mem", "smem@80900000":"smem_mem", "fw@80b00000":"cpucp_mem",
        "wlan_fw@80c00000":"wlan_fw_mem", "adsp@86700000":"adsp_mem", "cdsp@88f00000":"cdsp_mem",
        "video@8ad00000":"video_mem", "ipa_fw@8b700000":"ipa_fw_mem", "gpu_micro_code@8b71a000":"gpu_zap_mem",
        "mpss@8b800000":"mpss_mem", "wlan@9ae00000":"wpss_mem"}
ledger=[]
for path,props in live.items():
    if not path.startswith("/reserved-memory/") or path.count("/")!=2:
        continue
    name=path.rsplit("/",1)[-1]
    lab=labels.get(name,"fv01_"+re.sub(r"[^a-zA-Z0-9_]","_",name))
    # The factory neuron_block@0/@1 names do not encode the actual address.
    if "reg" in props:
        name=name.split("@")[0].replace("_","-")+"@"+f"{props['reg'][1]:x}"
    else:
        name=name.replace("_","-")
    lines.append(f"\t\t{lab}: {name} {{")
    for k,v in props.items():
        if k not in {"phandle","linux,phandle"}:
            lines.append("\t\t\t"+k+literal(v)+";")
    lines += ["\t\t};",""]
    ledger.append({"source_path":path,"port_node":name,"labels":lab,"reg":props.get("reg"),
                   "note":"Preserved range/pool, not proof a consumer has been ported."})
lines += ["\t};","};",""]
(OUT/"fv01-memory.dtsi").write_text("\n".join(lines),encoding="utf-8")
(OUT/"memory-provenance.json").write_text(json.dumps(ledger,indent=2),encoding="utf-8")

# Shared PMIC rail topology from the same-version upstream example, then exact
# FV01 voltage constraints for rails that have a direct voltage representation.
rb3=(SOURCE/"qcs6490-rb3gen2.dts").read_text()
reg=block(rb3,"&apps_rsc {")
notes=[]
for path,props in live.items():
    if not path.startswith("/soc/rsc@") or "regulator-name" not in props:
        continue
    m=re.search(r"regulator-(pm7325|pm8350c)-([ls])(\d+)$",path)
    if not m:
        continue
    pmic,kind,idx=m.groups()
    regulator=("ldo" if kind=="l" else "smps")+idx
    pmic_block=block(reg,"regulators-"+("0" if pmic=="pm7325" else "1")+" {")
    match=re.search(r"(\w+): "+regulator+r" \{",pmic_block)
    if not match:
        continue
    old=block(pmic_block,match.group(0))
    new=old
    for field in ("regulator-min-microvolt","regulator-max-microvolt"):
        new=re.sub(field+r" = <\d+>;",field+f" = <{props[field][0]}>;",new)
    reg=reg.replace(old,new)
    notes.append({"source":path,"target_label":match.group(1),"min":props["regulator-min-microvolt"][0],"max":props["regulator-max-microvolt"][0]})
(OUT/"fv01-regulators.dtsi").write_text("// SPDX-License-Identifier: BSD-3-Clause\n// Shared topology from upstream qcs6490-rb3gen2.dts, Copyright (c) 2023-2024 Qualcomm Innovation Center, Inc.\n// Direct voltage constraints reconciled with FV01 V02.07; corner-vote rails and supply topology still require review.\n"+reg+"\n",encoding="utf-8")
(OUT/"regulator-provenance.json").write_text(json.dumps(notes,indent=2),encoding="utf-8")
print("Generated",len(ledger),"memory nodes; reconciled",len(notes),"direct voltage rails")

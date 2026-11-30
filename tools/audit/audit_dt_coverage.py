"""Inventory ALL vendor DT nodes, ancestor status, and exact mainline string matches.

A compatible string match is a search aid, not a working driver or ABI verdict.
"""
import csv
import json
from collections import defaultdict
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[2]
OUT=ROOT/"scratch/fv01/firmware-analysis/port-audit"
OUT.mkdir(parents=True,exist_ok=True)
nodes=json.loads((ROOT/"scratch/fv01/firmware-analysis/live/running.nodes.json").read_text())
runtime_file=OUT/"runtime-port-baseline.json"
runtime=json.loads(runtime_file.read_text()) if runtime_file.exists() else {}
bindings=defaultdict(list)
for row in runtime.get("bindings",[]):
    if row.get("of_path"):
        bindings[row["of_path"]].append(row)
compatibles={x for props in nodes.values() for x in props.get("compatible",[]) if isinstance(x,str)}
matches=defaultdict(list)
source=ROOT/"kernel-work/linux-6.18.60"
quoted=re.compile(r'["\']([^"\'\n]+)["\']')
for tree,exts in (("drivers",{".c",".h"}),("Documentation/devicetree/bindings",{".yaml",".txt"})):
    for p in (source/tree).rglob("*"):
        if p.suffix not in exts or not p.is_file():
            continue
        content=p.read_text(errors="replace")
        found=set(quoted.findall(content)) & compatibles
        if p.suffix in {".yaml",".txt"}:
            found |= {x for x in compatibles if x in content}
        for x in found:
            matches[x].append(p.relative_to(source).as_posix())


def enabled(path):
    while path:
        status=nodes.get(path,{}).get("status",["okay"])
        if isinstance(status,list) and status[0] not in ("ok","okay"):
            return False,path
        path=path.rpartition("/")[0] if path!="/" else ""
    return True,None


rows=[]
for path,props in nodes.items():
    active,ancestor=enabled(path)
    comp=props.get("compatible",[])
    rows.append({"path":path,"effective_enabled":active,"disabled_at":ancestor,
                 "compatible":comp,"runtime":bindings.get(path,[]),
                 "exact_source_matches":{x:matches[x] for x in comp if x in matches},
                 "properties":sorted(props)})
(OUT/"all-nodes.json").write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding="utf-8")
active=[r for r in rows if r["effective_enabled"] and r["compatible"]]
with (OUT/"enabled-compatible-nodes.csv").open("w",newline="",encoding="utf-8-sig") as f:
    writer=csv.writer(f)
    writer.writerow(["path","compatible","runtime_driver","runtime_module","exact_source_matches","assessment"])
    for r in active:
        writer.writerow([r["path"],";".join(r["compatible"]),
                         ";".join(str(b["driver"]) for b in r["runtime"]),
                         ";".join(str(b["module"]) for b in r["runtime"]),
                         ";".join(sorted({p for v in r["exact_source_matches"].values() for p in v})),
                         "needs binding/API/board review" if r["exact_source_matches"] else "no exact string match; rename/replacement/source review required"])
summary={"all_nodes":len(rows),"enabled_compatible_nodes":len(active),
         "enabled_with_exact_matches":sum(bool(r["exact_source_matches"]) for r in active),
         "enabled_without_exact_matches":sum(not r["exact_source_matches"] for r in active),
         "runtime_bound":sum(any(b["driver"] for b in r["runtime"]) for r in active),
         "warning":"Counts include vendor framework/config nodes; unmatched strings do NOT imply the same count of missing hardware drivers."}
(OUT/"summary.json").write_text(json.dumps(summary,indent=2))
print(json.dumps(summary,indent=2))
print("Bound but no exact match:")
for r in active:
    if r["runtime"] and not r["exact_source_matches"]:
        print(r["path"],r["compatible"],[(b["driver"],b["module"]) for b in r["runtime"]])

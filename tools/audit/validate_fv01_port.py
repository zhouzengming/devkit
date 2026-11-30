"""Check properties of the compiled FV01 WIP DTB against preserved evidence.

These are structural/provenance checks, not proof the board can boot.
"""
import json
from pathlib import Path
import struct
import sys
from extract_firmware_trees import parse_fdt

ROOT = Path(__file__).resolve().parents[2]
OUT = (Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else
       ROOT / "scratch/fv01/firmware-analysis/kernel-build/fv01-wip-6.18.60")
live = json.loads((ROOT / "scratch/fv01/firmware-analysis/live/running.nodes.json").read_text())
blob = (OUT / "qcs6490-fv01-wip.dtb").read_bytes()
nodes, rendered = parse_fdt(blob)
(OUT / "qcs6490-fv01-wip.dts").write_text(rendered, encoding="utf-8")
(OUT / "qcs6490-fv01-wip.nodes.json").write_text(json.dumps(nodes, indent=2))
ledger = json.loads((ROOT / "kernel-work/fv01-port/dts/memory-provenance.json").read_text())
checks = []


def check(name, condition, detail=None):
    checks.append({"check": name, "passed": bool(condition), "detail": detail})


memory = [p for p, v in live.items() if v.get("device_type") == ["memory"]]
check("DDR bank tuples preserved", nodes["/memory@80000000"]["reg"] == live[memory[0]]["reg"])
for row in ledger:
    original = live[row["source_path"]]
    target = nodes["/reserved-memory/" + row["port_node"]]
    mismatches = {k: {"live": v, "compiled": target.get(k)} for k, v in original.items()
                  if k not in {"phandle", "linux,phandle"} and target.get(k) != v}
    check("reserved-memory " + row["port_node"], not mismatches, mismatches or None)
phandles = {}
duplicates = []
for path, props in nodes.items():
    if "phandle" in props:
        value = props["phandle"][0]
        if value in phandles:
            duplicates.append([value, path, phandles[value]])
        phandles[value] = path
check("unique phandles", not duplicates, duplicates or None)


def find(compatible):
    return next((p, v) for p, v in nodes.items() if compatible in v.get("compatible", []))


fan_path, fan = find("faiot,fv01-fan")
pwm_path = phandles[fan["pwms"][0]]
check("fan channel 3, 1 ms period", fan["pwms"][1:] == [3, 1000000])
check("fan uses PM8350C LPG", "qcom,pm8350c-pwm" in nodes[pwm_path].get("compatible", []), pwm_path)
gpio_path = phandles[fan["power-gpios"][0]]
check("fan raw power GPIO82", fan["power-gpios"][1:] == [82, 0] and gpio_path.endswith("/pinctrl@f100000"), gpio_path)
pin_path = phandles[fan["pinctrl-0"][0]]
pin = nodes[pin_path]
check("fan PMIC GPIO8 func1", pin["pins"] == ["gpio8"] and pin["function"] == ["func1"], pin_path)
check("fan PWM source0 and low drive", pin["power-source"] == [0] and pin["qcom,drive-strength"] == [3])
fan_handle = fan["phandle"][0]
maps = [v["cooling-device"] for p, v in nodes.items() if "cooling-device" in v and v["cooling-device"][0] == fan_handle]
check("fan cooling levels0..3", sorted(maps) == [[fan_handle, i, i] for i in range(4)])
check("fan root platform node", fan_path == "/faiot-fan", fan_path)
check("GPU ZAP filename matches staged source", any(v.get("firmware-name") == ["qcom/fv01/a660_zap.elf"] for v in nodes.values()))
check("PMR735A SID4 present", any(v.get("compatible", [])[:1] == ["qcom,pmr735a"] and v.get("reg", [])[0] == 4 for v in nodes.values()))

rails = json.loads((ROOT / "kernel-work/fv01-port/dts/regulator-provenance.json").read_text())
rail_paths = {}
for row in rails:
    candidates = [(p, v) for p, v in nodes.items() if v.get("regulator-name") == [row["target_label"]]]
    check("one compiled voltage rail " + row["target_label"], len(candidates) == 1)
    if len(candidates) != 1:
        continue
    path, props = candidates[0]
    rail_paths[row["source"]] = path
    original = live[row["source"]]
    check("live voltage limits " + row["target_label"], all(props.get(k) == original.get(k)
          for k in ("regulator-min-microvolt", "regulator-max-microvolt")))
live_handles = {v["phandle"][0]: p for p, v in live.items() if "phandle" in v}
for old_path, new_path, fields in [
    ("/soc/ufshc@1d84000", "/soc@0/ufshc@1d84000", {"vcc-supply": "vcc-supply", "vccq-supply": "vccq-supply"}),
    ("/soc/ufsphy_mem@1d87000", "/soc@0/phy@1d87000", {"vdda-phy-supply": "vdda-phy-supply", "vdda-pll-supply": "vdda-pll-supply"}),
    ("/soc/hsphy@88e3000", "/soc@0/phy@88e3000", {"vdd-supply": "vdda-pll-supply", "vdda18-supply": "vdda18-supply", "vdda33-supply": "vdda33-supply"}),
]:
    for old_field, new_field in fields.items():
        old_rail = live_handles[live[old_path][old_field][0]]
        new_rail = phandles[nodes[new_path][new_field][0]]
        check("supply wiring " + new_path + ":" + new_field, rail_paths.get(old_rail) == new_rail,
              {"live": old_rail, "compiled": new_rail})
check("UFS reset GPIO and polarity", nodes["/soc@0/ufshc@1d84000"]["reset-gpios"][1:] == live["/soc/ufshc@1d84000"]["reset-gpios"][1:])
check("RTC address and controller", nodes["/soc@0/geniqup@9c0000/i2c@984000/rtc@30"]["reg"] == [0x30])


def reservations(data):
    offset = struct.unpack_from(">I", data, 16)[0]
    result = []
    while True:
        address, size = struct.unpack_from(">QQ", data, offset)
        offset += 16
        if not (address or size):
            return result
        result.append([address, size])


live_blob = (ROOT / "scratch/fv01/firmware-analysis/live/running.dtb").read_bytes()
check("FDT memreserve entries preserved", reservations(blob) == reservations(live_blob))
result = {"status": "WIP_DO_NOT_FLASH", "checks": checks, "passed": all(x["passed"] for x in checks),
          "limits": "No boot, pin waveform, driver binding, firmware authentication, or hardware function is proven."}
(OUT / "static-dt-validation.json").write_text(json.dumps(result, indent=2))
print(json.dumps({"passed": result["passed"], "checks": len(checks), "failures": [x for x in checks if not x["passed"]]}, indent=2))
assert result["passed"]

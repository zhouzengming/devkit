"""Bounded ADB diagnostics; preserve original output on the host."""
import argparse
import json
import pathlib
import subprocess
import time

ROOT = pathlib.Path(__file__).resolve().parents[3]
OUT = ROOT / "diagnostics" / "firmware-analysis" / "accelerator-tests"
ADB = r"C:\Dev\platform-tools\adb.exe"
SERIAL = "fv01-dev"

def run(name, command, timeout=60):
    OUT.mkdir(parents=True, exist_ok=True)
    start = time.time()
    try:
        p = subprocess.run([ADB, "-s", SERIAL, "shell", command], capture_output=True, timeout=timeout)
        result = {"name": name, "command": command, "exit_code": p.returncode,
                  "stdout": p.stdout.decode("utf-8", "replace").replace("\r", ""),
                  "stderr": p.stderr.decode("utf-8", "replace").replace("\r", "")}
    except subprocess.TimeoutExpired as e:
        result = {"name": name, "command": command, "timed_out": True,
                  "stdout": (e.stdout or b"").decode("utf-8", "replace").replace("\r", ""),
                  "stderr": (e.stderr or b"").decode("utf-8", "replace").replace("\r", "")}
    result["elapsed_seconds"] = round(time.time() - start, 3)
    (OUT / (name + ".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / (name + ".txt")).write_text(result["stdout"] + "\nSTDERR:\n" + result["stderr"], encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("command")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    run(args.name, args.command, args.timeout)

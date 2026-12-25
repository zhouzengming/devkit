#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Unified Qualcomm 9008 (Sahara + Firehose) CLI flasher for FV01 (QCS6490) and FV04 / RhinoPi-X1 (QCS8550).

Works both inside the DevKit repository (`tools/release/flash_9008.py --board {fv01,fv04} --pkg-dir <dir>`)
and as a standalone `flash_9008.py` placed inside an assembled 9008 package directory.

Safety features:
  - Explicit confirmation gate (`--yes` required for non-interactive flashing; `--dry-run` for offline checks)
  - Cross-board ADB / Fastboot serial isolation (`--adb-serial`, `--fastboot-serial`, or `boards/<board>.yaml`)
  - Windows `VID_05C6&PID_9008` auto-detection with `Code 31 (STATUS_OBJECT_NAME_COLLISION)` diagnosis
  - Sahara COM handle PnP race retry loop
  - FV04 `--provision` Cold-9008 relay (clears LUN 1/2 XBL header magic before UFS descriptor commit)
  - Pre-flash `getstorageinfo` LUN 4 block-count guard preventing un-provisioned layout mismatches
  - Default DDR training header reset (`20 KiB` zeroing) on full 6-LUN flash while keeping `rawprogram*.xml` `filename=""` intact (`--keep-ddr-training` to opt out)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any
import xml.etree.ElementTree as ET

BOARD_PROFILES: dict[str, dict[str, Any]] = {
    "fv01": {
        "soc": "QCS6490",
        "programmer": "prog_firehose_ddr.elf",
        "expected_lun4_blocks": 786432,  # nominal 3 GiB (786,432 * 4096 B)
        "min_lun4_blocks": 438367,  # max LUN 4 partition LBA 438,361 + 5-sector BackupGPT
        "pre_zero_xbl_on_provision": False,
        "provision_reacquire_timeout_s": 50.0,
        "cold_9008_hint": (
            "Put FV01 into 9008 mode first (`sudo systemctl --reboot-argument=edl reboot` or hold/short Force Boot while powering on)."
        ),
    },
    "fv04": {
        "soc": "QCS8550",
        "programmer": "xbl_s_devprg_ns.melf",
        "expected_lun4_blocks": 1048576,  # nominal 4 GiB (1,048,576 * 4096 B)
        "min_lun4_blocks": 770855,  # max LUN 4 partition LBA 770,849 + 5-sector BackupGPT
        "pre_zero_xbl_on_provision": True,
        "provision_reacquire_timeout_s": 75.0,
        "cold_9008_hint": (
            "Put FV04 into Cold 9008 mode first: power off, hold the board's EDL key, and tap Power/Reset "
            "(QCS8550 xbl_s_devprg_ns.melf requires Cold Reset when SHRM was previously loaded)."
        ),
    },
}

DEFAULT_QPST_DIRS = (
    r"C:\Program Files (x86)\Qualcomm\QPST\bin",
    r"C:\Program Files\Qualcomm\QPST\bin",
)

FULL_FLASH_XMLS = (
    "rawprogram_unsparse0.xml",
    "rawprogram1.xml",
    "rawprogram2.xml",
    "rawprogram3.xml",
    "rawprogram4.xml",
    "rawprogram5.xml",
    "patch0.xml",
    "patch1.xml",
    "patch2.xml",
    "patch3.xml",
    "patch4.xml",
    "patch5.xml",
)

SYSTEM_ONLY_XMLS = (
    "rawprogram_unsparse0.xml",
    "patch0.xml",
)


def load_board_connection_defaults(board: str) -> dict[str, str]:
    """Optionally read `connection_defaults` from `boards/<board>.yaml` if inside DevKit."""
    script_dir = Path(__file__).resolve().parent
    yaml_path = script_dir.parents[1] / "boards" / f"{board}.yaml"
    out = {"adb_serial": "", "fastboot_serial": ""}
    if not yaml_path.is_file():
        return out
    in_conn = False
    for raw in yaml_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith(" "):
            in_conn = line.strip() == "connection_defaults:"
            continue
        if in_conn and ":" in line:
            k, v = line.strip().split(":", 1)
            v = v.strip().strip('"').strip("'")
            if k in out and v:
                out[k] = v
    return out


def infer_board_from_pkg(pkg_dir: Path) -> str | None:
    if (pkg_dir / "xbl_s_devprg_ns.melf").is_file() or (pkg_dir / "u-boot-fv04-uefi.mbn").is_file():
        return "fv04"
    if (pkg_dir / "xbl_config_kvm.elf").is_file() or (pkg_dir / "fip.elf").is_file():
        return "fv01"
    return None


def find_qpst_tool(name: str, qpst_dir: Path | None = None) -> str:
    candidates: list[Path] = []
    if qpst_dir:
        candidates.append(qpst_dir)
    env_dir = os.environ.get("QPST_BIN", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    which_hit = shutil.which(name)
    if which_hit:
        return which_hit
    for d in DEFAULT_QPST_DIRS:
        candidates.append(Path(d))

    for d in candidates:
        p = d / name
        if p.is_file():
            return str(p)
    searched = [str(d) for d in candidates]
    sys.exit(
        f"ERROR: Could not find {name}. Install Qualcomm QPST or pass --qpst-dir / set QPST_BIN.\n"
        f"Searched: {searched}"
    )


def compute_min_lun4_blocks(pkg_dir: Path, fallback_min: int) -> int:
    """Compute minimum 4K blocks required on LUN 4 from `gpt_main4.bin` / `rawprogram4.xml` plus 5-sector BackupGPT."""
    req = fallback_min
    gpt4 = pkg_dir / "gpt_main4.bin"
    if gpt4.is_file():
        raw = gpt4.read_bytes()
        if len(raw) >= 6 * 4096 and raw[4096:4104] == b"EFI PART":
            num_entries, entry_sz = struct.unpack_from("<II", raw, 4096 + 80)
            if entry_sz == 128:
                pe_buf = raw[2 * 4096 : 6 * 4096]
                for slot in range(min(num_entries, len(pe_buf) // 128)):
                    ent = pe_buf[slot * 128 : (slot + 1) * 128]
                    if ent[:16] != b"\x00" * 16:
                        _flba, llba = struct.unpack_from("<QQ", ent, 32)
                        req = max(req, int(llba) + 6)
    raw4 = pkg_dir / "rawprogram4.xml"
    if raw4.is_file():
        for el in ET.parse(raw4).getroot().findall("program"):
            st = el.attrib.get("start_sector", "").strip()
            if st.isdigit():
                end_excl = int(st) + int(el.attrib.get("num_partition_sectors", "0"))
                req = max(req, end_excl + 5)
    return req


def find_ddr_partition_entry(pkg_dir: Path) -> dict[str, Any]:
    """Locate the protected 'ddr' training partition in rawprogram*.xml without modifying package XMLs."""
    candidates = [pkg_dir / "rawprogram3.xml"] + sorted(pkg_dir.glob("rawprogram*.xml"))
    visited: set[Path] = set()
    for xml_path in candidates:
        if not xml_path.is_file() or xml_path in visited:
            continue
        visited.add(xml_path)
        root = ET.parse(xml_path).getroot()
        if root.tag != "data":
            continue
        for el in root.findall("program"):
            if el.attrib.get("label", "").strip().lower() != "ddr":
                continue
            fn = el.attrib.get("filename", "").strip()
            if fn:
                sys.exit(
                    f"ERROR: Safety violation in {xml_path.name}: calibration partition 'ddr' "
                    f"must keep filename=\"\" by default (found {fn!r})."
                )
            lun = int(el.attrib["physical_partition_number"])
            start_sec = int(el.attrib["start_sector"])
            num_sec = int(el.attrib["num_partition_sectors"])
            sec_sz = int(el.attrib.get("SECTOR_SIZE_IN_BYTES", "4096"))
            if num_sec < 5:
                sys.exit(f"ERROR: Partition 'ddr' in {xml_path.name} has < 5 sectors ({num_sec}).")
            reset_secs = 5
            return {
                "source_xml": xml_path.name,
                "lun": lun,
                "start_sector": start_sec,
                "partition_sectors": num_sec,
                "sector_size": sec_sz,
                "reset_sectors": reset_secs,
                "reset_bytes": reset_secs * sec_sz,
            }
    sys.exit(f"ERROR: Could not find label=\"ddr\" partition entry in {pkg_dir}/rawprogram*.xml")


def validate_package_files(pkg_dir: Path, prog_name: str, xml_names: tuple[str, ...], need_provision: bool) -> dict[str, Any]:
    if not pkg_dir.is_dir():
        sys.exit(f"ERROR: Package directory does not exist: {pkg_dir}")

    prog_path = pkg_dir / prog_name
    if not prog_path.is_file():
        sys.exit(f"ERROR: Missing Firehose programmer in package directory: {prog_path}")

    if need_provision and not (pkg_dir / "provision_ufs31.xml").is_file():
        sys.exit(f"ERROR: Missing provision_ufs31.xml in package directory: {pkg_dir / 'provision_ufs31.xml'}")

    referenced_files: list[str] = []
    seen: set[str] = set()
    program_entries = 0
    for xml_name in xml_names:
        xml_path = pkg_dir / xml_name
        if not xml_path.is_file():
            sys.exit(f"ERROR: Missing required XML file: {xml_path}")
        root = ET.parse(xml_path).getroot()
        if root.tag == "data":
            for el in root.findall("program"):
                fn = el.attrib.get("filename", "").strip()
                if not fn:
                    continue
                program_entries += 1
                target = pkg_dir / fn
                if not target.is_file():
                    sys.exit(f"ERROR: {xml_name} references missing payload file: {target}")
                max_bytes = int(el.attrib["num_partition_sectors"]) * int(el.attrib.get("SECTOR_SIZE_IN_BYTES", "4096"))
                actual = target.stat().st_size
                if actual > max_bytes:
                    sys.exit(
                        f"ERROR: Payload {fn} ({actual} B) exceeds partition {el.attrib.get('label', '?')} "
                        f"capacity ({max_bytes} B) in {xml_name}"
                    )
                if fn not in seen:
                    seen.add(fn)
                    referenced_files.append(fn)

    return {
        "pkg_dir": str(pkg_dir),
        "programmer": prog_name,
        "xml_files": list(xml_names),
        "provision_xml": "provision_ufs31.xml" if need_provision else None,
        "program_tasks": program_entries,
        "unique_payload_files": len(referenced_files),
    }


def query_9008_port(fail_on_code31: bool = False) -> str | None:
    if os.name != "nt":
        for candidate in sorted(Path("/dev").glob("ttyUSB*")):
            return str(candidate)
        return None

    ps = (
        "Get-CimInstance Win32_PnPEntity | Where-Object { $_.PNPDeviceID -like '*VID_05C6&PID_9008*' } "
        "| ForEach-Object { \"$($_.Name)|$($_.ConfigManagerErrorCode)\" }"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=15,
    )
    code31_com: tuple[str, str] | None = None
    for ln in r.stdout.splitlines():
        if "|" not in ln:
            continue
        name, err_code = ln.rsplit("|", 1)
        m = re.search(r"\((COM\d+)\)", name)
        if not m:
            continue
        com = m.group(1)
        ec = err_code.strip()
        if ec == "0":
            return com
        if ec == "31":
            code31_com = (com, name.strip())

    if fail_on_code31 and code31_com:
        com, name = code31_com
        sys.exit(
            f"ERROR: Windows assigned {com} to QDLoader 9008, which collides with an existing kernel COM object "
            f"(Code 31 / STATUS_OBJECT_NAME_COLLISION, e.g. Snapdragon ACPI UART on {com}).\n"
            f"Fix: Either plug the USB cable into another host USB port, or in Device Manager -> "
            f"{name} -> Port Settings -> Advanced, reassign {com} to a free port such as COM18."
        )
    return None


def resolve_single_target(tool: str, subcmd: list[str], explicit_serial: str, flag_name: str) -> list[str] | None:
    """Return `[tool]` or `[tool, '-s', serial]` if target is attached; abort if multiple devices are ambiguous."""
    try:
        r = subprocess.run([tool, *subcmd], capture_output=True, text=True, timeout=15)
    except Exception:
        return None

    serials: list[str] = []
    for ln in r.stdout.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("List of devices"):
            continue
        parts = ln.split()
        if len(parts) >= 2 and parts[1] in ("device", "fastboot"):
            serials.append(parts[0])

    if not serials:
        return None
    if explicit_serial:
        return [tool, "-s", explicit_serial] if explicit_serial in serials else None
    if len(serials) > 1:
        sys.exit(
            f"ERROR: Multiple {tool} devices detected ({serials}). "
            f"Pass {flag_name} <serial> to prevent cross-board flashing!"
        )
    return [tool, "-s", serials[0]]


def try_reboot_edl(adb_serial: str = "", fastboot_serial: str = "") -> bool:
    """Transition target from ADB or U-Boot Fastboot into 9008 EDL."""
    adb_prefix = resolve_single_target("adb", ["devices"], adb_serial, "--adb-serial")
    if adb_prefix:
        print("                Rebooting ADB target into 9008 EDL (`adb reboot edl`)...", flush=True)
        try:
            r_uid = subprocess.run([*adb_prefix, "shell", "id -u"], capture_output=True, text=True, timeout=5)
            if r_uid.returncode == 0 and r_uid.stdout.strip() != "0":
                subprocess.run([*adb_prefix, "root"], capture_output=True, timeout=6)
                for _ in range(12):
                    time.sleep(0.5)
                    re_prefix = resolve_single_target("adb", ["devices"], adb_serial, "--adb-serial")
                    if re_prefix:
                        adb_prefix = re_prefix
                        break
            r_edl = subprocess.run([*adb_prefix, "reboot", "edl"], capture_output=True, text=True, timeout=8)
            edl_msg = f"{r_edl.stdout or ''}\n{r_edl.stderr or ''}".lower()
            if r_edl.returncode == 0 and "failed" not in edl_msg and "not permitted" not in edl_msg:
                return True
            subprocess.run(
                [
                    *adb_prefix,
                    "shell",
                    "nohup sh -c 'sync; sleep 0.3; systemctl --no-block --reboot-argument=edl reboot' >/dev/null 2>&1 &",
                ],
                capture_output=True,
                timeout=8,
            )
            return True
        except Exception:
            return False

    fb_prefix = resolve_single_target("fastboot", ["devices"], fastboot_serial, "--fastboot-serial")
    if fb_prefix:
        print("                Detected target in U-Boot Fastboot; issuing `fastboot oem edl`...", flush=True)
        try:
            subprocess.run([*fb_prefix, "oem", "edl"], capture_output=True, timeout=10)
            return True
        except Exception:
            return False

    return False


def format_device_path(port: str) -> str:
    if os.name == "nt" and not port.startswith(r"\\."):
        return rf"\\.\{port}"
    return port


def run_sahara_upload(
    sahara_exe: str,
    dev_path: str,
    prog_path: Path,
    work_tmp: Path,
    board: str,
    retries: int = 8,
) -> None:
    """Upload Firehose programmer via Sahara, retrying briefly if Windows PnP is still binding the COM handle."""
    last_err = ""
    for attempt in range(1, retries + 1):
        r = subprocess.run(
            [sahara_exe, "-p", dev_path, "-s", f"13:{prog_path}"],
            cwd=str(work_tmp),
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = (r.stdout or "") + "\n" + (r.stderr or "")
        if r.returncode == 0 and "Sahara protocol completed" in out:
            return
        last_err = out.strip()
        if "Failed to open com port handle" in out and attempt < retries:
            time.sleep(1.5)
            continue
        if r.returncode == 0:
            return
        break

    extra_hint = ""
    if board == "fv04":
        extra_hint = (
            "\nNote: On FV04 (QCS8550), if 9008 was entered via warm reset after SHRM loaded, "
            "xbl_s_devprg_ns.melf rejects warm DDR init. Power off completely, hold EDL, and tap Power/Reset."
        )
    raise RuntimeError(f"QSaharaServer failed on {dev_path}:\n{last_err}{extra_hint}")


def detect_9008_port(
    board: str,
    auto_edl: bool = False,
    adb_serial: str = "",
    fastboot_serial: str = "",
) -> str:
    port = query_9008_port(fail_on_code31=True)
    if port:
        return port
    if auto_edl and try_reboot_edl(adb_serial=adb_serial, fastboot_serial=fastboot_serial):
        print("Waiting for Qualcomm QDLoader 9008 port enumeration...", flush=True)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 35.0:
            port = query_9008_port(fail_on_code31=False)
            if port:
                time.sleep(1.0)
                return port
            time.sleep(1.0)
        query_9008_port(fail_on_code31=True)
    sys.exit(f"ERROR: No Qualcomm QDLoader 9008 port detected.\n{BOARD_PROFILES[board]['cold_9008_hint']}")


def confirm_flash(board: str, port: str, pkg_dir: Path, mode_desc: str, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not sys.stdin.isatty():
        sys.exit(
            "ERROR: Refusing to run destructive 9008 UFS write in non-interactive mode without --yes.\n"
            "Re-run with --yes after confirming board identity and backup status."
        )
    print(
        f"\n[CONFIRM] Target board : {board.upper()} ({BOARD_PROFILES[board]['soc']})\n"
        f"          9008 port    : {port}\n"
        f"          Package dir  : {pkg_dir}\n"
        f"          Operation    : {mode_desc}",
        flush=True,
    )
    ans = input("Type 'yes' to proceed with 9008 flashing: ").strip()
    if ans != "yes":
        sys.exit("Aborted by user.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--board",
        choices=("fv01", "fv04"),
        help="Target board ID (fv01 or fv04 [FV04 / RhinoPi-X1]; required unless inferable from --pkg-dir)",
    )
    ap.add_argument(
        "--pkg-dir",
        type=Path,
        help="Path to assembled 9008 package directory (defaults to script directory if rawprogram_unsparse0.xml is adjacent)",
    )
    ap.add_argument("--qpst-dir", type=Path, help="Directory containing QSaharaServer.exe and fh_loader.exe (or set QPST_BIN)")
    ap.add_argument("--port", help="Explicit 9008 serial port (e.g. COM10 or /dev/ttyUSB0); auto-detected if omitted")
    ap.add_argument("--adb-serial", default="", help="Explicit ADB serial when using --auto-edl with multiple boards")
    ap.add_argument("--fastboot-serial", default="", help="Explicit Fastboot serial when using --auto-edl with multiple boards")
    ap.add_argument("--auto-edl", action="store_true", help="Automatically transition from ADB or U-Boot Fastboot into 9008 EDL")
    ap.add_argument("--provision", action="store_true", help="Run UFS 3.1 Provision first, then flash all LUNs")
    ap.add_argument("--provision-only", action="store_true", help="Only apply UFS 3.1 Provision (provision_ufs31.xml) and reset")
    ap.add_argument("--system-only", action="store_true", help="Only flash LUN 0 Ubuntu rootfs + Primary/Backup GPT")
    ddr_grp = ap.add_mutually_exclusive_group()
    ddr_grp.add_argument(
        "--reset-ddr-training",
        dest="reset_ddr_training",
        action="store_const",
        const=True,
        default=None,
        help=(
            "Zero the first 5 sectors (20 KiB) of the 'ddr' partition to force fresh "
            "XBL JEDEC LPDDR training on next boot (enabled by default for full 6-LUN flash)"
        ),
    )
    ddr_grp.add_argument(
        "--keep-ddr-training",
        "--no-reset-ddr-training",
        dest="reset_ddr_training",
        action="store_const",
        const=False,
        help="Preserve existing 'ddr' training cache untouched during full 6-LUN flash",
    )
    ap.add_argument("--no-reset", action="store_true", help="Do not reset board after download completes")
    ap.add_argument("--log-dir", type=Path, help="Optional directory to archive Firehose trace logs")
    ap.add_argument("--dry-run", action="store_true", help="Validate package XMLs, payloads, and QPST tools without touching hardware")
    ap.add_argument("--skip-qpst-check", action="store_true", help="With --dry-run, skip checking QSaharaServer/fh_loader installation")
    ap.add_argument("--yes", action="store_true", help="Confirm destructive 9008 flashing without interactive prompt")
    args = ap.parse_args()

    if args.provision_only and args.system_only:
        sys.exit("ERROR: --provision-only and --system-only are mutually exclusive.")
    if args.provision_only and args.reset_ddr_training is True:
        sys.exit("ERROR: --provision-only and --reset-ddr-training are mutually exclusive.")

    do_reset_ddr = (
        (not args.provision_only and not args.system_only)
        if args.reset_ddr_training is None
        else bool(args.reset_ddr_training)
    )

    script_dir = Path(__file__).resolve().parent
    pkg_dir = args.pkg_dir.resolve() if args.pkg_dir else script_dir
    if not args.pkg_dir and not (pkg_dir / "rawprogram_unsparse0.xml").is_file():
        sys.exit("ERROR: Pass --pkg-dir <9008-package-dir> pointing to the unpacked 9008 flash package.")

    board = args.board or infer_board_from_pkg(pkg_dir)
    if not board:
        sys.exit("ERROR: Could not infer board from --pkg-dir; please pass --board {fv01,fv04} explicitly.")

    profile = BOARD_PROFILES[board]
    prog_name = str(profile["programmer"])
    expected_lun4 = int(profile["expected_lun4_blocks"])
    min_lun4 = compute_min_lun4_blocks(pkg_dir, int(profile["min_lun4_blocks"]))
    xml_tuple = () if args.provision_only else (SYSTEM_ONLY_XMLS if args.system_only else FULL_FLASH_XMLS)
    need_prov = bool(args.provision or args.provision_only)

    summary = validate_package_files(pkg_dir, prog_name, xml_tuple, need_provision=need_prov)
    ddr_plan = find_ddr_partition_entry(pkg_dir) if do_reset_ddr else None

    sahara = ""
    fh = ""
    if not (args.dry_run and args.skip_qpst_check):
        sahara_bin = "QSaharaServer.exe" if os.name == "nt" else "QSaharaServer"
        fh_bin = "fh_loader.exe" if os.name == "nt" else "fh_loader"
        sahara = find_qpst_tool(sahara_bin, args.qpst_dir)
        fh = find_qpst_tool(fh_bin, args.qpst_dir)

    if args.dry_run:
        summary.update(
            {
                "board": board,
                "soc": profile["soc"],
                "expected_lun4_blocks": expected_lun4,
                "min_lun4_blocks": min_lun4,
                "reset_ddr_training": do_reset_ddr,
                "ddr_reset_plan": ddr_plan,
                "sahara_tool": sahara or "(skipped)",
                "fh_loader_tool": fh or "(skipped)",
                "dry_run": True,
            }
        )
        print(json.dumps(summary, indent=2))
        return 0

    conn_defaults = load_board_connection_defaults(board)
    adb_serial = args.adb_serial or conn_defaults["adb_serial"]
    fastboot_serial = args.fastboot_serial or conn_defaults["fastboot_serial"]

    port = args.port or detect_9008_port(
        board=board,
        auto_edl=args.auto_edl,
        adb_serial=adb_serial,
        fastboot_serial=fastboot_serial,
    )
    dev_path = format_device_path(port)
    prog_path = pkg_dir / prog_name

    mode_desc = (
        "UFS 3.1 Provision ONLY"
        if args.provision_only
        else ("UFS 3.1 Provision + Full 6-LUN Flash" if args.provision else ("LUN 0 System-Only Flash" if args.system_only else "Full 6-LUN Flash"))
    )
    if ddr_plan is not None:
        mode_desc += (
            f" + Reset DDR Training Cache (LUN {ddr_plan['lun']} LBA {ddr_plan['start_sector']}, "
            f"{ddr_plan['reset_sectors']} sectors)"
        )
    confirm_flash(board=board, port=port, pkg_dir=pkg_dir, mode_desc=mode_desc, assume_yes=args.yes)

    if args.log_dir:
        args.log_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f"{board}-9008-") as tmp_str:
        work_tmp = Path(tmp_str)

        if need_prov:
            print(f"[Provision 1/3] Target {board.upper()} on 9008 port: {port}", flush=True)
            print(f"[Provision 2/3] Uploading Firehose programmer ({prog_name}) via Sahara...", flush=True)
            t_s1 = time.monotonic()
            run_sahara_upload(sahara, dev_path, prog_path, work_tmp, board=board)
            print(f"                Sahara upload finished in {time.monotonic() - t_s1:.2f}s", flush=True)
            time.sleep(1.5)

            prov_xml = pkg_dir / "provision_ufs31.xml"
            reset_xml = work_tmp / "reset_1s.xml"
            reset_xml.write_text(
                '<?xml version="1.0" ?><data><power DelayInSeconds="1" value="reset" /></data>\n',
                encoding="utf-8",
                newline="\n",
            )
            prov_trace = work_tmp / "prov_trace.txt"
            print(f"[Provision 3/3] Applying UFS 3.1 Provision ({prov_xml.name}) and resetting target...", flush=True)

            if profile["pre_zero_xbl_on_provision"] and not args.provision_only:
                # Clear XBL header magic on LUN 1/2 BEFORE UFS descriptor commit on QCS8550 so the
                # post-provision Hard Reset lands directly in Cold 9008 without loading SHRM.
                zero4k = work_tmp / "zero4k.bin"
                zero4k.write_bytes(b"\x00" * 4096)
                pre_edl_xml = work_tmp / "pre_edl_zero.xml"
                pre_edl_xml.write_text(
                    '<?xml version="1.0" ?><data>'
                    '<program SECTOR_SIZE_IN_BYTES="4096" filename="zero4k.bin" num_partition_sectors="1" physical_partition_number="1" start_sector="6" />'
                    '<program SECTOR_SIZE_IN_BYTES="4096" filename="zero4k.bin" num_partition_sectors="1" physical_partition_number="2" start_sector="6" />'
                    "</data>\n",
                    encoding="utf-8",
                    newline="\n",
                )
                subprocess.run(
                    [
                        fh,
                        f"--port={dev_path}",
                        "--memoryname=ufs",
                        "--sectorsizeinbytes=4096",
                        f"--search_path={work_tmp}",
                        f"--sendxml={pre_edl_xml}",
                        "--noprompt",
                    ],
                    cwd=str(work_tmp),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            subprocess.run(
                [
                    fh,
                    f"--port={dev_path}",
                    "--memoryname=ufs",
                    "--sectorsizeinbytes=4096",
                    f"--search_path={pkg_dir}",
                    f"--sendxml={prov_xml},{reset_xml}",
                    f"--porttracename={prov_trace}",
                    "--noprompt",
                ],
                cwd=str(work_tmp),
                timeout=60,
                check=True,
            )
            if args.log_dir and prov_trace.is_file():
                shutil.copyfile(prov_trace, args.log_dir / "prov_trace.txt")

            print("                Waiting for target reset to apply UFS geometry...", flush=True)
            time.sleep(2.0)
            t_disc = time.monotonic()
            while time.monotonic() - t_disc < 12.0:
                if query_9008_port(fail_on_code31=False) is None:
                    break
                time.sleep(0.5)
            time.sleep(1.2)

            if args.provision_only:
                print(f"SUCCESS: {board.upper()} UFS 3.1 Provision completed.", flush=True)
                return 0

            print("                Waiting to re-acquire 9008 EDL port for full flash...", flush=True)
            re_port: str | None = None
            edl_triggered = False
            re_timeout = float(profile["provision_reacquire_timeout_s"])
            t_re = time.monotonic()
            while time.monotonic() - t_re < re_timeout:
                c = query_9008_port(fail_on_code31=False)
                if c:
                    re_port = c
                    break
                if not edl_triggered and try_reboot_edl(adb_serial=adb_serial, fastboot_serial=fastboot_serial):
                    edl_triggered = True
                    print("                Triggered automatic transition back into 9008 EDL...", flush=True)
                time.sleep(1.0)

            if not re_port:
                sys.exit(
                    f"UFS Provision succeeded, but 9008 port did not re-enumerate automatically.\n"
                    f"Put {board.upper()} into 9008 mode and re-run without --provision."
                )
            port = re_port
            dev_path = format_device_path(port)
            time.sleep(1.2)

        print(f"[Flash 1/3] Target {board.upper()} on 9008 port: {port}", flush=True)
        print(f"[Flash 2/3] Uploading Firehose programmer ({prog_name}) via Sahara...", flush=True)
        t_s2 = time.monotonic()
        run_sahara_upload(sahara, dev_path, prog_path, work_tmp, board=board)
        print(f"            Sahara upload finished in {time.monotonic() - t_s2:.2f}s", flush=True)
        time.sleep(1.5)

        info_xml = work_tmp / "getinfo4.xml"
        info_trace = work_tmp / "info_trace.txt"
        info_xml.write_text(
            '<?xml version="1.0" ?><data><getstorageinfo physical_partition_number="4" /></data>\n',
            encoding="utf-8",
            newline="\n",
        )
        r_info = subprocess.run(
            [
                fh,
                f"--port={dev_path}",
                "--memoryname=ufs",
                "--sectorsizeinbytes=4096",
                f"--sendxml={info_xml}",
                f"--porttracename={info_trace}",
                "--noprompt",
            ],
            cwd=str(work_tmp),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if args.log_dir and info_trace.is_file():
            shutil.copyfile(info_trace, args.log_dir / "info_trace.txt")
        trace_txt = info_trace.read_text(encoding="utf-8", errors="ignore") if info_trace.is_file() else ""
        m_sec = re.search(r'total_blocks["=:\s]+(\d+)', (r_info.stdout or "") + "\n" + (r_info.stderr or "") + "\n" + trace_txt)
        if m_sec:
            lun4_blks = int(m_sec.group(1))
            if lun4_blks < min_lun4:
                sys.exit(
                    f"ERROR: Target UFS LUN 4 has only {lun4_blks} blocks "
                    f"(minimum {min_lun4} required; nominal is {expected_lun4}).\n"
                    f"Run with --provision first to apply standard {board.upper()} UFS 3.1 LUN geometry!"
                )
            if lun4_blks != expected_lun4:
                print(
                    f"            Verified target UFS LUN 4 blocks: {lun4_blks} "
                    f"(>= {min_lun4} required; nominal {expected_lun4}, patch4.xml will adapt BackupGPT)",
                    flush=True,
                )
            else:
                print(f"            Verified target UFS LUN 4 blocks: {lun4_blks}", flush=True)
        time.sleep(0.5)

        if ddr_plan is not None:
            ddr_zero_bin = work_tmp / "ddr_reset_5sectors.bin"
            ddr_zero_bin.write_bytes(b"\x00" * int(ddr_plan["reset_bytes"]))
            ddr_zero_xml = work_tmp / "rawprogram_reset_ddr.xml"
            ddr_zero_xml.write_text(
                '<?xml version="1.0" ?><data>'
                f'<program SECTOR_SIZE_IN_BYTES="{ddr_plan["sector_size"]}" '
                f'filename="{ddr_zero_bin.name}" label="ddr" '
                f'num_partition_sectors="{ddr_plan["reset_sectors"]}" '
                f'physical_partition_number="{ddr_plan["lun"]}" '
                f'start_sector="{ddr_plan["start_sector"]}" />'
                "</data>\n",
                encoding="utf-8",
                newline="\n",
            )
            ddr_trace = work_tmp / "ddr_reset_trace.txt"
            print(
                f"            Resetting DDR training header on LUN {ddr_plan['lun']} "
                f"LBA {ddr_plan['start_sector']} ({ddr_plan['reset_sectors']} sectors / {ddr_plan['reset_bytes']} B)...",
                flush=True,
            )
            subprocess.run(
                [
                    fh,
                    f"--port={dev_path}",
                    "--memoryname=ufs",
                    f"--sectorsizeinbytes={ddr_plan['sector_size']}",
                    f"--search_path={work_tmp}",
                    f"--sendxml={ddr_zero_xml}",
                    "--zlpawarehost=1",
                    "--noprompt",
                    f"--porttracename={ddr_trace}",
                ],
                cwd=str(work_tmp),
                timeout=60,
                check=True,
            )
            if args.log_dir and ddr_trace.is_file():
                shutil.copyfile(ddr_trace, args.log_dir / "ddr_reset_trace.txt")

        xml_csv = ",".join(xml_tuple)
        flash_trace = work_tmp / "flash_trace.txt"
        print(f"[Flash 3/3] Flashing {xml_csv} ...", flush=True)
        t_fl = time.monotonic()
        cmd = [
            fh,
            f"--port={dev_path}",
            "--memoryname=ufs",
            "--sectorsizeinbytes=4096",
            f"--search_path={pkg_dir}",
            f"--sendxml={xml_csv}",
            "--setactivepartition=1",
            "--showpercentagecomplete",
            "--zlpawarehost=1",
            "--noprompt",
            f"--porttracename={flash_trace}",
        ]
        if not args.no_reset:
            cmd.append("--reset")
        subprocess.run(cmd, cwd=str(work_tmp), timeout=1800, check=True)
        elapsed_fl = time.monotonic() - t_fl
        if args.log_dir and flash_trace.is_file():
            shutil.copyfile(flash_trace, args.log_dir / "flash_trace.txt")
        print(f"SUCCESS: {board.upper()} 9008 flashing completed in {elapsed_fl:.2f}s!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

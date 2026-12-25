#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Synchronize per-interface source-based policy routing for independent NIC ports.

Ensures that when multiple physical ports (e.g. swp1..swp4, wlan0) are connected
to the SAME Layer-2/Layer-3 subnet simultaneously, traffic using a given port's
IP address strictly enters and exits through that exact physical port:

  - Tier 1 (pref 10000+ifindex -> table 1000+ifindex):
      On-link & static subnet routes bound to that specific port.
  - Tier 2 (pref 15000 -> main suppress_prefixlength 0):
      Preserves reachability to other local interfaces (docker0, usb0, VPNs,
      and distinct subnets on sibling ports).
  - Tier 3 (pref 20000+ifindex -> table 2000+ifindex):
      Default gateway route bound to that specific port.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import pathlib
import subprocess
import sys

LOCK_DIR = pathlib.Path("/run/qcom-fv")
LOCK_FILE = LOCK_DIR / "policy-route.lock"

PREF_ONLINK_BASE = 10000
PREF_ONLINK_MAX = 10999
PREF_MAIN_NONDEFAULT = 15000
PREF_DEFAULT_BASE = 20000
PREF_DEFAULT_MAX = 20999

TABLE_ONLINK_BASE = 1000
TABLE_DEFAULT_BASE = 2000

EXCLUDED_PREFIXES = (
    "lo",
    "docker",
    "br-",
    "virbr",
    "veth",
    "usb",
    "sit",
    "tun",
    "tap",
    "wg",
    "tailscale",
    "p2p-",
    "fan-",
)


def is_legacy_vendor_kernel() -> bool:
    rel = os.uname().release
    return rel.startswith("5.15.") or rel.startswith("5.4.")


def run_ip(args: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/sbin/ip", *args],
        capture_output=True,
        text=True,
        timeout=5,
        check=check,
    )


def run_ip_json(args: list[str]) -> list[dict]:
    cp = run_ip(["-j", *args])
    if cp.returncode != 0 or not cp.stdout.strip():
        return []
    try:
        data = json.loads(cp.stdout)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def is_dsa_conduit(net_dir: pathlib.Path) -> bool:
    if (net_dir / "dsa").is_dir():
        return True
    for p in net_dir.glob("upper_swp*"):
        if p.exists():
            return True
    return False


def is_physical_member_bridge(net_dir: pathlib.Path) -> bool:
    brif = net_dir / "brif"
    if not brif.is_dir():
        return False
    try:
        return any(p.name.startswith(("swp", "eth", "en")) for p in brif.iterdir())
    except OSError:
        return False


def eligible_interfaces() -> dict[str, int]:
    """Return {ifname: ifindex} for standalone physical L3 interfaces and switch bridges."""
    out: dict[str, int] = {}
    net_root = pathlib.Path("/sys/class/net")
    if not net_root.is_dir():
        return out
    for entry in sorted(net_root.iterdir()):
        name = entry.name
        if name.startswith(EXCLUDED_PREFIXES) or not entry.is_dir():
            continue
        if not (name.startswith(("swp", "eth", "en", "wlan", "wl")) or is_physical_member_bridge(entry)):
            continue
        # Skip enslaved ports (e.g. member of br0 or bond0) and DSA CPU conduit
        if (entry / "master").exists() or is_dsa_conduit(entry):
            continue
        try:
            ifindex = int((entry / "ifindex").read_text(errors="ignore").strip())
        except (OSError, ValueError):
            continue
        if 1 <= ifindex <= 999:
            out[name] = ifindex
    return out


def owned_pref(pref: int) -> bool:
    return (
        (PREF_ONLINK_BASE <= pref <= PREF_ONLINK_MAX)
        or pref == PREF_MAIN_NONDEFAULT
        or (PREF_DEFAULT_BASE <= pref <= PREF_DEFAULT_MAX)
    )


def reconcile_family(family_flag: str, eligible: dict[str, int]) -> None:
    is_v6 = family_flag == "-6"
    host_plen = 128 if is_v6 else 32

    addr_info = {item.get("ifname"): item for item in run_ip_json([family_flag, "addr", "show"])}
    main_routes = run_ip_json([family_flag, "route", "show", "table", "main"])

    active_tables: set[int] = set()
    desired_rules: set[tuple[int, str, int, int | None]] = set()
    # tuple: (pref, src_cidr_or_all, table_id, suppress_prefixlen_or_None)

    for ifname, ifindex in eligible.items():
        ainfo = addr_info.get(ifname) or {}
        ips: list[tuple[str, int]] = []
        for ai in ainfo.get("addr_info", []):
            if ai.get("scope") != "global":
                continue
            if ai.get("deprecated") or ai.get("tentative"):
                continue
            local_ip = ai.get("local")
            plen = ai.get("prefixlen")
            if isinstance(local_ip, str) and isinstance(plen, int):
                ips.append((local_ip, plen))

        t_onlink = TABLE_ONLINK_BASE + ifindex
        t_default = TABLE_DEFAULT_BASE + ifindex

        if not ips:
            continue

        primary_ip = ips[0][0]
        if_routes = [r for r in main_routes if r.get("dev") == ifname]

        onlink_cmds: list[list[str]] = []
        seen_onlink_dsts: set[str] = set()
        default_cmds: list[list[str]] = []

        for r in if_routes:
            dst = r.get("dst")
            rtype = r.get("type")
            if not isinstance(dst, str) or rtype in ("local", "broadcast", "multicast", "anycast"):
                continue
            gw = r.get("gateway")
            prefsrc = r.get("prefsrc") or primary_ip
            flags = r.get("flags") or []

            if dst == "default":
                cmd = [family_flag, "route", "replace", "table", str(t_default), "default"]
                if isinstance(gw, str) and gw:
                    cmd += ["via", gw]
                cmd += ["dev", ifname]
                if not is_v6 and prefsrc:
                    cmd += ["src", prefsrc]
                if (not is_v6 and isinstance(gw, str) and gw) or ("onlink" in flags):
                    cmd.append("onlink")
                default_cmds.append(cmd)
            else:
                seen_onlink_dsts.add(dst)
                cmd = [family_flag, "route", "replace", "table", str(t_onlink), dst]
                if isinstance(gw, str) and gw:
                    cmd += ["via", gw, "dev", ifname]
                    if (not is_v6) or ("onlink" in flags):
                        cmd.append("onlink")
                else:
                    cmd += ["dev", ifname, "scope", "link"]
                if not is_v6 and prefsrc:
                    cmd += ["src", prefsrc]
                onlink_cmds.append(cmd)

        # Synthesize connected prefix routes for any address whose prefix wasn't in main yet
        for ip_str, plen in ips:
            try:
                net_str = str(ipaddress.ip_interface(f"{ip_str}/{plen}").network)
            except ValueError:
                continue
            if plen < host_plen and net_str not in seen_onlink_dsts:
                seen_onlink_dsts.add(net_str)
                cmd = [family_flag, "route", "replace", "table", str(t_onlink), net_str, "dev", ifname, "scope", "link"]
                if not is_v6:
                    cmd += ["src", ip_str]
                onlink_cmds.append(cmd)

        if onlink_cmds:
            run_ip([family_flag, "route", "flush", "table", str(t_onlink)])
            for cmd in onlink_cmds:
                run_ip(cmd)
            active_tables.add(t_onlink)
            for ip_str, _ in ips:
                desired_rules.add((PREF_ONLINK_BASE + ifindex, f"{ip_str}/{host_plen}", t_onlink, None))

        if default_cmds:
            run_ip([family_flag, "route", "flush", "table", str(t_default)])
            for cmd in default_cmds:
                run_ip(cmd)
            active_tables.add(t_default)
            for ip_str, _ in ips:
                desired_rules.add((PREF_DEFAULT_BASE + ifindex, f"{ip_str}/{host_plen}", t_default, None))

    if desired_rules:
        # Table 254 == main
        desired_rules.add((PREF_MAIN_NONDEFAULT, "all", 254, 0))

    existing_rules: set[tuple[int, str, int, int | None]] = set()
    referenced_old_tables: set[int] = set()
    for r in run_ip_json([family_flag, "rule", "show"]):
        pref = r.get("priority")
        if not isinstance(pref, int) or not owned_pref(pref):
            continue
        src = r.get("src", "all")
        srclen = r.get("srclen")
        if src != "all" and isinstance(srclen, int):
            src_key = f"{src}/{srclen}"
        elif src != "all":
            src_key = f"{src}/{host_plen}"
        else:
            src_key = "all"
        t_str = str(r.get("table", ""))
        if t_str == "main":
            tid = 254
        elif t_str.isdigit():
            tid = int(t_str)
        else:
            continue
        sup = r.get("suppress_prefixlen")
        sup_val = int(sup) if isinstance(sup, int) else None
        existing_rules.add((pref, src_key, tid, sup_val))
        if tid != 254:
            referenced_old_tables.add(tid)

    # Add missing rules before removing obsolete ones so live sessions experience zero gap
    for pref, src_key, tid, sup_val in sorted(desired_rules - existing_rules):
        t_arg = "main" if tid == 254 else str(tid)
        cmd = [family_flag, "rule", "add", "pref", str(pref), "from", src_key, "lookup", t_arg]
        if sup_val is not None:
            cmd += ["suppress_prefixlength", str(sup_val)]
        run_ip(cmd)

    for pref, src_key, tid, sup_val in sorted(existing_rules - desired_rules):
        t_arg = "main" if tid == 254 else str(tid)
        cmd = [family_flag, "rule", "del", "pref", str(pref), "from", src_key, "lookup", t_arg]
        if sup_val is not None:
            cmd += ["suppress_prefixlength", str(sup_val)]
        run_ip(cmd)

    for stale_tid in sorted(referenced_old_tables - active_tables):
        run_ip([family_flag, "route", "flush", "table", str(stale_tid)])


def main() -> int:
    if is_legacy_vendor_kernel():
        return 0
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        eligible = eligible_interfaces()
        reconcile_family("-4", eligible)
        reconcile_family("-6", eligible)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Fetch FCM hosts from fcm-hosts-next, keep a rolling 2-day window of upstream
hosts records, merge with manually maintained direct IPs, and generate a
sing-box rule-set of all direct-connected IPs.

Result set = manually maintained IPs/CIDRs (direct_ip_manual.json)
             + upstream FCM hosts seen within the retention window (default 48h).

Produces:
  - direct_ip.json          : rule-set source (JSON), dual-stack ip_cidr
  - direct_ip.srs           : compiled binary (via `sing-box rule-set compile`)
  - direct_ip.version       : metadata (source url, generated time, ip counts)
  - fcm_hosts_history.json  : upstream host -> last_seen state for the window
"""

import ipaddress
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

SOURCE_URL = os.environ.get(
    "FCM_SOURCE_URL",
    "https://raw.githubusercontent.com/cagedbird043/fcm-hosts-next/main/fcm_dual.hosts",
)
SINGBOX_BIN = os.environ.get("SINGBOX_BIN", "sing-box")
MANUAL_JSON = "direct_ip_manual.json"
OUT_JSON = "direct_ip.json"
OUT_SRS = "direct_ip.srs"
OUT_VERSION = "direct_ip.version"
HISTORY_JSON = "fcm_hosts_history.json"
# Upstream records are retained for this many hours since they were last seen.
RETENTION_HOURS = float(os.environ.get("FCM_RETENTION_HOURS", "48"))

TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def fetch(url: str) -> str:
    print(f"[fetch] {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "direct-ip-srs/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8")


def parse_ips(text: str):
    """Parse individual IP addresses from the FCM hosts file."""
    ips = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if not parts:
            continue
        candidate = parts[0]
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        ips.add(str(ip))
    return sorted(ips)


def load_manual_networks(path: str):
    """Load manually maintained CIDR entries keyed by canonical text."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    networks = {}
    for entry in data.get("ip_cidr", []):
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            print(f"[warn] invalid CIDR in {path}: {entry}", file=sys.stderr)
            continue
        networks.setdefault(str(net), net)
    return networks


def parse_ts(value):
    try:
        return datetime.strptime(value, TS_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def fmt_ts(dt: datetime) -> str:
    return dt.strftime(TS_FORMAT)


def load_history(path: str):
    """Load upstream host -> last_seen (UTC datetime) state."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[warn] failed to read {path}: {exc}; starting fresh", file=sys.stderr)
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(hosts, dict):
        print(f"[warn] malformed {path}; starting fresh", file=sys.stderr)
        return {}
    history = {}
    for raw_ip, raw_ts in hosts.items():
        try:
            ip = str(ipaddress.ip_address(raw_ip))
        except ValueError:
            continue
        seen = parse_ts(raw_ts)
        if seen is None:
            continue
        # Keep the most recent sighting if duplicates normalize to the same IP.
        if ip not in history or seen > history[ip]:
            history[ip] = seen
    return history


def update_history(history, current_ips, now: datetime):
    """Drop records older than the retention window, then refresh current hosts."""
    cutoff = now - timedelta(hours=RETENTION_HOURS)
    updated = {ip: seen for ip, seen in history.items() if seen >= cutoff}
    for ip in current_ips:
        updated[ip] = now
    return updated


def dump_history(hosts, now: datetime) -> str:
    retention = (
        int(RETENTION_HOURS) if RETENTION_HOURS.is_integer() else RETENTION_HOURS
    )
    payload = {
        "version": 1,
        "retention_hours": retention,
        "updated_at": fmt_ts(now),
        "hosts": {ip: fmt_ts(hosts[ip]) for ip in sorted(hosts)},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def merge_cidrs(manual_networks, host_ips):
    """Union manual CIDRs with upstream hosts, deduplicating redundant entries."""
    merged = set(manual_networks)
    nets = list(manual_networks.values())
    for ip_text in host_ips:
        ip = ipaddress.ip_address(ip_text)
        # Skip an individual host already covered by a manual CIDR.
        if any(ip.version == net.version and ip in net for net in nets):
            continue
        merged.add(ip_text)
    return sorted(merged)


def build_rule_set(cidrs):
    return {
        "version": 1,
        "rules": [
            {
                "ip_cidr": cidrs,
            }
        ],
    }


def compile_srs(json_path: str) -> bool:
    print(f"[compile] {SINGBOX_BIN} rule-set compile {json_path} -o {OUT_SRS}")
    result = subprocess.run(
        [SINGBOX_BIN, "rule-set", "compile", json_path, "-o", OUT_SRS],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"[warn] sing-box compile failed: {result.stderr}", file=sys.stderr)
        return False
    return True


def json_dumps(rule_set: dict) -> str:
    return json.dumps(rule_set, ensure_ascii=False, indent=2) + "\n"


def read_text(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def main() -> int:
    now = datetime.now(timezone.utc)
    manual_networks = load_manual_networks(MANUAL_JSON)

    text = fetch(SOURCE_URL)
    current = parse_ips(text)

    history = load_history(HISTORY_JSON)
    history = update_history(history, current, now)
    history_content = dump_history(history, now)
    history_changed = read_text(HISTORY_JSON) != history_content

    cidrs = merge_cidrs(manual_networks, set(history))
    if not cidrs:
        print("[error] no IPs parsed; aborting", file=sys.stderr)
        return 1

    rule_set = build_rule_set(cidrs)
    content = json_dumps(rule_set)
    output_changed = read_text(OUT_JSON) != content

    if not output_changed and not history_changed:
        print("[skip] rule-set and history unchanged, no update needed")
        return 2

    if history_changed:
        with open(HISTORY_JSON, "w", encoding="utf-8", newline="\n") as f:
            f.write(history_content)
        print(f"[history] wrote {len(history)} retained upstream hosts -> {HISTORY_JSON}")

    if output_changed:
        with open(OUT_JSON, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        print(
            f"[json] wrote {len(cidrs)} entries "
            f"(manual {len(manual_networks)}, upstream current {len(current)}, "
            f"upstream retained {len(history)}) -> {OUT_JSON}"
        )

        compiled = compile_srs(OUT_JSON)
        if not compiled and not os.path.exists(OUT_SRS):
            print("[warn] .srs not produced; repo will still have .json", file=sys.stderr)

        with open(OUT_VERSION, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"source={SOURCE_URL}\n")
            f.write(f"generated_at={fmt_ts(now)}\n")
            f.write(f"manual={len(manual_networks)}\n")
            f.write(f"fcm={len(history)}\n")
            f.write(f"fcm_current={len(current)}\n")
            f.write(f"retention_hours={RETENTION_HOURS:g}\n")
            f.write(f"total={len(cidrs)}\n")
            f.write(f"compiled={'yes' if compiled else 'no'}\n")
        print(f"[version] wrote {OUT_VERSION}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

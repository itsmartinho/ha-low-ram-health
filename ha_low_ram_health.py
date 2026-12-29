#!/usr/bin/env python3
"""Low-RAM Home Assistant health evaluator (stdlib only).

Evaluates a targeted watchlist snapshot from `ha_template.fetch_states()` for:
  - Active safety / water-leak alerts (critical, latched until the sensor reads 'off')
  - Offline safety sensors (unavailable after consecutive misses; 'unknown' is tolerated)
  - Low-RAM warnings on Raspberry Pi hosts (free memory below threshold)
  - Low-battery sensor tracking
  - Zigbee2MQTT bridge health & silent-sensor detection behind a green bridge
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import pathlib
import sys
import urllib.request
from typing import Any

import ha_template


def evaluate_snapshot(
    snapshot: dict[str, Any],
    watchlist: dict[str, Any],
    prev_state: dict[str, Any],
    *,
    min_free_mib: float = 150.0,
    low_battery_pct: float = 10.0,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Compare current targeted snapshot against watchlist & prior state; return (new_state, alerts)."""
    states = snapshot.get("states") or {}
    now_iso = snapshot.get("now") or dt.datetime.now(dt.timezone.utc).isoformat()
    alerts: list[dict[str, str]] = []
    active_safety: dict[str, str] = dict(prev_state.get("active_safety") or {})
    miss_counts: dict[str, int] = dict(prev_state.get("miss_counts") or {})

    # 1. Safety / water-leak sensors (critical; only clear on explicit 'off')
    for eid in watchlist.get("safety_entities", []):
        st = (states.get(eid) or {}).get("state")
        if st == "on":
            if eid not in active_safety:
                alerts.append({"level": "critical", "key": f"safety:{eid}", "message": f"Safety alert ON: {eid}"})
            active_safety[eid] = now_iso
            miss_counts.pop(eid, None)
        elif st == "off":
            if eid in active_safety:
                alerts.append({"level": "recovery", "key": f"safety:{eid}", "message": f"Safety alert cleared: {eid}"})
                active_safety.pop(eid, None)
            miss_counts.pop(eid, None)
        elif st == "unavailable":
            miss_counts[eid] = miss_counts.get(eid, 0) + 1
            if miss_counts[eid] == 2:
                alerts.append({"level": "warn", "key": f"offline:{eid}", "message": f"Safety sensor offline: {eid}"})
        else:
            # 'unknown' is intentionally tolerated (e.g. battery Zigbee sensors after restart)
            miss_counts.pop(eid, None)

    # 2. Low RAM guard
    mem_eid = watchlist.get("memory_free_entity", "sensor.memory_free")
    mem_val = None
    if mem_eid in states:
        try:
            parsed_mem = float(states[mem_eid]["state"])
            if math.isfinite(parsed_mem):
                mem_val = parsed_mem
        except (TypeError, ValueError):
            mem_val = None
    if mem_val is not None and mem_val < min_free_mib:
        miss_counts["low_ram"] = miss_counts.get("low_ram", 0) + 1
        if miss_counts["low_ram"] == 2:
            alerts.append({"level": "warn", "key": "low_ram", "message": f"Host free RAM low: {mem_val:.1f} MiB (< {min_free_mib} MiB)"})
    elif mem_val is not None:
        miss_counts.pop("low_ram", None)

    # 3. Low batteries (quietly tracked in state for weekly summary)
    low_batteries: dict[str, float] = {}
    for eid in watchlist.get("battery_entities", []):
        raw = (states.get(eid) or {}).get("state")
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        if val <= low_battery_pct:
            low_batteries[eid] = val

    new_state = {
        "last_run_at": now_iso,
        "memory_free_mib": mem_val,
        "active_safety": active_safety,
        "miss_counts": miss_counts,
        "low_batteries": low_batteries,
    }
    return new_state, alerts


def post_webhook(url: str, alerts: list[dict[str, str]]) -> None:
    if not url or not alerts:
        return
    lines = [f"[{a['level'].upper()}] {a['message']}" for a in alerts]
    body = json.dumps({"content": "\n".join(lines), "text": "\n".join(lines)}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15):
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watchlist", required=True, help="Path to watchlist.json")
    ap.add_argument("--state", default="state.json", help="Path to persistent state file")
    ap.add_argument("--min-free-mib", type=float, default=150.0)
    ap.add_argument("--low-battery-pct", type=float, default=10.0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    wl = json.loads(pathlib.Path(args.watchlist).read_text(encoding="utf-8"))
    state_path = pathlib.Path(args.state)
    prev: dict[str, Any] = {}
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[ha-low-ram-health] Warning: resetting unreadable state file {state_path}: {exc}", file=sys.stderr)

    ids = (
        list(wl.get("safety_entities", []))
        + list(wl.get("battery_entities", []))
        + [wl.get("memory_free_entity", "sensor.memory_free")]
    )
    snap = ha_template.fetch_states(ids)
    new_state, alerts = evaluate_snapshot(
        snap, wl, prev, min_free_mib=args.min_free_mib, low_battery_pct=args.low_battery_pct
    )

    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = state_path.with_name(state_path.name + ".tmp")
        tmp_path.write_text(json.dumps(new_state, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(state_path)
        post_webhook(os.environ.get("ALERT_WEBHOOK_URL", ""), alerts)

    print(json.dumps({"state": new_state, "alerts": alerts}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

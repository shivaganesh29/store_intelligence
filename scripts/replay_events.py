#!/usr/bin/env python3
"""Replay a .jsonl event stream into the API as simulated real time.

Reads events in timestamp order and POSTs them to /events/ingest, sleeping
between events in proportion to their real time gaps (divided by --speed). This
drives the live dashboard so the pipeline->API->dashboard path is genuinely
connected, not batch-loaded.

    python scripts/replay_events.py --api http://localhost:8000 \
        --events data/sample_events.jsonl --speed 50
    python scripts/replay_events.py ... --speed 0       # ingest as fast as possible
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import requests

from app.models import iso_epoch  # reuse the canonical parser


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", required=True)
    ap.add_argument("--events", type=Path, default=Path("data/sample_events.jsonl"))
    ap.add_argument("--speed", type=float, default=50.0, help="time compression (0 = no sleep)")
    ap.add_argument("--batch", type=int, default=20)
    args = ap.parse_args()

    url = args.api.rstrip("/") + "/events/ingest"
    events = [json.loads(l) for l in args.events.read_text().splitlines() if l.strip()]
    events.sort(key=lambda e: e["timestamp"])
    print(f"[replay] {len(events)} events -> {url} (speed x{args.speed or 'max'})")

    sent, prev_ep = 0, None
    batch: list[dict] = []

    def flush():
        nonlocal sent
        if not batch:
            return
        r = requests.post(url, json={"events": batch}, timeout=10)
        r.raise_for_status()
        sent += r.json().get("stored", 0)
        batch.clear()

    for e in events:
        ep = iso_epoch(e["timestamp"])
        if args.speed and prev_ep is not None:
            gap = (ep - prev_ep) / args.speed
            if gap > 0:
                flush()                       # flush before sleeping so the dashboard updates live
                time.sleep(min(gap, 2.0))
        prev_ep = ep
        batch.append(e)
        if len(batch) >= args.batch:
            flush()
    flush()
    print(f"[replay] done; {sent} events stored")


if __name__ == "__main__":
    main()

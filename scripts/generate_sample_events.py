#!/usr/bin/env python3
"""Generate a SYNTHETIC sample event stream for demo + validation.

The real CCTV clips are only ~2.5 min each and sit at ~20:10 IST, so they yield
genuine but sparse events (and no POS-correlated purchase in that tiny window).
To exercise the full analytics surface — conversion, funnel drop-off, queue
spikes, dead zones, re-entry, staff exclusion — we generate a realistic day of
events for store ST1008 aligned to the ACTUAL POS transaction times, so
conversion correlation is real rather than hand-set.

This file is clearly labelled synthetic (see DESIGN.md "Sample data"). The API
computes everything from whatever it ingests; nothing here is a hard-coded
metric. Output mirrors the pipeline's schema exactly.

    python scripts/generate_sample_events.py --pos data/pos_transactions.csv \
        --out data/sample_events.jsonl --store-id ST1008
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ZONES = [
    ("THE_FACE_SHOP", "KOREAN_SKINCARE"), ("GOOD_VIBES", "NATURALS"),
    ("LAKME", "MAKEUP"), ("FACES_CANADA", "MAKEUP"), ("MAYBELLINE", "MAKEUP"),
    ("MAKEUP_UNIT", "TRIAL"), ("PMU", "SERVICES"),
]
BILLING = ("CASH_COUNTER", "BILLING")
ENTRY_CAM, FLOOR_CAM, BILL_CAM = "CAM_3", "CAM_2", "CAM_5"


def iso(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def ev(store, cam, vid, etype, dt, zone=None, sku=None, dwell=0, staff=False,
       conf=0.9, queue=None, seq=0):
    return {
        "event_id": str(uuid.uuid4()), "store_id": store, "camera_id": cam,
        "visitor_id": vid, "event_type": etype, "timestamp": iso(dt),
        "zone_id": zone, "dwell_ms": int(dwell), "is_staff": staff,
        "confidence": round(conf, 3),
        "metadata": {"queue_depth": queue, "sku_zone": sku, "session_seq": seq},
    }


def visit(store, vid, t_enter, *, browse, go_billing, staff=False, reentry=False, rng):
    """One visitor session -> list of events."""
    out, seq, t = [], 0, t_enter
    seq += 1
    out.append(ev(store, ENTRY_CAM, vid, "REENTRY" if reentry else "ENTRY", t, staff=staff, seq=seq))
    for (zone, sku) in browse:
        t += timedelta(seconds=rng.randint(20, 70))
        seq += 1
        out.append(ev(store, FLOOR_CAM, vid, "ZONE_ENTER", t, zone, sku, staff=staff, seq=seq))
        dwell = rng.randint(15, 120)
        if dwell >= 30:
            seq += 1
            out.append(ev(store, FLOOR_CAM, vid, "ZONE_DWELL", t + timedelta(seconds=30),
                          zone, sku, dwell=30000, staff=staff, seq=seq))
        t += timedelta(seconds=dwell)
        seq += 1
        out.append(ev(store, FLOOR_CAM, vid, "ZONE_EXIT", t, zone, sku, dwell=dwell * 1000, staff=staff, seq=seq))
    if go_billing:
        t += timedelta(seconds=rng.randint(10, 40))
        seq += 1
        q = rng.randint(1, 3)
        out.append(ev(store, BILL_CAM, vid, "ZONE_ENTER", t, *BILLING, staff=staff, seq=seq))
        if q > 1:
            seq += 1
            out.append(ev(store, BILL_CAM, vid, "BILLING_QUEUE_JOIN", t, *BILLING, queue=q, staff=staff, seq=seq))
        t += timedelta(seconds=rng.randint(30, 120))
        seq += 1
        out.append(ev(store, BILL_CAM, vid, "ZONE_EXIT", t, *BILLING, dwell=60000, staff=staff, seq=seq))
    if not staff:
        t += timedelta(seconds=rng.randint(10, 40))
        seq += 1
        out.append(ev(store, ENTRY_CAM, vid, "EXIT", t, staff=staff, seq=seq))
    return out, t


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pos", type=Path, default=Path("data/pos_transactions.csv"))
    ap.add_argument("--out", type=Path, default=Path("data/sample_events.jsonl"))
    ap.add_argument("--store-id", default="ST1008")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    store = args.store_id
    events: list[dict] = []

    # POS transactions => converting visitors that reach billing just before each txn
    txns = []
    if args.pos.exists():
        for row in csv.DictReader(args.pos.open(encoding="utf-8-sig")):
            if row["store_id"] == store:
                txns.append(datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")))

    n = 0
    for t_tx in txns:
        # converting visitor enters ~4 min before the purchase, browses, then bills
        t_enter = t_tx - timedelta(seconds=rng.randint(180, 300))
        browse = rng.sample(ZONES, rng.randint(1, 3))
        evs, _ = visit(store, f"VIS_buy_{n:03d}", t_enter, browse=browse, go_billing=True, rng=rng)
        # ensure a billing presence inside the conversion window before t_tx
        evs.append(ev(store, BILL_CAM, f"VIS_buy_{n:03d}", "ZONE_ENTER",
                      t_tx - timedelta(seconds=60), *BILLING, seq=99))
        events += evs
        n += 1

    # non-converting browsers (drive funnel drop-off)
    if txns:
        day0 = min(txns)
        for i in range(28):
            t_enter = day0 + timedelta(seconds=rng.randint(0, 9 * 3600))
            browse = rng.sample(ZONES, rng.randint(1, 4))
            go_bill = rng.random() < 0.25  # some reach billing but abandon
            evs, _ = visit(store, f"VIS_browse_{i:03d}", t_enter, browse=browse, go_billing=go_bill, rng=rng)
            if go_bill:  # abandon: left billing without a following purchase
                evs.append(ev(store, BILL_CAM, f"VIS_browse_{i:03d}", "BILLING_QUEUE_ABANDON",
                              t_enter + timedelta(seconds=200), *BILLING, queue=1, seq=98))
            events += evs

        # a group of 3 entering together (counts as 3 ENTRYs, not 1)
        t_grp = day0 + timedelta(hours=2)
        for g in range(3):
            evs, _ = visit(store, f"VIS_group_{g}", t_grp + timedelta(seconds=g),
                           browse=rng.sample(ZONES, 2), go_billing=(g == 0), rng=rng)
            events += evs

        # a re-entry: same visitor exits and returns within the window
        vid_re = "VIS_reentry_0"
        evs1, t_out = visit(store, vid_re, day0 + timedelta(hours=3),
                            browse=[ZONES[0]], go_billing=False, rng=rng)
        events += evs1
        evs2, _ = visit(store, vid_re, t_out + timedelta(seconds=120),
                        browse=[ZONES[2]], go_billing=True, reentry=True, rng=rng)
        events += evs2

        # two staff circulating across all zones (must be excluded from metrics)
        for s in range(2):
            evs, _ = visit(store, f"VIS_staff_{s}", day0 + timedelta(minutes=10 * s),
                           browse=ZONES, go_billing=True, staff=True, rng=rng)
            events += evs

        # a queue spike happening "now" (after every other event) so it is the
        # current queue state the anomaly endpoint reports on.
        latest = max(datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")) for e in events)
        t_spike = latest + timedelta(seconds=15)
        for k in range(6):
            events.append(ev(store, BILL_CAM, f"VIS_spike_{k}", "BILLING_QUEUE_JOIN",
                             t_spike + timedelta(seconds=k), *BILLING, queue=6, seq=1))

    events.sort(key=lambda e: e["timestamp"])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e) + "\n")
    print(f"wrote {len(events)} synthetic events -> {args.out}")
    if events:
        print(f"  window: {events[0]['timestamp']} .. {events[-1]['timestamp']}")


if __name__ == "__main__":
    main()

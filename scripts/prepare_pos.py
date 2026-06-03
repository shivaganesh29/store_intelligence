#!/usr/bin/env python3
"""Collapse the raw Purplle line-item POS export into canonical basket-level
transactions the Intelligence API consumes.

Raw export schema (one row per SKU sold):
    order_id, ..., order_date (DD-MM-YYYY), order_time (HH:MM:SS), store_id,
    store_name, city, total_amount, ...

Canonical schema (one row per basket / checkout):
    store_id, transaction_id, timestamp (ISO-8601 UTC), basket_value_inr

A "transaction" in the challenge is a single checkout. The raw file has one row
per line item, so we group by order_id and sum total_amount. order_time is store
local time (IST = UTC+5:30); we emit UTC so it lines up with detection events.

Usage:
    python scripts/prepare_pos.py data/pos_raw_brigade_2026-04-10.csv \
        --out data/pos_transactions.csv --store-id ST1008
"""
from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))


def to_utc_iso(date_str: str, time_str: str) -> str:
    # date is DD-MM-YYYY, time is HH:MM:SS, both store-local (IST).
    dt = datetime.strptime(f"{date_str} {time_str}", "%d-%m-%Y %H:%M:%S")
    return dt.replace(tzinfo=IST).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def collapse(raw_path: Path, store_id_override: str | None) -> list[dict]:
    baskets: dict[str, dict] = defaultdict(
        lambda: {"value": 0.0, "date": None, "time": None, "store_id": None}
    )
    with raw_path.open(newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            oid = (row.get("order_id") or "").strip()
            if not oid:
                continue
            b = baskets[oid]
            try:
                b["value"] += float(row.get("total_amount") or 0)
            except ValueError:
                pass
            b["date"] = row.get("order_date")
            b["time"] = row.get("order_time")
            b["store_id"] = store_id_override or row.get("store_id")

    out = []
    for oid, b in baskets.items():
        if not (b["date"] and b["time"]):
            continue
        out.append(
            {
                "store_id": b["store_id"],
                "transaction_id": f"TXN_{oid}",
                "timestamp": to_utc_iso(b["date"], b["time"]),
                "basket_value_inr": round(b["value"], 2),
            }
        )
    out.sort(key=lambda r: r["timestamp"])
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("raw", type=Path, help="raw line-item POS export")
    ap.add_argument("--out", type=Path, default=Path("data/pos_transactions.csv"))
    ap.add_argument("--store-id", default=None, help="override store_id (raw uses ST1008)")
    args = ap.parse_args()

    rows = collapse(args.raw, args.store_id)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(
            fh, fieldnames=["store_id", "transaction_id", "timestamp", "basket_value_inr"]
        )
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} baskets -> {args.out}")
    if rows:
        print(f"  window: {rows[0]['timestamp']} .. {rows[-1]['timestamp']}")


if __name__ == "__main__":
    main()

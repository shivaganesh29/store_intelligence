"""GET /stores/{id}/anomalies — active operational anomalies.

Three detectors, each with severity + a concrete suggested_action an on-floor
manager can act on:

  * BILLING_QUEUE_SPIKE — current queue depth >= threshold.
  * CONVERSION_DROP      — recent conversion materially below baseline. With
                           multi-day data the baseline is the prior 7 days; with
                           a single day we fall back to the earlier part of the
                           day so the detector still works on day one.
  * DEAD_ZONE            — a known zone with no customer visit in 30 min while the
                           store is otherwise active (a display nobody is seeing).
"""
from __future__ import annotations

import json
from datetime import timedelta

from .core.config import settings
from .db import Database
from .models import Anomaly, AnomaliesResponse
from .pos import PosStore
from .queries import billing_visits, customer_visitor_ids, store_window

_DAY = 86400.0


def _zone_names(store_id: str) -> list[str]:
    try:
        layout = json.loads(open(settings.layout_path).read())
    except OSError:
        return []
    if layout.get("store_id") != store_id:
        return []
    names: set[str] = set()
    for zones in layout.get("zones", {}).values():
        for z in zones:
            if z.get("sku_zone") not in ("STAFF_ONLY", "ENTRANCE"):
                names.add(z["name"])
    return sorted(names)


def _conversion_between(db: Database, pos: PosStore, store_id: str, a: float, b: float) -> float:
    visitors = customer_visitor_ids(db, store_id, a, b)
    if not visitors:
        return 0.0
    bvisits = [(v, t) for (v, t) in billing_visits(db, store_id, a, b) if v in visitors]
    converted = pos.correlate(store_id, bvisits, settings.conversion_window_s) & visitors
    return len(converted) / len(visitors)


def compute_anomalies(db: Database, pos: PosStore, store_id: str) -> AnomaliesResponse:
    start, now, _, _ = store_window(db, store_id)
    out: list[Anomaly] = []
    if now == 0:
        return AnomaliesResponse(store_id=store_id, anomalies=[])

    # 1. queue spike
    q = db.query_one(
        """SELECT queue_depth, ts_epoch FROM events
           WHERE store_id=? AND queue_depth IS NOT NULL
           ORDER BY ts_epoch DESC LIMIT 1""",
        (store_id,),
    )
    depth = int(q["queue_depth"]) if q and q["queue_depth"] is not None else 0
    if depth >= settings.queue_spike_depth:
        sev = "CRITICAL" if depth >= settings.queue_spike_depth + 2 else "WARN"
        out.append(Anomaly(
            type="BILLING_QUEUE_SPIKE", severity=sev,
            detail=f"billing queue depth is {depth} (threshold {settings.queue_spike_depth})",
            suggested_action="Open an additional billing counter and route a floor associate to assist.",
            zone_id="CASH_COUNTER",
        ))

    # 2. conversion drop vs baseline
    recent_win = 3600.0
    recent = _conversion_between(db, pos, store_id, now - recent_win, now)
    base_lo = db.query_one("SELECT MIN(ts_epoch) AS mn FROM events WHERE store_id=?", (store_id,))
    earliest = float(base_lo["mn"]) if base_lo and base_lo["mn"] is not None else start
    if now - earliest > 7 * _DAY:
        baseline = _conversion_between(db, pos, store_id, now - 7 * _DAY, now - recent_win)
    else:
        baseline = _conversion_between(db, pos, store_id, earliest, now - recent_win)
    if baseline > 0 and recent < settings.conversion_drop_ratio * baseline:
        out.append(Anomaly(
            type="CONVERSION_DROP", severity="WARN",
            detail=f"recent conversion {recent:.1%} vs baseline {baseline:.1%}",
            suggested_action="Check till availability and staff presence on the floor; verify the feed is live.",
        ))

    # 3. dead zones
    active_recent = db.query_one(
        "SELECT COUNT(*) AS c FROM events WHERE store_id=? AND ts_epoch >= ?",
        (store_id, now - settings.dead_zone_s),
    )
    store_active = bool(active_recent and active_recent["c"])
    if store_active:
        for zone in _zone_names(store_id):
            row = db.query_one(
                """SELECT MAX(ts_epoch) AS mx FROM events
                   WHERE store_id=? AND zone_id=? AND is_staff=0
                     AND event_type IN ('ZONE_ENTER','ZONE_DWELL')""",
                (store_id, zone),
            )
            last = float(row["mx"]) if row and row["mx"] is not None else None
            if last is None or (now - last) >= settings.dead_zone_s:
                mins = int((now - last) / 60) if last else None
                out.append(Anomaly(
                    type="DEAD_ZONE", severity="INFO",
                    detail=(f"no customer visit to {zone} for {mins} min" if mins is not None
                            else f"no customer visit to {zone} in the window"),
                    suggested_action=f"Check {zone}: refresh the display or add signage/promotion to draw footfall.",
                    zone_id=zone,
                ))
    return AnomaliesResponse(store_id=store_id, anomalies=out)

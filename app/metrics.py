"""GET /stores/{id}/metrics — the North Star surface.

Computes, live, for the store's current day:
  * unique_visitors      (distinct non-staff visitor_id)
  * converted_visitors   (billing visit correlated to a POS txn within window)
  * conversion_rate      (converted / unique) — the offline-store North Star
  * avg_dwell_per_zone   (mean ZONE_EXIT/ZONE_DWELL dwell_ms by zone, customers)
  * current_queue_depth  (latest known billing queue depth)
  * abandonment_rate     (queue joins that left without a following purchase)

Zero-traffic stores return a fully-formed zero response (never a crash/null).
"""
from __future__ import annotations

from .core.config import settings
from .db import Database
from .models import MetricsResponse, ZoneDwell
from .pos import PosStore
from .queries import billing_visits, customer_visitor_ids, store_window


def compute_metrics(db: Database, pos: PosStore, store_id: str) -> MetricsResponse:
    start, end, s_iso, e_iso = store_window(db, store_id)
    visitors = customer_visitor_ids(db, store_id, start, end)
    unique = len(visitors)

    # conversion via POS correlation
    bvisits = [(v, t) for (v, t) in billing_visits(db, store_id, start, end) if v in visitors]
    converted = pos.correlate(store_id, bvisits, settings.conversion_window_s)
    converted &= visitors
    conv_rate = round(len(converted) / unique, 4) if unique else 0.0

    # avg dwell per zone (customers only)
    dwell_rows = db.query(
        """SELECT zone_id,
                  AVG(dwell_ms) AS avg_dwell,
                  COUNT(*)      AS visits
           FROM events
           WHERE store_id=? AND ts_epoch BETWEEN ? AND ?
             AND event_type IN ('ZONE_EXIT','ZONE_DWELL')
             AND is_staff=0 AND zone_id IS NOT NULL
           GROUP BY zone_id ORDER BY avg_dwell DESC""",
        (store_id, start, end),
    )
    zones = [
        ZoneDwell(zone_id=r["zone_id"], avg_dwell_ms=round(r["avg_dwell"] or 0, 1), visits=r["visits"])
        for r in dwell_rows
    ]

    # current queue depth = most recent queue_depth reading in the window
    q = db.query_one(
        """SELECT queue_depth FROM events
           WHERE store_id=? AND queue_depth IS NOT NULL AND ts_epoch BETWEEN ? AND ?
           ORDER BY ts_epoch DESC LIMIT 1""",
        (store_id, start, end),
    )
    queue_depth = int(q["queue_depth"]) if q and q["queue_depth"] is not None else 0

    # abandonment: queue joiners with no correlated purchase
    joiners = {
        r["visitor_id"]
        for r in db.query(
            """SELECT DISTINCT visitor_id FROM events
               WHERE store_id=? AND event_type='BILLING_QUEUE_JOIN'
                 AND is_staff=0 AND ts_epoch BETWEEN ? AND ?""",
            (store_id, start, end),
        )
    }
    abandoned = joiners - converted
    abandonment_rate = round(len(abandoned) / len(joiners), 4) if joiners else 0.0

    low_conf = unique < settings.low_confidence_min_sessions
    return MetricsResponse(
        store_id=store_id,
        window_start=s_iso, window_end=e_iso,
        unique_visitors=unique,
        converted_visitors=len(converted),
        conversion_rate=conv_rate,
        avg_dwell_per_zone=zones,
        current_queue_depth=queue_depth,
        abandonment_rate=abandonment_rate,
        data_confidence=not low_conf,
        note=None if not low_conf else
        f"low sample: {unique} sessions (<{settings.low_confidence_min_sessions}); metrics are indicative",
    )

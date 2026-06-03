"""Shared read helpers for the analytics endpoints.

Two ideas keep the analytics consistent across endpoints:

* Window = the store's current operating day. "Today" is the UTC calendar day of
  the most recent event for that store, computed live on every request (never
  cached from yesterday). A store with no events yields an empty window and the
  endpoints return zeroes, not errors.
* Session = one visit = one visitor_id within the window, excluding staff.
  Because re-entries reuse the visitor_id, sessions never double-count a shopper.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .db import Database


def store_window(db: Database, store_id: str) -> tuple[float, float, str | None, str | None]:
    """(start_epoch, end_epoch, start_iso, end_iso) for the store's latest day."""
    row = db.query_one(
        "SELECT MAX(ts_epoch) AS mx FROM events WHERE store_id = ?", (store_id,)
    )
    if not row or row["mx"] is None:
        return (0.0, 0.0, None, None)
    end = float(row["mx"])
    day_start = datetime.fromtimestamp(end, tz=timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()
    s = datetime.fromtimestamp(day_start, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    e = datetime.fromtimestamp(end, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (day_start, end, s, e)


def customer_visitor_ids(db: Database, store_id: str, start: float, end: float) -> set[str]:
    """Distinct non-staff visitor_ids active in the window.

    A visitor is staff if ANY of their events is flagged is_staff (sticky), so a
    single staff frame excludes them from every customer metric.
    """
    staff = {
        r["visitor_id"]
        for r in db.query(
            "SELECT DISTINCT visitor_id FROM events WHERE store_id=? AND is_staff=1", (store_id,)
        )
    }
    rows = db.query(
        "SELECT DISTINCT visitor_id FROM events WHERE store_id=? AND ts_epoch BETWEEN ? AND ?",
        (store_id, start, end),
    )
    return {r["visitor_id"] for r in rows} - staff


def billing_visits(db: Database, store_id: str, start: float, end: float,
                   exclude_staff: bool = True) -> list[tuple[str, float]]:
    """(visitor_id, epoch) for every time a customer was in the billing zone."""
    staff_filter = "AND is_staff=0" if exclude_staff else ""
    rows = db.query(
        f"""SELECT visitor_id, ts_epoch FROM events
            WHERE store_id=? AND ts_epoch BETWEEN ? AND ?
              AND event_type IN ('BILLING_QUEUE_JOIN','ZONE_ENTER','ZONE_DWELL')
              AND (sku_zone='BILLING' OR zone_id='CASH_COUNTER') {staff_filter}
            ORDER BY ts_epoch""",
        (store_id, start, end),
    )
    return [(r["visitor_id"], float(r["ts_epoch"])) for r in rows]

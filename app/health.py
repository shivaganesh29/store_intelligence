"""GET /health — what an on-call engineer checks first.

Reports DB reachability and, per store, the last event timestamp and feed lag.
A store lagging more than stale_feed_lag_s is flagged stale_feed=true. Overall
status is 'down' if the DB is unreachable, 'degraded' if any feed is stale,
else 'ok'. "Now" is wall-clock, so lag reflects real feed freshness.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

from .core.config import settings
from .db import Database
from .models import HealthResponse, StoreHealth


def compute_health(db: Database) -> HealthResponse:
    if not db.ping():
        return HealthResponse(status="down", db="unavailable", stores=[])

    rows = db.query(
        "SELECT store_id, MAX(ts_epoch) AS last_epoch FROM events GROUP BY store_id"
    )
    now = time.time()
    stores: list[StoreHealth] = []
    any_stale = False
    for r in rows:
        last_epoch = float(r["last_epoch"]) if r["last_epoch"] is not None else None
        lag = round(now - last_epoch, 1) if last_epoch is not None else None
        stale = lag is not None and lag > settings.stale_feed_lag_s
        any_stale = any_stale or stale
        last_iso = (
            datetime.fromtimestamp(last_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if last_epoch is not None else None
        )
        stores.append(StoreHealth(
            store_id=r["store_id"], last_event_ts=last_iso, lag_seconds=lag, stale_feed=stale,
        ))
    return HealthResponse(status="degraded" if any_stale else "ok", db="ok", stores=stores)

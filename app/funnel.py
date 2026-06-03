"""GET /stores/{id}/funnel — Entry -> Zone Visit -> Billing Queue -> Purchase.

The unit is the session (one visitor_id), never raw events, so re-entries don't
inflate any stage. Each stage counts sessions that reached at least that stage;
drop_off_pct is the relative loss from the previous stage.
"""
from __future__ import annotations

from .core.config import settings
from .db import Database
from .models import FunnelResponse, FunnelStage
from .pos import PosStore
from .queries import billing_visits, customer_visitor_ids, store_window


def compute_funnel(db: Database, pos: PosStore, store_id: str) -> FunnelResponse:
    start, end, _, _ = store_window(db, store_id)
    visitors = customer_visitor_ids(db, store_id, start, end)
    total = len(visitors)

    def visitors_with(types: tuple[str, ...], zone_billing: bool = False) -> set[str]:
        placeholders = ",".join("?" for _ in types)
        extra = " AND (sku_zone='BILLING' OR zone_id='CASH_COUNTER')" if zone_billing else ""
        rows = db.query(
            f"""SELECT DISTINCT visitor_id FROM events
                WHERE store_id=? AND is_staff=0 AND ts_epoch BETWEEN ? AND ?
                  AND event_type IN ({placeholders}){extra}""",
            (store_id, start, end, *types),
        )
        return {r["visitor_id"] for r in rows} & visitors

    entered = total  # every counted session is a visitor present in the store
    zone_visited = len(visitors_with(("ZONE_ENTER", "ZONE_DWELL")))
    reached_billing = len(visitors_with(("BILLING_QUEUE_JOIN", "ZONE_ENTER", "ZONE_DWELL"), zone_billing=True))

    bvisits = [(v, t) for (v, t) in billing_visits(db, store_id, start, end) if v in visitors]
    purchased = len(pos.correlate(store_id, bvisits, settings.conversion_window_s) & visitors)

    raw = [("Entry", entered), ("Zone Visit", zone_visited),
           ("Billing Queue", reached_billing), ("Purchase", purchased)]
    stages: list[FunnelStage] = []
    prev = None
    for name, cnt in raw:
        drop = 0.0 if prev in (None, 0) else round((prev - cnt) / prev * 100, 2)
        stages.append(FunnelStage(stage=name, sessions=cnt, drop_off_pct=max(0.0, drop)))
        prev = cnt
    return FunnelResponse(store_id=store_id, total_sessions=total, stages=stages)

"""GET /stores/{id}/heatmap — zone visit frequency + avg dwell, normalised 0..100.

Returns one cell per zone, ready for grid rendering. Intensity blends visit
frequency and dwell (both min-max normalised across the store's zones), so a
zone that is busy AND sticky scores highest. data_confidence=false when the
window has fewer than the configured number of sessions.
"""
from __future__ import annotations

from .core.config import settings
from .db import Database
from .models import HeatmapCell, HeatmapResponse
from .queries import customer_visitor_ids, store_window


def compute_heatmap(db: Database, store_id: str) -> HeatmapResponse:
    start, end, _, _ = store_window(db, store_id)
    sessions = len(customer_visitor_ids(db, store_id, start, end))

    # visits = distinct customers who entered the zone; dwell = mean of the
    # events that actually carry a dwell (ZONE_EXIT/ZONE_DWELL), so ZONE_ENTER's
    # zero does not dilute the average.
    rows = db.query(
        """SELECT z.zone_id AS zone_id,
                  z.visits  AS visits,
                  COALESCE(d.avg_dwell, 0) AS avg_dwell
           FROM (SELECT zone_id, COUNT(DISTINCT visitor_id) AS visits
                 FROM events
                 WHERE store_id=? AND ts_epoch BETWEEN ? AND ?
                   AND is_staff=0 AND zone_id IS NOT NULL AND event_type='ZONE_ENTER'
                 GROUP BY zone_id) z
           LEFT JOIN (SELECT zone_id, AVG(dwell_ms) AS avg_dwell
                 FROM events
                 WHERE store_id=? AND ts_epoch BETWEEN ? AND ?
                   AND is_staff=0 AND zone_id IS NOT NULL
                   AND event_type IN ('ZONE_EXIT','ZONE_DWELL')
                 GROUP BY zone_id) d ON z.zone_id = d.zone_id""",
        (store_id, start, end, store_id, start, end),
    )
    if not rows:
        return HeatmapResponse(store_id=store_id, cells=[], data_confidence=False, sessions_in_window=sessions)

    visits = [r["visits"] for r in rows]
    dwells = [r["avg_dwell"] or 0 for r in rows]
    vmax, dmax = max(visits) or 1, max(dwells) or 1

    cells = []
    for r in rows:
        v_norm = (r["visits"] / vmax)
        d_norm = ((r["avg_dwell"] or 0) / dmax)
        intensity = round(100 * (0.6 * v_norm + 0.4 * d_norm), 1)
        cells.append(HeatmapCell(
            zone_id=r["zone_id"], visits=r["visits"],
            avg_dwell_ms=round(r["avg_dwell"] or 0, 1), intensity=intensity,
        ))
    cells.sort(key=lambda c: c.intensity, reverse=True)
    return HeatmapResponse(
        store_id=store_id, cells=cells,
        data_confidence=sessions >= settings.low_confidence_min_sessions,
        sessions_in_window=sessions,
    )

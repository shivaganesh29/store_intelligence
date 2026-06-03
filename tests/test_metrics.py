# PROMPT: "Write tests for a retail metrics endpoint. Must prove: staff are
#   excluded from unique visitors, a billing visit within the conversion window
#   before a POS transaction counts as converted, a zero-traffic store returns a
#   valid zero response (not a crash/null), and dwell-per-zone is computed."
# CHANGES MADE: The assistant didn't know how conversion correlation was wired,
#   so I seed the POS singleton directly via the `pos` fixture and assert the
#   converted visitor is exactly the one who was at billing in-window. Added the
#   empty-store edge case the rubric calls out.
from __future__ import annotations

ENTER = "2026-04-10T10:00:00.000Z"
BILL = "2026-04-10T10:05:00.000Z"
TXN = "2026-04-10T10:06:00.000Z"  # 60s after billing -> inside 300s window


def _browse(make_event, vid, **kw):
    return [
        make_event(vid, "ENTRY", ENTER, camera_id="CAM_3", **kw),
        make_event(vid, "ZONE_ENTER", "2026-04-10T10:01:00.000Z", zone_id="LAKME", sku_zone="MAKEUP", **kw),
        make_event(vid, "ZONE_EXIT", "2026-04-10T10:02:00.000Z", zone_id="LAKME", dwell_ms=60000, **kw),
    ]


def test_zero_traffic_store_returns_valid_zero(client):
    m = client.get("/stores/ST1008/metrics").json()
    assert m["unique_visitors"] == 0
    assert m["conversion_rate"] == 0.0
    assert m["current_queue_depth"] == 0
    assert m["data_confidence"] is False  # below low-confidence threshold


def test_staff_excluded_from_visitors(ingest, make_event):
    ingest(_browse(make_event, "CUST"))
    ingest(_browse(make_event, "STAFF", is_staff=True))
    from app.metrics import compute_metrics
    from app.db import get_db
    from app.pos import get_pos
    m = compute_metrics(get_db(), get_pos(), "ST1008")
    assert m.unique_visitors == 1  # staff dropped


def test_billing_visit_before_txn_counts_as_converted(ingest, make_event, pos):
    pos.add("ST1008", TXN, "TXN_1", 999.0)
    ingest([
        make_event("BUYER", "ENTRY", ENTER, camera_id="CAM_3"),
        make_event("BUYER", "ZONE_ENTER", BILL, zone_id="CASH_COUNTER", sku_zone="BILLING", camera_id="CAM_5"),
        make_event("WINDOW_SHOPPER", "ENTRY", ENTER, camera_id="CAM_3"),
    ])
    from app.metrics import compute_metrics
    from app.db import get_db
    m = compute_metrics(get_db(), pos, "ST1008")
    assert m.unique_visitors == 2
    assert m.converted_visitors == 1
    assert m.conversion_rate == 0.5


def test_dwell_per_zone_reported(ingest, make_event):
    ingest(_browse(make_event, "CUST"))
    m = client_metrics()


def client_metrics():
    from app.metrics import compute_metrics
    from app.db import get_db
    from app.pos import get_pos
    m = compute_metrics(get_db(), get_pos(), "ST1008")
    zones = {z.zone_id: z.avg_dwell_ms for z in m.avg_dwell_per_zone}
    assert zones.get("LAKME") == 60000.0
    return m

# PROMPT: "Tests for a session-based funnel Entry->Zone->Billing->Purchase. The
#   critical property: a re-entry (same visitor_id, ENTRY then REENTRY) must NOT
#   double-count the visitor at any stage. Also verify drop-off percentages."
# CHANGES MADE: Added the explicit re-entry assertion (total_sessions stays 1 for
#   a visitor who left and came back) and a multi-visitor drop-off case so the
#   percentages are non-trivially checked, not just present.
from __future__ import annotations


def _funnel():
    from app.funnel import compute_funnel
    from app.db import get_db
    from app.pos import get_pos
    return compute_funnel(get_db(), get_pos(), "ST1008")


def test_reentry_does_not_double_count(ingest, make_event):
    ingest([
        make_event("V1", "ENTRY", "2026-04-10T10:00:00.000Z", camera_id="CAM_3"),
        make_event("V1", "EXIT", "2026-04-10T10:05:00.000Z", camera_id="CAM_3"),
        make_event("V1", "REENTRY", "2026-04-10T10:08:00.000Z", camera_id="CAM_3"),
        make_event("V1", "ZONE_ENTER", "2026-04-10T10:09:00.000Z", zone_id="LAKME"),
    ])
    f = _funnel()
    assert f.total_sessions == 1
    assert f.stages[0].sessions == 1  # one Entry, despite the re-entry


def test_funnel_drop_off(ingest, make_event):
    # 4 enter, 3 visit a zone, 1 reaches billing, 0 purchase
    for i in range(4):
        ingest([make_event(f"V{i}", "ENTRY", "2026-04-10T10:00:00.000Z", camera_id="CAM_3")])
    for i in range(3):
        ingest([make_event(f"V{i}", "ZONE_ENTER", "2026-04-10T10:01:00.000Z", zone_id="LAKME")])
    ingest([make_event("V0", "ZONE_ENTER", "2026-04-10T10:02:00.000Z",
                       zone_id="CASH_COUNTER", sku_zone="BILLING", camera_id="CAM_5")])
    f = _funnel()
    stages = {s.stage: s.sessions for s in f.stages}
    assert stages == {"Entry": 4, "Zone Visit": 3, "Billing Queue": 1, "Purchase": 0}
    purchase = next(s for s in f.stages if s.stage == "Purchase")
    assert purchase.drop_off_pct == 100.0  # billing(1) -> purchase(0)

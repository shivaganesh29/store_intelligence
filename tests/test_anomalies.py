# PROMPT: "Tests for an anomalies endpoint with three detectors: billing queue
#   spike (current depth >= threshold), dead zone (no visit in 30 min), and
#   conversion drop vs baseline. Assert severity + that suggested_action is
#   present and non-empty."
# CHANGES MADE: The assistant used absolute timestamps that didn't account for
#   the detector's "now = latest event". I anchored events relative to a fixed
#   recent instant and added the assertion that every anomaly carries a
#   non-empty suggested_action (an explicit endpoint requirement).
from __future__ import annotations

import time
from datetime import datetime, timezone


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _anoms():
    from app.anomalies import compute_anomalies
    from app.db import get_db
    from app.pos import get_pos
    return compute_anomalies(get_db(), get_pos(), "ST1008").anomalies


def test_queue_spike_detected(ingest, make_event):
    now = time.time()
    ingest([make_event(f"S{k}", "BILLING_QUEUE_JOIN", _iso(now - 5 + k),
                       zone_id="CASH_COUNTER", sku_zone="BILLING", queue_depth=6, camera_id="CAM_5")
            for k in range(3)])
    spikes = [a for a in _anoms() if a.type == "BILLING_QUEUE_SPIKE"]
    assert spikes and spikes[0].severity in ("WARN", "CRITICAL")
    assert spikes[0].suggested_action


def test_dead_zone_detected(ingest, make_event):
    now = time.time()
    # active store (recent activity) but LAKME last visited > 30 min ago
    ingest([
        make_event("V1", "ZONE_ENTER", _iso(now - 4000), zone_id="LAKME"),
        make_event("V2", "ZONE_ENTER", _iso(now - 10), zone_id="MAYBELLINE"),
    ])
    dead = {a.zone_id for a in _anoms() if a.type == "DEAD_ZONE"}
    assert "LAKME" in dead and "MAYBELLINE" not in dead


def test_all_anomalies_have_suggested_action(ingest, make_event):
    now = time.time()
    ingest([make_event("V1", "ZONE_ENTER", _iso(now - 10), zone_id="LAKME")])
    assert all(a.suggested_action for a in _anoms())

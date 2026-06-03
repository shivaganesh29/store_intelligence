# PROMPT: "Write tests for the detection pipeline's pure logic (no CV deps):
#   point-in-polygon, entry-line crossing direction, appearance Re-ID distance,
#   staff scoring, and the session state machine. The state-machine tests must
#   prove the hard edge cases from the brief: a group of 3 entering together
#   emits 3 ENTRY events (not 1), a re-entry emits REENTRY (not a second ENTRY),
#   and someone seen on the back-office camera is flagged is_staff."
# CHANGES MADE: The assistant's first state-machine harness assumed a frame loop;
#   I rewrote it to feed discrete Observations (the real interface) and built a
#   minimal in-memory StoreLayout so no JSON/file IO is needed. Added the
#   cross-camera dedup case (same appearance on entry then floor = one visitor).
from __future__ import annotations

import numpy as np
import pytest

from pipeline.config import StoreLayout, Thresholds
from pipeline.geometry import crossing_direction, point_in_polygon
from pipeline.reid import ReIDGallery, bhattacharyya
from pipeline.session import Observation, SessionManager
from pipeline.staff import StaffEvidence
from pipeline.zones import ZoneMap


# ---------- geometry ----------
def test_point_in_polygon():
    sq = [(0, 0), (1, 0), (1, 1), (0, 1)]
    assert point_in_polygon((0.5, 0.5), sq)
    assert not point_in_polygon((1.5, 0.5), sq)


def test_entry_line_crossing_direction():
    line = [(0.0, 0.5), (1.0, 0.5)]  # horizontal; inside is below (larger y)
    assert crossing_direction(line, (0.5, 0.4), (0.5, 0.6), inside_is_below=True) == "in"
    assert crossing_direction(line, (0.5, 0.6), (0.5, 0.4), inside_is_below=True) == "out"
    assert crossing_direction(line, (0.5, 0.6), (0.5, 0.7), inside_is_below=True) is None


# ---------- zones ----------
def test_zone_lookup():
    zm = ZoneMap({"CAM_2": [{"name": "LAKME", "sku_zone": "MAKEUP",
                             "polygon": [(0.3, 0.1), (0.6, 0.1), (0.6, 0.5), (0.3, 0.5)]}]})
    assert zm.zone_at("CAM_2", (0.45, 0.3)) == ("LAKME", "MAKEUP")
    assert zm.zone_at("CAM_2", (0.05, 0.05)) == (None, None)


# ---------- re-id ----------
def test_reid_distance_and_gallery():
    a = np.zeros(8, dtype=np.float32); a[0] = 1.0
    b = np.zeros(8, dtype=np.float32); b[0] = 1.0
    c = np.zeros(8, dtype=np.float32); c[7] = 1.0
    assert bhattacharyya(a, b) == pytest.approx(0.0)
    assert bhattacharyya(a, c) == pytest.approx(1.0)
    g = ReIDGallery(match_dist=0.35, reentry_window_s=300)
    g.upsert("V1", a, ts=0.0)
    assert g.match_active(b) == "V1"      # same appearance matches
    assert g.match_active(c) is None      # different appearance doesn't
    g.mark_exit("V1", ts=10.0)
    assert g.match_reentry(b, ts=60.0) == "V1"     # within window
    assert g.match_reentry(b, ts=10_000.0) is None  # window expired


# ---------- staff ----------
def test_back_office_presence_forces_staff():
    e = StaffEvidence()
    e.observe(uniform=0.0, back_office=True, zone=None, ts=0.0)
    assert e.is_staff(zone_breadth=4, min_presence_s=240)


def test_dark_uniform_drives_staff_score():
    e = StaffEvidence()
    for t in range(5):
        e.observe(uniform=0.9, back_office=False, zone=f"Z{t}", ts=float(t))
    assert e.is_staff(zone_breadth=4, min_presence_s=240)


# ---------- session state machine ----------
def _layout() -> StoreLayout:
    raw = {
        "store_id": "ST1008", "store_name": "T", "timezone": "UTC",
        "cameras": {
            "CAM_3": {"role": "entry", "clip": "c3", "fps": 30, "clip_start_utc": "2026-04-10T00:00:00Z"},
            "CAM_2": {"role": "main_floor", "clip": "c2", "fps": 30, "clip_start_utc": "2026-04-10T00:00:00Z"},
            "CAM_5": {"role": "billing", "clip": "c5", "fps": 30, "clip_start_utc": "2026-04-10T00:00:00Z"},
            "CAM_4": {"role": "back_office", "clip": "c4", "fps": 30, "clip_start_utc": "2026-04-10T00:00:00Z"},
        },
        "entry_line": {"CAM_3": {"line": [[0.0, 0.5], [1.0, 0.5]], "inside_is_below": True}},
        "zones": {
            "CAM_2": [{"name": "LAKME", "sku_zone": "MAKEUP",
                       "polygon": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]}],
            "CAM_5": [{"name": "CASH_COUNTER", "sku_zone": "BILLING",
                       "polygon": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]}],
            "CAM_4": [{"name": "BACK_OFFICE", "sku_zone": "STAFF_ONLY",
                       "polygon": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]}],
        },
        "billing_zone": {"camera": "CAM_5", "zone_name": "CASH_COUNTER"},
        "staff": {},
    }
    return StoreLayout.load_from_dict(raw)


def _desc(i: int) -> np.ndarray:
    v = np.zeros(16, dtype=np.float32); v[i % 16] = 1.0
    return v


def _enter(mgr, track, desc, t0, cam="CAM_3"):
    """Two observations that cross the entry line inbound."""
    mgr.process(Observation(t0, _iso(t0), cam, "entry", track, (0.5, 0.4), 0.9, desc, 0.0))
    mgr.process(Observation(t0 + 1, _iso(t0 + 1), cam, "entry", track, (0.5, 0.6), 0.9, desc, 0.0))


def _exit(mgr, track, desc, t0, cam="CAM_3"):
    mgr.process(Observation(t0, _iso(t0), cam, "entry", track, (0.5, 0.6), 0.9, desc, 0.0))
    mgr.process(Observation(t0 + 1, _iso(t0 + 1), cam, "entry", track, (0.5, 0.4), 0.9, desc, 0.0))


def _iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _run():
    events = []
    return SessionManager(_layout(), Thresholds(), events.append), events


def test_group_of_three_emits_three_entries():
    mgr, events = _run()
    for i in range(3):
        _enter(mgr, track=10 + i, desc=_desc(i), t0=100 + i * 5)
    entries = [e for e in events if e.event_type == "ENTRY"]
    assert len(entries) == 3
    assert len({e.visitor_id for e in entries}) == 3


def test_reentry_emits_reentry_not_second_entry():
    mgr, events = _run()
    d = _desc(1)
    _enter(mgr, track=10, desc=d, t0=100)
    _exit(mgr, track=10, desc=d, t0=200)
    _enter(mgr, track=20, desc=d, t0=260)  # same appearance, new track, within window
    kinds = [e.event_type for e in events if e.event_type in ("ENTRY", "EXIT", "REENTRY")]
    assert kinds == ["ENTRY", "EXIT", "REENTRY"]


def test_staff_flag_on_back_office_observation():
    mgr, events = _run()
    d = _desc(3)
    _enter(mgr, track=10, desc=d, t0=100)
    # same person later appears on the back-office camera -> staff
    mgr.process(Observation(150, _iso(150), "CAM_4", "back_office", 10, (0.5, 0.5), 0.9, d, 0.0))
    mgr.process(Observation(160, _iso(160), "CAM_2", "main_floor", 30, (0.5, 0.5), 0.9, d, 0.0))
    floor_events = [e for e in events if e.camera_id == "CAM_2"]
    assert floor_events and all(e.is_staff for e in floor_events)


def test_cross_camera_dedup_single_visitor():
    mgr, events = _run()
    d = _desc(5)
    _enter(mgr, track=10, desc=d, t0=100)
    # same appearance shows up on the floor camera as a different track id
    mgr.process(Observation(105, _iso(105), "CAM_2", "main_floor", 77, (0.5, 0.5), 0.9, d, 0.0))
    assert len({e.visitor_id for e in events}) == 1


def test_billing_queue_join_emitted_when_queue_present():
    mgr, events = _run()
    _enter(mgr, track=1, desc=_desc(1), t0=100)
    _enter(mgr, track=2, desc=_desc(2), t0=105)
    # both walk into billing -> second join sees queue_depth 2
    mgr.process(Observation(110, _iso(110), "CAM_5", "billing", 1, (0.5, 0.5), 0.9, _desc(1), 0.0))
    mgr.process(Observation(112, _iso(112), "CAM_5", "billing", 2, (0.5, 0.5), 0.9, _desc(2), 0.0))
    joins = [e for e in events if e.event_type == "BILLING_QUEUE_JOIN"]
    assert joins and joins[-1].metadata["queue_depth"] == 2

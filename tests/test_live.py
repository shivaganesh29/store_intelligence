# PROMPT: "Unit-test the camera-free parts of a live RTSP ingest engine: a
#   watermark reorder buffer that releases observations in timestamp order once
#   they're older than now-delay, exponential reconnect backoff, source
#   classification (rtsp/http/webcam = stream, file = not), and wall-clock ISO
#   stamping. No real camera or network."
# CHANGES MADE: I fed the buffer deliberately out of order and asserted the
#   released slice is sorted AND withholds anything newer than the watermark;
#   added the webcam-index ('0') and file-path cases the assistant missed.
from __future__ import annotations

import numpy as np

from pipeline.emit import iso_from_epoch
from pipeline.live import ReorderBuffer, is_stream_source, next_backoff
from pipeline.session import Observation


def _obs(ts: float) -> Observation:
    return Observation(ts=ts, iso_ts=iso_from_epoch(ts), cam_id="CAM_2", role="main_floor",
                       track_id=1, foot_pt=(0.5, 0.5), confidence=0.9,
                       descriptor=np.zeros(4, dtype=np.float32), uniform_score=0.0)


def test_reorder_buffer_releases_in_time_order_under_watermark():
    buf = ReorderBuffer()
    for ts in [105.0, 101.0, 103.0, 102.0]:   # pushed out of order
        buf.push(_obs(ts))
    ready = buf.pop_ready(watermark=103.0)     # release everything <= 103
    assert [o.ts for o in ready] == [101.0, 102.0, 103.0]   # sorted
    assert len(buf) == 1                       # 105.0 withheld (newer than watermark)
    assert [o.ts for o in buf.pop_ready(watermark=200.0)] == [105.0]


def test_reorder_buffer_withholds_future_observations():
    buf = ReorderBuffer()
    buf.push(_obs(50.0))
    assert buf.pop_ready(watermark=49.0) == []  # nothing old enough yet
    assert len(buf) == 1


def test_backoff_is_exponential_and_capped():
    seq, cur = [], 1.0
    for _ in range(6):
        cur = next_backoff(cur, cap=30.0)
        seq.append(cur)
    assert seq == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]   # doubles, then caps at 30


def test_source_classification():
    assert is_stream_source("rtsp://cam/stream")
    assert is_stream_source("http://cam/stream")
    assert is_stream_source("0")                       # webcam index
    assert not is_stream_source("/clips/CAM 2.mp4")    # file
    assert not is_stream_source("data/CAM 3.mp4")


def test_wall_clock_stamp_is_utc_iso():
    iso = iso_from_epoch(1776000000.0)   # fixed epoch
    assert iso.endswith("Z") and "T" in iso and len(iso) == len("2026-04-10T00:00:00.000Z")


# ---- source resolution + engine wiring (no camera/threads) ----
def _layout():
    from pipeline.config import StoreLayout
    raw = {
        "store_id": "ST1008", "store_name": "T", "timezone": "UTC",
        "cameras": {
            "CAM_3": {"role": "entry", "clip": "CAM 3.mp4", "fps": 30, "clip_start_utc": "2026-04-10T00:00:00Z"},
            "CAM_2": {"role": "main_floor", "clip": "CAM 2.mp4", "fps": 30, "clip_start_utc": "2026-04-10T00:00:00Z",
                       "rtsp_url": "rtsp://cam2/stream"},
        },
        "entry_line": {}, "zones": {}, "billing_zone": {}, "staff": {},
    }
    return StoreLayout.load_from_dict(raw)


def test_resolve_sources_simulate_maps_clips():
    from pathlib import Path
    from pipeline.live import resolve_sources
    src = resolve_sources(_layout(), only=None, simulate=True, clips_dir=Path("/clips"))
    assert src["CAM_2"] == ("/clips/CAM 2.mp4", False)   # file, not a stream
    assert src["CAM_3"][1] is False


def test_resolve_sources_live_uses_url_and_env(monkeypatch):
    from pipeline.live import resolve_sources
    # CAM_2 has a layout rtsp_url; CAM_3 gets one from env; both become streams
    monkeypatch.setenv("SI_RTSP_CAM_3", "rtsp://cam3/stream")
    src = resolve_sources(_layout(), only=None, simulate=False, clips_dir=None)
    assert src["CAM_2"] == ("rtsp://cam2/stream", True)
    assert src["CAM_3"] == ("rtsp://cam3/stream", True)


def test_resolve_sources_skips_cameras_without_a_url(monkeypatch):
    from pipeline.live import resolve_sources
    monkeypatch.delenv("SI_RTSP_CAM_3", raising=False)
    src = resolve_sources(_layout(), only=None, simulate=False, clips_dir=None)
    assert "CAM_2" in src and "CAM_3" not in src   # CAM_3 has no url → skipped


def test_engine_emit_forwards_to_sinks_and_counts():
    from pipeline.config import Thresholds
    from pipeline.emit import Event
    from pipeline.live import LiveEngine

    class _Sink:
        def __init__(self): self.events = []
        def emit(self, ev): self.events.append(ev)

    sink = _Sink()
    eng = LiveEngine(_layout(), Thresholds(), [sink])
    ev = Event(store_id="ST1008", camera_id="CAM_2", visitor_id="V1",
               event_type="ZONE_ENTER", timestamp="2026-06-03T05:00:00.000Z", zone_id="LAKME")
    eng._emit(ev)
    assert eng.n_events == 1 and sink.events == [ev]

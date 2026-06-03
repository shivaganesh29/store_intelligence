"""Production LIVE mode — direct RTSP (or any stream) ingest from store cameras.

Difference from the batch `detect.py`: this never ends and never buffers the whole
run. N camera reader threads each decode + detect + track their own stream and push
time-stamped Observations (WALL-CLOCK time, not clip-relative) into one shared
**reorder buffer**. A single consumer drains the buffer in global time order and
feeds the **one shared SessionManager** — so cross-camera dedup and re-entry work
live, exactly as in batch mode.

Production concerns handled here:
  * Wall-clock timestamps         — events are stamped with time.time() at grab.
  * Cross-camera ordering         — a watermark reorder buffer absorbs the small
                                    skew between independent camera threads.
  * RTSP robustness               — auto-reconnect with exponential backoff; cv2
                                    buffer size 1 + grab-to-latest to stay near-live.
  * Independent tracker state     — each camera gets its OWN YOLO instance so
                                    ByteTrack states don't collide across threads.
  * Backpressure                  — events are batched to the API; an API blip logs
                                    and drops the buffer rather than stalling detection.

The pure, camera-free pieces (ReorderBuffer, backoff, source classification,
wall-clock stamping) are unit-tested in tests/test_live.py.

Usage (real cameras — URLs from the layout or env SI_RTSP_<CAM>):
    python -m pipeline.live --api http://localhost:8000 --cameras CAM_3 CAM_2 CAM_5

Usage (simulate live from the recorded clips, for a demo without an RTSP server):
    python -m pipeline.live --api http://localhost:8000 --simulate \
        --clips-dir "/path/to/CCTV Footage" --max-seconds 30
"""
from __future__ import annotations

import argparse
import heapq
import itertools
import signal
import threading
import time
from pathlib import Path

from .config import StoreLayout, Thresholds
from .emit import Event, HttpSink, JsonlSink, iso_from_epoch
from .session import Observation, SessionManager

_STREAM_SCHEMES = ("rtsp://", "rtmp://", "http://", "https://", "udp://", "tcp://")


# ---------------------------------------------------------------- pure helpers
def is_stream_source(src: str) -> bool:
    """True for live streams (rtsp/http/…/webcam index); False for files."""
    s = str(src).strip().lower()
    return s.startswith(_STREAM_SCHEMES) or s.isdigit()


def next_backoff(cur: float, cap: float) -> float:
    """Exponential backoff for reconnects, capped."""
    return min(cap, max(1.0, cur * 2.0))


class ReorderBuffer:
    """Min-heap of observations keyed by timestamp, drained on a watermark.

    Independent camera threads emit slightly out of order; we hold observations
    until they are older than `now - delay`, then release them in time order so
    the SessionManager always sees a monotonic stream.
    """

    def __init__(self):
        self._heap: list[tuple[float, int, Observation]] = []
        self._seq = itertools.count()
        self._lock = threading.Lock()

    def push(self, obs: Observation) -> None:
        with self._lock:
            heapq.heappush(self._heap, (obs.ts, next(self._seq), obs))

    def pop_ready(self, watermark: float) -> list[Observation]:
        out: list[Observation] = []
        with self._lock:
            while self._heap and self._heap[0][0] <= watermark:
                out.append(heapq.heappop(self._heap)[2])
        return out

    def __len__(self) -> int:
        with self._lock:
            return len(self._heap)


# ---------------------------------------------------------------- camera worker
class CameraWorker(threading.Thread):
    def __init__(self, cam_id, role, source, is_stream, thr, buffer, stop_event,
                 fps=30.0, pace=False, loop=False, max_seconds=None):
        super().__init__(daemon=True, name=f"cam-{cam_id}")
        self.cam_id, self.role, self.source = cam_id, role, source
        self.is_stream, self.thr = is_stream, thr
        self.buffer, self.stop_event = buffer, stop_event
        self.fps, self.pace, self.loop, self.max_seconds = fps, pace, loop, max_seconds
        self.done = threading.Event()
        self.frames_emitted = 0

    def _open(self):  # pragma: no cover  (cv2 capture; needs a real device/stream)
        import cv2
        src = int(self.source) if str(self.source).isdigit() else self.source
        cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG) if self.is_stream else cv2.VideoCapture(src)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, self.thr.stream_buffer_size)
        except Exception:
            pass
        return cap

    def run(self):  # pragma: no cover  (reader thread; needs a real stream/clip + model)
        from ultralytics import YOLO
        backoff = 1.0
        try:
            while not self.stop_event.is_set():
                cap = self._open()
                if not cap.isOpened():
                    print(f"[live] {self.cam_id}: cannot open {self.source}; retry in {backoff:.0f}s")
                    self.stop_event.wait(backoff)
                    backoff = next_backoff(backoff, self.thr.rtsp_reconnect_max_s)
                    continue
                backoff = 1.0
                model = YOLO(self.thr.yolo_model)  # own tracker state per camera
                print(f"[live] {self.cam_id} ({self.role}) connected: {self.source}")
                self._consume(cap, model)
                cap.release()
                if not self.is_stream and not self.loop:
                    break  # file ended and not looping
                if self.is_stream:
                    print(f"[live] {self.cam_id}: stream dropped; reconnecting")
        finally:
            self.done.set()

    def _consume(self, cap, model):  # pragma: no cover  (frame loop; needs a real source)
        from .frames import detect_observations
        fidx = 0
        t_first = time.time()
        while not self.stop_event.is_set():
            ok, frame = cap.read()
            if not ok:
                return  # EOF or disconnect → caller decides reconnect/stop
            fidx += 1
            if fidx % self.thr.live_frame_stride:
                continue
            if self.max_seconds is not None and (time.time() - t_first) > self.max_seconds:
                return
            ts = time.time()  # WALL CLOCK — the live timestamp
            for o in detect_observations(model, frame, self.cam_id, self.role, ts,
                                         iso_from_epoch(ts), self.thr):
                self.buffer.push(o)
                self.frames_emitted += 1
            if self.pace and not self.is_stream:
                # simulate live cadence from a file so wall-clock spreads realistically
                target = t_first + fidx / (self.fps or 30.0)
                time.sleep(max(0.0, target - time.time()))


# ---------------------------------------------------------------- engine
class LiveEngine:
    def __init__(self, layout: StoreLayout, thr: Thresholds, sinks: list):
        self.layout, self.thr, self.sinks = layout, thr, sinks
        self.n_events = 0
        self.mgr = SessionManager(layout, thr, self._emit)

    def _emit(self, ev: Event):
        self.n_events += 1
        for s in self.sinks:
            s.emit(ev)

    def run(self, sources: dict[str, tuple[str, bool]], stop_event: threading.Event,
            pace=False, max_seconds=None, loop=False):  # pragma: no cover  (spawns camera threads)
        buffer = ReorderBuffer()
        workers = [
            CameraWorker(cam_id, self.layout.role(cam_id), src, is_stream, self.thr,
                         buffer, stop_event, fps=self.layout.cameras[cam_id].fps,
                         pace=pace, loop=loop, max_seconds=max_seconds)
            for cam_id, (src, is_stream) in sources.items()
        ]
        for w in workers:
            w.start()

        last_flush = time.time()
        try:
            while not stop_event.is_set():
                watermark = time.time() - self.thr.reorder_delay_s
                for obs in buffer.pop_ready(watermark):
                    self.mgr.process(obs)
                    self.mgr.tick(obs.ts)
                if time.time() - last_flush > 0.5:
                    for s in self.sinks:
                        getattr(s, "flush", lambda: None)()
                    last_flush = time.time()
                if all(w.done.is_set() for w in workers) and len(buffer) == 0:
                    break
                time.sleep(0.02)
        finally:
            stop_event.set()
            for w in workers:
                w.join(timeout=3)
            # drain whatever remains, in order
            for obs in buffer.pop_ready(float("inf")):
                self.mgr.process(obs)
                self.mgr.tick(obs.ts)
            self.mgr.finalize(time.time())
            for s in self.sinks:
                getattr(s, "close", lambda: None)()
            print(f"[live] stopped; emitted {self.n_events} events")
        return self.n_events


# ---------------------------------------------------------------- entrypoint
def resolve_sources(layout: StoreLayout, only: list[str] | None, simulate: bool,
                    clips_dir: Path | None) -> dict[str, tuple[str, bool]]:
    """Map cam_id -> (source, is_stream). Live uses URLs; --simulate uses the clips."""
    cams = layout.cameras
    if only:
        cams = {c: cams[c] for c in only if c in cams}
    sources: dict[str, tuple[str, bool]] = {}
    for cam_id, cam in cams.items():
        if simulate:
            if clips_dir is None:
                raise SystemExit("--simulate needs --clips-dir")
            sources[cam_id] = (str(clips_dir / cam.clip), False)
        else:
            url = cam.live_source()
            if not url:
                print(f"[live] {cam_id}: no source configured (set SI_RTSP_{cam_id} or "
                      f'layout "rtsp_url"); skipping')
                continue
            sources[cam_id] = (url, is_stream_source(url))
    if not sources:
        raise SystemExit("no camera sources resolved; configure RTSP URLs or use --simulate")
    return sources


def main():  # pragma: no cover  (CLI entrypoint)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default=None, help="stream events to this API base url")
    ap.add_argument("--out", default=None, help="also append events to this JSONL")
    ap.add_argument("--cameras", nargs="*", default=None)
    ap.add_argument("--simulate", action="store_true", help="treat the recorded clips as live cameras")
    ap.add_argument("--clips-dir", type=Path, default=None)
    ap.add_argument("--max-seconds", type=float, default=None)
    ap.add_argument("--loop", action="store_true", help="(simulate) restart clips when they end")
    ap.add_argument("--layout", default=None)
    ap.add_argument("--model", default=None)
    args = ap.parse_args()

    layout = StoreLayout.load(args.layout) if args.layout else StoreLayout.load()
    thr = Thresholds()
    if args.model:
        thr.yolo_model = args.model

    sources = resolve_sources(layout, args.cameras, args.simulate, args.clips_dir)
    sinks: list = []
    if args.out:
        sinks.append(JsonlSink(args.out))
    if args.api:
        sinks.append(HttpSink(args.api, batch_size=thr.ingest_batch))
    if not sinks:
        raise SystemExit("nothing to do: pass --api and/or --out")

    stop_event = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())

    print(f"[live] starting {len(sources)} camera(s): "
          + ", ".join(f"{c}{'(stream)' if s else '(file)'}" for c, (_, s) in sources.items()))
    LiveEngine(layout, thr, sinks).run(
        sources, stop_event, pace=args.simulate, max_seconds=args.max_seconds, loop=args.loop)


if __name__ == "__main__":
    main()

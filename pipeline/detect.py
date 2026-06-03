"""Detection pipeline entrypoint: CCTV clips -> structured behavioural events.

Per camera we run YOLO person detection with ByteTrack (via ultralytics' built-in
tracker) to get stable per-camera track ids. Each tracked box becomes an
Observation (foot point, appearance descriptor, uniform score). Observations from
all cameras are merged in global time order and replayed through the
SessionManager, which emits the event stream to a JSONL file and/or the API.

Heavy imports (cv2, numpy, ultralytics) are local to main() so the rest of the
package imports cleanly in test/CI environments without the CV stack.

Usage:
    python -m pipeline.detect --layout data/store_layout.json \
        --clips-dir "/path/to/CCTV Footage" --out data/events.jsonl \
        [--api http://localhost:8000] [--max-seconds 30] [--cameras CAM_3 CAM_1]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from .config import StoreLayout, Thresholds
from .emit import Event, HttpSink, JsonlSink, clip_ts
from .session import Observation, SessionManager

PERSON_CLASS = 0  # COCO 'person'


def _epoch(iso_z: str) -> float:
    return datetime.strptime(iso_z, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def run(layout: StoreLayout, thr: Thresholds, clips_dir: Path, sinks: list,
        max_seconds: float | None, only_cameras: list[str] | None,
        progress: bool = True) -> int:
    import cv2  # noqa
    import numpy as np
    from ultralytics import YOLO

    model = YOLO(thr.yolo_model)
    observations: list[Observation] = []

    cams = layout.cameras
    if only_cameras:
        cams = {c: cams[c] for c in only_cameras if c in cams}

    for cam_id, cam in cams.items():
        clip_path = clips_dir / cam.clip
        if not clip_path.exists():
            print(f"[detect] WARN missing clip for {cam_id}: {clip_path}")
            continue
        start_epoch = _epoch(cam.clip_start_utc)
        print(f"[detect] {cam_id} ({cam.role}) <- {clip_path.name}")
        results = model.track(
            source=str(clip_path), stream=True, persist=True, verbose=False,
            tracker=thr.tracker_cfg, classes=[PERSON_CLASS], conf=thr.person_conf,
            imgsz=thr.yolo_imgsz,
        )
        for fidx, res in enumerate(results):
            if fidx % thr.frame_stride:
                continue
            t_off = fidx / (cam.fps or 30.0)
            if max_seconds is not None and t_off > max_seconds:
                break
            frame = res.orig_img
            h, w = frame.shape[:2]
            hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
            if res.boxes is None or res.boxes.id is None:
                continue
            from .reid import torso_descriptor
            from .staff import uniform_darkness_score
            for box, tid, conf in zip(
                res.boxes.xyxy.cpu().numpy(),
                res.boxes.id.cpu().numpy().astype(int),
                res.boxes.conf.cpu().numpy(),
            ):
                x1, y1, x2, y2 = [int(v) for v in box]
                x1, y1 = max(0, x1), max(0, y1)
                x2, y2 = min(w, x2), min(h, y2)
                if x2 <= x1 or y2 <= y1:
                    continue
                crop = hsv[y1:y2, x1:x2]
                desc = torso_descriptor(crop)
                uni = uniform_darkness_score(crop, thr.staff_value_max, thr.staff_sat_max)
                foot = ((x1 + x2) / 2.0 / w, y2 / float(h))
                observations.append(Observation(
                    ts=start_epoch + t_off,
                    iso_ts=clip_ts(cam.clip_start_utc, fidx, cam.fps),
                    cam_id=cam_id, role=cam.role, track_id=int(tid),
                    foot_pt=foot, confidence=float(conf), descriptor=desc, uniform_score=uni,
                ))
        if progress:
            print(f"[detect]   {cam_id}: {len(observations)} cumulative observations")

    # global time-ordered replay -> events
    observations.sort(key=lambda o: o.ts)
    n_events = 0

    def emit(ev: Event):
        nonlocal n_events
        n_events += 1
        for s in sinks:
            s.emit(ev)

    mgr = SessionManager(layout, thr, emit)
    for o in observations:
        mgr.process(o)
        mgr.tick(o.ts)
    if observations:
        mgr.finalize(observations[-1].ts + 0.001)
    for s in sinks:
        s.close() if hasattr(s, "close") else None
    print(f"[detect] emitted {n_events} events from {len(observations)} observations")
    return n_events


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--layout", default=None)
    ap.add_argument("--clips-dir", required=True, type=Path)
    ap.add_argument("--out", default="data/events.jsonl")
    ap.add_argument("--api", default=None, help="also stream events to this API base url")
    ap.add_argument("--max-seconds", type=float, default=None, help="process only the first N seconds per clip")
    ap.add_argument("--cameras", nargs="*", default=None)
    ap.add_argument("--frame-stride", type=int, default=None)
    ap.add_argument("--model", default=None)
    args = ap.parse_args()

    layout = StoreLayout.load(args.layout) if args.layout else StoreLayout.load()
    thr = Thresholds()
    if args.frame_stride:
        thr.frame_stride = args.frame_stride
    if args.model:
        thr.yolo_model = args.model

    sinks: list = [JsonlSink(args.out)]
    if args.api:
        sinks.append(HttpSink(args.api))
    run(layout, thr, args.clips_dir, sinks, args.max_seconds, args.cameras)


if __name__ == "__main__":
    main()

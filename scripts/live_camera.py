#!/usr/bin/env python3
"""Live annotated camera viewer — watch detection happen on the sample clips.

Runs YOLOv8 + ByteTrack frame-by-frame over a chosen camera clip, overlays the
zones, entry/exit line, per-person boxes (visitor_id + confidence, coloured by
customer/staff), and a live HUD — while feeding the emitted events into the
Intelligence API. So you see the camera *and* the dashboard move from the same
source.

Two output modes (combinable):
  --serve            stream it to the browser at http://localhost:8090/ (MJPEG
                     view of the camera + the live dashboard embedded beside it)
  --save out.mp4     write an annotated video file you can play

Examples:
  # live in the browser, floor camera, streaming events to the API:
  python scripts/live_camera.py --camera CAM_2 --api http://localhost:8010 --serve

  # entry camera (shows ENTRY/EXIT line crossings), looped:
  python scripts/live_camera.py --camera CAM_3 --api http://localhost:8010 --serve --loop

  # just render an annotated file:
  python scripts/live_camera.py --camera CAM_5 --save data/cam5_annotated.mp4
"""
from __future__ import annotations

import argparse
import threading
import time
from collections import Counter
from pathlib import Path

import cv2
import requests

from pipeline import annotate
from pipeline.config import StoreLayout, Thresholds
from pipeline.emit import Event, clip_ts
from pipeline.reid import torso_descriptor
from pipeline.session import Observation, SessionManager
from pipeline.staff import uniform_darkness_score

PERSON_CLASS = 0


class LiveProcessor:
    def __init__(self, layout, thr, cam_id, clip_path, api, store_id):
        self.layout, self.thr = layout, thr
        self.cam = layout.cameras[cam_id]
        self.cam_id, self.clip_path = cam_id, clip_path
        self.api = api.rstrip("/") + "/events/ingest" if api else None
        self.counts = Counter()
        self.latest_jpeg: bytes | None = None
        self._buf: list[dict] = []
        self._lock = threading.Lock()
        # last-seen box per tracker id, so we redraw on EVERY output frame and
        # keep it for a short grace window — this is what kills the flicker
        # between detection frames and across momentary detection misses.
        self.tracks: dict[int, dict] = {}
        self.box_persist_s = 0.6
        self.mgr = SessionManager(layout, thr, self._on_event)
        from datetime import datetime, timezone
        self.start_epoch = datetime.strptime(self.cam.clip_start_utc, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()

    def _on_event(self, ev: Event):
        self.counts[ev.event_type] += 1
        self.counts["total"] += 1
        if self.api:
            self._buf.append(ev.to_dict())

    def _flush(self):
        if not self.api or not self._buf:
            return
        try:
            requests.post(self.api, json={"events": self._buf}, timeout=4)
        except Exception:
            pass
        self._buf.clear()

    def run(self, model, writer=None, loop=False, realtime=True, max_seconds=None):
        while True:
            self._process_clip(model, writer, realtime, max_seconds)
            if not loop:
                break
        self._flush()
        if writer:
            writer.release()

    def _process_clip(self, model, writer, realtime, max_seconds=None):
        cap = cv2.VideoCapture(str(self.clip_path))
        fps = self.cam.fps or cap.get(cv2.CAP_PROP_FPS) or 30.0
        fidx = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if max_seconds is not None and fidx / fps > max_seconds:
                break
            ts = self.start_epoch + fidx / fps
            iso = clip_ts(self.cam.clip_start_utc, fidx, fps)
            t0 = time.perf_counter()
            if fidx % self.thr.frame_stride == 0:
                self._detect(model, frame, ts, iso)   # detect + update tracks (no drawing)
            self._render(frame, ts, iso)              # draw zones+boxes+HUD on EVERY frame
            fidx += 1
            with self._lock:
                self.latest_jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])[1].tobytes()
            if writer:
                writer.write(frame)
            self._flush()
            if realtime:
                # adaptive pacing: sleep only the remainder of this frame's real
                # duration. If detection is slower than real time we simply don't
                # sleep (playback slows) rather than dropping frames -> no flicker.
                time.sleep(max(0.0, 1.0 / fps - (time.perf_counter() - t0)))
        cap.release()

    def _detect(self, model, frame, ts, iso):
        """Run detection/tracking, feed the session manager, refresh self.tracks."""
        h, w = frame.shape[:2]
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        res = model.track(frame, persist=True, tracker=self.thr.tracker_cfg,
                          classes=[PERSON_CLASS], conf=self.thr.person_conf,
                          imgsz=self.thr.yolo_imgsz, verbose=False)[0]
        if res.boxes is None or res.boxes.id is None:
            self.mgr.tick(ts)
            return
        for box, tid, conf in zip(res.boxes.xyxy.cpu().numpy(),
                                  res.boxes.id.cpu().numpy().astype(int),
                                  res.boxes.conf.cpu().numpy()):
            x1, y1, x2, y2 = [int(v) for v in box]
            x1, y1, x2, y2 = max(0, x1), max(0, y1), min(w, x2), min(h, y2)
            if x2 <= x1 or y2 <= y1:
                continue
            crop = hsv[y1:y2, x1:x2]
            obs = Observation(
                ts=ts, iso_ts=iso, cam_id=self.cam_id, role=self.cam.role,
                track_id=int(tid), foot_pt=((x1 + x2) / 2 / w, y2 / h),
                confidence=float(conf), descriptor=torso_descriptor(crop),
                uniform_score=uniform_darkness_score(crop, self.thr.staff_value_max, self.thr.staff_sat_max),
            )
            self.mgr.process(obs)
            vid = self.mgr.track_to_visitor.get((self.cam_id, int(tid)))
            is_staff = bool(vid and self.mgr.visitors[vid].staff.is_staff(
                self.mgr.staff_zone_breadth, self.thr.staff_min_presence_s))
            self.tracks[int(tid)] = {"bbox": (x1, y1, x2, y2), "vid": vid,
                                     "conf": float(conf), "is_staff": is_staff, "ts": ts}
        self.mgr.tick(ts)

    def _render(self, frame, ts, iso):
        """Draw overlays on every frame from the persisted track state."""
        annotate.draw_zones(frame, self.layout, self.cam_id)
        annotate.draw_entry_line(frame, self.layout, self.cam_id)
        # prune stale boxes, then draw what's still live
        for tid in [t for t, d in self.tracks.items() if ts - d["ts"] > self.box_persist_s]:
            del self.tracks[tid]
        for d in self.tracks.values():
            annotate.draw_person(frame, d["bbox"], d["vid"], d["conf"], d["is_staff"])
        annotate.draw_hud(frame, cam_id=self.cam_id, role=self.cam.role, iso_ts=iso, counts=self.counts)


# ---- MJPEG + combined page server ----
def serve(proc: LiveProcessor, port: int, dashboard_url: str, store_id: str):
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse, StreamingResponse
    import uvicorn

    app = FastAPI()

    @app.get("/")
    def index():
        return HTMLResponse(f"""
<!doctype html><html><head><meta charset=utf-8><title>Live Camera + Dashboard</title>
<style>body{{margin:0;background:#0f1020;color:#e8e8f5;font:14px system-ui}}
.wrap{{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:10px;height:calc(100vh - 20px)}}
.box{{background:#1a1b35;border:1px solid #2a2c52;border-radius:12px;overflow:hidden;display:flex;flex-direction:column}}
.box h2{{margin:0;padding:8px 12px;font-size:13px;color:#9aa0c7}} img,iframe{{width:100%;height:100%;border:0;object-fit:contain;background:#000}}</style>
</head><body><div class=wrap>
<div class=box><h2>📹 {proc.cam_id} — live detection (boxes · zones · entry line · staff)</h2>
<img src="/camera.mjpg"></div>
<div class=box><h2>📊 Store Intelligence — live metrics</h2>
<iframe src="{dashboard_url}/dashboard?store={store_id}&api={dashboard_url}"></iframe></div>
</div></body></html>""")

    @app.get("/camera.mjpg")
    def camera():
        def gen():
            boundary = b"--frame"
            while True:
                with proc._lock:
                    jpg = proc.latest_jpeg
                if jpg:
                    yield boundary + b"\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
                time.sleep(0.04)
        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    print(f"\n  ▶  Open  http://localhost:{port}/   (camera + dashboard side by side)\n")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--camera", default="CAM_2", help="CAM_1..CAM_5 (CAM_3=entry, CAM_5=billing)")
    ap.add_argument("--clips-dir", default=None, help="defaults to the bundled project_info_data path")
    ap.add_argument("--api", default="http://localhost:8010", help="Intelligence API base url ('' to disable)")
    ap.add_argument("--store", default="ST1008")
    ap.add_argument("--serve", action="store_true", help="stream to the browser")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--save", default=None, help="also write an annotated mp4")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--max-seconds", type=float, default=None, help="process only the first N seconds")
    ap.add_argument("--no-realtime", action="store_true", help="process as fast as possible")
    ap.add_argument("--model", default=None)
    ap.add_argument("--frame-stride", type=int, default=1,
                    help="detect every Nth frame (default 1 = every frame, smoothest)")
    ap.add_argument("--imgsz", type=int, default=640, help="inference size (smaller = faster live)")
    args = ap.parse_args()

    from ultralytics import YOLO

    layout = StoreLayout.load()
    thr = Thresholds()
    thr.frame_stride = max(1, args.frame_stride)
    thr.yolo_imgsz = args.imgsz
    if args.model:
        thr.yolo_model = args.model

    clips_dir = Path(args.clips_dir) if args.clips_dir else (
        Path(__file__).resolve().parent.parent.parent /
        "project_info_data/CCTV Footage-20260529T160731Z-3-00144614ea/CCTV Footage")
    clip_path = clips_dir / layout.cameras[args.camera].clip
    if not clip_path.exists():
        raise SystemExit(f"clip not found: {clip_path}\n(pass --clips-dir to point at your 'CCTV Footage' folder)")

    model = YOLO(thr.yolo_model)
    proc = LiveProcessor(layout, thr, args.camera, clip_path, args.api or None, args.store)

    writer = None
    if args.save:
        cap = cv2.VideoCapture(str(clip_path))
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)); h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        cap.release()
        writer = cv2.VideoWriter(args.save, cv2.VideoWriter_fourcc(*"mp4v"),
                                 max(1.0, (layout.cameras[args.camera].fps or 30) / thr.frame_stride), (w, h))

    if args.serve:
        t = threading.Thread(target=proc.run,
                             args=(model, writer, args.loop, not args.no_realtime, args.max_seconds), daemon=True)
        t.start()
        serve(proc, args.port, args.api.rstrip("/") if args.api else "", args.store)
    else:
        proc.run(model, writer, args.loop, not args.no_realtime, args.max_seconds)
        if args.save:
            print(f"saved annotated video -> {args.save}")


if __name__ == "__main__":
    main()

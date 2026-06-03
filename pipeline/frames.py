"""Shared frame → Observation extraction.

One place that turns a decoded frame + a YOLO model into a list of `Observation`s
(foot point, appearance descriptor, uniform score, confidence). Used by the live
RTSP engine; the batch `detect.py` predates it and inlines the same logic. CV
imports are local so importing this module never requires the CV stack.
"""
from __future__ import annotations

PERSON_CLASS = 0  # COCO 'person'


def detect_observations(model, frame, cam_id, role, ts_epoch, iso_ts, thr):  # pragma: no cover
    """Run detect+track on one frame; return a list of Observation.

    (Excluded from coverage: requires a YOLO model + a real frame; exercised by
    the live/batch integration runs against the clips, not unit tests.)
    """
    import cv2

    from .reid import torso_descriptor
    from .session import Observation
    from .staff import uniform_darkness_score

    h, w = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    res = model.track(frame, persist=True, tracker=thr.tracker_cfg,
                      classes=[PERSON_CLASS], conf=thr.person_conf,
                      imgsz=thr.yolo_imgsz, verbose=False)[0]
    out = []
    if res.boxes is None or res.boxes.id is None:
        return out
    for box, tid, conf in zip(res.boxes.xyxy.cpu().numpy(),
                              res.boxes.id.cpu().numpy().astype(int),
                              res.boxes.conf.cpu().numpy()):
        x1, y1, x2, y2 = [int(v) for v in box]
        x1, y1, x2, y2 = max(0, x1), max(0, y1), min(w, x2), min(h, y2)
        if x2 <= x1 or y2 <= y1:
            continue
        crop = hsv[y1:y2, x1:x2]
        out.append(Observation(
            ts=ts_epoch, iso_ts=iso_ts, cam_id=cam_id, role=role,
            track_id=int(tid), foot_pt=((x1 + x2) / 2 / w, y2 / float(h)),
            confidence=float(conf), descriptor=torso_descriptor(crop),
            uniform_score=uniform_darkness_score(crop, thr.staff_value_max, thr.staff_sat_max),
        ))
    return out

"""Frame annotation for the live camera viewer.

Draws the things a reviewer needs to *see* the pipeline working: zone polygons,
the entry/exit threshold line, per-person boxes labelled with visitor_id +
confidence and coloured by customer/staff, and a HUD with running counts. Pure
OpenCV drawing — no model logic here.
"""
from __future__ import annotations

import cv2
import numpy as np

CUSTOMER = (87, 217, 57)     # green (BGR)
STAFF = (32, 120, 255)       # orange
LOWCONF = (120, 120, 120)    # grey
ZONE = (255, 180, 80)        # light blue
ENTRY = (80, 80, 255)        # red
HUD_BG = (40, 20, 20)


def _poly_px(poly, w, h):
    return np.array([[int(x * w), int(y * h)] for x, y in poly], dtype=np.int32)


def draw_zones(frame, layout, cam_id):
    h, w = frame.shape[:2]
    overlay = frame.copy()
    for z in layout.zones.get(cam_id, []):
        pts = _poly_px(z["polygon"], w, h)
        cv2.fillPoly(overlay, [pts], ZONE)
        cv2.polylines(frame, [pts], True, ZONE, 2)
        c = pts.mean(axis=0).astype(int)
        cv2.putText(frame, z["name"], (c[0] - 40, c[1]), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5, (255, 255, 255), 1, cv2.LINE_AA)
    cv2.addWeighted(overlay, 0.18, frame, 0.82, 0, frame)


def draw_entry_line(frame, layout, cam_id):
    cfg = layout.entry_line.get(cam_id)
    if not cfg:
        return
    h, w = frame.shape[:2]
    (x1, y1), (x2, y2) = cfg["line"]
    p1, p2 = (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h))
    cv2.line(frame, p1, p2, ENTRY, 3)
    cv2.putText(frame, "ENTRY/EXIT THRESHOLD", (p1[0], max(20, p1[1] - 8)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, ENTRY, 2, cv2.LINE_AA)


def draw_person(frame, bbox, visitor_id, conf, is_staff):
    x1, y1, x2, y2 = [int(v) for v in bbox]
    color = STAFF if is_staff else (CUSTOMER if conf >= 0.4 else LOWCONF)
    cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
    tag = f"{'STAFF ' if is_staff else ''}{visitor_id or '?'} {conf:.2f}"
    (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
    cv2.rectangle(frame, (x1, y1 - th - 6), (x1 + tw + 6, y1), color, -1)
    cv2.putText(frame, tag, (x1 + 3, y1 - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                (0, 0, 0), 1, cv2.LINE_AA)
    # foot point used for zone membership
    cv2.circle(frame, ((x1 + x2) // 2, y2), 4, color, -1)


def draw_hud(frame, *, cam_id, role, iso_ts, counts):
    h, w = frame.shape[:2]
    cv2.rectangle(frame, (0, 0), (w, 38), HUD_BG, -1)
    left = f"{cam_id} [{role}]  {iso_ts}"
    right = (f"entries:{counts.get('ENTRY',0)}  reentry:{counts.get('REENTRY',0)}  "
             f"zone:{counts.get('ZONE_ENTER',0)}  queue_join:{counts.get('BILLING_QUEUE_JOIN',0)}  "
             f"events:{counts.get('total',0)}")
    cv2.putText(frame, left, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)
    (tw, _), _ = cv2.getTextSize(right, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    cv2.putText(frame, right, (w - tw - 10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                (120, 230, 120), 1, cv2.LINE_AA)

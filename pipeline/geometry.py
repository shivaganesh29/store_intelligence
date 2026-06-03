"""Pure geometry helpers — no CV dependencies, so they are trivially unit-testable.

All polygons and points are in NORMALISED image coordinates (0..1) so the same
layout works regardless of camera resolution.
"""
from __future__ import annotations

from typing import Sequence

Point = tuple[float, float]
Polygon = Sequence[Point]


def foot_point(bbox: Sequence[float], w: float, h: float) -> Point:
    """Bottom-centre of a bbox (x1,y1,x2,y2 in pixels) -> normalised point.

    The foot point (where the person meets the floor) is the right anchor for
    zone membership; the bbox centre drifts when people raise their arms or are
    partially occluded at the top.
    """
    x1, y1, x2, y2 = bbox
    return ((x1 + x2) / 2.0 / w, y2 / h)


def point_in_polygon(pt: Point, poly: Polygon) -> bool:
    """Ray-casting point-in-polygon test."""
    x, y = pt
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _side(line: Sequence[Point], pt: Point) -> float:
    """Signed side of `pt` relative to the directed line (a->b). >0 / <0 / 0."""
    (ax, ay), (bx, by) = line[0], line[1]
    px, py = pt
    return (bx - ax) * (py - ay) - (by - ay) * (px - ax)


def crossing_direction(line: Sequence[Point], prev: Point, curr: Point, inside_is_below: bool) -> str | None:
    """Did the segment prev->curr cross `line`? Returns 'in', 'out', or None.

    `inside_is_below` maps the geometric side to store semantics. We define
    "below the line in image space" (larger y, or the configured side) as the
    store interior. A transition exterior->interior is an inbound crossing.
    """
    s_prev = _side(line, prev)
    s_curr = _side(line, curr)
    if s_prev == 0 or s_curr == 0:
        return None
    if (s_prev > 0) == (s_curr > 0):
        return None  # same side, no crossing
    # s>0 is one side, s<0 the other. Decide which side is "inside".
    # We treat foot-point y increasing (moving down the frame) as moving inside
    # when inside_is_below is True. Use the y delta as the tie-breaker.
    moved_down = curr[1] > prev[1]
    entering = moved_down if inside_is_below else (not moved_down)
    return "in" if entering else "out"

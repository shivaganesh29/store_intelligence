"""Lightweight appearance-based Re-ID.

Why not OSNet / torchreid? See CHOICES.md. Short version: the footage is
face-blurred and only ~2.5 min per camera, so a heavyweight Re-ID embedder is
both unjustified (no faces to leverage) and operationally heavy. We use a
coarse HSV colour histogram of the torso region as the appearance descriptor and
match with Bhattacharyya distance. It is cheap, explainable, and good enough to
(a) deduplicate the same person across the overlapping entry/floor cameras and
(b) catch re-entry within a short window. The descriptor function is pluggable —
swap in an OSNet embedding and keep the same gallery logic.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

H_BINS, S_BINS, V_BINS = 8, 4, 4


def torso_descriptor(hsv_crop: np.ndarray) -> np.ndarray:
    """Normalised HSV histogram over the torso region of a person crop.

    `hsv_crop` is an (H,W,3) uint8 array in HSV. We take the upper-central
    band (shoulders/chest) — the most stable, least floor/leg-contaminated part
    of a standing person — and bin it coarsely so small pose/lighting changes do
    not move the descriptor much.
    """
    h, w = hsv_crop.shape[:2]
    if h < 4 or w < 4:
        return np.ones(H_BINS * S_BINS * V_BINS, dtype=np.float32) / (H_BINS * S_BINS * V_BINS)
    y0, y1 = int(0.10 * h), int(0.55 * h)
    x0, x1 = int(0.20 * w), int(0.80 * w)
    band = hsv_crop[y0:y1, x0:x1].reshape(-1, 3)
    hq = (band[:, 0].astype(np.int32) * H_BINS // 180).clip(0, H_BINS - 1)
    sq = (band[:, 1].astype(np.int32) * S_BINS // 256).clip(0, S_BINS - 1)
    vq = (band[:, 2].astype(np.int32) * V_BINS // 256).clip(0, V_BINS - 1)
    idx = (hq * S_BINS + sq) * V_BINS + vq
    hist = np.bincount(idx, minlength=H_BINS * S_BINS * V_BINS).astype(np.float32)
    total = hist.sum()
    return hist / total if total else hist


def bhattacharyya(a: np.ndarray, b: np.ndarray) -> float:
    """Distance in [0,1]; 0 == identical histograms."""
    bc = float(np.sum(np.sqrt(a * b)))
    return float(np.sqrt(max(0.0, 1.0 - bc)))


@dataclass
class GalleryEntry:
    visitor_id: str
    descriptor: np.ndarray
    last_seen: float
    exited: bool = False
    exit_ts: float | None = None
    seen_count: int = 1


@dataclass
class ReIDGallery:
    match_dist: float = 0.35
    reentry_window_s: float = 300.0
    _entries: dict[str, GalleryEntry] = field(default_factory=dict)

    def _nearest(self, desc: np.ndarray, exited: bool | None = None):
        best_id, best_d = None, 1e9
        for vid, e in self._entries.items():
            if exited is not None and e.exited != exited:
                continue
            d = bhattacharyya(desc, e.descriptor)
            if d < best_d:
                best_id, best_d = vid, d
        return best_id, best_d

    def match_active(self, desc: np.ndarray) -> str | None:
        """Find a currently-in-store visitor matching this appearance.

        Used for cross-camera dedup: the same shopper seen on the floor camera
        after the entry camera should resolve to the same visitor_id.
        """
        vid, d = self._nearest(desc, exited=False)
        return vid if vid is not None and d <= self.match_dist else None

    def match_reentry(self, desc: np.ndarray, ts: float) -> str | None:
        """Find a recently-exited visitor — a re-entry, not a new ENTRY."""
        best_id, best_d = None, 1e9
        for vid, e in self._entries.items():
            if not e.exited or e.exit_ts is None:
                continue
            if ts - e.exit_ts > self.reentry_window_s:
                continue
            d = bhattacharyya(desc, e.descriptor)
            if d < best_d:
                best_id, best_d = vid, d
        return best_id if best_id is not None and best_d <= self.match_dist else None

    def upsert(self, visitor_id: str, desc: np.ndarray, ts: float) -> None:
        e = self._entries.get(visitor_id)
        if e is None:
            self._entries[visitor_id] = GalleryEntry(visitor_id, desc, ts)
            return
        # exponential moving average keeps the descriptor fresh without drifting
        e.descriptor = 0.7 * e.descriptor + 0.3 * desc
        e.last_seen = ts
        e.exited = False
        e.exit_ts = None
        e.seen_count += 1

    def mark_exit(self, visitor_id: str, ts: float) -> None:
        e = self._entries.get(visitor_id)
        if e:
            e.exited = True
            e.exit_ts = ts

"""Staff vs customer classification.

Ground truth from the footage: store staff wear a dark/black top (visible behind
the cash counter on CAM 5 and on the floor on CAM 2). We combine three weak,
independent signals into a score rather than trusting any single one — this is
the "degrade gracefully, don't fail silently" requirement:

  1. Uniform colour      — dark, low-saturation torso (HSV V & S below threshold)
  2. Back-office presence — anyone seen on the back_office camera is staff
  3. Behavioural          — visits an unusually broad set of zones, or is present
                            far longer than a typical shopper (staff circulate)

A visitor is flagged is_staff once the cumulative evidence crosses 0.5. The flag
is sticky (staff don't become customers), and the API excludes is_staff=true from
all customer metrics.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


def uniform_darkness_score(hsv_crop: np.ndarray, v_max: float, s_max: float) -> float:
    """Fraction of torso pixels that look like a dark, low-saturation uniform."""
    h, w = hsv_crop.shape[:2]
    if h < 4 or w < 4:
        return 0.0
    band = hsv_crop[int(0.10 * h):int(0.55 * h), int(0.20 * w):int(0.80 * w)].reshape(-1, 3)
    if band.size == 0:
        return 0.0
    dark = (band[:, 2] <= v_max) & (band[:, 1] <= s_max)
    return float(dark.mean())


@dataclass
class StaffEvidence:
    uniform_hits: float = 0.0      # running mean of uniform score
    uniform_samples: int = 0
    in_back_office: bool = False
    zones_seen: set = field(default_factory=set)
    first_ts: float | None = None
    last_ts: float | None = None
    forced_staff: bool = False

    def observe(self, *, uniform: float | None, back_office: bool, zone: str | None, ts: float):
        if uniform is not None:
            self.uniform_hits = (self.uniform_hits * self.uniform_samples + uniform) / (self.uniform_samples + 1)
            self.uniform_samples += 1
        if back_office:
            self.in_back_office = True
        if zone:
            self.zones_seen.add(zone)
        self.first_ts = ts if self.first_ts is None else self.first_ts
        self.last_ts = ts

    def presence_s(self) -> float:
        if self.first_ts is None or self.last_ts is None:
            return 0.0
        return self.last_ts - self.first_ts

    def score(self, zone_breadth: int, min_presence_s: float) -> float:
        if self.forced_staff or self.in_back_office:
            return 1.0
        s = 0.0
        s += 0.55 * min(1.0, self.uniform_hits / 0.5)          # uniform is the strongest cue
        s += 0.30 if len(self.zones_seen) >= zone_breadth else 0.0
        s += 0.25 if self.presence_s() >= min_presence_s else 0.0
        return min(1.0, s)

    def is_staff(self, zone_breadth: int, min_presence_s: float, threshold: float = 0.5) -> bool:
        return self.score(zone_breadth, min_presence_s) >= threshold

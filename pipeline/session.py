"""Session state machine: per-camera observations -> behavioural event stream.

Design: detection runs per camera and produces time-stamped `Observation`s. We
merge all cameras into one stream ordered by absolute time and feed it here.
Working in global time order is what makes cross-camera dedup and re-entry
correct — the same person on the entry camera then the floor camera resolves to
one visitor because the gallery is consulted in the order events actually
happened.

State held per visitor: current camera/zone, zone-entry time (for dwell), entry
line side, queue membership, staff evidence, and a per-session event ordinal
(session_seq). The manager is pure-Python and unit-tested without any CV deps.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from .config import StoreLayout, Thresholds
from .emit import Event
from .geometry import crossing_direction
from .reid import ReIDGallery
from .staff import StaffEvidence
from .zones import ZoneMap


@dataclass
class Observation:
    ts: float                      # absolute epoch seconds
    iso_ts: str                    # ISO-8601 UTC string for the emitted event
    cam_id: str
    role: str
    track_id: int                  # per-camera tracker id
    foot_pt: tuple[float, float]   # normalised
    confidence: float
    descriptor: np.ndarray         # appearance histogram
    uniform_score: float           # 0..1 dark-uniform fraction


@dataclass
class VisitorState:
    visitor_id: str
    session_seq: int = 0
    cur_zone: Optional[str] = None
    cur_zone_cam: Optional[str] = None
    zone_enter_ts: Optional[float] = None
    last_dwell_emit_ts: Optional[float] = None
    last_foot: dict[str, tuple[float, float]] = field(default_factory=dict)  # per-cam last foot pt
    in_billing: bool = False
    joined_queue: bool = False
    last_seen_ts: float = 0.0
    inside: bool = False           # has an open ENTRY (or pre-existing) session
    pre_existing: bool = False     # was already in store before clip began
    pending_reentry: bool = False  # next inbound crossing should be REENTRY not ENTRY
    staff: StaffEvidence = field(default_factory=StaffEvidence)


class SessionManager:
    def __init__(self, layout: StoreLayout, thr: Thresholds, emit: Callable[[Event], None]):
        self.layout = layout
        self.thr = thr
        self.emit_cb = emit
        self.zonemap = ZoneMap(layout.zones)
        self.gallery = ReIDGallery(match_dist=thr.reid_match_dist, reentry_window_s=thr.reentry_window_s)
        self.track_to_visitor: dict[tuple[str, int], str] = {}
        self.visitors: dict[str, VisitorState] = {}
        self.billing_occupants: set[str] = set()  # visitors currently in billing zone
        self.staff_zone_breadth = layout.staff_cfg.get("staff_zone_breadth", thr.staff_zone_breadth)

    # ---- event emission helper ------------------------------------------------
    def _emit(self, v: VisitorState, ev_type: str, obs: Observation, *, zone=None,
              sku_zone=None, dwell_ms=0, queue_depth=None):
        v.session_seq += 1
        is_staff = v.staff.is_staff(self.staff_zone_breadth, self.thr.staff_min_presence_s)
        self.emit_cb(Event(
            store_id=self.layout.store_id,
            camera_id=obs.cam_id,
            visitor_id=v.visitor_id,
            event_type=ev_type,
            timestamp=obs.iso_ts,
            zone_id=zone,
            dwell_ms=int(dwell_ms),
            is_staff=is_staff,
            confidence=round(float(obs.confidence), 3),
            metadata={
                "queue_depth": queue_depth,
                "sku_zone": sku_zone,
                "session_seq": v.session_seq,
            },
        ))

    # ---- visitor resolution ---------------------------------------------------
    def _resolve_visitor(self, obs: Observation) -> tuple[VisitorState, bool, str | None]:
        """Return (visitor, is_new_session, crossing) for an observation.

        Handles cross-camera dedup (active gallery), re-entry (exited gallery),
        and pre-existing shoppers (already inside when the clip started).
        """
        key = (obs.cam_id, obs.track_id)
        crossing = None

        if key in self.track_to_visitor:
            v = self.visitors[self.track_to_visitor[key]]
            self._update_staff(v, obs)
            return v, False, crossing

        # new per-camera track -> who is this?
        active = self.gallery.match_active(obs.descriptor)
        if active is not None:
            # same person already tracked on another camera (overlap / hand-off)
            v = self.visitors[active]
            self.track_to_visitor[key] = active
            self._update_staff(v, obs)
            return v, False, crossing

        if obs.role == "entry":
            # Identity only here; the ENTRY/REENTRY event itself is emitted when
            # the threshold crossing is observed. We check the EXITED gallery
            # BEFORE upserting (upsert would clear the exited flag) and stash a
            # pending_reentry marker so the crossing block knows which to emit.
            reentry = self.gallery.match_reentry(obs.descriptor, obs.ts)
            if reentry is not None:
                v = self.visitors[reentry]
                v.pending_reentry = True
                v.pre_existing = False
                self.track_to_visitor[key] = reentry
                self.gallery.upsert(reentry, obs.descriptor, obs.ts)
                self._update_staff(v, obs)
                return v, True, "reentry"
            vid = f"VIS_{uuid.uuid4().hex[:8]}"
            v = VisitorState(visitor_id=vid)
            self.visitors[vid] = v
            self.track_to_visitor[key] = vid
            self.gallery.upsert(vid, obs.descriptor, obs.ts)
            self._update_staff(v, obs)
            return v, True, "new"

        # seen first on a floor/billing camera with no active match ->
        # they were already inside before the clip window opened.
        vid = f"VIS_{uuid.uuid4().hex[:8]}"
        v = VisitorState(visitor_id=vid, inside=True, pre_existing=True)
        self.visitors[vid] = v
        self.track_to_visitor[key] = vid
        self.gallery.upsert(vid, obs.descriptor, obs.ts)
        self._update_staff(v, obs)
        return v, False, crossing

    def _update_staff(self, v: VisitorState, obs: Observation):
        zone, _ = self.zonemap.zone_at(obs.cam_id, obs.foot_pt)
        v.staff.observe(
            uniform=obs.uniform_score,
            back_office=(obs.role == "back_office"),
            zone=zone,
            ts=obs.ts,
        )

    # ---- main entry point -----------------------------------------------------
    def process(self, obs: Observation) -> None:
        v = self._resolve_visitor(obs)[0]
        v.last_seen_ts = obs.ts
        self.gallery.upsert(v.visitor_id, obs.descriptor, obs.ts)

        # back-office observations drive staff classification but emit no
        # customer events (it is not a customer zone).
        if obs.role == "back_office":
            return

        # --- entry/exit line crossing (entry camera only) ---
        if obs.role == "entry" and obs.cam_id in self.layout.entry_line:
            cfg = self.layout.entry_line[obs.cam_id]
            prev = v.last_foot.get(obs.cam_id)
            if prev is not None:
                direction = crossing_direction(cfg["line"], prev, obs.foot_pt,
                                                cfg.get("inside_is_below", True))
                if direction == "in" and not v.inside:
                    v.inside = True
                    self._emit(v, "REENTRY" if v.pending_reentry else "ENTRY", obs)
                    v.pending_reentry = False
                elif direction == "out" and v.inside:
                    self._close_zone(v, obs)
                    v.inside = False
                    self.gallery.mark_exit(v.visitor_id, obs.ts)
                    self._emit(v, "EXIT", obs)
            v.last_foot[obs.cam_id] = obs.foot_pt
            return

        v.last_foot[obs.cam_id] = obs.foot_pt

        # --- zone transitions on floor / billing cameras ---
        zone, sku_zone = self.zonemap.zone_at(obs.cam_id, obs.foot_pt)
        self._handle_zone(v, obs, zone, sku_zone)

    def _handle_zone(self, v: VisitorState, obs: Observation, zone, sku_zone):
        is_billing_zone = (obs.cam_id == self.layout.billing_camera and zone == self.layout.billing_zone)

        if zone == v.cur_zone and v.cur_zone_cam == obs.cam_id:
            # continued dwell -> emit ZONE_DWELL every dwell_emit_s
            if v.zone_enter_ts is not None and zone is not None:
                dwell = obs.ts - v.zone_enter_ts
                last = v.last_dwell_emit_ts or v.zone_enter_ts
                if obs.ts - last >= self.thr.dwell_emit_s:
                    v.last_dwell_emit_ts = obs.ts
                    self._emit(v, "ZONE_DWELL", obs, zone=zone, sku_zone=sku_zone,
                               dwell_ms=dwell * 1000)
            return

        # zone changed -> close previous, open new
        self._close_zone(v, obs)
        v.cur_zone = zone
        v.cur_zone_cam = obs.cam_id
        v.zone_enter_ts = obs.ts if zone else None
        v.last_dwell_emit_ts = None
        if zone is not None:
            self._emit(v, "ZONE_ENTER", obs, zone=zone, sku_zone=sku_zone)
            if is_billing_zone:
                self.billing_occupants.add(v.visitor_id)
                depth = len(self.billing_occupants)
                v.in_billing = True
                if depth > 1:
                    v.joined_queue = True
                    self._emit(v, "BILLING_QUEUE_JOIN", obs, zone=zone, sku_zone=sku_zone,
                               queue_depth=depth)

    def _close_zone(self, v: VisitorState, obs: Observation):
        if v.cur_zone is None:
            return
        was_billing = (v.cur_zone_cam == self.layout.billing_camera and v.cur_zone == self.layout.billing_zone)
        dwell_ms = (obs.ts - v.zone_enter_ts) * 1000 if v.zone_enter_ts else 0
        sku = None
        self._emit(v, "ZONE_EXIT", obs, zone=v.cur_zone, sku_zone=sku, dwell_ms=dwell_ms)
        if was_billing and v.visitor_id in self.billing_occupants:
            self.billing_occupants.discard(v.visitor_id)
            v.in_billing = False
            if v.joined_queue:
                # tentative; the API confirms abandonment by checking for a POS
                # transaction in the following window.
                self._emit(v, "BILLING_QUEUE_ABANDON", obs, zone=v.cur_zone,
                           queue_depth=len(self.billing_occupants))
                v.joined_queue = False
        v.cur_zone = None
        v.cur_zone_cam = None
        v.zone_enter_ts = None

    def tick(self, now: float, exit_timeout_s: float = 10.0) -> None:
        """Close sessions for visitors unseen on any camera for `exit_timeout_s`.

        Covers shoppers who leave through a camera gap rather than crossing the
        entry line — we still close the session so re-entry can be detected.
        """
        for v in list(self.visitors.values()):
            if v.inside and (now - v.last_seen_ts) > exit_timeout_s:
                fake = Observation(now, _iso(now), v.cur_zone_cam or self.layout.billing_camera or "CAM_3",
                                   "entry", -1, v.last_foot.get(v.cur_zone_cam or "", (0.5, 0.5)),
                                   0.5, np.zeros(1), 0.0)
                self._close_zone(v, fake)
                v.inside = False
                self.gallery.mark_exit(v.visitor_id, now)
                # only emit EXIT for visitors who had a real ENTRY (not pre-existing)
                if not v.pre_existing:
                    self._emit(v, "EXIT", fake)

    def finalize(self, now: float) -> None:
        self.tick(now, exit_timeout_s=0.0)


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone
    t = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"

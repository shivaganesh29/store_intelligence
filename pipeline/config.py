"""Pipeline configuration: store layout + tunable detection thresholds.

Everything that is store- or deployment-specific lives in store_layout.json or
environment variables — never hard-coded in the detection logic. This keeps the
pipeline reusable across the chain's 40 stores.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(os.environ.get("SI_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
LAYOUT_PATH = Path(os.environ.get("SI_LAYOUT", DATA_DIR / "store_layout.json"))


@dataclass
class Thresholds:
    # detection / tracking
    person_conf: float = float(os.environ.get("SI_PERSON_CONF", 0.25))
    frame_stride: int = int(os.environ.get("SI_FRAME_STRIDE", 3))  # process every Nth frame
    yolo_model: str = os.environ.get("SI_YOLO_MODEL", "yolov8n.pt")
    yolo_imgsz: int = int(os.environ.get("SI_YOLO_IMGSZ", 960))
    tracker_cfg: str = os.environ.get("SI_TRACKER", "bytetrack.yaml")

    # re-identification (appearance gallery)
    reid_match_dist: float = float(os.environ.get("SI_REID_DIST", 0.35))  # max Bhattacharyya dist to match
    reentry_window_s: float = float(os.environ.get("SI_REENTRY_WINDOW", 300))  # 5 min
    crosscam_window_s: float = float(os.environ.get("SI_CROSSCAM_WINDOW", 8))  # dedup overlap window

    # zone / session semantics (from the event catalogue)
    dwell_emit_s: float = 30.0          # ZONE_DWELL every 30s of continued dwell
    zone_min_present_s: float = 1.5     # ignore zone flickers shorter than this
    track_lost_grace_s: float = 2.0     # a track gone < grace is not yet an EXIT/ZONE_EXIT

    # staff heuristic
    staff_value_max: float = 70.0       # HSV V on torso below this => dark uniform candidate
    staff_sat_max: float = 80.0
    staff_zone_breadth: int = 4         # visiting >= this many distinct zones => staff-like
    staff_min_presence_s: float = 240.0 # present longer than typical shopper => staff-like

    # LIVE (RTSP) mode
    reorder_delay_s: float = float(os.environ.get("SI_REORDER_DELAY", 1.0))   # cross-camera watermark
    rtsp_reconnect_max_s: float = float(os.environ.get("SI_RTSP_RECONNECT_MAX", 30.0))
    stream_buffer_size: int = int(os.environ.get("SI_STREAM_BUFFER", 1))      # cv2 buffer => low latency
    live_frame_stride: int = int(os.environ.get("SI_LIVE_STRIDE", 2))         # process every Nth grabbed frame
    ingest_batch: int = int(os.environ.get("SI_PIPE_INGEST_BATCH", 50))


@dataclass
class CameraCfg:
    cam_id: str
    role: str
    clip: str
    fps: float
    clip_start_utc: str
    source: str | None = None   # rtsp://, http://, file path, or device index for LIVE mode

    def live_source(self) -> str | None:
        """Resolve the live source, env taking precedence over the layout.

        Order: env SI_RTSP_<CAM_ID>  >  layout "source"/"rtsp_url".
        Returns None if no live source is configured for this camera.
        """
        return os.environ.get(f"SI_RTSP_{self.cam_id}") or self.source


@dataclass
class StoreLayout:
    raw: dict
    store_id: str
    store_name: str
    timezone: str
    cameras: dict[str, CameraCfg]
    zones: dict[str, list[dict]]
    entry_line: dict[str, dict]
    billing_camera: str | None
    billing_zone: str | None
    staff_cfg: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | str = LAYOUT_PATH) -> "StoreLayout":
        return cls.load_from_dict(json.loads(Path(path).read_text()))

    @classmethod
    def load_from_dict(cls, raw: dict) -> "StoreLayout":
        cams = {
            cid: CameraCfg(
                cam_id=cid,
                role=c["role"],
                clip=c["clip"],
                fps=float(c.get("fps", 30.0)),
                clip_start_utc=c["clip_start_utc"],
                source=c.get("source") or c.get("rtsp_url"),
            )
            for cid, c in raw["cameras"].items()
        }
        bz = raw.get("billing_zone", {})
        return cls(
            raw=raw,
            store_id=raw["store_id"],
            store_name=raw.get("store_name", raw["store_id"]),
            timezone=raw.get("timezone", "UTC"),
            cameras=cams,
            zones=raw.get("zones", {}),
            entry_line=raw.get("entry_line", {}),
            billing_camera=bz.get("camera"),
            billing_zone=bz.get("zone_name"),
            staff_cfg=raw.get("staff", {}),
        )

    def role(self, cam_id: str) -> str:
        return self.cameras[cam_id].role

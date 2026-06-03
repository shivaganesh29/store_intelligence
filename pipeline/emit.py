"""Event schema + emission (JSONL sink and HTTP sink to the Intelligence API).

This is the contract between the detection pipeline (producer) and the
Intelligence API (consumer). It is intentionally a plain dataclass with no CV or
web deps so it can be imported anywhere. The API re-validates every field with
Pydantic on ingest — producer and consumer are decoupled.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

EVENT_TYPES = {
    "ENTRY", "EXIT", "ZONE_ENTER", "ZONE_EXIT", "ZONE_DWELL",
    "BILLING_QUEUE_JOIN", "BILLING_QUEUE_ABANDON", "REENTRY",
}


def clip_ts(clip_start_utc: str, frame_idx: int, fps: float) -> str:
    """ISO-8601 UTC timestamp for a frame, derived from clip start + offset."""
    start = datetime.strptime(clip_start_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    ts = start + timedelta(seconds=frame_idx / (fps or 30.0))
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def iso_from_epoch(epoch: float) -> str:
    """ISO-8601 UTC timestamp from a wall-clock epoch (used by LIVE/RTSP mode)."""
    t = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


@dataclass
class Event:
    store_id: str
    camera_id: str
    visitor_id: str
    event_type: str
    timestamp: str
    zone_id: str | None = None
    dwell_ms: int = 0
    is_staff: bool = False
    confidence: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def __post_init__(self) -> None:
        if self.event_type not in EVENT_TYPES:
            raise ValueError(f"unknown event_type {self.event_type!r}")
        self.metadata.setdefault("queue_depth", None)
        self.metadata.setdefault("sku_zone", None)
        self.metadata.setdefault("session_seq", None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class JsonlSink:
    """Append events to a .jsonl file (the canonical offline event stream)."""

    def __init__(self, path: str):
        self.path = path
        self._fh = open(path, "w", encoding="utf-8")
        self.count = 0

    def emit(self, ev: Event) -> None:
        self._fh.write(json.dumps(ev.to_dict()) + "\n")
        self.count += 1

    def close(self) -> None:
        self._fh.close()


class HttpSink:
    """Stream events to POST /events/ingest in batches (for live/simulated-live).

    Buffers up to `batch_size` then flushes. Network/requests import is lazy so
    the module stays dependency-light for offline runs.
    """

    def __init__(self, api_url: str, batch_size: int = 100, flush_interval_s: float = 1.0):
        import requests  # lazy

        self._requests = requests
        self.url = api_url.rstrip("/") + "/events/ingest"
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self._buf: list[dict] = []
        self._last_flush = 0.0
        self.count = 0

    def emit(self, ev: Event) -> None:
        self._buf.append(ev.to_dict())
        if len(self._buf) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        try:
            self._requests.post(self.url, json={"events": self._buf}, timeout=5)
            self.count += len(self._buf)
        except Exception as exc:  # never let a transient API hiccup kill detection
            print(f"[HttpSink] flush failed ({exc}); dropping {len(self._buf)} buffered events")
        finally:
            self._buf.clear()

    def close(self) -> None:
        self.flush()

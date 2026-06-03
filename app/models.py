"""Pydantic schemas — the API's validation boundary.

The producer (detection pipeline) is decoupled and untrusted: every ingested
event is re-validated here. Event mirrors the challenge's required output schema.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

EventType = Literal[
    "ENTRY", "EXIT", "ZONE_ENTER", "ZONE_EXIT", "ZONE_DWELL",
    "BILLING_QUEUE_JOIN", "BILLING_QUEUE_ABANDON", "REENTRY",
]


class EventMetadata(BaseModel):
    queue_depth: Optional[int] = None
    sku_zone: Optional[str] = None
    session_seq: Optional[int] = None


class Event(BaseModel):
    event_id: str = Field(..., min_length=1)
    store_id: str = Field(..., min_length=1)
    camera_id: Optional[str] = None
    visitor_id: str = Field(..., min_length=1)
    event_type: EventType
    timestamp: str
    zone_id: Optional[str] = None
    dwell_ms: int = 0
    is_staff: bool = False
    confidence: float = 1.0
    metadata: EventMetadata = Field(default_factory=EventMetadata)

    @field_validator("timestamp")
    @classmethod
    def _valid_ts(cls, v: str) -> str:
        parse_iso(v)  # raises ValueError if unparseable
        return v

    @field_validator("confidence")
    @classmethod
    def _conf_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("confidence must be in [0,1]")
        return v


class IngestRequest(BaseModel):
    events: list[dict[str, Any]] = Field(..., description="raw events; validated per-item so one bad event doesn't reject the batch")


class IngestItemError(BaseModel):
    index: int
    event_id: Optional[str] = None
    error: str


class IngestResponse(BaseModel):
    received: int
    stored: int
    duplicates: int
    rejected: int
    errors: list[IngestItemError] = []


# ---- analytics response models ----
class ZoneDwell(BaseModel):
    zone_id: str
    avg_dwell_ms: float
    visits: int


class MetricsResponse(BaseModel):
    store_id: str
    window_start: Optional[str]
    window_end: Optional[str]
    unique_visitors: int
    converted_visitors: int
    conversion_rate: float
    avg_dwell_per_zone: list[ZoneDwell]
    current_queue_depth: int
    abandonment_rate: float
    data_confidence: bool = True
    note: Optional[str] = None


class FunnelStage(BaseModel):
    stage: str
    sessions: int
    drop_off_pct: float


class FunnelResponse(BaseModel):
    store_id: str
    total_sessions: int
    stages: list[FunnelStage]


class HeatmapCell(BaseModel):
    zone_id: str
    visits: int
    avg_dwell_ms: float
    intensity: float  # 0..100


class HeatmapResponse(BaseModel):
    store_id: str
    cells: list[HeatmapCell]
    data_confidence: bool
    sessions_in_window: int


class Anomaly(BaseModel):
    type: str
    severity: Literal["INFO", "WARN", "CRITICAL"]
    detail: str
    suggested_action: str
    zone_id: Optional[str] = None


class AnomaliesResponse(BaseModel):
    store_id: str
    anomalies: list[Anomaly]


class StoreHealth(BaseModel):
    store_id: str
    last_event_ts: Optional[str]
    lag_seconds: Optional[float]
    stale_feed: bool


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded", "down"]
    db: str
    stores: list[StoreHealth]


class ErrorBody(BaseModel):
    error: str
    detail: Optional[str] = None
    trace_id: Optional[str] = None


# ---- helpers ----
def parse_iso(ts: str) -> datetime:
    """Parse the ISO-8601 UTC timestamps the pipeline emits (with/without ms)."""
    s = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_epoch(ts: str) -> float:
    return parse_iso(ts).timestamp()

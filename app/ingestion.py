"""Event ingest: validate -> dedupe -> store.

Contract (challenge): accept batches up to 500, idempotent by event_id, partial
success on malformed events (one bad apple must not reject the batch), structured
error response.

Validation is per-item: each event is run through the Pydantic `Event` model.
Valid events are inserted with INSERT OR IGNORE (idempotency lives in the DB's
PRIMARY KEY on event_id). Invalid events are collected into a structured error
list with their batch index — the response reports received/stored/duplicates/
rejected so the producer can reconcile.
"""
from __future__ import annotations

import time

from pydantic import ValidationError

from .core.config import settings
from .db import Database
from .models import Event, IngestItemError, IngestResponse, iso_epoch


def _to_row(ev: Event) -> dict:
    return {
        "event_id": ev.event_id,
        "store_id": ev.store_id,
        "camera_id": ev.camera_id,
        "visitor_id": ev.visitor_id,
        "event_type": ev.event_type,
        "ts": ev.timestamp,
        "ts_epoch": iso_epoch(ev.timestamp),
        "zone_id": ev.zone_id,
        "sku_zone": ev.metadata.sku_zone,
        "dwell_ms": ev.dwell_ms,
        "is_staff": 1 if ev.is_staff else 0,
        "confidence": ev.confidence,
        "queue_depth": ev.metadata.queue_depth,
        "session_seq": ev.metadata.session_seq,
        "ingested_at": time.time(),
    }


def ingest_batch(db: Database, raw_events: list[dict]) -> IngestResponse:
    if len(raw_events) > settings.ingest_max_batch:
        # Reject oversized batches loudly rather than silently truncating.
        raise ValueError(
            f"batch size {len(raw_events)} exceeds max {settings.ingest_max_batch}"
        )

    valid_rows: list[dict] = []
    seen_in_batch: set[str] = set()
    errors: list[IngestItemError] = []
    intra_batch_dups = 0

    for idx, raw in enumerate(raw_events):
        try:
            ev = Event.model_validate(raw)
        except ValidationError as exc:
            errors.append(IngestItemError(
                index=idx,
                event_id=raw.get("event_id") if isinstance(raw, dict) else None,
                error="; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()),
            ))
            continue
        if ev.event_id in seen_in_batch:
            # intra-batch duplicate: treat like a DB duplicate (idempotent)
            intra_batch_dups += 1
            continue
        seen_in_batch.add(ev.event_id)
        valid_rows.append(_to_row(ev))

    stored, db_duplicates = db.insert_events(valid_rows) if valid_rows else (0, 0)
    duplicates = db_duplicates + intra_batch_dups

    return IngestResponse(
        received=len(raw_events),
        stored=stored,
        duplicates=duplicates,
        rejected=len(errors),
        errors=errors,
    )

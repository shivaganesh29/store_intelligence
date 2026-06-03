"""POST /events/ingest."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..core.logging import set_log_field
from ..db import Database
from ..deps import db_dep
from ..ingestion import ingest_batch
from ..models import IngestRequest, IngestResponse

router = APIRouter(tags=["ingest"])


@router.post("/events/ingest", response_model=IngestResponse)
def ingest(req: IngestRequest, db: Database = Depends(db_dep)) -> IngestResponse:
    resp = ingest_batch(db, req.events)
    set_log_field(event_count=resp.received, stored=resp.stored, rejected=resp.rejected)
    return resp

"""GET /health and GET / (root info)."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..db import Database
from ..deps import db_dep
from ..health import compute_health
from ..models import HealthResponse

router = APIRouter(tags=["ops"])


@router.get("/health", response_model=HealthResponse)
def health(db: Database = Depends(db_dep)) -> HealthResponse:
    return compute_health(db)

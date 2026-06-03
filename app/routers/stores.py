"""GET /stores/{store_id}/{metrics,funnel,heatmap,anomalies}."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..anomalies import compute_anomalies
from ..db import Database
from ..deps import db_dep, pos_dep
from ..funnel import compute_funnel
from ..heatmap import compute_heatmap
from ..metrics import compute_metrics
from ..models import AnomaliesResponse, FunnelResponse, HeatmapResponse, MetricsResponse
from ..pos import PosStore

router = APIRouter(prefix="/stores", tags=["analytics"])


@router.get("/{store_id}/metrics", response_model=MetricsResponse)
def metrics(store_id: str, db: Database = Depends(db_dep), pos: PosStore = Depends(pos_dep)):
    return compute_metrics(db, pos, store_id)


@router.get("/{store_id}/funnel", response_model=FunnelResponse)
def funnel(store_id: str, db: Database = Depends(db_dep), pos: PosStore = Depends(pos_dep)):
    return compute_funnel(db, pos, store_id)


@router.get("/{store_id}/heatmap", response_model=HeatmapResponse)
def heatmap(store_id: str, db: Database = Depends(db_dep)):
    return compute_heatmap(db, store_id)


@router.get("/{store_id}/anomalies", response_model=AnomaliesResponse)
def anomalies(store_id: str, db: Database = Depends(db_dep), pos: PosStore = Depends(pos_dep)):
    return compute_anomalies(db, pos, store_id)

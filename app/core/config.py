"""Runtime settings, sourced from environment with sane defaults.

12-factor: every operational knob is an env var so the same image runs in dev,
CI, and prod without edits. Defaults make `docker compose up` work with zero
configuration.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent.parent


@dataclass(frozen=True)
class Settings:
    db_path: str = os.environ.get("SI_DB_PATH", str(BASE / "data" / "store_intelligence.db"))
    layout_path: str = os.environ.get("SI_LAYOUT", str(BASE / "data" / "store_layout.json"))
    pos_path: str = os.environ.get("SI_POS_PATH", str(BASE / "data" / "pos_transactions.csv"))

    # analytics windows / thresholds
    conversion_window_s: int = int(os.environ.get("SI_CONVERSION_WINDOW_S", 300))   # billing->purchase
    stale_feed_lag_s: int = int(os.environ.get("SI_STALE_FEED_LAG_S", 600))         # /health STALE_FEED
    dead_zone_s: int = int(os.environ.get("SI_DEAD_ZONE_S", 1800))                  # anomaly: no visits 30m
    low_confidence_min_sessions: int = int(os.environ.get("SI_LOWCONF_SESSIONS", 20))
    queue_spike_depth: int = int(os.environ.get("SI_QUEUE_SPIKE_DEPTH", 5))
    conversion_drop_ratio: float = float(os.environ.get("SI_CONVERSION_DROP_RATIO", 0.5))
    ingest_max_batch: int = int(os.environ.get("SI_INGEST_MAX_BATCH", 500))

    # ops
    force_db_down: bool = os.environ.get("SI_DB_FORCE_DOWN", "0") == "1"  # test the 503 path
    log_level: str = os.environ.get("SI_LOG_LEVEL", "INFO")


settings = Settings()

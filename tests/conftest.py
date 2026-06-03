# PROMPT: "Write pytest fixtures for a FastAPI app that uses a module-level
#   SQLite singleton and a POS singleton. I need an isolated in-memory DB per
#   test and a TestClient, plus a helper to build schema-valid events quickly."
# CHANGES MADE: Asked the assistant for the fixture skeleton, then hardened it:
#   reset BOTH singletons (db + pos) per test, seed POS deterministically, and
#   add an `ingest` helper + `make_event` factory so individual tests stay terse.
#   Also forced log level down to keep test output readable.
from __future__ import annotations

import itertools
import logging
import uuid

import pytest

logging.getLogger("store_intelligence").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

STORE = "ST1008"
_seq = itertools.count(1)


@pytest.fixture
def db():
    import app.db as db_mod
    return db_mod.reset_db_for_tests(":memory:")


@pytest.fixture
def pos():
    import app.pos as pos_mod
    return pos_mod.reset_pos_for_tests()


@pytest.fixture
def client(db, pos):
    from fastapi.testclient import TestClient
    from app.main import app
    return TestClient(app)


@pytest.fixture
def make_event():
    def _make(visitor_id, event_type, ts, *, store_id=STORE, zone_id=None, sku_zone=None,
              dwell_ms=0, is_staff=False, confidence=0.9, queue_depth=None, camera_id="CAM_2",
              event_id=None, session_seq=None):
        return {
            "event_id": event_id or f"ev_{uuid.uuid4().hex[:10]}_{next(_seq)}",
            "store_id": store_id, "camera_id": camera_id, "visitor_id": visitor_id,
            "event_type": event_type, "timestamp": ts, "zone_id": zone_id,
            "dwell_ms": dwell_ms, "is_staff": is_staff, "confidence": confidence,
            "metadata": {"queue_depth": queue_depth, "sku_zone": sku_zone, "session_seq": session_seq},
        }
    return _make


@pytest.fixture
def ingest(client):
    def _ingest(events):
        r = client.post("/events/ingest", json={"events": events})
        assert r.status_code == 200, r.text
        return r.json()
    return _ingest

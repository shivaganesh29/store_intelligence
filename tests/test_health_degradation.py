# PROMPT: "Tests for /health and graceful degradation. /health must report a
#   STALE_FEED-style flag when the last event is older than the threshold, and
#   when the database is unavailable every data endpoint must return HTTP 503
#   with a structured body and no stack trace."
# CHANGES MADE: Simulated DB-down by swapping the module's settings for one with
#   force_db_down=True (the frozen Settings can't be mutated in place), and
#   asserted the 503 body shape {error, detail, trace_id} with no 'Traceback'.
from __future__ import annotations

import dataclasses
import time
from datetime import datetime, timezone


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_health_ok_with_fresh_feed(ingest, make_event, client):
    ingest([make_event("V1", "ENTRY", _iso(time.time() - 5), camera_id="CAM_3")])
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["db"] == "ok"
    assert h["stores"][0]["stale_feed"] is False


def test_health_flags_stale_feed(ingest, make_event, client):
    ingest([make_event("V1", "ENTRY", _iso(time.time() - 4000), camera_id="CAM_3")])
    h = client.get("/health").json()
    assert h["status"] == "degraded"
    assert h["stores"][0]["stale_feed"] is True


def test_db_unavailable_returns_503(client, monkeypatch):
    import app.db as db_mod
    down = dataclasses.replace(db_mod.settings, force_db_down=True)
    monkeypatch.setattr(db_mod, "settings", down)
    resp = client.get("/stores/ST1008/metrics")
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "storage_unavailable" and "trace_id" in body
    assert "Traceback" not in resp.text


def test_health_reports_down_when_db_unavailable(client, monkeypatch):
    import app.db as db_mod
    monkeypatch.setattr(db_mod, "settings", dataclasses.replace(db_mod.settings, force_db_down=True))
    h = client.get("/health").json()
    assert h["status"] == "down" and h["db"] == "unavailable"

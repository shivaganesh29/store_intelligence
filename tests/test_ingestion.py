# PROMPT: "Generate pytest cases for an idempotent batch ingest endpoint. Cover:
#   happy path, idempotency on replay (event_id PK), partial success when one
#   event is malformed, intra-batch duplicates, oversized batch rejection, and
#   confidence-out-of-range rejection."
# CHANGES MADE: Kept the structure the assistant proposed but tightened the
#   assertions to the actual response contract (received/stored/duplicates/
#   rejected + structured errors[].index), and added the explicit max-batch=500
#   boundary test (501 -> 400) which it had omitted.
from __future__ import annotations

TS = "2026-04-10T14:40:00.000Z"


def test_ingest_happy_path(ingest, make_event):
    r = ingest([make_event("V1", "ENTRY", TS, event_id="a")])
    assert r == {"received": 1, "stored": 1, "duplicates": 0, "rejected": 0, "errors": []}


def test_ingest_is_idempotent_on_replay(ingest, make_event):
    batch = [make_event("V1", "ENTRY", TS, event_id="dup1")]
    first = ingest(batch)
    second = ingest(batch)
    assert first["stored"] == 1
    assert second["stored"] == 0 and second["duplicates"] == 1


def test_partial_success_on_malformed_event(ingest, make_event):
    good = make_event("V1", "ENTRY", TS, event_id="good")
    bad = {"event_id": "bad", "store_id": "ST1008", "event_type": "WAT", "timestamp": "nope"}
    r = ingest([good, bad])
    assert r["stored"] == 1 and r["rejected"] == 1
    assert r["errors"][0]["index"] == 1 and r["errors"][0]["event_id"] == "bad"


def test_intra_batch_duplicate_counted_once(ingest, make_event):
    e = make_event("V1", "ENTRY", TS, event_id="same")
    r = ingest([e, dict(e)])
    assert r["stored"] == 1 and r["duplicates"] == 1


def test_confidence_out_of_range_rejected(ingest, make_event):
    e = make_event("V1", "ENTRY", TS, confidence=1.7)
    r = ingest([e])
    assert r["stored"] == 0 and r["rejected"] == 1


def test_oversized_batch_returns_400(client, make_event):
    events = [make_event(f"V{i}", "ENTRY", TS) for i in range(501)]
    resp = client.post("/events/ingest", json={"events": events})
    assert resp.status_code == 400
    assert resp.json()["error"] == "bad_request"

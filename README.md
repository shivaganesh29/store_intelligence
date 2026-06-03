# Store Intelligence — Apex/Purplle Brigade Road

End-to-end offline-store analytics: **raw CCTV → detection pipeline → event stream → Intelligence API → live dashboard.** Built for the Brigade Road (Bangalore, store `ST1008`) footage and POS export.

```
 CCTV clips ──▶ pipeline/ (YOLOv8 + ByteTrack + appearance Re-ID)
                    │  emits behavioural events (JSONL and/or HTTP)
                    ▼
            POST /events/ingest ──▶ app/ (FastAPI + SQLite)
                    │  metrics · funnel · heatmap · anomalies · health
                    ▼
        /dashboard (web)  &  dashboard/live_dashboard.py (terminal)
```

The single business metric everything serves: **offline-store conversion rate = converted visitors ÷ unique visitors.**

---

## Quick start (5 commands)

```bash
# 1. bring the API up (acceptance gate: zero manual steps)
docker compose up -d --build

# 2. confirm it's healthy
curl -s localhost:8000/health | python -m json.tool

# 3. stream a realistic day of events in (simulated real time) and watch them land
docker compose --profile demo run --rm seed

# 4. open the live dashboard
open http://localhost:8000/dashboard         # or just visit it in a browser

# 5. query the North Star metric
curl -s localhost:8000/stores/ST1008/metrics | python -m json.tool
```

That's a fully working system. The detection pipeline (below) is the part that turns the actual video into those events.

---

## Running the detection pipeline against the clips

The CV stack is heavy, so it lives in its own image and is **not** on the `docker compose up` critical path. Two ways to run it:

**A. Docker (no local Python):**
```bash
export CLIPS_DIR="/abs/path/to/CCTV Footage"     # folder containing CAM 1.mp4 … CAM 5.mp4
docker compose up -d --build api
docker compose --profile detect run --rm pipeline   # detects, streams events to the API
```

**B. Local (one command):**
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r pipeline/requirements.txt
./pipeline/run.sh "/abs/path/to/CCTV Footage" data/events.jsonl http://localhost:8000
# quick smoke run (first 20s of each clip):
./pipeline/run.sh "/abs/path/to/CCTV Footage" data/events.jsonl http://localhost:8000 20
```

`run.sh` processes every camera, merges detections in global time order, and writes events to `data/events.jsonl` while streaming them to `POST /events/ingest`. Camera roles and zone polygons live in [`data/store_layout.json`](data/store_layout.json) — calibrated from one sample frame per camera, tunable without touching code.

### Production live mode — direct RTSP from store cameras

`pipeline/live.py` ingests real camera streams in real time (not batch): N camera reader threads decode + detect + track their own RTSP feed and push **wall-clock-stamped** observations into a shared **reorder buffer**; one consumer drains it in global time order through a **single shared `SessionManager`**, so cross-camera dedup and re-entry work live. It auto-reconnects with exponential backoff and stays near-live (cv2 buffer size 1 + frame-stride).

```bash
# point each camera at its stream (env wins over the layout's "rtsp_url"):
export SI_RTSP_CAM_3="rtsp://user:pass@10.0.0.21:554/Streaming/Channels/101"
export SI_RTSP_CAM_2="rtsp://user:pass@10.0.0.22:554/Streaming/Channels/101"
export SI_RTSP_CAM_5="rtsp://user:pass@10.0.0.25:554/Streaming/Channels/101"
python -m pipeline.live --api http://localhost:8000 --cameras CAM_3 CAM_2 CAM_5
# or:  ./pipeline/run_live.sh http://localhost:8000 CAM_3 CAM_2 CAM_5
# or containerised:  docker compose --profile live up live   (URLs from a .env file)
```

No cameras to hand? **Simulate** live from the recorded clips (treats each file as a live feed, wall-clock stamped):
```bash
python -m pipeline.live --simulate --clips-dir "$CLIPS" --api http://localhost:8000 --cameras CAM_2 CAM_5
```

Batch (`detect.py`, replayable, deterministic timestamps) vs live (`live.py`, real-time, wall-clock) share the **same** detection/session/emit code — only the source and the clock differ.

---

## Watch the cameras live (annotated detection + dashboard)

See detection happen on the actual clips — boxes with visitor IDs/confidence, staff in orange, zone overlays, the entry/exit line — beside the live metrics:

```bash
. .venv/bin/activate
pip install -r pipeline/requirements.txt            # CV stack (YOLO/opencv), if not already
python -m scripts.live_camera --camera CAM_2 --api http://localhost:8010 --serve --loop
# then open http://localhost:8090/   (camera feed left, live dashboard right)
```

Pick the camera to highlight different behaviour: `CAM_3` (entry — shows ENTRY/EXIT line crossings), `CAM_2` (busy makeup floor), `CAM_5` (billing queue). Add `--save out.mp4` to also write an annotated video file. Must run as a module (`python -m scripts.live_camera`) so the `pipeline` package resolves.

## API surface

| Endpoint | Returns |
|---|---|
| `POST /events/ingest` | Batch ingest (≤500), idempotent by `event_id`, partial success with structured errors |
| `GET /stores/{id}/metrics` | Unique visitors, conversion rate, dwell/zone, queue depth, abandonment |
| `GET /stores/{id}/funnel` | Entry → Zone Visit → Billing Queue → Purchase (session-based, drop-off %) |
| `GET /stores/{id}/heatmap` | Per-zone visit frequency + dwell, normalised 0–100 |
| `GET /stores/{id}/anomalies` | `BILLING_QUEUE_SPIKE` / `CONVERSION_DROP` / `DEAD_ZONE` with severity + suggested action |
| `GET /health` | DB status + per-store feed freshness (`STALE_FEED` if >10 min lag) |
| `GET /dashboard` | Live web dashboard (auto-refresh) |
| `GET /docs` | OpenAPI / Swagger |

## Tests

```bash
. .venv/bin/activate
pip install -r app/requirements.txt
python -m pytest          # 35 tests, ~77% statement coverage (gate: >70%)
```
Each test file opens with a `# PROMPT:` / `# CHANGES MADE:` block documenting the AI assist (Part D).

## Data preparation (already committed, scripts provided)

```bash
python scripts/prepare_pos.py data/pos_raw_brigade_2026-04-10.csv --out data/pos_transactions.csv --store-id ST1008
python scripts/generate_sample_events.py     # synthetic demo stream aligned to the real POS day
```
The raw POS export is the real Purplle line-item file; `prepare_pos.py` collapses it to basket-level transactions used for conversion correlation. `sample_events.jsonl` is **synthetic** (clearly labelled) — see [docs/DESIGN.md](docs/DESIGN.md#sample-data).

## Layout

```
pipeline/   detect.py (batch) · live.py (RTSP) · session.py · reid.py · staff.py · zones.py · geometry.py · frames.py · emit.py · run.sh · run_live.sh
app/        main.py · ingestion.py · metrics.py · funnel.py · heatmap.py · anomalies.py · health.py · pos.py · db.py · models.py
dashboard/  web/index.html (served at /dashboard) · live_dashboard.py (terminal)
scripts/    prepare_pos.py · generate_sample_events.py · replay_events.py
tests/      pytest suite with prompt blocks
docs/       DESIGN.md · CHOICES.md
```

See **[docs/DESIGN.md](docs/DESIGN.md)** for architecture and AI-assisted decisions, **[docs/CHOICES.md](docs/CHOICES.md)** for the three key trade-offs, and **[docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md)** for the full module-by-module technical reference (every component, every decision, failure modes, and interview-prep Q&A).

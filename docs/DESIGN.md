# DESIGN

## The problem, restated

The chain can see everything online and nothing offline. This system closes that gap for one physical store by turning CCTV into the same metric the e-commerce team already lives by: **conversion rate**. Every design choice was judged against one question — *does this make the conversion number more accurate, or more useful?*

## What the data actually is

Before writing a line of pipeline code I inspected the footage and the exports, because the generic brief and the real dataset differ:

- **5 cameras, ~2.3 min each, 1080p**, with a burned-in timestamp overlay reading `10/04/2026 ~20:10 IST`. Sampling one frame per camera told me the topology: **CAM 1 & 2** are main-floor (skincare wall / makeup wall), **CAM 3** is the entry threshold (glass door + "purplle" standee), **CAM 4** is the back office/stockroom, **CAM 5** is the billing counter. Those roles are config, not code ([`data/store_layout.json`](../data/store_layout.json)).
- **Staff wear black tops** — visible behind the counter on CAM 5. That observation became one of three staff-classification signals.
- The **POS export is the real Purplle line-item file** for the same day (store `ST1008`, 24 baskets, ₹149–₹8243). `scripts/prepare_pos.py` collapses line items → basket-level transactions for time-window conversion correlation.

## Pipeline architecture (detection → events)

Per camera I run **YOLOv8 person detection + ByteTrack** (ultralytics built-in) for stable per-camera track IDs. Each tracked box becomes an `Observation` carrying a foot-point (bottom-centre, in normalised coords so polygons are resolution-independent), a YOLO confidence, an **appearance descriptor** (coarse HSV torso histogram), and a **dark-uniform score**.

The key decision: **all cameras are merged into one stream ordered by absolute time** and replayed through a single `SessionManager`. Working in true time order is what makes cross-camera dedup and re-entry correct — the same shopper appearing on the entry camera then the floor camera is resolved to one `visitor_id` because the appearance gallery is consulted in the order things actually happened. The state machine emits the full event catalogue (ENTRY/EXIT/ZONE_*/BILLING_*/REENTRY) with a per-session `session_seq`.

**Edge cases, handled explicitly** (not ignored): group entry → ByteTrack gives each person a track, each crossing the entry line emits its own ENTRY (3 people = 3 ENTRYs); staff → sticky `is_staff` flag from uniform + back-office presence + zone-breadth, excluded from every customer metric; re-entry → exited-gallery match within 5 min emits REENTRY, not a second ENTRY; partial occlusion → confidence is carried through, never silently dropped; camera overlap → appearance dedup prevents double-counting; empty periods → zero-traffic returns valid zeroes.

## Batch vs live (RTSP) — same brain, two clocks

The pipeline runs in two modes that share **all** the detection/identity/emit code and
differ only in *source* and *clock*:

- **Batch** (`pipeline/detect.py`) — reads recorded clips, stamps events from
  `clip_start + frame/fps` (deterministic, replayable), collects every observation, sorts
  by time, and replays them through the `SessionManager`. This is what you reprocess a
  clip with; same input ⇒ same dedupable events.
- **Live** (`pipeline/live.py`) — ingests store cameras **directly over RTSP** in real
  time. Each camera is a reader thread that decodes + detects + tracks its own stream and
  pushes **wall-clock-stamped** observations into a shared **reorder buffer**; a single
  consumer drains the buffer in global time order through **one shared `SessionManager`**,
  so cross-camera dedup and re-entry behave exactly as in batch. Production concerns are
  first-class: per-camera YOLO instances (independent ByteTrack state), a watermark reorder
  buffer that absorbs inter-camera skew (default 1 s), RTSP auto-reconnect with exponential
  backoff, cv2 buffer-size-1 + frame-stride to stay near-live, and batched ingest that
  drops on an API blip rather than stalling detection. Sources come from `SI_RTSP_<CAM_ID>`
  env or `rtsp_url` in the layout; `--simulate` treats the recorded clips as live cameras
  for a demo without an RTSP server.

The fact that both modes feed the *identical* `SessionManager` is the design payoff:
identity, staff, zone, and queue logic are written once and proven once.

## API architecture (events → intelligence)

FastAPI over **SQLite**. Ingest validates every event with Pydantic (the producer is untrusted), dedupes via `INSERT OR IGNORE` on the `event_id` primary key (idempotency for free), and reports `received/stored/duplicates/rejected` with structured per-item errors. Analytics are computed **live on every request** over the store's current operating day — never cached. The **session (one `visitor_id`) is the unit** everywhere, so re-entries never inflate the funnel. Conversion is POS-correlated by *time window + store* exactly as specified: a billing-zone visit within 5 min before a transaction converts that visitor, one transaction per visit.

Production-readiness is first-class: structured JSON access logs (`trace_id`, `store_id`, `endpoint`, `latency_ms`, `status_code`, `event_count`), graceful degradation (DB down → HTTP 503 with a structured body, never a stack trace), a `/health` an on-call engineer can trust, and a containerised `docker compose up` with zero manual steps.

## Live dashboard

Both a **web dashboard** served by the API at `/dashboard` (auto-refreshing KPIs, funnel bars, heatmap, anomalies, feed freshness) and a **rich terminal dashboard**. Running `scripts/replay_events.py` (or the live pipeline with `--api`) makes the numbers move in real time, proving the pipeline → API → dashboard path is genuinely connected.

## Sample data

The clips are only ~2.3 min and sit at 20:10 IST, so they emit **real but sparse** events with no POS-correlated purchase inside that tiny window. To exercise the full analytics surface I added `scripts/generate_sample_events.py`, which synthesises a realistic day of events for `ST1008` **aligned to the actual POS transaction times** (so conversion is real, not hand-set), plus deliberate group entries, re-entries, staff, an abandonment cohort, and a live queue spike. It is clearly labelled synthetic; the API computes every number from whatever is ingested — nothing is hard-coded.

## AI-Assisted Decisions

I used Claude and ChatGPT throughout; the interesting cases are where I **overrode** them.

1. **Re-ID approach.** The assistant's first instinct was to reach for OSNet/torchreid embeddings. I pushed back: the footage is *face-blurred* and clips are 2.3 min, so a deep Re-ID model is heavy and adds little — there are no faces to exploit and no long gallery to justify it. I chose a coarse HSV torso histogram with Bhattacharyya distance, kept the descriptor **pluggable** so OSNet can drop in later, and documented the trade-off. The AI agreed once I framed it as cross-camera dedup + short-window re-entry rather than open-world Re-ID.

2. **Where abandonment is decided.** The AI proposed the pipeline emit `BILLING_QUEUE_ABANDON` definitively. I disagreed — the pipeline cannot see POS, and "left the queue" ≠ "didn't buy". I split it: the pipeline emits a *tentative* abandon on billing-zone exit, and the **API confirms** abandonment by checking for a following POS transaction. This keeps the detector honest and the business logic where the data lives.

3. **Storage engine.** The assistant suggested Postgres for "production-readiness." I overrode it for SQLite: one store per node, append-then-aggregate access, and `INSERT OR IGNORE` gives idempotency with zero ops. All DB access is funnelled through `app/db.py`, so the Postgres swap is a connection string when scale demands it. I'd change this decision the moment we centralise all 40 stores into one analytics node (see CHOICES.md).

Smaller assists: the AI drafted the FastAPI exception-handler boilerplate and the rich-table layout, which I kept; it suggested averaging dwell over all zone events, which I corrected (ZONE_ENTER carries `dwell_ms=0` and was halving the average).

# Store Intelligence — Full Technical Implementation Reference

This is the deep-dive companion to README.md / DESIGN.md / CHOICES.md. It explains
**every component, every decision, and every failure mode** so you can defend any
line in the follow-up interview. Read top to bottom once; after that it's a lookup.

> Mental model in one sentence: *we turn pixels into a stream of per-visitor
> behavioural events, store them idempotently, and aggregate them on read into the
> one number the business cares about — offline conversion rate.*

---

## 0. Table of contents

1. System overview & data flow
2. The input data (what we got, what we measured, what we derived)
3. The event schema (the contract between the two halves)
4. Part A — Detection pipeline, module by module
5. The four hard algorithms, explained in depth
6. Part B — Intelligence API, module by module
7. Part C — Production readiness
8. Part E — Dashboards & the live camera viewer
9. Every design decision (option → why)
10. Failure modes & how each is handled
11. Bugs found & fixed during build (ownership)
12. Interview prep — the questions they'll ask and how to answer
13. Known limitations & what I'd do next

---

## 1. System overview & data flow

```
 5 CCTV clips (1080p, ~2.3 min each, timestamp overlay 10/04/2026 20:10 IST)
        │
        │  pipeline/detect.py  — per camera: YOLOv8 person detection + ByteTrack
        │                        each tracked box → Observation(foot_pt, descriptor, uniform_score, conf)
        ▼
  merge ALL cameras into ONE stream ordered by absolute time
        │
        │  pipeline/session.py — SessionManager replays observations in time order:
        │                        resolves visitor identity (cross-cam dedup + re-entry),
        │                        runs a per-visitor state machine, emits behavioural events
        ▼
  Event stream (JSONL on disk and/or HTTP to the API)
        │
        │  POST /events/ingest — validate (Pydantic) → dedupe (event_id PK) → store (SQLite)
        ▼
  app/ — compute-on-read analytics:
        /metrics  /funnel  /heatmap  /anomalies  /health
        │
        ▼
  Dashboards (web at /dashboard, terminal, live annotated camera viewer)
```

**Two processes, decoupled on purpose.** The detection pipeline (heavy CV deps) is a
*producer*; the API (lean, no CV) is a *consumer*. They share only the JSON event
schema. The API re-validates everything — it never trusts the producer. This means
the pipeline could be rewritten in Go or run on edge devices per store, and the API
wouldn't change.

**The pipeline runs in two interchangeable modes**, sharing all detection/identity/emit
code and differing only in *source* and *clock*:
- **Batch** (`pipeline/detect.py`) — recorded clips, clip-relative timestamps, collect →
  sort → replay. Deterministic and reprocessable.
- **Live** (`pipeline/live.py`) — direct **RTSP** from store cameras, wall-clock
  timestamps, N reader threads → reorder buffer → one shared `SessionManager`. Production
  concerns (reconnect, ordering, backpressure) handled (see §4.10). `--simulate` replays
  the clips as if they were live cameras.

---

## 2. The input data — what we got and what we derived

I inspected the real files before writing code; the generic brief and the actual
dataset differ, and those differences drove the implementation.

### 2.1 The clips
- **5 cameras, 1920×1080, ~2.3 min each.** CAM 1–3 are 29.97 fps, CAM 4–5 are 25 fps
  (read with `ffprobe`; that's why `fps` is per-camera in `store_layout.json`).
- **Burned-in timestamp overlay** reads `10/04/2026 ~20:10 IST`. That single fact let
  me anchor `clip_start_utc` per camera (IST = UTC+5:30 → ~14:40 UTC) so emitted event
  timestamps line up with the POS export for the same day.
- **Faces are blurred** (anonymisation). This is *why* I did not use a face- or
  deep-appearance Re-ID model — there's no facial signal to exploit.
- **Camera roles**, assigned by looking at one frame each:
  | Camera | Role | What it sees |
  |---|---|---|
  | CAM_1 | `main_floor` | left skincare wall (The Face Shop, Good Vibes) |
  | CAM_2 | `main_floor` | makeup wall (Lakme, Faces Canada, Maybelline), PMU |
  | CAM_3 | `entry` | glass door + "purplle" standee — the threshold |
  | CAM_4 | `back_office` | stockroom (boxes, water dispenser) — staff-only |
  | CAM_5 | `billing` | cash counter + Accessories LED panel |
- **Staff wear black tops** (visible behind the counter). This became one of three
  staff-classification signals.

### 2.2 The POS export
- The real Purplle line-item file: 101 rows, 24 baskets, store `ST1008`, 10-Apr-2026,
  baskets ₹149–₹8243, times 12:15–21:40 IST.
- `scripts/prepare_pos.py` collapses line items → one row per basket (`store_id,
  transaction_id, timestamp(UTC), basket_value_inr`). A "transaction" = a checkout, so
  we group by `order_id` and sum `total_amount`; `order_time` (IST) → UTC.

### 2.3 The store layout
- The `.xlsx` is essentially a floor-plan image. I extracted it, read off the zones,
  and encoded them in `data/store_layout.json` as **normalised (0–1) polygons** per
  camera, plus an **entry line** for CAM_3 and the **billing zone** (CAM_5 /
  CASH_COUNTER). Normalised coords = resolution-independent and reusable across stores.

### 2.4 The honesty note on the clips vs POS
The clips are only ~2.3 min at ~20:10 IST; the nearest POS baskets are 20:24 and 20:55
— *outside* that tiny window. So running detection on the live clips yields **real but
sparse** events with no POS-correlated purchase. Rather than fudge timestamps, I kept
them honest and added `scripts/generate_sample_events.py` — a **synthetic** day of
events aligned to the *real* POS times — to exercise and demo the full analytics
surface. Everything is computed from ingested data; nothing is hard-coded. (This is the
exact thing the integrity check looks for.)

---

## 3. The event schema (the contract)

Defined as a dataclass in `pipeline/emit.py` (producer side) and re-validated by the
Pydantic `Event` in `app/models.py` (consumer side). One emitted event:

```json
{
  "event_id":   "uuid-v4",              // globally unique → idempotency key
  "store_id":   "ST1008",
  "camera_id":  "CAM_5",
  "visitor_id": "VIS_6e4cd40c",         // Re-ID token, stable per visit session
  "event_type": "ZONE_ENTER",           // see catalogue below
  "timestamp":  "2026-04-10T14:41:00.200Z", // ISO-8601 UTC, from clip_start + frame/fps
  "zone_id":    "CASH_COUNTER",          // null for ENTRY/EXIT/REENTRY
  "dwell_ms":   8400,                    // 0 for instantaneous events
  "is_staff":   false,                   // model decides; excluded from customer metrics
  "confidence": 0.91,                    // YOLO detection confidence; NOT suppressed
  "metadata": {
    "queue_depth":  2,                   // populated for BILLING_QUEUE_JOIN
    "sku_zone":     "BILLING",           // zone's sku label from the layout
    "session_seq":  5                    // ordinal of this event within the visit
  }
}
```

**Event type catalogue** and the exact emit rule (in `session.py`):

| Type | Emitted when |
|---|---|
| `ENTRY` | foot-point crosses the entry line inbound, visitor not already inside |
| `EXIT` | crosses outbound while inside; also on session timeout (tick) |
| `REENTRY` | a re-entry match in the exited gallery, then an inbound crossing |
| `ZONE_ENTER` | foot-point enters a named zone polygon (different from current) |
| `ZONE_EXIT` | leaves the current zone (carries the dwell of that visit) |
| `ZONE_DWELL` | every 30 s of *continued* presence in the same zone |
| `BILLING_QUEUE_JOIN` | enters billing zone while ≥1 other is already there (`queue_depth>1`) |
| `BILLING_QUEUE_ABANDON` | leaves billing after having joined (tentative; API confirms via POS) |

Why these fields: `event_id` + absolute `timestamp` make ingest idempotent and replayable;
`session_seq` orders events within a visit without relying on ms-tie timestamps at 15 fps;
`confidence` is carried (never dropped) so the API can flag low-confidence rather than
silently lose detections; `metadata` is a small typed bag, not raw bounding boxes —
all spatial reasoning stays in the pipeline.

---

## 4. Part A — Detection pipeline, module by module

Directory `pipeline/`. Heavy CV imports (`cv2`, `ultralytics`, `torch`) are **local to
functions**, so the pure-logic modules import cleanly in CI without the CV stack — that's
why ~all of `session.py`, `geometry.py`, `zones.py`, `reid.py`, `staff.py` are unit-tested
on their own.

### 4.1 `config.py` — all tunables in one place
- `Thresholds` dataclass: every knob, each overridable by an env var
  (`SI_PERSON_CONF`, `SI_FRAME_STRIDE`, `SI_YOLO_MODEL`, `SI_REID_DIST`,
  `SI_REENTRY_WINDOW`, …). Key defaults: `person_conf=0.25`, `frame_stride=3`,
  `yolo_model=yolov8n.pt`, `yolo_imgsz=960`, `tracker=bytetrack.yaml`,
  `reid_match_dist=0.35`, `reentry_window_s=300`, `dwell_emit_s=30`,
  `staff_value_max=70`, `staff_sat_max=80`, `staff_zone_breadth=4`,
  `staff_min_presence_s=240`.
- `StoreLayout` / `CameraCfg`: parsed from `store_layout.json` via `load()` /
  `load_from_dict()` (the dict form exists so tests build a layout without touching disk).
- **Why:** nothing store-specific or magic-number-y is hard-coded in logic. The same
  image runs all 40 stores by swapping the layout JSON and env.

### 4.2 `geometry.py` — pure math, no CV
- `foot_point(bbox, w, h)` → bottom-centre of the box, normalised. **Why the foot, not
  the centre:** the point where a person meets the floor is the right anchor for "which
  zone are they standing in"; the box centre drifts when people raise arms or are
  occluded at the top.
- `point_in_polygon(pt, poly)` → ray-casting test. Standard, allocation-free, works for
  convex and concave zones.
- `crossing_direction(line, prev, curr, inside_is_below)` → `'in' | 'out' | None`. Uses
  the **sign of the cross-product** (`_side`) on the previous vs current foot point: if
  the sign flips, the segment crossed the line; the y-delta + `inside_is_below`
  disambiguates inbound vs outbound. **Why this design:** counting "across a line" is far
  more robust than "inside a doorway box", which double-fires as people loiter at the
  threshold.

### 4.3 `zones.py` — point → zone name
- `ZoneMap.zone_at(cam_id, foot_pt)` returns the first polygon containing the foot point
  → `(zone_name, sku_zone)`. First-match (polygons don't overlap in our layout).

### 4.4 `reid.py` — appearance identity (the cheap, explainable Re-ID)
- `torso_descriptor(hsv_crop)` → a normalised **8×4×4 HSV histogram** of the
  upper-central torso band (shoulders/chest, the most stable region of a standing
  person). Coarse bins so small pose/lighting changes don't move the descriptor.
- `bhattacharyya(a, b)` → histogram distance in [0,1], 0 = identical.
- `ReIDGallery`:
  - `match_active(desc)` — nearest **currently-in-store** visitor within `match_dist`.
    Used for **cross-camera dedup** (same shopper on entry cam then floor cam = one id).
  - `match_reentry(desc, ts)` — nearest **exited** visitor within `reentry_window_s`.
    Used to emit REENTRY instead of a second ENTRY.
  - `upsert` — EMA update (`0.7*old + 0.3*new`) so the descriptor stays fresh without
    drifting; `mark_exit` flips a visitor to the exited gallery with an `exit_ts`.
- **Why not OSNet/torchreid:** faces are blurred and clips are 2.3 min — a deep
  embedder buys little and costs a model to host. The descriptor function is **pluggable**:
  swap in OSNet and the gallery logic is unchanged. (This is decision #1 in CHOICES.md.)

### 4.5 `staff.py` — staff vs customer (three weak signals → one score)

**Important framing:** YOLO does **not** classify staff. YOLO only emits "person"
boxes and ByteTrack tracks them. Staff-vs-visitor is a separate **rule-based scorer**
(`pipeline/staff.py`), chosen deliberately over a trained classifier because the
dataset has **no staff/customer labels** to train on and faces are blurred (no
biometric route). A transparent, tunable rule also lets me defend every term in the
interview.

**The three independent signals** (no single one is trusted):

1. **Uniform colour (strongest cue).** Staff here wear **black tops** (seen behind the
   counter on CAM_5). `uniform_darkness_score()` crops the **torso band** (upper-central
   part of the box) and measures the fraction of pixels that are dark *and* not colourful,
   working in **HSV** (not RGB):
   - `V (Value/brightness) ≤ staff_value_max (70)` → the pixel is dark
   - `S (Saturation/colourfulness) ≤ staff_sat_max (80)` → near-grey/black, not a saturated colour
   So a black uniform scores high; a bright (e.g. yellow) shirt scores ~0. Thresholds live
   in `store_layout.json`/config, tunable per store.
2. **Back-office presence (hard override).** Anyone detected on **CAM_4 (stockroom)** is
   staff — customers don't go there. `in_back_office ⇒ score = 1.0` immediately.
3. **Behaviour.** Staff circulate through many zones and stay much longer than shoppers,
   so the score adds weight for visiting ≥ `staff_zone_breadth` (4) distinct zones or being
   present ≥ `staff_min_presence_s` (240 s).

**Combining them** (`StaffEvidence.score()`):
```python
if forced_staff or in_back_office:
    return 1.0
score  = 0.55 * min(1, uniform_hits / 0.5)   # uniform weighted most
score += 0.30 if len(zones_seen) >= 4 else 0
score += 0.25 if presence_seconds >= 240 else 0
is_staff = score >= 0.5
```
Read it as: **a clearly dark uniform alone already crosses 0.5 → staff**; a customer in
dark clothing who only browses one zone briefly won't (partial uniform, no behaviour
bonus). Back-office and uniform do most of the work; behaviour is the tie-breaker.

**Data flow through the system:**
1. `detect.py` computes `uniform_score` per detection → onto the `Observation`.
2. `session.py → _update_staff()` calls `StaffEvidence.observe(uniform, back_office=
   role=='back_office', zone, ts)` — evidence accumulates **across the whole visit**, not
   per frame.
3. At emit time, `is_staff = evidence.is_staff(...)` is stamped on every event.
4. **Sticky exclusion:** `app/queries.py → customer_visitor_ids` drops a visitor if **any
   one** of their events has `is_staff=1`, so a single confident staff frame removes them
   from *every* customer metric (unique visitors, conversion, funnel, heatmap). This is why
   the live CAM_2 demo draws people in black at the counter as orange STAFF boxes and the
   customer on the left as green.

**Staff-specific failure modes & upgrade path:**
- A **customer dressed all in black** who lingers and wanders can be mis-flagged (uniform +
  behaviour both fire) — needs multiple cues, and the threshold is tunable.
- A **staffer in non-uniform** (manager in colour) relies on the back-office/behaviour cues
  instead of uniform.
- **Upgrade:** a small VLM prompt on a torso crop ("is this person in a store uniform /
  holding a scanner?") cached per visitor, or a lightweight uniform-colour classifier
  trained once on a few labelled crops — both drop in behind the same `StaffEvidence`
  interface without touching the rest of the pipeline.

- **Why three signals, not one:** any single cue is weak (a customer might wear black, a
  staffer might stand still). Combining uniform + behaviour + location degrades gracefully
  — the "don't fail silently" requirement.

### 4.6 `emit.py` — schema + sinks
- `clip_ts(clip_start_utc, frame_idx, fps)` derives the ISO-8601 UTC timestamp from clip
  start + frame offset (this is what makes events replayable and POS-correlatable).
- `Event` dataclass with `__post_init__` validation (rejects unknown types, fills
  metadata defaults, generates a uuid `event_id`).
- `JsonlSink` (offline canonical stream) and `HttpSink` (batched POST to the API, lazy
  `requests` import, never lets an API hiccup kill detection — it logs and drops the
  buffer).

### 4.7 `session.py` — the heart: observations → events
`SessionManager` holds: the Re-ID gallery, `track_to_visitor` map ((cam, track_id) →
visitor_id), per-visitor `VisitorState`, the set of current billing occupants, and the
emit callback.

Per observation, `process()`:
1. **Resolve identity** (`_resolve_visitor`):
   - Known `(cam, track_id)` → reuse its visitor.
   - New track, `match_active` hit → same person from another camera (cross-cam dedup).
   - New track on the **entry** camera → `match_reentry`? yes → mark `pending_reentry`,
     reuse id; no → brand-new visitor id.
   - New track on a **floor/billing** camera with no active match → a **pre-existing**
     visitor (already inside before the clip began); no ENTRY is fabricated.
2. **Update staff evidence** for that visitor.
3. **Back-office** observations update staff classification but emit no customer events.
4. **Entry camera**: compute `crossing_direction` from the visitor's last foot point;
   inbound + not inside → emit `ENTRY` (or `REENTRY` if `pending_reentry`); outbound +
   inside → close the open zone, mark exit in the gallery, emit `EXIT`.
5. **Floor/billing**: `_handle_zone` compares the current zone to the visitor's current
   zone → emits `ZONE_EXIT` (old) + `ZONE_ENTER` (new), tracks `zone_enter_ts` for dwell,
   emits `ZONE_DWELL` every 30 s of continued presence. Entering the billing zone while
   `len(billing_occupants) > 1` emits `BILLING_QUEUE_JOIN` with `queue_depth`. Leaving
   billing after joining emits a tentative `BILLING_QUEUE_ABANDON`.
6. `tick(now)` closes sessions for visitors unseen on **any** camera for >10 s (covers
   people who leave through a camera gap), marking them exited so re-entry can match.

**Why replay in global time order:** identity decisions (dedup, re-entry) only make sense
if events are processed in the order they physically happened. `detect.py` therefore
collects all observations across cameras and **sorts by absolute timestamp** before
feeding them in.

### 4.8 `detect.py` — orchestration (batch)
- For each camera: `model.track(source=clip, stream=True, persist=True,
  tracker='bytetrack.yaml', classes=[0], conf=…)` yields per-frame tracked boxes.
  `frame_stride` skips frames for speed. For each kept box → build an `Observation`
  (foot point, torso descriptor, uniform score, confidence) with an absolute timestamp.
- Sort all observations by time → replay through `SessionManager` → emit to the JSONL
  and/or HTTP sinks. `run.sh` is the one-command wrapper.
- **Batch-only by construction:** it collects *all* observations before sorting, so it
  cannot drive an unbounded live stream — that's what `live.py` (§4.10) is for.
- **Why ByteTrack:** ships inside ultralytics, associates by IoU + motion (no extra
  embedding model to host), and keeps **low-confidence boxes in association** — which is
  exactly how it survives the partial-occlusion billing scene. (Decision #1, CHOICES.md.)

### 4.9 `annotate.py` + `scripts/live_camera.py` — the visual proof
Live viewer: runs detection per frame, but **draws overlays on every output frame** from a
persisted `tracks` cache (last box per track id, kept 0.6 s) so boxes don't flicker
between detection frames or across momentary misses. Streams MJPEG + serves a combined
page (camera left, dashboard right) and feeds events to the API as it goes. Colours:
green = customer, orange = staff, grey = low-confidence; blue = zones, red = entry line.
(This is a single-camera *demo* viewer; production multi-camera ingest is `live.py` below.)

### 4.10 `live.py` + `frames.py` — production RTSP ingest
The production path for **direct RTSP from store cameras** — real-time, never-ending,
never buffering the whole run. It reuses the *same* detection/session/emit code as batch;
only the source and the clock change.

- **`frames.py → detect_observations(model, frame, …)`** — the shared frame→`Observation`
  extractor (foot point, torso histogram, uniform score, confidence). One place, used by
  the live engine.
- **`ReorderBuffer`** — a min-heap of observations keyed by timestamp with a **watermark**.
  `pop_ready(now − reorder_delay)` releases everything older than the watermark in time
  order. This is the crux: independent camera threads emit slightly out of order, and the
  `SessionManager` requires a monotonic stream for identity decisions to be correct, so we
  hold observations ~1 s and release them sorted. (Pure, unit-tested.)
- **`CameraWorker`** (one thread per camera) — opens the source (`cv2.VideoCapture`,
  FFMPEG backend, buffer size 1 for low latency), creates its **own YOLO instance** so
  ByteTrack state never collides across threads, decodes → detects → tracks, and pushes
  **wall-clock-stamped** (`time.time()`) observations into the buffer. On EOF/disconnect it
  **auto-reconnects with exponential backoff** (`next_backoff`, capped at 30 s). For
  `--simulate` it paces a file to its fps so wall-clock spreads realistically.
- **`LiveEngine`** — starts the workers and runs a **single consumer loop** that drains the
  reorder buffer through **one shared `SessionManager`** (lock-free: only this thread
  touches the manager) and batches events to the API. On shutdown (SIGINT/SIGTERM) it drains
  the buffer, finalises sessions, and flushes.
- **`resolve_sources`** — maps each camera to `(source, is_stream)`: live uses
  `SI_RTSP_<CAM_ID>` env or the layout's `rtsp_url` (env wins); `--simulate` uses the clips.
  `is_stream_source` classifies rtsp/http/webcam-index as streams, file paths as not.

**Why a reorder buffer + one consumer (not per-camera managers or a locked shared one):**
per-camera managers would re-introduce the cross-camera double-count and re-entry problems
batch already solves; a locked shared manager would see out-of-order observations and make
wrong identity calls. The watermark buffer preserves the batch invariant (the manager sees a
monotonic stream) for ~1 s of latency. (Decision #9, §9; CHOICES.md §4.)

**Verified:** running `python -m pipeline.live --simulate --cameras CAM_2 CAM_5` emits
events from both cameras merged through one manager, stamped with wall-clock UTC (today),
streamed to the API — proving multi-camera live sessionization works end to end.

---

## 5. The four hard algorithms, in depth

### 5.1 Entry/exit counting (line-crossing, not box-presence)
We define a directed line across the doorway in CAM_3. For each visitor we keep the last
foot point on that camera; when the new foot point lands on the opposite side
(cross-product sign flip), that's a crossing. `inside_is_below` + the y-delta decide
inbound vs outbound. **Group entry** works because ByteTrack assigns a separate track id
to each person, so three people crossing produce three independent ENTRY events.
**Failure mode:** two people swapping sides exactly at the line within one stride can be
mis-associated — mitigated by `frame_stride` small enough and the appearance gallery.

### 5.2 Visitor identity: cross-camera dedup + re-entry
A *global* `visitor_id` must survive (a) a person walking from the entry camera onto the
floor camera, and (b) a person leaving and returning. We solve both with one appearance
gallery:
- On a new track we compute the torso histogram and query the gallery.
- A match against an **active** (in-store) visitor ⇒ same person, different camera ⇒
  reuse id (dedup; prevents the camera-overlap double-count).
- On the entry camera, a match against a recently-**exited** visitor (within 5 min) ⇒
  REENTRY, reuse id.
- No match ⇒ new id.
**The known break (interview answer):** if a customer exits and a *different* customer
with very similar clothing enters from the same direction seconds later, a colour
histogram can confuse them — that's the inherent limit of appearance-only Re-ID with
blurred faces. Mitigations in code: the exited-gallery window is bounded (5 min), the
distance threshold is conservative (0.35 Bhattacharyya), and the descriptor is pluggable
so OSNet can be dropped in where the budget exists.

### 5.3 Conversion correlation (no customer_id)
The POS has no customer id, so we correlate by **time window + store** (the brief's rule).
`PosStore.correlate(store_id, billing_visits, window_s)`:
- `billing_visits` = `(visitor_id, epoch)` for every customer presence in the billing
  zone (from `ZONE_ENTER`/`ZONE_DWELL`/`BILLING_QUEUE_JOIN` with `sku_zone=BILLING`).
- For each POS transaction at time T, attribute it to the **most recent unused** billing
  visit in `[T−window, T]`; each transaction converts **one** visit (a `used_visit_idx`
  set enforces it).
- Returns the set of converted `visitor_id`s. By construction `|converted| ≤ number of
  transactions` — that invariant is exactly what caught the double-load bug (§11).
**Why most-recent-in-window:** the person who just stood at the till is the buyer; a
window (default 300 s) absorbs the gap between standing at billing and the receipt
timestamp.

### 5.4 The session state machine & "session = visitor"
Every analytic uses the **session** (one `visitor_id`) as the unit, never raw events.
Because re-entries reuse the visitor id, a person who leaves and returns is still one
session — so the funnel and unique-visitor counts never double-count them. Staff are
removed up front (sticky `is_staff`). This is the single most important correctness
property for the funnel and conversion numbers.

---

## 6. Part B — Intelligence API, module by module

Directory `app/`. FastAPI + SQLite, no ORM, no CV. Analytics are **computed live on every
request** (no rollups, no cache) over the store's current operating day.

### 6.1 `models.py` — the validation boundary
- `Event` (Pydantic): mirrors the schema; validators reject bad timestamps and
  out-of-range confidence. This is where untrusted producer output is checked.
- Response models: `IngestResponse`, `MetricsResponse`, `FunnelResponse`,
  `HeatmapResponse`, `AnomaliesResponse`, `HealthResponse`, `ErrorBody`.
- `parse_iso` / `iso_epoch`: tolerant ISO-8601 parsing (with or without milliseconds),
  always normalised to UTC.

### 6.2 `db.py` — SQLite storage
- One `events` table with a derived `ts_epoch` column for fast range scans, plus
  indexes on `(store_id, ts_epoch)`, `(store_id, visitor_id)`, `(store_id, event_type)`.
- `insert_events` uses **`INSERT OR IGNORE`** on the `event_id` PRIMARY KEY → idempotent
  ingest for free; returns `(stored, duplicates)` from `total_changes`.
- Thread-local connections; an in-memory DB shares one connection (so tests see their
  own writes). WAL mode for concurrent reads.
- Every failure raises **`DBUnavailable`**; `SI_DB_FORCE_DOWN=1` simulates an outage so
  the 503 path is testable. `get_db()` is the singleton; `reset_db_for_tests` swaps it.
- **Why SQLite (decision #3):** one store, append-then-aggregate, human-scale traffic;
  zero-ops; the PK gives idempotency. All access is funnelled here, so Postgres is a
  connection-string swap when we centralise 40 stores.

### 6.3 `pos.py` — POS store + correlation
- `load_csv` is **idempotent** (clears first, then loads) — see the bug in §11.
- `transactions_in` uses bisect over sorted epochs; `correlate` is §5.3.
- `get_pos()` singleton loaded once at startup.

### 6.4 `ingestion.py` — validate → dedupe → store
- Rejects batches > 500 with a `ValueError` → HTTP 400 (loud, not silent truncation).
- Validates each event independently; a malformed event is collected into
  `errors[]` with its batch `index` and the reason — **partial success**, the batch
  isn't rejected.
- Intra-batch duplicates (same `event_id` twice in one POST) are counted as duplicates,
  not stored twice. Returns `received / stored / duplicates / rejected / errors`.

### 6.5 `queries.py` — shared read helpers
- `store_window(store_id)` → the **current operating day** = the UTC day of the store's
  latest event, computed live (never "yesterday's cache"). Empty store → empty window →
  endpoints return zeros, not errors.
- `customer_visitor_ids` → distinct non-staff visitors in the window (staff are removed
  by a sticky subquery: any `is_staff=1` event excludes the visitor everywhere).
- `billing_visits` → `(visitor_id, epoch)` for customer billing-zone presence, ordered by
  time (ordering makes correlation deterministic).

### 6.6 `metrics.py` — `GET /stores/{id}/metrics`
Unique visitors, converted visitors (via POS correlation), **conversion_rate** (the North
Star), avg dwell per zone (from `ZONE_EXIT`/`ZONE_DWELL`, which carry real dwell),
current queue depth (latest `queue_depth` reading), abandonment rate (queue joiners with
no correlated purchase). `data_confidence=false` + a note when sessions <
`low_confidence_min_sessions` (20). Zero-traffic store → a clean all-zeros response.

### 6.7 `funnel.py` — `GET /stores/{id}/funnel`
Entry → Zone Visit → Billing Queue → Purchase, **session-based**, with relative
`drop_off_pct` per stage. Re-entries can't inflate any stage because the unit is the
visitor id.

### 6.8 `heatmap.py` — `GET /stores/{id}/heatmap`
Per-zone **visits** (distinct customers who `ZONE_ENTER`ed) and **avg dwell** (from
`ZONE_EXIT`/`ZONE_DWELL` only — split via a LEFT JOIN so `ZONE_ENTER`'s `dwell_ms=0`
doesn't dilute the mean; this was a fix, §11). `intensity = 100·(0.6·visit_norm +
0.4·dwell_norm)`, min-max normalised across the store's zones. `data_confidence` flag
when < 20 sessions.

### 6.9 `anomalies.py` — `GET /stores/{id}/anomalies`
Three detectors, each with severity + a concrete `suggested_action`:
- `BILLING_QUEUE_SPIKE` — current depth ≥ threshold (WARN, CRITICAL if ≥ threshold+2).
- `CONVERSION_DROP` — recent-hour conversion < ratio × baseline. Baseline is the prior 7
  days if available, else the earlier part of the same day (so it works on day one).
- `DEAD_ZONE` — a known zone with no customer visit in 30 min while the store is otherwise
  active (a display nobody's seeing).

### 6.10 `health.py` — `GET /health`
DB reachability + per-store last event timestamp and **feed lag** (wall-clock − last
event). `stale_feed=true` when lag > 10 min. Overall `status`: `down` (DB unreachable),
`degraded` (any stale feed), else `ok`. This is what an on-call engineer checks first.

### 6.11 `main.py` + `core/` — assembly, logging, error handling
- `RequestLoggingMiddleware` emits **one JSON line per request**: `trace_id`, `endpoint`,
  `method`, `store_id`, `latency_ms`, `status_code`, and `event_count` for ingest. A
  `trace_id` contextvar threads through and is returned in the `x-trace-id` header.
- Exception handlers convert failures to **structured JSON, never stack traces**:
  `DBUnavailable→503`, `ValueError→400`, `RequestValidationError→422`, anything else→500
  with a `trace_id` for log correlation.
- Startup loads the POS CSV and initialises the schema. The web dashboard is mounted as
  static files at `/dashboard` from the same app (so the camera→API→dashboard path is one
  origin).

---

## 7. Part C — Production readiness

- **Containerised:** `docker compose up` builds the lean API image and is healthy in ~2 s
  with zero manual steps (acceptance gate #1). A `HEALTHCHECK` hits `/health`. The CV
  pipeline is a **separate image** behind a compose profile, deliberately off the API's
  critical path. Compose port is `${API_PORT:-8000}:8000` (overridable).
- **Idempotency:** re-POSTing a batch stores 0, duplicates N — proven by a test and by
  replaying the sample file twice.
- **Graceful degradation:** DB down → 503 structured body; `SI_DB_FORCE_DOWN=1` makes it
  testable.
- **Structured logs:** JSON per request as above.
- **Tests:** `pytest`, **45 tests, ~76 % statement coverage** (gate > 70 %). Edge cases
  covered: empty store, all-staff exclusion, re-entry-in-funnel, oversized batch (501→400),
  malformed event partial success, DB-down 503, POS double-load idempotency, group-of-3
  entries, cross-camera dedup, billing-queue depth, and the **live engine** (reorder buffer
  ordering, reconnect backoff, source classification, wall-clock stamping, source
  resolution). Camera/thread I/O is `# pragma: no cover` (needs a real device) and exercised
  by the simulated-live integration run instead. **Every test file opens with a `# PROMPT:`
  / `# CHANGES MADE:` block** documenting the AI assist (Part D).

---

## 8. Part E — Dashboards & live camera

- **Web dashboard** (`dashboard/web/index.html`, served at `/dashboard`): polls
  `/metrics`, `/funnel`, `/heatmap`, `/anomalies`, `/health` every 2 s; renders KPIs,
  funnel bars, a colour-graded zone heatmap, anomalies with severity, and a live/stale
  feed pill. Same-origin, no build step.
- **Terminal dashboard** (`dashboard/live_dashboard.py`): rich tables, degrades to plain
  text without `rich`.
- **Live annotated camera viewer** (`scripts/live_camera.py`): the strongest demo —
  watch YOLO boxes + zones + entry line + staff flags on the real clips while the
  dashboard moves from the same event stream. MJPEG over HTTP + a side-by-side page.
- **Replay** (`scripts/replay_events.py`): streams a `.jsonl` at compressed real time so
  the dashboard visibly fills up — proof the pipeline→API→dashboard path is connected, not
  batch-rendered.

---

## 9. Every design decision (option → why)

| # | Decision | Options weighed | Chosen | Why (short) |
|---|---|---|---|---|
| 1 | Detector + tracker | YOLOv8/v9, RT-DETR, MediaPipe; ByteTrack/DeepSORT/StrongSORT | **YOLOv8n + ByteTrack** | edge cases > raw accuracy; ByteTrack ships in-process, survives occlusion, no extra embedder |
| 2 | Re-ID | OSNet/torchreid; colour histogram; IoU-only | **HSV torso histogram + gallery** | faces blurred + 2.3 min clips; cheap, explainable, pluggable |
| 3 | Storage | SQLite; Postgres; in-memory | **SQLite, compute-on-read** | one store, append-then-aggregate; PK ⇒ idempotency; zero-ops |
| 4 | Event schema | flat+metadata; minimal; fat (with bboxes) | **flat, consumer's vocabulary** | API never needs pixels; idempotent & replayable |
| 5 | Abandonment decision | pipeline-only; API-only; **split** | **split** | pipeline can't see POS; API confirms via transaction window |
| 6 | Metrics computation | rollups on ingest; **on read** | **on read** | "real-time, not cached"; no cache-coherency bug |
| 7 | Staff detection | uniform-only; VLM; **multi-signal score** | **uniform + back-office + behaviour** | any single cue is weak; degrade gracefully |
| 8 | Conversion correlation | nearest-in-window; any-in-window | **most-recent unused in window** | the person at the till is the buyer; one txn ⇒ one visit |
| 9 | Live RTSP sessionization | per-camera managers; locked shared manager; **reorder buffer + 1 consumer** | **reorder buffer + 1 consumer** | preserves the batch "monotonic stream" invariant; lock-free; correct identity across cameras |

---

## 10. Failure modes & how each is handled

| Footage / system reality | Handling |
|---|---|
| Group entering together | per-person track ids ⇒ N ENTRYs, not 1 |
| Staff in all zones | sticky `is_staff` from 3 signals; excluded from every customer metric |
| Re-entry (step out & return) | exited-gallery match within 5 min ⇒ REENTRY, not a 2nd ENTRY |
| Partial occlusion | low confidence carried into the event; ByteTrack keeps the track |
| Billing queue build-up | `queue_depth` from concurrent billing occupants; spike anomaly |
| Empty store periods | zero-traffic returns valid zeros; `data_confidence=false` |
| Camera overlap (entry↔floor) | appearance dedup ⇒ one visitor id |
| Person leaves via camera gap | `tick()` session timeout closes the session, marks exit |
| DB unavailable | `DBUnavailable` → 503 structured body, no stack trace |
| Stale/again-ingested events | idempotent PK; STALE_FEED in `/health` |
| Malformed event in a batch | per-item validation, partial success, structured error |
| Low sample size | `data_confidence=false` + note (don't over-claim) |
| RTSP camera drops/reconnects (live) | `CameraWorker` auto-reconnects with exponential backoff; other cameras keep running |
| Inter-camera clock skew (live) | watermark reorder buffer releases observations in time order before the manager sees them |
| API blip during live ingest | events are batched; a failed flush logs and drops the buffer rather than stalling detection |

---

## 11. Bugs found & fixed during build (shows ownership)

1. **POS double-load → inflated conversion.** `get_pos()` lazily loaded the CSV and the
   startup hook called `load_csv` again, which *appended* → 48 transactions instead of 24,
   so HTTP returned 26 conversions against 24 transactions (impossible). The invariant
   `|converted| ≤ |transactions|` is what flagged it. **Fix:** `load_csv` now clears
   before loading (idempotent) + a regression test. 
2. **Heatmap dwell halved.** Averaging `dwell_ms` over `ZONE_ENTER` (which is 0) +
   `ZONE_EXIT` dragged the mean down. **Fix:** split visits (`ZONE_ENTER`) from dwell
   (`ZONE_EXIT`/`ZONE_DWELL`) via a LEFT JOIN.
3. **Intra-batch duplicates uncounted.** Two identical `event_id`s in one POST stored once
   but reported `duplicates=0`. **Fix:** explicit intra-batch duplicate counter.
4. **Re-entry vs ENTRY race in the state machine.** `gallery.upsert` cleared the exited
   flag before the crossing block re-checked it. **Fix:** detect re-entry at identity
   resolution, stash a `pending_reentry` flag, emit REENTRY at the crossing.
5. **Live viewer flicker.** Overlays were only drawn on detection frames. **Fix:** persist
   boxes 0.6 s and render every frame; default to per-frame detection at `imgsz 640`.
6. **Two-daemon port clash.** A leftover snap-Docker container squatted `:8000` while the
   active context was Docker Desktop, making `localhost:8000` non-deterministic. **Fix:**
   parameterised the compose port; documented the cleanup.

---

*Cross-references: high-level architecture → DESIGN.md; the three headline trade-offs with
full reasoning → CHOICES.md; how to run everything → README.md.*

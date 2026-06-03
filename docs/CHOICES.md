# CHOICES

Three decisions that shaped the system. For each: the options I weighed, what the AI suggested, what I chose, and why.

---

## 1. Detection & tracking model

**Options considered**
- **YOLOv8 + ByteTrack** (ultralytics, built-in tracker)
- YOLOv9 / RT-DETR for higher accuracy
- MediaPipe (pose) for entry-line logic
- DeepSORT / StrongSORT with deep Re-ID embeddings for tracking

**What the AI suggested.** Claude leaned toward "use RT-DETR for best accuracy and StrongSORT for robust tracking," i.e. maximise per-frame quality.

**What I chose and why.** YOLOv8n/m + ByteTrack. The brief is explicit that detection isn't the point — *engineering judgement and edge-case handling* are. ByteTrack ships inside ultralytics (`model.track(..., tracker='bytetrack.yaml')`), is association-by-IoU (no extra embedding model to host), and handles the **partial-occlusion** case in the billing clip gracefully because it keeps low-confidence boxes in association instead of dropping them — which is exactly the "degrade gracefully, don't fail silently" requirement. RT-DETR would buy marginal recall at real latency and ops cost for a 15 fps CCTV feed where the hard problems are *identity and semantics*, not raw detection. The model is a single config knob (`SI_YOLO_MODEL`), so upgrading is trivial if a held-out clip shows it's needed.

**If it struggled (anticipating the follow-up):** the place YOLOv8 wobbles here is the crowded billing clip with people occluding each other. My mitigation is downstream, not a bigger model — I carry detection confidence into the event (never suppress low-confidence), and identity is stabilised by the appearance gallery so a flickering box doesn't spawn a phantom visitor.

---

## 2. Event schema design

**Options considered**
- **Flat, self-describing events** with a small typed `metadata` object (chosen)
- Minimal events + reconstruct everything server-side
- Fat events embedding full per-frame track history

**What the AI suggested.** It proposed a richer event with bounding boxes, frame indices, and raw track IDs embedded — "so the API can recompute anything."

**What I chose and why.** I kept the schema **flat and exactly the consumer's vocabulary**: `event_id, store_id, camera_id, visitor_id, event_type, timestamp, zone_id, dwell_ms, is_staff, confidence, metadata{queue_depth, sku_zone, session_seq}`. Three reasons. (a) **Idempotency and replay** need a globally-unique `event_id` and an absolute UTC `timestamp` derived from clip-start + frame-offset — so the same clip reprocessed produces dedupable events. (b) **The API should never need pixels.** Pushing bounding boxes across the wire couples the consumer to camera geometry and bloats ingest; all spatial reasoning belongs in the pipeline, which already has the layout. (c) `session_seq` makes each event orderable *within a visit* without the API re-deriving order from timestamps that can tie at 15 fps. I rejected the fat-event option because it leaks the detector's internal state into the contract; I rejected the ultra-minimal option because reconstructing zone/queue semantics server-side would duplicate the layout knowledge in two places. The producer is decoupled and re-validated at the boundary (`app/models.py`), so the pipeline could be rewritten in Go tomorrow.

---

## 3. API architecture: storage & computation model

**Options considered**
- **SQLite + compute-on-read**, all access behind one module (chosen)
- PostgreSQL + a materialised metrics table updated on ingest
- An in-memory store with periodic snapshots

**What the AI suggested.** Postgres with pre-aggregated rollups updated at ingest time, "for production scale and fast reads."

**What I chose and why.** SQLite, computing metrics live on each request. The access pattern for one store is *append events, aggregate on read* at human-scale traffic — SQLite handles that comfortably, ships with Python (zero ops), and its `PRIMARY KEY(event_id)` gives me **idempotent ingest** via `INSERT OR IGNORE` for free. Compute-on-read keeps the brief's "real-time, not cached from yesterday" guarantee trivially true: there's no rollup to invalidate, so a late or corrected event is reflected on the very next call. Pre-aggregation would have introduced a cache-coherency problem (the classic "metrics drifted from raw events" bug) for a read volume that doesn't need it. **What would change my mind:** centralising all 40 stores onto one analytics node, or adding multi-day historical dashboards — at that point write contention and full-day scans justify Postgres + incremental rollups. Because every query goes through `app/db.py`, that migration is a connection string and a repository swap, not a rewrite. This is also why graceful degradation is clean: one place raises `DBUnavailable`, one handler maps it to a structured 503.

---

## 4. (Bonus) Live RTSP ingest — how to share identity across camera threads

**Context.** The brief starts from clips, but a real deployment ingests RTSP. I built that
path (`pipeline/live.py`) and the one non-obvious decision was: **how do independent,
per-camera reader threads still produce one coherent set of visitor identities?**

**Options considered**
- One `SessionManager` per camera, reconcile identities afterwards.
- A shared `SessionManager` fed from all camera threads directly (locked).
- **A shared `SessionManager` fed by a single consumer that drains a watermark reorder
  buffer** (chosen).

**What I chose and why.** Per-camera managers would re-create the exact cross-camera
double-count and re-entry problems the batch pipeline already solves by processing in
global time order — I'd be throwing away the design. Feeding one manager from many threads
with a lock works but exposes it to out-of-order observations (camera B's frame for t=10.1
arriving before camera A's t=10.0), which corrupts identity decisions. So I kept the batch
invariant — *the manager only ever sees a monotonic, time-ordered stream* — and made it
hold live by inserting a **reorder buffer with a watermark**: camera threads push
wall-clock-stamped observations into a min-heap; a single consumer releases everything older
than `now − reorder_delay` (default 1 s) in timestamp order. That costs ~1 s of latency and
buys correctness identical to batch, with one lock-free consumer touching the manager.
**What would change my mind:** if a camera's processing latency routinely exceeded the
reorder window I'd widen it (more latency) or move to per-camera GPU workers with hardware
timestamps; if we needed sub-second anomaly reaction I'd split the queue-spike detector onto
the raw per-camera stream and keep identity on the buffered one.

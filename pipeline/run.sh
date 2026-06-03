#!/usr/bin/env bash
# One command: process all CCTV clips into the event stream.
#
#   ./pipeline/run.sh "<clips-dir>" [out.jsonl] [api-url] [max-seconds]
#
# Examples:
#   ./pipeline/run.sh "../project_info_data/CCTV Footage-.../CCTV Footage"
#   ./pipeline/run.sh "$CLIPS" data/events.jsonl http://localhost:8000        # offline + stream to API
#   ./pipeline/run.sh "$CLIPS" data/events.jsonl "" 20                         # quick 20s smoke run
set -euo pipefail

CLIPS_DIR="${1:?usage: run.sh <clips-dir> [out.jsonl] [api-url] [max-seconds]}"
OUT="${2:-data/events.jsonl}"
API="${3:-}"
MAXS="${4:-}"

cd "$(dirname "$0")/.."

ARGS=(--clips-dir "$CLIPS_DIR" --out "$OUT")
[[ -n "$API" ]] && ARGS+=(--api "$API")
[[ -n "$MAXS" ]] && ARGS+=(--max-seconds "$MAXS")

echo "[run.sh] detecting -> $OUT ${API:+(streaming to $API)}"
python -m pipeline.detect "${ARGS[@]}"
echo "[run.sh] done: $(wc -l < "$OUT") events in $OUT"

#!/usr/bin/env bash
# Production LIVE mode: ingest store cameras (RTSP) in real time → events → API.
#
#   ./pipeline/run_live.sh <api-url> [camera ids...]
#
# Camera sources come from env SI_RTSP_<CAM_ID> or the "rtsp_url" fields in
# store_layout.json. Example:
#   export SI_RTSP_CAM_3="rtsp://user:pass@10.0.0.21:554/Streaming/Channels/101"
#   export SI_RTSP_CAM_2="rtsp://user:pass@10.0.0.22:554/Streaming/Channels/101"
#   export SI_RTSP_CAM_5="rtsp://user:pass@10.0.0.25:554/Streaming/Channels/101"
#   ./pipeline/run_live.sh http://localhost:8000 CAM_3 CAM_2 CAM_5
#
# No cameras yet? Simulate live from the recorded clips:
#   ./pipeline/run_live.sh --simulate "<clips-dir>" http://localhost:8000
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" == "--simulate" ]]; then
  CLIPS="${2:?usage: run_live.sh --simulate <clips-dir> <api-url>}"
  API="${3:?usage: run_live.sh --simulate <clips-dir> <api-url>}"
  echo "[run_live] SIMULATED live from clips in $CLIPS -> $API"
  exec python -m pipeline.live --simulate --clips-dir "$CLIPS" --api "$API" --loop
fi

API="${1:?usage: run_live.sh <api-url> [camera ids...]}"; shift || true
echo "[run_live] LIVE RTSP -> $API (cameras: ${*:-all configured})"
exec python -m pipeline.live --api "$API" ${*:+--cameras "$@"}

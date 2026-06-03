# Detection pipeline image (CPU). Run on demand to turn clips into events; it is
# NOT part of `docker compose up` for the API (kept out of the acceptance-gate
# critical path). See README "Running the detection pipeline".
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# libgl/glib for opencv; ffmpeg for video decoding.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 libglib2.0-0 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pipeline/requirements.txt pipeline/requirements.txt
RUN pip install -r pipeline/requirements.txt
# pre-fetch the default weights so first run is offline-friendly
RUN python -c "from ultralytics import YOLO; YOLO('yolov8n.pt')"

COPY pipeline/ pipeline/
COPY data/store_layout.json data/store_layout.json

ENTRYPOINT ["python", "-m", "pipeline.detect"]

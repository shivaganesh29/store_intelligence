.PHONY: up down logs test seed dashboard pipeline pos sample fmt

up:            ## start the API (docker compose up)
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f api

test:          ## run the test suite with coverage
	python -m pytest

seed:          ## replay synthetic events into a running API
	docker compose --profile demo run --rm seed

dashboard:     ## terminal dashboard against a running API
	python dashboard/live_dashboard.py --api http://localhost:8000 --store ST1008

livecam:       ## live annotated camera + dashboard in the browser (set CAM=CAM_3 for entries)
	python -m scripts.live_camera --camera $(or $(CAM),CAM_2) --api $(or $(API),http://localhost:8010) --serve --loop

pipeline:      ## run detection against $(CLIPS) and stream to the API
	./pipeline/run.sh "$(CLIPS)" data/events.jsonl http://localhost:8000

pos:           ## (re)build canonical POS transactions from the raw export
	python scripts/prepare_pos.py data/pos_raw_brigade_2026-04-10.csv --out data/pos_transactions.csv --store-id ST1008

sample:        ## (re)generate the synthetic sample event stream
	python scripts/generate_sample_events.py

# Common tasks.  `make reproduce` regenerates every number of the evaluation.
PY ?= .venv/bin/python
ENV_FILE := docker/.env

.PHONY: install test lint integration-up integration-test integration-down benchmark matrix docker experiments reproduce clean

install:
	uv venv .venv --python 3.12 && uv pip install --python $(PY) -e ".[dev]"

test:
	$(PY) -m pytest -q

lint:
	$(PY) -m ruff check src tests benchmarks scripts

integration-up:
	docker/integration/bootstrap.sh

integration-test:
	set -a; . $(ENV_FILE); set +a; \
	LS_URL=http://127.0.0.1:$${LS_PORT:-8080} INCEPTION_URL=http://127.0.0.1:$${INCEPTION_PORT:-8081} \
	$(PY) -m pytest -q -m integration tests/integration

integration-down:
	docker compose -f docker/compose.yaml --profile integration down -v

benchmark:
	$(PY) benchmarks/run_benchmark.py --trials 200 --docs 300 --seed 13

matrix:
	$(PY) scripts/gen_capability_matrix.py > /dev/null

docker:
	docker build -f docker/Dockerfile --target cli -t corpus-transfer:dev .
	docker build -f docker/Dockerfile --target web -t corpus-transfer-web:dev .

# Experiments E1-E4 of the paper, in Docker against the pinned tools (needs integration-up first).
experiments:
	docker compose -f docker/compose.yaml --profile integration build experiments
	docker compose -f docker/compose.yaml --profile integration run --rm --no-deps experiments
	docker compose -f docker/compose.yaml --profile integration run --rm --no-deps screenshots
	@echo "Results: docker/data/experiments/results, figures: docker/data/experiments/figures"


reproduce: test integration-up integration-test benchmark matrix experiments
	@echo "Results: benchmarks/results/benchmark.md, docs/capabilities.md, tests/integration/results.json"

clean:
	rm -rf .pytest_cache .ruff_cache build dist runs

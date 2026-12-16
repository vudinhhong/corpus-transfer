# syntax=docker/dockerfile:1
# Multi-stage image for corpus-transfer.
#   target "cli" (default entry point: corpus-transfer)
#   target "web" (web UI on port 8000 with gunicorn; also runs the task workers)
# Base image pinned by digest for reproducible builds; update deliberately.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir build==1.2.2 && python -m build --wheel --outdir /dist

FROM ${PYTHON_IMAGE} AS runtime-base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN useradd --create-home --uid 10001 ct && mkdir -p /data/web && chown -R ct:ct /data
COPY --from=build /dist/*.whl /tmp/wheels/
WORKDIR /data
LABEL org.opencontainers.image.title="corpus-transfer" \
      org.opencontainers.image.description="Mapping-aware conversion and verification of annotated text corpora" \
      org.opencontainers.image.licenses="Apache-2.0"

FROM runtime-base AS web
# the hub extra also installs the "hf" command, e.g. docker compose exec worker hf download <id> --repo-type dataset
RUN pip install "$(ls /tmp/wheels/*.whl)[inception,web,server,hub]" && rm -rf /tmp/wheels
USER ct
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
# Production: gunicorn with several web workers; tasks run in the "worker" service (same image):
#   corpus-transfer worker --data /data/web       (CT_REDIS_URL must point at Redis)
# Single process without Redis: corpus-transfer serve --host 0.0.0.0 --port 8000 --data /data/web
ENV CT_DATA=/data/web
CMD ["gunicorn", "-c", "python:corpus_transfer.web.gunicorn_conf", "corpus_transfer.web.asgi:app"]

FROM runtime-base AS cli
RUN pip install "$(ls /tmp/wheels/*.whl)[inception]" && rm -rf /tmp/wheels
USER ct
ENTRYPOINT ["corpus-transfer"]
CMD ["--help"]

# Reproduces the experiments reported in the paper (experiments/, benchmarks/).
# Adds the plotting stack and the third-party converter compared in experiment E3.
FROM runtime-base AS experiments
RUN pip install "$(ls /tmp/wheels/*.whl)[inception,web]" matplotlib==3.11.2 hypothesis==6.170.40 \
        medkit-lib==0.17.0 && rm -rf /tmp/wheels
COPY benchmarks /opt/ct/benchmarks
COPY experiments /opt/ct/experiments
RUN mkdir -p /work && chown ct:ct /work
USER ct
ENV WORK=/work PYTHONPATH=/opt/ct/experiments:/opt/ct/benchmarks
WORKDIR /opt/ct/experiments
ENTRYPOINT ["python", "run_all.py"]

"""ASGI entry point for production servers (gunicorn with uvicorn workers).

    gunicorn corpus_transfer.web.asgi:app -k uvicorn.workers.UvicornWorker -w 4 -b 0.0.0.0:8000

Configuration comes from the environment: ``CT_DATA`` (data directory),
``CT_REDIS_URL`` (required with more than one web worker: the task queue and the
shared login rate limit live in Redis), ``CT_ALLOW_SIGNUP``, ``CT_ADMIN_USER`` /
``CT_ADMIN_PASSWORD`` (first administrator), ``CT_SECRET_KEY``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .app import create_app

# gunicorn only sets up its own loggers: show the app's messages (sent mail, task warnings) next to them
_log = logging.getLogger("corpus_transfer")
if not _log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    _log.addHandler(_h)
    _log.setLevel(logging.INFO)
_data = Path(os.environ.get("CT_DATA", "ct-data"))
_data.mkdir(parents=True, exist_ok=True)
if not os.environ.get("CT_REDIS_URL") and int(os.environ.get("WEB_CONCURRENCY", "1")) > 1:
    raise RuntimeError("several web workers need CT_REDIS_URL (tasks would otherwise run inside one worker only)")
app = create_app(_data)

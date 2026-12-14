"""gunicorn settings for the web interface, read from the environment.

    gunicorn -c python:corpus_transfer.web.gunicorn_conf corpus_transfer.web.asgi:app

``CT_WEB_WORKERS`` web processes (default 4) serve pages and uploads; the long
tasks run in ``corpus-transfer worker`` processes fed through Redis
(``CT_REDIS_URL``), so a slow conversion never blocks a web worker and a web
worker restart never kills a task.
"""

import os

bind = os.environ.get("CT_BIND", "0.0.0.0:8000")
workers = int(os.environ.get("CT_WEB_WORKERS", "4"))
worker_class = "uvicorn_worker.UvicornWorker"
# The proxy (nginx) is the only client that can reach the port (bound to 127.0.0.1 by Compose);
# trust its X-Forwarded-For / X-Forwarded-Proto for client addresses and secure cookies.
forwarded_allow_ips = os.environ.get("CT_FORWARDED_ALLOW_IPS", "*")
timeout = int(os.environ.get("CT_WEB_TIMEOUT", "120"))  # a web worker silent this long is restarted
graceful_timeout = 30
keepalive = 5
max_requests = int(os.environ.get("CT_WEB_MAX_REQUESTS", "2000"))  # recycle workers now and then
max_requests_jitter = 200
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("CT_LOG_LEVEL", "info")
# asgi.py refuses several workers without Redis; tell it how many there are
os.environ.setdefault("WEB_CONCURRENCY", str(workers))

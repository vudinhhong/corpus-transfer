"""Background tasks: queueing, liveness and the watchdog.

Two back ends, chosen by ``CT_REDIS_URL``:

``local`` (no Redis; development and single-process installs)
    Tasks run in a thread pool of the web process.  The process must be the
    only one (one uvicorn worker).  A task thread that ends without recording a
    result, or that stops reporting for longer than the grace period, is marked
    failed; tasks left running by a restart are marked failed at start-up.

``redis`` (production: gunicorn with several web workers + worker processes)
    The web processes only put task ids on a Redis list.  ``corpus-transfer
    worker`` processes take them (``BLMOVE`` into a per-worker *processing*
    list), run each task in a child process and, while it runs, refresh a
    heartbeat key with a short time-to-live.  If the child dies (exception,
    ``kill -9``, out of memory) the worker sees the exit code; if the whole
    worker dies its heartbeat keys expire.  The watchdog -- run by every worker
    and every web process, at most once per period thanks to a Redis lock --
    marks such tasks failed with an explanation, puts tasks of dead workers that
    had not started back on the queue, and re-queues tasks that Redis lost.

Task state (queued, running with a stage text and a fraction, done, failed)
always lives in SQLite, so any web process can answer the browser's polling.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .store import Store
from .tasks import execute, short_error

log = logging.getLogger("corpus_transfer.web.jobs")

HEARTBEAT_EVERY = float(os.environ.get("CT_HEARTBEAT_EVERY", "5"))
HEARTBEAT_TTL = float(os.environ.get("CT_HEARTBEAT_TTL", "20"))
REAP_EVERY = float(os.environ.get("CT_REAP_EVERY", "10"))
QUEUE_GRACE = 30.0  # a queued task missing from Redis for this long is queued again


class JobRejected(Exception):
    """The job cannot be queued now (busy run or per-user limit)."""


def lost_message(seconds: float) -> str:
    return (f"the worker running this task stopped responding (no heartbeat for {int(seconds)} s); it was probably "
            "restarted, killed or ran out of memory. Your files are unchanged: retry the task.")


# --- local back end
class LocalBackend:
    mode = "local"

    def __init__(self, store: Store, workers: int) -> None:
        self.store = store
        self.slots = workers
        self.name = f"{socket.gethostname()}:{os.getpid()}"
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ct-job")
        self._running: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._hits: dict[str, list[float]] = defaultdict(list)
        n = store.fail_interrupted_jobs()
        if n:
            log.warning("%d task(s) were interrupted by the last shutdown", n)
        self._beat = threading.Thread(target=self._beat_loop, name="ct-heartbeat", daemon=True)
        self._beat.start()

    def enqueue(self, job_id: str) -> None:
        self._pool.submit(self._run, job_id)

    def _run(self, job_id: str) -> None:
        if self.store.claim_job(job_id, f"{self.name}:thread") is None:
            return  # cancelled while waiting
        with self._lock:
            self._running.add(job_id)
        try:
            execute(self.store, job_id)
        except BaseException as e:  # noqa: BLE001 - e.g. MemoryError; execute() catches ordinary errors
            self.store.finish_job(job_id, "failed", error=f"the task thread died: {short_error(e)}")
            raise
        finally:
            with self._lock:
                self._running.discard(job_id)
            # a task that returned without recording its end is reported, not left "running" forever
            self.store.finish_job(job_id, "failed", error="the task thread ended without a result")

    def _beat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_EVERY):
            with self._lock:
                ids = list(self._running)
            now = time.time()
            for jid in ids:
                self.store.update_job(jid, heartbeat_at=now)
            self.reap()

    def reap(self) -> int:
        """Running tasks of this process whose thread is gone or silent are marked failed."""
        now, n = time.time(), 0
        with self._lock:
            mine = set(self._running)
        for j in self.store.jobs_with_status("running"):
            last = j.get("heartbeat_at") or j.get("started_at") or j["created_at"]
            if j["id"] not in mine and now - last > HEARTBEAT_TTL:
                n += self.store.finish_job(j["id"], "failed", error=lost_message(now - last))
        return n

    def cancel_running(self, job_id: str) -> None:
        """Threads cannot be killed: the task stops at its next stage (see tasks.Progress)."""

    def workers(self) -> list[dict[str, Any]]:
        with self._lock:
            busy = len(self._running)
        return [{"name": self.name, "slots": self.slots, "busy": busy, "age_s": 0, "mode": "thread"}]

    def queue_length(self) -> int:
        return len(self.store.jobs_with_status("queued"))

    # rate limiting (login): per process, fine with a single process
    def hits(self, key: str, window: float) -> int:
        now = time.time()
        self._hits[key] = [t for t in self._hits[key] if now - t < window]
        return len(self._hits[key])

    def hit(self, key: str, window: float) -> None:
        self._hits[key].append(time.time())

    def clear(self, key: str) -> None:
        self._hits.pop(key, None)

    def ping(self) -> bool:
        return True

    def shutdown(self) -> None:
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)


# --- Redis back end
class RedisBackend:
    mode = "redis"

    def __init__(self, store: Store, url: str, prefix: str | None = None, client: Any = None) -> None:
        if client is None:
            import redis

            client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=10, socket_connect_timeout=5,
                                          health_check_interval=30)
        self.r = client
        self.store = store
        self.p = prefix if prefix is not None else os.environ.get("CT_REDIS_PREFIX", "ct:")
        self.name = f"web:{socket.gethostname()}:{os.getpid()}"

    # keys
    @property
    def queue(self) -> str:
        return self.p + "queue"

    def processing(self, worker: str) -> str:
        return f"{self.p}processing:{worker}"

    def hb(self, job_id: str) -> str:
        return f"{self.p}hb:{job_id}"

    def cancel_key(self, job_id: str) -> str:
        return f"{self.p}cancel:{job_id}"

    def worker_key(self, worker: str) -> str:
        return f"{self.p}worker:{worker}"

    # web side
    def enqueue(self, job_id: str) -> None:
        self.r.lpush(self.queue, job_id)

    def cancel_running(self, job_id: str) -> None:
        self.r.set(self.cancel_key(job_id), "1", ex=3600)

    def workers(self) -> list[dict[str, Any]]:
        out = []
        keys = list(self.r.scan_iter(self.p + "worker:*", count=200))
        for v in (self.r.mget(keys) if keys else []):
            if v:
                try:
                    info = json.loads(v)
                except ValueError:
                    continue
                info["age_s"] = round(time.time() - info.get("seen", time.time()), 1)
                out.append(info)
        return sorted(out, key=lambda w: w.get("name", ""))

    def queue_length(self) -> int:
        return int(self.r.llen(self.queue))

    def ping(self) -> bool:
        try:
            return bool(self.r.ping())
        except Exception:  # noqa: BLE001
            return False

    # watchdog
    def reap(self, force: bool = False) -> int:
        """Fail tasks whose worker vanished; re-queue tasks that never started. Returns tasks failed."""
        if not force and not self.r.set(self.p + "reaper", self.name, nx=True, ex=max(1, int(REAP_EVERY))):
            return 0
        now, failed = time.time(), 0
        for j in self.store.jobs_with_status("running"):
            if self.r.exists(self.hb(j["id"])):
                continue
            last = j.get("heartbeat_at") or j.get("started_at") or j["created_at"]
            if now - last > HEARTBEAT_TTL:
                if self.store.finish_job(j["id"], "failed", error=lost_message(now - last)):
                    failed += 1
                    log.warning("task %s lost its worker %s", j["id"], j.get("worker"))
        alive = {w["name"] for w in self.workers()}
        pending: set[str] = set(self.r.lrange(self.queue, 0, -1))
        for key in list(self.r.scan_iter(self.p + "processing:*", count=200)):
            owner = key[len(self.p + "processing:"):]
            items = self.r.lrange(key, 0, -1)
            if owner in alive:
                pending |= set(items)
                continue
            for jid in items:  # a dead worker's list: tasks that had not started go back on the queue
                j = self.store.job_any(jid)
                if j and j["status"] == "queued":
                    self.r.lpush(self.queue, jid)
                    pending.add(jid)
            self.r.delete(key)
        for j in self.store.jobs_with_status("queued"):
            if j["id"] not in pending and now - j["created_at"] > QUEUE_GRACE and not j.get("cancel_requested"):
                log.warning("task %s was missing from the Redis queue; queued again", j["id"])
                self.r.lpush(self.queue, j["id"])
        return failed

    # rate limiting (login): shared by every web process
    def hits(self, key: str, window: float) -> int:
        return int(self.r.get(f"{self.p}rl:{key}") or 0)

    def hit(self, key: str, window: float) -> None:
        k = f"{self.p}rl:{key}"
        n = self.r.incr(k)
        if n == 1:
            self.r.expire(k, int(window))

    def clear(self, key: str) -> None:
        self.r.delete(f"{self.p}rl:{key}")

    def shutdown(self) -> None:
        try:
            self.r.close()
        except Exception:  # noqa: BLE001
            pass


# --- facade used by the web app
class JobManager:
    def __init__(self, store: Store, workers: int | None = None, per_user: int | None = None,
                 redis_url: str | None = None, backend: Any = None) -> None:
        self.store = store
        self.workers = workers or int(os.environ.get("CT_WORKERS", "2"))
        self.per_user = per_user or int(os.environ.get("CT_USER_MAX_JOBS", "2"))
        url = redis_url if redis_url is not None else os.environ.get("CT_REDIS_URL", "")
        if backend is not None:
            self.backend = backend
        elif url:
            self.backend = RedisBackend(store, url)
        else:
            self.backend = LocalBackend(store, self.workers)
        self._last_reap = 0.0

    @property
    def mode(self) -> str:
        return self.backend.mode

    def submit(self, user_id: int, run_id: str | None, kind: str, params: dict[str, Any]) -> str:
        job_id = uuid.uuid4().hex
        problem = self.store.add_job_checked(job_id, user_id, run_id, kind, params, self.per_user)
        if problem:
            raise JobRejected(problem)
        try:
            self.backend.enqueue(job_id)
        except Exception as e:  # noqa: BLE001 - e.g. Redis down: say so instead of leaving a ghost task
            self.store.finish_job(job_id, "failed", error=f"the task queue is not reachable: {short_error(e)}")
            raise JobRejected("the task queue is not reachable right now; try again in a moment") from e
        return job_id

    def cancel(self, user_id: int, job_id: str) -> bool:
        job = self.store.job(user_id, job_id)
        if job is None or job["status"] not in ("queued", "running"):
            return False
        self.store.update_job(job_id, cancel_requested=1)
        if job["status"] == "queued":
            self.store.finish_job(job_id, "failed", error="cancelled by you before it started")
        else:
            self.store.update_job(job_id, stage="cancelling…")
            self.backend.cancel_running(job_id)
        return True

    def maybe_reap(self) -> None:
        """Called from web requests: the watchdog also runs when no worker is alive."""
        now = time.time()
        if now - self._last_reap < REAP_EVERY:
            return
        self._last_reap = now
        try:
            self.backend.reap()
        except Exception as e:  # noqa: BLE001 - a watchdog failure must not break the page
            log.warning("watchdog failed: %s", e)

    def shutdown(self) -> None:
        self.backend.shutdown()

"""``corpus-transfer worker``: runs queued tasks from Redis (production mode).

Each slot runs one task at a time in a separate child process.  The worker's
main loop, while the child runs:

* refreshes the task's heartbeat (a Redis key with a time-to-live, plus the
  ``heartbeat_at`` column shown in the browser) and its own presence key;
* stops the child when its owner cancels it, or when it exceeds
  ``CT_JOB_TIMEOUT`` seconds;
* when the child ends, records a failure if the child died without recording a
  result (exception outside the task, ``kill -9``, out-of-memory kill: the exit
  code or signal is named);
* runs the watchdog (see :mod:`.jobs`), which fails tasks of workers that died
  as a whole and re-queues tasks that had not started.

On SIGTERM (``docker stop``) the worker stops taking tasks and waits up to
``CT_WORKER_DRAIN`` seconds for the running ones; what is still running then is
stopped and reported as interrupted, so nothing stays "running" forever.
"""

from __future__ import annotations

import json
import logging
import multiprocessing as mp
import os
import signal
import socket
import time
from dataclasses import dataclass
from typing import Any

from .jobs import HEARTBEAT_EVERY, HEARTBEAT_TTL, RedisBackend
from .store import Store

log = logging.getLogger("corpus_transfer.worker")


@dataclass
class Slot:
    job_id: str
    proc: Any
    started: float


def _exit_text(code: int | None) -> str:
    if code is None:
        return "unknown exit"
    if code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal {-code}"
        hint = " (killed, often because the machine ran out of memory)" if -code == signal.SIGKILL else ""
        return f"{name}{hint}"
    return f"exit code {code}"


class Worker:
    def __init__(self, data_dir: str, redis_url: str, concurrency: int = 2, name: str | None = None,
                 job_timeout: float | None = None, client: Any = None) -> None:
        self.data_dir = str(data_dir)
        self.store = Store(data_dir)
        self.backend = RedisBackend(self.store, redis_url, client=client)
        self.r = self.backend.r
        self.concurrency = max(1, concurrency)
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.timeout = job_timeout or float(os.environ.get("CT_JOB_TIMEOUT", "7200"))
        self.drain = float(os.environ.get("CT_WORKER_DRAIN", "60"))
        self.slots: dict[str, Slot] = {}
        self.ctx = mp.get_context("spawn")  # no inherited locks or threads from the parent
        self.stopping = False
        self.started = time.time()
        self.done = 0
        self._last_beat = 0.0
        self._stop_at: float | None = None

    # --- presence
    def announce(self) -> None:
        info = {"name": self.name, "host": socket.gethostname(), "pid": os.getpid(), "slots": self.concurrency,
                "busy": len(self.slots), "done": self.done, "started": self.started, "seen": time.time(),
                "stopping": self.stopping, "mode": "process"}
        self.r.set(self.backend.worker_key(self.name), json.dumps(info), ex=int(HEARTBEAT_TTL))

    def beat(self) -> None:
        now = time.time()
        pipe = self.r.pipeline()
        for jid in self.slots:
            pipe.set(self.backend.hb(jid), self.name, ex=int(HEARTBEAT_TTL))
        pipe.execute()
        for jid in self.slots:
            self.store.update_job(jid, heartbeat_at=now)
        self.announce()

    # --- tasks
    def take(self) -> str | None:
        """Move one task id from the queue to this worker's processing list (waits up to 1 s)."""
        jid = self.r.blmove(self.backend.queue, self.backend.processing(self.name), 1, "RIGHT", "LEFT")
        return jid

    def start(self, job_id: str) -> None:
        job = self.store.claim_job(job_id, self.name)
        if job is None:  # cancelled, finished or unknown: nothing to do
            self.r.lrem(self.backend.processing(self.name), 0, job_id)
            return
        from .tasks import child_main

        proc = self.ctx.Process(target=child_main, args=(self.data_dir, job_id), name=f"ct-task-{job_id[:8]}",
                                daemon=False)
        proc.start()
        self.slots[job_id] = Slot(job_id, proc, time.time())
        self.r.set(self.backend.hb(job_id), self.name, ex=int(HEARTBEAT_TTL))
        log.info("started task %s (%s) in pid %s", job_id, job["kind"], proc.pid)

    def stop_child(self, slot: Slot, reason: str) -> None:
        slot.proc.terminate()
        slot.proc.join(5)
        if slot.proc.is_alive():
            slot.proc.kill()
            slot.proc.join(5)
        self.store.finish_job(slot.job_id, "failed", error=reason)

    def check(self) -> None:
        for jid, slot in list(self.slots.items()):
            if not slot.proc.is_alive():
                slot.proc.join(1)
                code = slot.proc.exitcode
                job = self.store.job_any(jid)
                if job and job["status"] == "running":
                    self.store.finish_job(jid, "failed", error=f"the task process died ({_exit_text(code)}) "
                                          "before recording a result. Your files are unchanged: retry the task.")
                    log.warning("task %s died: %s", jid, _exit_text(code))
                self.release(jid)
                continue
            if self.r.exists(self.backend.cancel_key(jid)):
                self.stop_child(slot, "cancelled by you")
                self.r.delete(self.backend.cancel_key(jid))
                self.release(jid)
            elif time.time() - slot.started > self.timeout:
                self.stop_child(slot, f"stopped after {int(self.timeout)} s (the time limit for one task)")
                self.release(jid)

    def release(self, jid: str) -> None:
        self.slots.pop(jid, None)
        self.done += 1
        pipe = self.r.pipeline()
        pipe.lrem(self.backend.processing(self.name), 0, jid)
        pipe.delete(self.backend.hb(jid))
        pipe.execute()

    # --- main loop
    def step(self) -> bool:
        """One turn of the main loop; False once a stopping worker has nothing left to wait for."""
        now = time.time()
        if now - self._last_beat >= HEARTBEAT_EVERY:
            self.beat()
            self._last_beat = now
            try:
                self.backend.reap()
            except Exception as e:  # noqa: BLE001
                log.warning("watchdog failed: %s", e)
        self.check()
        if self.stopping:
            self._stop_at = self._stop_at or now + self.drain
            if not self.slots:
                return False
            if now > self._stop_at:
                for slot in list(self.slots.values()):
                    self.stop_child(slot, "the worker was stopped (server update or restart) while the task "
                                    "ran. Your files are unchanged: retry the task.")
                    self.release(slot.job_id)
                return False
            time.sleep(0.5)
        elif len(self.slots) < self.concurrency:
            jid = self.take()
            if jid:
                self.start(jid)
        else:
            time.sleep(0.25)
        return True

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self._sigterm)
        signal.signal(signal.SIGINT, self._sigterm)
        log.info("worker %s: %d slot(s), queue %s", self.name, self.concurrency, self.backend.queue)
        self._requeue_own_leftovers()
        while self.step():
            pass
        self.r.delete(self.backend.worker_key(self.name))
        log.info("worker %s stopped", self.name)

    def _requeue_own_leftovers(self) -> None:
        """A worker restarted under the same name finds its old processing list: hand it to the watchdog."""
        key = self.backend.processing(self.name)
        for jid in self.r.lrange(key, 0, -1):
            j = self.store.job_any(jid)
            if j and j["status"] == "queued":
                self.r.lpush(self.backend.queue, jid)
        self.r.delete(key)

    def _sigterm(self, *_: Any) -> None:
        if not self.stopping:
            log.info("stopping: no new tasks; waiting up to %ss for %d running", self.drain, len(self.slots))
        self.stopping = True
        try:
            self.announce()
        except Exception:  # noqa: BLE001
            pass


def main(data_dir: str, redis_url: str, concurrency: int, name: str | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    Worker(data_dir, redis_url, concurrency, name).run()

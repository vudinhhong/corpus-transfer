"""The long operations, described by plain JSON parameters so any worker process can run them.

A task is stored as ``(kind, params)`` in the ``jobs`` table.  The web process
only *queues* it; a worker (a thread of the web process in the single-process
mode, or a separate ``corpus-transfer worker`` process with Redis) runs
:func:`execute`.  Parameters hold server-made paths only; before running, every
path is checked to lie inside the owner's own directory.
"""

from __future__ import annotations

import logging
import shutil
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.mapping import Mapping
from ..runstore.run import Run
from .store import Store

log = logging.getLogger("corpus_transfer.web.tasks")

#: What the user sees for each kind of task.
LABELS = {"inspect": "Inspecting", "convert": "Converting", "verify": "Verifying", "llm-suggest": "Asking the LLM"}


class Cancelled(Exception):
    """The owner cancelled the task."""


class Progress:
    """Handle given to a task to report its stage; also where a cancellation is noticed."""

    def __init__(self, store: Store, job_id: str) -> None:
        self._store, self._id = store, job_id

    def __call__(self, text: str, progress: float | None = None) -> None:
        self.stage(text, progress)

    def stage(self, text: str, progress: float | None = None) -> None:
        job = self._store.job_any(self._id)
        if job is not None and job.get("cancel_requested"):
            raise Cancelled("cancelled by its owner")
        self._store.update_job(self._id, stage=text[:300], progress=progress, heartbeat_at=time.time())


def mapping_path(r: Run) -> Path:
    """The mapping shown and used next: the newest of approved/suggested, else the draft."""
    cands = [r.p(n) for n in ("mapping.approved.json", "mapping.suggested.json") if r.p(n).exists()]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else r.p("mapping.draft.json")


# --- path checks
def _inside(store: Store, user_id: int, p: str | None) -> Path | None:
    if p is None:
        return None
    path = Path(p).resolve()
    root = store.user_dir(user_id).resolve()
    if root not in path.parents:
        raise PermissionError("task parameter points outside the owner's directory")
    return path


# --- the tasks
def t_inspect(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    uid = job["user_id"]
    d = _inside(store, uid, p["run_dir"])
    assert d is not None
    if p.get("reset"):  # re-inspection: keep the uploads, drop every derived file
        for child in d.iterdir():
            if child.name != "uploads":
                shutil.rmtree(child) if child.is_dir() else child.unlink()
    Run.inspect(d, _inside(store, uid, p["source"]), p["source_format"], p["target_format"],
                _inside(store, uid, p.get("target_schema")), _inside(store, uid, p.get("source_schema")),
                source_options=p.get("source_options") or {}, target_options=p.get("target_options") or {},
                progress=progress)
    return f"/runs/{p['run_id']}"


def t_convert(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    d = _inside(store, job["user_id"], p["run_dir"])
    r = Run(d)  # type: ignore[arg-type]
    r.convert(r.p("mapping.approved.json"), progress=progress)
    return f"/runs/{p['run_id']}"


def t_verify(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    uid = job["user_id"]
    r = Run(_inside(store, uid, p["run_dir"]))  # type: ignore[arg-type]
    r.verify(_inside(store, uid, p["observed"]), p.get("tool_version") or None, progress=progress)  # type: ignore[arg-type]
    return f"/runs/{p['run_id']}/report"


def t_llm_suggest(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    from ..assist import suggest_mapping
    from ..runstore.run import _dump
    from .app import check_llm_url

    uid = job["user_id"]
    r = Run(_inside(store, uid, p["run_dir"]))  # type: ignore[arg-type]
    llm = store.llm(uid, with_key=True)  # the owner's own settings, read at run time (never queued)
    if llm is None:
        raise RuntimeError("no LLM is configured for your account any more")
    check_llm_url(llm["base_url"])
    guides: dict[str, Path] = {}
    if p.get("guideline"):
        guides["guide"] = _inside(store, uid, p["guideline"])  # type: ignore[assignment]
    progress(f"asking {llm['model']} for label suggestions (schemas and guideline only, no corpus text)", 0.2)
    draft = Mapping.load(mapping_path(r))
    m, issues, trace = suggest_mapping(r.source_schema(), r.target_schema(), guides, llm["base_url"], llm["model"],
                                       llm.get("api_key"), draft=draft, env_fallback=False)
    progress("checking the suggestions against both schemas", 0.85)
    if not trace:
        raise RuntimeError("; ".join(i.message for i in issues) or "the LLM returned nothing")
    m.save(r.p("mapping.suggested.json"))
    _dump(r.p("llm_trace.json"), {"user_id": uid, **trace, "issues": [i.model_dump(mode="json") for i in issues]})
    return f"/runs/{p['run_id']}"


TASKS: dict[str, Callable[[Store, dict, dict[str, Any], Progress], str]] = {
    "inspect": t_inspect, "convert": t_convert, "verify": t_verify, "llm-suggest": t_llm_suggest}


def execute(store: Store, job_id: str) -> None:
    """Run a claimed (status running) job to its end; never raises."""
    import json

    job = store.job_any(job_id)
    if job is None or job["status"] != "running":
        return
    progress = Progress(store, job_id)
    try:
        fn = TASKS[job["kind"]]
        url = fn(store, job, json.loads(job.get("params") or "{}"), progress)
        store.finish_job(job_id, "done", stage="finished", progress=1.0, result_url=url)
    except Cancelled:
        store.finish_job(job_id, "failed", error="cancelled by you")
    except Exception as e:  # noqa: BLE001 - every failure is reported to the job owner
        log.warning("job %s failed: %s", job_id, traceback.format_exc())
        store.finish_job(job_id, "failed", error=short_error(e))


def short_error(e: BaseException) -> str:
    msg = str(e) or e.__class__.__name__
    return msg if len(msg) < 2000 else msg[:2000] + " …"


def child_main(data_dir: str, job_id: str) -> None:
    """Entry point of the separate process that runs one job (see :mod:`.worker`)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s task %(message)s")
    execute(Store(data_dir), job_id)

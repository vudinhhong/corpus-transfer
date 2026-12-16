"""The long operations, described by plain JSON parameters so any worker process can run them.

A task is stored as ``(kind, params)`` in the ``jobs`` table.  The web process
only *queues* it; a worker (a thread of the web process in the single-process
mode, or a separate ``corpus-transfer worker`` process with Redis) runs
:func:`execute`.  Parameters hold server-made paths only; before running, every
path is checked to lie inside the owner's own directory.
"""

from __future__ import annotations

import json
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
LABELS = {"inspect": "Inspecting", "convert": "Converting", "verify": "Verifying", "llm-suggest": "Asking the LLM",
          "hf-import": "Importing from Hugging Face", "dataset-analyse": "Analysing the dataset"}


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
    return f"/runs/{p['run_id']}?step=3"


def t_verify(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    uid = job["user_id"]
    r = Run(_inside(store, uid, p["run_dir"]))  # type: ignore[arg-type]
    r.verify(_inside(store, uid, p["observed"]), p.get("tool_version") or None, progress=progress)  # type: ignore[arg-type]
    return f"/runs/{p['run_id']}?step=4"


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
    return f"/runs/{p['run_id']}?step=2"


def t_hf_import(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    """Stream the chosen splits of a Hub dataset into a new dataset of the owner, page by page."""
    import json

    from . import hf

    uid = job["user_id"]
    ds_id = p["dataset_id"]
    if not hf.NAME.match(ds_id) or store.dataset(uid, ds_id) is not None:
        raise RuntimeError("this import already finished; start a new one")
    hub_id, source = hf.check_id(p["hub_id"]), p.get("source", "viewer")
    d = _inside(store, uid, str(store.dataset_dir(uid, ds_id)))
    assert d is not None
    token = store.hf_token(uid)  # read at run time, never stored in the task
    try:
        if d.exists():  # a retry starts over
            shutil.rmtree(d)
        (d / "data").mkdir(parents=True)
        src = "data"
        if source == "files":
            fmt, hub = p["format"], _hub_files(hub_id, p["files"], d / "data", token, progress)
            if p.get("subpath"):  # only part of the download is the corpus
                sub = (d / "data" / p["subpath"]).resolve()
                if (d / "data").resolve() not in sub.parents or not sub.exists():
                    found = sorted(x.relative_to(d / "data").as_posix() for x in (d / "data").rglob("*") if x.is_dir())
                    raise RuntimeError(f"{p['subpath']} is not in the download; folders: {', '.join(found[:20])}")
                src = sub.relative_to(d.resolve()).as_posix()
                hub["subpath"] = p["subpath"]
        else:
            fmt, hub = "hf-tokens", _hub_rows(hub_id, source, p, d / "data", token, progress)
        meta = {"source": src, "schema": None, "hub": hub}
        (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        store.add_dataset(uid, ds_id, p["name"][:200], fmt, False, size)
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)  # no half-imported dataset is left behind
        raise
    try:  # the dataset is kept even when it cannot be read in the chosen format: the page says why
        analyse_dataset(store, uid, ds_id, lambda text, frac: progress(f"analysing: {text}", None))
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001
        _analysis_failed(store, uid, ds_id, e)
    return f"/datasets/{ds_id}"


def analyse_dataset(store: Store, uid: int, ds_id: str, progress: Callable[[str, float | None], None]) -> None:
    from ..adapters.base import get_adapter
    from . import datasets as D
    from . import formats as F

    row = store.dataset(uid, ds_id)
    if row is None:
        raise RuntimeError("the dataset was deleted")
    d = _inside(store, uid, str(store.dataset_dir(uid, ds_id)))
    assert d is not None
    (d / "preview.error").unlink(missing_ok=True)
    choice = F.resolve(store, uid, row["format"])
    meta = json.loads((d / "meta.json").read_text("utf-8"))
    schema = d / meta["schema"] if meta.get("schema") else None
    if schema is None and choice.schema_text:
        shutil.rmtree(d / "preview.schema", ignore_errors=True)
        schema = choice.write_schema(d / "preview.schema")
    D.analyse(d, get_adapter(choice.base, **choice.options), schema, progress)


def _analysis_failed(store: Store, uid: int, ds_id: str, e: BaseException) -> None:
    d = store.dataset_dir(uid, ds_id)
    if d.exists():
        (d / "preview.error").write_text(short_error(e), "utf-8")


def t_dataset_analyse(store: Store, job: dict, p: dict[str, Any], progress: Progress) -> str:
    try:
        analyse_dataset(store, job["user_id"], p["dataset_id"], progress)
    except Cancelled:
        raise
    except Exception as e:
        _analysis_failed(store, job["user_id"], p["dataset_id"], e)
        raise
    return f"/datasets/{p['dataset_id']}"


def _hub_rows(hub_id: str, source: str, p: dict[str, Any], out: Path, token: str | None,
              progress: Progress) -> dict[str, Any]:
    """Token/tag rows, from the dataset viewer or the Parquet copy, written as JSONL per split."""
    from . import hf

    config = hf.check_name(p["config"], "config")
    splits = [hf.check_name(x, "split") for x in p["splits"]]
    limit = int(p.get("limit") or 0)
    layout = hf.parquet_layout(hub_id, token).get(config, {}) if source == "parquet" else {}
    counts = {}
    for i, split in enumerate(splits):
        def part(text: str, frac: float | None, i: int = i) -> None:
            progress(text, None if frac is None else (i + frac) / len(splits))

        args = (split, p["tokens_field"], p["tags_field"], p.get("tag_names") or [], out / f"{split}.jsonl",
                token, limit, part)
        if source == "parquet":
            if split not in layout:
                raise RuntimeError(f"split {split} is no longer in the Parquet copy")
            part(f"{split}: reading the Parquet copy", 0.0)
            counts[split] = hf.import_parquet_split(hub_id, layout[split], *args)
        else:
            part(f"{split}: asking the dataset viewer for rows", 0.0)
            counts[split] = hf.import_split(hub_id, config, *args)
    return {"id": hub_id, "via": source, "config": config, "splits": counts, "limit": limit or None,
            "tokens_field": p["tokens_field"], "tags_field": p["tags_field"]}


def _hub_files(hub_id: str, paths: list[str], out: Path, token: str | None, progress: Progress) -> dict[str, Any]:
    """Repository files, downloaded as they are; ZIP archives are unpacked like uploads."""
    from . import hf
    from .app import _safe_extract

    sizes = {f["path"]: f["size"] for f in hf.data_files(hub_id, token)}
    if not paths or not set(paths) <= set(sizes):
        raise RuntimeError("the chosen files are no longer in the repository")
    for f in hf.download(hub_id, paths, sizes, out, token, progress):
        if f.suffix.lower() == ".zip":
            progress(f"unpacking {f.name}", None)
            _safe_extract(f, f.with_suffix(""))
            f.unlink()
    return {"id": hub_id, "via": "files", "files": paths, "bytes": sum(sizes[x] for x in paths)}


TASKS: dict[str, Callable[[Store, dict, dict[str, Any], Progress], str]] = {
    "inspect": t_inspect, "convert": t_convert, "verify": t_verify, "llm-suggest": t_llm_suggest,
    "hf-import": t_hf_import, "dataset-analyse": t_dataset_analyse}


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

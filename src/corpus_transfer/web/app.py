"""Multi-user web interface (FastAPI + Jinja2, no build step).

Screens: choose source and target -> review mapping ->
preview & export -> verify the target tool's export.  On top of the CLI's run
directories the web server adds:

* accounts with sessions; every dataset, run, task and LLM setting is private
  to its owner (see :mod:`.store` for the privacy model);
* a per-user dataset library, reusable across runs;
* per-user LLM settings, used only for that user's own suggestion tasks;
* user-defined formats on top of the built-in ones (system formats made by
  administrators, personal formats made by each user; see :mod:`.formats`);
* background tasks for the long steps (inspect, convert, verify, LLM), whose
  state is shown live in the browser; with Redis they run in separate worker
  processes watched by heartbeats (see :mod:`.jobs` and :mod:`.worker`).
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import socket
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from .. import __version__
from ..adapters.base import get_adapter
from ..core.mapping import Mapping
from ..core.mapping.spec import InstanceDecision, RelationRule, SpanRule
from ..core.report import Report
from ..core.schema import Schema
from ..runstore.run import Run, _new_run_id
from . import formats as F
from .jobs import JobManager, JobRejected
from .store import Session, Store, User, job_public, password_problem
from .tasks import LABELS as JOB_LABELS
from .tasks import mapping_path

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STATIC = Path(__file__).parent / "static"
# Pages rendered from templates load only the app's own script and stylesheet.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
MAX_UPLOAD = 512 * 1024 * 1024
MAX_UNZIPPED = 4 * MAX_UPLOAD
MAX_ZIP_ENTRIES = 200_000
COOKIE = "ct_session"
LOGIN_WINDOW, LOGIN_MAX_FAILS = 15 * 60, 10


# --- uploads
def _safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    try:
        z = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as e:
        raise HTTPException(400, f"not a valid ZIP archive: {e}") from e
    with z:
        infos = z.infolist()
        if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise HTTPException(413, "archive too large once unpacked")
        for info in infos:
            target = (dest / info.filename).resolve()
            if target != root and root not in target.parents:
                raise HTTPException(400, f"unsafe path in archive: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)


def _clean_name(name: str | None, default: str = "upload") -> str:
    name = Path(name or default).name.strip().replace("\x00", "")
    return name if name not in ("", ".", "..") else default


async def _save_upload(up: UploadFile, dest_dir: Path, extract_zip: bool = True) -> Path:
    """Stream an upload to disk (size-limited); unpack ZIP archives safely."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = _clean_name(up.filename)
    raw = dest_dir / (name + ".part")
    size = 0
    with raw.open("wb") as out:
        while chunk := await up.read(1 << 20):
            size += len(chunk)
            if size > MAX_UPLOAD:
                out.close()
                raw.unlink(missing_ok=True)
                raise HTTPException(413, "upload too large (limit 512 MB)")
            out.write(chunk)
    if extract_zip and name.lower().endswith(".zip"):
        out_dir = dest_dir / Path(name).stem
        try:
            _safe_extract(raw, out_dir)
        finally:
            raw.unlink(missing_ok=True)
        entries = [p for p in out_dir.iterdir() if not p.name.startswith("__MACOSX")]
        return entries[0] if len(entries) == 1 and entries[0].is_dir() else out_dir
    final = dest_dir / name
    raw.replace(final)
    return final


def _has_file(up: UploadFile | None) -> bool:
    return bool(up is not None and up.filename)


def _dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else p.stat().st_size


# --- LLM endpoint check
def check_llm_url(url: str) -> str:
    """Refuse endpoints that would let a user reach the server's internal network.

    Set ``CT_LLM_ALLOW_PRIVATE=1`` when the operator runs a local model (e.g. the
    Ollama service of the Compose ``llm`` profile) on a private address.
    """
    u = urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("the endpoint must be an http(s) URL, e.g. https://api.example.com/v1")
    if os.environ.get("CT_LLM_ALLOW_PRIVATE", "") in ("1", "true", "yes"):
        return url.strip()
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))}
    except socket.gaierror as e:
        raise ValueError(f"cannot resolve {u.hostname}: {e}") from e
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise ValueError(f"{u.hostname} resolves to a non-public address ({ip}); the server administrator "
                             "must allow private endpoints (CT_LLM_ALLOW_PRIVATE=1)")
    return url.strip()


# --- app
def create_app(data_dir: str | Path, *, workers: int | None = None, allow_signup: bool | None = None,
               redis_url: str | None = None, job_backend: Any = None) -> FastAPI:
    store = Store(data_dir)
    jobs = JobManager(store, workers=workers, redis_url=redis_url, backend=job_backend)
    signup = allow_signup if allow_signup is not None else os.environ.get("CT_ALLOW_SIGNUP", "") in ("1", "true")
    _bootstrap_admin(store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        jobs.shutdown()

    app = FastAPI(title="corpus-transfer", version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.store, app.state.jobs = store, jobs
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        headers = getattr(exc, "headers", None)
        if exc.status_code in (301, 302, 303, 307) or "text/html" not in request.headers.get("accept", ""):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)
        s = session_of(request)
        resp = render(request, "error.html", s, status=exc.status_code, detail=exc.detail, code=exc.status_code)
        for k, v in (headers or {}).items():
            resp.headers[k] = v
        return resp

    @app.middleware("http")
    async def _headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.path not in ("/healthz",) and not request.url.path.startswith("/static"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    # --- helpers
    def session_of(request: Request) -> Session | None:
        return store.session(request.cookies.get(COOKIE))

    def need(request: Request) -> Session:
        s = session_of(request)
        if s is None:
            raise HTTPException(303, "login required", headers={"Location": "/login"})
        return s

    def need_admin(request: Request) -> Session:
        s = need(request)
        if not s.user.is_admin:
            raise HTTPException(404, "not found")
        return s

    def csrf(s: Session, token: str | None) -> None:
        if not token or token != s.csrf:
            raise HTTPException(403, "invalid form token; reload the page and try again")

    def render(request: Request, name: str, s: Session | None, status: int = 200, **ctx: Any):
        ctx.update(user=s.user if s else None, csrf=s.csrf if s else "", version=__version__, signup=signup,
                   active_tasks=len(store.active_jobs(s.user.id)) if s else 0, path=request.url.path,
                   queue_mode=jobs.mode)
        resp = TEMPLATES.TemplateResponse(request, name, ctx, status_code=status)
        resp.headers["Content-Security-Policy"] = CSP
        return resp

    def secure(request: Request) -> bool:
        return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"

    def login_response(request: Request, user: User) -> Response:
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, store.new_session(user), max_age=7 * 24 * 3600, httponly=True, samesite="lax",
                        secure=secure(request), path="/")
        return resp

    def own_run(s: Session, run_id: str) -> tuple[dict, Path]:
        row = store.run(s.user.id, run_id)
        if row is None:
            raise HTTPException(404, "run not found")
        return row, store.run_dir(s.user.id, run_id)

    def loaded_run(s: Session, run_id: str) -> Run:
        _, d = own_run(s, run_id)
        if not _inspected(d):
            raise HTTPException(409, "the run is not ready yet")
        return Run(d)

    def submit(s: Session, run_id: str | None, kind: str, params: dict[str, Any]) -> RedirectResponse:
        try:
            jid = jobs.submit(s.user.id, run_id, kind, params)
        except JobRejected as e:
            raise HTTPException(409, str(e)) from e
        return RedirectResponse(f"/jobs/{jid}", status_code=303)

    def fmt(s: Session, ref: str, what: str) -> F.FormatChoice:
        try:
            return F.resolve(store, s.user.id, ref)
        except KeyError as e:
            raise HTTPException(400, f"{what}: {e.args[0]}") from e

    def format_ctx(s: Session) -> dict[str, Any]:
        """Formats for pickers: grouped choices, plus their hints as JSON for the upload fields."""
        ch = F.choices(store, s.user.id)
        groups: dict[str, list[dict[str, Any]]] = {}
        for c in ch:
            groups.setdefault(c.group, []).append(c.as_dict())
        hints = {c["ref"]: {"input": c["input_hint"],
                            "schema": (f"Optional: the schema saved with this format ({c['schema_name']}) is used "
                                       "unless you upload another one.") if c["has_schema"] else c["schema_hint"]}
                 for g in groups.values() for c in g}
        return {"format_groups": groups, "format_hints": json.dumps(hints, ensure_ascii=False)}

    def title(s: Session, ref: str) -> str:
        return F.title_of(store, s.user.id, ref)

    # --- public
    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok", "version": __version__, "queue": jobs.mode}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if session_of(request):
            return RedirectResponse("/", status_code=303)
        return render(request, "login.html", None, no_users=store.count_users() == 0)

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...)):
        ip = request.client.host if request.client else "?"  # real client IP: the server trusts the proxy headers
        name = username.strip().lower()
        key, ukey = f"login:{ip}:{name}", f"login:*:{name}"
        b = jobs.backend
        if b.hits(key, LOGIN_WINDOW) >= LOGIN_MAX_FAILS or b.hits(ukey, LOGIN_WINDOW) >= 3 * LOGIN_MAX_FAILS:
            return render(request, "login.html", None, status=429,
                          error="Too many failed attempts. Try again in 15 minutes.")
        user = store.authenticate(username.strip(), password)
        if user is None:
            b.hit(key, LOGIN_WINDOW)
            b.hit(ukey, LOGIN_WINDOW)
            return render(request, "login.html", None, status=401, error="Wrong user name or password.")
        b.clear(key)
        b.clear(ukey)
        return login_response(request, user)

    @app.get("/signup", response_class=HTMLResponse)
    def signup_page(request: Request):
        if not signup:
            raise HTTPException(404, "not found")
        return render(request, "signup.html", None)

    @app.post("/signup")
    def do_signup(request: Request, username: str = Form(...), password: str = Form(...),
                  password2: str = Form(...)):
        if not signup:
            raise HTTPException(404, "not found")
        if password != password2:
            return render(request, "signup.html", None, status=400, error="The passwords differ.")
        try:
            user = store.create_user(username.strip(), password)
        except ValueError as e:
            return render(request, "signup.html", None, status=400, error=str(e))
        return login_response(request, user)

    @app.post("/logout")
    def logout(request: Request, csrf_token: str = Form("", alias="csrf")):
        s = session_of(request)
        if s:
            csrf(s, csrf_token)
            store.end_session(request.cookies.get(COOKIE))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # --- runs
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, new: str = ""):
        s = session_of(request)
        if s is None:
            return RedirectResponse("/login", status_code=303)
        jobs.maybe_reap()
        active = {j["run_id"]: j for j in store.active_jobs(s.user.id) if j["run_id"]}
        runs = []
        for row in store.runs(s.user.id):
            d = store.run_dir(s.user.id, row["id"])
            rep = Report.load(d / "report.json") if (d / "report.json").exists() else None
            job = active.get(row["id"])
            runs.append({**row, "ready": _inspected(d), "job": job_public(job) if job else None,
                         "state": run_state(d, job, rep), "summary": rep.summary if rep else {},
                         "created": _ts(row["created_at"]), "source_title": title(s, row["source_format"]),
                         "target_title": title(s, row["target_format"])})
        stats = {"runs": len(runs), "verified": sum(r["state"]["key"] == "verified" for r in runs),
                 "attention": sum(r["state"]["tone"] in ("danger", "warning") for r in runs),
                 "active": len(store.active_jobs(s.user.id))}
        return render(request, "index.html", s, runs=runs, datasets=[
            {**d, "format_title": title(s, d["format"])} for d in store.datasets(s.user.id)],
            stats=stats, open_new=bool(new), **format_ctx(s))

    @app.post("/runs")
    async def new_run(request: Request, csrf_token: str = Form(..., alias="csrf"), name: str = Form(""),
                      note: str = Form(""), dataset_id: str = Form(""), source: UploadFile | None = File(None),
                      source_format: str = Form("brat"), target_format: str = Form("labelstudio"),
                      target_schema: UploadFile | None = File(None), source_schema: UploadFile | None = File(None)):
        s = need(request)
        csrf(s, csrf_token)
        tgt = fmt(s, target_format, "target format")
        rid = _new_run_id()
        d = store.run_dir(s.user.id, rid)
        up = d / "uploads"
        sschema = None
        try:
            if dataset_id:
                ds = store.dataset(s.user.id, dataset_id)
                if ds is None:
                    raise HTTPException(404, "dataset not found")
                src_fmt = fmt(s, ds["format"], "dataset format")
                dsd = store.dataset_dir(s.user.id, dataset_id)
                meta = json.loads((dsd / "meta.json").read_text("utf-8"))
                src = up / "source" / Path(meta["source"]).name
                src.parent.mkdir(parents=True, exist_ok=True)
                (shutil.copytree if (dsd / meta["source"]).is_dir() else shutil.copy2)(dsd / meta["source"], src)
                if meta.get("schema"):
                    sschema = up / "source_schema" / Path(meta["schema"]).name
                    sschema.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dsd / meta["schema"], sschema)
                source_ref = ds["format"]
                label = name.strip() or ds["name"]
            elif _has_file(source):
                src_fmt = fmt(s, source_format, "source format")
                src = await _save_upload(source, up / "source")  # type: ignore[arg-type]
                source_ref = source_format
                label = name.strip() or _clean_name(source.filename)  # type: ignore[union-attr]
            else:
                raise HTTPException(400, "choose a dataset or upload a source corpus")
            tschema = await _save_upload(target_schema, up / "target_schema", False) if _has_file(target_schema) \
                else None
            if _has_file(source_schema):
                sschema = await _save_upload(source_schema, up / "source_schema", False)  # type: ignore[arg-type]
            # no schema file: use the one saved with the format definition, if any
            if tschema is None:
                tschema = tgt.write_schema(up / "target_schema")
            if sschema is None:
                sschema = src_fmt.write_schema(up / "source_schema")
        except HTTPException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        store.add_run(s.user.id, rid, label[:200], source_ref, tgt.ref, dataset_id or None)
        if note.strip():
            store.update_run(s.user.id, rid, note=note.strip()[:2000])
        return submit(s, rid, "inspect", {
            "run_id": rid, "run_dir": str(d), "source": str(src), "source_format": src_fmt.base,
            "source_options": src_fmt.options, "source_schema": str(sschema) if sschema else None,
            "target_format": tgt.base, "target_options": tgt.options,
            "target_schema": str(tschema) if tschema else None})

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def show_run(request: Request, run_id: str):
        s = need(request)
        row, d = own_run(s, run_id)
        jobs.maybe_reap()
        active = store.active_jobs(s.user.id, run_id)
        recent = [j for j in store.jobs(s.user.id, 200) if j["run_id"] == run_id][:5]
        titles = {"source_title": title(s, row["source_format"]), "target_title": title(s, row["target_format"])}
        if not _inspected(d):
            return render(request, "run_pending.html", s, row=row, job=job_public(active[0]) if active else None,
                          recent=[job_public(j) for j in recent], run_id=run_id, **titles, **format_ctx(s))
        r = Run(d)
        mapping = Mapping.load(mapping_path(r))
        src: Schema = r.source_schema()
        tgt: Schema = r.target_schema()
        notes = json.loads(r.p("mapping.draft.notes.json").read_text("utf-8")) \
            if r.p("mapping.draft.notes.json").exists() else []
        counts = {(n["kind"], n["label"]): n["count"] for n in notes}
        rows = []
        for rule in mapping.span_rules:
            rows.append({"kind": "span", "rule": rule, "count": counts.get(("span", rule.source_label), 0),
                         "targets": sorted(tgt.span_types), "actions": ["rename", "drop", "manual_review"]})
        for rule in mapping.relation_rules:
            rt = src.relation_types.get(rule.source_label)
            rows.append({"kind": "relation", "rule": rule, "count": counts.get(("relation", rule.source_label), 0),
                         "targets": sorted(tgt.relation_types), "patterns": rt.observed_patterns if rt else [],
                         "actions": ["rename", "rename_and_swap", "drop", "manual_review"]})
        rep = Report.load(r.p("report.json")) if r.p("report.json").exists() else None
        llm = store.llm(s.user.id)
        job = active[0] if active else None
        pending = sum(1 for x in rows if x["rule"].action == "manual_review")
        return render(request, "run.html", s, run=r, row=row, run_id=run_id, rows=rows, mapping=mapping, report=rep,
                      state=run_state(d, job, rep), steps=run_steps(d, rep, pending, mapping),
                      outcomes=_outcomes(rep), pending=pending, created=_ts(row["created_at"]),
                      has_pkg=r.p("target").exists(), has_draft=r.p("target_draft").exists(), gen_config=any((r.p(d) / "labeling_config.xml").exists() for d in ("target", "target_draft")),
                      open_vocab=bool(tgt.controls.get("open_vocabulary")),
                      approved=r.p("mapping.approved.json").exists(),
                      mapping_source=mapping_path(r).name, llm=llm,
                      job=job_public(job) if job else None, recent=[job_public(j) for j in recent],
                      decisions_json=json.dumps([x.model_dump(exclude_none=True) for x in mapping.instance_decisions],
                                                ensure_ascii=False, indent=1) if mapping.instance_decisions else "",
                      blocking=[i for i in (rep.issues if rep else []) if i.is_blocking][:200],
                      **titles, **format_ctx(s))

    @app.post("/runs/{run_id}/edit")
    def edit_run(request: Request, run_id: str, csrf_token: str = Form(..., alias="csrf"), name: str = Form(...),
                 note: str = Form("")):
        s = need(request)
        csrf(s, csrf_token)
        own_run(s, run_id)
        if not name.strip():
            raise HTTPException(400, "give the run a name")
        store.update_run(s.user.id, run_id, name=name.strip()[:200], note=note.strip()[:2000])
        return RedirectResponse(f"/runs/{run_id}", status_code=303)

    @app.post("/runs/{run_id}/retarget")
    async def retarget(request: Request, run_id: str, csrf_token: str = Form(..., alias="csrf"),
                       target_format: str = Form(...), target_schema: UploadFile | None = File(None),
                       keep_schema: str = Form("")):
        """Inspect the same source again for another target (or a new target schema); the mapping restarts."""
        s = need(request)
        csrf(s, csrf_token)
        row, d = own_run(s, run_id)
        if store.active_jobs(s.user.id, run_id):
            raise HTTPException(409, "a task is still running on this run; wait until it finishes")
        cfg_path = d / "run.json"
        if not cfg_path.exists():
            raise HTTPException(409, "the run has no inspected source to start from")
        cfg = json.loads(cfg_path.read_text("utf-8"))
        tgt = fmt(s, target_format, "target format")
        up = d / "uploads"
        if _has_file(target_schema):
            shutil.rmtree(up / "target_schema", ignore_errors=True)
            tschema: Path | None = await _save_upload(target_schema, up / "target_schema", False)  # type: ignore[arg-type]
        elif keep_schema and cfg.get("target_schema") and tgt.ref == row["target_format"]:
            tschema = Path(cfg["target_schema"])
        else:  # the schema saved with the format definition, if any
            shutil.rmtree(up / "target_schema", ignore_errors=True)
            tschema = tgt.write_schema(up / "target_schema")
        store.update_run(s.user.id, run_id, target_format=tgt.ref)
        return submit(s, run_id, "inspect", {
            "run_id": run_id, "run_dir": str(d), "source": cfg["source"], "source_format": cfg["source_format"],
            "source_options": cfg.get("source_options") or {}, "source_schema": cfg.get("source_schema"),
            "target_format": tgt.base, "target_options": tgt.options,
            "target_schema": str(tschema) if tschema else None, "reset": True})

    @app.post("/runs/{run_id}/mapping")
    async def save_mapping(request: Request, run_id: str):
        s = need(request)
        form = await request.form()
        csrf(s, str(form.get("csrf") or ""))
        r = loaded_run(s, run_id)
        if store.active_jobs(s.user.id, run_id):
            raise HTTPException(409, "a task is still running on this run; wait until it finishes")
        base = Mapping.load(mapping_path(r))
        spans, rels = [], []
        for key in form.keys():
            if not key.startswith("action::"):
                continue
            _, kind, label = key.split("::", 2)
            action = str(form[key])
            target = str(form.get(f"target::{kind}::{label}") or "").strip() or None
            note = str(form.get(f"note::{kind}::{label}") or "").strip() or None
            try:
                if kind == "span":
                    spans.append(SpanRule(source_label=label, action=action, target_label=target, note=note))
                else:
                    rels.append(RelationRule(source_label=label, action=action, target_label=target, note=note))
            except ValueError as e:
                raise HTTPException(400, f"{kind} {label}: {e}") from e
        decisions: list[InstanceDecision] = []
        extra = str(form.get("decisions") or "").strip()
        if extra:
            try:
                decisions = [InstanceDecision.model_validate(x) for x in json.loads(extra)]
            except (ValueError, TypeError) as e:
                raise HTTPException(400, f"instance decisions: {e}") from e
        m = base.model_copy(update={"span_rules": spans, "relation_rules": rels, "instance_decisions": decisions})
        m.provenance.approved_by = s.user.username
        m.provenance.approved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        m.source_schema.sha256 = r.source_schema().sha256()
        m.target_schema.sha256 = r.target_schema().sha256()
        Mapping.model_validate(m.model_dump())
        m.save(r.p("mapping.approved.json"))
        if not form.get("convert"):
            return RedirectResponse(f"/runs/{run_id}", status_code=303)
        return submit(s, run_id, "convert", {"run_id": run_id, "run_dir": str(r.dir)})

    @app.post("/runs/{run_id}/suggest")
    async def suggest(request: Request, run_id: str, csrf_token: str = Form(..., alias="csrf"),
                      guideline: UploadFile | None = File(None)):
        s = need(request)
        csrf(s, csrf_token)
        r = loaded_run(s, run_id)
        if store.llm(s.user.id) is None:
            raise HTTPException(400, "configure your LLM endpoint in Settings first")
        gp = None
        if _has_file(guideline):
            gp = await _save_upload(guideline, r.p("uploads") / "guidelines", False)  # type: ignore[arg-type]
        return submit(s, run_id, "llm-suggest", {"run_id": run_id, "run_dir": str(r.dir),
                                                 "guideline": str(gp) if gp else None})

    @app.post("/runs/{run_id}/verify")
    async def do_verify(request: Request, run_id: str, csrf_token: str = Form(..., alias="csrf"),
                        observed: UploadFile = File(...), tool_version: str = Form("")):
        s = need(request)
        csrf(s, csrf_token)
        r = loaded_run(s, run_id)
        if store.active_jobs(s.user.id, run_id):
            raise HTTPException(409, "a task is still running on this run; wait until it finishes")
        path = await _save_upload(observed, r.p("uploads") / f"observed-{uuid.uuid4().hex[:6]}")
        return submit(s, run_id, "verify", {"run_id": run_id, "run_dir": str(r.dir), "observed": str(path),
                                            "tool_version": tool_version.strip()[:100]})

    @app.post("/runs/{run_id}/delete")
    def delete_run(request: Request, run_id: str, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        own_run(s, run_id)
        if store.active_jobs(s.user.id, run_id):
            raise HTTPException(409, "a task is still running on this run")
        store.delete_run(s.user.id, run_id)
        return RedirectResponse("/", status_code=303)

    @app.get("/runs/{run_id}/report", response_class=HTMLResponse)
    def report(request: Request, run_id: str):
        s = need(request)
        r = loaded_run(s, run_id)
        if not r.p("report.html").exists():
            raise HTTPException(404, "no report yet")
        return FileResponse(r.p("report.html"), media_type="text/html")

    @app.get("/runs/{run_id}/download/{what}")
    def download(request: Request, run_id: str, what: str):
        s = need(request)
        r = loaded_run(s, run_id)
        files = {"report.json": "report.json", "mapping": "mapping.approved.json", "manifest": "run-manifest.json",
                 "draft-mapping": "mapping.draft.json", "suggested-mapping": "mapping.suggested.json",
                 "llm-trace": "llm_trace.json"}
        if what == "labeling-config":
            for d in ("target", "target_draft"):
                if (r.p(d) / "labeling_config.xml").exists():
                    return FileResponse(r.p(d) / "labeling_config.xml", media_type="application/xml",
                                        filename=f"{run_id}-labeling_config.xml")
            raise HTTPException(404, "no generated labeling config")
        if what in files and r.p(files[what]).exists():
            return FileResponse(r.p(files[what]), filename=f"{run_id}-{files[what]}")
        if what in ("package", "draft-package"):
            d = r.p("target" if what == "package" else "target_draft")
            if not d.exists():
                raise HTTPException(404, "no package")
            if r.config.target_format == "labelstudio":
                return FileResponse(d / "target_import.json", filename=f"{run_id}-target_import.json")
            files_in = [f for f in sorted(d.rglob("*")) if f.is_file()]
            if len(files_in) == 1:  # one file (JSONL, BioC collection...): no ZIP needed
                return FileResponse(files_in[0], filename=f"{run_id}-{files_in[0].name}")
            zpath = r.p(f"{d.name}.zip")
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                for f in files_in:
                    z.write(f, f.relative_to(d).as_posix())
            return FileResponse(zpath, media_type="application/zip", filename=f"{run_id}-{d.name}.zip")
        raise HTTPException(404, "unknown file")

    # --- jobs
    def job_view(j: dict[str, Any]) -> dict[str, Any]:
        v = job_public(j)
        v["label"] = JOB_LABELS.get(j["kind"], j["kind"])
        if j["status"] == "queued":
            v["queue_position"] = store.queue_position(j)
        return v

    @app.get("/jobs", response_class=HTMLResponse)
    def job_list(request: Request):
        s = need(request)
        jobs.maybe_reap()
        names = {r["id"]: r["name"] for r in store.runs(s.user.id)}
        rows = [{**job_view(j), "run_name": names.get(j["run_id"] or "", ""), "created": _ts(j["created_at"])}
                for j in store.jobs(s.user.id, 100)]
        return render(request, "jobs.html", s, jobs=rows, workers_online=_workers_online(jobs))

    @app.get("/jobs/{job_id}.json")
    def job_json(request: Request, job_id: str):
        s = session_of(request)
        if s is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        jobs.maybe_reap()
        j = store.job(s.user.id, job_id)
        if j is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        v = job_view(j)
        if j["status"] == "queued":
            v["workers_online"] = _workers_online(jobs)
        return v

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: str):
        s = need(request)
        jobs.maybe_reap()
        j = store.job(s.user.id, job_id)
        if j is None:
            raise HTTPException(404, "task not found")
        if j["status"] == "done" and j["result_url"]:
            return RedirectResponse(j["result_url"], status_code=303)
        run = store.run(s.user.id, j["run_id"]) if j["run_id"] else None
        return render(request, "job.html", s, job=job_view(j), run=run, workers_online=_workers_online(jobs))

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(request: Request, job_id: str, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        if store.job(s.user.id, job_id) is None:
            raise HTTPException(404, "task not found")
        jobs.cancel(s.user.id, job_id)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/retry")
    def retry_job(request: Request, job_id: str, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        j = store.job(s.user.id, job_id)
        if j is None or j["status"] != "failed":
            raise HTTPException(404, "no failed task to retry")
        if j["run_id"] and store.run(s.user.id, j["run_id"]) is None:
            raise HTTPException(409, "the run of this task was deleted")
        return submit(s, j["run_id"], j["kind"], json.loads(j.get("params") or "{}"))

    # --- datasets
    @app.get("/datasets", response_class=HTMLResponse)
    def datasets(request: Request, new: str = ""):
        s = need(request)
        rows = [{**d, "created": _ts(d["created_at"]), "size": _human(d["size_bytes"]),
                 "format_title": title(s, d["format"])} for d in store.datasets(s.user.id)]
        return render(request, "datasets.html", s, datasets=rows, open_new=bool(new), **format_ctx(s))

    @app.post("/datasets")
    async def add_dataset(request: Request, csrf_token: str = Form(..., alias="csrf"), name: str = Form(""),
                          fmt_ref: str = Form("brat", alias="format"), data: UploadFile = File(...),
                          schema_file: UploadFile | None = File(None, alias="schema")):
        s = need(request)
        csrf(s, csrf_token)
        fmt(s, fmt_ref, "format")
        if not _has_file(data):
            raise HTTPException(400, "choose a file")
        ds_id = uuid.uuid4().hex[:12]
        d = store.dataset_dir(s.user.id, ds_id)
        try:
            src = await _save_upload(data, d / "data")
            meta = {"source": src.relative_to(d).as_posix(), "schema": None}
            if _has_file(schema_file):
                sp = await _save_upload(schema_file, d / "schema", False)  # type: ignore[arg-type]
                meta["schema"] = sp.relative_to(d).as_posix()
        except HTTPException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        store.add_dataset(s.user.id, ds_id, (name.strip() or _clean_name(data.filename))[:200], fmt_ref,
                          bool(meta["schema"]), _dir_size(d))
        return RedirectResponse("/datasets", status_code=303)

    @app.post("/datasets/{ds_id}/delete")
    def delete_dataset(request: Request, ds_id: str, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        if not store.delete_dataset(s.user.id, ds_id):
            raise HTTPException(404, "dataset not found")
        return RedirectResponse("/datasets", status_code=303)

    # --- formats
    def definition_form(form: Any) -> tuple[str, str, str, str, dict[str, str]]:
        base = str(form.get("base") or "")
        prefix = f"opt::{base}::"
        options = {k[len(prefix):]: str(v) for k, v in form.multi_items() if k.startswith(prefix)}
        return (str(form.get("key") or "").strip().lower(), str(form.get("title") or "").strip()[:120],
                str(form.get("description") or "").strip()[:1000], base, options)

    def formats_page(request: Request, s: Session, owner: int, status: int = 200, **extra: Any):
        defs = store.formats(owner)
        bases = []
        for n in sorted(F.builtin_names(), key=lambda n: (n not in F.DEFINABLE_FIRST, n)):
            c = F.builtin_caps(n)
            bases.append({"name": n, "title": F.BUILTIN_TITLES.get(n, (n, ""))[0], "description": c.description,
                          "schema_hint": c.schema_hint or "A label list: one label per line, relations as "
                                                          "'relation: NAME' (or JSON).",
                          "options": [{"key": k, "help": h, "default": c.defaults.get(k, "")}
                                      for k, h in c.options.items()]})
        ctx = {"defs": [{**d, "updated": _ts(d["updated_at"])} for d in defs], "bases": bases,
               "builtins": [c.as_dict() for c in F.builtin_choices(store, include_disabled=owner == 0)],
               "system_defs": [c.as_dict() for c in F._defined(store.formats(0), "sys", "System")] if owner else [],
               "scope": "system" if owner == 0 else "mine", "system": owner == 0,
               "fmt_action": "/admin/formats" if owner == 0 else "/formats", **extra}
        return render(request, "formats.html", s, status=status, **ctx)

    async def save_definition(request: Request, s: Session, owner: int, back: str):
        form = await request.form()
        csrf(s, str(form.get("csrf") or ""))
        key, ttl, desc, base, options = definition_form(form)
        old_key = str(form.get("old_key") or "") or None
        schema_text, uploaded = str(form.get("schema_text") or ""), ""
        upl = form.get("schema_file")
        if hasattr(upl, "filename") and upl.filename:  # type: ignore[union-attr]
            raw = await upl.read(F.MAX_SCHEMA_LEN + 1)  # type: ignore[union-attr]
            uploaded = upl.filename  # type: ignore[union-attr]
            schema_text = raw.decode("utf-8", errors="replace") if len(raw) <= F.MAX_SCHEMA_LEN else "x" * (
                F.MAX_SCHEMA_LEN + 1)
        try:
            cleaned = F.clean_definition(key, ttl, base, options)
            sname, stext = F.clean_schema(base, cleaned, schema_text, uploaded)
            store.save_format(owner, key, ttl, desc, base, cleaned, old_key=old_key, schema_name=sname,
                              schema_text=stext)
        except (ValueError, KeyError) as e:
            draft = {"key": key, "title": ttl, "description": desc, "base": base, "options": options,
                     "old_key": old_key or "", "schema_text": schema_text[:F.MAX_SCHEMA_LEN]}
            return formats_page(request, s, owner, status=400, error=str(e), draft=draft)
        return RedirectResponse(f"{back}?msg=saved+{key}", status_code=303)

    async def test_definition(request: Request, s: Session, owner: int):
        form = await request.form()
        csrf(s, str(form.get("csrf") or ""))
        key, ttl, desc, base, options = definition_form(form)
        draft = {"key": key, "title": ttl, "description": desc, "base": base, "options": options,
                 "old_key": str(form.get("old_key") or ""), "schema_text": str(form.get("schema_text") or "")}
        sample = form.get("sample")
        if not hasattr(sample, "filename") or not sample.filename:  # type: ignore[union-attr]
            return formats_page(request, s, owner, status=400, error="choose a sample file to test", draft=draft)
        tmp = store.user_dir(s.user.id) / "tmp" / uuid.uuid4().hex[:10]
        try:
            try:
                cleaned = F.clean_definition("sample-test", "sample test", base, options)  # only the options matter
                path = await _save_upload(sample, tmp, extract_zip=True)  # type: ignore[arg-type]
                if _dir_size(path) > MAX_SAMPLE:
                    raise ValueError("the sample is larger than 20 MB; test with a smaller excerpt")
                result = await run_in_threadpool(_sample_test, base, cleaned, path)
            except (ValueError, OSError) as e:
                return formats_page(request, s, owner, status=400, error=f"test failed: {e}", draft=draft)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return formats_page(request, s, owner, draft=draft, test=result)

    @app.get("/formats", response_class=HTMLResponse)
    def my_formats(request: Request, msg: str = ""):
        s = need(request)
        return formats_page(request, s, s.user.id, msg=msg)

    @app.post("/formats")
    async def save_my_format(request: Request):
        s = need(request)
        return await save_definition(request, s, s.user.id, "/formats")

    @app.post("/formats/test")
    async def test_my_format(request: Request):
        s = need(request)
        return await test_definition(request, s, s.user.id)

    @app.post("/formats/{key}/delete")
    def delete_my_format(request: Request, key: str, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        if not store.delete_format(s.user.id, key):
            raise HTTPException(404, "format not found")
        return RedirectResponse(f"/formats?msg=deleted+{key}", status_code=303)

    @app.get("/admin/formats", response_class=HTMLResponse)
    def admin_formats(request: Request, msg: str = ""):
        s = need_admin(request)
        return formats_page(request, s, 0, msg=msg)

    @app.post("/admin/formats")
    async def save_system_format(request: Request):
        s = need_admin(request)
        return await save_definition(request, s, 0, "/admin/formats")

    @app.post("/admin/formats/test")
    async def test_system_format(request: Request):
        s = need_admin(request)
        return await test_definition(request, s, 0)

    @app.post("/admin/formats/{key}/delete")
    def delete_system_format(request: Request, key: str, csrf_token: str = Form(..., alias="csrf")):
        s = need_admin(request)
        csrf(s, csrf_token)
        if not store.delete_format(0, key):
            raise HTTPException(404, "format not found")
        return RedirectResponse(f"/admin/formats?msg=deleted+{key}", status_code=303)

    @app.post("/admin/formats/builtin/{name}/{action}")
    def toggle_builtin(request: Request, name: str, action: str, csrf_token: str = Form(..., alias="csrf")):
        s = need_admin(request)
        csrf(s, csrf_token)
        if name not in F.builtin_names() or action not in ("enable", "disable"):
            raise HTTPException(404, "not found")
        off = F.disabled_builtins(store)
        (off.add if action == "disable" else off.discard)(name)
        store.set_setting("disabled_builtin_formats", sorted(off))
        return RedirectResponse(f"/admin/formats?msg={action}d+{name}", status_code=303)

    # --- settings
    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request, msg: str = ""):
        s = need(request)
        return render(request, "settings.html", s, llm=store.llm(s.user.id), msg=msg,
                      allow_private=os.environ.get("CT_LLM_ALLOW_PRIVATE", "") in ("1", "true", "yes"))

    @app.post("/settings/password")
    def change_password(request: Request, csrf_token: str = Form(..., alias="csrf"), current: str = Form(...),
                        new: str = Form(...), new2: str = Form(...)):
        s = need(request)
        csrf(s, csrf_token)
        if store.authenticate(s.user.username, current) is None:
            return render(request, "settings.html", s, status=400, llm=store.llm(s.user.id),
                          error="The current password is wrong.")
        problem = password_problem(new) or ("The new passwords differ." if new != new2 else None)
        if problem:
            return render(request, "settings.html", s, status=400, llm=store.llm(s.user.id), error=problem)
        store.set_password(s.user.id, new)  # ends every session of this user
        return login_response(request, s.user)

    @app.post("/settings/llm")
    def save_llm(request: Request, csrf_token: str = Form(..., alias="csrf"), base_url: str = Form(...),
                 model: str = Form(...), api_key: str = Form(""), keep_key: str = Form("")):
        s = need(request)
        csrf(s, csrf_token)
        try:
            url = check_llm_url(base_url)
        except ValueError as e:
            return render(request, "settings.html", s, status=400, llm=store.llm(s.user.id), error=str(e))
        if not model.strip():
            return render(request, "settings.html", s, status=400, llm=store.llm(s.user.id),
                          error="Give the model name.")
        store.set_llm(s.user.id, url, model.strip(), api_key.strip() or None, keep_key == "1" and not api_key)
        return RedirectResponse("/settings?msg=LLM+settings+saved", status_code=303)

    @app.post("/settings/llm/clear")
    def clear_llm(request: Request, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        store.clear_llm(s.user.id)
        return RedirectResponse("/settings?msg=LLM+settings+removed", status_code=303)

    # --- admin (accounts only, never user data)
    def admin_page(request: Request, s: Session, status: int = 200, **extra: Any):
        users = [{"u": u, "created": _ts(u.created_at)} for u in store.list_users()]
        return render(request, "admin.html", s, status=status, users=users, **extra)

    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request, msg: str = ""):
        s = need_admin(request)
        return admin_page(request, s, msg=msg)

    @app.post("/admin/users")
    def admin_create(request: Request, csrf_token: str = Form(..., alias="csrf"), username: str = Form(...),
                     password: str = Form(...), is_admin: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        try:
            store.create_user(username.strip(), password, is_admin == "1")
        except ValueError as e:
            return admin_page(request, s, status=400, error=str(e), open_new=True, draft_name=username.strip())
        return RedirectResponse(f"/admin?msg=created+{username.strip()}", status_code=303)

    @app.post("/admin/users/{user_id}/{action}")
    def admin_action(request: Request, user_id: int, action: str, csrf_token: str = Form(..., alias="csrf"),
                     password: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        u = store.get_user(user_id)
        if u is None:
            raise HTTPException(404, "user not found")
        last_admin = u.is_admin and not u.disabled and store.count_admins() <= 1
        if action in ("disable", "delete", "revoke-admin") and (u.id == s.user.id or last_admin):
            raise HTTPException(400, "you cannot remove your own access or the last administrator")
        if action == "disable":
            store.set_disabled(user_id, True)
        elif action == "enable":
            store.set_disabled(user_id, False)
        elif action == "grant-admin":
            store.set_admin(user_id, True)
        elif action == "revoke-admin":
            store.set_admin(user_id, False)
        elif action == "reset-password":
            try:
                store.set_password(user_id, password)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        elif action == "delete":
            if store.active_jobs(user_id):
                raise HTTPException(409, "the user has running tasks; try again later")
            store.delete_user(user_id)
        else:
            raise HTTPException(404, "unknown action")
        return RedirectResponse(f"/admin?msg={action}+{u.username}", status_code=303)

    @app.get("/admin/system", response_class=HTMLResponse)
    def admin_system(request: Request):
        """Queue and worker health; counts only (no task belongs to the administrator)."""
        s = need_admin(request)
        jobs.maybe_reap()
        b = jobs.backend
        try:
            ws, qlen, ok = b.workers(), b.queue_length(), b.ping()
        except Exception as e:  # noqa: BLE001 - show the problem instead of a 500
            ws, qlen, ok = [], None, False
            err = str(e)
        else:
            err = ""
        day = time.time() - 24 * 3600
        return render(request, "system.html", s, mode=jobs.mode, workers=ws, queue_length=qlen, backend_ok=ok,
                      backend_error=err, counts_now=store.job_counts(), counts_day=store.job_counts(day),
                      running=len(store.jobs_with_status("running")), per_user=jobs.per_user,
                      formats_count=len(F.builtin_names()))

    return app


def _workers_online(jobs: JobManager) -> int:
    try:
        return sum(1 for w in jobs.backend.workers() if not w.get("stopping"))
    except Exception:  # noqa: BLE001
        return 0


MAX_SAMPLE = 20 * 1024 * 1024


def _sample_test(base: str, options: dict[str, str], path: Path) -> dict[str, Any]:
    """Read a sample with a draft definition and summarise what came out."""
    ad = get_adapter(base, **options)
    rr = ad.read(path)
    c = rr.corpus
    first = c.documents[0] if c.documents else None
    preview = None
    if first is not None:
        preview = {"id": first.document_id, "text": first.text[:400] + ("…" if len(first.text) > 400 else ""),
                   "spans": [{"label": s.label, "text": s.covered_text(first.text)[:80]} for s in first.spans[:8]],
                   "relations": [{"label": r.label, "source": r.source, "target": r.target}
                                 for r in first.relations[:5]]}
    labels = c.labels()
    return {"stats": c.stats(), "span_labels": list(labels["spans"].items())[:20],
            "relation_labels": list(labels["relations"].items())[:20],
            "issues": [{"code": i.code.value, "severity": i.severity, "message": i.message,
                        "where": (i.origin.locator if i.origin else None) or i.document_id or ""}
                       for i in rr.issues[:8]], "issue_count": len(rr.issues), "preview": preview}


def _bootstrap_admin(store: Store) -> None:
    """Create the first administrator from CT_ADMIN_USER / CT_ADMIN_PASSWORD when there is no account."""
    user, pw = os.environ.get("CT_ADMIN_USER"), os.environ.get("CT_ADMIN_PASSWORD")
    if user and pw and store.count_users() == 0:
        try:
            store.create_user(user, pw, is_admin=True)
        except ValueError:  # another web process created it first
            pass


OUTCOME_LABELS = {"preserved": "Preserved", "approved_change": "Approved change", "blocked": "Blocked",
                  "unexpected_difference": "Unexpected difference", "ambiguous": "Ambiguous",
                  "not_compared": "Not compared", "not_verified_after_import": "Not yet verified after import"}


def _inspected(d: Path) -> bool:
    """Inspection finished: run.json is written first, the manifest last."""
    return (d / "run.json").exists() and (d / "run-manifest.json").exists()


def run_state(d: Path, job: dict | None, rep: Report | None) -> dict[str, Any]:
    """One status for a run, used for its badge: what happened last and what the user should do next."""
    def st(key: str, label: str, tone: str, busy: bool = False) -> dict[str, Any]:
        return {"key": key, "label": label, "tone": tone, "busy": busy}

    if job:
        label = JOB_LABELS.get(job["kind"], job["kind"])
        return st("busy", label if job["status"] == "running" else f"{label} · queued", "info", True)
    if not _inspected(d):
        return st("failed", "Inspection failed", "danger")
    if rep and rep.verification_level == "post_import":
        return st("verified", "Verified after import", "success") if rep.exit_code == 0 else \
            st("verify-failed", "Verification found problems", "danger")
    if (d / "target").exists():
        return st("ready", "Ready to import", "primary")
    if (d / "target_draft").exists():
        return st("blocked", "Blocked", "danger")
    if (d / "mapping.approved.json").exists():
        return st("approved", "Mapping approved", "info")
    if (d / "mapping.suggested.json").exists():
        return st("review", "Review LLM suggestions", "warning")
    return st("review", "Review mapping", "warning")


def run_steps(d: Path, rep: Report | None, pending: int, mapping: Mapping) -> list[dict[str, Any]]:
    """The four steps of the workflow with their state: done | current | error | todo."""
    approved = (d / "mapping.approved.json").exists()
    pkg, draft = (d / "target").exists(), (d / "target_draft").exists()
    post = bool(rep and rep.verification_level == "post_import")
    ok = bool(post and rep and rep.exit_code == 0)
    blocking = rep.summary.get("blocking", 0) if rep else 0
    return [
        {"n": 1, "id": "overview", "title": "Inspect", "state": "done", "desc": "Source read and checked"},
        {"n": 2, "id": "mapping", "title": "Review mapping", "state": "done" if approved and not pending else "current",
         "desc": (f"Approved by {mapping.provenance.approved_by}" if approved and not pending
                  else f"{pending} label(s) to decide" if pending else "Ready to approve")},
        {"n": 3, "id": "export", "title": "Export package",
         "state": "done" if pkg else "error" if draft else "current" if approved else "todo",
         "desc": "Package ready" if pkg else f"{blocking} blocking issue(s)" if draft else "After approval"},
        {"n": 4, "id": "verify", "title": "Verify after import",
         "state": "done" if ok else "error" if post else "current" if pkg else "todo",
         "desc": "Passed" if ok else "Problems found" if post else "Upload the tool's export" if pkg
         else "After export"},
    ]


def _outcomes(rep: Report | None) -> list[dict[str, Any]]:
    counts = (rep.summary.get("annotations_by_status") if rep else None) or {}
    total = sum(counts.values()) or 1
    return [{"key": k if k in OUTCOME_LABELS else "other", "label": OUTCOME_LABELS.get(k, k), "count": v,
             "pct": round(100 * v / total, 2)} for k, v in counts.items() if v]


def _ts(t: float | None) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if t else ""


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n:.1f} TB"

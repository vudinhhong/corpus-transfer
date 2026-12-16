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

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import time
import uuid
import zipfile
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .. import __version__
from ..adapters.base import get_adapter
from ..core.mapping import Mapping
from ..core.mapping.spec import InstanceDecision, RelationRule, SpanRule
from ..core.model import Issue
from ..core.report import Report
from ..core.schema import Schema
from ..runstore.run import Run, _new_run_id
from . import datasets as D
from . import formats as F
from . import google, hf, mail
from .jobs import JobManager, JobRejected
from .store import Session, Store, User, email_problem, job_public, normal_email, password_problem
from .tasks import LABELS as JOB_LABELS
from .tasks import mapping_path

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STATIC = Path(__file__).parent / "static"
# app.css and app.js are linked with ?v=<hash of their content>: a deploy that changes them changes
# the address, so browsers fetch the new file instead of keeping the one they cached
ASSETS = hashlib.sha256(b"".join((STATIC / n).read_bytes() for n in ("app.css", "app.js"))).hexdigest()[:12]
# Pages rendered from templates load only the app's own script and stylesheet.
# form-action also covers redirects after a form is sent: connecting a Gmail account posts a form that
# the server answers with a redirect to Google's consent page.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; form-action 'self' https://accounts.google.com; frame-ancestors 'none'; "
       "base-uri 'self'; object-src 'none'")
MAX_UPLOAD = 512 * 1024 * 1024
# defaults for inviting people without an account; Administration → Server settings overrides them
INVITES = os.environ.get("CT_ALLOW_INVITES", "true").lower() in ("1", "true", "yes")
INVITES_PER_DAY = int(os.environ.get("CT_INVITES_PER_DAY", "30"))
HF_MAX_ROWS = int(os.environ.get("CT_HF_MAX_ROWS", "200000"))  # per split, for Hub imports
HF_MAX_DOWNLOAD = int(os.environ.get("CT_HF_MAX_DOWNLOAD_MB", "2048")) * 2**20  # repository files, per import
MAX_UNZIPPED = 4 * MAX_UPLOAD
MAX_ZIP_ENTRIES = 200_000
COOKIE = "ct_session"
OAUTH_COOKIE = "ct_oauth"
REAUTH_WINDOW = 600  # seconds a fresh Google confirmation allows setting a first password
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
            parts = info.filename.replace("\\", "/").split("/")
            if "__MACOSX" in parts or parts[-1].startswith("._") or parts[-1] == ".DS_Store":
                continue  # macOS metadata, never corpus files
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
        ctx.update(user=s.user if s else None, csrf=s.csrf if s else "", version=__version__, assets=ASSETS, signup=signup,
                   active_tasks=len(store.active_jobs(s.user.id)) if s else 0, path=request.url.path,
                   queue_mode=jobs.mode)
        resp = TEMPLATES.TemplateResponse(request, name, ctx, status_code=status)
        resp.headers["Content-Security-Policy"] = CSP
        return resp

    def secure(request: Request) -> bool:
        return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"

    def public_url(request: Request) -> str:
        """Where people reach this server: the administrator's setting, CT_PUBLIC_URL, else this request's."""
        return (store.setting("public_url") or os.environ.get("CT_PUBLIC_URL") or str(request.base_url)).rstrip("/")

    def mail_config() -> mail.Config | None:
        """A connected Gmail account, else the SMTP server from Server settings; else the environment."""
        gm = store.setting("gmail") or {}
        g = google_config()
        if gm.get("email") and g["client_id"] and g["has_secret"]:
            return mail.Config(host="gmail", sender=gm["email"], source="gmail", client_id=g["client_id"],
                               client_secret=store.secret("google_secret"),
                               refresh_token=store.secret("gmail_refresh_token"))
        m = store.setting("smtp") or {}
        if m.get("host"):
            return mail.Config(host=m["host"], port=int(m.get("port") or 0), security=m.get("security", "starttls"),
                               user=m.get("user", ""), password=store.secret("smtp_password"),
                               sender=m.get("sender", ""))
        return mail.from_env()

    def invite_policy() -> dict[str, Any]:
        """Whether users may invite an email with no account, and how many invitations a day."""
        p = store.setting("sharing") or {}
        return {"invites": bool(p.get("invites", INVITES)), "per_day": int(p.get("per_day", INVITES_PER_DAY)),
                "saved": bool(p)}

    def google_config() -> dict[str, Any]:
        g = store.setting("google") or {}
        return {"client_id": g.get("client_id", ""), "enabled": bool(g.get("enabled")),
                "allow_new": bool(g.get("allow_new")), "has_secret": bool(store.setting("google_secret"))}

    def google_client() -> bool:
        g = google_config()
        return bool(g["client_id"]) and g["has_secret"]

    def google_on() -> bool:
        return google_config()["enabled"] and google_client()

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
        # a task on a run is followed on the run page itself, so the user stays where they were
        if kind == "hf-import":
            return RedirectResponse("/datasets", status_code=303)
        if kind == "dataset-analyse":
            return RedirectResponse(f"/datasets/{params['dataset_id']}", status_code=303)
        return RedirectResponse(f"/runs/{run_id}?task={jid}" if run_id else f"/jobs/{jid}", status_code=303)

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
        return render(request, "login.html", None, no_users=store.count_users() == 0, google=google_on())

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...)):
        ip = request.client.host if request.client else "?"  # real client IP: the server trusts the proxy headers
        name = username.strip().lower()
        key, ukey = f"login:{ip}:{name}", f"login:*:{name}"
        b = jobs.backend
        if b.hits(key, LOGIN_WINDOW) >= LOGIN_MAX_FAILS or b.hits(ukey, LOGIN_WINDOW) >= 3 * LOGIN_MAX_FAILS:
            return render(request, "login.html", None, status=429, google=google_on(),
                          error="Too many failed attempts. Try again in 15 minutes.")
        user = store.authenticate(username.strip(), password)
        if user is None:
            b.hit(key, LOGIN_WINDOW)
            b.hit(ukey, LOGIN_WINDOW)
            return render(request, "login.html", None, status=401, error="Wrong user name or password.",
                          google=google_on())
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

    @app.get("/invite/{token}", response_class=HTMLResponse)
    def invite_page(request: Request, token: str):
        inv = store.invite(token)
        if inv is None:
            return render(request, "invite.html", None, status=410, gone=True)
        return render(request, "invite.html", None, email=inv["email"], token=token, google=google_on(),
                      dataset=store.dataset_access(inv["user_id"], inv["dataset_id"]) if inv["dataset_id"] else None)

    @app.post("/invite/{token}")
    def accept_invite(request: Request, token: str, username: str = Form(...), password: str = Form(...),
                      password2: str = Form(...)):
        inv = store.invite(token)
        if inv is None:
            return render(request, "invite.html", None, status=410, gone=True)
        dataset = store.dataset_access(inv["user_id"], inv["dataset_id"]) if inv["dataset_id"] else None
        if password != password2:
            return render(request, "invite.html", None, status=400, email=inv["email"], token=token,
                          dataset=dataset, draft=username, error="The passwords differ.")
        try:
            user = store.activate_user(inv["user_id"], username.strip(), password)
        except ValueError as e:
            return render(request, "invite.html", None, status=400, email=inv["email"], token=token,
                          dataset=dataset, draft=username, error=str(e))
        store.use_invite(token)
        resp = login_response(request, user)
        if dataset:
            resp.headers["location"] = f"/datasets/{dataset['id']}"
        return resp

    def safe_next(url: str) -> str:
        return url if url.startswith("/") and not url.startswith("//") and "\\" not in url else "/"

    @app.get("/auth/google")
    def google_start(request: Request, next: str = "/", invite: str = "", confirm: str = ""):
        if not google_on():
            raise HTTPException(404, "Google sign-in is not enabled")
        hint, dest, mode = "", safe_next(next), "login"
        if confirm:  # a signed-in user proves again who they are, before setting a first password
            s = session_of(request)
            if s is None or not s.user.email:
                return RedirectResponse("/login", status_code=303)
            hint, dest, mode = s.user.email, "/account?set_password=1#password", "confirm"
        inv = store.invite(invite) if invite else None
        if inv:
            hint = inv["email"]
            dest = f"/datasets/{inv['dataset_id']}" if inv["dataset_id"] else "/"
        state = secrets.token_urlsafe(24)
        resp = RedirectResponse(google.auth_url(google_config()["client_id"], public_url(request)
                                                + "/auth/google/callback", state, hint, fresh=mode == "confirm"),
                                status_code=303)
        resp.set_cookie(OAUTH_COOKIE, f"{state}|{mode}|{dest}", max_age=600, httponly=True, samesite="lax",
                        secure=secure(request), path="/auth/google")
        return resp

    @app.get("/auth/google/callback")
    async def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        saved, mode, dest = ((request.cookies.get(OAUTH_COOKIE) or "").split("|", 2) + ["", ""])[:3]
        if not (google_client() if mode == "mail" else google_on()):
            raise HTTPException(404, "Google sign-in is not enabled")
        if mode == "mail":
            return await gmail_connected(request, code, state, error, saved)

        def fail(msg: str, status: int = 400) -> Response:
            resp = render(request, "login.html", None, status=status, error=msg, google=True,
                          no_users=store.count_users() == 0)
            resp.delete_cookie(OAUTH_COOKIE, path="/auth/google")
            return resp
        if error:
            return fail("Google sign-in was cancelled." if error == "access_denied" else f"Google sign-in failed: {error}")
        if not saved or not state or not secrets.compare_digest(saved, state) or not code:
            return fail("The Google sign-in expired or did not start here. Try again.")
        g = google_config()
        try:
            prof = await run_in_threadpool(google.fetch_profile, g["client_id"], store.secret("google_secret"), code,
                                           public_url(request) + "/auth/google/callback")
        except google.GoogleError as e:
            return fail(str(e), 502)
        if mode == "confirm":
            s = session_of(request)
            if s is None:
                return fail("Your session ended. Sign in again.", 401)
            if not s.user.email or normal_email(prof["email"]) != s.user.email:
                resp = RedirectResponse("/account?confirm_error=1#password", status_code=303)
                resp.delete_cookie(OAUTH_COOKIE, path="/auth/google")
                return resp
            store.set_reauth(request.cookies.get(COOKIE), time.time())
            resp = RedirectResponse(safe_next(dest), status_code=303)
            resp.delete_cookie(OAUTH_COOKIE, path="/auth/google")
            return resp
        user, reason = store.google_login(prof["email"], prof["name"], g["allow_new"])
        if user is None:
            return fail(reason, 403)
        resp = login_response(request, user)
        resp.headers["location"] = safe_next(dest)
        resp.delete_cookie(OAUTH_COOKIE, path="/auth/google")
        return resp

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
    def index(request: Request, new: str = "", dataset: str = ""):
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
        pre = store.dataset_access(s.user.id, dataset) if dataset else None
        return render(request, "index.html", s, runs=runs, stats=stats, open_new=bool(new or dataset),
                      has_datasets=any(store.datasets_in(s.user.id, sc, limit=1)[1] for sc in ("mine", "shared",
                                                                                              "public")),
                      preselect=ds_card(pre, s.user.id) if pre else None, **format_ctx(s))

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
                ds = store.dataset_access(s.user.id, dataset_id)
                if ds is None:
                    raise HTTPException(404, "dataset not found")
                try:  # the owner's format: it may be one of the owner's own definitions
                    src_fmt = F.resolve(store, ds["user_id"], ds["format"])
                except KeyError as e:
                    raise HTTPException(400, f"dataset format: {e.args[0]}") from e
                dsd = store.dataset_dir(ds["user_id"], dataset_id)
                meta = json.loads((dsd / "meta.json").read_text("utf-8"))
                src = up / "source" / Path(meta["source"]).name
                src.parent.mkdir(parents=True, exist_ok=True)
                (shutil.copytree if (dsd / meta["source"]).is_dir() else shutil.copy2)(dsd / meta["source"], src)
                if meta.get("schema"):
                    sschema = up / "source_schema" / Path(meta["schema"]).name
                    sschema.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dsd / meta["schema"], sschema)
                # another user's own format cannot be looked up by this user: keep its title instead
                source_ref = src_fmt.title if ds["access"] != "owner" and ds["format"].startswith("my:") \
                    else ds["format"]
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
    def show_run(request: Request, run_id: str, step: int | None = None):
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
        steps = run_steps(d, rep, pending, mapping)
        # the step on screen: the one asked for if it can be opened, else the first one that needs work
        open_steps = [st["n"] for st in steps if st["state"] != "todo"]
        if step not in open_steps:
            step = next((st["n"] for st in steps if st["state"] in ("current", "error")), open_steps[-1])
        src_issues = [Issue.model_validate(x) for x in json.loads(r.p("source_issues.json").read_text("utf-8"))] \
            if r.p("source_issues.json").exists() else []
        stats = rep.stats if rep else {}
        return render(request, "run.html", s, run=r, row=row, run_id=run_id, rows=rows, mapping=mapping, report=rep,
                      state=run_state(d, job, rep), steps=steps, step=step,
                      src_stats={k: stats.get(f"source_{k}") for k in ("documents", "spans", "relations")},
                      structures=stats.get("structures") or {},
                      src_issues=src_issues[:200], src_issue_count=len(src_issues),
                      src_by_sev=dict(Counter(i.severity for i in src_issues)),
                      span_labels=len(src.span_types), relation_labels=len(src.relation_types),
                      tgt_span_labels=len(tgt.span_types), tgt_relation_labels=len(tgt.relation_types),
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
            return RedirectResponse(f"/runs/{run_id}?step=2", status_code=303)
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
        row, _ = own_run(s, run_id)
        r = loaded_run(s, run_id)
        if not r.p("report.json").exists():
            raise HTTPException(404, "no report yet")
        rep = Report.load(r.p("report.json"))
        limit = 1000
        return render(request, "report.html", s, row=row, run_id=run_id, report=rep, outcomes=_outcomes(rep),
                      inputs=_report_inputs(rep.stats),
                      issues=rep.issues[:limit], changes=rep.changes[:limit], limit=limit,
                      codes=sorted({i.code.value for i in rep.issues}),
                      level=LEVEL_LABELS.get(rep.verification_level, rep.verification_level),
                      source_title=title(s, row["source_format"]), target_title=title(s, row["target_format"]))

    @app.get("/runs/{run_id}/download/{what}")
    def download(request: Request, run_id: str, what: str):
        s = need(request)
        r = loaded_run(s, run_id)
        files = {"report.json": "report.json", "report.html": "report.html", "mapping": "mapping.approved.json",
                 "manifest": "run-manifest.json",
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
    def ds_card(d: dict[str, Any], viewer: int) -> dict[str, Any]:
        """What lists and pickers show of a dataset; formats are named as their owner defined them."""
        dd = store.dataset_dir(d["user_id"], d["id"])
        meta_f = dd / "meta.json"
        hub = json.loads(meta_f.read_text("utf-8")).get("hub") if meta_f.exists() else None
        summ = D.summary(dd)
        return {"id": d["id"], "name": d["name"], "note": d.get("note") or "", "format": d["format"],
                "format_title": F.title_of(store, d["user_id"], d["format"]), "owner_name": d.get("owner_name"),
                "mine": d["user_id"] == viewer, "visibility": d.get("visibility", "private"),
                "share_count": d.get("share_count") or 0, "share_names": d.get("share_names") or "",
                "has_schema": bool(d["has_schema"]), "size": _human(d["size_bytes"]), "hub": hub,
                "created": _ts(d["created_at"]), "summary": summ,
                "docs": summ["documents"] if summ else None, "spans": summ["spans"] if summ else None,
                "labels": len(summ["span_labels"]) if summ else None}

    DS_SCOPES = ("mine", "shared", "public")

    def invites_view(owner_id: int, ds_id: str | None = None) -> list[dict[str, Any]]:
        return [{**i, "sent": _ts(i["sent_at"])[:10] if i["sent_at"] else "",
                 "expires": _ts(i["expires_at"])[:10] if i["expires_at"] else ""}
                for i in store.pending_invites(owner_id, ds_id)]

    @app.get("/datasets", response_class=HTMLResponse)
    def datasets(request: Request, new: str = "", added: str = "", scope: str = "mine", q: str = "",
                 page: int = 1, cancelled: str = ""):
        s = need(request)
        jobs.maybe_reap()
        return datasets_view(request, s, scope, q, page, new=new, added=added, cancelled=cancelled)

    def datasets_view(request: Request, s: Session, scope: str, q: str = "", page: int = 1, new: str = "",
                      added: str = "", cancelled: str = "", **extra: Any) -> HTMLResponse:
        scope = scope if scope in (*DS_SCOPES, "invites") else "mine"
        per = 25
        counts = {sc: store.datasets_in(s.user.id, sc, limit=1)[1] for sc in DS_SCOPES}
        invites = invites_view(s.user.id)
        counts["invites"] = len(invites)
        if scope == "invites":
            needle = q.strip().lower()
            invites = [i for i in invites if needle in i["email"] or needle in i["dataset_name"].lower()]
            found, total = [], len(invites)
        else:
            found, total = store.datasets_in(s.user.id, scope, q, per, (max(page, 1) - 1) * per)
        rows = [ds_card(d, s.user.id) for d in found]
        pages = max(1, (total + per - 1) // per)
        recent = [j for j in store.jobs(s.user.id, 20) if j["kind"] == "hf-import"]
        # running imports, and the latest one if it failed in the last hour (so it can be retried)
        imports = [job_view(j) for j in recent if j["status"] in ("queued", "running")] + \
                  [job_view(j) for j in recent[:1]
                   if j["status"] == "failed" and time.time() - (j["finished_at"] or 0) < 3600]
        return render(request, "datasets.html", s, datasets=rows, open_new=bool(new), added=added,
                      invites=invites if scope == "invites" else [], cancelled=cancelled[:254], **extra,
                      scope=scope, q=q, page=min(max(page, 1), pages), pages=pages, total=total, counts=counts,
                      imports=imports, has_hf_token=store.has_hf_token(s.user.id), hf_max_rows=HF_MAX_ROWS,
                      hf_max_download_mb=HF_MAX_DOWNLOAD // 2**20, hub_library=hf.has_hub_library(),
                      **format_ctx(s))

    @app.get("/datasets/pick")
    def pick_datasets(request: Request, scope: str = "mine", q: str = "", page: int = 1):
        """Datasets for the pickers (JSON), one page at a time: public datasets can be many."""
        s = session_of(request)
        if s is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        if scope not in DS_SCOPES:
            return JSONResponse({"error": "unknown scope"}, status_code=400)
        per = 20
        found, total = store.datasets_in(s.user.id, scope, q[:100], per, (max(page, 1) - 1) * per)
        keep = ("id", "name", "note", "format_title", "owner_name", "mine", "visibility", "size", "docs",
                "spans", "labels", "has_schema")
        return {"items": [{k: c[k] for k in keep} | {"hub": (c["hub"] or {}).get("id")}
                          for c in (ds_card(d, s.user.id) for d in found)],
                "total": total, "page": page, "more": page * per < total}

    def hub_json(fn: Any) -> JSONResponse:
        try:
            return JSONResponse(fn())
        except hf.HubError as e:
            return JSONResponse({"error": str(e)}, status_code=502)

    @app.get("/datasets/hub/search")
    def hub_search(request: Request, q: str = "", any_task: str = ""):
        s = session_of(request)
        if s is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        if len(q.strip()) < 2:
            return JSONResponse({"results": []})
        return hub_json(lambda: {"results": hf.search(q, store.hf_token(s.user.id), not any_task)})

    @app.get("/datasets/hub/describe")
    def hub_describe(request: Request, id: str = "", config: str = "", via: str = ""):  # noqa: A002 - query name
        s = session_of(request)
        if s is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        return hub_json(lambda: {**hf.describe(id, store.hf_token(s.user.id), config or None, via or None),
                                 "hub_library": hf.has_hub_library()})

    @app.post("/datasets/hub")
    async def hub_import(request: Request, csrf_token: str = Form(..., alias="csrf"), hub_id: str = Form(...),
                         config: str = Form(""), tokens_field: str = Form(""), tags_field: str = Form(""),
                         limit: int = Form(1000), name: str = Form(""), fmt_ref: str = Form("", alias="format"),
                         via: str = Form(""), subpath: str = Form("")):
        s = need(request)
        csrf(s, csrf_token)
        form = await request.form()
        try:  # describe again here: the way in, the files and the class names come from the Hub, not the browser
            info = await run_in_threadpool(hf.describe, hub_id, store.hf_token(s.user.id), config or None,
                                           "files" if via == "files" else None)
        except hf.HubError as e:
            raise HTTPException(502, str(e)) from e
        label = name.strip() or hub_id
        if info["source"] == "files":
            fmt(s, fmt_ref, "format")
            sizes = {f["path"]: f["size"] for f in info["files"]}
            paths = [str(x) for x in form.getlist("file")]
            if not paths or not set(paths) <= set(sizes):
                raise HTTPException(400, "choose the files to download")
            if sum(sizes[x] for x in paths) > HF_MAX_DOWNLOAD:
                raise HTTPException(413, f"the chosen files exceed {HF_MAX_DOWNLOAD // 2**20:,} MB")
            return submit(s, None, "hf-import", {"dataset_id": uuid.uuid4().hex[:12], "hub_id": hub_id,
                                                 "source": "files", "files": paths, "format": fmt_ref,
                                                 "subpath": subpath.strip().strip("/")[:300], "name": label[:200]})
        splits = [str(x) for x in form.getlist("split")]
        if not splits:
            raise HTTPException(400, "choose at least one split")
        if info["config"] != config or not set(splits) <= {x["name"] for x in info["splits"]}:
            raise HTTPException(400, "unknown config or split")
        if tokens_field not in info["token_fields"]:
            raise HTTPException(400, "choose the field that holds the tokens")
        tag = next((t for t in info["tag_fields"] if t["name"] == tags_field), None)
        if tag is None:
            raise HTTPException(400, "choose the field that holds the tags")
        limit = max(1, min(int(limit or HF_MAX_ROWS), HF_MAX_ROWS))
        label = name.strip() or (f"{hub_id} ({config})" if len(info["configs"]) > 1 else hub_id)
        params = {"dataset_id": uuid.uuid4().hex[:12], "hub_id": hub_id, "source": info["source"],
                  "config": config, "splits": splits,
                  "tokens_field": tokens_field, "tags_field": tags_field, "tag_names": tag["names"],
                  "limit": limit, "name": label[:200]}
        return submit(s, None, "hf-import", params)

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
        return submit(s, None, "dataset-analyse", {"dataset_id": ds_id})

    def own_dataset(s: Session, ds_id: str) -> tuple[dict[str, Any], Path]:
        """A dataset of this user (to change, share or delete)."""
        row = store.dataset(s.user.id, ds_id)
        if row is None:
            raise HTTPException(404, "dataset not found")
        return row, store.dataset_dir(s.user.id, ds_id)

    def open_dataset(s: Session, ds_id: str) -> tuple[dict[str, Any], Path]:
        """A dataset this user may read: their own, shared with them, or public."""
        row = store.dataset_access(s.user.id, ds_id)
        if row is None:
            raise HTTPException(404, "dataset not found")
        return row, store.dataset_dir(row["user_id"], ds_id)

    def dataset_job(s: Session, ds_id: str) -> dict[str, Any] | None:
        for j in store.active_jobs(s.user.id):
            if j["kind"] == "dataset-analyse" and json.loads(j.get("params") or "{}").get("dataset_id") == ds_id:
                return job_view(j)
        return None

    @app.get("/datasets/{ds_id}", response_class=HTMLResponse)
    def dataset_page(request: Request, ds_id: str, tab: str = "overview", q: str = "", label: str = "",
                     page: int = 1, doc: int | None = None, file: str = "", people: str = "", shared: str = "", removed: str = ""):
        s = need(request)
        jobs.maybe_reap()
        row, d = open_dataset(s, ds_id)
        owner = row["access"] == "owner"
        meta = json.loads((d / "meta.json").read_text("utf-8")) if (d / "meta.json").exists() else {}
        summ = D.summary(d)
        err = (d / "preview.error").read_text("utf-8") if (d / "preview.error").exists() else None
        colors = {x["label"]: i % 12 for i, x in enumerate((summ or {}).get("span_labels", []))}
        ctx: dict[str, Any] = {"ds": {**row, "created": _ts(row["created_at"]), "size": _human(row["size_bytes"]),
                                      "format_title": F.title_of(store, row["user_id"], row["format"])},
                               "owner": owner, "meta": meta, "hub": meta.get("hub"), "summary": summ,
                               "analysis_error": err, "job": dataset_job(s, ds_id) if owner else None,
                               "tab": tab if tab in ("overview", "documents", "files") else "overview",
                               "colors": colors, "shares": [{**p, "added": _ts(p["created_at"])[:10]} for p in store.shares(ds_id)] if owner else [],
                               "invites": {i["user_id"]: i for i in invites_view(s.user.id, ds_id)} if owner else {},
                               "mail_ready": mail_config() is not None, "invites_allowed": invite_policy()["invites"],
                               "open_share": bool(people or shared) and owner, "removed": removed[:254] if owner else ""}
        if summ:
            top = max([x["count"] for x in summ["span_labels"] + summ["relation_labels"]] or [1])
            ctx["top"] = top
        if ctx["tab"] == "documents" and summ:
            rows = D.index(d)
            if q:
                rows = [r for r in rows if q.lower() in r["id"].lower()]
            if label:
                rows = [r for r in rows if label in r["labels"]]
            per = 50
            pages = max(1, (len(rows) + per - 1) // per)
            page = max(1, min(page, pages))
            ctx.update(rows=rows[(page - 1) * per: page * per], matches=len(rows), page=page, pages=pages,
                       q=q, label=label)
            if doc is not None:
                dd = D.document(d, doc)
                if dd is None:
                    raise HTTPException(404, "document not in the preview")
                ctx.update(doc=dd, doc_i=doc, pieces=D.highlight(dd["text"], dd["spans"], colors),
                           span_text={sp["id"]: " … ".join(dd["text"][a:b] for a, b in sp["segments"])[:200]
                                      for sp in dd["spans"]},
                           total_docs=summ["preview_documents"])
        if ctx["tab"] == "files":
            fl = D.files(d)
            ctx.update(files=fl, file=file)
            if file:
                try:
                    text, cut = D.read_text_file(d, file)
                except FileNotFoundError as e:
                    raise HTTPException(404, "file not found") from e
                ctx.update(file_text=text, file_cut=cut, file_size=next((f["size"] for f in fl if f["path"] == file), 0))
        return render(request, "dataset.html", s, **ctx, **format_ctx(s))

    def share_page(request: Request, s: Session, ds_id: str, status: int = 200, **extra: Any) -> HTMLResponse:
        """The dataset page with the sharing dialog open (after adding someone, or an error)."""
        resp = dataset_page(request, ds_id)
        ctx = {k: v for k, v in resp.context.items() if k != "request"}  # type: ignore[attr-defined]
        # the answer comes back under the POST address; page_url puts the real one in the address bar,
        # so a reload or a bookmark opens the dataset instead of "Method Not Allowed"
        return render(request, "dataset.html", s, status=status,
                      **{**ctx, **extra, "open_share": True, "page_url": f"/datasets/{ds_id}?people=1"})

    @app.get("/datasets/{ds_id}/share")
    @app.get("/datasets/{ds_id}/invites/{user_id}/resend")
    @app.get("/datasets/{ds_id}/unshare/{user_id}")
    def share_address(ds_id: str, user_id: int = 0):
        """Older answers to the sharing forms were left at these addresses: send a reload to the dataset."""
        return RedirectResponse(f"/datasets/{ds_id}?people=1", status_code=303)

    @app.post("/datasets/{ds_id}/visibility")
    def dataset_visibility(request: Request, ds_id: str, csrf_token: str = Form(..., alias="csrf"),
                           visibility: str = Form(...)):
        s = need(request)
        csrf(s, csrf_token)
        own_dataset(s, ds_id)
        try:
            store.set_visibility(s.user.id, ds_id, visibility)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return RedirectResponse(f"/datasets/{ds_id}?people=1", status_code=303)

    @app.post("/datasets/{ds_id}/share")
    async def share_dataset(request: Request, ds_id: str, csrf_token: str = Form(..., alias="csrf"),
                            who: str = Form(...)):
        s = need(request)
        csrf(s, csrf_token)
        row, _ = own_dataset(s, ds_id)
        who = who.strip()
        target = store.find_user_by_email(who) if "@" in who else None
        target = target or store.find_user(who)
        if target and target.id == s.user.id:
            return share_page(request, s, ds_id, 400, share_error="This is your own dataset.")
        if target and target.disabled:
            return share_page(request, s, ds_id, 400, share_error="This account is disabled.")
        if target and target.active:
            store.add_share(ds_id, target.id, s.user.id)
            return share_page(request, s, ds_id, share_msg=f"{target.username} can now open this dataset.")
        # no account yet (or an invitation that was never accepted): invite by email
        email = normal_email(target.email if target else who)
        if email_problem(email):
            return share_page(request, s, ds_id, 400,
                              share_error="No account has this user name. To invite someone, give an email address.")
        policy = invite_policy()
        if not policy["invites"]:
            return share_page(request, s, ds_id, 400,
                              share_error=f"No account uses {email}. On this server you can share only with "
                              "people who already have an account.")
        if store.invites_sent_since(s.user.id, time.time() - 86400) >= policy["per_day"]:
            return share_page(request, s, ds_id, 429, share_error="You have sent many invitations today; try tomorrow.")
        target = target or store.create_invited_user(email)
        store.add_share(ds_id, target.id, s.user.id)
        return share_page(request, s, ds_id, **await send_invite(request, s, row, target.id, email))

    async def send_invite(request: Request, s: Session, row: dict[str, Any], user_id: int,
                          email: str) -> dict[str, str]:
        """Mail a new invitation link (or hand it over when there is no mail): share_msg, share_error,
        invite_link for the page."""
        token = store.add_invite(user_id, email, row["id"], s.user.id)
        site = public_url(request)
        link = f"{site}/invite/{token}"
        inv = next((i for i in store.pending_invites(s.user.id, row["id"]) if i["user_id"] == user_id), None)
        details = f"Format: {F.title_of(store, row['user_id'], row['format'])}\nSize: {_human(row['size_bytes'])}"
        subject, text, html = mail.invitation(
            inviter=s.user.display_name, inviter_email=s.user.email, to=email, dataset=row["name"],
            details=details, note=(row.get("note") or "").strip()[:300], link=link,
            expires=inv["expires_at"] if inv and inv.get("expires_at") else time.time() + 7 * 86400, site=site)
        cfg = mail_config()
        if cfg:
            try:
                await run_in_threadpool(lambda: mail.send(cfg, email, subject, text, html,
                                                          sender_name=f"{s.user.display_name} via corpus-transfer",
                                                          reply_to=s.user.email))
                return {"share_msg": f"An invitation was sent to {email}."}
            except mail.MailError as e:
                return {"share_error": f"The email could not be sent ({e}). Send this link yourself:",
                        "invite_link": link}
        return {"share_msg": f"{email} was invited. This server sends no email: send this link yourself "
                "(it works for 7 days, once).", "invite_link": link}

    @app.post("/datasets/{ds_id}/invites/{user_id}/resend")
    async def resend_invite(request: Request, ds_id: str, user_id: int, csrf_token: str = Form(..., alias="csrf"),
                            back: str = Form("modal")):
        """A new link for someone who has not accepted yet; the links sent before stop working."""
        s = need(request)
        csrf(s, csrf_token)
        row, _ = own_dataset(s, ds_id)
        inv = next((i for i in store.pending_invites(s.user.id, ds_id) if i["user_id"] == user_id), None)
        if inv is None:
            raise HTTPException(404, "no invitation waits for this person")
        policy = invite_policy()
        if not policy["invites"]:
            out = {"share_error": "Inviting people without an account is turned off on this server. The link "
                   "already sent still works until it expires, or you can cancel the invitation."}
        elif store.invites_sent_since(s.user.id, time.time() - 86400) >= policy["per_day"]:
            out = {"share_error": "You have sent many invitations today; try tomorrow."}
        else:
            store.revoke_invites(user_id, ds_id)
            out = await send_invite(request, s, row, user_id, inv["email"])
        if back == "list":
            return datasets_view(request, s, "invites", page_url="/datasets?scope=invites", **out)
        return share_page(request, s, ds_id, **out)

    @app.post("/datasets/{ds_id}/unshare/{user_id}")
    def unshare_dataset(request: Request, ds_id: str, user_id: int, csrf_token: str = Form(..., alias="csrf"),
                        back: str = Form("modal")):
        s = need(request)
        csrf(s, csrf_token)
        own_dataset(s, ds_id)
        gone = next((p for p in store.shares(ds_id) if p["user_id"] == user_id), None)
        store.remove_share(ds_id, user_id)
        who = (gone["username"] if gone["active"] else gone["email"]) if gone else ""
        if back == "page":  # removed from the "People with access" card: stay on the page
            return RedirectResponse(f"/datasets/{ds_id}?removed={quote(who)}", status_code=303)
        if back == "list":  # an invitation cancelled from the Invitations tab
            return RedirectResponse(f"/datasets?scope=invites&cancelled={quote(who)}", status_code=303)
        return RedirectResponse(f"/datasets/{ds_id}?people=1", status_code=303)

    @app.post("/datasets/{ds_id}/leave")
    def leave_dataset(request: Request, ds_id: str, csrf_token: str = Form(..., alias="csrf")):
        """Someone a dataset was shared with takes it off their list."""
        s = need(request)
        csrf(s, csrf_token)
        row, _ = open_dataset(s, ds_id)
        if row["access"] != "shared":
            raise HTTPException(400, "only a dataset shared with you can be left")
        store.remove_share(ds_id, s.user.id)
        return RedirectResponse("/datasets?scope=shared", status_code=303)

    @app.post("/datasets/{ds_id}/edit")
    def edit_dataset(request: Request, ds_id: str, csrf_token: str = Form(..., alias="csrf"), name: str = Form(...),
                     note: str = Form(""), fmt_ref: str = Form(..., alias="format")):
        s = need(request)
        csrf(s, csrf_token)
        row, d = own_dataset(s, ds_id)
        fmt(s, fmt_ref, "format")
        if not name.strip():
            raise HTTPException(400, "give the dataset a name")
        store.update_dataset(s.user.id, ds_id, name=name.strip()[:200], note=note.strip()[:2000], format=fmt_ref)
        if fmt_ref != row["format"]:  # read again in the new format
            shutil.rmtree(D.preview_dir(d), ignore_errors=True)
            return submit(s, None, "dataset-analyse", {"dataset_id": ds_id})
        return RedirectResponse(f"/datasets/{ds_id}", status_code=303)

    @app.post("/datasets/{ds_id}/analyse")
    def analyse_dataset_again(request: Request, ds_id: str, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        own_dataset(s, ds_id)
        if dataset_job(s, ds_id):
            raise HTTPException(409, "this dataset is being analysed already")
        return submit(s, None, "dataset-analyse", {"dataset_id": ds_id})

    @app.get("/datasets/{ds_id}/download")
    def download_dataset(request: Request, ds_id: str):
        s = need(request)
        row, d = open_dataset(s, ds_id)
        fl = D.files(d)
        if not fl:
            raise HTTPException(404, "the dataset has no files")
        safe = re.sub(r"[^\w.-]+", "_", row["name"]).strip("._")[:80] or ds_id
        tmp = store.user_dir(s.user.id) / f".dl-{uuid.uuid4().hex}.zip"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for f in fl:
                z.write(d / f["path"], f"{safe}/{f['path']}")
        return FileResponse(tmp, media_type="application/zip", filename=f"{safe}.zip",
                            background=BackgroundTask(tmp.unlink, missing_ok=True))

    @app.get("/datasets/{ds_id}/files/{path:path}")
    def dataset_file(request: Request, ds_id: str, path: str):
        s = need(request)
        _, d = open_dataset(s, ds_id)
        if path not in {f["path"] for f in D.files(d)}:
            raise HTTPException(404, "file not found")
        return FileResponse(d / path, filename=Path(path).name)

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
    def settings(request: Request, msg: str = "", error: str = ""):
        s = need(request)
        return render(request, "settings.html", s, llm=store.llm(s.user.id), msg=msg, error=error[:200],
                      has_hf_token=store.has_hf_token(s.user.id),
                      allow_private=os.environ.get("CT_LLM_ALLOW_PRIVATE", "") in ("1", "true", "yes"))

    # --- account (profile and password)
    def account_page(request: Request, s: Session, status: int = 200, **extra: Any) -> HTMLResponse:
        return render(request, "account.html", s, status=status, google=google_on(), confirmed=confirmed(s), **extra)

    def confirmed(s: Session) -> bool:
        """Signed in with Google again in the last 10 minutes (needed for a first password)."""
        return bool(s.reauth_at) and time.time() - (s.reauth_at or 0) < REAUTH_WINDOW

    @app.get("/account", response_class=HTMLResponse)
    def account(request: Request, msg: str = "", set_password: str = "", confirm_error: str = ""):
        s = need(request)
        return account_page(request, s, msg=msg, open_set_password=bool(set_password) and confirmed(s),
                            password_error="The Google account you chose is not the one linked to this account."
                            if confirm_error else None)

    @app.post("/account/profile")
    def save_profile(request: Request, csrf_token: str = Form(..., alias="csrf"), username: str = Form(...),
                     full_name: str = Form(""), email: str = Form("")):
        s = need(request)
        csrf(s, csrf_token)
        if not s.user.has_password:  # the email is how Google finds this account: it changes only with a password
            email = s.user.email or ""
        try:
            store.set_profile(s.user.id, username, full_name, email.strip() or None)
        except ValueError as e:
            return account_page(request, s, 400, profile_error=str(e),
                                draft={"username": username, "full_name": full_name, "email": email})
        return RedirectResponse("/account?msg=Profile+saved", status_code=303)

    @app.post("/account/password")
    def change_password(request: Request, csrf_token: str = Form(..., alias="csrf"), current: str = Form(""),
                        new: str = Form(...), new2: str = Form(...)):
        s = need(request)
        csrf(s, csrf_token)
        if s.user.has_password and store.authenticate(s.user.username, current) is None:
            return account_page(request, s, 400, password_error="The current password is wrong.")
        if not s.user.has_password and not confirmed(s):
            return account_page(request, s, 403, password_error="Confirm with Google first: the confirmation "
                                "is valid for 10 minutes.")
        problem = password_problem(new) or ("The new passwords differ." if new != new2 else None)
        if problem:
            return account_page(request, s, 400, password_error=problem, open_set_password=not s.user.has_password)
        store.set_password(s.user.id, new)  # ends every session of this user
        resp = login_response(request, s.user)
        resp.headers["location"] = "/account?msg=Password+changed.+Your+other+sessions+were+signed+out."
        return resp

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

    @app.post("/settings/hf")
    def save_hf(request: Request, csrf_token: str = Form(..., alias="csrf"), token: str = Form("")):
        s = need(request)
        csrf(s, csrf_token)
        token = token.strip()
        if not re.fullmatch(r"hf_[A-Za-z0-9]{20,}", token):
            return render(request, "settings.html", s, status=400, llm=store.llm(s.user.id),
                          has_hf_token=store.has_hf_token(s.user.id),
                          error="A Hugging Face token starts with hf_ (create one at huggingface.co/settings/tokens).")
        store.set_hf_token(s.user.id, token)
        return RedirectResponse("/settings?msg=Hugging+Face+token+saved", status_code=303)

    @app.post("/settings/hf/clear")
    def clear_hf(request: Request, csrf_token: str = Form(..., alias="csrf")):
        s = need(request)
        csrf(s, csrf_token)
        store.set_hf_token(s.user.id, None)
        return RedirectResponse("/settings?msg=Hugging+Face+token+removed", status_code=303)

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

    def server_page(request: Request, s: Session, status: int = 200, **extra: Any) -> HTMLResponse:
        m = store.setting("smtp") or {}
        env = mail.from_env()
        return render(request, "admin_settings.html", s, status=status, smtp=m, gmail=store.setting("gmail"),
                      google_client=google_client(),
                      smtp_has_password=bool(store.setting("smtp_password")), smtp_env=env if not m.get("host") else None,
                      google_cfg=google_config(), google_ready=google_on(),
                      public_url_setting=store.setting("public_url") or "", public_url_now=public_url(request),
                      env_public_url=os.environ.get("CT_PUBLIC_URL", ""), sharing=invite_policy(), **extra)

    @app.get("/admin/settings", response_class=HTMLResponse)
    def admin_settings(request: Request, msg: str = "", mail_error: str = ""):
        s = need_admin(request)
        return server_page(request, s, msg=msg, mail_error=mail_error[:300] or None)

    @app.post("/admin/settings/address")
    def admin_address(request: Request, csrf_token: str = Form(..., alias="csrf"), public_url: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        url = public_url.strip().rstrip("/")
        if url:
            u = urlparse(url)
            if u.scheme not in ("http", "https") or not u.netloc or u.path or u.query:
                return server_page(request, s, 400, address_error="Give only the scheme and host, e.g. "
                                   "https://ct.example.org (a port is fine).")
        store.set_setting("public_url", url or None)
        return RedirectResponse("/admin/settings?msg=Address+saved#address", status_code=303)

    @app.post("/admin/settings/sharing")
    def admin_sharing(request: Request, csrf_token: str = Form(..., alias="csrf"), invites: str = Form(""),
                      per_day: int = Form(INVITES_PER_DAY)):
        s = need_admin(request)
        csrf(s, csrf_token)
        if not 1 <= per_day <= 10000:
            return server_page(request, s, 400, sharing_error="Give between 1 and 10,000 invitations a day.")
        store.set_setting("sharing", {"invites": bool(invites), "per_day": per_day})
        return RedirectResponse("/admin/settings?msg=Sharing+settings+saved#sharing", status_code=303)

    @app.post("/admin/settings/mail")
    def admin_mail(request: Request, csrf_token: str = Form(..., alias="csrf"), host: str = Form(""),
                   port: str = Form(""), security: str = Form("starttls"), user: str = Form(""),
                   password: str = Form(""), sender: str = Form(""), clear_password: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        host, sender, user = host.strip(), sender.strip(), user.strip()
        draft = {"host": host, "port": port, "security": security, "user": user, "sender": sender}
        error = None
        if host and not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            error = "The server is a host name or IP address, without scheme or port."
        elif port.strip() and not (port.strip().isdigit() and 0 < int(port) < 65536):
            error = "The port is a number from 1 to 65535."
        elif security not in mail.SECURITY:
            error = "Unknown connection security."
        elif host and not (sender or user):
            error = "Give the sender address (or a login that is an email address)."
        elif sender and email_problem(normal_email(sender)):
            error = "The sender is not a valid email address."
        if error:
            return server_page(request, s, 400, mail_error=error, smtp_draft=draft)
        store.set_setting("smtp", {"host": host, "port": int(port) if port.strip() else 0, "security": security,
                                   "user": user, "sender": sender} if host else None)
        if password:
            store.set_secret("smtp_password", password)
        elif clear_password or not host:
            store.set_secret("smtp_password", None)
        return RedirectResponse("/admin/settings?msg=" + ("Mail+server+saved" if host else "Mail+server+removed")
                                + "#mail", status_code=303)

    @app.post("/admin/settings/mail/test")
    async def admin_mail_test(request: Request, csrf_token: str = Form(..., alias="csrf"), to: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        to = normal_email(to or s.user.email or "")
        cfg = mail_config()
        if not cfg:
            return server_page(request, s, 400, mail_error="No mail server is set.")
        if email_problem(to):
            return server_page(request, s, 400, mail_error="Give the address to send the test message to.")
        try:
            await run_in_threadpool(mail.send, cfg, to, "corpus-transfer: test message",
                                    f"This message was sent by {s.user.username} from {public_url(request)} "
                                    "to check the mail settings. Nothing else to do.\n")
        except mail.MailError as e:
            return server_page(request, s, 502, mail_error=str(e))
        return RedirectResponse(f"/admin/settings?msg=Test+message+sent+to+{quote(to)}#mail", status_code=303)

    @app.post("/admin/settings/mail/gmail")
    def admin_gmail_connect(request: Request, csrf_token: str = Form(..., alias="csrf")):
        s = need_admin(request)
        csrf(s, csrf_token)
        if not google_client():
            return server_page(request, s, 400, mail_error="Enter the Google client ID and secret (Sign in with "
                               "Google, below) first: sending through Gmail uses the same client.")
        state = secrets.token_urlsafe(24)
        resp = RedirectResponse(google.auth_url(google_config()["client_id"], public_url(request)
                                                + "/auth/google/callback", state, s.user.email or "", gmail=True),
                                status_code=303)
        resp.set_cookie(OAUTH_COOKIE, f"{state}|mail|/admin/settings", max_age=600, httponly=True, samesite="lax",
                        secure=secure(request), path="/auth/google")
        return resp

    async def gmail_connected(request: Request, code: str, state: str, error: str, saved: str) -> Response:
        s = need_admin(request)

        def back(msg: str) -> Response:
            resp = RedirectResponse(f"/admin/settings?{msg}#mail", status_code=303)
            resp.delete_cookie(OAUTH_COOKIE, path="/auth/google")
            return resp
        if error or not saved or not state or not secrets.compare_digest(saved, state) or not code:
            return back("mail_error=" + quote("Connecting the Gmail account was cancelled or expired."))
        try:
            grant = await run_in_threadpool(google.fetch_mail_grant, google_config()["client_id"],
                                            store.secret("google_secret"), code,
                                            public_url(request) + "/auth/google/callback")
        except google.GoogleError as e:
            return back("mail_error=" + quote(str(e)))
        store.set_secret("gmail_refresh_token", grant["refresh_token"])
        store.set_setting("gmail", {"email": normal_email(grant["email"]), "by": s.user.username,
                                    "at": time.time()})
        return back("msg=" + quote(f"Mail is now sent as {grant['email']} through Gmail."))

    @app.post("/admin/settings/mail/gmail/disconnect")
    def admin_gmail_disconnect(request: Request, csrf_token: str = Form(..., alias="csrf")):
        s = need_admin(request)
        csrf(s, csrf_token)
        store.set_setting("gmail", None)
        store.set_secret("gmail_refresh_token", None)
        return RedirectResponse("/admin/settings?msg=Gmail+account+disconnected#mail", status_code=303)

    @app.post("/admin/settings/google")
    def admin_google(request: Request, csrf_token: str = Form(..., alias="csrf"), client_id: str = Form(""),
                     client_secret: str = Form(""), enabled: str = Form(""), allow_new: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        cid = client_id.strip()
        if cid and not re.fullmatch(r"[A-Za-z0-9._-]+\.apps\.googleusercontent\.com", cid):
            return server_page(request, s, 400, google_error="A client ID ends with .apps.googleusercontent.com.",
                               google_draft={"client_id": cid, "enabled": bool(enabled), "allow_new": bool(allow_new)})
        if client_secret.strip():
            store.set_secret("google_secret", client_secret.strip())
        if not cid:
            store.set_secret("google_secret", None)
        if enabled and not (cid and store.setting("google_secret")):
            return server_page(request, s, 400, google_error="Enter the client ID and secret before turning it on.",
                               google_draft={"client_id": cid, "enabled": True, "allow_new": bool(allow_new)})
        store.set_setting("google", {"client_id": cid, "enabled": bool(enabled), "allow_new": bool(allow_new)})
        return RedirectResponse("/admin/settings?msg=Google+sign-in+saved#google", status_code=303)

    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request, msg: str = ""):
        s = need_admin(request)
        return admin_page(request, s, msg=msg)

    @app.post("/admin/users")
    def admin_create(request: Request, csrf_token: str = Form(..., alias="csrf"), username: str = Form(...),
                     password: str = Form(...), is_admin: str = Form(""), email: str = Form("")):
        s = need_admin(request)
        csrf(s, csrf_token)
        try:
            store.create_user(username.strip(), password, is_admin == "1", email=email.strip() or None)
        except ValueError as e:
            return admin_page(request, s, status=400, error=str(e), open_new=True, draft_name=username.strip(),
                              draft_email=email.strip())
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


LEVEL_LABELS = {"none": "source checks only", "readback": "read-back of the package",
                "post_import": "export of the target tool", "diff": "corpus diff"}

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
        {"n": 1, "title": "Check the source", "state": "done", "desc": "Read and checked"},
        {"n": 2, "title": "Review the mapping", "state": "done" if approved and not pending and (pkg or draft)
         else "current",
         "desc": (f"Approved by {mapping.provenance.approved_by}" if approved and not pending
                  else f"{pending} label(s) to decide" if pending else "Ready to approve")},
        {"n": 3, "title": "Download the package",
         "state": "done" if pkg and post else "current" if pkg else "error" if draft else "todo",
         "desc": "Ready to download" if pkg else f"{blocking} blocking issue(s)" if draft else "After approval"},
        {"n": 4, "title": "Verify after import",
         "state": "done" if ok else "error" if post else "current" if pkg else "todo",
         "desc": "Passed" if ok else "Problems found" if post else "Upload the tool's export" if pkg
         else "After the download"},
    ]


def _outcomes(rep: Report | None) -> list[dict[str, Any]]:
    counts = (rep.summary.get("annotations_by_status") if rep else None) or {}
    total = sum(counts.values()) or 1
    return [{"key": k if k in OUTCOME_LABELS else "other", "label": OUTCOME_LABELS.get(k, k), "count": v,
             "pct": round(100 * v / total, 2)} for k, v in counts.items() if v]


def _report_inputs(stats: dict[str, Any]) -> list[tuple[str, str]]:
    """The report's inputs and counts for the page: file names only (no server paths), readable values."""
    out = []
    for k, v in stats.items():
        if v is None or v == "":
            continue
        if isinstance(v, bool):
            v = "yes" if v else "no"
        elif isinstance(v, str) and "/" in v:
            v = Path(v).name
        elif isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        out.append((k.replace("_", " "), str(v)))
    return out


def _ts(t: float | None) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if t else ""


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n:.1f} TB"

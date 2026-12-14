"""Accounts, sessions, per-user settings, datasets, runs and jobs (SQLite).

Privacy model
-------------
* Every dataset, run, job and LLM setting belongs to exactly one user.  Every
  lookup takes the owner's id, so a request can only reach its own rows; a
  foreign id looks the same as a missing one (404, never 403).
* Files live under ``<data>/users/<user_id>/``; paths are never built from user
  input other than server-generated ids.
* Administrators manage accounts only.  They cannot open other users' data.
* Passwords are hashed with scrypt; session tokens are stored as SHA-256 hashes;
  LLM API keys are encrypted at rest (Fernet) and are never sent back to the
  browser.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SESSION_TTL = 7 * 24 * 3600
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password TEXT NOT NULL,
  is_admin INTEGER NOT NULL DEFAULT 0,
  disabled INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf TEXT NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  base_url TEXT NOT NULL,
  model TEXT NOT NULL,
  api_key_enc TEXT,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS datasets (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  format TEXT NOT NULL,
  has_schema INTEGER NOT NULL DEFAULT 0,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  source_format TEXT NOT NULL,
  target_format TEXT NOT NULL,
  dataset_id TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  run_id TEXT,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,            -- queued | running | done | failed
  stage TEXT NOT NULL DEFAULT '',
  progress REAL,                   -- 0..1 when known
  error TEXT,
  result_url TEXT,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL
);
CREATE TABLE IF NOT EXISTS formats (
  id TEXT PRIMARY KEY,
  owner_id INTEGER NOT NULL,       -- 0 = system format (managed by administrators)
  key TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  base TEXT NOT NULL,              -- built-in adapter that reads/writes it
  options TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(owner_id, key)
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user_id, created_at);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS runs_user ON runs(user_id, created_at);
CREATE INDEX IF NOT EXISTS datasets_user ON datasets(user_id, created_at);
"""


# --- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(bytes.fromhex(dk)))
        return hmac.compare_digest(got, bytes.fromhex(dk))
    except (ValueError, TypeError):
        return False


def password_problem(password: str) -> str | None:
    if len(password) < 10:
        return "the password needs at least 10 characters"
    return None


def username_problem(username: str) -> str | None:
    import re

    if not re.fullmatch(r"[A-Za-z0-9._@-]{3,64}", username):
        return "user names have 3-64 characters: letters, digits, . _ @ -"
    return None


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- records
@dataclass(frozen=True)
class User:
    id: int
    username: str
    is_admin: bool
    disabled: bool
    created_at: float


@dataclass(frozen=True)
class Session:
    user: User
    csrf: str


class Store:
    """Thread-safe SQLite store; one connection per call."""

    def __init__(self, data_dir: str | Path) -> None:
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "corpus-transfer.sqlite3"
        self._lock = threading.RLock()
        with self.db() as c:
            c.executescript(SCHEMA)
            _migrate(c)
        self._fernet = self._load_fernet()

    # --- plumbing
    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            c = sqlite3.connect(self.db_path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys = ON")
            c.execute("PRAGMA journal_mode = WAL")
            try:
                yield c
                c.commit()
            finally:
                c.close()

    def _load_fernet(self):
        from cryptography.fernet import Fernet

        key = os.environ.get("CT_SECRET_KEY")
        if not key:
            kf = self.dir / "secret.key"
            if not kf.exists():
                # several processes may start at once: write a temporary file, then link it into
                # place (atomic; the losers read the winner's key)
                tmp = self.dir / f".secret.key.{os.getpid()}.{secrets.token_hex(4)}"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(Fernet.generate_key())
                try:
                    os.link(tmp, kf)
                except FileExistsError:
                    pass
                finally:
                    tmp.unlink(missing_ok=True)
            key = kf.read_text().strip()
        return Fernet(key.encode() if isinstance(key, str) else key)

    def user_dir(self, user_id: int) -> Path:
        return self.dir / "users" / str(int(user_id))

    # --- users
    @staticmethod
    def _user(row: sqlite3.Row | None) -> User | None:
        if row is None:
            return None
        return User(id=row["id"], username=row["username"], is_admin=bool(row["is_admin"]),
                    disabled=bool(row["disabled"]), created_at=row["created_at"])

    def create_user(self, username: str, password: str, is_admin: bool = False) -> User:
        for problem in (username_problem(username), password_problem(password)):
            if problem:
                raise ValueError(problem)
        with self.db() as c:
            try:
                cur = c.execute("INSERT INTO users(username, password, is_admin, created_at) VALUES (?,?,?,?)",
                                (username, hash_password(password), int(is_admin), time.time()))
            except sqlite3.IntegrityError as e:
                raise ValueError(f"user {username!r} already exists") from e
            uid = cur.lastrowid
        self.user_dir(uid).mkdir(parents=True, exist_ok=True)
        return self.get_user(uid)  # type: ignore[return-value]

    def get_user(self, user_id: int) -> User | None:
        with self.db() as c:
            return self._user(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())

    def find_user(self, username: str) -> User | None:
        with self.db() as c:
            return self._user(c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())

    def list_users(self) -> list[User]:
        with self.db() as c:
            return [self._user(r) for r in c.execute("SELECT * FROM users ORDER BY username")]  # type: ignore[misc]

    def count_users(self) -> int:
        with self.db() as c:
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def authenticate(self, username: str, password: str) -> User | None:
        with self.db() as c:
            row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            check_password(password, hash_password("timing-equaliser"))
            return None
        if not check_password(password, row["password"]) or row["disabled"]:
            return None
        return self._user(row)

    def set_password(self, user_id: int, password: str) -> None:
        problem = password_problem(password)
        if problem:
            raise ValueError(problem)
        with self.db() as c:
            c.execute("UPDATE users SET password=? WHERE id=?", (hash_password(password), user_id))
            c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def set_disabled(self, user_id: int, disabled: bool) -> None:
        with self.db() as c:
            c.execute("UPDATE users SET disabled=? WHERE id=?", (int(disabled), user_id))
            if disabled:
                c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def set_admin(self, user_id: int, is_admin: bool) -> None:
        with self.db() as c:
            c.execute("UPDATE users SET is_admin=? WHERE id=?", (int(is_admin), user_id))

    def delete_user(self, user_id: int) -> None:
        with self.db() as c:
            c.execute("DELETE FROM users WHERE id=?", (user_id,))
            c.execute("DELETE FROM formats WHERE owner_id=?", (user_id,))
        shutil.rmtree(self.user_dir(user_id), ignore_errors=True)

    def count_admins(self) -> int:
        with self.db() as c:
            return c.execute("SELECT COUNT(*) FROM users WHERE is_admin=1 AND disabled=0").fetchone()[0]

    # --- sessions
    def new_session(self, user: User) -> str:
        token = secrets.token_urlsafe(32)
        with self.db() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
            c.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                      (_sha(token), user.id, secrets.token_urlsafe(24), time.time() + SESSION_TTL))
        return token

    def session(self, token: str | None) -> Session | None:
        if not token:
            return None
        with self.db() as c:
            row = c.execute("SELECT s.csrf, s.expires_at, u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                            "WHERE s.token_hash=?", (_sha(token),)).fetchone()
        if row is None or row["expires_at"] < time.time() or row["disabled"]:
            return None
        return Session(user=self._user(row), csrf=row["csrf"])  # type: ignore[arg-type]

    def end_session(self, token: str | None) -> None:
        if token:
            with self.db() as c:
                c.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))

    # --- LLM settings
    def set_llm(self, user_id: int, base_url: str, model: str, api_key: str | None, keep_key: bool) -> None:
        with self.db() as c:
            old = c.execute("SELECT api_key_enc FROM llm_settings WHERE user_id=?", (user_id,)).fetchone()
            enc = old["api_key_enc"] if (keep_key and old) else (
                self._fernet.encrypt(api_key.encode()).decode() if api_key else None)
            c.execute("INSERT INTO llm_settings VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                      "base_url=excluded.base_url, model=excluded.model, api_key_enc=excluded.api_key_enc, "
                      "updated_at=excluded.updated_at", (user_id, base_url, model, enc, time.time()))

    def clear_llm(self, user_id: int) -> None:
        with self.db() as c:
            c.execute("DELETE FROM llm_settings WHERE user_id=?", (user_id,))

    def llm(self, user_id: int, with_key: bool = False) -> dict[str, Any] | None:
        """The user's LLM settings; the key is decrypted only when ``with_key`` (for the user's own job)."""
        with self.db() as c:
            row = c.execute("SELECT * FROM llm_settings WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            return None
        out: dict[str, Any] = {"base_url": row["base_url"], "model": row["model"],
                               "has_key": bool(row["api_key_enc"]), "updated_at": row["updated_at"]}
        if with_key and row["api_key_enc"]:
            out["api_key"] = self._fernet.decrypt(row["api_key_enc"].encode()).decode()
        return out

    # --- datasets
    def add_dataset(self, user_id: int, ds_id: str, name: str, fmt: str, has_schema: bool, size: int) -> None:
        with self.db() as c:
            c.execute("INSERT INTO datasets VALUES (?,?,?,?,?,?,?)",
                      (ds_id, user_id, name, fmt, int(has_schema), size, time.time()))

    def datasets(self, user_id: int) -> list[dict[str, Any]]:
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM datasets WHERE user_id=? ORDER BY created_at DESC",
                                               (user_id,))]

    def dataset(self, user_id: int, ds_id: str) -> dict[str, Any] | None:
        with self.db() as c:
            r = c.execute("SELECT * FROM datasets WHERE id=? AND user_id=?", (ds_id, user_id)).fetchone()
        return dict(r) if r else None

    def dataset_dir(self, user_id: int, ds_id: str) -> Path:
        return self.user_dir(user_id) / "datasets" / ds_id

    def delete_dataset(self, user_id: int, ds_id: str) -> bool:
        with self.db() as c:
            n = c.execute("DELETE FROM datasets WHERE id=? AND user_id=?", (ds_id, user_id)).rowcount
        if n:
            shutil.rmtree(self.dataset_dir(user_id, ds_id), ignore_errors=True)
        return bool(n)

    # --- runs
    def add_run(self, user_id: int, run_id: str, name: str, source_format: str, target_format: str,
                dataset_id: str | None) -> None:
        with self.db() as c:
            c.execute("INSERT INTO runs(id, user_id, name, source_format, target_format, dataset_id, created_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (run_id, user_id, name, source_format, target_format, dataset_id, time.time()))

    def update_run(self, user_id: int, run_id: str, **fields: Any) -> None:
        keys = [k for k in fields if k in ("name", "note", "target_format")]
        if keys:
            with self.db() as c:
                c.execute(f"UPDATE runs SET {', '.join(k + '=?' for k in keys)} WHERE id=? AND user_id=?",
                          (*[fields[k] for k in keys], run_id, user_id))

    def runs(self, user_id: int) -> list[dict[str, Any]]:
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM runs WHERE user_id=? ORDER BY created_at DESC",
                                               (user_id,))]

    def run(self, user_id: int, run_id: str) -> dict[str, Any] | None:
        with self.db() as c:
            r = c.execute("SELECT * FROM runs WHERE id=? AND user_id=?", (run_id, user_id)).fetchone()
        return dict(r) if r else None

    def run_dir(self, user_id: int, run_id: str) -> Path:
        return self.user_dir(user_id) / "runs" / run_id

    def delete_run(self, user_id: int, run_id: str) -> bool:
        with self.db() as c:
            n = c.execute("DELETE FROM runs WHERE id=? AND user_id=?", (run_id, user_id)).rowcount
            c.execute("DELETE FROM jobs WHERE run_id=? AND user_id=? AND status IN ('done','failed')",
                      (run_id, user_id))
        if n:
            shutil.rmtree(self.run_dir(user_id, run_id), ignore_errors=True)
        return bool(n)

    # --- jobs
    def add_job(self, job_id: str, user_id: int, run_id: str | None, kind: str,
                params: dict[str, Any] | None = None) -> None:
        with self.db() as c:
            c.execute("INSERT INTO jobs(id, user_id, run_id, kind, status, stage, created_at, params) "
                      "VALUES (?,?,?,?, 'queued', 'waiting for a free worker', ?, ?)",
                      (job_id, user_id, run_id, kind, time.time(), json.dumps(params or {})))

    def add_job_checked(self, job_id: str, user_id: int, run_id: str | None, kind: str, params: dict[str, Any],
                        per_user: int) -> str | None:
        """Insert a queued job unless the run is busy or the user is at the limit; returns the reason if not.

        The check and the insert run in one write transaction, so two web processes cannot both pass it.
        """
        with self._lock:
            c = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
            try:
                c.execute("BEGIN IMMEDIATE")
                active = c.execute("SELECT run_id FROM jobs WHERE user_id=? AND status IN ('queued','running')",
                                   (user_id,)).fetchall()
                if run_id is not None and any(r[0] == run_id for r in active):
                    c.execute("ROLLBACK")
                    return "another task is still running on this run; wait until it finishes"
                if len(active) >= per_user:
                    c.execute("ROLLBACK")
                    return (f"you already have {len(active)} task(s) running (limit {per_user}); "
                            "wait until one finishes")
                c.execute("INSERT INTO jobs(id, user_id, run_id, kind, status, stage, created_at, params) "
                          "VALUES (?,?,?,?, 'queued', 'waiting for a free worker', ?, ?)",
                          (job_id, user_id, run_id, kind, time.time(), json.dumps(params)))
                c.execute("COMMIT")
                return None
            finally:
                c.close()

    def update_job(self, job_id: str, **fields: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result_url", "started_at", "finished_at", "worker",
                   "heartbeat_at", "cancel_requested"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        with self.db() as c:
            c.execute(f"UPDATE jobs SET {', '.join(k + '=?' for k in keys)} WHERE id=?",
                      (*[fields[k] for k in keys], job_id))

    def finish_job(self, job_id: str, status: str, **fields: Any) -> bool:
        """Move a job to done/failed unless it already finished (the first writer wins)."""
        # one statement, so a poller never sees "done" without its result_url
        allowed = {"stage", "progress", "error", "result_url"}
        keys = [k for k in fields if k in allowed]
        sets = ", ".join(["status=?", "finished_at=?", *(k + "=?" for k in keys)])
        with self.db() as c:
            n = c.execute(f"UPDATE jobs SET {sets} WHERE id=? AND status IN ('queued','running')",
                          (status, time.time(), *[fields[k] for k in keys], job_id)).rowcount
        return bool(n)

    def claim_job(self, job_id: str, worker: str) -> dict[str, Any] | None:
        """queued -> running for one worker; None when the job is gone, finished, cancelled or taken."""
        now = time.time()
        with self.db() as c:
            n = c.execute("UPDATE jobs SET status='running', stage='starting', worker=?, started_at=?, "
                          "heartbeat_at=? WHERE id=? AND status='queued' AND cancel_requested=0",
                          (worker, now, now, job_id)).rowcount
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone() if n else None
        return dict(row) if row else None

    def job_any(self, job_id: str) -> dict[str, Any] | None:
        """A job by id, for the worker and the watchdog only (never for a page)."""
        with self.db() as c:
            r = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(r) if r else None

    def job(self, user_id: int, job_id: str) -> dict[str, Any] | None:
        with self.db() as c:
            r = c.execute("SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user_id)).fetchone()
        return dict(r) if r else None

    def jobs(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with self.db() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM jobs WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user_id, limit))]

    def active_jobs(self, user_id: int, run_id: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM jobs WHERE user_id=? AND status IN ('queued','running')"
        args: tuple = (user_id,)
        if run_id is not None:
            q += " AND run_id=?"
            args += (run_id,)
        with self.db() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY created_at", args)]

    def jobs_with_status(self, *statuses: str) -> list[dict[str, Any]]:
        with self.db() as c:
            return [dict(r) for r in c.execute(
                f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY created_at",
                statuses)]

    def queue_position(self, job: dict[str, Any]) -> int:
        """1 = the next task to start."""
        with self.db() as c:
            return c.execute("SELECT COUNT(*) FROM jobs WHERE status='queued' AND created_at <= ?",
                             (job["created_at"],)).fetchone()[0]

    def job_counts(self, since: float = 0) -> dict[str, int]:
        """Counts by status over every account (no user data: for the administrators' system page)."""
        with self.db() as c:
            rows = c.execute("SELECT status, COUNT(*) FROM jobs WHERE created_at >= ? GROUP BY status",
                             (since,)).fetchall()
        return {r[0]: r[1] for r in rows}

    def fail_interrupted_jobs(self) -> int:
        with self.db() as c:
            return c.execute("UPDATE jobs SET status='failed', error='interrupted by a server restart', "
                             "finished_at=? WHERE status IN ('queued','running')", (time.time(),)).rowcount

    # --- formats
    def formats(self, owner_id: int) -> list[dict[str, Any]]:
        """Format definitions of one owner (0 = the system formats)."""
        with self.db() as c:
            return [_fmt_row(r) for r in c.execute("SELECT * FROM formats WHERE owner_id=? ORDER BY title",
                                                   (owner_id,))]

    def format_def(self, owner_id: int, key: str) -> dict[str, Any] | None:
        with self.db() as c:
            r = c.execute("SELECT * FROM formats WHERE owner_id=? AND key=?", (owner_id, key)).fetchone()
        return _fmt_row(r) if r else None

    def save_format(self, owner_id: int, key: str, title: str, description: str, base: str,
                    options: dict[str, str], old_key: str | None = None,
                    schema_name: str = "", schema_text: str = "") -> None:
        """Create or update a definition; ``schema_text`` is its default schema (labeling config, label list...)."""
        now = time.time()
        with self.db() as c:
            try:
                if old_key:
                    n = c.execute("UPDATE formats SET key=?, title=?, description=?, base=?, options=?, updated_at=?, "
                                  "schema_name=?, schema_text=? WHERE owner_id=? AND key=?",
                                  (key, title, description, base, json.dumps(options), now, schema_name, schema_text,
                                   owner_id, old_key)).rowcount
                    if not n:
                        raise KeyError(old_key)
                else:
                    c.execute("INSERT INTO formats (id, owner_id, key, title, description, base, options, created_at, "
                              "updated_at, schema_name, schema_text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (secrets.token_hex(6), owner_id, key, title, description, base, json.dumps(options),
                               now, now, schema_name, schema_text))
            except sqlite3.IntegrityError as e:
                raise ValueError(f"a format with the key {key!r} already exists") from e

    def delete_format(self, owner_id: int, key: str) -> bool:
        with self.db() as c:
            return bool(c.execute("DELETE FROM formats WHERE owner_id=? AND key=?", (owner_id, key)).rowcount)

    def setting(self, key: str, default: Any = None) -> Any:
        with self.db() as c:
            r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_setting(self, key: str, value: Any) -> None:
        with self.db() as c:
            c.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))


def _fmt_row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["options"] = json.loads(d["options"] or "{}")
    return d


def _migrate(c: sqlite3.Connection) -> None:
    """Add the columns that newer versions need to a database made by an older one."""
    def cols(table: str) -> set[str]:
        return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}

    for table, name, decl in (("jobs", "params", "TEXT NOT NULL DEFAULT '{}'"), ("jobs", "worker", "TEXT"),
                              ("jobs", "heartbeat_at", "REAL"),
                              ("jobs", "cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
                              ("runs", "note", "TEXT NOT NULL DEFAULT ''"),
                              ("formats", "schema_name", "TEXT NOT NULL DEFAULT ''"),
                              ("formats", "schema_text", "TEXT NOT NULL DEFAULT ''")):
        if name not in cols(table):
            c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def job_public(job: dict[str, Any]) -> dict[str, Any]:
    """The job fields shown to its owner (JSON for status polling)."""
    now = time.time()
    start = job.get("started_at") or job["created_at"]
    end = job.get("finished_at") or now
    hb = job.get("heartbeat_at")
    return {"id": job["id"], "kind": job["kind"], "run_id": job["run_id"], "status": job["status"],
            "stage": job["stage"], "progress": job["progress"], "error": job["error"],
            "result_url": job["result_url"], "elapsed_s": round(end - start, 1),
            "waited_s": round((job.get("started_at") or now) - job["created_at"], 1),
            "heartbeat_s": round(now - hb, 1) if hb and job["status"] == "running" else None,
            "worker": job.get("worker"), "cancel_requested": bool(job.get("cancel_requested")),
            "done": job["status"] in ("done", "failed")}


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)

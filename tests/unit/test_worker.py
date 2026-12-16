"""Production mode: Redis queue, worker processes, heartbeats and the watchdog (with fakeredis)."""

import io
import re
import time
import zipfile

import pytest

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from corpus_transfer.web import jobs as jobs_mod  # noqa: E402
from corpus_transfer.web.app import create_app  # noqa: E402
from corpus_transfer.web.jobs import RedisBackend  # noqa: E402
from corpus_transfer.web.store import Store  # noqa: E402
from corpus_transfer.web.worker import Worker  # noqa: E402

PW = "correct-horse-1"


@pytest.fixture
def server(monkeypatch):
    import redis

    srv = fakeredis.FakeServer()
    monkeypatch.setattr(redis.Redis, "from_url",
                        classmethod(lambda cls, url, **kw: fakeredis.FakeRedis(server=srv, decode_responses=True)))
    for var in ("CT_ADMIN_USER", "CT_ADMIN_PASSWORD", "CT_ALLOW_SIGNUP"):
        monkeypatch.delenv(var, raising=False)
    return srv


def client(srv):
    return fakeredis.FakeRedis(server=srv, decode_responses=True)


def login(app, name):
    c = TestClient(app)
    r = c.post("/login", data={"username": name, "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
    c.csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)
    return c


def _zip(folder):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in folder.iterdir():
            z.write(f, f"brat/{f.name}")
    return buf.getvalue()


class FakeProc:
    """Stands in for the child process of a task."""

    def __init__(self, alive=True, exitcode=None):
        self.alive, self.exitcode, self.pid = alive, exitcode, 4242
        self.terminated = False

    def start(self):
        pass

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        pass

    def terminate(self):
        self.terminated, self.alive, self.exitcode = True, False, -15

    def kill(self):
        self.terminate()


class FakeCtx:
    def __init__(self, proc):
        self.proc = proc

    def Process(self, **kw):  # noqa: N802 - mirrors multiprocessing
        return self.proc


def test_web_queues_and_worker_runs_in_a_child_process(server, tmp_path, fix):
    app = create_app(tmp_path, redis_url="redis://fake")
    assert app.state.jobs.mode == "redis"
    app.state.store.create_user("alice", PW)
    c = login(app, "alice")
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "brat", "target_format": "labelstudio"},
               files={"source": ("c.zip", _zip(fix / "doc017" / "brat")),
                      "target_schema": ("ls.xml", (fix / "doc017" / "labelstudio.xml").read_bytes())},
               follow_redirects=False)
    jid = r.headers["location"].split("task=")[-1]
    j = c.get(f"/jobs/{jid}.json").json()
    assert j["status"] == "queued" and j["queue_position"] == 1 and j["workers_online"] == 0
    assert "No worker is online" in c.get(f"/jobs/{jid}").text
    w = Worker(str(tmp_path), "redis://fake", concurrency=1, name="w1", client=client(server))
    end = time.time() + 120
    while time.time() < end:
        w.step()
        j = c.get(f"/jobs/{jid}.json").json()
        if j["done"]:
            break
        time.sleep(0.05)
    assert j["status"] == "done", j
    assert j["worker"] == "w1" and j["result_url"].startswith("/runs/")
    assert "Review mapping" in c.get(j["result_url"]).text
    for _ in range(50):  # the worker notices the child's exit and acknowledges the task
        w.step()
        if not w.slots:
            break
        time.sleep(0.05)
    assert not client(server).lrange("ct:processing:w1", 0, -1)


def test_dead_child_process_is_reported(server, tmp_path):
    st = Store(tmp_path)
    u = st.create_user("bob", PW)
    st.add_job("j1", u.id, None, "inspect", {})
    r = client(server)
    r.lpush("ct:queue", "j1")
    w = Worker(str(tmp_path), "redis://fake", concurrency=1, name="w1", client=r)
    w.ctx = FakeCtx(FakeProc(alive=False, exitcode=-9))  # the kernel killed it (e.g. out of memory)
    w.step()  # takes and starts the task
    assert st.job(u.id, "j1")["status"] == "running"
    w.step()  # notices the exit
    j = st.job(u.id, "j1")
    assert j["status"] == "failed" and "SIGKILL" in j["error"] and "out of memory" in j["error"]
    assert not r.lrange("ct:processing:w1", 0, -1)


def test_cancel_and_time_limit_stop_the_child(server, tmp_path):
    st = Store(tmp_path)
    u = st.create_user("bob", PW)
    r = client(server)
    w = Worker(str(tmp_path), "redis://fake", concurrency=2, name="w1", client=r)
    from corpus_transfer.web.jobs import JobManager

    jm = JobManager(st, per_user=5, backend=RedisBackend(st, "", client=r))
    a = jm.submit(u.id, "r1", "inspect", {})
    b = jm.submit(u.id, "r2", "inspect", {})
    procs = [FakeProc(), FakeProc()]
    w.ctx = FakeCtx(procs[0])
    w.step()
    w.ctx = FakeCtx(procs[1])
    w.step()
    assert {st.job(u.id, a)["status"], st.job(u.id, b)["status"]} == {"running"}
    jm.cancel(u.id, a)
    w.check()
    assert st.job(u.id, a)["status"] == "failed" and st.job(u.id, a)["error"] == "cancelled by you"
    assert procs[0].terminated
    w.timeout = 0
    w.check()
    assert "time limit" in st.job(u.id, b)["error"] and procs[1].terminated
    # a queued task cancelled before any worker took it never starts
    c = jm.submit(u.id, "r3", "inspect", {})
    jm.cancel(u.id, c)
    w.ctx = FakeCtx(FakeProc())
    w.step()
    assert st.job(u.id, c)["status"] == "failed" and not w.slots


def test_watchdog_handles_a_worker_that_died(server, tmp_path, monkeypatch):
    st = Store(tmp_path)
    u = st.create_user("bob", PW)
    r = client(server)
    b = RedisBackend(st, "", client=r)
    old = time.time() - 120
    # 1) a running task whose worker vanished: no heartbeat key, old heartbeat
    st.add_job("run1", u.id, "r1", "inspect", {})
    st.claim_job("run1", "ghost")
    st.update_job("run1", heartbeat_at=old)
    # 2) a task the dead worker had taken but not started
    st.add_job("q1", u.id, "r2", "inspect", {})
    r.lpush("ct:processing:ghost", "q1")
    # 3) a queued task that Redis lost (e.g. restarted without persistence)
    st.add_job("q2", u.id, "r3", "inspect", {})
    with st.db() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE id='q2'", (old,))
    # 4) a running task of a live worker is left alone
    st.add_job("ok", u.id, "r4", "inspect", {})
    st.claim_job("ok", "alive")
    r.set("ct:hb:ok", "alive", ex=20)
    r.set("ct:worker:alive", '{"name": "alive"}', ex=20)
    assert b.reap(force=True) == 1
    j = st.job(u.id, "run1")
    assert j["status"] == "failed" and "stopped responding" in j["error"]
    assert set(r.lrange("ct:queue", 0, -1)) == {"q1", "q2"}
    assert not r.exists("ct:processing:ghost")
    assert st.job(u.id, "ok")["status"] == "running"
    # the lock lets only one process reap per period
    monkeypatch.setattr(jobs_mod, "REAP_EVERY", 10)
    b.reap()  # takes the lock for this period
    st.add_job("run2", u.id, "r5", "inspect", {})
    st.claim_job("run2", "ghost")
    st.update_job("run2", heartbeat_at=old)
    assert b.reap() == 0  # another process holds the lock for this period
    assert st.job(u.id, "run2")["status"] == "running"


def test_login_rate_limit_is_shared_by_web_processes(server, tmp_path):
    a1 = create_app(tmp_path, redis_url="redis://fake")
    a2 = create_app(tmp_path, redis_url="redis://fake")  # a second gunicorn worker on the same data
    a1.state.store.create_user("carol", PW)
    for i in range(10):
        app = a1 if i % 2 else a2
        r = TestClient(app).post("/login", data={"username": "carol", "password": "wrong-password"})
        assert r.status_code == 401
    r = TestClient(a1).post("/login", data={"username": "carol", "password": PW})
    assert r.status_code == 429


def test_system_page_lists_workers(server, tmp_path):
    app = create_app(tmp_path, redis_url="redis://fake")
    app.state.store.create_user("root", PW, is_admin=True)
    w = Worker(str(tmp_path), "redis://fake", concurrency=3, name="w-test", client=client(server))
    w.announce()
    page = login(app, "root").get("/admin/system")
    assert page.status_code == 200 and "w-test" in page.text and "Alive" in page.text

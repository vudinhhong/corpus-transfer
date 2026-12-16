import io
import json
import re
import sqlite3
import threading
import time
import zipfile

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from corpus_transfer.web.app import create_app  # noqa: E402
from corpus_transfer.web.jobs import JobManager, JobRejected  # noqa: E402
from corpus_transfer.web.store import Store  # noqa: E402

from ..conftest import ls_export_variant  # noqa: E402

PW = "correct-horse-1"


def _zip(folder):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in folder.iterdir():
            z.write(f, f"brat/{f.name}")
    return buf.getvalue()


@pytest.fixture
def app(tmp_path, monkeypatch):
    for var in ("CT_ADMIN_USER", "CT_ADMIN_PASSWORD", "CT_LLM_ALLOW_PRIVATE", "CT_ALLOW_SIGNUP", "CT_REDIS_URL"):
        monkeypatch.delenv(var, raising=False)
    a = create_app(tmp_path / "data", workers=2)
    a.state.store.create_user("admin", PW, is_admin=True)
    a.state.store.create_user("alice", PW)
    a.state.store.create_user("bob", PW)
    return a


def login(app, name):
    c = TestClient(app)
    r = c.post("/login", data={"username": name, "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
    c.csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)
    return c


def wait_job(c, location, timeout=30):
    jid = location.split("task=")[1] if "task=" in location else location.rstrip("/").split("/")[-1]
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/jobs/{jid}.json").json()
        if j["done"]:
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def new_run(c, fix):
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "brat", "target_format": "labelstudio"},
               files={"source": ("corpus.zip", _zip(fix / "doc017" / "brat")),
                      "target_schema": ("labelstudio.xml", (fix / "doc017" / "labelstudio.xml").read_bytes())},
               follow_redirects=False)
    assert r.status_code == 303 and "?task=" in r.headers["location"]
    j = wait_job(c, r.headers["location"])
    assert j["status"] == "done", j
    return j["result_url"]


MAPPING = {"action::span::PER": "rename", "target::span::PER": "PERSON",
           "action::span::ORG": "rename", "target::span::ORG": "ORGANIZATION",
           "action::span::LOC": "rename", "target::span::LOC": "LOCATION",
           "action::relation::WORKS_FOR": "rename_and_swap", "target::relation::WORKS_FOR": "EMPLOYS",
           "convert": "1", "decisions": ""}


def test_full_web_flow_with_background_tasks(app, fix, tmp_path):
    c = login(app, "alice")
    assert c.get("/healthz").json()["status"] == "ok"
    url = new_run(c, fix)
    page = c.get(url)
    assert page.status_code == 200 and "WORKS_FOR" in page.text
    r = c.post(f"{url}/mapping", data={**MAPPING, "csrf": c.csrf}, follow_redirects=False)
    assert r.status_code == 303
    assert wait_job(c, r.headers["location"])["status"] == "done"
    mapping = c.get(f"{url}/download/mapping").json()
    assert mapping["provenance"]["approved_by"] == "alice"  # recorded from the session, not from the form
    pkg = c.get(f"{url}/download/package")
    assert pkg.status_code == 200
    imp = tmp_path / "imp.json"
    imp.write_bytes(pkg.content)
    export = json.dumps(ls_export_variant(imp)).encode()
    r = c.post(f"{url}/verify", files={"observed": ("export.json", export)},
               data={"tool_version": "1.23.0", "csrf": c.csrf}, follow_redirects=False)
    j = wait_job(c, r.headers["location"])
    assert j["status"] == "done" and j["result_url"].endswith("?step=4")
    rep = c.get(f"{url}/download/report.json").json()
    assert rep["post_import_verified"] and rep["summary"]["annotations_by_status"] == {"approved_change": 4}
    page = c.get(f"{url}/report").text
    assert "export of the target tool" in page and ">Pass<" in page and 'href="/runs/' in page  # inside the layout
    assert "level: post-import" in c.get(f"{url}/download/report.html").text
    steps = c.get(url).text  # the run opens on the last step, with only that step on screen
    assert "Step 4 · Verify after import" in steps and "Step 2 · Review the mapping" not in steps
    assert "Step 2 · Review the mapping" in c.get(f"{url}?step=2").text
    assert "Download package" in c.get(f"{url}?step=3").text
    tasks = c.get("/jobs").text
    assert tasks.count("done") >= 3


def test_login_required_everywhere(app):
    c = TestClient(app)
    for path in ("/", "/datasets", "/jobs", "/settings", "/runs/x", "/admin"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    assert c.get("/jobs/abc.json").status_code == 401
    r = c.post("/login", data={"username": "alice", "password": "wrong-password"})
    assert r.status_code == 401


def test_users_cannot_reach_each_others_data(app, fix):
    a, b, adm = login(app, "alice"), login(app, "bob"), login(app, "admin")
    url = new_run(a, fix)
    rid = url.split("/")[-1]
    r = a.post("/datasets", data={"csrf": a.csrf, "name": "secret-corpus", "format": "brat"},
               files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    assert r.status_code == 303
    ds_id = app.state.store.datasets(1 + 1)[0]["id"]  # alice has id 2
    jid = a.get("/jobs").text.split("/jobs/")[1].split('"')[0]
    for other in (b, adm):  # another user, and an administrator
        assert rid not in other.get("/").text and "secret-corpus" not in other.get("/datasets").text
        for path in (url, f"{url}/report", f"{url}/download/report.json", f"{url}/download/manifest",
                     f"/jobs/{jid}", f"/jobs/{jid}.json"):
            assert other.get(path, follow_redirects=False).status_code == 404, path
        for path, data in ((f"{url}/delete", {}), (f"{url}/mapping", MAPPING), (f"/datasets/{ds_id}/delete", {})):
            assert other.post(path, data={**data, "csrf": other.csrf}, follow_redirects=False).status_code == 404
        r = other.post("/runs", data={"csrf": other.csrf, "dataset_id": ds_id, "target_format": "labelstudio"},
                       follow_redirects=False)
        assert r.status_code == 404
    assert a.get(url).status_code == 200  # still there
    # Files are kept apart on disk as well.
    st = app.state.store
    assert st.run_dir(2, rid).exists() and not st.run_dir(3, rid).exists()


def test_dataset_library_and_run_from_dataset(app, fix):
    c = login(app, "alice")
    c.post("/datasets", data={"csrf": c.csrf, "name": "doc017", "format": "brat"},
           files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))})
    ds = app.state.store.datasets(2)[0]
    r = c.post("/runs", data={"csrf": c.csrf, "dataset_id": ds["id"], "target_format": "labelstudio"},
               files={"target_schema": ("labelstudio.xml", (fix / "doc017" / "labelstudio.xml").read_bytes())},
               follow_redirects=False)
    j = wait_job(c, r.headers["location"])
    assert j["status"] == "done"
    assert "doc017" in c.get("/").text
    # The run has its own copy: deleting the dataset keeps the run usable.
    assert c.post(f"/datasets/{ds['id']}/delete", data={"csrf": c.csrf}, follow_redirects=False).status_code == 303
    assert c.get(j["result_url"]).status_code == 200


def test_csrf_token_is_checked(app, fix):
    c = login(app, "alice")
    r = c.post("/runs", data={"csrf": "forged", "source_format": "brat", "target_format": "labelstudio"},
               files={"source": ("corpus.zip", _zip(fix / "doc017" / "brat"))})
    assert r.status_code == 403
    assert c.post("/settings/llm/clear", data={}).status_code == 422
    assert app.state.store.runs(2) == []


def test_llm_settings_are_private_encrypted_and_used_only_for_the_owner(app, fix, monkeypatch):
    import corpus_transfer.assist as assist

    monkeypatch.setenv("LLM_API_KEY", "SERVER-KEY-MUST-NOT-LEAK")
    monkeypatch.setenv("LLM_BASE_URL", "http://server-default.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "server-model")
    a, b = login(app, "alice"), login(app, "bob")
    # Private network endpoints are refused unless the operator allows them.
    r = a.post("/settings/llm", data={"csrf": a.csrf, "base_url": "http://127.0.0.1:9/v1", "model": "m"})
    assert r.status_code == 400 and "non-public" in r.text
    monkeypatch.setenv("CT_LLM_ALLOW_PRIVATE", "1")
    r = a.post("/settings/llm", data={"csrf": a.csrf, "base_url": "http://127.0.0.1:9/v1", "model": "alice-model",
                                       "api_key": "sk-alice-secret"}, follow_redirects=False)
    assert r.status_code == 303
    page = a.get("/settings").text
    assert "alice-model" in page and "sk-alice-secret" not in page
    raw = sqlite3.connect(app.state.store.db_path).execute("SELECT api_key_enc FROM llm_settings").fetchone()[0]
    assert "sk-alice-secret" not in raw
    assert "alice-model" not in b.get("/settings").text

    calls = []

    def fake_call(messages, base_url, model, api_key=None, timeout=120.0):
        calls.append((base_url, model, api_key, json.dumps(messages)))
        return json.dumps({"suggestions": [{"kind": "span", "source_label": "PER", "action": "rename",
                                            "target_label": "PERSON", "evidence": ["guide:1"], "reason": "same"}]})

    monkeypatch.setattr(assist, "call_llm", fake_call)
    url = new_run(a, fix)
    r = a.post(f"{url}/suggest", data={"csrf": a.csrf},
               files={"guideline": ("g.md", b"PER marks a person.\n\nORG marks an organisation.")},
               follow_redirects=False)
    j = wait_job(a, r.headers["location"])
    assert j["status"] == "done", j
    assert calls == [("http://127.0.0.1:9/v1", "alice-model", "sk-alice-secret", calls[0][3])]
    assert "Lan" not in calls[0][3]  # no corpus text is sent
    assert "mapping.suggested.json" in a.get(url).text

    # Bob has no LLM settings: he gets an error, never the server's or Alice's configuration.
    url_b = new_run(b, fix)
    r = b.post(f"{url_b}/suggest", data={"csrf": b.csrf}, follow_redirects=False)
    assert r.status_code == 400 and len(calls) == 1


def test_admin_manages_accounts(app):
    adm, alice = login(app, "admin"), login(app, "alice")
    assert alice.get("/admin", follow_redirects=False).status_code == 404
    r = adm.post("/admin/users", data={"csrf": adm.csrf, "username": "carol", "password": PW},
                 follow_redirects=False)
    assert r.status_code == 303
    login(app, "carol")
    uid = app.state.store.find_user("alice").id
    adm.post(f"/admin/users/{uid}/disable", data={"csrf": adm.csrf})
    assert alice.get("/", follow_redirects=False).status_code == 303  # session ended
    me = app.state.store.find_user("admin").id
    assert adm.post(f"/admin/users/{me}/delete", data={"csrf": adm.csrf}).status_code == 400
    adm.post(f"/admin/users/{uid}/delete", data={"csrf": adm.csrf})
    assert app.state.store.find_user("alice") is None
    assert not app.state.store.user_dir(uid).exists()


def test_change_password_and_signup_switch(app, tmp_path):
    c = login(app, "bob")
    r = c.post("/account/password", data={"csrf": c.csrf, "current": "nope-nope-nope", "new": "x" * 12,
                                            "new2": "x" * 12})
    assert r.status_code == 400
    r = c.post("/account/password", data={"csrf": c.csrf, "current": PW, "new": "brand-new-pass",
                                            "new2": "brand-new-pass"}, follow_redirects=False)
    assert r.status_code == 303
    assert app.state.store.authenticate("bob", "brand-new-pass") is not None
    assert TestClient(app).get("/signup").status_code == 404
    open_app = create_app(tmp_path / "other", allow_signup=True)
    s = TestClient(open_app)
    r = s.post("/signup", data={"username": "dana", "password": PW, "password2": PW}, follow_redirects=False)
    assert r.status_code == 303 and s.get("/").status_code == 200


def test_login_rate_limit(app):
    c = TestClient(app)
    for _ in range(10):
        c.post("/login", data={"username": "alice", "password": "bad-password"})
    r = c.post("/login", data={"username": "alice", "password": PW})
    assert r.status_code == 429


def test_job_limits_and_restart(tmp_path, monkeypatch):
    from corpus_transfer.web import tasks

    st = Store(tmp_path)
    u = st.create_user("eve", PW)
    jm = JobManager(st, workers=2, per_user=2, redis_url="")
    gate = threading.Event()

    def slow(store, job, params, progress):
        progress("working", 0.5)
        gate.wait(10)
        return "/done"

    monkeypatch.setitem(tasks.TASKS, "slow", slow)
    j1 = jm.submit(u.id, "run1", "slow", {})
    with pytest.raises(JobRejected):
        jm.submit(u.id, "run1", "slow", {})  # same run is busy
    jm.submit(u.id, "run2", "slow", {})
    with pytest.raises(JobRejected):
        jm.submit(u.id, "run3", "slow", {})  # per-user limit
    time.sleep(0.3)
    assert st.job(u.id, j1)["stage"] == "working"
    assert st.job(u.id, j1)["heartbeat_at"]
    gate.set()
    jm.shutdown()
    for _ in range(100):
        if not st.active_jobs(u.id):
            break
        time.sleep(0.05)
    assert st.job(u.id, j1)["status"] == "done"
    st.add_job("stale", u.id, None, "inspect")
    JobManager(Store(tmp_path), redis_url="")  # a restart (single-process mode) marks unfinished jobs as failed
    assert st.job(u.id, "stale")["status"] == "failed"


def test_zip_slip_rejected(app, tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../../evil.txt", "x")
    c = login(app, "alice")
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "brat", "target_format": "labelstudio"},
               files={"source": ("c.zip", buf.getvalue())})
    assert r.status_code == 400
    assert not list(tmp_path.rglob("evil.txt"))


def test_task_pages_show_live_and_failed_states(app, monkeypatch):
    from corpus_transfer.web import tasks

    c = login(app, "alice")
    st, uid = app.state.store, app.state.store.find_user("alice").id
    gate = threading.Event()
    st.add_run(uid, "r1", "demo", "brat", "labelstudio", None)

    def slow(store, job, params, progress):
        progress("reading the corpus", 0.4)
        gate.wait(10)
        return "/runs/r1"

    monkeypatch.setitem(tasks.TASKS, "inspect", slow)
    jid = app.state.jobs.submit(uid, "r1", "inspect", {})
    time.sleep(0.2)
    for path in (f"/jobs/{jid}", "/runs/r1", "/jobs"):
        page = c.get(path)
        assert page.status_code == 200 and f'data-job="{jid}"' in page.text and "reading the corpus" in page.text
    assert f'data-job="{jid}"' in c.get("/").text
    gate.set()
    st.add_run(uid, "r2", "broken", "brat", "labelstudio", None)

    def boom(store, job, params, progress):
        raise ValueError("no .ann files found")

    monkeypatch.setitem(tasks.TASKS, "inspect", boom)
    app.state.jobs.submit(uid, "r2", "inspect", {})
    for _ in range(100):
        if not st.active_jobs(uid):
            break
        time.sleep(0.05)
    page = c.get("/runs/r2")
    assert page.status_code == 200 and "no .ann files found" in page.text
    page = c.get("/runs/missing", headers={"accept": "text/html"})
    assert page.status_code == 404 and "Not found" in page.text


def test_pages_use_static_assets_under_a_strict_csp(app, fix):
    c = login(app, "alice")
    url = new_run(c, fix)
    assert c.get("/static/app.css").status_code == 200 and c.get("/static/app.js").status_code == 200
    for path in ("/", url, "/datasets", "/jobs", "/settings"):
        r = c.get(path)
        assert "script-src 'self'" in r.headers["content-security-policy"], path
        # no inline scripts or inline event handlers, which the policy would block
        assert "<script>" not in r.text and not re.search(r"\son(submit|click|change)=", r.text), path
    assert "Review mapping" in c.get("/").text


def test_failed_inspection_is_shown_as_failed(app, fix):
    c = login(app, "alice")
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("notes/readme.md", "no annotations here")
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "inception-xmi", "target_format": "brat",
                              "name": "no-xmi"},
               files={"source": ("corpus.zip", bad.getvalue())}, follow_redirects=False)
    assert wait_job(c, r.headers["location"])["status"] == "failed"
    assert "Inspection failed" in c.get("/").text
    page = c.get(f"/runs/{app.state.store.runs(2)[0]['id']}").text
    assert "could not be inspected" in page


def test_labelstudio_without_config_generates_one(app, fix):
    c = login(app, "alice")
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "brat", "target_format": "labelstudio", "name": "gen"},
               files={"source": ("corpus.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    assert wait_job(c, r.headers["location"])["status"] == "done"
    run_id = app.state.store.runs(2)[0]["id"]
    from corpus_transfer.runstore.run import Run
    run = Run(app.state.store.run_dir(2, run_id))
    m = json.loads(run.p("mapping.draft.json").read_text())
    for rule in m["span_rules"] + m["relation_rules"]:
        rule["action"], rule["target_label"] = "rename", rule["source_label"]
    run.p("m.json").write_text(json.dumps(m))
    run.convert(run.p("m.json"))
    assert "/download/labeling-config" in c.get(f"/runs/{run_id}?step=3").text
    cfg = c.get(f"/runs/{run_id}/download/labeling-config")
    assert cfg.status_code == 200 and "<Labels" in cfg.text


# --- formats
CONLL = "-DOCSTART- -X- -X- O\n\nEU NNP B-NP B-ORG\nrejects VBZ B-VP O\nGerman JJ B-NP B-MISC\n\n"


def _definition(key, title, base="conll", **opts):
    data = {"key": key, "title": title, "description": "", "base": base}
    data.update({f"opt::{base}::{k}": v for k, v in opts.items()})
    return data


def test_user_formats_are_private_and_system_formats_shared(app):
    alice, bob, admin = login(app, "alice"), login(app, "bob"), login(app, "admin")
    r = alice.post("/formats", data={**_definition("chunks", "CoNLL chunks", tag_col="2"), "csrf": alice.csrf},
                   follow_redirects=False)
    assert r.status_code == 303
    assert "CoNLL chunks" in alice.get("/formats").text and "my:chunks" in alice.get("/").text
    assert "CoNLL chunks" not in bob.get("/formats").text and "my:chunks" not in bob.get("/").text
    # bob cannot use alice's format, even by naming it
    r = bob.post("/datasets", data={"csrf": bob.csrf, "format": "my:chunks"}, files={"data": ("a.conll", CONLL)})
    assert r.status_code == 400
    # only administrators manage system formats
    assert bob.get("/admin/formats").status_code == 404
    r = bob.post("/admin/formats", data={**_definition("x1", "X"), "csrf": bob.csrf})
    assert r.status_code == 404
    r = admin.post("/admin/formats", data={**_definition("conll03", "CoNLL-2003 NER", tag_col="3"),
                                           "csrf": admin.csrf}, follow_redirects=False)
    assert r.status_code == 303
    assert "sys:conll03" in bob.get("/").text and "CoNLL-2003 NER" in bob.get("/formats").text
    # options equal to the defaults are not stored; unknown options are refused
    row = app.state.store.format_def(0, "conll03")
    assert row["options"] == {"tag_col": "3"}
    r = admin.post("/admin/formats", data={**_definition("bad", "Bad"), "opt::conll::nope": "1", "csrf": admin.csrf})
    assert r.status_code == 400 and "no option" in r.text
    # hiding a built-in format removes it from every picker
    admin.post("/admin/formats/builtin/bioc/disable", data={"csrf": admin.csrf})
    assert 'value="bioc"' not in bob.get("/").text
    admin.post("/admin/formats/builtin/bioc/enable", data={"csrf": admin.csrf})
    assert 'value="bioc"' in bob.get("/").text
    # deleting the account deletes its formats
    uid = app.state.store.find_user("alice").id
    admin.post(f"/admin/users/{uid}/delete", data={"csrf": admin.csrf})
    assert app.state.store.formats(uid) == []


def test_run_with_a_user_format_copies_its_options(app):
    c = login(app, "alice")
    c.post("/formats", data={**_definition("conll03", "CoNLL-2003", tag_col="3"), "csrf": c.csrf})
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "my:conll03", "target_format": "doccano"},
               files={"source": ("train.txt", CONLL)}, follow_redirects=False)
    j = wait_job(c, r.headers["location"])
    assert j["status"] == "done", j
    run_id = j["result_url"].split("/")[-1]
    page = c.get(j["result_url"])
    assert "CoNLL-2003" in page.text and "MISC" in page.text
    cfg = json.loads((app.state.store.run_dir(app.state.store.find_user("alice").id, run_id) / "run.json")
                     .read_text())
    assert cfg["source_format"] == "conll" and cfg["source_options"] == {"tag_col": "3"}
    # deleting the definition later does not break the run
    c.post("/formats/conll03/delete", data={"csrf": c.csrf})
    assert c.get(j["result_url"]).status_code == 200


def test_format_test_with_a_sample(app):
    c = login(app, "alice")
    r = c.post("/formats/test", data={**_definition("t", "T", tag_col="3"), "csrf": c.csrf},
               files={"sample": ("s.conll", CONLL)})
    assert r.status_code == 200 and "Sample read" in r.text and "ORG · 1" in r.text
    assert app.state.store.formats(app.state.store.find_user("alice").id) == []  # testing saves nothing


def test_edit_and_retarget_run(app, fix):
    c = login(app, "alice")
    url = new_run(c, fix)
    rid = url.split("/")[-1]
    c.post(f"{url}/edit", data={"csrf": c.csrf, "name": "Renamed", "note": "ticket 42"})
    page = c.get(url).text
    assert "Renamed" in page and "ticket 42" in page and 'id="edit-run"' in page
    r = c.post(f"{url}/retarget", data={"csrf": c.csrf, "target_format": "doccano"}, follow_redirects=False)
    j = wait_job(c, r.headers["location"])
    assert j["status"] == "done", j
    assert app.state.store.run(app.state.store.find_user("alice").id, rid)["target_format"] == "doccano"
    assert "doccano JSONL" in c.get(url).text
    # bob cannot edit alice's run
    bob = login(app, "bob")
    assert bob.post(f"{url}/edit", data={"csrf": bob.csrf, "name": "x"}).status_code == 404


def test_cancel_and_retry(app, monkeypatch):
    from corpus_transfer.web import tasks

    c = login(app, "alice")
    st, uid = app.state.store, app.state.store.find_user("alice").id
    st.add_run(uid, "r1", "demo", "brat", "labelstudio", None)
    calls = []

    def slow(store, job, params, progress):
        calls.append(params)
        for _ in range(200):
            progress("step", 0.1)  # a cancellation is noticed at the next stage
            time.sleep(0.02)
        return "/runs/r1"

    monkeypatch.setitem(tasks.TASKS, "inspect", slow)
    jid = app.state.jobs.submit(uid, "r1", "inspect", {"x": 1})
    time.sleep(0.2)
    assert login(app, "bob").post(f"/jobs/{jid}/cancel", data={"csrf": "x"}).status_code in (403, 404)
    c.post(f"/jobs/{jid}/cancel", data={"csrf": c.csrf})
    j = wait_job(c, f"/jobs/{jid}")
    assert j["status"] == "failed" and "cancelled" in j["error"]
    monkeypatch.setitem(tasks.TASKS, "inspect", lambda store, job, params, progress: "/runs/r1")
    r = c.post(f"/jobs/{jid}/retry", data={"csrf": c.csrf}, follow_redirects=False)
    j2 = wait_job(c, r.headers["location"])
    assert j2["status"] == "done" and calls == [{"x": 1}]


def test_system_page_for_admins_only(app):
    assert login(app, "alice").get("/admin/system").status_code == 404
    page = login(app, "admin").get("/admin/system")
    assert page.status_code == 200 and "Single-process mode" in page.text and "Workers" in page.text


def test_finish_job_sets_result_in_same_update(tmp_path):
    from corpus_transfer.web.store import Store
    st = Store(tmp_path)
    uid = st.create_user("user1", "password-123").id
    jid = "job1"
    st.add_job(jid, uid, None, "inspect", {})
    assert st.finish_job(jid, "done", stage="finished", progress=1.0, result_url="/runs/x")
    j = st.job_any(jid)
    assert (j["status"], j["result_url"], j["stage"]) == ("done", "/runs/x", "finished")
    assert not st.finish_job(jid, "failed", error="late")
    assert st.job_any(jid)["status"] == "done"


def test_format_default_schema_is_used_by_runs(app, fix):
    c = login(app, "alice")
    xml = (fix / "doc017" / "labelstudio.xml").read_text()
    # an invalid schema is refused when saving
    bad = c.post("/formats", data={"csrf": c.csrf, **_definition("ls-bad", "LS bad", base="labelstudio"),
                                   "schema_text": "<View><Text name='t' value='$text'/></View>"})
    assert bad.status_code == 400 and "not valid for labelstudio" in bad.text
    # a valid one is saved (pasted text) and shown
    r = c.post("/formats", data={"csrf": c.csrf, **_definition("ls-proj", "My LS project", base="labelstudio"),
                                 "schema_text": xml}, follow_redirects=False)
    assert r.status_code == 303
    assert "schema: labeling_config.xml" in c.get("/formats").text
    assert "schema saved with this format" in c.get("/").text
    # a run with that target and no uploaded schema uses the saved config
    r = c.post("/runs", data={"csrf": c.csrf, "source_format": "brat", "target_format": "my:ls-proj"},
               files={"source": ("corpus.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    assert wait_job(c, r.headers["location"])["status"] == "done"
    from corpus_transfer.runstore.run import Run
    run = Run(app.state.store.run_dir(2, app.state.store.runs(2)[0]["id"]))
    assert run.config.target_schema and run.config.target_schema.endswith("labeling_config.xml")
    assert not run.target_schema().controls.get("open_vocabulary")
    # uploading a file instead of pasting works too, and editing keeps the key
    r = c.post("/formats", data={"csrf": c.csrf, **_definition("ls-proj", "My LS project v2", base="labelstudio"),
                                 "old_key": "ls-proj"},
               files={"schema_file": ("config.xml", xml.encode())}, follow_redirects=False)
    assert r.status_code == 303
    assert app.state.store.format_def(2, "ls-proj")["schema_text"].startswith("<View")

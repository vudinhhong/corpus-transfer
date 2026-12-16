"""Hugging Face import: the Hub is faked, nothing goes to the network."""

import json
import urllib.parse

import pytest

pytest.importorskip("fastapi")

from corpus_transfer.web import hf  # noqa: E402

from .test_web import PW, app, login, wait_job  # noqa: E402,F401

NAMES = ["O", "B-PER", "I-PER", "B-LOC", "I-LOC"]
FEATURES = {"tokens": {"_type": "Sequence", "feature": {"_type": "Value", "dtype": "string"}},
            "ner_tags": {"_type": "Sequence", "feature": {"_type": "ClassLabel", "names": NAMES}},
            "langs": {"_type": "Sequence", "feature": {"_type": "Value", "dtype": "string"}}}
ROWS = [{"tokens": ["Ana", "lives", "in", "Hue"], "ner_tags": [1, 0, 0, 3]},
        {"tokens": ["Le", "Van", "Tam"], "ner_tags": [1, 2, 2]}] * 130  # 260 rows: three pages


class FakeHub:
    def __init__(self):
        self.calls, self.tokens = [], []

    def __call__(self, url, token, timeout=30, tries=5):
        self.calls.append(url)
        self.tokens.append(token)
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/api/datasets":
            return [{"id": "acme/vi-ner", "downloads": 12, "likes": 3,
                     "tags": ["task_categories:token-classification", "language:vi"]}]
        if u.path == "/splits":
            return {"splits": [{"dataset": q["dataset"], "config": "vi", "split": s} for s in ("train", "test")]}
        if u.path == "/info":
            return {"dataset_info": {"features": FEATURES, "splits": {"train": {"num_examples": len(ROWS)},
                                                                      "test": {"num_examples": 2}}}}
        if u.path == "/rows":
            rows = ROWS if q["split"] == "train" else ROWS[:2]
            off, n = int(q["offset"]), int(q["length"])
            return {"num_rows_total": len(rows),
                    "rows": [{"row_idx": i, "row": r, "truncated_cells": []}
                             for i, r in enumerate(rows[off:off + n], start=off)]}
        raise AssertionError(url)


@pytest.fixture
def hub(monkeypatch):
    fake = FakeHub()
    monkeypatch.setattr(hf, "_get", fake)
    return fake


def test_describe_finds_token_and_tag_fields(hub):
    d = hf.describe("acme/vi-ner", None)
    assert d["usable"] and d["config"] == "vi"
    assert d["token_fields"] == ["tokens"]  # langs is missing from the rows, so it cannot pair with the tags
    assert d["tag_fields"][0] == {"name": "ner_tags", "names": NAMES}
    assert [s["rows"] for s in d["splits"]] == [len(ROWS), 2]


def test_lists_that_do_not_line_up_are_not_offered_as_tokens_and_tags(monkeypatch):
    # a gazetteer: keyword and facet lists of strings, never one tag per token
    strings = {"_type": "List", "feature": {"_type": "Value", "dtype": "string"}}
    feats = {"phrase": {"_type": "Value", "dtype": "string"}, "tags": strings, "all_facets_flat": strings}
    rows = [{"phrase": "Forum Dr Amoa-Abban", "tags": ["Forum", "Ghanaian academic"],
             "all_facets_flat": ["domain:Academia", "level:Event", "paradigm:Discussion"]}]

    def fake(url, token, timeout=30, tries=5):
        path = urllib.parse.urlparse(url).path
        if path == "/splits":
            return {"splits": [{"dataset": "g/names", "config": "default", "split": "train"}]}
        if path == "/info":
            return {"dataset_info": {"features": feats, "splits": {"train": {"num_examples": 1}}}}
        return {"num_rows_total": 1, "rows": [{"row_idx": 0, "row": rows[0], "truncated_cells": []}]}
    monkeypatch.setattr(hf, "_get", fake)
    d = hf.describe("g/names", None)
    assert not d["usable"] and d["mismatch"] == "all_facets_flat and tags"
    assert d["token_fields"] == [] and d["tag_fields"] == []


def test_ids_are_checked_before_any_request(hub):
    for bad in ("../etc", "a/b/c", "https://evil", ""):
        with pytest.raises(hf.HubError):
            hf.describe(bad, None)
    assert hub.calls == []


def test_import_streams_pages_and_honours_the_limit(hub, tmp_path):
    seen = []
    out = tmp_path / "train.jsonl"
    n = hf.import_split("acme/vi-ner", "vi", "train", "tokens", "ner_tags", NAMES, out, None, 150,
                        lambda text, frac: seen.append(frac))
    assert n == 150
    lines = [json.loads(x) for x in out.read_text("utf-8").splitlines()]
    assert lines[0] == {"id": "train-0", "tokens": ["Ana", "lives", "in", "Hue"],
                        "ner_tags": ["B-PER", "O", "O", "B-LOC"]}
    assert len([c for c in hub.calls if "/rows" in c]) == 2  # stopped after the page that reached the limit
    assert seen[-1] == 1.0


def test_web_import_runs_in_the_background_with_the_owners_token(app, hub):  # noqa: F811
    c = login(app, "alice")
    assert c.post("/settings/hf", data={"csrf": c.csrf, "token": "nope"}).status_code == 400
    tok = "hf_" + "a" * 30
    r = c.post("/settings/hf", data={"csrf": c.csrf, "token": tok}, follow_redirects=False)
    assert r.status_code == 303
    store = app.state.store
    raw = store.db_path.read_bytes()
    assert tok.encode() not in raw  # stored encrypted

    assert c.get("/datasets/hub/search?q=vi").json()["results"][0]["id"] == "acme/vi-ner"
    assert hub.tokens[-1] == tok
    assert c.get("/datasets/hub/describe?id=acme/vi-ner").json()["usable"]
    r = c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "config": "vi", "split": ["train", "test"],
                                      "tokens_field": "tokens", "tags_field": "ner_tags", "limit": "1000"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/datasets"
    jid = store.jobs(1 + 1)[0]["id"]  # alice is user 2
    j = wait_job(c, f"/jobs/{jid}")
    assert j["status"] == "done", j
    ds = store.datasets(2)
    assert len(ds) == 1 and ds[0]["format"] == "hf-tokens" and ds[0]["name"] == "acme/vi-ner"
    page = c.get("/datasets").text
    assert "Hugging Face" in page and "train 260" in page

    # a run started from it reads the tags back as spans
    r = c.post("/runs", data={"csrf": c.csrf, "dataset_id": ds[0]["id"], "target_format": "labelstudio"},
               follow_redirects=False)
    j = wait_job(c, r.headers["location"])
    assert j["status"] == "done", j
    run_dir = next((store.user_dir(2) / "runs").iterdir())
    stats = json.loads((run_dir / "report.json").read_text("utf-8"))["stats"]
    assert stats["source_documents"] == 262 and stats["source_spans"] == 130 * 3 + 3

    # other users never see the token nor the dataset; removing it works
    b = login(app, "bob")
    assert "acme/vi-ner" not in b.get("/datasets").text
    b.get("/datasets/hub/search?q=vi")
    assert hub.tokens[-1] is None
    c.post("/settings/hf/clear", data={"csrf": c.csrf})
    assert store.hf_token(2) is None


def test_failed_import_leaves_nothing_behind(app, hub, monkeypatch):  # noqa: F811
    c = login(app, "alice")

    def broken(*a, **k):
        raise hf.HubError("Hub answered 500: boom")

    real = hf.import_split
    monkeypatch.setattr(hf, "import_split", broken)
    c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "config": "vi", "split": "train",
                                  "tokens_field": "tokens", "tags_field": "ner_tags", "limit": "10"})
    jid = app.state.store.jobs(2)[0]["id"]
    j = wait_job(c, f"/jobs/{jid}")
    assert j["status"] == "failed" and "boom" in j["error"]
    assert app.state.store.datasets(2) == []
    assert not list((app.state.store.user_dir(2) / "datasets").glob("*/data"))
    assert "boom" in c.get("/datasets").text  # the failed import is shown with a retry button
    monkeypatch.setattr(hf, "import_split", real)


# --- the Parquet copy and repository files (huggingface_hub and pyarrow are faked at the file level)
def _parquet(path, rows):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    t = pa.table({"tokens": [r["tokens"] for r in rows], "ner_tags": [r["ner_tags"] for r in rows]})
    t = t.replace_schema_metadata({"huggingface": json.dumps({"info": {"features": FEATURES}})})
    pq.write_table(t, path, row_group_size=50)


@pytest.fixture
def repo(monkeypatch, tmp_path, hub):
    """A script-only dataset: the viewer refuses it, the Hub has a Parquet copy and a data ZIP."""
    import io
    import zipfile

    pytest.importorskip("huggingface_hub")
    root = tmp_path / "repo"
    (root / "pq" / "default" / "train").mkdir(parents=True)
    _parquet(root / "pq" / "default" / "train" / "0000.parquet", ROWS)
    (root / "main").mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("corpus/a.txt", "Ana lives in Hue")
        z.writestr("corpus/a.ann", "T1\tPER 0 3\tAna\n")
        z.writestr("__MACOSX/corpus/._a.ann", "macOS metadata")
        z.writestr("corpus/._b.ann", "macOS metadata")
    (root / "main" / "data.zip").write_bytes(buf.getvalue())
    (root / "main" / "vi-ner.py").write_text("# loading script")
    state = {"parquet": True}

    def no_viewer(url, token, timeout=30, tries=5):
        if "/splits" in url:
            raise hf.HubError("Dataset scripts are no longer supported")
        return hub(url, token)

    def tree(ds, token, revision):
        base = root / ("pq" if revision else "main")
        if revision and not state["parquet"]:
            raise hf.HubError("not found")
        return [(f.relative_to(base).as_posix(), f.stat().st_size) for f in sorted(base.rglob("*")) if f.is_file()]

    def open_(ds, path, token, revision=None):
        return (root / ("pq" if revision else "main") / path).open("rb")

    monkeypatch.setattr(hf, "_get", no_viewer)
    monkeypatch.setattr(hf, "_tree", tree)
    monkeypatch.setattr(hf, "_open", open_)
    return state


def test_script_dataset_falls_back_to_the_parquet_copy(repo, tmp_path):
    d = hf.describe("acme/vi-ner", None)
    assert d["source"] == "parquet" and d["usable"] and d["splits"] == [{"name": "train", "rows": len(ROWS)}]
    assert d["tag_fields"][0]["names"] == NAMES
    out = tmp_path / "t.jsonl"
    n = hf.import_parquet_split("acme/vi-ner", ["default/train/0000.parquet"], "train", "tokens", "ner_tags",
                                NAMES, out, None, 120, lambda *a: None)
    lines = out.read_text("utf-8").splitlines()
    assert n == 120 == len(lines) and json.loads(lines[1])["ner_tags"] == ["B-PER", "I-PER", "I-PER"]


def test_without_parquet_copy_the_data_files_are_offered(repo):
    repo["parquet"] = False
    d = hf.describe("acme/vi-ner", None)
    assert d["source"] == "files" and [f["path"] for f in d["files"]] == ["data.zip"]  # the script is not offered


def test_web_import_of_parquet_copy_and_of_files(app, repo):  # noqa: F811
    c = login(app, "alice")
    store = app.state.store
    c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "config": "default", "split": "train",
                                  "tokens_field": "tokens", "tags_field": "ner_tags", "limit": "100000"})
    j = wait_job(c, f"/jobs/{store.jobs(2)[0]['id']}")
    assert j["status"] == "done", j
    assert store.datasets(2)[0]["format"] == "hf-tokens"
    assert "from the Parquet copy" in c.get("/datasets").text

    repo["parquet"] = False
    r = c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "file": "vi-ner.py", "format": "brat"})
    assert r.status_code == 400  # only listed data files can be chosen
    c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "file": "data.zip", "format": "brat",
                                  "name": "vi files"})
    j = wait_job(c, f"/jobs/{store.jobs(2)[0]['id']}")
    assert j["status"] == "done", j
    ds = next(d for d in store.datasets(2) if d["name"] == "vi files")
    assert ds["format"] == "brat"
    data = store.dataset_dir(2, ds["id"]) / "data"
    assert (data / "data" / "corpus" / "a.ann").exists() and not (data / "data.zip").exists()
    r = c.post("/runs", data={"csrf": c.csrf, "dataset_id": ds["id"], "target_format": "labelstudio"},
               follow_redirects=False)
    assert wait_job(c, r.headers["location"])["status"] == "done"


def test_rows_without_tags_can_switch_to_files(app, repo, monkeypatch):  # noqa: F811
    feats = {"question": {"_type": "Value", "dtype": "string"}, "answer": {"_type": "Value", "dtype": "string"}}
    monkeypatch.setattr(hf, "_describe_viewer", lambda ds, token, config: {
        "id": ds, "source": "viewer", "fields": list(feats), "configs": ["main"], "config": "main",
        "splits": [{"name": "train", "rows": 2}], "token_fields": [], "tag_fields": [], "usable": False})
    c = login(app, "alice")
    d = c.get("/datasets/hub/describe?id=acme/vi-ner").json()
    assert not d["usable"] and d["fields"] == ["question", "answer"]
    f = c.get("/datasets/hub/describe?id=acme/vi-ner&via=files").json()
    assert f["source"] == "files" and f["can_rows"]
    c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "via": "files", "file": "data.zip",
                                  "format": "brat"})
    j = wait_job(c, f"/jobs/{app.state.store.jobs(2)[0]['id']}")
    assert j["status"] == "done", j


def test_files_import_can_use_one_folder_and_skips_macos_junk(app, repo):  # noqa: F811
    repo["parquet"] = False
    c = login(app, "alice")
    store = app.state.store
    c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "file": "data.zip", "format": "brat",
                                  "subpath": "nope"})
    j = wait_job(c, f"/jobs/{store.jobs(2)[0]['id']}")
    assert j["status"] == "failed" and "data/corpus" in j["error"] and store.datasets(2) == []
    c.post("/datasets/hub", data={"csrf": c.csrf, "hub_id": "acme/vi-ner", "file": "data.zip", "format": "brat",
                                  "subpath": "data/corpus/"})
    j = wait_job(c, f"/jobs/{store.jobs(2)[0]['id']}")
    assert j["status"] == "done", j
    d = store.dataset_dir(2, store.datasets(2)[0]["id"])
    assert json.loads((d / "meta.json").read_text())["source"] == "data/data/corpus"
    assert not (d / "data" / "data" / "__MACOSX").exists() and not (d / "data" / "data" / "corpus" / "._b.ann").exists()

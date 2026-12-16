"""The dataset page: analysis in the background, documents, files, ZIP download, editing."""

import io
import json
import zipfile

import pytest

pytest.importorskip("fastapi")

from corpus_transfer.web import datasets as D  # noqa: E402

from .test_web import _zip, app, login, wait_job  # noqa: E402,F401


def upload(c, fix, fmt="brat"):
    r = c.post("/datasets", data={"csrf": c.csrf, "name": "doc017", "format": fmt},
               files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/datasets/")
    return r.headers["location"]


def analysed(c, a, url):
    jid = a.state.store.jobs(2)[0]["id"]
    j = wait_job(c, f"/jobs/{jid}")
    assert j["result_url"] == url
    return j


def test_upload_is_analysed_and_browsable(app, fix):  # noqa: F811
    c = login(app, "alice")
    url = upload(c, fix)
    assert analysed(c, app, url)["status"] == "done"

    page = c.get(url).text
    assert "Span labels (3)" in page and "Relation labels (1)" in page and "WORKS_FOR" in page
    assert "doc017" in c.get("/datasets").text and "1 docs" in c.get("/datasets").text

    docs = c.get(url + "?tab=documents").text
    assert "doc_017" in docs
    view = c.get(url + "?tab=documents&doc=0").text
    assert view.count('<mark class="ann') == 3 and "Relations (1)" in view
    assert c.get(url + "?tab=documents&doc=99").status_code == 404
    assert "No document matches" in c.get(url + "?tab=documents&label=NOPE").text

    files = c.get(url + "?tab=files").text
    ann = next(f["path"] for f in D.files(app.state.store.dataset_dir(2, url.rsplit("/", 1)[1]))
               if f["path"].endswith(".ann"))
    assert ann in files and "preview/" not in files
    assert "WORKS_FOR" in c.get(url + f"?tab=files&file={ann}").text
    assert c.get(url + "/files/" + ann).status_code == 200
    for bad in ("meta.json", "preview/summary.json", "../../corpus-transfer.sqlite3"):
        assert c.get(url + "/files/" + bad).status_code == 404
    assert c.get(url + "?tab=files&file=../../../etc/passwd").status_code == 404

    z = zipfile.ZipFile(io.BytesIO(c.get(url + "/download").content))
    names = z.namelist()
    assert any(n.endswith(".ann") for n in names) and all(n.startswith("doc017/") for n in names)
    assert not any("preview" in n or n.endswith("meta.json") for n in names)
    assert f'name="dataset_id" value="{url.rsplit("/", 1)[1]}"' in c.get("/?dataset=" + url.rsplit("/", 1)[1]).text

    # others never see it
    b = login(app, "bob")
    assert b.get(url).status_code == 404 and b.get(url + "/download").status_code == 404


def test_edit_and_wrong_format_is_explained(app, fix):  # noqa: F811
    c = login(app, "alice")
    url = upload(c, fix)
    analysed(c, app, url)
    ds_id = url.rsplit("/", 1)[1]
    r = c.post(url + "/edit", data={"csrf": c.csrf, "name": "renamed", "note": "from the tests", "format": "brat"},
               follow_redirects=False)
    assert r.status_code == 303 and len(app.state.store.jobs(2)) == 1  # same format: no new analysis
    page = c.get(url).text
    assert "renamed" in page and "from the tests" in page

    c.post(url + "/edit", data={"csrf": c.csrf, "name": "renamed", "format": "labelstudio"})
    j = wait_job(c, f"/jobs/{app.state.store.jobs(2)[0]['id']}")
    assert j["status"] == "failed"
    page = c.get(url).text
    assert "could not be read as" in page and "Change the format" in page
    assert app.state.store.dataset(2, ds_id)["format"] == "labelstudio"

    c.post(url + "/edit", data={"csrf": c.csrf, "name": "renamed", "format": "brat"})
    assert wait_job(c, f"/jobs/{app.state.store.jobs(2)[0]['id']}")["status"] == "done"
    assert "could not be read" not in c.get(url).text


def test_highlight_handles_nested_and_overlapping_spans():
    text = "New York City Hall"
    spans = [{"id": "T1", "label": "LOC", "segments": [[0, 13]]},
             {"id": "T2", "label": "CITY", "segments": [[0, 8]]},
             {"id": "T3", "label": "ORG", "segments": [[9, 18]]}]
    pieces = D.highlight(text, spans, {"LOC": 0, "CITY": 1, "ORG": 2})
    assert "".join(p["text"] for p in pieces) == text
    first = pieces[0]
    assert first["labels"] == ["CITY", "LOC"] and [s["label"] for s in first["starts"]] == ["LOC", "CITY"]
    assert next(p for p in pieces if p["text"] == "City")["labels"] == ["ORG", "LOC"]
    assert pieces[-1]["labels"] == ["ORG"]


def test_summary_files_are_json(app, fix):  # noqa: F811
    c = login(app, "alice")
    url = upload(c, fix)
    analysed(c, app, url)
    d = app.state.store.dataset_dir(2, url.rsplit("/", 1)[1])
    s = json.loads((d / "preview" / "summary.json").read_text())
    assert s["documents"] == 1 and s["spans"] == 3 and s["relations"] == 1
    assert {x["label"] for x in s["span_labels"]} == {"PER", "ORG", "LOC"}

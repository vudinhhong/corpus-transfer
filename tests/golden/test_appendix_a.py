"""The doc_017 example (README quick start) end to end through the CLI, including the injected faults."""

import json
import unicodedata

import pytest
from typer.testing import CliRunner

from corpus_transfer.cli import app
from corpus_transfer.core.report import Report

from ..conftest import ls_export_variant

runner = CliRunner()


@pytest.fixture
def run_dir(fix, tmp_path):
    d = tmp_path / "run"
    r = runner.invoke(app, ["inspect", "--source", str(fix / "doc017" / "brat"), "--target-schema",
                            str(fix / "doc017" / "labelstudio.xml"), "--out", str(d)])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["convert", "--run", str(d), "--mapping", str(fix / "doc017" / "mapping.approved.json")])
    assert r.exit_code == 0, r.output
    return d


def _verify(run_dir, tasks):
    p = run_dir.parent / "export.json"
    p.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")
    r = runner.invoke(app, ["verify", "--run", str(run_dir), "--observed", str(p)])
    return r, Report.load(run_dir / "report.json")


def _codes(rep):
    return sorted(i.code.value for i in rep.issues)


def test_import_package_matches_spec(run_dir):
    tasks = json.loads((run_dir / "target" / "target_import.json").read_text(encoding="utf-8"))
    res = tasks[0]["annotations"][0]["result"]
    spans = {x["id"]: x["value"]["text"] for x in res if x["type"] == "labels"}
    rel = next(x for x in res if x["type"] == "relation")
    assert (spans[rel["from_id"]], spans[rel["to_id"]], rel["labels"]) == ("FPT", "Lan", ["EMPLOYS"])
    assert tasks[0]["data"]["source_document_id"] == "doc_017"
    rep = Report.load(run_dir / "report.json")
    assert rep.verification_level == "readback" and not rep.post_import_verified


def test_reassigned_ids_and_order(run_dir):
    r, rep = _verify(run_dir, ls_export_variant(run_dir / "target" / "target_import.json"))
    assert r.exit_code == 0, r.output
    assert rep.post_import_verified and _codes(rep) == []
    assert rep.summary["annotations_by_status"] == {"approved_change": 4}
    assert any(c.kind == "relation_swapped" for c in rep.changes)


def _relation(t):
    return next(x for x in t["annotations"][0]["result"] if x["type"] == "relation")


def _region(t, text):
    return next(x for x in t["annotations"][0]["result"] if x["type"] == "labels" and x["value"]["text"] == text)


def test_endpoint_mismatch(run_dir):
    def mut(t):
        _relation(t)["from_id"] = _region(t, "Hà Nội")["id"]

    r, rep = _verify(run_dir, ls_export_variant(run_dir / "target" / "target_import.json", mut))
    assert r.exit_code == 1
    assert _codes(rep) == ["RELATION_ENDPOINT_MISMATCH"]
    i = rep.issues[0]
    assert i.document_id == "doc_017" and i.path == "doc_017/relations/R1"
    assert i.expected["source"]["text"] == "FPT" and i.observed["source"]["text"] == "Hà Nội"


def test_direction_changed(run_dir):
    def mut(t):
        rel = _relation(t)
        rel["from_id"], rel["to_id"] = rel["to_id"], rel["from_id"]

    r, rep = _verify(run_dir, ls_export_variant(run_dir / "target" / "target_import.json", mut))
    assert r.exit_code == 1 and _codes(rep) == ["RELATION_DIRECTION_CHANGED"]


def test_text_changed(run_dir):
    def mut(t):
        t["data"]["text"] = " " + t["data"]["text"]

    r, rep = _verify(run_dir, ls_export_variant(run_dir / "target" / "target_import.json", mut))
    assert "TEXT_CHANGED" in _codes(rep)
    assert rep.summary["annotations_by_status"] == {"not_compared": 4}


def test_nfd_text_is_a_text_change(run_dir):
    def mut(t):
        t["data"]["text"] = unicodedata.normalize("NFD", t["data"]["text"])

    _, rep = _verify(run_dir, ls_export_variant(run_dir / "target" / "target_import.json", mut))
    tc = next(i for i in rep.issues if i.code.value == "TEXT_CHANGED")
    assert "normalisation" in tc.observed["hint"]


def test_missing_document_id_and_duplicate_texts(run_dir):
    def mut(t):
        del t["data"]["source_document_id"]

    tasks = ls_export_variant(run_dir / "target" / "target_import.json", mut)
    r, rep = _verify(run_dir, tasks)  # unique text: matched by hash
    assert r.exit_code == 0 and rep.documents[0].matched_by == "text hash"
    tasks2 = tasks + [dict(tasks[0], id=99)]
    r, rep = _verify(run_dir, tasks2)
    assert r.exit_code == 1 and "DOCUMENT_MATCH_AMBIGUOUS" in _codes(rep)
    assert not rep.summary["annotations_by_status"].get("preserved")


def test_multiple_annotations_in_export(run_dir):
    def mut(t):
        t["annotations"].append(dict(t["annotations"][0], id=77))

    r, rep = _verify(run_dir, ls_export_variant(run_dir / "target" / "target_import.json", mut))
    assert r.exit_code == 1 and "MULTIPLE_ANNOTATIONS" in _codes(rep)


def test_rerun_is_deterministic(fix, tmp_path):
    hashes = []
    for k in range(2):
        d = tmp_path / f"r{k}"
        runner.invoke(app, ["inspect", "--source", str(fix / "doc017" / "brat"), "--target-schema",
                            str(fix / "doc017" / "labelstudio.xml"), "--out", str(d)])
        runner.invoke(app, ["convert", "--run", str(d), "--mapping", str(fix / "doc017" / "mapping.approved.json")])
        m = json.loads((d / "run-manifest.json").read_text())
        hashes.append((m["normalized"], m["outputs"]["target/target_import.json"], m["mapping_sha256"]))
    assert hashes[0] == hashes[1]


def test_blocking_prevents_official_package(fix, tmp_path):
    d = tmp_path / "run"
    runner.invoke(app, ["inspect", "--source", str(fix / "doc017" / "brat"), "--target-schema",
                        str(fix / "doc017" / "labelstudio.xml"), "--out", str(d)])
    r = runner.invoke(app, ["convert", "--run", str(d), "--mapping", str(d / "mapping.draft.json")])
    assert r.exit_code == 1
    assert not (d / "target").exists() and (d / "target_draft").exists()


def test_diff_command(fix, tmp_path):
    from corpus_transfer.adapters.brat import BratAdapter

    a = BratAdapter()
    c = a.read(fix / "doc017" / "brat").corpus
    c.documents[0].relations[0].source, c.documents[0].relations[0].target = "T2", "T1"
    a.write(c.documents, None, tmp_path / "b")
    r = runner.invoke(app, ["diff", "--a", str(fix / "doc017" / "brat"), "--b", str(tmp_path / "b"),
                            "--out", str(tmp_path / "d"), "--json"])
    assert r.exit_code == 1
    assert json.loads(r.output)["issues_by_code"] == {"RELATION_DIRECTION_CHANGED": 1}
    assert (tmp_path / "d" / "report.html").exists()

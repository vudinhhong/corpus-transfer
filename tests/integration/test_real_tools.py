"""Round trips through real annotation tools (docker compose --profile integration).

Run with:  pytest -m integration
Environment: LS_URL, LS_TOKEN, INCEPTION_URL, INCEPTION_USER, INCEPTION_PASSWORD.
Results (tool versions) are written to tests/integration/results.json and feed the
capability matrix in the documentation.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from corpus_transfer.cli import app

pytestmark = pytest.mark.integration
runner = CliRunner()
FIX = Path(__file__).parents[1] / "fixtures"
RESULTS = Path(__file__).parent / "results.json"

LS = {"url": os.environ.get("LS_URL"), "token": os.environ.get("LS_TOKEN")}
INC = {"url": os.environ.get("INCEPTION_URL"), "user": os.environ.get("INCEPTION_USER"),
       "password": os.environ.get("INCEPTION_PASSWORD")}
need_ls = pytest.mark.skipif(not LS["url"] or not LS["token"], reason="LS_URL/LS_TOKEN not set")
need_inc = pytest.mark.skipif(not INC["url"] or not INC["user"], reason="INCEPTION_* not set")

CASES = {
    "doc017": ("labelstudio.xml", "mapping.approved.json", ["PERSON", "ORGANIZATION", "LOCATION"], ["EMPLOYS"]),
    "unicode": ("labelstudio.xml", "mapping.identity.json", ["PER", "ORG", "LOC"], ["WORKS_FOR", "LIVES_IN"]),
    # nested + overlapping spans, span attributes (per-region choices in Label Studio)
    "nested": ("labelstudio.xml", "mapping.identity.json", ["ORG", "PER", "LOC", "MISC"], ["LOCATED_IN"]),
}
#: INCEpTION's NamedEntity layer has no "Certainty" feature: the attribute is dropped by an approved rule
INC_MAPPING = {"nested": "mapping.inception.json"}


def _record(workflow: str, case: str, out: dict) -> None:
    data = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    data.setdefault(workflow, {})[case] = {"tool_version": out.get("tool_version"),
                                           "annotations": out["annotations_by_status"],
                                           "issues": out["issues_by_code"]}
    RESULTS.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def _inspect_convert(tmp: Path, src: Path, sfmt: str, tfmt: str, tschema: Path, mapping: Path,
                     s_schema: Path | None = None) -> Path:
    run = tmp / "run"
    args = ["inspect", "--source", str(src), "--source-format", sfmt, "--target-format", tfmt,
            "--target-schema", str(tschema), "--out", str(run)]
    if s_schema:
        args += ["--source-schema", str(s_schema)]
    r = runner.invoke(app, args)
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["convert", "--run", str(run), "--mapping", str(mapping)])
    assert r.exit_code == 0, r.output
    return run


def _roundtrip(run: Path, tfmt: str) -> dict:
    if tfmt == "labelstudio":
        args = ["--url", LS["url"], "--token", LS["token"]]
    else:
        args = ["--url", INC["url"], "--user", INC["user"], "--password", INC["password"]]
    r = runner.invoke(app, ["roundtrip", "--run", str(run), *args, "--json"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output[r.output.index("{"):])
    rep = json.loads((run / "report.json").read_text())
    out["tool_version"] = rep["stats"].get("target_tool_version")
    assert not out["issues_by_code"], out["issues_by_code"]
    return out


def _profile(tmp: Path, spans, rels) -> Path:
    p = tmp / "profile.json"
    p.write_text(json.dumps({"span_labels": spans, "relation_labels": rels}))
    return p


@need_ls
@pytest.mark.parametrize("case", list(CASES))
def test_brat_to_labelstudio(case, tmp_path):
    xml, mapping, *_ = CASES[case]
    run = _inspect_convert(tmp_path, FIX / case / "brat", "brat", "labelstudio", FIX / case / xml, FIX / case / mapping)
    out = _roundtrip(run, "labelstudio")
    assert set(out["annotations_by_status"]) <= {"preserved", "approved_change"}
    _record("brat->labelstudio", case, out)


@need_inc
@pytest.mark.parametrize("case", list(CASES))
def test_brat_to_inception(case, tmp_path):
    _, mapping, spans, rels = CASES[case]
    mapping = INC_MAPPING.get(case, mapping)
    run = _inspect_convert(tmp_path, FIX / case / "brat", "brat", "inception-xmi", _profile(tmp_path, spans, rels),
                           FIX / case / mapping)
    out = _roundtrip(run, "inception-xmi")
    assert set(out["annotations_by_status"]) <= {"preserved", "approved_change"}
    _record("brat->inception-xmi", case, out)


def _identity(tmp: Path, spans, rels) -> Path:
    p = tmp / "identity.json"
    p.write_text(json.dumps({
        "span_rules": [{"source_label": x, "action": "rename", "target_label": x} for x in spans],
        "relation_rules": [{"source_label": x, "action": "rename", "target_label": x} for x in rels]}))
    return p


@need_ls
@need_inc
@pytest.mark.parametrize("case", list(CASES))
def test_labelstudio_to_inception(case, tmp_path):
    """A Label Studio export becomes the source of an INCEpTION project."""
    xml, mapping, spans, rels = CASES[case]
    first = _inspect_convert(tmp_path / "a", FIX / case / "brat", "brat", "labelstudio", FIX / case / xml,
                             FIX / case / mapping)
    _roundtrip(first, "labelstudio")
    ls_schema = first / "observed_export.json"
    ident = _identity(tmp_path, spans, rels)
    if case in INC_MAPPING:
        m = json.loads(ident.read_text())
        m["attribute_rules"] = [{"source_attribute": "Certainty", "action": "drop"}]
        ident.write_text(json.dumps(m))
    run = _inspect_convert(tmp_path / "b", ls_schema, "labelstudio", "inception-xmi", _profile(tmp_path, spans, rels),
                           ident, s_schema=FIX / case / xml)
    out = _roundtrip(run, "inception-xmi")
    assert set(out["annotations_by_status"]) <= {"preserved", "approved_change"}
    _record("labelstudio->inception-xmi", case, out)


@need_ls
@need_inc
@pytest.mark.parametrize("case", list(CASES))
def test_inception_to_labelstudio(case, tmp_path):
    """Reverse direction: an INCEpTION export becomes the source of a Label Studio project."""
    xml, mapping, spans, rels = CASES[case]
    prof = _profile(tmp_path, spans, rels)
    mapping = INC_MAPPING.get(case, mapping)
    first = _inspect_convert(tmp_path / "a", FIX / case / "brat", "brat", "inception-xmi", prof, FIX / case / mapping)
    _roundtrip(first, "inception-xmi")
    run = _inspect_convert(tmp_path / "b", first / "observed_export", "inception-xmi", "labelstudio",
                           FIX / case / xml, _identity(tmp_path, spans, rels), s_schema=prof)
    out = _roundtrip(run, "labelstudio")
    assert set(out["annotations_by_status"]) <= {"preserved", "approved_change"}
    _record("inception-xmi->labelstudio", case, out)

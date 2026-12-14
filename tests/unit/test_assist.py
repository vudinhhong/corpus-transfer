import json

from corpus_transfer import assist
from corpus_transfer.core.mapping import Mapping, apply_mapping
from corpus_transfer.core.model import IssueCode
from corpus_transfer.core.schema import RelationType, Schema, SpanType


def schemas():
    src = Schema(format="brat", span_types={k: SpanType(name=k) for k in ("PER", "ORG", "LOC")},
                 relation_types={"WORKS_FOR": RelationType(name="WORKS_FOR")})
    tgt = Schema(format="labelstudio", span_types={k: SpanType(name=k) for k in ("PERSON", "ORGANIZATION", "LOCATION")},
                 relation_types={"EMPLOYS": RelationType(name="EMPLOYS")})
    return src, tgt


def test_disabled_without_endpoint(monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    src, tgt = schemas()
    m, issues, trace = assist.suggest_mapping(src, tgt)
    assert not m.provenance.llm.used and issues[0].severity == "info" and trace == {}


def test_invented_labels_and_evidence_rejected(monkeypatch, tmp_path, corpus017):
    g = tmp_path / "g.md"
    g.write_text("PER: a person.\n\nWORKS_FOR: Arg1 works for Arg2. EMPLOYS: Arg1 employs Arg2.", encoding="utf-8")
    reply = {"suggestions": [
        {"kind": "span", "source_label": "PER", "action": "rename", "target_label": "PERSON", "evidence": ["g:1"],
         "reason": "same"},
        {"kind": "span", "source_label": "ORG", "action": "rename", "target_label": "COMPANY", "evidence": ["g:1"],
         "reason": "invented label"},
        {"kind": "span", "source_label": "LOC", "action": "rename", "target_label": "LOCATION", "evidence": ["g:99"],
         "reason": "invented evidence"},
        {"kind": "relation", "source_label": "WORKS_FOR", "action": "rename_and_swap", "target_label": "EMPLOYS",
         "evidence": ["g:2"], "reason": "reversed roles"},
        {"kind": "relation", "source_label": "GHOST", "action": "drop", "evidence": [], "reason": "x"},
    ]}
    monkeypatch.setattr(assist, "call_llm", lambda *a, **k: json.dumps(reply))
    src, tgt = schemas()
    m, issues, trace = assist.suggest_mapping(src, tgt, {"g": g}, base_url="http://x", model="m")
    rules = {r.source_label: r for r in m.span_rules + m.relation_rules}
    assert rules["PER"].action == "rename" and rules["WORKS_FOR"].action == "rename_and_swap"
    assert "LOC" in rules and rules["LOC"].action == "manual_review"  # unsupported evidence
    assert "ORG" not in rules and "GHOST" not in rules
    assert sum(i.code == IssueCode.LLM_SUGGESTION_INVALID for i in issues) == 3
    assert m.provenance.llm.used and m.provenance.llm.model == "m"
    # the suggestion is a draft: LOC still blocks conversion until a person decides
    res = apply_mapping(corpus017, Mapping.model_validate(m.model_dump()))
    assert any(i.path == "doc_017/spans/T3" for i in res.blocking)


def test_llm_failure_falls_back(monkeypatch):
    def boom(*a, **k):
        raise TimeoutError("slow")

    monkeypatch.setattr(assist, "call_llm", boom)
    src, tgt = schemas()
    m, issues, _ = assist.suggest_mapping(src, tgt, base_url="http://x", model="m")
    assert "failed" in issues[0].message and not m.provenance.llm.used


def test_garbage_json(monkeypatch):
    monkeypatch.setattr(assist, "call_llm", lambda *a, **k: "not json")
    src, tgt = schemas()
    m, issues, _ = assist.suggest_mapping(src, tgt, base_url="http://x", model="m")
    assert issues and issues[0].code == IssueCode.LLM_SUGGESTION_INVALID

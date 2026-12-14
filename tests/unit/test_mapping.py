import pytest
from pydantic import ValidationError

from corpus_transfer.core.mapping import Mapping, apply_mapping, draft_mapping, validate_mapping
from corpus_transfer.core.model import Corpus, IssueCode
from corpus_transfer.core.schema import RelationType, Schema, SpanType


def target_schema(**rel_types):
    s = Schema(format="labelstudio", span_types={k: SpanType(name=k) for k in ("PERSON", "ORGANIZATION", "LOCATION")})
    s.relation_types = {"EMPLOYS": RelationType(name="EMPLOYS", **rel_types)}
    return s


def test_spec_example_mapping(fix, corpus017):
    m = Mapping.load(fix / "doc017" / "mapping.approved.json")
    res = apply_mapping(corpus017, m, target=target_schema())
    assert not res.blocking
    d = res.expected.documents[0]
    idx = d.span_index()
    r = d.relations[0]
    assert (r.label, idx[r.source].covered_text(d.text), idx[r.target].covered_text(d.text)) == ("EMPLOYS", "FPT", "Lan")
    kinds = sorted(c.kind for c in res.changes)
    assert kinds == ["relation_swapped", "span_renamed", "span_renamed", "span_renamed"]


def test_type_constraint_after_swap(fix, corpus017):
    m = Mapping.load(fix / "doc017" / "mapping.approved.json")
    ok = apply_mapping(corpus017, m, target=target_schema(source_types=["ORGANIZATION"], target_types=["PERSON"]))
    assert not ok.blocking
    bad = apply_mapping(corpus017, m, target=target_schema(source_types=["PERSON"], target_types=["ORGANIZATION"]))
    assert [i.code for i in bad.blocking] == [IssueCode.MAPPING_TYPE_CONSTRAINT]


def test_precedence_instance_over_rule(corpus017):
    m = Mapping.model_validate({
        "span_rules": [{"source_label": x, "action": "rename", "target_label": y}
                       for x, y in (("PER", "PERSON"), ("ORG", "ORGANIZATION"), ("LOC", "LOCATION"))],
        "relation_rules": [{"source_label": "WORKS_FOR", "action": "manual_review"}],
        "instance_decisions": [{"path": "doc_017/relations/R1", "action": "rename", "target_label": "EMPLOYS",
                                "reason": "checked"}]})
    res = apply_mapping(corpus017, m, target=target_schema())
    assert not res.blocking and res.expected.documents[0].relations[0].label == "EMPLOYS"


def test_pending_and_manual_review_block(corpus017):
    m = Mapping.model_validate({"span_rules": [{"source_label": "PER", "action": "manual_review"}]})
    res = apply_mapping(corpus017, m)
    blocked = {i.path for i in res.blocking}
    assert {"doc_017/spans/T1", "doc_017/spans/T2", "doc_017/relations/R1"} <= blocked


def test_drop_cascade_and_no_cascade(corpus017):
    base = {"span_rules": [{"source_label": "PER", "action": "drop"},
                           {"source_label": "ORG", "action": "rename", "target_label": "ORG"},
                           {"source_label": "LOC", "action": "rename", "target_label": "LOC"}],
            "relation_rules": [{"source_label": "WORKS_FOR", "action": "rename", "target_label": "WORKS_FOR"}]}
    res = apply_mapping(corpus017, Mapping.model_validate(base))
    assert not res.blocking
    assert {c.kind for c in res.changes} >= {"span_dropped", "relation_dropped_dependent"}
    base["span_rules"][0]["cascade_relations"] = False
    res = apply_mapping(corpus017, Mapping.model_validate(base))
    assert [i.code for i in res.blocking] == [IssueCode.MAPPING_DEPENDENT_RELATION]


def test_merge_and_unknown_target_reported(corpus017):
    m = Mapping.model_validate({"span_rules": [
        {"source_label": "PER", "action": "rename", "target_label": "PERSON"},
        {"source_label": "ORG", "action": "rename", "target_label": "PERSON"},
        {"source_label": "LOC", "action": "rename", "target_label": "PLACE"}]})
    issues = validate_mapping(m, None, target_schema(), corpus017)
    codes = {i.code for i in issues}
    assert {IssueCode.MAPPING_MERGE, IssueCode.MAPPING_INVALID, IssueCode.MAPPING_PENDING_REVIEW} <= codes


def test_schema_change_detected(corpus017):
    t = target_schema()
    m = Mapping.model_validate({"target_schema": {"sha256": t.sha256()}})
    t.span_types["NEW"] = SpanType(name="NEW")
    assert any(i.code == IssueCode.SCHEMA_CHANGED for i in validate_mapping(m, None, t))


def test_invalid_mapping_rejected():
    with pytest.raises(ValidationError):
        Mapping.model_validate({"span_rules": [{"source_label": "A", "action": "rename"}]})
    with pytest.raises(ValidationError):
        Mapping.model_validate({"span_rules": [{"source_label": "A", "action": "explode"}]})
    with pytest.raises(ValidationError):
        Mapping.model_validate({"format_version": 7})


def test_exclude_document(corpus017):
    m = Mapping.model_validate({"excluded_documents": {"doc_017": "licence unclear"}})
    res = apply_mapping(corpus017, m)
    assert res.expected.documents == [] and res.changes[0].kind == "document_excluded"


def test_draft_mapping(corpus017):
    src = Schema.infer(corpus017, "brat")
    m, notes = draft_mapping(corpus017, src, target_schema())
    acts = {r.source_label: (r.action, r.note) for r in m.span_rules}
    assert acts["PER"][0] == "manual_review" and "PERSON" in acts["PER"][1]  # abbreviation, needs approval
    exact = Corpus.model_validate(corpus017.model_dump())
    for s in exact.documents[0].spans:
        s.label = {"PER": "PERSON", "ORG": "ORGANIZATION", "LOC": "LOCATION"}[s.label]
    m2, _ = draft_mapping(exact, Schema.infer(exact, "brat"), target_schema())
    assert all(r.action == "rename" for r in m2.span_rules)

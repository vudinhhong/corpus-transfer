from corpus_transfer.core.model import Corpus, Document, Relation, Span
from corpus_transfer.core.verify import verify


def codes(res):
    return sorted(i.code.value for i in res.issues)


def mk(spans, rels=(), text="Lan làm việc tại FPT ở Hà Nội.", doc_id="d"):
    return Corpus(documents=[Document(document_id=doc_id, text=text,
                                      spans=[Span(id=i, label=lab, segments=[seg]) for i, lab, seg in spans],
                                      relations=[Relation(id=f"R{k}", label=lab, source=s, target=t)
                                                 for k, (lab, s, t) in enumerate(rels)])])


BASE = [("a", "PER", (0, 3)), ("b", "ORG", (17, 20)), ("c", "LOC", (23, 29))]


def test_identical_with_other_ids():
    exp = mk(BASE, [("EMP", "b", "a")])
    obs = mk([("x" + i, lab, seg) for i, lab, seg in reversed(BASE)], [("EMP", "xb", "xa")])
    res = verify(exp, obs)
    assert res.ok and res.status_counts() == {"preserved": 4}


def test_label_change_does_not_cascade_to_relation():
    exp = mk(BASE, [("EMP", "b", "a")])
    obs = mk([("a", "PER", (0, 3)), ("b", "LOC", (17, 20)), ("c", "LOC", (23, 29))], [("EMP", "b", "a")])
    res = verify(exp, obs)
    assert codes(res) == ["SPAN_LABEL_CHANGED"]


def test_boundary_change_and_missing_endpoint():
    exp = mk(BASE, [("EMP", "b", "a")])
    obs = mk([("a", "PER", (0, 2)), ("c", "LOC", (23, 29))])
    res = verify(exp, obs)
    assert codes(res) == ["RELATION_ENDPOINT_MISSING", "SPAN_BOUNDARY_CHANGED", "SPAN_MISSING"]


def test_rewired_relation_counts_unchanged():
    exp = mk(BASE, [("EMP", "b", "a")])
    obs = mk(BASE, [("EMP", "c", "a")])
    res = verify(exp, obs)
    assert codes(res) == ["RELATION_ENDPOINT_MISMATCH"]
    assert res.issues[0].expected["source"]["text"] == "FPT"
    assert res.issues[0].observed["source"]["text"] == "Hà Nội"


def test_no_diagnosis_without_unique_pairing():
    exp = mk(BASE, [("EMP", "b", "a")])
    obs = mk(BASE + [("d", "PER", (13, 16))], [("EMP", "b", "c"), ("EMP", "b", "d")])
    res = verify(exp, obs)
    # the expected relation has two candidates sharing its source -> no guess, report missing/unexpected
    assert "RELATION_ENDPOINT_MISMATCH" not in codes(res)
    assert codes(res).count("RELATION_MISSING") == 1 and codes(res).count("RELATION_UNEXPECTED") == 2


def test_duplicate_spans_counted():
    exp = mk(BASE + [("a2", "PER", (0, 3))])
    obs = mk(BASE)
    res = verify(exp, obs)
    assert codes(res) == ["SPAN_MISSING"]


def test_duplicate_spans_make_relation_ambiguous():
    exp = mk(BASE + [("a2", "PER", (0, 3))], [("EMP", "b", "a")])
    obs = mk(BASE + [("a2", "PER", (0, 3))], [("EMP", "a", "b")])
    res = verify(exp, obs)
    assert "RELATION_MATCH_AMBIGUOUS" in codes(res)
    assert "RELATION_DIRECTION_CHANGED" not in codes(res)


def test_attribute_changes():
    exp = mk(BASE)
    exp.documents[0].spans[0].attributes = {"Negated": True}
    obs = mk(BASE)
    res = verify(exp, obs)
    assert codes(res) == ["SPAN_ATTRIBUTE_CHANGED"]
    assert verify(exp, obs, compare_attributes=False).ok


def test_unexpected_and_missing_documents():
    exp = mk(BASE, doc_id="d1")
    obs = mk(BASE, text="something else", doc_id="d2")
    obs.documents[0].spans = []
    res = verify(exp, obs)
    assert codes(res) == ["DOCUMENT_MISSING", "DOCUMENT_UNEXPECTED"]


def test_id_map_matching():
    exp = mk(BASE, doc_id="corpus/a")
    obs = mk(BASE, doc_id="corpus_a", text="Lan làm việc tại FPT ở Hà Nội.")
    res = verify(exp, obs, id_map={"corpus/a": "corpus_a.xmi"})
    assert res.ok and res.documents[0].matched_by == "run id table"

"""The token, JSON and BioC formats: reading native samples, writing, and reading back."""

import json

import pytest

from corpus_transfer.adapters.base import get_adapter
from corpus_transfer.adapters.conll import decode, encode, normalize_document
from corpus_transfer.core.mapping import Mapping
from corpus_transfer.core.model import Document, IssueCode, Relation, Span
from corpus_transfer.runstore.run import Run

CONLL03 = """-DOCSTART- -X- -X- O

EU NNP B-NP B-ORG
rejects VBZ B-VP O
German JJ B-NP B-MISC
call NN I-NP O
. . O O

Peter NNP B-NP B-PER
Blackburn NNP I-NP I-PER

-DOCSTART- -X- -X- O

BRUSSELS NNP B-NP B-LOC
1996-08-22 CD I-NP O
"""


def _doc():
    text = "Lan  works at\tFPT in Hà Nội.\nShe left."
    return Document(document_id="d1", text=text, spans=[
        Span(id="T1", label="PER", segments=[(0, 3)]), Span(id="T2", label="ORG", segments=[(14, 17)]),
        Span(id="T3", label="LOC", segments=[(21, 27)])],
        relations=[Relation(id="R1", label="WORKS_FOR", source="T1", target="T2")])


# --- tags
@pytest.mark.parametrize("scheme", ["iob2", "iob1", "bioes", "bilou", "io"])
def test_tag_schemes_round_trip(scheme):
    toks = [(0, 1), (2, 3), (4, 5), (6, 7), (8, 9)]
    spans = [(0, 3, "A"), (4, 5, "B"), (6, 9, "B")]
    tags = encode(toks, spans, scheme)
    got = decode(tags)
    want = [(0, 1, "A"), (2, 2, "B"), (3, 4, "B")]
    if scheme == "io":  # IO cannot separate two adjacent spans of one label
        want = [(0, 1, "A"), (2, 4, "B")]
    assert got == want, tags


def test_decode_is_lenient():
    assert decode(["I-PER", "I-PER", "O", "I-LOC"]) == [(0, 1, "PER"), (3, 3, "LOC")]  # IOB1
    assert decode(["B-X", "I-Y", "E-Y", "S-Z", "PER"]) == [(0, 0, "X"), (1, 2, "Y"), (3, 3, "Z"), (4, 4, "PER")]


# --- CoNLL
def test_conll2003_reads_documents_and_tag_column(tmp_path):
    f = tmp_path / "train.txt"
    f.write_text(CONLL03, encoding="utf-8")
    rr = get_adapter("conll").read(f)
    assert not rr.issues
    docs = rr.corpus.documents
    assert [d.document_id for d in docs] == ["train-0001", "train-0002"]
    d = docs[0]
    assert d.text == "EU rejects German call .\nPeter Blackburn"
    assert [(s.label, s.covered_text(d.text)) for s in d.spans] == [("ORG", "EU"), ("MISC", "German"),
                                                                    ("PER", "Peter Blackburn")]
    # the chunk column instead of the NER column
    rr = get_adapter("conll", tag_col="2").read(f)
    assert rr.corpus.documents[0].spans[0].label == "NP"


def test_conll_normalization_moves_offsets_and_reports_once():
    nd, issues = normalize_document(_doc())
    assert nd.text == "Lan works at FPT in Hà Nội .\nShe left." or nd.text == "Lan works at FPT in Hà Nội.\nShe left."
    assert [s.covered_text(nd.text) for s in nd.spans] == ["Lan", "FPT", "Hà Nội"]
    assert [i.code for i in issues] == [IssueCode.TEXT_NORMALIZED]
    # a span boundary inside a white-space token splits the token
    d = Document(document_id="x", text="New York-based", spans=[Span(id="T1", label="LOC", segments=[(0, 8)])])
    nd, _ = normalize_document(d)
    assert nd.text == "New York -based" and nd.spans[0].covered_text(nd.text) == "New York"


@pytest.mark.parametrize("fmt", ["conll", "hf-tokens"])
def test_token_formats_write_then_read_back(tmp_path, fmt):
    ad = get_adapter(fmt)
    docs, issues = ad.prepare([_doc()])
    wr = ad.write(docs, None, tmp_path / "out")
    codes = {i.code for i in wr.issues}
    assert IssueCode.UNSUPPORTED_STRUCTURE in codes  # the relation cannot be written: reported, blocking
    assert any(i.severity == "blocking" for i in wr.issues)
    rb = ad.read(tmp_path / "out").corpus.documents[0]
    assert rb.text == docs[0].text
    assert [(s.label, s.segments) for s in rb.spans] == [(s.label, s.segments) for s in docs[0].spans]


def test_conll_reports_nested_spans(tmp_path):
    d = Document(document_id="n", text="Bank of Hanoi", spans=[Span(id="T1", label="ORG", segments=[(0, 13)]),
                                                               Span(id="T2", label="LOC", segments=[(8, 13)])])
    wr = get_adapter("conll").write([d], None, tmp_path)
    assert [i.observed for i in wr.issues] == ["span.nested"]


def test_hf_tokens_with_integer_tags(tmp_path):
    f = tmp_path / "d.jsonl"
    f.write_text(json.dumps({"id": "7", "tokens": ["Lan", "visits", "Hà", "Nội"], "ner_tags": [1, 0, 3, 4]}) + "\n")
    rr = get_adapter("hf-tokens", tag_names="O,B-PER,I-PER,B-LOC,I-LOC").read(f)
    d = rr.corpus.documents[0]
    assert d.document_id == "7" and [(s.label, s.covered_text(d.text)) for s in d.spans] == [("PER", "Lan"),
                                                                                           ("LOC", "Hà Nội")]
    rr = get_adapter("hf-tokens").read(f)
    assert rr.issues and rr.issues[0].code == IssueCode.PARSE_ERROR  # integer tags need names


# --- JSON formats
def test_doccano_relation_and_sequence_exports(tmp_path):
    f = tmp_path / "admin.jsonl"
    rows = [{"id": 1, "text": "Lan works at FPT.", "entities": [
        {"id": 10, "label": "PER", "start_offset": 0, "end_offset": 3},
        {"id": 11, "label": "ORG", "start_offset": 13, "end_offset": 16}],
        "relations": [{"id": 1, "from_id": 10, "to_id": 11, "type": "WORKS_FOR"}], "Comments": []},
        {"id": 2, "text": "Hà Nội", "label": [[0, 6, "LOC"]]}]
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    rr = get_adapter("doccano").read(f)
    assert not rr.issues
    a, b = rr.corpus.documents
    assert a.relations[0].source == "10" and a.relations[0].label == "WORKS_FOR"
    assert b.spans[0].covered_text(b.text) == "Hà Nội"
    out = tmp_path / "out"
    wr = get_adapter("doccano").write(rr.corpus.documents, None, out)
    assert not wr.issues
    line = json.loads((out / "data.jsonl").read_text("utf-8").splitlines()[0])
    assert line["entities"][0]["id"] == 1 and line["relations"][0]["from_id"] == 1  # integer ids
    assert line["Comments"] == []  # unknown fields are written back
    again = get_adapter("doccano").read(out).corpus
    assert again.canonical_sha256() == rr.corpus.canonical_sha256()


def test_prodigy_relations_point_at_span_objects(tmp_path):
    rec = {"text": "Lan works at FPT", "spans": [{"start": 0, "end": 3, "label": "PER"},
                                                 {"start": 13, "end": 16, "label": "ORG"}],
           "relations": [{"head_span": {"start": 0, "end": 3, "label": "PER"},
                          "child_span": {"start": 13, "end": 16, "label": "ORG"}, "label": "WORKS_FOR"}]}
    f = tmp_path / "p.jsonl"
    f.write_text(json.dumps(rec))
    rr = get_adapter("prodigy").read(f)
    d = rr.corpus.documents[0]
    assert not rr.issues and d.relations[0].source == "T1" and d.relations[0].target == "T2"


def test_pubannotation_with_attributes(tmp_path):
    rec = {"sourcedb": "PubMed", "sourceid": "123", "text": "IL-2 activates T cells.",
           "denotations": [{"id": "T1", "span": {"begin": 0, "end": 4}, "obj": "Protein"},
                           {"id": "T2", "span": {"begin": 15, "end": 22}, "obj": "Cell"}],
           "relations": [{"id": "R1", "subj": "T1", "obj": "T2", "pred": "activates"}],
           "attributes": [{"id": "A1", "subj": "T1", "pred": "negated", "obj": False}]}
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "123.json").write_text(json.dumps(rec))
    rr = get_adapter("pubannotation").read(tmp_path / "in")
    d = rr.corpus.documents[0]
    assert d.document_id == "123" and d.spans[0].attributes == {"negated": False}
    get_adapter("pubannotation").write([d], None, tmp_path / "out")
    back = get_adapter("pubannotation").read(tmp_path / "out").corpus.documents[0]
    assert back.canonical() == d.canonical()


def test_generic_json_spans_definition(tmp_path):
    """A user-defined layout: nested fields, inclusive ends, UTF-16 offsets."""
    opts = {"container": "json", "records_field": "docs", "id_field": "meta.doc", "text_field": "body",
            "spans_field": "marks", "span_id": "", "span_start": "pos.from", "span_end": "pos.to",
            "span_label": "kind", "end_inclusive": "true", "offset_unit": "utf16", "relations_field": ""}
    data = {"docs": [{"meta": {"doc": "a"}, "body": "😀 Lan", "marks": [{"pos": {"from": 3, "to": 5},
                                                                          "kind": "PER"}]}]}
    f = tmp_path / "x.json"
    f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    ad = get_adapter("json-spans", **opts)
    d = ad.read(f).corpus.documents[0]
    assert d.document_id == "a" and d.spans[0].covered_text(d.text) == "Lan"
    ad.write([d], None, tmp_path / "out")
    written = json.loads((tmp_path / "out" / "data.json").read_text("utf-8"))
    assert written["docs"][0]["marks"][0]["pos"] == {"from": 3, "to": 5}
    rel = Document(document_id="r", text="a b", spans=[Span(id="T1", label="X", segments=[(0, 1)]),
                                                       Span(id="T2", label="X", segments=[(2, 3)])],
                   relations=[Relation(id="R1", label="L", source="T1", target="T2")])
    wr = ad.write([rel], None, tmp_path / "out2")
    assert [i.observed for i in wr.issues] == ["relation.binary.directed"]


# --- BioC
def test_bioc_round_trip_with_discontinuous_span_and_utf8(tmp_path):
    d = Document(document_id="pmid1", text="Hà Nội and\r\nlung cancer", spans=[
        Span(id="T1", label="LOC", segments=[(0, 6)], attributes={"negated": True}),
        Span(id="T2", label="Disease", segments=[(12, 16), (17, 23)])],
        relations=[Relation(id="R1", label="near", source="T1", target="T2", roles=("A", "B"))])
    for unit in ("codepoint", "utf8"):
        ad = get_adapter("bioc", offset_unit=unit)
        ad.write([d], None, tmp_path / unit)
        back = ad.read(tmp_path / unit).corpus.documents[0]
        assert back.text == d.text and back.canonical() == d.canonical(), unit
        assert back.relations[0].roles == ("A", "B")


def test_bioc_passages_at_offsets(tmp_path):
    xml = """<?xml version="1.0"?><collection><source>x</source><document><id>9</id>
<passage><offset>0</offset><text>Title.</text></passage>
<passage><offset>7</offset><text>Body text</text>
<annotation id="1"><infon key="type">Thing</infon><location offset="12" length="4"/><text>text</text></annotation>
<relation id="R1"><infon key="type">r</infon><node refid="1" role="a"/></relation></passage></document></collection>"""
    (tmp_path / "c.xml").write_text(xml)
    rr = get_adapter("bioc").read(tmp_path / "c.xml")
    d = rr.corpus.documents[0]
    assert d.text == "Title. Body text" and d.spans[0].covered_text(d.text) == "text"
    assert [i.code for i in rr.issues] == [IssueCode.UNSUPPORTED_STRUCTURE]  # one-node relation reported


# --- whole runs
@pytest.mark.parametrize("target", ["conll", "doccano", "pubannotation", "bioc", "prodigy"])
def test_run_from_brat_to_new_formats(tmp_path, fix, target):
    run, _ = Run.inspect(tmp_path / "run", fix / "doc017" / "brat", "brat", target, None)
    m = Mapping.load(run.p("mapping.draft.json"))
    for r in m.span_rules + m.relation_rules:
        if r.action == "manual_review":
            r.action, r.target_label = "rename", r.target_label or r.source_label
    if target == "conll":  # token tags have no relations: drop them in the mapping
        for r in m.relation_rules:
            r.action, r.target_label = "drop", None
    m.save(tmp_path / "m.json")
    rep, _ = run.convert(tmp_path / "m.json")
    assert rep.summary["blocking"] == 0, rep.summary
    assert run.p("target").exists()
    assert rep.summary["annotations_by_status"].get("unexpected_difference", 0) == 0


def test_conll_rejects_unknown_choice(tmp_path):
    import pytest

    from corpus_transfer import load
    (tmp_path / "a.conll").write_text("EU B-ORG\n")
    with pytest.raises(ValueError, match="doc_split"):
        load(tmp_path, "conll", doc_split="blank")


def test_brat_blocks_label_with_spaces(tmp_path):
    from corpus_transfer import load, write
    from corpus_transfer.core.model import Document, Span
    doc = Document(document_id="d1", text="prostate cancer and FGF6",
                   spans=[Span(id="a", label="prostate cancer", segments=[(0, 15)]),
                          Span(id="b", label="Gene", segments=[(20, 24)])])
    from corpus_transfer.core.model import Corpus
    wr = write(Corpus(documents=[doc]), tmp_path, "brat")
    assert [i.observed for i in wr.issues if i.severity == "blocking"] == ["prostate cancer"]
    back, issues = load(tmp_path, "brat")
    assert not issues and [s.label for s in back.documents[0].spans] == ["Gene"]


def test_brat_target_without_conf_is_open(tmp_path):
    from corpus_transfer.adapters.base import get_adapter
    sch = get_adapter("brat").read_schema(None, None)
    assert sch.inferred and sch.controls.get("open_vocabulary")


def test_labelstudio_generates_config_without_schema(tmp_path):
    from corpus_transfer import load
    from corpus_transfer.adapters.base import get_adapter
    from corpus_transfer.core.model import Document, Relation, Span
    ad = get_adapter("labelstudio")
    sch = ad.read_schema(None, None)
    assert sch.controls["open_vocabulary"] and sch.controls["generated_config"]
    doc = Document(document_id="d1", text="Lan works at FPT in Hanoi",
                   spans=[Span(id="a", label="PER", segments=[(0, 3)], attributes={"negated": True}),
                          Span(id="b", label="ORG", segments=[(13, 16)], attributes={"kind": "company"}),
                          Span(id="c", label="LOC", segments=[(20, 25)])],
                   relations=[Relation(id="r", label="works_at", source="a", target="b")])
    wr = ad.write([doc], sch, tmp_path)
    assert not [i for i in wr.issues if i.is_blocking]
    xml = (tmp_path / "labeling_config.xml").read_text()
    assert '<Label value="PER"/>' in xml and '<Relation value="works_at"/>' in xml
    assert 'name="negated"' in xml and 'name="kind"' in xml
    # the generated config is a valid config for the reader, and the package reads back unchanged
    cfg = ad.read_schema(tmp_path / "labeling_config.xml")
    assert set(cfg.span_types) == {"LOC", "ORG", "PER"} and set(cfg.relation_types) == {"works_at"}
    for schema in (sch, cfg):
        back, issues = load(tmp_path / "target_import.json", "labelstudio", schema=schema)
        d = back.documents[0]
        assert not issues
        assert {s.label: s.attributes for s in d.spans} == {"PER": {"negated": True}, "ORG": {"kind": "company"},
                                                            "LOC": {}}
        assert [r.label for r in d.relations] == ["works_at"]

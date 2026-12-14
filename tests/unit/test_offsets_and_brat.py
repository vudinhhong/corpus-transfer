import unicodedata

import pytest

from corpus_transfer.adapters.brat import BratAdapter
from corpus_transfer.core.model import IssueCode
from corpus_transfer.core.offsets import OffsetConverter, OffsetError


def test_offset_converter_roundtrip_non_bmp():
    text = "😀 Lan 𠀋 x"
    c = OffsetConverter(text, "utf16")
    assert c.from_codepoint(2) == 3
    assert c.to_codepoint(3) == 2
    for i in range(len(text) + 1):
        assert c.to_codepoint(c.from_codepoint(i)) == i
    with pytest.raises(OffsetError):
        c.to_codepoint(1)  # inside the surrogate pair of the emoji


def test_offset_converter_utf8():
    text = "Hà Nội"
    c = OffsetConverter(text, "utf8")
    assert c.from_codepoint(2) == 3  # 'à' is two bytes
    with pytest.raises(OffsetError):
        c.to_codepoint(2)


def test_read_doc017(fix):
    rr = BratAdapter().read(fix / "doc017" / "brat")
    assert not rr.issues
    d = rr.corpus.documents[0]
    assert d.document_id == "doc_017"
    assert [s.covered_text(d.text) for s in d.spans] == ["Lan", "FPT", "Hà Nội"]
    assert d.relations[0].source == "T1" and d.relations[0].target == "T2"


def test_unicode_text_kept_verbatim(fix):
    rr = BratAdapter().read(fix / "unicode" / "brat")
    assert not [i for i in rr.issues if i.severity in ("blocking", "error")]
    d = rr.corpus.documents[0]
    assert "\r\n" in d.text and "\t" in d.text
    nfd = unicodedata.normalize("NFD", "Nguyễn Văn An")
    assert d.spans[0].covered_text(d.text) == nfd
    assert d.text != unicodedata.normalize("NFC", d.text)  # no silent normalisation


def test_structures_and_attributes(fix):
    rr = BratAdapter().read(fix / "structures" / "brat")
    d = rr.corpus.documents[0]
    t4 = next(s for s in d.spans if s.id == "T4")
    assert len(t4.segments) == 2 and t4.attributes == {"Negated": True}
    assert next(s for s in d.spans if s.id == "T3").attributes == {"Certainty": "High"}
    assert not [i for i in rr.issues if i.severity == "blocking"]


def test_unsupported_and_missing_pair_reported(fix):
    rr = BratAdapter().read(fix / "event" / "brat")
    codes = {(i.code, i.severity) for i in rr.issues}
    assert (IssueCode.UNSUPPORTED_STRUCTURE, "blocking") in codes  # the event line
    assert (IssueCode.MISSING_PAIR_FILE, "blocking") in codes  # orphan.txt
    ev = next(i for i in rr.issues if i.observed == "event")
    assert ev.origin.locator == "line 4"


def test_span_text_mismatch_and_bad_offsets(tmp_path):
    (tmp_path / "a.txt").write_text("abc def", encoding="utf-8")
    (tmp_path / "a.ann").write_text("T1\tX 0 3\tabd\nT2\tX 5 99\tef\nR1\tREL Arg1:T1 Arg2:T9\n", encoding="utf-8")
    from corpus_transfer.core.validate import validate_corpus

    rr = BratAdapter().read(tmp_path)
    issues = rr.issues + validate_corpus(rr.corpus)
    codes = {i.code for i in issues}
    assert {IssueCode.SPAN_TEXT_MISMATCH, IssueCode.INVALID_OFFSET, IssueCode.DANGLING_RELATION} <= codes


def test_empty_ann_allowed(tmp_path):
    (tmp_path / "e.txt").write_text("nothing here", encoding="utf-8")
    (tmp_path / "e.ann").write_text("", encoding="utf-8")
    rr = BratAdapter().read(tmp_path)
    assert not rr.issues and rr.corpus.documents[0].spans == []


def test_brat_write_read_roundtrip(fix, tmp_path):
    a = BratAdapter()
    for name in ("doc017", "unicode", "structures"):
        c = a.read(fix / name / "brat").corpus
        a.write(c.documents, None, tmp_path / name)
        c2 = a.read(tmp_path / name).corpus
        assert c.canonical_sha256() == c2.canonical_sha256(), name


def test_annotation_conf(tmp_path):
    conf = tmp_path / "annotation.conf"
    conf.write_text("[entities]\nPER\nORG\n[relations]\nWORKS_FOR\tArg1:PER, Arg2:ORG\n<OVERLAP>\tArg1:PER, Arg2:ORG\n"
                    "[events]\n[attributes]\nNegated\tArg:<ENTITY>\nCertainty\tArg:PER, Value:High|Low\n",
                    encoding="utf-8")
    s = BratAdapter().read_schema(conf)
    assert set(s.span_types) == {"PER", "ORG"}
    rt = s.relation_types["WORKS_FOR"]
    assert rt.source_types == ["PER"] and rt.target_types == ["ORG"]
    assert s.span_types["PER"].attributes["Certainty"] == ["High", "Low"]
    assert "Negated" in s.span_types["ORG"].attributes


def test_conf_legacy_sections_aliases_events_and_entity_args(tmp_path):
    """Found by experiment E3 on brat's example corpora."""
    conf = tmp_path / "annotation.conf"
    conf.write_text(
        "[spans]\nProtein\nEntity\n\n[relations]\ndep\tArg1:<ENTITY>, Arg2:<ENTITY>\n"
        "Equiv\tArg1:Protein, Arg2:Protein, <REL-TYPE>:symmetric-transitive\n\n"
        "[events]\nHydroxylation|GO:0018126\tTheme:Protein\n----------\nCatalysis\tTheme:<EVENT>\n\n"
        "[attributes]\nNegation\tArg:<EVENT>\nKnown\tArg:<ENTITY>\n", encoding="utf-8")
    from corpus_transfer.adapters.brat import BratAdapter
    s = BratAdapter().read_schema(conf)
    assert set(s.span_types) == {"Protein", "Entity", "Hydroxylation", "Catalysis"}
    assert s.relation_types["dep"].source_types is None and s.relation_types["dep"].target_types is None
    assert s.relation_types["Equiv"].source_types == ["Protein"]
    assert "Negation" in s.span_types["Hydroxylation"].attributes
    assert "Negation" not in s.span_types["Protein"].attributes
    assert "Known" in s.span_types["Protein"].attributes and "Known" not in s.span_types["Catalysis"].attributes


def test_inception_document_id_from_title(tmp_path):
    """INCEpTION exports carry the annotator in documentId (found by experiment E1)."""
    pytest.importorskip("cassis")
    from corpus_transfer.adapters.inception_xmi import InceptionXmiAdapter
    from corpus_transfer.core.model import Document, Span

    ad = InceptionXmiAdapter()
    doc = Document(document_id="PMID-1.v2", text="Lan works.", spans=[Span(id="T1", label="PER", segments=[(0, 3)])])
    ad.write([doc], None, tmp_path / "out")
    for f in (tmp_path / "out").glob("*.xmi"):
        x = f.read_text(encoding="utf-8")
        x = x.replace('documentId="PMID-1.v2"', 'documentId="admin"')
        x = x.replace('documentTitle="PMID-1.v2"', 'documentTitle="PMID-1.v2.xmi"')
        f.write_text(x, encoding="utf-8")
    rr = ad.read(tmp_path / "out")
    assert [d.document_id for d in rr.corpus] == ["PMID-1.v2"]

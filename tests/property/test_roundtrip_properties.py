"""Property-based tests: write -> read is the identity on the features an adapter declares,
and verification of a corpus against itself never reports a difference."""

import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from corpus_transfer.adapters.brat import BratAdapter
from corpus_transfer.adapters.labelstudio import LabelStudioAdapter
from corpus_transfer.core.model import Corpus, Document, Relation, Span
from corpus_transfer.core.verify import verify

ALPHABET = st.sampled_from(list("abc xyz") + ["à", "ễ", "́", "😀", "𠀋", "\r\n", "\t", "\n", "Đ", "‍"])
LABELS = ["PER", "ORG", "LOC"]


@st.composite
def documents(draw, max_spans=6):
    parts = draw(st.lists(ALPHABET, min_size=1, max_size=40))
    text = "".join(parts)
    n = len(text)
    spans = []
    for k in range(draw(st.integers(0, max_spans))):
        a = draw(st.integers(0, n - 1))
        b = draw(st.integers(a + 1, n))
        if not text[a:b].strip():
            continue
        spans.append(Span(id=f"T{k + 1}", label=draw(st.sampled_from(LABELS)), segments=[(a, b)]))
    rels = []
    if len(spans) >= 2:
        for k in range(draw(st.integers(0, 3))):
            s, t = draw(st.sampled_from(spans)), draw(st.sampled_from(spans))
            if s.id != t.id:
                rels.append(Relation(id=f"R{k + 1}", label=draw(st.sampled_from(["EMP", "LOC_IN"])), source=s.id,
                                     target=t.id))
    return Document(document_id="d1", text=text, spans=spans, relations=rels)


SETTINGS = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(documents())
def test_brat_roundtrip_identity(doc):
    with tempfile.TemporaryDirectory() as d:
        a = BratAdapter(strict_text="false")
        a.write([doc], None, Path(d))
        back = a.read(Path(d)).corpus
        assert back.canonical_sha256() == Corpus(documents=[doc]).canonical_sha256()


LS_XML = ('<View><Text name="text" value="$text"/><Labels name="e" toName="text"><Label value="PER"/>'
          '<Label value="ORG"/><Label value="LOC"/></Labels><Relations><Relation value="EMP"/>'
          '<Relation value="LOC_IN"/></Relations></View>')


@SETTINGS
@given(documents(), st.sampled_from(["codepoint", "utf16", "utf8"]))
def test_labelstudio_roundtrip_identity(doc, unit):
    ad = LabelStudioAdapter(offset_unit=unit)
    sch = ad.schema_from_xml(LS_XML)
    with tempfile.TemporaryDirectory() as d:
        ad.write([doc], sch, Path(d))
        rr = ad.read(Path(d) / "target_import.json", sch)
        assert not rr.issues
        res = verify(Corpus(documents=[doc]), rr.corpus)
        assert res.ok, res.issues


@SETTINGS
@given(documents())
def test_self_verification_is_clean(doc):
    c = Corpus(documents=[doc])
    res = verify(c, Corpus.model_validate(c.model_dump()))
    assert res.ok


cassis = pytest.importorskip("cassis")


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(documents())
def test_inception_roundtrip_identity(doc):
    from corpus_transfer.adapters.inception_xmi import InceptionXmiAdapter

    with tempfile.TemporaryDirectory() as d:
        ad = InceptionXmiAdapter()
        ad.write([doc], None, Path(d))
        back = ad.read(Path(d)).corpus
        assert verify(Corpus(documents=[doc]), back).ok

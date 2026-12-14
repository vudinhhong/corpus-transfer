import json

import pytest

from corpus_transfer.adapters.brat import BratAdapter
from corpus_transfer.adapters.labelstudio import LabelStudioAdapter
from corpus_transfer.core.model import IssueCode


def test_schema_from_xml(fix):
    s = LabelStudioAdapter().read_schema(fix / "doc017" / "labelstudio.xml")
    assert set(s.span_types) == {"PERSON", "ORGANIZATION", "LOCATION"}
    assert set(s.relation_types) == {"EMPLOYS"}
    assert s.controls["span_control"] == "entities" and s.controls["data_key"] == "text"


def test_write_read_roundtrip_unicode(fix, tmp_path):
    src = BratAdapter().read(fix / "unicode" / "brat").corpus
    ad = LabelStudioAdapter()
    sch = ad.read_schema(fix / "unicode" / "labelstudio.xml")
    wr = ad.write(src.documents, sch, tmp_path)
    assert not wr.issues
    back = ad.read(tmp_path / "target_import.json", sch)
    assert not back.issues
    assert back.corpus.canonical_sha256() == src.canonical_sha256()


def test_wrong_offset_unit_is_detected(fix, tmp_path):
    src = BratAdapter().read(fix / "unicode" / "brat").corpus
    sch = LabelStudioAdapter().read_schema(fix / "unicode" / "labelstudio.xml")
    LabelStudioAdapter(offset_unit="utf16").write(src.documents, sch, tmp_path)
    back = LabelStudioAdapter(offset_unit="codepoint").read(tmp_path / "target_import.json", sch)
    mism = [i for i in back.issues if i.code == IssueCode.SPAN_TEXT_MISMATCH]
    assert mism and "utf16" in mism[0].message


def test_discontinuous_span_cannot_be_written(fix, tmp_path):
    src = BratAdapter().read(fix / "structures" / "brat").corpus
    ad = LabelStudioAdapter()
    sch = ad.schema_from_xml('<View><Text name="t" value="$text"/><Labels name="l" toName="t">'
                             '<Label value="ORG"/><Label value="PER"/><Label value="LOC"/><Label value="SYMPTOM"/>'
                             '<Label value="MISC"/></Labels><Choices name="Certainty" toName="t" perRegion="true">'
                             '<Choice value="High"/></Choices><Relations><Relation value="LOCATED_IN"/></Relations></View>')
    wr = ad.write(src.documents, sch, tmp_path)
    obs = {(i.code, i.observed) for i in wr.issues}
    assert (IssueCode.UNSUPPORTED_STRUCTURE, "span.discontinuous") in obs
    # per-region choices carry the attribute through
    back = ad.read(tmp_path / "target_import.json", sch).corpus.documents[0]
    assert any(s.attributes.get("Certainty") == "High" for s in back.spans)


def test_multiple_annotations_require_choice(fix, tmp_path):
    tasks = [{"id": 1, "data": {"text": "ab"}, "annotations": [{"id": 1, "result": []}, {"id": 2, "result": []}]}]
    p = tmp_path / "e.json"
    p.write_text(json.dumps(tasks))
    rr = LabelStudioAdapter().read(p)
    assert rr.issues[0].code == IssueCode.MULTIPLE_ANNOTATIONS
    assert not LabelStudioAdapter(annotation="last").read(p).issues


def test_relation_direction_left(tmp_path):
    tasks = [{"id": 1, "data": {"text": "a b", "source_document_id": "d"}, "annotations": [{"result": [
        {"id": "x", "from_name": "l", "to_name": "t", "type": "labels", "value": {"start": 0, "end": 1, "labels": ["A"]}},
        {"id": "y", "from_name": "l", "to_name": "t", "type": "labels", "value": {"start": 2, "end": 3, "labels": ["B"]}},
        {"type": "relation", "from_id": "x", "to_id": "y", "direction": "left", "labels": ["R"]}]}]}]
    p = tmp_path / "e.json"
    p.write_text(json.dumps(tasks))
    r = LabelStudioAdapter().read(p).corpus.documents[0].relations[0]
    assert (r.source, r.target) == ("y", "x")


cassis = pytest.importorskip("cassis")


def test_inception_xmi_roundtrip(fix, tmp_path):
    from corpus_transfer.adapters.inception_xmi import InceptionXmiAdapter

    src = BratAdapter().read(fix / "unicode" / "brat").corpus
    ad = InceptionXmiAdapter()
    wr = ad.write(src.documents, None, tmp_path)
    assert not wr.issues and (tmp_path / "TypeSystem.xml").exists()
    back = ad.read(tmp_path).corpus
    assert back.canonical_sha256() == src.canonical_sha256()
    # UIMA stores UTF-16 offsets: the emoji shifts the begin of the first span by one unit
    xmi = (tmp_path / "vi_unicode.xmi").read_text(encoding="utf-8")
    assert 'begin="3"' in xmi


def test_inception_profile_schema(fix):
    from corpus_transfer.adapters.inception_xmi import InceptionXmiAdapter

    s = InceptionXmiAdapter().read_schema(fix / "doc017" / "inception-profile.json")
    assert set(s.span_types) == {"PERSON", "ORGANIZATION", "LOCATION"} and not s.controls["open_vocabulary"]

"""Structural validation of an internal corpus."""

from __future__ import annotations

from .model import Corpus, Document, Issue, IssueCode, Stage
from .schema import Schema


def validate_document(doc: Document, stage: Stage = "read_source", schema: Schema | None = None) -> list[Issue]:
    issues: list[Issue] = []
    n = len(doc.text)
    seen: set[str] = set()
    for s in doc.spans:
        path = f"{doc.document_id}/spans/{s.id}"
        if s.id in seen:
            issues.append(Issue(code=IssueCode.DUPLICATE_ID, severity="blocking", stage=stage, document_id=doc.document_id,
                                path=path, message=f"duplicate annotation id {s.id}", origin=s.origin))
        seen.add(s.id)
        if not s.segments:
            issues.append(Issue(code=IssueCode.INVALID_OFFSET, severity="blocking", stage=stage, document_id=doc.document_id,
                                path=path, message="span without segments", origin=s.origin))
            continue
        prev_end = -1
        for st, en in s.segments:
            if not (0 <= st < en <= n):
                issues.append(Issue(code=IssueCode.INVALID_OFFSET, severity="blocking", stage=stage,
                                    document_id=doc.document_id, path=path, observed=[st, en],
                                    message=f"segment [{st}, {en}) outside text of length {n} or empty",
                                    origin=s.origin))
            if st < prev_end:
                issues.append(Issue(code=IssueCode.INVALID_OFFSET, severity="blocking", stage=stage,
                                    document_id=doc.document_id, path=path, observed=[list(x) for x in s.segments],
                                    message="segments of one span overlap or are not sorted", origin=s.origin))
            prev_end = en
        if schema is not None and not schema.inferred and not schema.has_span(s.label):
            issues.append(Issue(code=IssueCode.UNKNOWN_LABEL, severity="error", stage=stage, document_id=doc.document_id,
                                path=path, observed=s.label, message=f"span label {s.label!r} not in schema"))
    for r in doc.relations:
        path = f"{doc.document_id}/relations/{r.id}"
        if r.id in seen:
            issues.append(Issue(code=IssueCode.DUPLICATE_ID, severity="blocking", stage=stage, document_id=doc.document_id,
                                path=path, message=f"duplicate annotation id {r.id}", origin=r.origin))
        seen.add(r.id)
        ids = {s.id for s in doc.spans}
        for role, ref in (("source", r.source), ("target", r.target)):
            if ref not in ids:
                issues.append(Issue(code=IssueCode.DANGLING_RELATION, severity="blocking", stage=stage,
                                    document_id=doc.document_id, path=path, observed=ref,
                                    message=f"relation {r.id} {role} points to missing span {ref}", origin=r.origin))
        if schema is not None and not schema.inferred and not schema.has_relation(r.label):
            issues.append(Issue(code=IssueCode.UNKNOWN_LABEL, severity="error", stage=stage, document_id=doc.document_id,
                                path=path, observed=r.label, message=f"relation label {r.label!r} not in schema"))
    return issues


def validate_corpus(corpus: Corpus, stage: Stage = "read_source", schema: Schema | None = None) -> list[Issue]:
    issues: list[Issue] = []
    seen: set[str] = set()
    for d in corpus:
        if d.document_id in seen:
            issues.append(Issue(code=IssueCode.DUPLICATE_DOCUMENT_ID, severity="blocking", stage=stage,
                                document_id=d.document_id, message=f"document id {d.document_id!r} occurs twice"))
        seen.add(d.document_id)
        issues.extend(validate_document(d, stage, schema))
    return issues


def structural_features(corpus: Corpus) -> dict[str, int]:
    """Count structures relevant to adapter capabilities."""
    from ..adapters.base import Feature

    counts = {f.value: 0 for f in Feature}
    for d in corpus:
        spans = sorted(d.spans, key=lambda s: (s.start, -s.end))
        for s in d.spans:
            counts[Feature.SPAN_DISCONTINUOUS.value if len(s.segments) > 1 else Feature.SPAN_CONTIGUOUS.value] += 1
            if s.attributes:
                counts[Feature.SPAN_ATTRIBUTE.value] += 1
        for i, a in enumerate(spans):
            for b in spans[i + 1:]:
                if b.start >= a.end:
                    break
                if b.end <= a.end:
                    counts[Feature.SPAN_NESTED.value] += 1
                else:
                    counts[Feature.SPAN_OVERLAP.value] += 1
        for r in d.relations:
            counts[Feature.RELATION_BINARY_DIRECTED.value] += 1
            if r.attributes:
                counts[Feature.RELATION_ATTRIBUTE.value] += 1
    return {k: v for k, v in counts.items() if v}

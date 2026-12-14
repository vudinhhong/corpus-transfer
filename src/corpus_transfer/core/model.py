"""Internal, tool-independent representation of an annotated corpus.

Conventions:

* offsets are Unicode code points, 0-based, half-open ``[start, end)``;
* the document text is stored verbatim (no NFC/NFD normalisation, no newline
  conversion, no trimming);
* a span has one or more segments (discontinuous spans have several);
* a relation is binary and directed: ``source`` -> ``target``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

AttrValue = str | bool | int | float | list[str]
Segment = tuple[int, int]


class SourceRef(BaseModel):
    """Where an annotation came from in an external file."""

    file: str | None = None
    locator: str | None = None  # line number, JSON path, XMI id...
    original_id: str | None = None


class Span(BaseModel):
    id: str
    label: str
    segments: list[Segment]
    attributes: dict[str, AttrValue] = Field(default_factory=dict)
    origin: SourceRef | None = None

    @property
    def key(self) -> tuple[str, tuple[Segment, ...]]:
        return (self.label, tuple(tuple(s) for s in self.segments))  # type: ignore[return-value]

    def covered_text(self, text: str, sep: str = " ") -> str:
        return sep.join(text[s:e] for s, e in self.segments)

    @property
    def start(self) -> int:
        return min(s for s, _ in self.segments)

    @property
    def end(self) -> int:
        return max(e for _, e in self.segments)


class Relation(BaseModel):
    id: str
    label: str
    source: str
    target: str
    roles: tuple[str, str] = ("Arg1", "Arg2")
    attributes: dict[str, AttrValue] = Field(default_factory=dict)
    origin: SourceRef | None = None


class Document(BaseModel):
    document_id: str
    text: str
    spans: list[Span] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def span_index(self) -> dict[str, Span]:
        return {s.id: s for s in self.spans}

    def canonical(self) -> dict[str, Any]:
        """Order-independent, id-independent canonical form (for hashing)."""
        idx = self.span_index()

        def skey(sid: str) -> Any:
            s = idx.get(sid)
            return [s.label, [list(x) for x in s.segments]] if s else ["<dangling>", sid]

        spans = sorted(
            [[s.label, [list(x) for x in s.segments], sorted(s.attributes.items())] for s in self.spans],
            key=lambda x: json.dumps(x, ensure_ascii=False),
        )
        rels = sorted(
            [[r.label, skey(r.source), skey(r.target), sorted(r.attributes.items())] for r in self.relations],
            key=lambda x: json.dumps(x, ensure_ascii=False),
        )
        return {"document_id": self.document_id, "text_sha256": self.text_sha256, "spans": spans, "relations": rels}


class Corpus(BaseModel):
    documents: list[Document] = Field(default_factory=list)

    def __iter__(self) -> Iterator[Document]:  # type: ignore[override]
        return iter(self.documents)

    def __len__(self) -> int:
        return len(self.documents)

    def by_id(self) -> dict[str, Document]:
        return {d.document_id: d for d in self.documents}

    def stats(self) -> dict[str, int]:
        return {
            "documents": len(self.documents),
            "spans": sum(len(d.spans) for d in self.documents),
            "relations": sum(len(d.relations) for d in self.documents),
        }

    def labels(self) -> dict[str, dict[str, int]]:
        spans: dict[str, int] = {}
        rels: dict[str, int] = {}
        for d in self.documents:
            for s in d.spans:
                spans[s.label] = spans.get(s.label, 0) + 1
            for r in d.relations:
                rels[r.label] = rels.get(r.label, 0) + 1
        return {"spans": dict(sorted(spans.items())), "relations": dict(sorted(rels.items()))}

    def canonical_sha256(self) -> str:
        docs = sorted((d.canonical() for d in self.documents), key=lambda c: c["document_id"])
        return hashlib.sha256(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    # --- JSON Lines persistence
    def to_jsonl(self, path: str) -> None:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            for d in sorted(self.documents, key=lambda d: d.document_id):
                fh.write(d.model_dump_json(exclude_none=True) + "\n")

    @classmethod
    def from_jsonl(cls, path: str) -> Corpus:
        docs = []
        with open(path, encoding="utf-8", newline="") as fh:
            for line in fh:
                line = line.rstrip("\n")
                if line:
                    docs.append(Document.model_validate_json(line))
        return cls(documents=docs)

    @classmethod
    def of(cls, docs: Iterable[Document]) -> Corpus:
        return cls(documents=list(docs))


# ---------------------------------------------------------------------------
# Issues and statuses
# ---------------------------------------------------------------------------


class IssueCode(str, Enum):
    # reading / structural
    PARSE_ERROR = "PARSE_ERROR"
    MISSING_PAIR_FILE = "MISSING_PAIR_FILE"
    INVALID_OFFSET = "INVALID_OFFSET"
    SPAN_TEXT_MISMATCH = "SPAN_TEXT_MISMATCH"
    DUPLICATE_ID = "DUPLICATE_ID"
    DANGLING_RELATION = "DANGLING_RELATION"
    UNKNOWN_LABEL = "UNKNOWN_LABEL"
    UNSUPPORTED_STRUCTURE = "UNSUPPORTED_STRUCTURE"
    MULTIPLE_ANNOTATIONS = "MULTIPLE_ANNOTATIONS"
    DUPLICATE_DOCUMENT_ID = "DUPLICATE_DOCUMENT_ID"
    TEXT_NORMALIZED = "TEXT_NORMALIZED"  # the target format cannot keep the exact text (e.g. CoNLL tokens)
    # mapping
    MAPPING_INVALID = "MAPPING_INVALID"
    MAPPING_PENDING_REVIEW = "MAPPING_PENDING_REVIEW"
    MAPPING_MERGE = "MAPPING_MERGE"
    MAPPING_TYPE_CONSTRAINT = "MAPPING_TYPE_CONSTRAINT"
    MAPPING_DEPENDENT_RELATION = "MAPPING_DEPENDENT_RELATION"
    SCHEMA_CHANGED = "SCHEMA_CHANGED"
    LLM_SUGGESTION_INVALID = "LLM_SUGGESTION_INVALID"
    # verification
    DOCUMENT_MISSING = "DOCUMENT_MISSING"
    DOCUMENT_UNEXPECTED = "DOCUMENT_UNEXPECTED"
    DOCUMENT_MATCH_AMBIGUOUS = "DOCUMENT_MATCH_AMBIGUOUS"
    TEXT_CHANGED = "TEXT_CHANGED"
    SPAN_MISSING = "SPAN_MISSING"
    SPAN_UNEXPECTED = "SPAN_UNEXPECTED"
    SPAN_LABEL_CHANGED = "SPAN_LABEL_CHANGED"
    SPAN_BOUNDARY_CHANGED = "SPAN_BOUNDARY_CHANGED"
    SPAN_ATTRIBUTE_CHANGED = "SPAN_ATTRIBUTE_CHANGED"
    SPAN_MATCH_AMBIGUOUS = "SPAN_MATCH_AMBIGUOUS"
    RELATION_MISSING = "RELATION_MISSING"
    RELATION_UNEXPECTED = "RELATION_UNEXPECTED"
    RELATION_DIRECTION_CHANGED = "RELATION_DIRECTION_CHANGED"
    RELATION_ENDPOINT_MISMATCH = "RELATION_ENDPOINT_MISMATCH"
    RELATION_ENDPOINT_MISSING = "RELATION_ENDPOINT_MISSING"
    RELATION_LABEL_CHANGED = "RELATION_LABEL_CHANGED"
    RELATION_ATTRIBUTE_CHANGED = "RELATION_ATTRIBUTE_CHANGED"
    RELATION_MATCH_AMBIGUOUS = "RELATION_MATCH_AMBIGUOUS"


Severity = Literal["blocking", "error", "warning", "info"]
Stage = Literal["read_source", "schema", "mapping", "write", "readback", "post_import", "diff", "assist"]


class Issue(BaseModel):
    code: IssueCode
    severity: Severity
    stage: Stage
    message: str
    document_id: str | None = None
    path: str | None = None  # e.g. "doc_017/relations/R1"
    expected: Any = None
    observed: Any = None
    origin: SourceRef | None = None
    status: Literal["open", "approved", "excluded"] = "open"

    @property
    def is_blocking(self) -> bool:
        return self.severity == "blocking" and self.status == "open"


class AnnotationStatus(str, Enum):
    PRESERVED = "preserved"
    APPROVED_CHANGE = "approved_change"
    BLOCKED = "blocked"
    UNEXPECTED_DIFFERENCE = "unexpected_difference"
    AMBIGUOUS = "ambiguous"
    NOT_VERIFIED_AFTER_IMPORT = "not_verified_after_import"


class ReadResult(BaseModel):
    corpus: Corpus
    issues: list[Issue] = Field(default_factory=list)


class WriteResult(BaseModel):
    files: list[str] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    id_map: dict[str, str] = Field(default_factory=dict)  # document_id -> target-side identifier

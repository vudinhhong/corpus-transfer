"""Annotation schemas (label sets and structural constraints)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

from .model import Corpus


class SpanType(BaseModel):
    name: str
    attributes: dict[str, list[str] | None] = Field(default_factory=dict)  # name -> allowed values (None = free/binary)
    description: str | None = None


class RelationType(BaseModel):
    name: str
    source_types: list[str] | None = None  # None = unconstrained
    target_types: list[str] | None = None
    roles: tuple[str, str] = ("Arg1", "Arg2")
    attributes: dict[str, list[str] | None] = Field(default_factory=dict)
    description: str | None = None
    #: Observed argument patterns (from corpus inference).  Informational only;
    #: never used as a constraint.
    observed_patterns: list[tuple[str, str]] = Field(default_factory=list)


class Schema(BaseModel):
    format: str
    span_types: dict[str, SpanType] = Field(default_factory=dict)
    relation_types: dict[str, RelationType] = Field(default_factory=dict)
    #: Tool-specific details (e.g. Label Studio control names).
    controls: dict[str, Any] = Field(default_factory=dict)
    inferred: bool = False
    source_path: str | None = None

    def sha256(self) -> str:
        data = self.model_dump(mode="json", exclude={"source_path"})
        for rt in data["relation_types"].values():
            rt.pop("observed_patterns", None)
        return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def has_span(self, label: str) -> bool:
        return label in self.span_types

    def has_relation(self, label: str) -> bool:
        return label in self.relation_types

    @classmethod
    def infer(cls, corpus: Corpus, fmt: str) -> Schema:
        """Build a schema from labels occurring in a corpus (to be confirmed by the user)."""
        spans: dict[str, SpanType] = {}
        rels: dict[str, RelationType] = {}
        for doc in corpus:
            idx = doc.span_index()
            for s in doc.spans:
                st = spans.setdefault(s.label, SpanType(name=s.label))
                for a, v in s.attributes.items():
                    if isinstance(v, bool):
                        st.attributes.setdefault(a, None)
                    else:
                        vals = st.attributes.setdefault(a, [])
                        if vals is not None and str(v) not in vals:
                            vals.append(str(v))
            for r in doc.relations:
                rt = rels.setdefault(r.label, RelationType(name=r.label, roles=r.roles))
                a, b = idx.get(r.source), idx.get(r.target)
                if a and b and (a.label, b.label) not in rt.observed_patterns:
                    rt.observed_patterns.append((a.label, b.label))
        return cls(format=fmt, span_types=spans, relation_types=rels, inferred=True)

    def merge_observed(self, corpus: Corpus) -> list[str]:
        """Return labels used in ``corpus`` but not declared in this schema."""
        lab = corpus.labels()
        missing = [f"span:{x}" for x in lab["spans"] if x not in self.span_types]
        missing += [f"relation:{x}" for x in lab["relations"] if x not in self.relation_types]
        return missing

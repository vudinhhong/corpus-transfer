"""Declarative, versioned schema mapping."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

SpanAction = Literal["rename", "drop", "manual_review"]
RelationAction = Literal["rename", "rename_and_swap", "drop", "manual_review"]
InstanceAction = Literal["rename", "rename_and_swap", "drop", "keep"]
FORMAT_VERSION = 1


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SpanRule(_Strict):
    source_label: str
    action: SpanAction
    target_label: str | None = None
    #: when a dropped span has relations: True drops them too (recorded as
    #: approved changes), False blocks until each relation is decided.
    cascade_relations: bool = True
    note: str | None = None

    @model_validator(mode="after")
    def _target(self) -> SpanRule:
        if self.action == "rename" and not self.target_label:
            raise ValueError(f"rule for {self.source_label!r}: action 'rename' needs target_label")
        return self


class RelationRule(_Strict):
    source_label: str
    action: RelationAction
    target_label: str | None = None
    #: optional argument-type constraint for the target relation, checked after
    #: mapping (useful when the target tool does not store such constraints).
    expect_arg_types: dict[Literal["source", "target"], list[str]] | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _target(self) -> RelationRule:
        if self.action in ("rename", "rename_and_swap") and not self.target_label:
            raise ValueError(f"rule for {self.source_label!r}: action {self.action!r} needs target_label")
        return self


class AttributeRule(_Strict):
    source_attribute: str
    action: Literal["rename", "drop"]
    target_attribute: str | None = None
    value_map: dict[str, str] | None = None


class InstanceDecision(_Strict):
    """Decision for a single annotation, e.g. ``doc_042/relations/R7``."""

    path: str
    action: InstanceAction
    target_label: str | None = None
    reason: str | None = None
    by: str | None = None


class AcceptedIssue(_Strict):
    """Explicit acceptance of a source-side issue (e.g. an unsupported event line
    that may be lost).  ``locator``/``document_id`` = None means "all"."""

    code: str
    document_id: str | None = None
    locator: str | None = None
    reason: str
    by: str | None = None

    def matches(self, issue) -> bool:  # issue: core.model.Issue
        if issue.code.value != self.code:
            return False
        if self.document_id is not None and issue.document_id != self.document_id:
            return False
        if self.locator is not None and (issue.origin is None or issue.origin.locator != self.locator):
            return False
        return True


class SchemaRef(_Strict):
    format: str | None = None
    sha256: str | None = None


class LlmProvenance(_Strict):
    used: bool = False
    model: str | None = None
    prompt_version: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)


class Provenance(_Strict):
    approved_by: str | None = None
    approved_at: str | None = None
    llm: LlmProvenance = Field(default_factory=LlmProvenance)


class Mapping(_Strict):
    format_version: int = FORMAT_VERSION
    source_schema: SchemaRef = Field(default_factory=SchemaRef)
    target_schema: SchemaRef = Field(default_factory=SchemaRef)
    span_rules: list[SpanRule] = Field(default_factory=list)
    relation_rules: list[RelationRule] = Field(default_factory=list)
    attribute_rules: list[AttributeRule] = Field(default_factory=list)
    instance_decisions: list[InstanceDecision] = Field(default_factory=list)
    #: documents excluded from this release, with a reason (document_id -> reason)
    excluded_documents: dict[str, str] = Field(default_factory=dict)
    accepted_source_issues: list[AcceptedIssue] = Field(default_factory=list)
    provenance: Provenance = Field(default_factory=Provenance)
    _index: dict | None = PrivateAttr(default=None)

    # also accept the short form ``"version": 1``
    @model_validator(mode="before")
    @classmethod
    def _compat(cls, data: Any) -> Any:
        if isinstance(data, dict) and "version" in data and "format_version" not in data:
            data = dict(data)
            data["format_version"] = data.pop("version")
        return data

    @model_validator(mode="after")
    def _check(self) -> Mapping:
        if self.format_version != FORMAT_VERSION:
            raise ValueError(f"unsupported mapping format_version {self.format_version}")
        for kind, rules in (("span", self.span_rules), ("relation", self.relation_rules)):
            seen: set[str] = set()
            for r in rules:
                if r.source_label in seen:
                    raise ValueError(f"two {kind} rules for source label {r.source_label!r}")
                seen.add(r.source_label)
        paths = [d.path for d in self.instance_decisions]
        if len(paths) != len(set(paths)):
            raise ValueError("two instance decisions for the same path")
        return self

    def sha256(self) -> str:
        data = self.model_dump(mode="json", exclude={"provenance"})
        return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    @classmethod
    def load(cls, path: str | Path) -> Mapping:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(self.model_dump_json(indent=2, exclude_none=True), encoding="utf-8")

    def _idx(self) -> dict:
        # rebuilt when the rule lists are replaced (identity check), e.g. by the web UI
        key = (id(self.span_rules), id(self.relation_rules), id(self.instance_decisions),
               len(self.span_rules), len(self.relation_rules), len(self.instance_decisions))
        if self._index is None or self._index["key"] != key:
            self._index = {"key": key, "span": {r.source_label: r for r in self.span_rules},
                           "relation": {r.source_label: r for r in self.relation_rules},
                           "decision": {d.path: d for d in self.instance_decisions}}
        return self._index

    def span_rule(self, label: str) -> SpanRule | None:
        return self._idx()["span"].get(label)

    def relation_rule(self, label: str) -> RelationRule | None:
        return self._idx()["relation"].get(label)

    def decision(self, path: str) -> InstanceDecision | None:
        return self._idx()["decision"].get(path)


def mapping_json_schema() -> dict[str, Any]:
    return Mapping.model_json_schema()

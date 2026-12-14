"""Validate and apply an approved mapping.

Precedence: instance decision -> label rule -> pending review.
The result is the *expected* target corpus in internal form plus the list of
intended changes.  Verification later compares against this expected corpus,
so an approved argument swap is not reported as an error while an unplanned
swap is.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, Field

from ..model import Corpus, Document, Issue, IssueCode, Relation, Span
from ..schema import Schema
from .spec import Mapping, RelationRule, SpanRule

ChangeKind = Literal[
    "span_renamed", "span_dropped", "relation_renamed", "relation_swapped", "relation_dropped",
    "relation_dropped_dependent", "document_excluded", "attribute_renamed", "attribute_dropped", "attribute_value_mapped",
]


class Change(BaseModel):
    kind: ChangeKind
    document_id: str
    path: str
    before: dict | None = None
    after: dict | None = None
    rule: str


class ApplyResult(BaseModel):
    expected: Corpus
    changes: list[Change] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    blocked: dict[str, str] = Field(default_factory=dict)  # path -> reason

    @property
    def blocking(self) -> list[Issue]:
        return [i for i in self.issues if i.is_blocking]


def validate_mapping(mapping: Mapping, source: Schema | None, target: Schema | None,
                     corpus: Corpus | None = None) -> list[Issue]:
    issues: list[Issue] = []

    def bad(msg: str, sev: str = "blocking", code: IssueCode = IssueCode.MAPPING_INVALID, **kw) -> None:
        issues.append(Issue(code=code, severity=sev, stage="mapping", message=msg, **kw))  # type: ignore[arg-type]

    if source is not None and mapping.source_schema.sha256 and mapping.source_schema.sha256 != source.sha256():
        bad("source schema changed since the mapping was approved; re-confirm the affected rules",
            code=IssueCode.SCHEMA_CHANGED, expected=mapping.source_schema.sha256, observed=source.sha256())
    if target is not None and mapping.target_schema.sha256 and mapping.target_schema.sha256 != target.sha256():
        bad("target schema changed since the mapping was approved; re-confirm the affected rules",
            code=IssueCode.SCHEMA_CHANGED, expected=mapping.target_schema.sha256, observed=target.sha256())
    open_vocab = target is None or bool(target.controls.get("open_vocabulary"))
    if not open_vocab:
        for r in mapping.span_rules:
            if r.target_label and not target.has_span(r.target_label):  # type: ignore[union-attr]
                bad(f"span rule {r.source_label!r} -> {r.target_label!r}: target label not in target schema",
                    path=f"span_rules/{r.source_label}", observed=r.target_label)
        for r in mapping.relation_rules:
            if r.target_label and not target.has_relation(r.target_label):  # type: ignore[union-attr]
                bad(f"relation rule {r.source_label!r} -> {r.target_label!r}: target label not in target schema",
                    path=f"relation_rules/{r.source_label}", observed=r.target_label)
    if source is not None and not source.inferred:
        for r in mapping.span_rules:
            if not source.has_span(r.source_label):
                bad(f"span rule for unknown source label {r.source_label!r}", sev="warning",
                    code=IssueCode.UNKNOWN_LABEL, path=f"span_rules/{r.source_label}")
        for r in mapping.relation_rules:
            if not source.has_relation(r.source_label):
                bad(f"relation rule for unknown source label {r.source_label!r}", sev="warning",
                    code=IssueCode.UNKNOWN_LABEL, path=f"relation_rules/{r.source_label}")
    for kind, rules in (("span", mapping.span_rules), ("relation", mapping.relation_rules)):
        merged: dict[str, list[str]] = defaultdict(list)
        for r in rules:
            if r.target_label and r.action != "drop":
                merged[r.target_label].append(r.source_label)
        for tgt, srcs in merged.items():
            if len(srcs) > 1:
                bad(f"{kind} labels {', '.join(srcs)} are merged into {tgt!r}", sev="info",
                    code=IssueCode.MAPPING_MERGE, observed=srcs, expected=tgt)
    if corpus is not None:
        lab = corpus.labels()
        for x, n in lab["spans"].items():
            if mapping.span_rule(x) is None:
                bad(f"no rule for span label {x!r} ({n} occurrences)", code=IssueCode.MAPPING_PENDING_REVIEW,
                    path=f"span_rules/{x}", observed=n)
        for x, n in lab["relations"].items():
            if mapping.relation_rule(x) is None:
                bad(f"no rule for relation label {x!r} ({n} occurrences)", code=IssueCode.MAPPING_PENDING_REVIEW,
                    path=f"relation_rules/{x}", observed=n)
    return issues


def apply_mapping(corpus: Corpus, mapping: Mapping, source: Schema | None = None,
                  target: Schema | None = None) -> ApplyResult:
    res = ApplyResult(expected=Corpus())
    res.issues.extend(i for i in validate_mapping(mapping, source, target) if i.code != IssueCode.MAPPING_PENDING_REVIEW)
    used_decisions: set[str] = set()
    attr_rules = {a.source_attribute: a for a in mapping.attribute_rules}
    for doc in corpus:
        if doc.document_id in mapping.excluded_documents:
            res.changes.append(Change(kind="document_excluded", document_id=doc.document_id, path=doc.document_id,
                                      rule=f"excluded_documents[{doc.document_id}]",
                                      before={"spans": len(doc.spans), "relations": len(doc.relations),
                                              "reason": mapping.excluded_documents[doc.document_id]}))
            continue
        res.expected.documents.append(_apply_doc(doc, mapping, target, attr_rules, used_decisions, res))
    known = {f"{d.document_id}/spans/{s.id}" for d in corpus for s in d.spans}
    known |= {f"{d.document_id}/relations/{r.id}" for d in corpus for r in d.relations}
    for dec in mapping.instance_decisions:
        if dec.path not in known:
            res.issues.append(Issue(code=IssueCode.MAPPING_INVALID, severity="warning", stage="mapping", path=dec.path,
                                    message="instance decision refers to an annotation that does not exist"))
    return res


def _apply_doc(doc: Document, mapping: Mapping, target: Schema | None, attr_rules, used: set[str],
               res: ApplyResult) -> Document:
    out = Document(document_id=doc.document_id, text=doc.text, meta=dict(doc.meta))
    did = doc.document_id
    span_fate: dict[str, tuple[str, SpanRule | None]] = {}  # id -> ("kept"|"dropped"|"blocked", rule)
    new_label: dict[str, str] = {}

    def block(path: str, reason: str, code: IssueCode = IssueCode.MAPPING_PENDING_REVIEW, **kw) -> None:
        res.blocked[path] = reason
        res.issues.append(Issue(code=code, severity="blocking", stage="mapping", document_id=did, path=path,
                                message=reason, **kw))

    for s in doc.spans:
        path = f"{did}/spans/{s.id}"
        dec = mapping.decision(path)
        rule = mapping.span_rule(s.label)
        if dec is not None:
            used.add(path)
            action, tlabel, src = dec.action, dec.target_label or s.label, f"instance_decisions[{path}]"
            if action == "rename_and_swap":
                block(path, "rename_and_swap is not valid for a span", code=IssueCode.MAPPING_INVALID)
                span_fate[s.id] = ("blocked", None)
                continue
        elif rule is not None:
            action, tlabel, src = rule.action, rule.target_label or s.label, f"span_rules[{s.label}]"
        else:
            block(path, f"no mapping rule for span label {s.label!r}", observed=s.label)
            span_fate[s.id] = ("blocked", None)
            continue
        if action == "manual_review":
            block(path, f"span label {s.label!r} awaits manual review", observed=s.label)
            span_fate[s.id] = ("blocked", rule)
            continue
        if action == "drop":
            span_fate[s.id] = ("dropped", rule)
            res.changes.append(Change(kind="span_dropped", document_id=did, path=path, rule=src,
                                      before={"label": s.label, "segments": [list(x) for x in s.segments]}))
            continue
        if target is not None and not target.controls.get("open_vocabulary") and not target.has_span(tlabel):
            block(path, f"target label {tlabel!r} not in target schema", code=IssueCode.UNKNOWN_LABEL, observed=tlabel)
            span_fate[s.id] = ("blocked", rule)
            continue
        attrs = {}
        for a, v in s.attributes.items():
            ar = attr_rules.get(a)
            if ar is None:
                attrs[a] = v
            elif ar.action == "drop":
                res.changes.append(Change(kind="attribute_dropped", document_id=did, path=f"{path}/attributes/{a}",
                                          rule=f"attribute_rules[{a}]", before={a: v}))
            else:
                name = ar.target_attribute or a
                nv = ar.value_map.get(str(v), v) if ar.value_map and not isinstance(v, (bool, list)) else v
                attrs[name] = nv
                if name != a:
                    res.changes.append(Change(kind="attribute_renamed", document_id=did, path=f"{path}/attributes/{a}",
                                              rule=f"attribute_rules[{a}]", before={a: v}, after={name: nv}))
                elif nv != v:
                    res.changes.append(Change(kind="attribute_value_mapped", document_id=did,
                                              path=f"{path}/attributes/{a}", rule=f"attribute_rules[{a}]",
                                              before={a: v}, after={name: nv}))
        out.spans.append(Span(id=s.id, label=tlabel, segments=list(s.segments), attributes=attrs, origin=s.origin))
        span_fate[s.id] = ("kept", rule)
        new_label[s.id] = tlabel
        if tlabel != s.label:
            res.changes.append(Change(kind="span_renamed", document_id=did, path=path, rule=src,
                                      before={"label": s.label}, after={"label": tlabel}))

    for r in doc.relations:
        path = f"{did}/relations/{r.id}"
        dec = mapping.decision(path)
        rule: RelationRule | None = mapping.relation_rule(r.label)
        if dec is not None:
            used.add(path)
            action = dec.action
            tlabel = dec.target_label or (rule.target_label if rule and rule.target_label else r.label)
            src = f"instance_decisions[{path}]"
        elif rule is not None:
            action, tlabel, src = rule.action, rule.target_label or r.label, f"relation_rules[{r.label}]"
        else:
            action, tlabel, src = "pending", r.label, ""
        if action == "drop":
            res.changes.append(Change(kind="relation_dropped", document_id=did, path=path, rule=src,
                                      before={"label": r.label, "source": r.source, "target": r.target}))
            continue
        fates = [span_fate.get(x, ("missing", None)) for x in (r.source, r.target)]
        if any(f[0] in ("blocked", "missing") for f in fates):
            reason = "endpoint span is blocked" if all(f[0] != "missing" for f in fates) else "endpoint span missing"
            block(path, f"relation {r.id}: {reason}", code=IssueCode.MAPPING_DEPENDENT_RELATION)
            continue
        if any(f[0] == "dropped" for f in fates):
            cascade = all(f[1] is None or f[1].cascade_relations for f in fates if f[0] == "dropped")
            if cascade:
                res.changes.append(Change(kind="relation_dropped_dependent", document_id=did, path=path,
                                          rule="cascade from dropped span",
                                          before={"label": r.label, "source": r.source, "target": r.target}))
            else:
                block(path, f"relation {r.id} depends on a dropped span; decide whether to drop it",
                      code=IssueCode.MAPPING_DEPENDENT_RELATION)
            continue
        if action == "pending":
            block(path, f"no mapping rule for relation label {r.label!r}", observed=r.label)
            continue
        if action == "manual_review":
            block(path, f"relation label {r.label!r} awaits manual review", observed=r.label)
            continue
        if action == "keep":
            tlabel = r.label
        swap = action == "rename_and_swap"
        s_id, t_id = (r.target, r.source) if swap else (r.source, r.target)
        if target is not None and not target.controls.get("open_vocabulary") and not target.has_relation(tlabel):
            block(path, f"target relation label {tlabel!r} not in target schema", code=IssueCode.UNKNOWN_LABEL)
            continue
        if dec is None:
            violation = _type_violation(tlabel, new_label[s_id], new_label[t_id], rule, target)
            if violation:
                block(path, f"relation {r.id} -> {tlabel}: {violation}", code=IssueCode.MAPPING_TYPE_CONSTRAINT,
                      observed={"source": new_label[s_id], "target": new_label[t_id]})
                continue
        roles = (r.roles[1], r.roles[0]) if swap else r.roles
        if target is not None and tlabel in target.relation_types and target.relation_types[tlabel].roles:
            roles = target.relation_types[tlabel].roles
        out.relations.append(Relation(id=r.id, label=tlabel, source=s_id, target=t_id, roles=roles,
                                      attributes=dict(r.attributes), origin=r.origin))
        if swap:
            res.changes.append(Change(kind="relation_swapped", document_id=did, path=path, rule=src,
                                      before={"label": r.label, "source": r.source, "target": r.target},
                                      after={"label": tlabel, "source": s_id, "target": t_id}))
        elif tlabel != r.label:
            res.changes.append(Change(kind="relation_renamed", document_id=did, path=path, rule=src,
                                      before={"label": r.label}, after={"label": tlabel}))
    return out


def _type_violation(label: str, src_label: str, tgt_label: str, rule: RelationRule | None,
                    target: Schema | None) -> str | None:
    allowed_s = allowed_t = None
    if target is not None and label in target.relation_types:
        rt = target.relation_types[label]
        allowed_s, allowed_t = rt.source_types, rt.target_types
    if rule is not None and rule.expect_arg_types:
        allowed_s = rule.expect_arg_types.get("source", allowed_s)
        allowed_t = rule.expect_arg_types.get("target", allowed_t)
    problems = []
    if allowed_s is not None and src_label not in allowed_s:
        problems.append(f"source type {src_label!r} not in {allowed_s}")
    if allowed_t is not None and tgt_label not in allowed_t:
        problems.append(f"target type {tgt_label!r} not in {allowed_t}")
    return "; ".join(problems) or None

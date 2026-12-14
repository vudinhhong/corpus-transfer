from __future__ import annotations

import difflib
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..mapping.apply import Change
from ..model import Corpus, Document, Issue, IssueCode, Relation, Span, Stage

Status = Literal["preserved", "approved_change", "blocked", "unexpected_difference", "ambiguous", "not_compared"]


class AnnotationOutcome(BaseModel):
    path: str
    document_id: str
    kind: Literal["span", "relation"]
    status: Status
    label: str | None = None
    codes: list[str] = Field(default_factory=list)


class DocumentOutcome(BaseModel):
    document_id: str
    observed_id: str | None = None
    matched_by: str | None = None
    status: Literal["identical", "differences", "text_changed", "missing", "unexpected", "ambiguous"]


class VerifyResult(BaseModel):
    stage: Stage
    issues: list[Issue] = Field(default_factory=list)
    annotations: list[AnnotationOutcome] = Field(default_factory=list)
    documents: list[DocumentOutcome] = Field(default_factory=list)

    def status_counts(self) -> dict[str, int]:
        return dict(Counter(a.status for a in self.annotations))

    def code_counts(self) -> dict[str, int]:
        return dict(Counter(i.code.value for i in self.issues))

    @property
    def ok(self) -> bool:
        return not any(i.severity in ("blocking", "error") for i in self.issues)


# ---------------------------------------------------------------------------


def verify(expected: Corpus, observed: Corpus, stage: Stage = "post_import", changes: Iterable[Change] = (),
           id_map: dict[str, str] | None = None, blocked: dict[str, str] | None = None,
           compare_attributes: bool | list[str] = True) -> VerifyResult:
    res = VerifyResult(stage=stage)
    changed_paths: dict[str, list[Change]] = defaultdict(list)
    for c in changes:
        changed_paths[c.path].append(c)
        if "/attributes/" in c.path:  # index attribute changes by their span: O(1) lookup later
            changed_paths[c.path.split("/attributes/", 1)[0] + "/attributes"].append(c)
    for c in (x for v in changed_paths.values() for x in v):
        if c.kind in ("span_dropped", "relation_dropped", "relation_dropped_dependent"):
            res.annotations.append(AnnotationOutcome(path=c.path, document_id=c.document_id,
                                                     kind="span" if "/spans/" in c.path else "relation",
                                                     status="approved_change", label=(c.before or {}).get("label"),
                                                     codes=[c.kind]))
    for path, _reason in (blocked or {}).items():
        res.annotations.append(AnnotationOutcome(path=path, document_id=path.split("/")[0],
                                                 kind="span" if "/spans/" in path else "relation", status="blocked",
                                                 codes=["blocked"]))
    pairs = _match_documents(expected, observed, id_map or {}, res, stage)
    for exp, obs, how in pairs:
        _compare_document(exp, obs, how, res, stage, changed_paths, compare_attributes)
    return res


# --- documents


def _match_documents(expected: Corpus, observed: Corpus, id_map: dict[str, str], res: VerifyResult,
                     stage: Stage) -> list[tuple[Document, Document, str]]:
    exp_by_id = {d.document_id: d for d in expected}
    obs_ids = Counter(d.document_id for d in observed)
    reverse_map = defaultdict(list)
    for doc_id, ext in id_map.items():
        reverse_map[ext].append(doc_id)
        reverse_map[ext.rsplit(".", 1)[0]].append(doc_id)
    exp_hash = defaultdict(list)
    for d in expected:
        exp_hash[d.text_sha256].append(d.document_id)
    taken: set[str] = set()
    pairs: list[tuple[Document, Document, str]] = []
    deferred: list[Document] = []
    for o in observed:
        if obs_ids[o.document_id] > 1:
            res.issues.append(Issue(code=IssueCode.DOCUMENT_MATCH_AMBIGUOUS, severity="error", stage=stage,
                                    document_id=o.document_id,
                                    message=f"observed corpus contains document id {o.document_id!r} more than once"))
            res.documents.append(DocumentOutcome(document_id=o.document_id, status="ambiguous"))
            continue
        cand = None
        how = ""
        if o.document_id in exp_by_id and o.document_id not in taken:
            cand, how = o.document_id, "document_id"
        elif len(reverse_map.get(o.document_id, [])) == 1 and reverse_map[o.document_id][0] not in taken:
            cand, how = reverse_map[o.document_id][0], "run id table"
        if cand:
            taken.add(cand)
            pairs.append((exp_by_id[cand], o, how))
        else:
            deferred.append(o)
    obs_hash = Counter(o.text_sha256 for o in deferred)
    for o in deferred:
        ids = [x for x in exp_hash.get(o.text_sha256, []) if x not in taken]
        all_ids = exp_hash.get(o.text_sha256, [])
        if len(all_ids) == 1 and ids and obs_hash[o.text_sha256] == 1:
            taken.add(ids[0])
            pairs.append((exp_by_id[ids[0]], o, "text hash"))
        elif len(all_ids) > 1 or (all_ids and obs_hash[o.text_sha256] > 1):
            res.issues.append(Issue(code=IssueCode.DOCUMENT_MATCH_AMBIGUOUS, severity="error", stage=stage,
                                    document_id=o.document_id, observed=o.document_id, expected=all_ids,
                                    message=f"observed document {o.document_id!r} has no usable id and its text "
                                    f"matches {len(all_ids)} expected and {obs_hash[o.text_sha256]} observed "
                                    "documents; not compared"))
            res.documents.append(DocumentOutcome(document_id=o.document_id, status="ambiguous"))
        else:
            res.issues.append(Issue(code=IssueCode.DOCUMENT_UNEXPECTED, severity="error", stage=stage,
                                    document_id=o.document_id,
                                    message=f"observed document {o.document_id!r} matches no expected document"))
            res.documents.append(DocumentOutcome(document_id=o.document_id, status="unexpected"))
    for d in expected:
        if d.document_id not in taken:
            ambiguous = any(i.code == IssueCode.DOCUMENT_MATCH_AMBIGUOUS and isinstance(i.expected, list)
                            and d.document_id in i.expected for i in res.issues)
            if not ambiguous:
                res.issues.append(Issue(code=IssueCode.DOCUMENT_MISSING, severity="error", stage=stage,
                                        document_id=d.document_id, path=d.document_id,
                                        message=f"document {d.document_id!r} not found in observed corpus"))
            res.documents.append(DocumentOutcome(document_id=d.document_id,
                                                 status="ambiguous" if ambiguous else "missing"))
            for s in d.spans:
                res.annotations.append(AnnotationOutcome(path=f"{d.document_id}/spans/{s.id}", document_id=d.document_id,
                                                         kind="span", label=s.label,
                                                         status="ambiguous" if ambiguous else "unexpected_difference",
                                                         codes=["DOCUMENT_MISSING"] if not ambiguous else []))
            for r in d.relations:
                res.annotations.append(AnnotationOutcome(path=f"{d.document_id}/relations/{r.id}",
                                                         document_id=d.document_id, kind="relation", label=r.label,
                                                         status="ambiguous" if ambiguous else "unexpected_difference"))
    return pairs


def _text_diff(a: str, b: str) -> dict[str, Any]:
    i = next((k for k, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    info: dict[str, Any] = {"first_difference_at": i, "expected_length": len(a), "observed_length": len(b),
                            "expected_context": a[max(0, i - 15):i + 15], "observed_context": b[max(0, i - 15):i + 15]}
    if unicodedata.normalize("NFC", a) == unicodedata.normalize("NFC", b):
        info["hint"] = "texts differ only in Unicode normalisation (NFC/NFD)"
    elif a.replace("\r\n", "\n") == b.replace("\r\n", "\n"):
        info["hint"] = "texts differ only in line endings (CRLF/LF)"
    elif a.strip() == b.strip():
        info["hint"] = "texts differ only in leading/trailing whitespace"
    else:
        ops = [op for op in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes() if op[0] != "equal"]
        info["edits"] = len(ops)
    return info


# --- per document


def _span_view(doc: Document, s: Span) -> dict[str, Any]:
    return {"label": s.label, "segments": [list(x) for x in s.segments], "text": s.covered_text(doc.text)}


def _compare_document(exp: Document, obs: Document, how: str, res: VerifyResult, stage: Stage,
                      changed: dict[str, list[Change]], compare_attributes: bool | list[str]) -> None:
    did = exp.document_id
    out = DocumentOutcome(document_id=did, observed_id=obs.document_id, matched_by=how, status="identical")
    res.documents.append(out)
    if exp.text != obs.text:
        out.status = "text_changed"
        res.issues.append(Issue(code=IssueCode.TEXT_CHANGED, severity="error", stage=stage, document_id=did, path=did,
                                expected=exp.text_sha256, observed=_text_diff(exp.text, obs.text),
                                message="document text changed; spans and relations of this document were not "
                                "compared"))
        for s in exp.spans:
            res.annotations.append(AnnotationOutcome(path=f"{did}/spans/{s.id}", document_id=did, kind="span",
                                                     label=s.label, status="not_compared", codes=["TEXT_CHANGED"]))
        for r in exp.relations:
            res.annotations.append(AnnotationOutcome(path=f"{did}/relations/{r.id}", document_id=did, kind="relation",
                                                     label=r.label, status="not_compared", codes=["TEXT_CHANGED"]))
        return
    n_issues = len(res.issues)
    span_status: dict[str, tuple[Status, list[str]]] = {}

    def issue(code: IssueCode, msg: str, path: str | None, expected=None, observed=None, origin=None,
              severity: str = "error") -> None:
        res.issues.append(Issue(code=code, severity=severity, stage=stage, document_id=did, path=path,  # type: ignore[arg-type]
                                expected=expected, observed=observed, origin=origin, message=msg))

    # ---- spans: exact multiset matching on (label, segments)
    e_by_key: dict[Any, list[Span]] = defaultdict(list)
    o_by_key: dict[Any, list[Span]] = defaultdict(list)
    for s in exp.spans:
        e_by_key[s.key].append(s)
    for s in obs.spans:
        o_by_key[s.key].append(s)
    obs_class: dict[str, Any] = {}  # observed span id -> expected class (key)
    exp_class: dict[str, Any] = {s.id: s.key for s in exp.spans}
    dup_classes = {k for k, v in e_by_key.items() if len(v) > 1}
    e_left: list[Span] = []
    o_left: list[Span] = []
    for key in set(e_by_key) | set(o_by_key):
        es, os_ = e_by_key.get(key, []), o_by_key.get(key, [])
        for e, o in zip(es, os_, strict=False):
            obs_class[o.id] = key
            codes = _compare_attrs(exp, e, o, compare_attributes, issue)
            span_status[e.id] = ("unexpected_difference" if codes else "preserved", codes)
        e_left += es[len(os_):]
        o_left += os_[len(es):]
    # ---- diagnose leftovers (unique pairings only)
    for code, pred in (
        (IssueCode.SPAN_LABEL_CHANGED, lambda e, o: e.segments == o.segments and e.label != o.label),
        (IssueCode.SPAN_BOUNDARY_CHANGED, lambda e, o: e.label == o.label and _overlaps(e, o)),
    ):
        for e, o in _unique_pairs(e_left, o_left, pred):
            e_left.remove(e)
            o_left.remove(o)
            obs_class[o.id] = e.key
            issue(code, f"{code.value.lower().replace('_', ' ')}: expected {e.label} "
                        f"{_span_view(exp, e)['text']!r}, observed {o.label} {_span_view(obs, o)['text']!r}",
                  f"{did}/spans/{e.id}", _span_view(exp, e), _span_view(obs, o), o.origin)
            span_status[e.id] = ("unexpected_difference", [code.value])
    for e in e_left:
        issue(IssueCode.SPAN_MISSING, f"span {e.label} {_span_view(exp, e)['text']!r} missing",
              f"{did}/spans/{e.id}", _span_view(exp, e), None)
        span_status[e.id] = ("unexpected_difference", [IssueCode.SPAN_MISSING.value])
    for o in o_left:
        obs_class[o.id] = ("observed-only", o.id)
        issue(IssueCode.SPAN_UNEXPECTED, f"unexpected span {o.label} {_span_view(obs, o)['text']!r}",
              f"{did}/spans/observed:{o.origin.original_id if o.origin and o.origin.original_id else o.id}",
              None, _span_view(obs, o), o.origin)
    for s in exp.spans:
        st, codes = span_status[s.id]
        path = f"{did}/spans/{s.id}"
        if st == "preserved" and (any(c.kind == "span_renamed" for c in changed.get(path, []))
                                  or path + "/attributes" in changed):
            st = "approved_change"
        res.annotations.append(AnnotationOutcome(path=path, document_id=did, kind="span", label=s.label, status=st,
                                                 codes=codes))
    # ---- relations
    e_spans, o_spans = exp.span_index(), obs.span_index()
    missing_endpoints = {e.id for e in e_left}

    def ekey(r: Relation):
        return (r.label, exp_class.get(r.source, ("dangling", r.source)), exp_class.get(r.target, ("dangling", r.target)))

    def okey(r: Relation):
        return (r.label, obs_class.get(r.source, ("dangling", r.source)), obs_class.get(r.target, ("dangling", r.target)))

    er_by: dict[Any, list[Relation]] = defaultdict(list)
    or_by: dict[Any, list[Relation]] = defaultdict(list)
    for r in exp.relations:
        er_by[ekey(r)].append(r)
    for r in obs.relations:
        or_by[okey(r)].append(r)
    rel_status: dict[str, tuple[Status, list[str]]] = {}
    re_left: list[Relation] = []
    ro_left: list[Relation] = []
    for key in set(er_by) | set(or_by):
        es, os_ = er_by.get(key, []), or_by.get(key, [])
        for e, o in zip(es, os_, strict=False):
            codes = []
            if compare_attributes and (e.attributes or o.attributes) and _attrs_differ(e.attributes, o.attributes,
                                                                                       compare_attributes):
                codes = [IssueCode.RELATION_ATTRIBUTE_CHANGED.value]
                issue(IssueCode.RELATION_ATTRIBUTE_CHANGED, f"relation {e.label} attributes changed",
                      f"{did}/relations/{e.id}", e.attributes, o.attributes, o.origin)
            rel_status[e.id] = ("unexpected_difference" if codes else "preserved", codes)
        re_left += es[len(os_):]
        ro_left += os_[len(es):]

    def rview(doc: Document, idx: dict[str, Span], r: Relation) -> dict[str, Any]:
        def sv(sid: str):
            s = idx.get(sid)
            return {"label": s.label, "text": s.covered_text(doc.text), "segments": [list(x) for x in s.segments]} \
                if s else {"missing": sid}
        return {"label": r.label, "source": sv(r.source), "target": sv(r.target)}

    def touches_dup(r: Relation, cls_of) -> bool:
        return cls_of.get(r.source) in dup_classes or cls_of.get(r.target) in dup_classes

    diagnoses = (
        (IssueCode.RELATION_DIRECTION_CHANGED,
         lambda e, o: e.label == o.label and ekey(e)[1] == okey(o)[2] and ekey(e)[2] == okey(o)[1]),
        (IssueCode.RELATION_LABEL_CHANGED,
         lambda e, o: e.label != o.label and ekey(e)[1:] == okey(o)[1:]),
        (IssueCode.RELATION_ENDPOINT_MISMATCH,
         lambda e, o: e.label == o.label and ((ekey(e)[1] == okey(o)[1]) != (ekey(e)[2] == okey(o)[2]))),
    )
    for code, pred in diagnoses:
        for e, o in _unique_pairs(re_left, ro_left, pred):
            if touches_dup(e, exp_class) or touches_dup(o, obs_class):
                continue
            re_left.remove(e)
            ro_left.remove(o)
            ev, ov = rview(exp, e_spans, e), rview(obs, o_spans, o)
            if code == IssueCode.RELATION_ENDPOINT_MISMATCH:
                which = "source" if ekey(e)[1] != okey(o)[1] else "target"
                msg = (f"relation {e.label}: {which} expected {ev[which].get('text')!r}, "
                       f"observed {ov[which].get('text')!r}")
            elif code == IssueCode.RELATION_DIRECTION_CHANGED:
                msg = (f"relation {e.label} reversed: expected {ev['source'].get('text')!r} -> "
                       f"{ev['target'].get('text')!r}, observed {ov['source'].get('text')!r} -> "
                       f"{ov['target'].get('text')!r}")
            else:
                msg = f"relation label changed from {e.label} to {o.label}"
            issue(code, msg, f"{did}/relations/{e.id}", ev, ov, o.origin)
            rel_status[e.id] = ("unexpected_difference", [code.value])
    for e in re_left:
        ev = rview(exp, e_spans, e)
        if touches_dup(e, exp_class):
            issue(IssueCode.RELATION_MATCH_AMBIGUOUS, f"relation {e.label} involves identical duplicate spans and "
                  "could not be matched unambiguously", f"{did}/relations/{e.id}", ev, None, severity="warning")
            rel_status[e.id] = ("ambiguous", [IssueCode.RELATION_MATCH_AMBIGUOUS.value])
        elif e.source in missing_endpoints or e.target in missing_endpoints:
            issue(IssueCode.RELATION_ENDPOINT_MISSING, f"relation {e.label}: endpoint span missing in observed data",
                  f"{did}/relations/{e.id}", ev, None)
            rel_status[e.id] = ("unexpected_difference", [IssueCode.RELATION_ENDPOINT_MISSING.value])
        else:
            issue(IssueCode.RELATION_MISSING, f"relation {e.label} {ev['source'].get('text')!r} -> "
                  f"{ev['target'].get('text')!r} missing", f"{did}/relations/{e.id}", ev, None)
            rel_status[e.id] = ("unexpected_difference", [IssueCode.RELATION_MISSING.value])
    for o in ro_left:
        ov = rview(obs, o_spans, o)
        issue(IssueCode.RELATION_UNEXPECTED, f"unexpected relation {o.label} {ov['source'].get('text')!r} -> "
              f"{ov['target'].get('text')!r}", f"{did}/relations/observed:{o.id}", None, ov, o.origin)
    for r in exp.relations:
        st, codes = rel_status[r.id]
        path = f"{did}/relations/{r.id}"
        if st == "preserved" and any(c.kind in ("relation_renamed", "relation_swapped") for c in changed.get(path, [])):
            st = "approved_change"
        res.annotations.append(AnnotationOutcome(path=path, document_id=did, kind="relation", label=r.label, status=st,
                                                 codes=codes))
    if len(res.issues) > n_issues:
        out.status = "differences"


def _overlaps(a: Span, b: Span) -> bool:
    return a.start < b.end and b.start < a.end


def _unique_pairs(left: list, right: list, pred) -> list[tuple[Any, Any]]:
    """Pairs (l, r) where r is the only candidate for l and l the only candidate for r."""
    cand_l = {id(x): [y for y in right if pred(x, y)] for x in left}
    cand_r: dict[int, list] = defaultdict(list)
    for x in left:
        for y in cand_l[id(x)]:
            cand_r[id(y)].append(x)
    return [(x, cand_l[id(x)][0]) for x in left
            if len(cand_l[id(x)]) == 1 and len(cand_r[id(cand_l[id(x)][0])]) == 1]


def _attrs_differ(a: dict, b: dict, which: bool | list[str]) -> bool:
    keys = set(a) | set(b)
    if isinstance(which, list):
        keys &= set(which)

    def norm(v):
        return sorted(v) if isinstance(v, list) else v

    return any(norm(a.get(k)) != norm(b.get(k)) for k in keys)


def _compare_attrs(doc: Document, e: Span, o: Span, which: bool | list[str], issue) -> list[str]:
    if not which or not (e.attributes or o.attributes):
        return []
    if _attrs_differ(e.attributes, o.attributes, which):
        issue(IssueCode.SPAN_ATTRIBUTE_CHANGED, f"span {e.label} {e.covered_text(doc.text)!r}: attributes changed",
              f"{doc.document_id}/spans/{e.id}", e.attributes, o.attributes, o.origin)
        return [IssueCode.SPAN_ATTRIBUTE_CHANGED.value]
    return []

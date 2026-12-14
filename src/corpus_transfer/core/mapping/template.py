"""Deterministic mapping draft (no LLM): exact / case-insensitive / similar label matches."""

from __future__ import annotations

import difflib
import unicodedata

from ..model import Corpus
from ..schema import Schema
from .spec import Mapping, RelationRule, SchemaRef, SpanRule

# common NER abbreviations
_ALIASES = {
    "PER": "PERSON", "PERS": "PERSON", "ORG": "ORGANIZATION", "LOC": "LOCATION", "GPE": "LOCATION",
    "MISC": "MISCELLANEOUS", "DATE": "DATE", "TIME": "TIME",
}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).upper()
    return "".join(ch for ch in s if ch.isalnum())


def best_match(label: str, candidates: list[str], cutoff: float = 0.85) -> tuple[str | None, str]:
    if not candidates:
        return None, "no candidates"
    if label in candidates:
        return label, "exact"
    by_norm = {_norm(c): c for c in candidates}
    if _norm(label) in by_norm:
        return by_norm[_norm(label)], "case/punctuation-insensitive"
    alias = _ALIASES.get(_norm(label))
    if alias and alias in by_norm:
        return by_norm[alias], "abbreviation"
    close = difflib.get_close_matches(_norm(label), list(by_norm), n=1, cutoff=cutoff)
    if close:
        return by_norm[close[0]], "string similarity"
    return None, "no confident match"


def draft_mapping(corpus: Corpus, source: Schema, target: Schema) -> tuple[Mapping, list[dict]]:
    """Return a draft mapping and the reasoning per label.

    Exact matches become ``rename`` rules; anything else becomes
    ``manual_review`` with the candidate in ``note`` -- a human must approve.
    """
    labels = corpus.labels()
    span_labels = sorted(set(labels["spans"]) | set(source.span_types))
    rel_labels = sorted(set(labels["relations"]) | set(source.relation_types))
    notes: list[dict] = []
    m = Mapping(source_schema=SchemaRef(format=source.format, sha256=source.sha256()),
                target_schema=SchemaRef(format=target.format, sha256=target.sha256()))
    open_vocab = bool(target.controls.get("open_vocabulary"))
    for lab in span_labels:
        cand, why = (lab, "open target vocabulary") if open_vocab else best_match(lab, sorted(target.span_types))
        if cand and why in ("exact", "open target vocabulary"):
            m.span_rules.append(SpanRule(source_label=lab, action="rename", target_label=cand))
        else:
            m.span_rules.append(SpanRule(source_label=lab, action="manual_review",
                                         note=f"candidate: {cand} ({why})" if cand else why))
        notes.append({"kind": "span", "label": lab, "candidate": cand, "reason": why,
                      "count": labels["spans"].get(lab, 0)})
    for lab in rel_labels:
        cand, why = (lab, "open target vocabulary") if open_vocab else best_match(lab, sorted(target.relation_types))
        if cand and why in ("exact", "open target vocabulary"):
            m.relation_rules.append(RelationRule(source_label=lab, action="rename", target_label=cand))
        else:
            m.relation_rules.append(RelationRule(source_label=lab, action="manual_review",
                                                 note=f"candidate: {cand} ({why})" if cand else why))
        notes.append({"kind": "relation", "label": lab, "candidate": cand, "reason": why,
                      "count": labels["relations"].get(lab, 0)})
    return m, notes

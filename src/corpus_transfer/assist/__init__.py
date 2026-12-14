"""Optional LLM assistance for drafting a mapping.

* Disabled unless an endpoint is configured.  Any OpenAI-compatible
  ``/chat/completions`` endpoint works, including a local Ollama server, so the
  data can stay on the user's machine.
* Only schema labels, guideline excerpts (with ids) and examples explicitly
  chosen by the operator are sent.  Corpus text is never sent by default.
* Every suggestion is validated: JSON structure, allowed actions, labels that
  exist in the source/target schemas, and evidence ids that were actually sent.
  Invalid suggestions are reported and never applied; unsupported ones go to
  ``manual_review``.  The result is a *draft* that a person must approve.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from ..core.mapping.spec import LlmProvenance, Mapping, RelationRule, SchemaRef, SpanRule
from ..core.model import Issue, IssueCode
from ..core.schema import Schema

PROMPT_VERSION = "mapping-suggest/1"

SYSTEM = (
    "You map annotation labels from a SOURCE schema to a TARGET schema for an NLP corpus migration. "
    "Answer with JSON only: {\"suggestions\": [{\"kind\": \"span\"|\"relation\", \"source_label\": str, "
    "\"action\": \"rename\"|\"rename_and_swap\"|\"drop\"|\"manual_review\", \"target_label\": str|null, "
    "\"evidence\": [evidence ids], \"reason\": short str}]}. "
    "Use rename_and_swap only for relations whose argument order is reversed in the target definition. "
    "Use only labels listed in the schemas and only evidence ids that are given. "
    "If the definitions do not justify a mapping, answer manual_review."
)


class Suggestion(BaseModel):
    kind: str
    source_label: str
    action: str
    target_label: str | None = None
    evidence: list[str] = []
    reason: str = ""


def split_guideline(text: str, prefix: str) -> dict[str, str]:
    """Split a Markdown guideline into paragraphs with stable ids (``prefix:1``...)."""
    parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return {f"{prefix}:{i}": p for i, p in enumerate(parts, start=1)}


def build_request(source: Schema, target: Schema, evidence: dict[str, str]) -> list[dict[str, str]]:
    def describe(s: Schema) -> dict[str, Any]:
        return {
            "span_labels": {k: v.description for k, v in s.span_types.items()},
            "relation_labels": {k: {"source_types": v.source_types, "target_types": v.target_types,
                                    "description": v.description} for k, v in s.relation_types.items()},
        }

    user = {"source_schema": describe(source), "target_schema": describe(target), "evidence": evidence}
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl} refused", headers, fp)


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)


def call_llm(messages: list[dict[str, str]], base_url: str, model: str, api_key: str | None = None,
             timeout: float = 120.0) -> str:
    body = json.dumps({"model": model, "messages": messages, "temperature": 0,
                       "response_format": {"type": "json_object"}}).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {api_key}"} if api_key else {})})
    # Redirects are not followed: the API key must only go to the configured endpoint.
    with _NO_REDIRECT.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def validate_suggestions(raw: str, source: Schema, target: Schema,
                         evidence_ids: set[str]) -> tuple[list[Suggestion], list[Issue]]:
    issues: list[Issue] = []

    def bad(msg: str, observed: Any = None) -> None:
        issues.append(Issue(code=IssueCode.LLM_SUGGESTION_INVALID, severity="warning", stage="assist", message=msg,
                            observed=observed))

    try:
        data = json.loads(raw)
        items = data["suggestions"] if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise TypeError("suggestions is not a list")
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        bad(f"response is not valid suggestion JSON: {e}", raw[:500])
        return [], issues
    ok: list[Suggestion] = []
    open_vocab = bool(target.controls.get("open_vocabulary"))
    for it in items:
        try:
            s = Suggestion.model_validate(it)
        except ValidationError as e:
            bad(f"suggestion does not match the schema: {e.errors()[0]['msg']}", it)
            continue
        src_ok = s.source_label in (source.span_types if s.kind == "span" else source.relation_types)
        tgt_set = target.span_types if s.kind == "span" else target.relation_types
        allowed = {"span": {"rename", "drop", "manual_review"},
                   "relation": {"rename", "rename_and_swap", "drop", "manual_review"}}.get(s.kind)
        if allowed is None or s.action not in allowed:
            bad(f"invalid kind/action {s.kind}/{s.action}", it)
            continue
        if not src_ok:
            bad(f"unknown source label {s.source_label!r} (invented by the model?)", it)
            continue
        if s.action in ("rename", "rename_and_swap") and not open_vocab and s.target_label not in tgt_set:
            bad(f"unknown target label {s.target_label!r} (invented by the model?)", it)
            continue
        unknown_ev = [e for e in s.evidence if e not in evidence_ids]
        if unknown_ev:
            bad(f"evidence ids {unknown_ev} were not provided; suggestion sent to manual review", it)
            s = Suggestion(kind=s.kind, source_label=s.source_label, action="manual_review", evidence=[],
                           reason=f"unsupported evidence; model proposed {s.action} -> {s.target_label}")
        elif s.action != "manual_review" and not s.evidence:
            s = Suggestion(kind=s.kind, source_label=s.source_label, action="manual_review",
                           reason=f"no evidence cited; model proposed {s.action} -> {s.target_label}")
        ok.append(s)
    return ok, issues


def suggest_mapping(source: Schema, target: Schema, guidelines: dict[str, Path] | None = None,
                    base_url: str | None = None, model: str | None = None, api_key: str | None = None,
                    draft: Mapping | None = None, env_fallback: bool = True,
                    timeout: float = 120.0) -> tuple[Mapping, list[Issue], dict[str, Any]]:
    """Return a mapping draft improved by LLM suggestions (or ``draft`` unchanged on failure).

    ``env_fallback=False`` uses only the arguments, never ``LLM_*`` environment variables: the
    multi-user web server passes each user's own settings and must not leak the server's key.
    """
    if env_fallback:
        base_url = base_url or os.environ.get("LLM_BASE_URL")
        model = model or os.environ.get("LLM_MODEL")
        api_key = api_key or os.environ.get("LLM_API_KEY")
    mapping = draft.model_copy(deep=True) if draft else Mapping(
        source_schema=SchemaRef(format=source.format, sha256=source.sha256()),
        target_schema=SchemaRef(format=target.format, sha256=target.sha256()))
    if not base_url or not model:
        return mapping, [Issue(code=IssueCode.LLM_SUGGESTION_INVALID, severity="info", stage="assist",
                               message="LLM disabled (no endpoint/model configured); manual mapping only")], {}
    evidence: dict[str, str] = {}
    for prefix, path in (guidelines or {}).items():
        evidence.update(split_guideline(Path(path).read_text(encoding="utf-8"), prefix))
    messages = build_request(source, target, evidence)
    try:
        raw = call_llm(messages, base_url, model, api_key, timeout)
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, OSError) as e:
        return mapping, [Issue(code=IssueCode.LLM_SUGGESTION_INVALID, severity="warning", stage="assist",
                               message=f"LLM call failed ({e}); continue with the manual mapping")], {}
    sugg, issues = validate_suggestions(raw, source, target, set(evidence))
    for s in sugg:
        rules = mapping.span_rules if s.kind == "span" else mapping.relation_rules
        rules[:] = [r for r in rules if r.source_label != s.source_label]
        note = f"LLM: {s.reason} [evidence: {', '.join(s.evidence)}]"
        if s.kind == "span":
            rules.append(SpanRule(source_label=s.source_label, action=s.action,  # type: ignore[arg-type]
                                  target_label=s.target_label if s.action == "rename" else None, note=note))
        else:
            rules.append(RelationRule(source_label=s.source_label, action=s.action,  # type: ignore[arg-type]
                                      target_label=s.target_label if s.action in ("rename", "rename_and_swap")
                                      else None, note=note))
    mapping.provenance.llm = LlmProvenance(used=True, model=model, prompt_version=PROMPT_VERSION,
                                           evidence_ids=sorted(evidence))
    return mapping, issues, {"request": messages, "response": raw}

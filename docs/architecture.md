# Architecture

```
                 ┌──────────── CLI (typer) ─────────────┐   ┌──── web UI (FastAPI) ────┐
                 │ inspect · suggest · convert · verify │   │ same Run object          │
                 │ diff · roundtrip · capabilities      │   └────────────┬─────────────┘
                 └──────────────────┬───────────────────┘                │
                                    ▼                                    ▼
                          runstore.Run  (run directory + manifest)  ◄─────┘
                                    │
        ┌───────────────┬───────────┼────────────────┬──────────────────┐
        ▼               ▼           ▼                ▼                  ▼
 adapters/*        core/model   core/mapping     core/verify        core/report
 brat              Document     spec (pydantic)  document matching  report.json
 labelstudio       Span         validate         span multisets     report.html
 inception-xmi     Relation     apply → expected relation diagnosis run-manifest.json
 (entry points)    Issue        template (draft)
                                    ▲
                                 assist (optional LLM, validated suggestions)
```

## Modules

| Module | Responsibility |
|---|---|
| `core/model.py` | Internal model: code-point offsets, half-open segments, verbatim text; `Issue` with code, severity, stage, path, expected/observed and source reference. |
| `core/offsets.py` | Exact conversion code point ↔ UTF-16 ↔ UTF-8; refuses offsets inside a character. |
| `core/schema.py` | Label sets, relation argument constraints, tool controls; inferred patterns are informational only. |
| `core/validate.py` | Structural checks; structural feature counts for the capability check. |
| `core/mapping/` | Mapping file model (JSON Schema), validation against schemas, application with precedence decision → rule → pending, change log, deterministic draft. |
| `core/verify/` | Comparison independent of ids and order; unique-pairing diagnoses. |
| `core/report.py`, `core/manifest.py` | Report (JSON + single-file HTML) and run manifest with hashes. |
| `adapters/` | `read`, `write`, `read_schema`, `capabilities`; registered through entry points. |
| `runstore/run.py` | Orchestrates a run directory; used by CLI and web UI. |
| `assist/` | Optional LLM suggestions with validation. |
| `integration/` | REST clients for Label Studio and INCEpTION (tests and reproducibility only). |

## Verification algorithm

1. **Documents**: by document id; then by the run's id table (e.g. XMI file names); then by text hash
   only when the hash is unique on both sides. Otherwise `DOCUMENT_MATCH_AMBIGUOUS`, not compared.
2. **Text** must be identical, else `TEXT_CHANGED` with a hint (NFC/NFD, CRLF/LF, whitespace) and the
   document's annotations are `not_compared`.
3. **Spans**: multiset match on `(label, segments)`. Leftovers are diagnosed when the pairing is unique
   (same segments → `SPAN_LABEL_CHANGED`; same label and overlap → `SPAN_BOUNDARY_CHANGED`); the rest are
   `SPAN_MISSING` / `SPAN_UNEXPECTED`. Attributes are compared on matched spans.
4. **Relations**: each span gets a class from step 3 (identical duplicates share a class; a span whose
   label changed keeps its class, so its relations are not reported twice). Relations are matched as
   multisets of `(label, class(source), class(target))`. Leftovers: `RELATION_DIRECTION_CHANGED`,
   `RELATION_LABEL_CHANGED`, `RELATION_ENDPOINT_MISMATCH` when unique; `RELATION_MATCH_AMBIGUOUS` when a
   duplicate class is involved; `RELATION_ENDPOINT_MISSING` when an endpoint span is missing; otherwise
   `RELATION_MISSING` / `RELATION_UNEXPECTED`.
5. **Statuses**: `preserved`, `approved_change` (intended change found as expected), `blocked`,
   `unexpected_difference`, `ambiguous`, `not_compared`; the run level records whether the post-import
   check ran (`readback` vs `post_import`).

Cost is linear in the number of annotations per document (hash-based multisets); diagnosis only looks at
leftovers. Median verification time in the benchmark: about 0.2 ms per document.

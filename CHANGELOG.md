# Changelog

## Unreleased

- Web UI is multi-user: accounts (scrypt passwords, sessions, CSRF tokens, login rate limit), an
  account page for administrators (who cannot open users' data), and `corpus-transfer user` commands.
- Every dataset, run, task and LLM setting is private to its owner; foreign ids answer 404.
- Per-user dataset library; runs work on a copy of the dataset.
- Per-user LLM settings with the API key encrypted at rest; web suggestions never fall back to the
  server's `LLM_*` variables; private-network endpoints are refused unless allowed; redirects refused.
- Long steps (inspect, convert, verify, LLM suggestions) run as background tasks with live status.
- `serve --data` replaces `serve --runs` (kept as a hidden alias).
- Redesigned web UI: sidebar navigation, four-step workflow bar per run, status badges, outcome bar,
  filterable mapping table with a sticky action bar, drag-and-drop uploads with upload progress,
  live task cards, responsive layout. CSS/JS/icons are served by the app (no external assets) and
  pages carry a strict Content-Security-Policy.
- New formats: CoNLL / BIO columns (`conll`: IOB1, IOB2, BIOES, BILOU, IO; per-document or single
  file), Hugging Face token JSONL (`hf-tokens`), doccano JSONL, Prodigy / spaCy JSONL, PubAnnotation
  JSON, BioC XML, and a configurable generic JSON-spans reader/writer (container, field names, span
  style, inclusive ends, codepoint/utf16/utf8 offsets). Token formats block discontinuous, nested,
  cross-sentence spans and relations, and report whitespace normalisation (`TEXT_NORMALIZED`).
- `Adapter.prepare()` hook; adapter capabilities carry defaults and upload hints.
- Defined formats: administrators define system formats (`sys:<key>`) and can hide built-ins; users
  define their own (`my:<key>`). A definition is a built-in base plus options, tested on a sample file
  before saving. Runs copy the resolved base and options.
- Background tasks run from JSON parameters through a pluggable back end: a local thread pool with a
  heartbeat and watchdog, or a Redis queue served by `corpus-transfer worker` processes. Each task runs
  in its own child process; a dead child, a dead worker (heartbeat expired) or a task over
  `CT_JOB_TIMEOUT` is marked failed with the reason. Tasks report percent progress, can be cancelled
  and retried. Login rate limits are shared through Redis.
- Web UI: create/edit/retarget/LLM/upload/account forms open in modal dialogs; styled confirm dialog;
  run notes; a System health page for administrators (Redis, workers, queue, task counts).
- Fixes found with real corpora (WNUT-17, CoMAGC, BioRED, BC5CDR): the BRAT writer blocks type,
  attribute and role names with spaces instead of writing unreadable lines; BRAT as a target no longer
  needs an annotation.conf (open vocabulary); CoNLL refuses unknown `doc_split`/`layout` values; a
  finished task stores its status and result link in one update (a poller could see "done" without
  the link).
- No target format requires a schema file any more: Label Studio generates a labeling config from the
  mapped labels (`labeling_config.xml` in the package, downloadable from the run page; `roundtrip` uses
  it), INCEpTION uses the default DKPro layers and adds `inception-profile.json` with the tags used.
- Format definitions can carry a default schema (pasted or uploaded: labeling config, annotation.conf,
  INCEpTION profile, label list), validated on save and used by runs that get no schema file.
- Upload fields have a button to remove the chosen file. Inspection fails with a clear message when
  no document of the chosen format is found in the upload.
- Docker: the web image runs gunicorn (`CT_WEB_WORKERS`); Compose adds `redis` (7.4.12, pinned by
  digest, not published) and `worker` services. `CT_WORKERS` only applies without Redis.

## 0.1.0 – 2026-12-10

- Internal model, offset conversion, structural validation.
- Adapters: BRAT standoff (read/write, annotation.conf), Label Studio (XML config, JSON import/export,
  per-region choices), INCEpTION UIMA CAS XMI (via dkpro-cassis).
- Declarative mapping (rename, rename_and_swap, drop, manual_review, instance decisions, attribute
  rules, document exclusion, accepted source issues) with JSON Schema and schema-change detection.
- Verification engine with unique-pairing diagnoses; JSON/HTML reports; run manifest with hashes.
- CLI (inspect, suggest, convert, verify, diff, roundtrip, capabilities, schema, serve), web UI, Python API.
- Optional LLM suggestions (OpenAI-compatible endpoints, validated).
- Docker images and Compose profiles (web, cli, integration with pinned Label Studio 1.23.0 and
  INCEpTION 42.6, llm); integration tests for four workflows; fault-injection benchmark.

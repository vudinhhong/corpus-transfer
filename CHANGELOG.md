# Changelog

## Unreleased

## 0.2.1 – 2026-12-16

No change to the code. The result files of the runs reported in the paper (E1, E2 on synthetic and
real corpora, E3, E4 up to 50,000 documents, `environment.json`) are now in `experiments/results/`,
so they are archived with the release. `benchmarks/results/scaling.json` is replaced by the run that
goes to 50,000 documents.

## 0.2.0 – 2026-12-15

The conversion and verification core is unchanged since 0.1.0; this release is about the web
service: a dataset library with Hugging Face import, sharing between accounts, and mail and Google
sign-in set up from the browser.

### Datasets

- Dataset page: every dataset is analysed in the background after upload or import (counts, labels with
  annotation and document counts, structures, attributes, read issues) and can be browsed: documents with
  highlighted spans, span and relation tables, search by id and filter by label; the raw files with a
  text viewer and per-file download. Download the dataset as a ZIP, start a run from it, rename it, add a
  note, change its format (it is read again). The dataset list shows the contents of each dataset.
- ZIP archives: macOS metadata (`__MACOSX`, `._*`, `.DS_Store`) is skipped when unpacking.
- Dataset pickers have Mine / Shared with me / Public tabs with server-side search and paging
  (`/datasets/pick`); the Datasets page has the same tabs, search and pages.

### Hugging Face Hub

- Datasets: import from the Hugging Face Hub. Search the Hub, pick config, splits, tokens and tags fields,
  and a row limit per split; the import runs as a background task with progress and cancel. Rows come from
  the dataset viewer API 100 at a time and are written as Hugging Face token JSONL as they arrive (integer
  tags become class names), so the original files are never downloaded. `CT_HF_MAX_ROWS` caps rows per split.
- Hugging Face import falls back to the Parquet copy on `refs/convert/parquet` (read row group by row
  group, for datasets with loading scripts such as `eriktks/conll2003`), then to downloading the repository's
  data files in a chosen format, with an optional folder inside the download. Loading scripts are never run.
  New `hub` extra (`huggingface_hub`, `pyarrow`), installed in the Docker image together with the `hf`
  command; `CT_HF_MAX_DOWNLOAD_MB` caps file downloads.
- Settings: per-user Hugging Face token (encrypted at rest) for gated and private datasets.
- Hugging Face import reads the first rows before offering token and tag fields and keeps only
  pairs with one tag per token. A dataset whose lists do not line up (a gazetteer such as
  ghananlpcommunity/ghana-named-entities) is reported at once, instead of failing in the import task.

### Sharing

- Datasets can be shared: private (default) or public to every account on the server, plus a list of
  people added by user name or email. Readers can view, download and start runs; only the owner edits,
  re-analyses, shares or deletes. Someone without an account gets an invitation (single use, 7 days)
  to a page where they choose a user name and password for the invited email; the email is sent over
  SMTP (`CT_SMTP_*`), or the sharer copies the link when no mail server is set. `CT_ALLOW_INVITES`,
  `CT_INVITES_PER_DAY`, `CT_PUBLIC_URL`.
- The Datasets list has an Access column (Private, Public, or how many people it is shared with, names
  on hover). A shared dataset's page lists the people with access, with a Remove button for each;
  someone a dataset was shared with can leave it.
- Invitations can be managed: an Invitations tab on the Datasets page lists the people invited to your
  datasets who have not set up their account, with the date of the last link and its expiry. Resend
  mails a new link and ends the earlier ones; Cancel ends the link and removes the person's access.
  The same buttons appear on the dataset page and in the Share dialog.
- Administration → Server settings → Sharing datasets: the administrator decides whether users may
  invite an email that has no account (off: datasets are shared only with existing accounts) and how
  many invitations a user may send a day. `CT_ALLOW_INVITES` and `CT_INVITES_PER_DAY` are the defaults
  until this is saved.
- Fixed: after adding someone to a dataset, reloading the page gave "Method Not Allowed" and the
  list of people seemed to vanish. The address bar now shows the dataset page itself.
- Fixed: ad blockers with the Fanboy social or annoyance lists hid the list of people a dataset is
  shared with (they hide anything with the class `share-list`); the class names no longer say "share".

### Accounts and sign-in

- Accounts have an optional email (Profile, admin page) and can sign in with it; the admin page
  marks invited accounts.
- Account menu under the user's name (Profile, Change password, Settings, Sign out) and a Profile
  page for full name, user name, email and password; the password form left Settings. An account
  that signs in with Google only must sign in with Google again before setting a first password,
  and its email cannot change until it has one.
- Sign in with Google (OpenID Connect): the account is found by its verified email; an invited account
  is activated with the name from Google; new accounts only if the administrator allows them.

### Mail and server settings

- Administration → Server settings: public address, SMTP server (password stored encrypted, test
  message) and Google sign-in, all set from the web; the `CT_SMTP_*` and `CT_PUBLIC_URL` variables
  are used only while nothing is saved there.
- Invitations can be mailed through the Gmail API as a Google account the administrator connects
  (OAuth2, `gmail.send` scope only, refresh token stored encrypted) instead of SMTP.
- The invitation mail is a full message in text and HTML: who invites (name and email, also as
  Reply-To), the dataset, its format and size, until when the link works and why the reader got it.
  The sender shows as "<name> via corpus-transfer" and the message carries a Date header.
- Each mail sent, or failed, is logged (`corpus_transfer.mail`); the web process now shows the app's
  own log messages next to gunicorn's.

### Runs and reports

- Run page: one step on screen at a time (check the source, review the mapping, download the package,
  verify after import), chosen from the step bar; steps not reached yet are locked. Tasks started from a run
  are followed on the run page, which then opens the next step. Clearer labels ("Download package",
  "Approve and build the package"). Rename, change target, task history and delete are in a "More" menu.
- The report opens inside the app (back link, filters by severity and code, HTML/JSON downloads) instead
  of as a standalone file; server paths are no longer shown in it.

### Web UI

- CSS and JS are linked with a hash of their content, so a browser fetches the new files after an
  update instead of keeping the cached ones.

## 0.1.0 – 2026-12-10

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

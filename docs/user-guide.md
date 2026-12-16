# corpus-transfer user guide

## 1. Installation

```bash
# Python ≥ 3.10
pip install -e ".[all]"            # from the source tree; or use Docker (section 6)
corpus-transfer --help
```

## 2. Workflow: BRAT → Label Studio

**Step 1 · Check the source and draft a mapping**

```bash
corpus-transfer inspect \
  --source ./corpus-brat \                 # folder of .txt/.ann files (subfolders allowed)
  --source-schema ./annotation.conf \      # optional; inferred from the corpus when absent
  --target-format labelstudio \
  --target-schema ./labelstudio.xml \      # the Label Studio project's labeling config
  --out ./run
```

The `./run` folder then holds `report.html` (read errors, bad offsets, duplicate IDs, dangling relations,
unsupported structures, each with the source line), `mapping.draft.json` (the draft) and
`mapping.draft.notes.json` (why each suggestion was made).

**Step 2 · Review the mapping**

Open `mapping.draft.json`. Labels whose names match exactly are set to `rename`. Everything else is left at
`manual_review`, with candidates in `note`. Edit it and save it as `mapping.approved.json`:

```json
{
  "format_version": 1,
  "span_rules": [
    {"source_label": "PER", "action": "rename", "target_label": "PERSON"},
    {"source_label": "MISC", "action": "drop", "cascade_relations": true}
  ],
  "relation_rules": [
    {"source_label": "WORKS_FOR", "action": "rename_and_swap", "target_label": "EMPLOYS",
     "expect_arg_types": {"source": ["ORGANIZATION"], "target": ["PERSON"]}}
  ],
  "attribute_rules": [{"source_attribute": "Certainty", "action": "drop"}],
  "instance_decisions": [
    {"path": "doc_042/relations/R7", "action": "drop", "reason": "wrong annotation in the source", "by": "Lan"}
  ],
  "excluded_documents": {"doc_099": "licence unclear"},
  "accepted_source_issues": [
    {"code": "UNSUPPORTED_STRUCTURE", "document_id": "doc_007", "reason": "events dropped, as agreed"}
  ]
}
```

| Action | Meaning |
|---|---|
| `rename` | Rename the label. Several source labels merged into one target label are reported as `MAPPING_MERGE` for review. |
| `rename_and_swap` | Rename a relation label and swap its two endpoints; endpoint types are checked after the swap. |
| `drop` | Remove the label. For spans, `cascade_relations: false` forces a decision on every dependent relation. |
| `manual_review` | Keep it, and block the conversion until there is a per-instance decision. |

Precedence: **per-instance decision → per-label rule → waiting for review**. `corpus-transfer schema
mapping` prints the JSON Schema of the mapping file.

**Step 3 · Convert**

```bash
corpus-transfer convert --run ./run --mapping ./mapping.approved.json
```

- No blocking issue left: the import package is `run/target/target_import.json`. It has been read back
  through the adapter and compared with the expected result (verification level `readback`).
- Blocking issues left: only `run/target_draft/` is written, and only with `--draft`; exit code 1.

**Step 4 · Import into Label Studio and export again**

Create a project with exactly that XML config, *Import* `target_import.json`, then **straight away**
*Export* → JSON (before anyone edits a label). If the project has already been edited, use the export
saved right after the import.

**Step 5 · Verify after import**

```bash
corpus-transfer verify --run ./run --observed ./project-export.json --tool-version 1.23.0
```

Open `run/report.html`. Each annotation gets one status:

| Status | Meaning |
|---|---|
| `preserved` | Kept as it was. |
| `approved_change` | Changed by the approved mapping (renamed, arguments swapped, attribute dropped…) and arrived exactly so. |
| `blocked` | Cannot be converted yet (waiting for review, type constraint violated…). |
| `unexpected_difference` | Differs from the expected result; see the issue code. |
| `ambiguous` | Not enough evidence to pair it (duplicate text without an id, identical spans…). |
| `not_compared` | The document text changed, so positions are not compared. |

Main issue codes: `INVALID_OFFSET`, `UNKNOWN_LABEL`, `UNSUPPORTED_STRUCTURE`, `DOCUMENT_MATCH_AMBIGUOUS`,
`TEXT_CHANGED`, `SPAN_MISSING`, `SPAN_UNEXPECTED`, `SPAN_LABEL_CHANGED`, `SPAN_BOUNDARY_CHANGED`,
`RELATION_ENDPOINT_MISMATCH`, `RELATION_DIRECTION_CHANGED`, `RELATION_ENDPOINT_MISSING`,
`RELATION_MISSING`, `RELATION_UNEXPECTED`, `MULTIPLE_ANNOTATIONS`.

## 3. INCEpTION

The target schema is a JSON profile file (INCEpTION keeps its tag sets in the project, not in the type system):

```json
{"span_type": "de.tudarmstadt.ukp.dkpro.core.api.ner.type.NamedEntity", "span_feature": "value",
 "relation_type": "webanno.custom.Relation", "relation_feature": "label",
 "span_labels": ["PERSON", "ORGANIZATION"], "relation_labels": ["EMPLOYS"]}
```

```bash
corpus-transfer inspect --source ./corpus-brat --target-format inception-xmi \
  --target-schema ./inception-profile.json --out ./run-inc
corpus-transfer convert --run ./run-inc --mapping ./mapping.approved.json   # -> run-inc/target/*.xmi
# In INCEpTION: create the matching layers, import each XMI file (UIMA CAS XMI, XML 1.0), export XMI again
corpus-transfer verify --run ./run-inc --observed ./inception-export/
```

Label Studio as the source: `--source export.json --source-format labelstudio --source-schema config.xml`.
When a task has several annotations, pick one with `-s annotation=first|last|<annotator email>`.

## 4. Comparing two versions of a corpus

```bash
corpus-transfer diff --a corpus-v1/ --b corpus-v2/ --out diff-report
corpus-transfer diff --a v1/ --b export.json --b-format labelstudio --b-schema config.xml --mapping m.json
```

## 5. Web interface

```bash
corpus-transfer user add admin --admin --data ./ct-data   # the first account
corpus-transfer serve --data ./ct-data                      # http://127.0.0.1:8000, sign in to use it
```

Each user has their own account. One person's runs, tasks, own formats and LLM settings are invisible to
everyone else. The same goes for datasets, unless their owner shares them (section 5.4).

### 5.1. Runs

Create a run with **New run** (pick a dataset or upload a corpus, choose the source and target formats).
A run's page follows four steps and shows one step at a time. The step bar at the top marks the steps that
are done (✓), still to do, or failed (✗); click an open step to look at it again. Steps not reached yet are
locked.

1. **Check the source**: number of documents, spans and relations, the structures in the source, and the
   problems found while reading it.
2. **Review the mapping**: choose an action and a target label for each source label, then click **Approve
   and build the package**. **Save without converting** only saves the choices.
3. **Download the package**: **Download package** gives the package for the target tool with import
   instructions (and the labeling config, when the system generated one). If blocking issues remain, this
   step lists them and there is no package.
4. **Verify after import**: upload the tool's export to compare it with the expected corpus.

While a task runs (check, conversion, verification) you stay on the run page and see its progress there;
when it finishes, the page opens the next step. **View report** opens the report inside the app (with a
link back to the run, filters by severity and issue code, and HTML or JSON downloads). The **More** menu
holds rename, change target format, task history and delete. Adding and editing happen in dialogs; deleting
always asks for confirmation.

### 5.2. Datasets

Click a dataset's name on the **Datasets** page to open its page. After an upload or a Hugging Face import,
the system reads the dataset once in the background (the *Analysing the dataset* card); the page then has
three tabs:

- **Overview**: number of documents, spans, relations, characters and documents without annotations; the
  structures found (discontinuous, nested, overlapping spans…) and the attributes; tables of span and relation
  labels with their annotation and document counts; the read issues (the same checks as step 1 of a run).
- **Documents**: the documents, searchable by id, filtered by label (clicking a label on Overview also
  filters) and paged. Open a document to see its text with spans coloured by label (the label name sits just
  before the span, nested spans are double-underlined), a span table (offsets, text, attributes), a relation
  table, and Previous/Next buttons. The first 20,000 documents can be browsed; the counts always cover the
  whole dataset.
- **Files**: the files exactly as stored on the server; text files can be viewed (first 200 KB) and each
  file downloaded.

**Download ZIP** downloads the whole dataset; **New run from it** opens the new-run dialog with the dataset
already chosen. The **More** menu has *Rename, note or format* (rename, add a note, or change the format if
the wrong one was chosen at upload: the dataset is read again), *Analyse again* and delete. If the dataset
cannot be read in the chosen format, the page says so and offers to change the format. Datasets created
before this version show *not analysed*: open the page and click **Analyse the dataset**.

### 5.3. Importing a dataset from Hugging Face

On the **Datasets** page, **Import from Hugging Face** opens a dialog for searching the Hub (by default only
datasets tagged *token classification* are listed; tick *Show datasets of any task* to see all). Pick a
dataset, then the config, the splits, the field with the tokens and the field with the tags (numeric tags
become class names, e.g. `3` becomes `B-ORG`), and the maximum number of rows per split. Click **Import in
the background**: the import runs as a task, its card on the Datasets page shows how many rows have been
converted and has a cancel button. When it finishes, the new dataset appears in the table (format Hugging
Face token JSONL) and can be used for a run straight away.

The system tries three ways in this order, and the dialog says which one it uses:

1. Hugging Face's **dataset viewer API**: 100 rows per request, converted to JSONL as they arrive.
2. The **Parquet copy** the Hub keeps on the `refs/convert/parquet` branch. Many datasets with a loading
   script (e.g. `eriktks/conll2003`, `ncbi/ncbi_disease`) can no longer be read the first way but still
   have this copy. The Parquet files are read over HTTP one row group at a time, so whole files are not
   downloaded; with a row limit, only the row groups needed are fetched.
3. The **data files in the repository**, downloaded with `huggingface_hub` (e.g. `bigbio/bc5cdr` has
   `CDR_Data.zip`). Choose the files to download, their format (BRAT, BioC, CoNLL…) and, if needed, *Use only
   this folder or file* to keep one folder of the download (e.g. `CDR_Data/CDR_Data/CDR.Corpus.v010516`,
   leaving out documentation and other tools' output). ZIP files are unpacked safely; macOS junk
   (`__MACOSX`, `._*`) is skipped. Each import is capped at `CT_HF_MAX_DOWNLOAD_MB` MB (2048 by default).

Ways 1 and 2 need each row to have a list of tokens with a list of tags, one tag per token. The dialog reads
the first rows and offers only fields that line up that way. A dataset without such annotations (e.g.
`openai/gsm8k`, which only has `question` and `answer`, or a list of names with keyword lists) gets a
message naming its fields and a **Download the data files instead** button. A dataset with no annotation
labels at all has nothing to convert, though: corpus-transfer moves annotated corpora (spans, relations),
not question-answering or text-classification data. The system never runs a dataset's loading script. Data
that a script fetches from elsewhere (not in the repository, and with no Parquet copy) has to be obtained
from the source named in the dataset card and uploaded.

With ways 1 and 2, set the maximum number of rows to take only the start of each split; the server allows
at most `CT_HF_MAX_ROWS` rows per split (200,000 by default). A failed or cancelled import leaves no
half-made dataset behind; the error card has a **Retry** button.

The Docker image includes Hugging Face's `hf` command for administrators, e.g.
`docker compose exec worker hf download bigbio/bc5cdr --repo-type dataset --local-dir /tmp/bc5cdr`.

Gated or private datasets need your own **Hugging Face token**: go to **Settings → Hugging Face token**,
paste a *read* token (created at huggingface.co/settings/tokens) and click **Save token**. The token is
stored encrypted, never shown again, used only for your requests and not kept in task parameters. For a
gated dataset, accept its terms on huggingface.co first.

### 5.4. Sharing datasets

A new dataset is always private. On the **Datasets** page, the *Access* column of the **My datasets** tab
shows each dataset's state: *Private*, *Public*, or the number of people it is shared with (hover to see
their names, click to open the list). To change it, open the dataset and click **Share** (or the status
badge next to the name):

- *Private*: only you and the people in the *People* list can open it. *Public in this system*: every
  account on the server finds the dataset in the **Public** tab and can use it.
- The *People* field takes an email address or a user name. Someone who already has an account is added at
  once and sees the dataset in the **Shared with me** tab. If no account uses that email, the system creates
  a waiting account (it cannot sign in yet) and sends an invitation. The link in the mail opens a page for
  choosing a user name and password; the email is filled in and cannot be changed. Once that is done the
  account is active, signed in, and taken straight to the dataset. The link works once and expires after
  7 days.
- If the server has no mail set up, or sending fails, the dialog shows the invitation link with a **Copy**
  button so you can send it yourself.
- People a dataset is shared with, and users of a public dataset, can only view it, download the ZIP and
  start runs (a run keeps its own copy). Editing, re-analysing, sharing and deleting are for the owner.

Once a dataset is shared, its page has a **People with access** card under the title: one line per person,
with the date they were added and a **Remove** button. A removed person loses access at once; runs they
already made remain. A waiting account left with no shared dataset is deleted, and its invitation link
stops working. People a dataset is shared with can also leave it: **Leave** on the dataset page takes it
out of their *Shared with me* tab.

Invitations not yet accepted are managed in the **Invitations** tab of the Datasets page (the tab appears
only when you have pending invitations). Each line shows the email, the dataset, when the last link was sent
and when it expires. **Resend** sends a new link and ends the links sent earlier for that dataset, which
helps when a link has expired or the mail was not found. **Cancel** withdraws the invitation: the link
stops working and the person loses access to the dataset. If they are not invited to any other dataset, the
waiting account is deleted too. Both buttons are also in the *People with access* card and the Share
dialog, on lines marked *invited*. A resend counts towards the daily invitation limit.

The invitation mail names the person who invites (full name and email, which is also the Reply-To
address), the dataset with its format and size, when the link expires and why the reader got the message.
Fill in your full name and email on the **Profile** page before inviting: a message from a bare user name
looks less trustworthy and is more likely to end up in spam.

For others to find you by email, enter it on the **Profile** page. With an email set, you can also sign in
with it.

In the **New run** dialog, the Dataset field has three tabs, *Mine*, *Shared with me* and *Public*, and a
search box for name, note or owner. Results come 20 at a time (**Show more** loads the next ones), so the
choice stays quick even with hundreds of public datasets. The Datasets page has the same three tabs, a
search box and pages of 25 rows.

### 5.5. Mail and signing in with Google

Invitations are sent in one of two ways, chosen by an administrator in **Administration → Server settings**:

- **Send mail with a Google account** (OAuth2; the better choice for Gmail): click **Connect a Google
  account**, sign in with the Google account that will send mail and allow *Send email on your behalf*. The
  server asks only for the right to send (`gmail.send`) and cannot read the mailbox; the refresh token is
  stored encrypted. This uses the same OAuth client as Google sign-in: the Client ID and secret are needed,
  but sign-in with Google does not have to be turned on. The Google Cloud project must have the **Gmail API**
  enabled. While the project's OAuth consent screen is in *Testing*, the sending account must be listed under
  *Test users* and Google revokes the refresh token after 7 days; for lasting use, move it to *In
  production*, or choose *Internal* with Google Workspace. Once connected, the SMTP settings below are
  ignored. **Disconnect** stops it.
- **Mail server (SMTP)**: host, port, STARTTLS/SSL, user, password (stored encrypted), sender address.

Both have a button for sending a test message. Every message sent, or failed, is logged as one line in the
web log:

```bash
docker compose -f docker/compose.yaml logs web | grep corpus_transfer.mail
```

If the log says a message was sent but the recipient cannot find it, ask them to look in their spam
folder; with Gmail, the message is also in the sending account's *Sent* folder.

On the same page, **Public address** (e.g. `https://ct.example.org`) is the address used in invitation
links and in Google's redirect URI. Set it before configuring Google. Anything not saved on this page comes
from the `CT_SMTP_*` and `CT_PUBLIC_URL` variables in `docker/.env`.

The **Sharing datasets** card decides whether people without an account can be invited:

- *Let users invite people who have no account* ticked (on): sharing with an email that has no account
  creates a waiting account and sends an invitation, as described in section 5.4.
- Not ticked (off): datasets can be shared only with existing accounts. An unknown email is refused and no
  account is created. Invitations sent earlier keep working until they expire or are cancelled, but cannot
  be resent.

*Invitations per user per day* limits how many invitations (resends included) one user can send in 24
hours. Until this card is saved, the system uses `CT_ALLOW_INVITES` (default `true`) and
`CT_INVITES_PER_DAY` (default 30).

**Signing in with Google.** An administrator opens *Server settings → Sign in with Google*, creates an OAuth
client of type *Web application* in the Google Cloud console, adds the redirect URI shown on the page
(`<public address>/auth/google/callback`), pastes the Client ID and Client secret, and ticks *Show "Sign in
with Google"*. The sign-in page then has a **Sign in with Google** button. The account is found by its
(verified) Google email:

- The email belongs to an active account: the user is signed in; the full name comes from Google if none is
  set.
- The email belongs to an invited account not yet set up: the account is activated at once, the user name is
  the part before `@` and the full name comes from Google; nothing has to be filled in. The invitation page
  also has a *Continue with Google* button.
- No account has the email: refused, unless the administrator ticks *Create an account for new login by
  Google* (then anyone with a Google account can create an ordinary user account at their first sign-in).

### 5.6. Your account

Click your name in the bottom-left corner to open the menu: *Profile*, *Change password*, *Settings*, *Sign
out*. The **Profile** page edits the full name, user name, email and password. An account that signs in only
with Google has no password: *Set a password* asks for confirmation, the user signs in with Google again
(with the account's email) and comes back to the Profile page with the password dialog open. The
confirmation is valid for 10 minutes. Without a password the email cannot be changed, since Google uses it
to recognise the account.

### 5.7. Formats and schemas

Ten formats are built in: BRAT, Label Studio, INCEpTION XMI, doccano, Prodigy, CoNLL/BIO, Hugging Face token
JSONL, PubAnnotation, BioC XML and Generic JSON spans. The **Formats** page lets you define your own
`my:<key>` formats: pick a base format, change its options (e.g. the label column `tag_col=3` for
CoNLL-2003, JSON field names, utf16 offsets), then click **Test with sample** to read a sample file before
saving. Administrators define `sys:<key>` formats shared by everyone in *Administration → System formats*,
and can hide built-in formats. A run keeps a copy of its format's options, so later changes to a format do
not affect older runs.

No format requires a schema upload:

- *Label Studio*: if a project already exists, take its config from *Settings → Labeling Interface → Code*
  (or the `label_config` field of `GET /api/projects/<id>/`) and upload it as *Target schema*. The mapping
  is then checked against the project's labels. Without a project, leave it empty: the system generates
  `labeling_config.xml` from the labels after mapping and puts it in the package. Create the project with
  that config before importing the package.
- *INCEpTION*: left empty, the default layers are used (DKPro NamedEntity, relations in
  `webanno.custom.Relation`). The package includes `inception-profile.json` listing the tags to create in
  the project.
- To avoid uploading the schema every time, store it in a format of your own: *Formats → New format* →
  pick the base (e.g. Label Studio) → paste or upload it under **Default schema**. A run that uses that
  format without a schema upload takes the stored one. Administrators can do the same for system formats.

File fields have a ✕ button to clear a file chosen by mistake.

### 5.8. Background tasks

A task card shows the running step, the percentage, the position in the queue and the worker's heartbeat
("last signal N s ago"). A running task can be **Cancel**led and a failed one **Retry**ed. If the process
doing the work dies (out of memory, worker restarted), the task is marked `failed` with the reason. Your
files are not changed; click Retry.

## 6. Docker

```bash
cp docker/.env.example docker/.env                       # change the passwords/tokens
docker compose -f docker/compose.yaml up -d web worker    # web (gunicorn) + Redis + worker, data in docker/data/web
docker compose -f docker/compose.yaml up -d --scale worker=3   # more workers for many tasks
docker compose -f docker/compose.yaml run --rm cli inspect --source /data/corpus ...
docker/integration/bootstrap.sh                          # Label Studio 1.23.0 + INCEpTION 42.6 (pinned digests)
make integration-test                                    # round trip on the real tools
```

## 7. LLM mapping suggestions (optional)

```bash
docker compose -f docker/compose.yaml --profile llm up -d          # Ollama running locally
docker compose -f docker/compose.yaml exec ollama ollama pull qwen2.5:7b
export LLM_BASE_URL=http://127.0.0.1:11434/v1 LLM_MODEL=qwen2.5:7b
corpus-transfer suggest --run ./run --guideline src=guideline-source.md --guideline tgt=guideline-target.md
```

Only the label lists, their definitions and guideline passages with IDs are sent; corpus text is not.
Suggestions that invent labels or cite IDs that do not exist are discarded or set back to `manual_review`.
The result is `mapping.suggested.json`, which still has to be reviewed by a person. Network errors and
timeouts do not block the manual workflow.

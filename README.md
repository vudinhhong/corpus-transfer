# corpus-transfer

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25183025.svg)](https://doi.org/10.5281/zenodo.25183025)

**Mapping-aware conversion and verification of annotated text corpora across annotation tools.**

When a research group moves an annotated corpus from one annotation tool to another (for example from
BRAT to Label Studio or INCEpTION), converters answer *"how do I turn file A into format B?"*.
corpus-transfer answers the question that matters next:

> After converting with mapping *X* and importing into tool *Y*, is the corpus still what we expect?
> And if not, which span or relation changed?

It separates **intended changes** (label renames, argument swaps, drops that a person approved in a
declarative mapping) from **unexpected differences** (a relation pointing to the wrong entity, a reversed
relation, shifted offsets, changed text), and traces every finding back to a document, span or relation.

| | |
|---|---|
| Formats | Annotation tools: BRAT standoff, Label Studio (labeling config XML + JSON import/export), INCEpTION / UIMA CAS XMI, doccano JSONL, Prodigy / spaCy JSONL. NLP datasets: CoNLL / BIO columns (IOB1, IOB2, BIOES, BILOU, IO), Hugging Face token JSONL. Biomedical: PubAnnotation JSON, BioC XML. Plus a configurable generic JSON-spans reader/writer; administrators and users can save their own variants (base format + options) in the web UI |
| Verified workflows | BRAT → Label Studio, BRAT → INCEpTION, Label Studio → INCEpTION, INCEpTION → Label Studio, on Label Studio 1.23.0 and INCEpTION 42.6 ([capability matrix](docs/capabilities.md)) |
| Structures | contiguous, nested and overlapping spans; span attributes; binary directed relations; discontinuous spans in BRAT. Anything else is reported, never silently dropped. |
| Interfaces | CLI (CI-friendly exit codes), multi-user web UI (private accounts, background tasks with live progress), Python API, Docker images |
| Deployment | gunicorn web processes + Redis queue + task workers; each task runs in its own child process with a heartbeat, so a crashed task or worker is detected and reported |
| LLM | optional mapping suggestions via any OpenAI-compatible endpoint (e.g. local Ollama); validated, never applied without approval |
| Licence | Apache-2.0 |

## Install

```bash
pip install "corpus-transfer[all] @ git+https://github.com/vudinhhong/corpus-transfer@v0.2.1"
# or, from a checkout: pip install -e ".[dev]"
# or with Docker
docker build -f docker/Dockerfile --target cli -t corpus-transfer .
```

## Quick start

```bash
F=tests/fixtures/doc017
# 1. read and check the source, read the target schema, write a mapping draft
corpus-transfer inspect --source $F/brat --target-schema $F/labelstudio.xml --out run
# 2. review run/mapping.draft.json (or use the web UI); here we use the approved mapping
corpus-transfer convert --run run --mapping $F/mapping.approved.json
#    -> run/target/target_import.json, verified by reading it back
# 3. import it into Label Studio, export the project as JSON right away, then
corpus-transfer verify --run run --observed export.json --tool-version 1.23.0
#    -> run/report.html, run/report.json, run/run-manifest.json
```

`WORKS_FOR(Lan, FPT)` with the rule `WORKS_FOR → EMPLOYS (rename_and_swap)` is expected as
`EMPLOYS(FPT, Lan)`. If the export contains `EMPLOYS(Hà Nội, Lan)`, the report says
`RELATION_ENDPOINT_MISMATCH` at `doc_017/relations/R1`, expected source `FPT`, observed `Hà Nội`, even
though the number of spans and relations did not change.

Exit codes: `0` nothing unexpected, `1` blocking issues or differences, `2` invalid input.

### Other commands

```bash
corpus-transfer diff --a v1/ --b v2/                       # compare two corpus versions (any formats)
corpus-transfer suggest --run run --guideline src=guide.md # optional LLM draft (LLM_BASE_URL, LLM_MODEL)
corpus-transfer capabilities                               # what each adapter reads/writes
corpus-transfer schema mapping                             # JSON Schema of mapping files
corpus-transfer user add admin --admin --data ct-data      # first account (password prompt)
corpus-transfer serve --data ct-data                       # web UI on http://127.0.0.1:8000 (single process)
corpus-transfer worker --data ct-data --redis redis://localhost:6379/0  # task worker for a Redis deployment
corpus-transfer roundtrip --run run --url ... --token ...  # testing: automated import/export in a running tool
```

### Python API

```python
from corpus_transfer import load, apply_mapping, verify

src, issues = load("corpus-brat", "brat")
result = apply_mapping(src, "mapping.approved.json", target_schema=("labelstudio", "config.xml"))
observed, _ = load("export.json", "labelstudio", schema=("labelstudio", "config.xml"))
report = verify(result.expected, observed, changes=result.changes)
print(report.summary["issues_by_code"])
report.to_html("report.html")
```

## Docker

```bash
cp docker/.env.example docker/.env                         # edit the secrets
docker compose -f docker/compose.yaml up -d web worker     # web UI (gunicorn) + Redis + task worker; data in docker/data/web
docker compose -f docker/compose.yaml up -d --scale worker=3   # more task capacity
docker compose -f docker/compose.yaml run --rm cli --help  # CLI
docker/integration/bootstrap.sh                            # Label Studio + INCEpTION, pinned by digest
make integration-test                                      # round trips through the real tools
docker compose -f docker/compose.yaml --profile llm up -d  # optional local LLM (Ollama)
```

When you bind-mount your own folder into the CLI container, run it as your user
(`docker run --user $(id -u):$(id -g) -v $PWD:/data corpus-transfer ...`).

## How it works

1. **Read & check** the source (missing files, invalid offsets, duplicate ids, dangling relations,
   unsupported structures with their source line).
2. **Mapping**: a declarative, versioned JSON file (`rename`, `rename_and_swap`, `drop`,
   `manual_review`, per-annotation decisions, attribute rules). Precedence: decision → label rule → pending.
3. **Expected corpus** in an internal model (code-point offsets, half-open, text kept verbatim) plus a log
   of intended changes.
4. **Write and read back** the import package through the target adapter.
5. **Import into the real tool** and export the full project.
6. **Compare** expected vs observed: documents by id → run id table → unique text hash; spans and
   relations as multisets independent of ids and order; diagnoses (direction changed, endpoint mismatch,
   boundary changed, label changed…) only when the pairing is unique.

Details: [docs/architecture.md](docs/architecture.md) · user guide:
[docs/user-guide.md](docs/user-guide.md).

## Evaluation

`make reproduce` runs the unit/property tests, starts the pinned tools, runs the real-tool round trips,
the fault-injection benchmark and regenerates the capability matrix. Benchmark results
(synthetic Vietnamese corpus, 300 documents, 200 trials per fault): [benchmarks/results/benchmark.md](benchmarks/results/benchmark.md).

### Experiments

`make integration-up && make experiments` runs, in Docker against Label Studio 1.23.0 and INCEpTION 42.6:
E1 the nine example corpora of BRAT through both tools, E2 fault injection (synthetic and real corpora, three
baselines), E3 comparison with medkit's BRAT converter, E4 scaling to 50,000 documents, and the
figures. Scripts: `experiments/`; results of the reported runs: [experiments/results/](experiments/results/)
(new runs write to `docker/data/experiments/`).

## Contributing

New formats are adapters registered through the `corpus_transfer.adapters` entry-point group; see
[CONTRIBUTING.md](CONTRIBUTING.md). An adapter declares only structures that its tests exercise.

## Citation

Please cite the archived software with its concept DOI and the version you used:

> D.-H. Vu, C.-Q. Dung, A.-C. Le. *corpus-transfer: mapping-aware conversion and post-import verification of
> annotated text corpora* (v0.2.1). Zenodo, 2026. https://doi.org/10.5281/zenodo.25183025

The concept DOI always points to the latest release. See also [CITATION.cff](CITATION.cff).

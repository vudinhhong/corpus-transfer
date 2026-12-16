# Results of the reported runs

These are the files that `make experiments` wrote for the runs reported in the paper (2026-12-10,
corpus-transfer 0.1.0, Label Studio 1.23.0, INCEpTION 42.6). The conversion and verification code
has not changed since 0.1.0, so a run with the current version should give the same numbers; the
timings depend on the machine.

| File | Experiment |
|---|---|
| `e1_roundtrip.json` | E1: the nine example corpora of BRAT through Label Studio and INCEpTION. Per corpus: a census of the source, the accepted source issues, the dropped discontinuous spans (none), and the statuses after import |
| `e2_faults.json` | E2: fault injection on the synthetic corpus and on four of the corpora, with the three baselines |
| `e3_converters.json` | E3: BRAT to BRAT with medkit 0.17.0 and with corpus-transfer |
| `scaling.json` | E4: time per step from 1,000 to 50,000 documents, median of three runs |
| `environment.json` | Python version, operating system and CPU of the machine |

A new run writes to `docker/data/experiments/results/` and leaves these files alone.

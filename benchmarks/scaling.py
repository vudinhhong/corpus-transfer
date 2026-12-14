"""Run time of a full transfer (read BRAT, map, write Label Studio, read back, verify against a
simulated export) for growing synthetic corpora.  Writes benchmarks/results/scaling.json."""

import json
import os
import random
import shutil
import statistics
import tempfile
import time
from pathlib import Path

from run_benchmark import SYN_MAPPING, SYN_XML, simulate_export, synth_corpus

from corpus_transfer.adapters.brat import BratAdapter
from corpus_transfer.adapters.labelstudio import LabelStudioAdapter
from corpus_transfer.core.mapping import apply_mapping
from corpus_transfer.core.verify import verify

OUT = Path(os.environ.get("SCALING_OUT", Path(__file__).parent / "results"))
SIZES = (1000, 5000, 20000, 50000)
REPEATS = 3


def one(n_docs: int, seed: int = 7) -> dict:
    rng = random.Random(seed)
    corpus = synth_corpus(n_docs, rng)
    tmp = Path(tempfile.mkdtemp())
    try:
        BratAdapter().write(corpus.documents, None, tmp / "brat")
        ls = LabelStudioAdapter()
        sch = ls.schema_from_xml(SYN_XML)
        t = {}
        t0 = time.perf_counter()
        src = BratAdapter().read(tmp / "brat").corpus
        t["read_source"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        res = apply_mapping(src, SYN_MAPPING, target=sch)
        t["apply_mapping"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        ls.write(res.expected.documents, sch, tmp / "ls")
        back = ls.read(tmp / "ls" / "target_import.json", sch).corpus
        verify(res.expected, back, stage="readback", changes=res.changes)
        t["write_and_readback"] = time.perf_counter() - t0
        tasks = json.loads((tmp / "ls" / "target_import.json").read_text(encoding="utf-8"))
        export = [simulate_export(x, rng, i) for i, x in enumerate(tasks, start=1)]
        (tmp / "export.json").write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
        t0 = time.perf_counter()
        obs = ls.read(tmp / "export.json", sch).corpus
        v = verify(res.expected, obs, changes=res.changes)
        t["verify_export"] = time.perf_counter() - t0
        assert v.ok
        return {"documents": n_docs, **src.stats(), "seconds": {k: round(x, 3) for k, x in t.items()},
                "total_seconds": round(sum(t.values()), 3)}
    finally:
        shutil.rmtree(tmp)


def measured(n_docs: int) -> dict:
    """Median over REPEATS runs (the corpus is identical in each run)."""
    runs = [one(n_docs) for _ in range(REPEATS)]
    best = runs[0]
    best["seconds"] = {k: round(statistics.median(r["seconds"][k] for r in runs), 3) for k in best["seconds"]}
    best["total_seconds"] = round(statistics.median(r["total_seconds"] for r in runs), 3)
    best["repeats"] = REPEATS
    return best


if __name__ == "__main__":
    rows = [measured(n) for n in SIZES]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "scaling.json").write_text(json.dumps(rows, indent=2))
    for r in rows:
        print(r)

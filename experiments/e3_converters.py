"""E3 - What an existing converter loses, and whether the loss is visible.

The nine BRAT corpora are round-tripped (BRAT -> in-memory model -> BRAT) by
  * medkit (``medkit.io.brat``; the converter is the one published on PyPI, version recorded), and
  * corpus-transfer (identity mapping; read-back verification).
Each output is then measured two ways:
  1. an independent census of ``.ann`` lines by kind (T, R, E, A/M, N, *, #) and of documents, and
  2. ``corpus-transfer diff`` against the source.
For each converter we record what it reported to the user (warnings/exceptions captured from logging).
Output: results/e3_converters.json
"""

from __future__ import annotations

import importlib.metadata as md
import json
import logging
import shutil
import warnings
from collections import Counter
from pathlib import Path

from common import CORPORA, WORK, Timer, fetch_corpora, save_json

from corpus_transfer.api import diff, load
from corpus_transfer.core.model import Corpus
from corpus_transfer.runstore.run import Run

KINDS = {"T": "text-bound", "R": "relation", "E": "event", "A": "attribute", "M": "attribute", "N": "normalization",
         "*": "equiv", "#": "note"}


def ann_census(path: Path) -> dict:
    c: Counter = Counter()
    docs = 0
    for f in sorted(path.glob("*.ann")):
        docs += 1
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                c[KINDS.get(line[0], "other")] += 1
    return {"documents": docs, **dict(sorted(c.items()))}


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(f"{record.levelname}: {record.getMessage()[:200]}")


def run_medkit(src: Path, out: Path) -> dict:
    from medkit.io.brat import BratInputConverter, BratOutputConverter

    cap = Capture()
    logging.getLogger().addHandler(cap)
    error = None
    with warnings.catch_warnings(record=True) as w, Timer() as t:
        warnings.simplefilter("always")
        try:
            docs = BratInputConverter().load(src)
            BratOutputConverter().save(docs, out)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"[:300]
    logging.getLogger().removeHandler(cap)
    out.mkdir(parents=True, exist_ok=True)
    reported = cap.messages + [f"warning: {str(x.message)[:200]}" for x in w]
    return {"seconds": round(t.seconds, 3), "exception": error, "reported": sorted(set(reported))}


def run_ct(src: Path, rd: Path) -> dict:
    with Timer() as t:
        conf = next(p / "annotation.conf" for p in (src, *src.parents) if (p / "annotation.conf").exists())
        run, _ = Run.inspect(rd / "run", src, "brat", "brat", conf)
        corpus = Corpus.from_jsonl(str(run.p("source.normalized.jsonl")))
        labels = corpus.labels()
        src_issues = json.loads(run.p("source_issues.json").read_text())
        accepted = sorted({i["code"] for i in src_issues if i["severity"] == "blocking"})
        (rd / "mapping.json").write_text(json.dumps({
            # the user explicitly accepts what the profile cannot carry (as medkit does implicitly);
            # each affected item stays listed in the report
            "accepted_source_issues": [{"code": c, "reason": "outside the verified profile"} for c in accepted],
            "span_rules": [{"source_label": x, "action": "rename", "target_label": x} for x in labels["spans"]],
            "relation_rules": [{"source_label": x, "action": "rename", "target_label": x}
                               for x in labels["relations"]],
        }))
        rep, _ = run.convert(rd / "mapping.json")
    pkg = run.p("target") if rep.stats.get("official_package") else run.p("target_draft")
    def kind(i) -> str:
        if i.code.value != "UNSUPPORTED_STRUCTURE":
            return i.code.value
        # attributes/modifiers attached to an event are reported with the event id as `observed`
        return "UNSUPPORTED_STRUCTURE:" + ("attribute-on-event" if str(i.observed)[:1] == "E" and
                                           str(i.observed)[1:].isdigit() else str(i.observed))
    recorded = dict(Counter(kind(i) for i in rep.issues))
    return {"seconds": round(t.seconds, 3), "official_package": rep.stats.get("official_package"),
            "reported": recorded, "readback": rep.summary["annotations_by_status"], "out": pkg}


def brat_diff(a: Path, b: Path) -> dict:
    ca, _ = load(a, "brat")
    cb, _ = load(b, "brat")
    return diff(ca, cb).summary


def main() -> None:
    root = fetch_corpora()
    res = {"versions": {"medkit-lib": md.version("medkit-lib"), "corpus-transfer": md.version("corpus-transfer")},
           "corpora": {}}
    for name, rel in CORPORA.items():
        src = root / rel
        base = WORK / "runs" / "e3" / rel.replace("/", "_")
        shutil.rmtree(base, ignore_errors=True)
        base.mkdir(parents=True)
        entry = {"source": ann_census(src)}
        mk = run_medkit(src, base / "medkit")
        mk["census"] = ann_census(base / "medkit")
        mk["diff"] = brat_diff(src, base / "medkit")
        ct = run_ct(src, base / "ct")
        out = ct.pop("out")
        ct["census"] = ann_census(out)
        ct["diff"] = brat_diff(src, out)
        entry["medkit"], entry["corpus-transfer"] = mk, ct
        res["corpora"][name] = entry
        print(f"== {name}\n  src {entry['source']}\n  medkit {mk['census']} {mk['reported'][:2]}\n"
              f"  ct     {ct['census']} official={ct['official_package']} {ct['reported']}", flush=True)
    save_json("e3_converters.json", res)


if __name__ == "__main__":
    main()

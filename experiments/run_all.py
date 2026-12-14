"""Run every experiment reported in the paper and draw its figures.

    docker compose -f docker/compose.yaml --profile integration run --rm experiments [e1 e2 e3 e4 figures]

E1  real corpora -> Label Studio / INCEpTION (running containers) -> export -> verify
E2  fault-injection benchmark: synthetic Vietnamese corpus and three real corpora
E3  existing converter (medkit) vs corpus-transfer on the real corpora
E4  scaling (1k - 50k documents)
Results: $WORK/results/*.json, figures: $WORK/figures/*.pdf
"""

from __future__ import annotations

import json
import os
import platform
import random
import subprocess
import sys
from pathlib import Path

import run_benchmark as rb
from common import RESULTS, WORK, labelstudio_config, load_corpus, save_json


def e2() -> None:
    out = {}
    syn = rb.run(rb.synth_corpus(300, random.Random(13)), rb.SYN_MAPPING, rb.SYN_XML, 200, 13)
    out["synthetic (vi)"] = syn
    for name in ("BioNLP-ST'11 REL", "CoNLL'06 pt", "TDT (Finnish)", "NCBI disease"):
        corpus, _, _ = load_corpus(name)
        labels = corpus.labels()
        decisions = [{"path": f"{d.document_id}/spans/{s.id}", "action": "drop", "reason": "discontinuous"}
                     for d in corpus for s in d.spans if len(s.segments) > 1]
        mapping = rb.Mapping.model_validate({
            "span_rules": [{"source_label": x, "action": "rename", "target_label": x} for x in labels["spans"]],
            "relation_rules": [{"source_label": x, "action": "rename", "target_label": x}
                               for x in labels["relations"]],
            "instance_decisions": decisions})
        print("E2", name, flush=True)
        out[name] = rb.run(corpus, mapping, labelstudio_config(corpus), 200, 13)
    save_json("e2_faults.json", out)


def e4() -> None:
    env = {**os.environ, "SCALING_OUT": str(RESULTS)}
    subprocess.run([sys.executable, str(Path(rb.__file__).with_name("scaling.py"))], check=True, env=env,
                   cwd=Path(rb.__file__).parent)


def main(argv: list[str]) -> None:
    steps = argv or ["e1", "e2", "e3", "e4", "figures"]
    RESULTS.mkdir(parents=True, exist_ok=True)
    cpu = "unknown"
    try:
        cpu = next(x.split(":", 1)[1].strip() for x in Path("/proc/cpuinfo").read_text().splitlines()
                   if x.startswith("model name"))
    except Exception:  # noqa: BLE001
        pass
    save_json("environment.json", {"python": platform.python_version(), "platform": platform.platform(),
                                   "cpu": cpu, "cpus": os.cpu_count()})
    for s in steps:
        print(f"\n######## {s}", flush=True)
        if s == "e1":
            import e1_roundtrip
            e1_roundtrip.main()
        elif s == "e2":
            e2()
        elif s == "e3":
            import e3_converters
            e3_converters.main()
        elif s == "e4":
            e4()
        elif s == "figures":
            import make_figures
            make_figures.main(RESULTS, WORK / "figures")
        else:
            raise SystemExit(f"unknown step {s}")
    print(json.dumps(sorted(p.name for p in RESULTS.iterdir())))


if __name__ == "__main__":
    main(sys.argv[1:])

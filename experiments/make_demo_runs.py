"""Create the runs shown in the screenshots (Figs. 3 and 4): a synthetic Vietnamese corpus moved
from BRAT to Label Studio, with three faults injected into the simulated export."""

import json
import random
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))
from run_benchmark import SYN_XML, simulate_export, synth_corpus  # noqa: E402

from corpus_transfer.adapters.brat import BratAdapter  # noqa: E402
from corpus_transfer.runstore.run import Run  # noqa: E402

out = Path(sys.argv[1])
shutil.rmtree(out, ignore_errors=True)
out.mkdir(parents=True)
rng = random.Random(3)
corpus = synth_corpus(40, rng)
BratAdapter().write(corpus.documents, None, out / "corpus-brat")
(out / "labelstudio.xml").write_text(SYN_XML, encoding="utf-8")
mapping = {"format_version": 1,
           "span_rules": [{"source_label": a, "action": "rename", "target_label": b}
                          for a, b in (("PER", "PERSON"), ("ORG", "ORGANIZATION"), ("LOC", "LOCATION"))],
           "relation_rules": [{"source_label": "WORKS_FOR", "action": "rename_and_swap", "target_label": "EMPLOYS",
                               "note": "guideline: EMPLOYS(employer, employee)"},
                              {"source_label": "LIVES_IN", "action": "rename", "target_label": "LIVES_IN"}]}
(out / "mapping.approved.json").write_text(json.dumps(mapping, indent=1), encoding="utf-8")

# run A: complete transfer with faults in the export (report screenshot)
run, _ = Run.inspect(out / "runs" / "A-verified", out / "corpus-brat", "brat", "labelstudio", out / "labelstudio.xml")
run.convert(out / "mapping.approved.json")
tasks = json.loads((run.p("target") / "target_import.json").read_text(encoding="utf-8"))
export = [simulate_export(t, rng, i) for i, t in enumerate(tasks, start=1)]
rels = lambda t: [x for x in t["annotations"][0]["result"] if x["type"] == "relation"]  # noqa: E731
regs = lambda t: [x for x in t["annotations"][0]["result"] if x["type"] == "labels"]  # noqa: E731
r = rels(export[2])[0]
r["from_id"], r["to_id"] = r["to_id"], r["from_id"]                       # reversed relation
r = rels(export[5])[0]
r["from_id"] = next(x["id"] for x in regs(export[5]) if x["value"]["labels"] == ["LOCATION"])  # rewired
export[9]["data"]["text"] = export[9]["data"]["text"].replace("\r\n", "\n") if "\r\n" in export[9]["data"]["text"] \
    else " " + export[9]["data"]["text"]                                   # text changed
(out / "export.json").write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
rep = run.verify(out / "export.json", "1.23.0")
print("A", rep.summary["issues_by_code"], rep.summary["annotations_by_status"])

# run B: freshly inspected, mapping not yet reviewed (mapping screen screenshot)
Run.inspect(out / "runs" / "B-review", out / "corpus-brat", "brat", "labelstudio", out / "labelstudio.xml")
print("B ok")

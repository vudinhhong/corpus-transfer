"""E1 - Transfer of nine real BRAT corpora into Label Studio and INCEpTION, verified after import.

For every corpus and target tool:
  inspect -> mapping (identity for labels; structures that the target cannot represent are
  dropped by explicit, recorded decisions) -> convert -> import into the running tool ->
  full export -> verify.
Output: results/e1_roundtrip.json
"""

from __future__ import annotations

import json
import re
from collections import Counter

from common import (
    CORPORA,
    INC_PASSWORD,
    INC_URL,
    INC_USER,
    LS_TOKEN,
    LS_URL,
    WORK,
    Timer,
    inception_profile,
    labelstudio_config,
    load_corpus,
    save_json,
)

from corpus_transfer.core.mapping import Mapping
from corpus_transfer.core.model import Issue
from corpus_transfer.core.validate import structural_features
from corpus_transfer.integration import inception as inc
from corpus_transfer.integration import labelstudio as ls
from corpus_transfer.runstore.run import Run


def slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()


def build_mapping(run: Run, target: str) -> tuple[Mapping, dict]:
    corpus = __import__("corpus_transfer.core.model", fromlist=["Corpus"]).Corpus.from_jsonl(
        str(run.p("source.normalized.jsonl")))
    labels = corpus.labels()
    issues = [Issue.model_validate(x) for x in json.loads(run.p("source_issues.json").read_text())]
    decisions = []
    for d in corpus:
        for s in d.spans:
            if len(s.segments) > 1:
                decisions.append({"path": f"{d.document_id}/spans/{s.id}", "action": "drop",
                                  "reason": "discontinuous span: not representable in the target"})
    attr_names = sorted({a for d in corpus for s in d.spans for a in s.attributes})
    accepted = sorted({i.code.value for i in issues if i.severity == "blocking"})
    m = Mapping.model_validate({
        "span_rules": [{"source_label": x, "action": "rename", "target_label": x} for x in labels["spans"]],
        "relation_rules": [{"source_label": x, "action": "rename", "target_label": x} for x in labels["relations"]],
        "attribute_rules": [{"source_attribute": a, "action": "drop"} for a in attr_names]
        if target == "inception-xmi" else [],
        "instance_decisions": decisions,
        "accepted_source_issues": [{"code": c, "reason": "outside the verified profile; recorded, not transferred"}
                                   for c in accepted],
    })
    return m, {"dropped_discontinuous": len(decisions), "accepted_source_issue_codes": accepted,
               "attributes_dropped_by_rule": attr_names if target == "inception-xmi" else []}


def census(corpus, issues) -> dict:
    unsupported = Counter(str(i.observed) for i in issues if i.code.value == "UNSUPPORTED_STRUCTURE")
    return {**corpus.stats(), "attributes": sum(len(s.attributes) for d in corpus for s in d.spans),
            "structures": structural_features(corpus), "unsupported_in_source": dict(unsupported),
            "source_issue_codes": dict(Counter(i.code.value for i in issues))}


def main() -> None:
    results = {}
    for name in CORPORA:
        corpus, issues, path = load_corpus(name)
        entry = {"census": census(corpus, issues), "targets": {}}
        print(f"== {name}: {entry['census']['documents']} docs", flush=True)
        for target in ("labelstudio", "inception-xmi"):
            rd = WORK / "runs" / "e1" / slug(name) / target
            if rd.exists():
                __import__("shutil").rmtree(rd)
            rd.mkdir(parents=True)
            if target == "labelstudio":
                schema = rd / "labelstudio.xml"
                schema.write_text(labelstudio_config(corpus), encoding="utf-8")
            else:
                schema = rd / "inception-profile.json"
                schema.write_text(json.dumps(inception_profile(corpus)), encoding="utf-8")
            run, _ = Run.inspect(rd / "run", path, "brat", target, schema)
            mapping, notes = build_mapping(run, target)
            mapping.save(rd / "mapping.json")
            with Timer() as t_conv:
                rep, res = run.convert(rd / "mapping.json")
            out = {"notes": notes, "convert_seconds": round(t_conv.seconds, 3),
                   "official_package": rep.stats.get("official_package"),
                   "readback": rep.summary["annotations_by_status"]}
            if not rep.stats.get("official_package"):
                out["blocking"] = rep.summary["issues_by_code"]
                entry["targets"][target] = out
                print("  ", target, "BLOCKED", out["blocking"], flush=True)
                continue
            with Timer() as t_rt:
                if target == "labelstudio":
                    info = ls.roundtrip(run.p("target") / "target_import.json", schema, run.p("observed_export.json"),
                                        LS_URL, LS_TOKEN)
                    observed = run.p("observed_export.json")
                else:
                    sch = run.target_schema()
                    info = inc.roundtrip(run.p("target"), run.p("observed_export"), INC_URL, INC_USER, INC_PASSWORD,
                                         sorted(sch.span_types), sorted(sch.relation_types))
                    info["tool_version"] = inc.InceptionClient(INC_URL, INC_USER, INC_PASSWORD).version()
                    observed = run.p("observed_export")
            rep = run.verify(observed, str(info.get("tool_version")))
            s = rep.summary
            out.update({"tool_version": info.get("tool_version"), "roundtrip_seconds": round(t_rt.seconds, 2),
                        "post_import": s["annotations_by_status"], "changes": s["changes_by_kind"],
                        "post_import_issues": dict(Counter(i.code.value for i in rep.issues
                                                           if i.stage == "post_import")),
                        "accepted_source_issues": dict(Counter(i.code.value for i in rep.issues
                                                               if i.status == "approved"))})
            entry["targets"][target] = out
            print("  ", target, out["post_import"], out["post_import_issues"], flush=True)
        results[name] = entry
    save_json("e1_roundtrip.json", results)


if __name__ == "__main__":
    main()

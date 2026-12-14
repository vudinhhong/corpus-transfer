"""Controlled fault-injection benchmark.

Workflow simulated: BRAT -> mapping (rename + rename_and_swap) -> Label Studio
import package -> "export" (ids reassigned, order shuffled, extra fields) ->
one injected fault -> verification.

For each mutation operator we measure whether
  * corpus-transfer detects the fault (any error) and diagnoses it with the
    expected issue code at the right annotation;
  * three baselines a user typically relies on detect it:
      B1 counts   - number of spans / relations per label and document;
      B2 strings  - multiset of (label, covered text) for spans and
                    (label, {source text, target text}) for relations, using
                    value.text from the export (direction-agnostic);
      B3 raw diff - the annotation JSON of import vs export compared verbatim
                    (after dropping fields the tool adds).
Benign operators (id reassignment / reordering) measure false alarms.

    python benchmarks/run_benchmark.py --trials 200 --out benchmarks/results
    python benchmarks/run_benchmark.py --corpus path/to/brat --mapping m.json --target-schema ls.xml
"""

from __future__ import annotations

import argparse
import copy
import json
import random
import shutil
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from corpus_transfer.adapters.brat import BratAdapter
from corpus_transfer.adapters.labelstudio import LabelStudioAdapter
from corpus_transfer.core.mapping import Mapping, apply_mapping
from corpus_transfer.core.model import Corpus, Document, Relation, Span
from corpus_transfer.core.offsets import OffsetConverter, has_non_bmp
from corpus_transfer.core.verify import verify

HERE = Path(__file__).parent

# --- synthetic corpus

PERSONS = ["Nguyễn Văn An", "Trần Thị Bình", "Lê Hoàng", "Phạm Minh Đức", "Võ Thị Hồng", "Đặng Quốc Việt",
           "Lan", "Hùng", "Mai Anh", "Bùi Tiến Dũng"]
ORGS = ["FPT", "VinAI", "Viettel", "Bệnh viện Bạch Mai", "Đại học Bách khoa", "VNPT", "Tiki", "MoMo"]
LOCS = ["Hà Nội", "Đà Nẵng", "TP. Hồ Chí Minh", "Huế", "Cần Thơ", "Hải Phòng", "Nha Trang"]
EXTRAS = ["", "", "", " 😀", " 👩‍💻", " 𠀋", "\r\n", " (2024)"]


def synth_corpus(n_docs: int, rng: random.Random) -> Corpus:
    docs = []
    for k in range(n_docs):
        text, spans, rels = "", [], []
        for _ in range(rng.randint(1, 3)):
            per, org, loc = rng.choice(PERSONS), rng.choice(ORGS), rng.choice(LOCS)
            if rng.random() < 0.3:
                per = unicodedata.normalize("NFD", per)
            parts = [(per, "PER"), (" làm việc tại ", None), (org, "ORG"), (" ở ", None), (loc, "LOC"),
                     ("." + rng.choice(EXTRAS) + " ", None)]
            ids = {}
            for s, lab in parts:
                if lab:
                    sid = f"T{len(spans) + 1}"
                    spans.append(Span(id=sid, label=lab, segments=[(len(text), len(text) + len(s))]))
                    ids[lab] = sid
                text += s
            rels.append(Relation(id=f"R{len(rels) + 1}", label="WORKS_FOR", source=ids["PER"], target=ids["ORG"]))
            if rng.random() < 0.7:
                rels.append(Relation(id=f"R{len(rels) + 1}", label="LIVES_IN", source=ids["PER"], target=ids["LOC"]))
        docs.append(Document(document_id=f"syn_{k:04d}", text=text.rstrip(" "), spans=spans, relations=rels))
    return Corpus(documents=docs)


SYN_MAPPING = Mapping.model_validate({
    "span_rules": [{"source_label": a, "action": "rename", "target_label": b}
                   for a, b in (("PER", "PERSON"), ("ORG", "ORGANIZATION"), ("LOC", "LOCATION"))],
    "relation_rules": [{"source_label": "WORKS_FOR", "action": "rename_and_swap", "target_label": "EMPLOYS"},
                       {"source_label": "LIVES_IN", "action": "rename", "target_label": "LIVES_IN"}]})
SYN_XML = """<View><Text name="text" value="$text"/>
<Labels name="entities" toName="text"><Label value="PERSON"/><Label value="ORGANIZATION"/><Label value="LOCATION"/></Labels>
<Relations><Relation value="EMPLOYS"/><Relation value="LIVES_IN"/></Relations></View>"""

# --- simulated export


def simulate_export(task: dict, rng: random.Random, tid: int) -> dict:
    t = copy.deepcopy(task)
    res = t["annotations"][0]["result"]
    new = {}
    for item in res:
        if item.get("type") == "labels" and item["id"] not in new:
            new[item["id"]] = "".join(rng.choice("abcdefghijKLMNOP0123456789") for _ in range(10))
    for item in res:
        if item.get("type") == "relation":
            item["from_id"], item["to_id"] = new[item["from_id"]], new[item["to_id"]]
        else:
            item["id"] = new[item["id"]]
    rng.shuffle(res)
    t["id"] = tid
    t["annotations"][0].update({"id": tid, "completed_by": 1, "was_cancelled": False, "lead_time": None})
    return t


def regions(t):
    return [x for x in t["annotations"][0]["result"] if x["type"] == "labels"]


def relations(t):
    return [x for x in t["annotations"][0]["result"] if x["type"] == "relation"]


# --- mutation operators
# each returns the expected issue code (or None for benign) or raises NotApplicable


class NotApplicable(Exception):
    pass


def m_drop_span(t, rng, labels):
    r = rng.choice(regions(t))
    t["annotations"][0]["result"] = [x for x in t["annotations"][0]["result"]
                                     if x is not r and x.get("from_id") != r["id"] and x.get("to_id") != r["id"]]
    return "SPAN_MISSING"


def m_shift_span(t, rng, labels):
    r = rng.choice(regions(t))
    k = rng.choice([-2, -1, 1, 2])
    n = len(t["data"]["text"])
    s, e = r["value"]["start"] + k, r["value"]["end"] + k
    if s < 0 or e > n:
        raise NotApplicable
    r["value"]["start"], r["value"]["end"] = s, e
    r["value"]["text"] = t["data"]["text"][s:e]
    return "SPAN_BOUNDARY_CHANGED"


def m_relabel_span(t, rng, labels):
    r = rng.choice(regions(t))
    r["value"]["labels"] = [rng.choice([x for x in labels["spans"] if x != r["value"]["labels"][0]])]
    return "SPAN_LABEL_CHANGED"


def m_swap_relation(t, rng, labels):
    rels = relations(t)
    if not rels:
        raise NotApplicable
    r = rng.choice(rels)
    r["from_id"], r["to_id"] = r["to_id"], r["from_id"]
    return "RELATION_DIRECTION_CHANGED"


def m_rewire_relation(t, rng, labels):
    rels = relations(t)
    if not rels:
        raise NotApplicable
    r = rng.choice(rels)
    end = rng.choice(["from_id", "to_id"])
    other = "to_id" if end == "from_id" else "from_id"
    cands = [x["id"] for x in regions(t) if x["id"] not in (r["from_id"], r["to_id"])]
    if not cands:
        raise NotApplicable
    r[end] = rng.choice(cands)
    if any(x is not r and x["from_id"] == r["from_id"] and x["to_id"] == r["to_id"] and x["labels"] == r["labels"]
           for x in relations(t)) or r[end] == r[other]:
        raise NotApplicable
    return "RELATION_ENDPOINT_MISMATCH"


def m_relabel_relation(t, rng, labels):
    rels = relations(t)
    if not rels or len(labels["relations"]) < 2:
        raise NotApplicable
    r = rng.choice(rels)
    r["labels"] = [rng.choice([x for x in labels["relations"] if x != r["labels"][0]])]
    return "RELATION_LABEL_CHANGED"


def m_drop_relation(t, rng, labels):
    rels = relations(t)
    if not rels:
        raise NotApplicable
    r = rng.choice(rels)
    t["annotations"][0]["result"].remove(r)
    return "RELATION_MISSING"


def m_duplicate_span(t, rng, labels):
    r = copy.deepcopy(rng.choice(regions(t)))
    r["id"] = "dup" + r["id"]
    t["annotations"][0]["result"].append(r)
    return "SPAN_UNEXPECTED"


def m_insert_char(t, rng, labels):
    t["data"]["text"] = " " + t["data"]["text"]
    return "TEXT_CHANGED"


def m_nfc(t, rng, labels):
    new = unicodedata.normalize("NFC", t["data"]["text"])
    if new == t["data"]["text"]:
        raise NotApplicable
    t["data"]["text"] = new
    return "TEXT_CHANGED"


def m_crlf(t, rng, labels):
    if "\r\n" not in t["data"]["text"]:
        raise NotApplicable
    t["data"]["text"] = t["data"]["text"].replace("\r\n", "\n")
    return "TEXT_CHANGED"


def m_utf16_offsets(t, rng, labels):
    text = t["data"]["text"]
    if not has_non_bmp(text):
        raise NotApplicable
    conv = OffsetConverter(text, "utf16")
    changed = False
    for r in regions(t):
        s, e = conv.from_codepoint(r["value"]["start"]), conv.from_codepoint(r["value"]["end"])
        changed |= (s, e) != (r["value"]["start"], r["value"]["end"])
        r["value"]["start"], r["value"]["end"] = s, e
    if not changed:
        raise NotApplicable
    return "SPAN_TEXT_MISMATCH"


def m_drop_doc_id(t, rng, labels):
    t["data"].pop("source_document_id", None)
    return None  # benign if the text is unique: must still verify cleanly


def m_benign(t, rng, labels):
    return None  # only the simulated export changes (ids, order, extra fields)


OPERATORS = {
    "benign: ids reassigned + reordered": m_benign,
    "benign: document id dropped": m_drop_doc_id,
    "drop span": m_drop_span,
    "shift span boundary": m_shift_span,
    "relabel span": m_relabel_span,
    "duplicate span": m_duplicate_span,
    "reverse relation": m_swap_relation,
    "rewire relation endpoint": m_rewire_relation,
    "relabel relation": m_relabel_relation,
    "drop relation": m_drop_relation,
    "insert character in text": m_insert_char,
    "NFD -> NFC text": m_nfc,
    "CRLF -> LF text": m_crlf,
    "UTF-16 offsets": m_utf16_offsets,
}

# --- baselines


def _strip(res):
    out = []
    for x in res:
        y = {k: v for k, v in x.items() if k in ("id", "from_name", "to_name", "type", "value", "from_id", "to_id",
                                                  "labels", "direction")}
        out.append(y)
    return out


def b1_counts(imp, exp):
    def c(t):
        return Counter(("s", x["value"]["labels"][0]) for x in regions(t)) + \
            Counter(("r", tuple(x["labels"])) for x in relations(t))
    return c(imp) != c(exp)


def b2_strings(imp, exp):
    def c(t):
        txt = {x["id"]: x["value"].get("text") for x in regions(t)}
        return Counter(("s", x["value"]["labels"][0], x["value"].get("text")) for x in regions(t)) + \
            Counter(("r", tuple(x["labels"]), frozenset((txt.get(x["from_id"]), txt.get(x["to_id"]))))
                    for x in relations(t))
    return c(imp) != c(exp)


def b3_rawdiff(imp, exp):
    return json.dumps(_strip(imp["annotations"][0]["result"]), sort_keys=True) != \
        json.dumps(_strip(exp["annotations"][0]["result"]), sort_keys=True) or imp["data"] != exp["data"]


# --- driver


def run(corpus: Corpus, mapping: Mapping, xml: str, trials: int, seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    ad = LabelStudioAdapter()
    sch = ad.schema_from_xml(xml)
    res = apply_mapping(corpus, mapping, target=sch)
    if res.blocking:
        raise SystemExit(f"mapping has blocking issues: {[i.message for i in res.blocking[:5]]}")
    expected = res.expected
    tmp = Path(tempfile.mkdtemp(prefix="ct-bench-"))
    ad.write(expected.documents, sch, tmp)
    tasks = json.loads((tmp / "target_import.json").read_text(encoding="utf-8"))
    by_doc = {t["data"]["source_document_id"]: t for t in tasks}
    labels = {"spans": sorted(sch.span_types), "relations": sorted(sch.relation_types)}
    stats: dict[str, Counter] = defaultdict(Counter)
    timings = []
    for name, op in OPERATORS.items():
        done = attempts = 0
        while done < trials and attempts < trials * 20:
            attempts += 1
            did = rng.choice(list(by_doc))
            imp = by_doc[did]
            exp_t = simulate_export(imp, rng, tid=1)
            try:
                code = op(exp_t, rng, labels)
            except NotApplicable:
                continue
            except IndexError:
                continue
            done += 1
            p = tmp / "export.json"
            p.write_text(json.dumps([exp_t], ensure_ascii=False), encoding="utf-8")
            t0 = time.perf_counter()
            rr = ad.read(p, sch)
            exp_doc = Corpus(documents=[d for d in expected.documents if d.document_id == did])
            v = verify(exp_doc, rr.corpus, changes=[c for c in res.changes if c.document_id == did])
            timings.append(time.perf_counter() - t0)
            issues = [i for i in rr.issues + v.issues if i.severity in ("blocking", "error")]
            codes = {i.code.value for i in issues}
            s = stats[name]
            s["trials"] += 1
            s["tool_detected"] += bool(issues)
            if code is None:
                s["tool_false_alarm"] += bool(issues)
            else:
                s["tool_diagnosed"] += code in codes
                if issues and code not in codes:
                    s["reported_instead: " + " + ".join(sorted(codes))] += 1
            s["b1_counts"] += b1_counts(imp, exp_t)
            s["b2_strings"] += b2_strings(imp, exp_t)
            s["b3_rawdiff"] += b3_rawdiff(imp, exp_t)
    shutil.rmtree(tmp)
    return {"stats": {k: dict(v) for k, v in stats.items()}, "corpus": corpus.stats(), "seed": seed,
            "median_verify_ms": 1000 * sorted(timings)[len(timings) // 2] if timings else None}


def to_markdown(result: dict[str, Any]) -> str:
    lines = ["| Operator | Trials | corpus-transfer detects | correct diagnosis | B1 counts | B2 strings | B3 raw diff |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for name, s in result["stats"].items():
        n = s["trials"]

        def pct(k, s=s, n=n):
            return f"{100 * s.get(k, 0) / n:.0f}%"
        benign = name.startswith("benign")
        lines.append(f"| {name} | {n} | {pct('tool_detected')}{' (false alarm)' if benign else ''} | "
                     f"{'–' if benign else pct('tool_diagnosed')} | {pct('b1_counts')} | {pct('b2_strings')} | "
                     f"{pct('b3_rawdiff')} |")
    lines.append("")
    lines.append(f"Corpus: {result['corpus']}; median verification time per document: "
                 f"{result['median_verify_ms']:.2f} ms. For benign operators every detection is a false alarm.")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trials", type=int, default=200)
    ap.add_argument("--docs", type=int, default=300)
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--corpus", type=Path, help="BRAT corpus (default: synthetic Vietnamese corpus)")
    ap.add_argument("--mapping", type=Path)
    ap.add_argument("--target-schema", type=Path)
    ap.add_argument("--out", type=Path, default=HERE / "results")
    a = ap.parse_args()
    if a.corpus:
        corpus = BratAdapter().read(a.corpus).corpus
        mapping, xml = Mapping.load(a.mapping), a.target_schema.read_text(encoding="utf-8")
    else:
        corpus, mapping, xml = synth_corpus(a.docs, random.Random(a.seed)), SYN_MAPPING, SYN_XML
    result = run(corpus, mapping, xml, a.trials, a.seed)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "benchmark.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    md = to_markdown(result)
    (a.out / "benchmark.md").write_text(md + "\n", encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()

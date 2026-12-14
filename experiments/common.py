"""Shared helpers for the experiments (run inside the `experiments` Docker service)."""

from __future__ import annotations

import io
import json
import os
import tarfile
import time
import urllib.request
from pathlib import Path
from xml.sax.saxutils import quoteattr

from corpus_transfer.adapters.brat import BratAdapter
from corpus_transfer.core.model import Corpus, Issue

WORK = Path(os.environ.get("WORK", "/work"))
DATA = WORK / "data"
RESULTS = WORK / "results"

#: brat repository commit whose example-data/corpora are used (fetched at run time, not redistributed)
BRAT_COMMIT = "44ecd825810167eed2a5d8ad875d832218e734e8"
CORPORA = {
    "BioNLP-ST'11 EPI": "BioNLP-ST_2011/BioNLP-ST_2011_EPI",
    "BioNLP-ST'11 GE": "BioNLP-ST_2011/BioNLP-ST_2011_GE",
    "BioNLP-ST'11 ID": "BioNLP-ST_2011/BioNLP-ST_2011_ID",
    "BioNLP-ST'11 REL": "BioNLP-ST_2011/BioNLP-ST_2011_REL",
    "CoNLL'02 es": "CoNLL-ST_2002/esp",
    "CoNLL'02 nl": "CoNLL-ST_2002/ned",
    "CoNLL'06 pt": "CoNLL-ST_2006",
    "NCBI disease": "NCBI-disease",
    "TDT (Finnish)": "TDT",
}

LS_URL = os.environ.get("LS_URL", "http://labelstudio:8080")
LS_TOKEN = os.environ.get("LS_TOKEN", "")
INC_URL = os.environ.get("INCEPTION_URL", "http://inception:8080")
INC_USER = os.environ.get("INCEPTION_USER", "admin")
INC_PASSWORD = os.environ.get("INCEPTION_PASSWORD", "")


def fetch_corpora() -> Path:
    root = DATA / f"brat-{BRAT_COMMIT[:8]}"
    if not (root / "done").exists():
        url = f"https://codeload.github.com/nlplab/brat/tar.gz/{BRAT_COMMIT}"
        print("downloading", url, flush=True)
        raw = urllib.request.urlopen(url, timeout=300).read()  # noqa: S310
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            members = [m for m in tf.getmembers() if "/example-data/corpora/" in m.name]
            for m in members:
                m.name = m.name.split("/example-data/corpora/", 1)[1]
                if ".." in Path(m.name).parts:
                    raise RuntimeError("unsafe path")
            tf.extractall(root, members=members)  # noqa: S202 - checked above
        (root / "done").write_text(BRAT_COMMIT)
    return root


def load_corpus(name: str) -> tuple[Corpus, list[Issue], Path]:
    path = fetch_corpora() / CORPORA[name]
    rr = BratAdapter().read(path)
    return rr.corpus, rr.issues, path


def labelstudio_config(corpus: Corpus) -> str:
    labels = corpus.labels()
    attrs: dict[str, set[str]] = {}
    for d in corpus:
        for s in d.spans:
            for a, v in s.attributes.items():
                attrs.setdefault(a, set()).add("true" if v is True else str(v))
    out = ['<View>', '  <Text name="text" value="$text"/>', '  <Labels name="entities" toName="text">']
    out += [f"    <Label value={quoteattr(x)}/>" for x in labels["spans"]]
    out.append("  </Labels>")
    for a, vals in sorted(attrs.items()):
        out.append(f'  <Choices name={quoteattr(a)} toName="text" perRegion="true">')
        out += [f"    <Choice value={quoteattr(v)}/>" for v in sorted(vals)]
        out.append("  </Choices>")
    out.append("  <Relations>")
    out += [f"    <Relation value={quoteattr(x)}/>" for x in labels["relations"]]
    out += ["  </Relations>", "</View>"]
    return "\n".join(out) + "\n"


def inception_profile(corpus: Corpus) -> dict:
    labels = corpus.labels()
    return {"span_labels": list(labels["spans"]), "relation_labels": list(labels["relations"])}


def save_json(name: str, data) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    p = RESULTS / name
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return p


class Timer:
    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *a):
        self.seconds = time.perf_counter() - self.t0

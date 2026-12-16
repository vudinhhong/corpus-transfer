"""What a dataset holds: counts, labels, read issues and a browsable copy of its documents.

Reading a corpus can take a while, so it is done once, in a background task,
and the result is kept next to the dataset in ``preview/``:

``summary.json``
    counts, labels, structures and the first read issues;
``index.json``
    one short line per document (id, length, annotation counts);
``docs/NNNNN.json``
    the documents themselves, :data:`CHUNK` per file, so a page reads one small file.

The page code only reads these files.  A new format or a new upload removes
``preview/`` and the analysis runs again.
"""

from __future__ import annotations

import json
import shutil
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.validate import structural_features, validate_corpus

CHUNK = 100
PREVIEW_DOCS = 20_000  # documents kept for browsing; the counts always cover the whole dataset
MAX_TEXT = 100_000  # characters of one document shown
MAX_ISSUES = 300


def preview_dir(ds_dir: Path) -> Path:
    return ds_dir / "preview"


def summary(ds_dir: Path) -> dict[str, Any] | None:
    f = preview_dir(ds_dir) / "summary.json"
    return json.loads(f.read_text("utf-8")) if f.exists() else None


def index(ds_dir: Path) -> list[dict[str, Any]]:
    f = preview_dir(ds_dir) / "index.json"
    return json.loads(f.read_text("utf-8")) if f.exists() else []


def document(ds_dir: Path, i: int) -> dict[str, Any] | None:
    f = preview_dir(ds_dir) / "docs" / f"{i // CHUNK:05d}.json"
    if i < 0 or not f.exists():
        return None
    docs = json.loads(f.read_text("utf-8"))
    return docs[i % CHUNK] if i % CHUNK < len(docs) else None


def analyse(ds_dir: Path, adapter: Any, schema_path: Path | None,
            progress: Callable[[str, float | None], None]) -> dict[str, Any]:
    """Read the dataset with ``adapter`` and write ``preview/``; returns the summary."""
    meta = json.loads((ds_dir / "meta.json").read_text("utf-8"))
    src = ds_dir / meta["source"]
    progress("reading the dataset", 0.05)
    if schema_path:
        schema = adapter.read_schema(schema_path, None)
        rr = adapter.read(src, schema)
    else:
        rr = adapter.read(src)
        schema = adapter.read_schema(None, rr.corpus)
    corpus = rr.corpus
    progress(f"read {len(corpus.documents):,} document(s); checking offsets, ids and labels", 0.5)
    issues = list(rr.issues) + validate_corpus(corpus, "read_source", schema)

    span_docs: Counter[str] = Counter()
    rel_docs: Counter[str] = Counter()
    attrs: Counter[str] = Counter()
    lengths = []
    for d in corpus.documents:
        lengths.append(len(d.text))
        span_docs.update({s.label for s in d.spans})
        rel_docs.update({r.label for r in d.relations})
        for s in d.spans:
            attrs.update(s.attributes.keys())
    labels = corpus.labels()
    sev = Counter(i.severity.value if hasattr(i.severity, "value") else str(i.severity) for i in issues)
    n = corpus.stats()
    out: dict[str, Any] = {
        **n, "characters": sum(lengths), "analysed_at": time.time(), "format": adapter.name,
        "empty_documents": sum(1 for d in corpus.documents if not d.spans and not d.relations),
        "longest_document": max(lengths, default=0),
        "span_labels": [{"label": k, "count": v, "documents": span_docs[k]} for k, v in
                        sorted(labels["spans"].items(), key=lambda kv: -kv[1])],
        "relation_labels": [{"label": k, "count": v, "documents": rel_docs[k]} for k, v in
                            sorted(labels["relations"].items(), key=lambda kv: -kv[1])],
        "attributes": dict(attrs.most_common(50)),
        "structures": structural_features(corpus),
        "issue_count": len(issues), "issues_by_severity": dict(sev),
        "issues": [i.model_dump(mode="json", exclude_none=True) for i in issues[:MAX_ISSUES]],
        "preview_documents": min(len(corpus.documents), PREVIEW_DOCS),
    }

    progress("writing the document preview", 0.75)
    tmp = ds_dir / "preview.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "docs").mkdir(parents=True)
    rows, chunk = [], []
    for i, d in enumerate(corpus.documents[:PREVIEW_DOCS]):
        rows.append({"i": i, "id": d.document_id, "chars": len(d.text), "spans": len(d.spans),
                     "relations": len(d.relations), "labels": sorted({s.label for s in d.spans})[:6]})
        chunk.append({"id": d.document_id, "text": d.text[:MAX_TEXT], "truncated": len(d.text) > MAX_TEXT,
                      "meta": {k: v for k, v in d.meta.items() if isinstance(v, (str, int, float, bool))},
                      "spans": [{"id": s.id, "label": s.label, "segments": [list(x) for x in s.segments],
                                 "attributes": s.attributes} for s in d.spans],
                      "relations": [{"id": r.id, "label": r.label, "source": r.source, "target": r.target,
                                     "roles": list(r.roles)} for r in d.relations]})
        if len(chunk) == CHUNK:
            (tmp / "docs" / f"{i // CHUNK:05d}.json").write_text(json.dumps(chunk, ensure_ascii=False), "utf-8")
            chunk = []
    if chunk:
        (tmp / "docs" / f"{(len(rows) - 1) // CHUNK:05d}.json").write_text(json.dumps(chunk, ensure_ascii=False),
                                                                           "utf-8")
    (tmp / "index.json").write_text(json.dumps(rows, ensure_ascii=False), "utf-8")
    (tmp / "summary.json").write_text(json.dumps(out, ensure_ascii=False), "utf-8")
    shutil.rmtree(preview_dir(ds_dir), ignore_errors=True)
    tmp.replace(preview_dir(ds_dir))
    return out


def highlight(text: str, spans: list[dict[str, Any]], colors: dict[str, int]) -> list[dict[str, Any]]:
    """Cut ``text`` into pieces, each with the spans that cover it (innermost first).

    Overlapping and nested spans are shown on the same text: a piece takes the
    colour of its shortest covering span and lists every label in its title.
    """
    cuts = {0, len(text)}
    segs = []
    for s in spans:
        for a, b in s["segments"]:
            a, b = max(0, min(a, len(text))), max(0, min(b, len(text)))
            if a < b:
                cuts.update((a, b))
                segs.append((a, b, s))
    pts = sorted(cuts)
    pieces = []
    for a, b in zip(pts, pts[1:], strict=False):
        cover = sorted((s for x, y, s in segs if x <= a and b <= y), key=lambda s: _len(s))
        starts = [s for x, _, s in segs if x == a]
        pieces.append({"text": text[a:b], "labels": [s["label"] for s in cover],
                       "ids": [s["id"] for s in cover], "color": colors.get(cover[0]["label"], 0) if cover else None,
                       "starts": [{"label": s["label"], "id": s["id"], "color": colors.get(s["label"], 0)}
                                  for s in sorted(starts, key=lambda s: -_len(s))]})
    return pieces


def _len(s: dict[str, Any]) -> int:
    return sum(b - a for a, b in s["segments"])


def files(ds_dir: Path) -> list[dict[str, Any]]:
    """The dataset's own files (not the preview), as relative paths with sizes."""
    skip = {"meta.json"}
    root = ds_dir.resolve()
    out = []
    for f in sorted(ds_dir.rglob("*")):
        rel = f.relative_to(ds_dir).as_posix()
        if rel.split("/")[0].startswith("preview") or rel in skip or not f.is_file():
            continue
        if root not in f.resolve().parents:
            continue
        out.append({"path": rel, "size": f.stat().st_size})
    return out


def read_text_file(ds_dir: Path, rel: str, limit: int = 200_000) -> tuple[str | None, bool]:
    """The start of one of the dataset's files as text; ``None`` when it looks binary."""
    f = (ds_dir / rel).resolve()
    if ds_dir.resolve() not in f.parents or not f.is_file() or rel.split("/")[0].startswith("preview"):
        raise FileNotFoundError(rel)
    with f.open("rb") as fh:
        raw = fh.read(limit + 1)
    if b"\x00" in raw[:8192]:
        return None, False
    return raw[:limit].decode("utf-8", "replace"), len(raw) > limit

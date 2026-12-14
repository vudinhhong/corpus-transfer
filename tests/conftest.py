from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from corpus_transfer.core.model import Corpus, Document, Relation, Span

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def fix() -> Path:
    return FIX


@pytest.fixture
def doc017() -> Document:
    return Document(
        document_id="doc_017",
        text="Lan làm việc tại FPT ở Hà Nội.",
        spans=[Span(id="T1", label="PER", segments=[(0, 3)]), Span(id="T2", label="ORG", segments=[(17, 20)]),
               Span(id="T3", label="LOC", segments=[(23, 29)])],
        relations=[Relation(id="R1", label="WORKS_FOR", source="T1", target="T2")],
    )


@pytest.fixture
def corpus017(doc017) -> Corpus:
    return Corpus(documents=[doc017])


def ls_export_variant(import_file: Path, mutate=None) -> list[dict]:
    """Simulate a Label Studio export: new ids, shuffled order, extra fields."""
    tasks = json.loads(import_file.read_text(encoding="utf-8"))
    out = []
    for n, t in enumerate(tasks, start=1):
        t = copy.deepcopy(t)
        res = t["annotations"][0]["result"]
        new_ids = {}
        for k, item in enumerate(res):
            if item.get("type") == "labels":
                new_ids[item["id"]] = f"zz{k}xq"
        for item in res:
            if item.get("type") == "relation":
                item["from_id"], item["to_id"] = new_ids[item["from_id"]], new_ids[item["to_id"]]
            elif item["id"] in new_ids:
                item["id"] = new_ids[item["id"]]
        res.reverse()
        t["id"] = n
        t["annotations"][0].update({"id": n, "completed_by": 1, "was_cancelled": False})
        if mutate:
            mutate(t)
        out.append(t)
    return out

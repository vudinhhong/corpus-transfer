"""Helpers shared by the adapters added after the first three tools.

* option parsing (adapter options arrive as strings from the CLI, the web form or a
  stored format definition);
* a simple *label-list* schema file usable by every format that has no schema
  file of its own (JSON or plain text, see :func:`read_label_list`);
* dotted-path access into JSON records.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.model import Corpus
from ..core.schema import RelationType, Schema, SpanType


def opt_bool(v: Any, default: bool = False) -> bool:
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def opt_int(v: Any, default: int) -> int:
    if v is None or v == "":
        return default
    try:
        return int(str(v).strip())
    except ValueError as e:
        raise ValueError(f"expected an integer option, got {v!r}") from e


def opt_list(v: Any, default: list[str]) -> list[str]:
    if v is None or v == "":
        return list(default)
    if isinstance(v, list | tuple):
        return [str(x) for x in v]
    return [x.strip() for x in str(v).split(",") if x.strip()]


def get_path(obj: Any, path: str, default: Any = None) -> Any:
    """``get_path({"span": {"begin": 3}}, "span.begin") == 3``; integer parts index lists."""
    if not path:
        return default
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return default
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit():
            i = int(part)
            if not -len(cur) <= i < len(cur):
                return default
            cur = cur[i]
        else:
            return default
    return cur


def set_path(obj: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    cur = obj
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def read_label_list(path: Path, fmt: str) -> Schema:
    """Read a label list.

    Accepted forms:

    * JSON ``{"spans": [...], "relations": [...]}`` (items are names or
      ``{"name": ..., "attributes": {...}}``);
    * JSON list of names, or of objects with ``text``/``name``/``label`` (e.g. a
      doccano label export);
    * plain text, one span label per line; ``relation: NAME`` declares a relation
      label; ``#`` starts a comment.
    """
    raw = Path(path).read_text(encoding="utf-8")
    schema = Schema(format=fmt, source_path=str(path))
    try:
        data: Any = json.loads(raw)
    except ValueError:
        data = None
    if data is None:
        for line in raw.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.lower().startswith("relation:"):
                name = line.split(":", 1)[1].strip()
                if name:
                    schema.relation_types[name] = RelationType(name=name)
            else:
                schema.span_types[line] = SpanType(name=line)
        return schema

    def name_of(x: Any) -> tuple[str, dict]:
        if isinstance(x, str):
            return x, {}
        if isinstance(x, dict):
            n = x.get("name") or x.get("text") or x.get("label") or x.get("suffix_key")
            if not n:
                raise ValueError(f"label entry without a name: {x!r}")
            return str(n), x.get("attributes") or {}
        raise ValueError(f"unsupported label entry: {x!r}")

    if isinstance(data, dict):
        spans, rels = data.get("spans") or data.get("entities") or [], data.get("relations") or []
    elif isinstance(data, list):
        spans, rels = data, []
        # doccano label exports carry "type": "span" / "relation" in newer versions
        if all(isinstance(x, dict) and "type" in x for x in data):
            spans = [x for x in data if x.get("type") != "relation"]
            rels = [x for x in data if x.get("type") == "relation"]
    else:
        raise ValueError(f"{path}: expected a JSON object or list of labels")
    for x in spans:
        n, attrs = name_of(x)
        schema.span_types[n] = SpanType(name=n, attributes=attrs)
    for x in rels:
        n, attrs = name_of(x)
        schema.relation_types[n] = RelationType(name=n, attributes=attrs)
    return schema


def schema_or_infer(path: Path | None, corpus: Corpus | None, fmt: str) -> Schema:
    """Label list when given; otherwise the labels of the corpus; otherwise an open vocabulary."""
    if path is not None and Path(path).exists():
        return read_label_list(Path(path), fmt)
    if corpus is not None:
        return Schema.infer(corpus, fmt)
    return Schema(format=fmt, inferred=True, controls={"open_vocabulary": True})


def files_under(path: Path, suffixes: tuple[str, ...]) -> list[Path]:
    path = Path(path)
    if path.is_file():
        return [path]
    return sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in suffixes
                  and not any(part.startswith(".") or part == "__MACOSX" for part in p.relative_to(path).parts))

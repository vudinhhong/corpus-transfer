"""Public Python API.

>>> from corpus_transfer import load, apply_mapping, verify
>>> src, issues = load("corpus-brat", "brat")
>>> result = apply_mapping(src, "mapping.approved.json", target_schema=("labelstudio", "config.xml"))
>>> obs, _ = load("export.json", "labelstudio", schema=("labelstudio", "config.xml"))
>>> report = verify(result.expected, obs, changes=result.changes)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .adapters.base import get_adapter
from .core.mapping import ApplyResult, Change, Mapping
from .core.mapping import apply_mapping as _apply
from .core.model import Corpus, Issue, WriteResult
from .core.report import Report
from .core.schema import Schema
from .core.verify import verify as _verify

SchemaArg = Schema | tuple[str, str | Path] | None


def _schema(arg: SchemaArg, corpus: Corpus | None = None) -> Schema | None:
    if arg is None or isinstance(arg, Schema):
        return arg
    fmt, path = arg
    return get_adapter(fmt).read_schema(Path(path), corpus)


def load(path: str | Path, format: str, schema: SchemaArg = None, **options: Any) -> tuple[Corpus, list[Issue]]:
    """Read a corpus in any registered format into the internal model."""
    ad = get_adapter(format, **options)
    sch = schema if isinstance(schema, Schema) else (ad.read_schema(Path(schema[1])) if schema else None)
    rr = ad.read(Path(path), sch)
    return rr.corpus, rr.issues


def write(corpus: Corpus, path: str | Path, format: str, schema: SchemaArg = None, **options: Any) -> WriteResult:
    ad = get_adapter(format, **options)
    sch = _schema(schema, corpus)
    if sch is None:
        try:
            sch = ad.read_schema(None, corpus)
        except (ValueError, NotImplementedError):
            sch = None
    return ad.write(corpus.documents, sch, Path(path))


def apply_mapping(corpus: Corpus, mapping: Mapping | str | Path, source_schema: SchemaArg = None,
                  target_schema: SchemaArg = None) -> ApplyResult:
    m = mapping if isinstance(mapping, Mapping) else Mapping.load(mapping)
    return _apply(corpus, m, _schema(source_schema, corpus), _schema(target_schema))


def verify(expected: Corpus, observed: Corpus, changes: list[Change] | None = None,
           id_map: dict[str, str] | None = None, stage: str = "post_import") -> Report:
    v = _verify(expected, observed, stage=stage, changes=changes or [], id_map=id_map)  # type: ignore[arg-type]
    rep = Report(changes=changes or [])
    rep.add_verification(v)
    return rep.finalize()


def diff(a: Corpus, b: Corpus, mapping: Mapping | str | Path | None = None) -> Report:
    """Compare two corpora (e.g. two versions), optionally after mapping ``a``."""
    changes: list[Change] = []
    issues: list[Issue] = []
    if mapping is not None:
        res = apply_mapping(a, mapping)
        a, changes, issues = res.expected, res.changes, res.issues
    v = _verify(a, b, stage="diff", changes=changes)
    rep = Report(changes=changes, issues=issues)
    rep.add_verification(v)
    rep.verification_level = "diff"
    return rep.finalize()

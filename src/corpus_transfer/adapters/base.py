"""Adapter interface and registry.

An adapter reads/writes one external format.  It declares *capabilities*: the
structures it can read and write.  Only structures that have been exercised by
tests are declared.  Third-party adapters register through the
``corpus_transfer.adapters`` entry-point group.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from enum import Enum
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from ..core.model import Document, Issue, ReadResult, WriteResult
from ..core.schema import Schema


class Feature(str, Enum):
    SPAN_CONTIGUOUS = "span.contiguous"
    SPAN_DISCONTINUOUS = "span.discontinuous"
    SPAN_NESTED = "span.nested"
    SPAN_OVERLAP = "span.overlap"
    SPAN_ATTRIBUTE = "span.attribute"
    RELATION_BINARY_DIRECTED = "relation.binary.directed"
    RELATION_ATTRIBUTE = "relation.attribute"
    MULTI_ANNOTATOR = "document.multi_annotator"
    DOC_METADATA = "document.metadata"


class Capabilities(BaseModel):
    format: str
    profile: str
    description: str = ""
    read: list[Feature] = Field(default_factory=list)
    write: list[Feature] = Field(default_factory=list)
    offset_unit: str = "codepoint"
    #: Tool versions on which the read/write round trip has been verified by
    #: integration tests (filled from tests/integration results).
    tested_tool_versions: list[str] = Field(default_factory=list)
    options: dict[str, str] = Field(default_factory=dict)  # option name -> help
    #: Default value of each option (as text), shown in the format editor of the web UI.
    defaults: dict[str, str] = Field(default_factory=dict)
    #: What the user uploads: a hint shown next to the upload field.
    input_hint: str = ""
    #: The format has a schema/label file of its own (else a label list, see adapters._common).
    schema_hint: str = ""


class Adapter(ABC):
    """Base class.  ``options`` are free-form, adapter-specific settings."""

    name: ClassVar[str]

    def __init__(self, **options: Any) -> None:
        self.options = options

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    @abstractmethod
    def read(self, path: Path, schema: Schema | None = None) -> ReadResult: ...

    @abstractmethod
    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult: ...

    def read_schema(self, path: Path | None, corpus: Any = None) -> Schema:
        raise NotImplementedError(f"{self.name} has no schema reader")

    def prepare(self, docs: list[Document]) -> tuple[list[Document], list[Issue]]:
        """Bring the expected documents into the form this writer can represent exactly.

        Most formats keep the text verbatim and return the documents unchanged.  Token
        formats (CoNLL) cannot keep the original whitespace; they return documents whose
        text is the token sequence (offsets moved accordingly) plus a ``TEXT_NORMALIZED``
        issue, so that the expected corpus, the package and its read-back agree and the
        verification compares like with like.
        """
        return docs, []

    # helpers
    def opt(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)


_BUILTIN = {
    "brat": "corpus_transfer.adapters.brat:BratAdapter",
    "labelstudio": "corpus_transfer.adapters.labelstudio:LabelStudioAdapter",
    "inception-xmi": "corpus_transfer.adapters.inception_xmi:InceptionXmiAdapter",
    "conll": "corpus_transfer.adapters.conll:ConllAdapter",
    "hf-tokens": "corpus_transfer.adapters.conll:HfTokensAdapter",
    "json-spans": "corpus_transfer.adapters.jsonspans:JsonSpansAdapter",
    "doccano": "corpus_transfer.adapters.jsonspans:DoccanoAdapter",
    "prodigy": "corpus_transfer.adapters.jsonspans:ProdigyAdapter",
    "pubannotation": "corpus_transfer.adapters.jsonspans:PubAnnotationAdapter",
    "bioc": "corpus_transfer.adapters.bioc:BiocXmlAdapter",
}


def _load(target: str) -> type[Adapter]:
    mod, _, attr = target.partition(":")
    module = __import__(mod, fromlist=[attr])
    return getattr(module, attr)


def available_formats() -> dict[str, str]:
    found = dict(_BUILTIN)
    try:
        for ep in entry_points(group="corpus_transfer.adapters"):
            found.setdefault(ep.name, ep.value)
    except Exception:  # pragma: no cover - broken metadata should not kill the CLI
        pass
    return found


def get_adapter(fmt: str, **options: Any) -> Adapter:
    formats = available_formats()
    if fmt not in formats:
        raise KeyError(f"unknown format {fmt!r}; available: {', '.join(sorted(formats))}")
    return _load(formats[fmt])(**options)

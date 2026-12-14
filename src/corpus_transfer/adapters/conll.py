"""Token-tagged formats: CoNLL column files (BIO/IOB/BIOES) and Hugging Face token JSONL.

Profile ``conll-bio``
    One token per line, columns separated by white space (or tabs), one column
    holding the token and one the tag; blank lines end a sentence;
    ``-DOCSTART-`` lines (CoNLL-2003) or ``# newdoc id = X`` comments
    (CoNLL-U style) start a new document.  Tags follow IOB2 (``B-X``/``I-X``),
    IOB1, BIOES/BILOU (``S-``/``E-``/``U-``/``L-``) or plain IO; the reader
    accepts all of them, the writer uses the ``scheme`` option.

Profile ``hf-token-jsonl``
    One JSON record per line with a token list and a tag list (the layout of
    Hugging Face token-classification datasets such as ``conll2003`` or
    ``wikiann``); integer tags are decoded with the ``tag_names`` option.

Both formats store tokens, not text.  The reader rebuilds the text by joining
tokens with one space (and sentences with a newline for CoNLL).  The writer
first *prepares* the expected corpus in the same form (:meth:`prepare`), so the
loss of the original white space is reported once per document
(``TEXT_NORMALIZED``) instead of failing the verification of every span.
Spans that BIO tags cannot hold (discontinuous, nested or overlapping spans) and
relations block the package; span attributes are reported as errors.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..core.model import (
    Corpus,
    Document,
    Issue,
    IssueCode,
    ReadResult,
    SourceRef,
    Span,
    WriteResult,
)
from ..core.schema import Schema
from ._common import files_under, opt_int, opt_list, schema_or_infer
from .base import Adapter, Capabilities, Feature

SCHEMES = ("iob2", "iob1", "bioes", "bilou", "io")


# --- tokens
def _runs(line: str, cuts: set[int], base: int) -> list[tuple[int, int]]:
    """Non-space runs of ``line`` (absolute offsets), split again at span boundaries."""
    out: list[tuple[int, int]] = []
    i, n = 0, len(line)
    while i < n:
        if line[i].isspace():
            i += 1
            continue
        j = i
        while j < n and not line[j].isspace():
            j += 1
        start = i
        for k in range(i + 1, j):
            if base + k in cuts:
                out.append((base + start, base + k))
                start = k
        out.append((base + start, base + j))
        i = j
    return out


def tokenize(text: str, cuts: set[int] | None = None, sentence_sep: str = "\n") -> list[list[tuple[int, int]]]:
    """Sentences (one per line when ``sentence_sep`` is a newline, else one) of token offsets."""
    cuts = cuts or set()
    sents: list[list[tuple[int, int]]] = []
    if sentence_sep == "\n":
        pos = 0
        for line in text.split("\n"):
            toks = _runs(line, cuts, pos)
            if toks:
                sents.append(toks)
            pos += len(line) + 1
    else:
        toks = _runs(text, cuts, 0)
        if toks:
            sents.append(toks)
    return sents


def normalize_document(doc: Document, sentence_sep: str = "\n") -> tuple[Document, list[Issue]]:
    """Rewrite ``doc`` as tokens joined by spaces (sentences by ``sentence_sep``), moving the offsets."""
    cuts = {x for s in doc.spans for seg in s.segments for x in seg}
    sents = tokenize(doc.text, cuts, sentence_sep)
    new_of: dict[int, int] = {}
    parts: list[str] = []
    pos = 0
    for si, toks in enumerate(sents):
        if si:
            parts.append(sentence_sep)
            pos += len(sentence_sep)
        for ti, (a, b) in enumerate(toks):
            if ti:
                parts.append(" ")
                pos += 1
            for k in range(a, b):
                new_of[k] = pos + (k - a)
            parts.append(doc.text[a:b])
            pos += b - a
    text = "".join(parts)
    if text == doc.text:
        return doc, []
    issues = [Issue(code=IssueCode.TEXT_NORMALIZED, severity="warning", stage="write", document_id=doc.document_id,
                    path=doc.document_id, observed={"original_chars": len(doc.text), "token_text_chars": len(text)},
                    message="the target format keeps tokens only: white space between tokens becomes one space "
                    "and line breaks end sentences; offsets were moved to the token text")]
    spans = []
    for s in doc.spans:
        segs = []
        for a, b in s.segments:
            inside = [new_of[k] for k in range(a, b) if k in new_of]
            if not inside:
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                    document_id=doc.document_id, path=f"{doc.document_id}/spans/{s.id}",
                                    message="span covers only white space; it cannot be expressed as tokens"))
                break
            segs.append((min(inside), max(inside) + 1))
        else:
            spans.append(s.model_copy(update={"segments": segs}))
    return doc.model_copy(update={"text": text, "spans": spans}), issues


def encode(tokens: list[tuple[int, int]], spans: list[tuple[int, int, str]], scheme: str) -> list[str]:
    """Tags for one sentence; ``spans`` are non-overlapping and aligned to token boundaries."""
    tags = ["O"] * len(tokens)
    index_start = {a: i for i, (a, _) in enumerate(tokens)}
    index_end = {b: i for i, (_, b) in enumerate(tokens)}
    prev_end_label: dict[int, str] = {}
    for a, b, label in sorted(spans):
        i, j = index_start[a], index_end[b]
        n = j - i + 1
        for k in range(i, j + 1):
            if scheme == "io":
                tags[k] = f"I-{label}"
            elif scheme == "iob1":
                first = k == i and prev_end_label.get(i - 1) == label
                tags[k] = f"B-{label}" if first else f"I-{label}"
            elif scheme in ("bioes", "bilou"):
                single, end = ("S", "E") if scheme == "bioes" else ("U", "L")
                tags[k] = (f"{single}-{label}" if n == 1 else f"B-{label}" if k == i
                           else f"{end}-{label}" if k == j else f"I-{label}")
            else:
                tags[k] = f"B-{label}" if k == i else f"I-{label}"
        prev_end_label[j] = label
    return tags


def decode(tags: list[str]) -> list[tuple[int, int, str]]:
    """Token spans ``(first, last_inclusive, label)`` from tags in any of the supported schemes."""
    out: list[tuple[int, int, str]] = []
    cur: list[Any] | None = None  # [first, last, label]

    def close() -> None:
        nonlocal cur
        if cur is not None:
            out.append((cur[0], cur[1], cur[2]))
            cur = None

    for i, tag in enumerate(tags):
        tag = tag.strip()
        if not tag or tag == "O" or tag == "_":
            close()
            continue
        if len(tag) > 2 and tag[1] in "-_" and tag[0] in "BIESLU":
            p, label = tag[0], tag[2:]
        else:
            p, label = "I", tag
        if p == "B":
            close()
            cur = [i, i, label]
        elif p in "SU":
            close()
            out.append((i, i, label))
        elif p in "EL":
            if cur is not None and cur[2] == label:
                cur[1] = i
                close()
            else:
                close()
                out.append((i, i, label))
        else:  # I or bare label
            if cur is not None and cur[2] == label:
                cur[1] = i
            else:
                close()
                cur = [i, i, label]
    close()
    return out


def _check_writable(doc: Document, res: WriteResult, sentence_sep: str) -> list[tuple[int, int, str]]:
    """Spans that BIO tags can hold; everything else is reported."""
    did = doc.document_id
    ok: list[tuple[int, int, str, str]] = []
    for s in sorted(doc.spans, key=lambda s: (s.start, -s.end, s.label, s.id)):
        path = f"{did}/spans/{s.id}"
        if len(s.segments) != 1:
            res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                    document_id=did, path=path, observed="span.discontinuous",
                                    message="token tags cannot hold a discontinuous span; span not written"))
            continue
        a, b = s.segments[0]
        if sentence_sep in doc.text[a:b]:
            res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                    document_id=did, path=path, observed="span.cross_sentence",
                                    message="span crosses a sentence boundary (line break); span not written"))
            continue
        if ok and a < ok[-1][1]:
            res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                    document_id=did, path=path,
                                    observed="span.nested" if b <= ok[-1][1] else "span.overlap",
                                    message=f"token tags allow one label per token; span overlaps {ok[-1][3]} "
                                    "and was not written (drop one of the labels in the mapping)"))
            continue
        if s.attributes:
            res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="error", stage="write",
                                    document_id=did, path=path, observed=sorted(s.attributes),
                                    message="token tags cannot hold span attributes; attributes not written"))
        ok.append((a, b, s.label, s.id))
    for r in doc.relations:
        res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                document_id=did, path=f"{did}/relations/{r.id}", observed="relation.binary.directed",
                                message="token tags cannot hold relations; drop relation labels in the mapping"))
    return [(a, b, label) for a, b, label, _ in ok]


def _sentence_tags(doc: Document, spans: list[tuple[int, int, str]], scheme: str,
                   sentence_sep: str) -> list[tuple[list[str], list[str]]]:
    cuts = {x for a, b, _ in spans for x in (a, b)}
    out = []
    for toks in tokenize(doc.text, cuts, sentence_sep):
        lo, hi = toks[0][0], toks[-1][1]
        inside = [(a, b, label) for a, b, label in spans if lo <= a and b <= hi]
        out.append(([doc.text[a:b] for a, b in toks], encode(toks, inside, scheme)))
    return out


def build_document(doc_id: str, sentences: list[tuple[list[str], list[str]]], sentence_sep: str,
                   origin_file: str, meta: dict[str, Any] | None = None) -> Document:
    parts: list[str] = []
    spans: list[Span] = []
    pos = 0
    for si, (tokens, tags) in enumerate(sentences):
        if si:
            parts.append(sentence_sep)
            pos += len(sentence_sep)
        offs = []
        for ti, tok in enumerate(tokens):
            if ti:
                parts.append(" ")
                pos += 1
            offs.append((pos, pos + len(tok)))
            parts.append(tok)
            pos += len(tok)
        for first, last, label in decode(tags):
            sid = f"T{len(spans) + 1}"
            spans.append(Span(id=sid, label=label, segments=[(offs[first][0], offs[last][1])],
                              origin=SourceRef(file=origin_file, locator=f"sentence {si + 1}, token {first + 1}")))
    return Document(document_id=doc_id, text="".join(parts), spans=spans, meta=meta or {})


def _safe_rel(doc_id: str, used: set[str]) -> str:
    parts = [p for p in doc_id.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    clean = "/".join("".join(c if c.isalnum() or c in "-_.@ " else "_" for c in p) for p in parts) or "doc"
    name, k = clean, 1
    while name in used:
        k += 1
        name = f"{clean}_{k}"
    used.add(name)
    return name


# --- CoNLL
class ConllAdapter(Adapter):
    name = "conll"
    sentence_sep = "\n"
    DEFAULTS = {"sep": "auto", "token_col": "0", "tag_col": "-1", "scheme": "iob2", "doc_split": "docstart",
                "layout": "per-document", "extensions": ".conll,.conll03,.conllx,.iob,.iob2,.bio,.bioes,.tsv,.txt"}

    def o(self, key: str) -> str:
        v = self.opt(key)
        return str(v) if v not in (None, "") else self.DEFAULTS[key]

    def capabilities(self) -> Capabilities:
        return Capabilities(
            format=self.name, profile="conll-bio",
            description="CoNLL-style token/tag columns (CoNLL-2003, IOB/IOB2/BIOES), sentences separated by blank lines",
            read=[Feature.SPAN_CONTIGUOUS], write=[Feature.SPAN_CONTIGUOUS], offset_unit="token",
            options={"sep": "column separator: auto (any white space) | tab | space",
                     "token_col": "column of the token (0-based; negative counts from the end)",
                     "tag_col": "column of the tag (default -1, the last column)",
                     "scheme": "tag scheme written: iob2 | iob1 | bioes | bilou | io (any is read)",
                     "doc_split": "documents: docstart (-DOCSTART- / # newdoc lines, else one per file) | "
                                  "file | sentence",
                     "layout": "write: per-document (one file per document, keeps ids) | single (corpus.conll)",
                     "extensions": "file name endings read from a folder (comma separated)"},
            defaults=dict(self.DEFAULTS),
            input_hint="A .conll/.txt/.tsv file, or a ZIP with several of them.",
            schema_hint="Optional label list (.txt one label per line, or JSON).",
        )

    def read_schema(self, path: Path | None, corpus: Corpus | None = None) -> Schema:
        return schema_or_infer(path, corpus, self.name)

    def prepare(self, docs: list[Document]) -> tuple[list[Document], list[Issue]]:
        out, issues = [], []
        for d in docs:
            nd, iss = normalize_document(d, self.sentence_sep)
            out.append(nd)
            issues += iss
        return out, issues

    # --- read
    def _cols(self, line: str) -> list[str]:
        sep = self.o("sep")
        if sep == "tab":
            return line.split("\t")
        if sep == "space":
            return line.split(" ")
        return line.split()

    def read(self, path: Path, schema: Schema | None = None) -> ReadResult:
        path = Path(path)
        exts = tuple(e.lower() if e.startswith(".") else "." + e.lower() for e in opt_list(self.opt("extensions"),
                     self.DEFAULTS["extensions"].split(",")))
        files = files_under(path, exts)
        root = path if path.is_dir() else path.parent
        tcol, gcol = opt_int(self.opt("token_col"), 0), opt_int(self.opt("tag_col"), -1)
        split = self.o("doc_split")
        if split not in ("docstart", "file", "sentence"):
            raise ValueError(f"doc_split must be docstart, file or sentence, not {split!r}")
        docs: list[Document] = []
        issues: list[Issue] = []
        for f in files:
            rel = f.relative_to(root).with_suffix("").as_posix()
            groups: list[tuple[str | None, list[tuple[list[str], list[str]]]]] = [(None, [])]
            toks: list[str] = []
            tags: list[str] = []

            def end_sentence(groups: list = groups) -> None:
                nonlocal toks, tags
                if toks:
                    groups[-1][1].append((toks, tags))
                    if split == "sentence":
                        groups.append((None, []))
                toks, tags = [], []

            with open(f, encoding="utf-8-sig", newline="") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    line = raw.rstrip("\r\n")
                    if not line.strip():
                        end_sentence()
                        continue
                    if line.startswith("-DOCSTART-") or line.startswith("# newdoc"):
                        end_sentence()
                        if split != "file":
                            did = line.split("=", 1)[1].strip() if "id =" in line or "id=" in line else None
                            if groups[-1][1] or groups[-1][0] is not None:
                                groups.append((did, []))
                            else:
                                groups[-1] = (did, [])
                        continue
                    if line.startswith("#"):
                        continue
                    cols = self._cols(line)
                    try:
                        tok, tag = cols[tcol], cols[gcol]
                    except IndexError:
                        issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                            document_id=rel, message=f"line has {len(cols)} column(s); expected the "
                                            f"token in column {tcol} and the tag in column {gcol}",
                                            origin=SourceRef(file=f.name, locator=f"line {lineno}")))
                        continue
                    toks.append(tok)
                    tags.append(tag)
                end_sentence()
            groups = [g for g in groups if g[1]]
            for n, (did, sents) in enumerate(groups, start=1):
                doc_id = did or (rel if len(groups) == 1 else f"{rel}-{n:04d}")
                docs.append(build_document(doc_id, sents, self.sentence_sep, f.name, {"source_file": f.name}))
        if not files:
            issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                message=f"no CoNLL file found (looked for {', '.join(exts)})"))
        return ReadResult(corpus=Corpus(documents=docs), issues=issues)

    # --- write
    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        scheme = self.o("scheme").lower()
        if scheme not in SCHEMES:
            raise ValueError(f"unknown tag scheme {scheme!r}; use one of {', '.join(SCHEMES)}")
        sep = "\t" if self.o("sep") == "tab" else " "
        res = WriteResult()
        if self.o("layout") not in ("per-document", "single"):
            raise ValueError(f"layout must be per-document or single, not {self.o('layout')!r}")
        single = self.o("layout") == "single"
        blocks: list[str] = []
        used: set[str] = set()
        for _n, doc in enumerate(sorted(docs, key=lambda d: d.document_id), start=1):
            spans = _check_writable(doc, res, self.sentence_sep)
            lines: list[str] = []
            for tokens, tags in _sentence_tags(doc, spans, scheme, self.sentence_sep):
                lines += [f"{t}{sep}{g}" for t, g in zip(tokens, tags, strict=False)] + [""]
            if single:
                blocks.append(f"# newdoc id = {doc.document_id}\n" + "\n".join(lines))
                res.id_map[doc.document_id] = doc.document_id
            else:
                rel = _safe_rel(doc.document_id, used)
                target = out / f"{rel}.conll"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("\n".join(lines), encoding="utf-8", newline="\n")
                res.files.append(str(target))
                res.id_map[doc.document_id] = rel
        if single:
            target = out / "corpus.conll"
            target.write_text("\n".join(blocks), encoding="utf-8", newline="\n")
            res.files.append(str(target))
        return res


# --- HF JSONL
class HfTokensAdapter(ConllAdapter):
    """``{"id": ..., "tokens": [...], "ner_tags": [...]}`` per line (Hugging Face token classification)."""

    name = "hf-tokens"
    sentence_sep = " "
    DEFAULTS = {"id_field": "id", "tokens_field": "tokens", "tags_field": "ner_tags", "tag_names": "",
                "scheme": "iob2", "extensions": ".jsonl,.json"}

    def capabilities(self) -> Capabilities:
        return Capabilities(
            format=self.name, profile="hf-token-jsonl",
            description="JSON Lines with a token list and a BIO tag list per record (Hugging Face datasets)",
            read=[Feature.SPAN_CONTIGUOUS], write=[Feature.SPAN_CONTIGUOUS], offset_unit="token",
            options={"id_field": "field with the record id", "tokens_field": "field with the token list",
                     "tags_field": "field with the tag list (strings, or integers decoded with tag_names)",
                     "tag_names": "comma-separated tag names for integer tags, e.g. O,B-PER,I-PER,B-ORG,I-ORG",
                     "scheme": "tag scheme written: iob2 | iob1 | bioes | bilou | io",
                     "extensions": "file name endings read from a folder"},
            defaults=dict(self.DEFAULTS),
            input_hint="A .jsonl file (or a ZIP of them) with tokens and tags per line.",
            schema_hint="Optional label list (.txt one label per line, or JSON).",
        )

    def read(self, path: Path, schema: Schema | None = None) -> ReadResult:
        path = Path(path)
        files = files_under(path, tuple(opt_list(self.opt("extensions"), [".jsonl", ".json"])))
        root = path if path.is_dir() else path.parent
        names = opt_list(self.opt("tag_names"), [])
        idf, tkf, tgf = self.o("id_field"), self.o("tokens_field"), self.o("tags_field")
        docs: list[Document] = []
        issues: list[Issue] = []
        for f in files:
            rel = f.relative_to(root).with_suffix("").as_posix()
            with open(f, encoding="utf-8-sig") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if not line.strip():
                        continue
                    ref = SourceRef(file=f.name, locator=f"line {lineno}")
                    try:
                        rec = json.loads(line)
                        toks = [str(t) for t in rec[tkf]]
                        raw = rec[tgf]
                        tags = [names[t] if isinstance(t, int) and names else str(t) for t in raw]
                        if any(isinstance(t, int) for t in raw) and not names:
                            raise ValueError("integer tags need the tag_names option")
                        if len(toks) != len(tags):
                            raise ValueError(f"{len(toks)} tokens but {len(tags)} tags")
                    except (ValueError, KeyError, TypeError, IndexError) as e:
                        issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                            message=f"cannot read record: {e}", origin=ref))
                        continue
                    did = str(rec.get(idf)) if rec.get(idf) not in (None, "") else f"{rel}-{lineno:05d}"
                    docs.append(build_document(did, [(toks, tags)], " ", f.name, {"source_file": f.name}))
        return ReadResult(corpus=Corpus(documents=docs), issues=issues)

    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        scheme = self.o("scheme").lower()
        if scheme not in SCHEMES:
            raise ValueError(f"unknown tag scheme {scheme!r}")
        res = WriteResult()
        rows = []
        for doc in sorted(docs, key=lambda d: d.document_id):
            spans = _check_writable(doc, res, "\n")
            sents = _sentence_tags(doc, spans, scheme, " ")
            toks = [t for s in sents for t in s[0]]
            tags = [g for s in sents for g in s[1]]
            rows.append(json.dumps({self.o("id_field"): doc.document_id, self.o("tokens_field"): toks,
                                    self.o("tags_field"): tags}, ensure_ascii=False))
            res.id_map[doc.document_id] = doc.document_id
        target = out / "data.jsonl"
        target.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")
        res.files.append(str(target))
        return res

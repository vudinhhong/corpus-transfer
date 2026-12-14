"""JSON formats with character-offset spans: a configurable reader/writer and presets.

``json-spans`` is driven entirely by its options (field names, dotted paths,
offset unit, how relations point at spans), so a new JSON/JSONL format can be
*defined* without code: the web UI stores such a definition and runs use it.

Presets (the same class with other default options):

* ``doccano`` -- doccano JSONL; relation-extraction export
  ``{"text", "entities": [{"id", "label", "start_offset", "end_offset"}],
  "relations": [{"id", "from_id", "to_id", "type"}]}``; the sequence-labelling
  export ``{"text", "label": [[start, end, "LABEL"], ...]}`` is also read;
* ``prodigy`` -- Prodigy / spaCy JSONL ``{"text", "spans": [{"start", "end",
  "label"}], "relations": [{"head_span", "child_span", "label"}]}``;
* ``pubannotation`` -- PubAnnotation JSON ``{"text", "denotations": [{"id",
  "span": {"begin", "end"}, "obj"}], "relations": [{"id", "subj", "obj",
  "pred"}], "attributes": [{"subj", "pred", "obj"}]}``.

Input may be a ``.jsonl`` file (one record per line), a ``.json`` file (one
record, a list of records, or an object holding the list under
``records_field``) or a folder/ZIP of such files.  Fields of a record that the
profile does not use are kept in the document metadata and written back.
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
    Relation,
    SourceRef,
    Span,
    WriteResult,
)
from ..core.offsets import UNITS, OffsetConverter, OffsetError
from ..core.schema import Schema
from ._common import files_under, get_path, opt_bool, schema_or_infer, set_path
from .base import Adapter, Capabilities, Feature

EXTRA_KEY = "extra_fields"

OPTION_HELP = {
    "container": "how records are written: jsonl (one per line) | json (one array) | json-files (one file each). "
                 "Reading detects the layout from each file.",
    "records_field": "JSON files holding an object: field with the list of records (empty: the object is one record)",
    "id_field": "field with the document id (empty or missing: file name and line number)",
    "text_field": "field with the document text",
    "spans_field": "field with the list of spans",
    "span_style": "object (each span is an object) | triple (each span is [start, end, label])",
    "span_id": "span field with its id (empty: ids are generated)",
    "span_start": "span field (dotted path) with the start offset",
    "span_end": "span field (dotted path) with the end offset",
    "span_label": "span field with the label",
    "span_attributes": "span field holding an object of attributes (empty: none)",
    "end_inclusive": "true when the end offset points at the last character instead of after it",
    "relations_field": "field with the list of relations (empty: the format has no relations)",
    "rel_id": "relation field with its id",
    "rel_source": "relation field naming the source (head) span",
    "rel_target": "relation field naming the target (child) span",
    "rel_label": "relation field with the label",
    "rel_endpoint": "id (endpoints hold span ids) | span (endpoints hold span objects with start/end)",
    "attributes_field": "record field with a list of {subj, pred, obj} span attributes (PubAnnotation); empty: none",
    "numeric_ids": "write span/relation ids as numbers 1, 2, ... (doccano expects integers)",
    "offset_unit": "how offsets are counted: codepoint | utf16 (JavaScript tools) | utf8 (bytes)",
}

GENERIC = {
    "container": "jsonl", "records_field": "", "id_field": "id", "text_field": "text", "spans_field": "spans",
    "span_style": "object", "span_id": "id", "span_start": "start", "span_end": "end", "span_label": "label",
    "span_attributes": "", "end_inclusive": "false", "relations_field": "relations", "rel_id": "id",
    "rel_source": "source", "rel_target": "target", "rel_label": "label", "rel_endpoint": "id",
    "attributes_field": "", "numeric_ids": "false", "offset_unit": "codepoint",
}


class JsonSpansAdapter(Adapter):
    name = "json-spans"
    profile = "json-spans"
    description = "Configurable JSON / JSON Lines with character-offset spans and optional relations"
    DEFAULTS: dict[str, str] = GENERIC

    def o(self, key: str) -> str:
        v = self.opt(key)
        return str(v) if v is not None else self.DEFAULTS.get(key, GENERIC[key])

    def capabilities(self) -> Capabilities:
        feats = [Feature.SPAN_CONTIGUOUS, Feature.SPAN_NESTED, Feature.SPAN_OVERLAP]
        if self.o("span_attributes") or self.o("attributes_field"):
            feats.append(Feature.SPAN_ATTRIBUTE)
        if self.o("relations_field"):
            feats.append(Feature.RELATION_BINARY_DIRECTED)
        return Capabilities(format=self.name, profile=self.profile, description=self.description, read=feats,
                            write=feats, offset_unit=self.o("offset_unit"), options=dict(OPTION_HELP),
                            defaults={k: self.DEFAULTS.get(k, v) for k, v in GENERIC.items()},
                            input_hint="A .jsonl or .json file, or a ZIP with several of them.",
                            schema_hint="Optional label list (.txt one label per line, or JSON).")

    def read_schema(self, path: Path | None, corpus: Corpus | None = None) -> Schema:
        return schema_or_infer(path, corpus, self.name)

    # --- read
    def _records(self, f: Path, issues: list[Issue]) -> Iterable[tuple[str, dict[str, Any]]]:
        """``(locator, record)`` pairs of one file."""
        raw = f.read_text(encoding="utf-8-sig")
        stripped = raw.lstrip()
        if f.suffix.lower() == ".jsonl" or (stripped.startswith("{") and "\n{" in stripped.rstrip()
                                             and not _is_json(stripped)):
            for lineno, line in enumerate(raw.splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError as e:
                    issues.append(_err(f, f"line {lineno}", f"invalid JSON: {e}"))
                    continue
                if isinstance(rec, dict):
                    yield f"line {lineno}", rec
                else:
                    issues.append(_err(f, f"line {lineno}", "a record must be a JSON object"))
            return
        try:
            data = json.loads(raw)
        except ValueError as e:
            issues.append(_err(f, None, f"invalid JSON: {e}"))
            return
        field = self.o("records_field")
        if isinstance(data, dict) and field:
            data = get_path(data, field, [])
        if isinstance(data, dict):
            yield "record", data
        elif isinstance(data, list):
            for i, rec in enumerate(data):
                if isinstance(rec, dict):
                    yield f"[{i}]", rec
                else:
                    issues.append(_err(f, f"[{i}]", "a record must be a JSON object"))
        else:
            issues.append(_err(f, None, "expected a JSON object or a list of objects"))

    def _raw_spans(self, rec: dict[str, Any]) -> list[tuple[Any, Any, Any, Any, dict]]:
        """``(id, start, end, label, attributes)`` of a record."""
        items = get_path(rec, self.o("spans_field"), None) or []
        out = []
        if self.o("span_style") == "triple":
            for x in items:
                if isinstance(x, list | tuple) and len(x) >= 3:
                    out.append((None, x[0], x[1], x[2], {}))
                else:
                    out.append((None, None, None, None, {"__bad__": x}))
            return out
        ak = self.o("span_attributes")
        for x in items:
            if not isinstance(x, dict):
                out.append((None, None, None, None, {"__bad__": x}))
                continue
            attrs = get_path(x, ak, {}) if ak else {}
            out.append((get_path(x, self.o("span_id")) if self.o("span_id") else None,
                        get_path(x, self.o("span_start")), get_path(x, self.o("span_end")),
                        get_path(x, self.o("span_label")), attrs if isinstance(attrs, dict) else {}))
        return out

    def _used_fields(self) -> set[str]:
        keys = {self.o(k).split(".")[0] for k in ("id_field", "text_field", "spans_field", "relations_field",
                                                   "attributes_field") if self.o(k)}
        return keys

    def read(self, path: Path, schema: Schema | None = None) -> ReadResult:
        path = Path(path)
        unit = self.o("offset_unit")
        if unit not in UNITS:
            raise ValueError(f"unknown offset unit {unit!r}; use one of {', '.join(UNITS)}")
        incl = opt_bool(self.o("end_inclusive"))
        files = files_under(path, (".jsonl", ".json"))
        root = path if path.is_dir() else path.parent
        docs: list[Document] = []
        issues: list[Issue] = []
        if not files:
            issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                message="no .json or .jsonl file found"))
        used = self._used_fields()
        for f in files:
            rel = f.relative_to(root).with_suffix("").as_posix()
            recs = list(self._records(f, issues))
            for loc, rec in recs:
                text = get_path(rec, self.o("text_field"))
                did = get_path(rec, self.o("id_field")) if self.o("id_field") else None
                if did in (None, ""):
                    did = rel if len(recs) == 1 else f"{rel}:{loc.replace('line ', '').strip('[]')}"
                did = str(did)
                if not isinstance(text, str):
                    issues.append(_err(f, loc, f"record has no text in field {self.o('text_field')!r}", did))
                    continue
                doc = Document(document_id=did, text=text, meta={"source_file": f.name})
                extra = {k: v for k, v in rec.items() if k not in used}
                if extra:
                    doc.meta[EXTRA_KEY] = extra
                conv = OffsetConverter(text, unit) if unit != "codepoint" else None
                self._read_spans(doc, rec, f, loc, conv, incl, issues)
                self._read_attributes(doc, rec, f, loc, issues)
                self._read_relations(doc, rec, f, loc, issues)
                docs.append(doc)
        return ReadResult(corpus=Corpus(documents=docs), issues=issues)

    def _read_spans(self, doc: Document, rec: dict, f: Path, loc: str, conv: OffsetConverter | None, incl: bool,
                    issues: list[Issue]) -> None:
        seen: set[str] = set()
        for n, (sid, st, en, label, attrs) in enumerate(self._raw_spans(rec), start=1):
            ref = SourceRef(file=f.name, locator=f"{loc} span {n}", original_id=None if sid is None else str(sid))
            if "__bad__" in attrs or not isinstance(st, int) or not isinstance(en, int) or label in (None, ""):
                issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=ref,
                                    message="span needs integer start/end and a label "
                                    f"({self.o('span_start')}, {self.o('span_end')}, {self.o('span_label')})"))
                continue
            if incl:
                en += 1
            try:
                if conv is not None:
                    st, en = conv.to_codepoint(st), conv.to_codepoint(en)
            except OffsetError as e:
                issues.append(Issue(code=IssueCode.INVALID_OFFSET, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=ref, observed=[st, en], message=str(e)))
                continue
            span_id = str(sid) if sid is not None else f"T{n}"
            if span_id in seen:
                issues.append(Issue(code=IssueCode.DUPLICATE_ID, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=ref, message=f"duplicate span id {span_id}"))
                continue
            seen.add(span_id)
            clean = {str(k): v for k, v in attrs.items() if isinstance(v, str | bool | int | float | list)}
            doc.spans.append(Span(id=span_id, label=str(label), segments=[(st, en)], attributes=clean, origin=ref))

    def _read_attributes(self, doc: Document, rec: dict, f: Path, loc: str, issues: list[Issue]) -> None:
        field = self.o("attributes_field")
        if not field:
            return
        idx = doc.span_index()
        for a in get_path(rec, field, None) or []:
            if not isinstance(a, dict) or str(a.get("subj")) not in idx:
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=SourceRef(file=f.name, locator=loc),
                                    observed=a, message="attribute does not point to a span of this document"))
                continue
            val = a.get("obj", True)
            idx[str(a["subj"])].attributes[str(a.get("pred"))] = val if isinstance(val, str | bool | int | float) \
                else json.dumps(val, ensure_ascii=False)

    def _read_relations(self, doc: Document, rec: dict, f: Path, loc: str, issues: list[Issue]) -> None:
        field = self.o("relations_field")
        if not field:
            return
        by_offsets: dict[tuple[int, int], list[Span]] = {}
        for s in doc.spans:
            by_offsets.setdefault(s.segments[0], []).append(s)
        by_id = doc.span_index()
        mode = self.o("rel_endpoint")

        def endpoint(v: Any) -> str | None:
            if mode == "span":
                if not isinstance(v, dict):
                    return None
                key = (get_path(v, self.o("span_start")), get_path(v, self.o("span_end")))
                if opt_bool(self.o("end_inclusive")) and isinstance(key[1], int):
                    key = (key[0], key[1] + 1)
                cands = by_offsets.get(key, [])  # type: ignore[arg-type]
                lab = get_path(v, self.o("span_label"))
                if lab is not None:
                    cands = [s for s in cands if s.label == str(lab)] or cands
                return cands[0].id if len(cands) == 1 else None
            return str(v) if v is not None and str(v) in by_id else None

        for n, r in enumerate(get_path(rec, field, None) or [], start=1):
            ref = SourceRef(file=f.name, locator=f"{loc} relation {n}")
            if not isinstance(r, dict):
                issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=ref, message="a relation must be an object"))
                continue
            src, tgt = endpoint(get_path(r, self.o("rel_source"))), endpoint(get_path(r, self.o("rel_target")))
            rid = get_path(r, self.o("rel_id")) if self.o("rel_id") else None
            rid = str(rid) if rid is not None else f"R{n}"
            label = get_path(r, self.o("rel_label"))
            if src is None or tgt is None or label in (None, ""):
                issues.append(Issue(code=IssueCode.DANGLING_RELATION, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, path=f"{doc.document_id}/relations/{rid}", origin=ref,
                                    message="relation endpoint does not match exactly one span, or it has no label"))
                continue
            doc.relations.append(Relation(id=f"rel:{rid}" if rid in by_id else rid, label=str(label), source=src,
                                          target=tgt, origin=ref))

    # --- write
    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        res = WriteResult()
        unit, incl, numeric = self.o("offset_unit"), opt_bool(self.o("end_inclusive")), opt_bool(self.o("numeric_ids"))
        has_attrs = bool(self.o("span_attributes") or self.o("attributes_field"))
        records: list[tuple[str, dict[str, Any]]] = []
        for doc in sorted(docs, key=lambda d: d.document_id):
            conv = OffsetConverter(doc.text, unit) if unit != "codepoint" else None
            rec: dict[str, Any] = dict(doc.meta.get(EXTRA_KEY) or {})
            if self.o("id_field"):
                set_path(rec, self.o("id_field"), doc.document_id)
            set_path(rec, self.o("text_field"), doc.text)
            ids: dict[str, Any] = {}
            spans_out: list[Any] = []
            attr_list: list[dict[str, Any]] = []
            for s in sorted(doc.spans, key=lambda s: (s.start, s.end, s.label, s.id)):
                path = f"{doc.document_id}/spans/{s.id}"
                if len(s.segments) != 1:
                    res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=path, observed="span.discontinuous",
                                            message=f"{self.name} spans are contiguous; span not written"))
                    continue
                st, en = s.segments[0]
                if conv is not None:
                    st, en = conv.from_codepoint(st), conv.from_codepoint(en)
                if incl:
                    en -= 1
                sid: Any = len(ids) + 1 if numeric else s.id
                ids[s.id] = sid
                if s.attributes and not has_attrs:
                    res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=path, observed=sorted(s.attributes),
                                            message=f"this {self.name} profile has no place for span attributes"))
                if self.o("span_style") == "triple":
                    spans_out.append([st, en, s.label])
                    continue
                obj: dict[str, Any] = {}
                if self.o("span_id"):
                    set_path(obj, self.o("span_id"), sid)
                set_path(obj, self.o("span_start"), st)
                set_path(obj, self.o("span_end"), en)
                set_path(obj, self.o("span_label"), s.label)
                if s.attributes and self.o("span_attributes"):
                    set_path(obj, self.o("span_attributes"), dict(s.attributes))
                elif s.attributes and self.o("attributes_field"):
                    for k, v in sorted(s.attributes.items()):
                        attr_list.append({"id": f"A{len(attr_list) + 1}", "subj": sid, "pred": k, "obj": v})
                spans_out.append(obj)
            set_path(rec, self.o("spans_field"), spans_out)
            if attr_list:
                set_path(rec, self.o("attributes_field"), attr_list)
            rels_out = []
            for n, r in enumerate(doc.relations, start=1):
                path = f"{doc.document_id}/relations/{r.id}"
                if not self.o("relations_field") or self.o("span_style") == "triple" and \
                        self.o("rel_endpoint") == "id":
                    res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=path, observed="relation.binary.directed",
                                            message=f"this {self.name} profile has no relations; drop relation labels "
                                            "in the mapping"))
                    continue
                if r.source not in ids or r.target not in ids:
                    res.issues.append(Issue(code=IssueCode.DANGLING_RELATION, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=path,
                                            message="relation endpoint was not written; relation skipped"))
                    continue
                if r.attributes:
                    res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=path, observed="relation.attribute",
                                            message="relation attributes are not supported by this profile"))
                ro: dict[str, Any] = {}
                if self.o("rel_id"):
                    set_path(ro, self.o("rel_id"), n if numeric else r.id)
                if self.o("rel_endpoint") == "span":
                    idx = doc.span_index()
                    for key, sid in ((self.o("rel_source"), r.source), (self.o("rel_target"), r.target)):
                        sp = idx[sid]
                        a, b = sp.segments[0]
                        if conv is not None:
                            a, b = conv.from_codepoint(a), conv.from_codepoint(b)
                        ep: dict[str, Any] = {}
                        set_path(ep, self.o("span_start"), a)
                        set_path(ep, self.o("span_end"), b - 1 if incl else b)
                        set_path(ep, self.o("span_label"), sp.label)
                        set_path(ro, key, ep)
                else:
                    set_path(ro, self.o("rel_source"), ids[r.source])
                    set_path(ro, self.o("rel_target"), ids[r.target])
                set_path(ro, self.o("rel_label"), r.label)
                rels_out.append(ro)
            if self.o("relations_field"):
                set_path(rec, self.o("relations_field"), rels_out)
            records.append((doc.document_id, rec))
            res.id_map[doc.document_id] = doc.document_id
        self._dump(records, out, res)
        return res

    def _dump(self, records: list[tuple[str, dict[str, Any]]], out: Path, res: WriteResult) -> None:
        container = self.o("container")
        if container == "json-files":
            used: set[str] = set()
            for did, rec in records:
                base = "".join(c if c.isalnum() or c in "-_." else "_" for c in did) or "doc"
                name, k = base, 1
                while name in used:
                    k += 1
                    name = f"{base}_{k}"
                used.add(name)
                p = out / f"{name}.json"
                p.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
                res.files.append(str(p))
                if not self.o("id_field"):
                    res.id_map[did] = name
        elif container == "json":
            p = out / "data.json"
            data: Any = [r for _, r in records]
            if self.o("records_field"):
                wrapper: dict[str, Any] = {}
                set_path(wrapper, self.o("records_field"), data)
                data = wrapper
            p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            res.files.append(str(p))
        else:
            p = out / "data.jsonl"
            p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for _, r in records), encoding="utf-8")
            res.files.append(str(p))
        if not self.o("id_field") and container != "json-files":
            for i, (did, _) in enumerate(records, start=1):
                res.id_map[did] = f"data:{i}" if container == "jsonl" else f"data:{i - 1}"


def _is_json(s: str) -> bool:
    try:
        json.loads(s)
        return True
    except ValueError:
        return False


def _err(f: Path, loc: str | None, msg: str, doc_id: str | None = None) -> Issue:
    return Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source", document_id=doc_id,
                 message=msg, origin=SourceRef(file=f.name, locator=loc))


# --- presets
class DoccanoAdapter(JsonSpansAdapter):
    name = "doccano"
    profile = "doccano-jsonl"
    description = "doccano JSONL (relation-extraction export with entities/relations; sequence-labelling 'label' lists)"
    DEFAULTS = {**GENERIC, "spans_field": "entities", "span_start": "start_offset", "span_end": "end_offset",
                "rel_source": "from_id", "rel_target": "to_id", "rel_label": "type", "numeric_ids": "true"}

    def _raw_spans(self, rec: dict[str, Any]) -> list[tuple[Any, Any, Any, Any, dict]]:
        if self.o("spans_field") == "entities" and "entities" not in rec:
            # sequence-labelling export: "label" (or older "labels") is a list of [start, end, label]
            items = rec.get("label", rec.get("labels")) or []
            return [(None, x[0], x[1], x[2], {}) if isinstance(x, list) and len(x) >= 3
                    else (None, None, None, None, {"__bad__": x}) for x in items]
        return super()._raw_spans(rec)

    def _used_fields(self) -> set[str]:
        return super()._used_fields() | {"label", "labels"}


class ProdigyAdapter(JsonSpansAdapter):
    name = "prodigy"
    profile = "prodigy-jsonl"
    description = "Prodigy / spaCy JSONL (spans with start/end/label; relations with head_span/child_span)"
    DEFAULTS = {**GENERIC, "span_id": "", "rel_id": "", "rel_source": "head_span", "rel_target": "child_span",
                "rel_endpoint": "span"}


class PubAnnotationAdapter(JsonSpansAdapter):
    name = "pubannotation"
    profile = "pubannotation-json"
    description = "PubAnnotation JSON (denotations, relations, attributes), one document per file or a list"
    DEFAULTS = {**GENERIC, "container": "json-files", "id_field": "sourceid", "spans_field": "denotations",
                "span_start": "span.begin", "span_end": "span.end", "span_label": "obj", "rel_source": "subj",
                "rel_target": "obj", "rel_label": "pred", "attributes_field": "attributes"}

"""BRAT standoff adapter (``.txt`` + ``.ann`` pairs, optional ``annotation.conf``).

Supported profile ``brat-standoff``:

* text-bound annotations ``T`` (contiguous and discontinuous ``0 3;5 8``);
* binary relations ``R`` (roles kept, e.g. ``Arg1``/``Arg2``);
* attributes ``A``/``M`` on text-bound annotations (binary or valued).

Events ``E``, normalisations ``N``, equivalences ``*`` and attributes on
relations/events are reported as ``UNSUPPORTED_STRUCTURE`` with a reference to
the source line; they are never silently dropped.  Notes ``#`` are ignored with
an ``info`` issue.

BRAT offsets are Unicode code points over the raw text file (newlines kept as
they are, so ``CRLF`` counts as two characters).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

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
from ..core.schema import RelationType, Schema, SpanType
from .base import Adapter, Capabilities, Feature

_T_RE = re.compile(r"^(T\d+)\t(\S+) ([\d ;]+)\t(.*)$", re.S)
_R_RE = re.compile(r"^(R\d+)\t(\S+) (\S+):(\S+) (\S+):(\S+)\s*$")
_A_RE = re.compile(r"^([AM]\d+)\t(\S+) (\S+)(?: (\S+))?\s*$")


def _flat(s: str) -> str:
    """BRAT writes line breaks inside covered text as spaces."""
    return s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _read_text(path: Path) -> str:
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


class BratAdapter(Adapter):
    name = "brat"

    def capabilities(self) -> Capabilities:
        feats = [
            Feature.SPAN_CONTIGUOUS,
            Feature.SPAN_DISCONTINUOUS,
            Feature.SPAN_NESTED,
            Feature.SPAN_OVERLAP,
            Feature.SPAN_ATTRIBUTE,
            Feature.RELATION_BINARY_DIRECTED,
        ]
        return Capabilities(
            format="brat",
            profile="brat-standoff",
            description="BRAT standoff .txt/.ann pairs in a directory tree",
            read=feats,
            write=feats,
            offset_unit="codepoint",
            options={"strict_text": "true|false (default true): span text in .ann must equal the text slice"},
            input_hint="A ZIP of .txt/.ann pairs (folders are kept).",
            schema_hint="annotation.conf (optional; otherwise the labels of the corpus are used).",
        )

    # --- read
    def read(self, path: Path, schema: Schema | None = None) -> ReadResult:
        path = Path(path)
        issues: list[Issue] = []
        docs: list[Document] = []
        if path.is_file() and path.suffix in (".txt", ".ann"):
            root = path.parent
            stems = {path.with_suffix("").relative_to(root).as_posix()}
        else:
            root = path
            stems = {p.with_suffix("").relative_to(root).as_posix() for p in root.rglob("*") if p.suffix in (".txt", ".ann")}
        for stem in sorted(stems):
            txt, ann = root / f"{stem}.txt", root / f"{stem}.ann"
            if not txt.exists():
                issues.append(Issue(code=IssueCode.MISSING_PAIR_FILE, severity="blocking", stage="read_source",
                                    document_id=stem, message=f"{ann.name} has no matching .txt file; document skipped",
                                    origin=SourceRef(file=str(ann))))
                continue
            text = _read_text(txt)
            doc = Document(document_id=stem, text=text, meta={"source_file": f"{stem}.txt"})
            if not ann.exists():
                issues.append(Issue(code=IssueCode.MISSING_PAIR_FILE, severity="blocking", stage="read_source",
                                    document_id=stem, message=f"{txt.name} has no matching .ann file",
                                    origin=SourceRef(file=str(txt))))
            else:
                issues.extend(self._parse_ann(doc, _read_text(ann), str(ann.relative_to(root))))
            docs.append(doc)
        return ReadResult(corpus=Corpus(documents=docs), issues=issues)

    def _parse_ann(self, doc: Document, content: str, fname: str) -> list[Issue]:
        issues: list[Issue] = []
        strict = str(self.opt("strict_text", "true")).lower() != "false"
        spans: dict[str, Span] = {}
        pending_attrs: list[tuple[str, str, str, str | None, SourceRef]] = []
        for lineno, raw in enumerate(content.split("\n"), start=1):
            line = raw[:-1] if raw.endswith("\r") else raw
            if not line.strip():
                continue
            ref = SourceRef(file=fname, locator=f"line {lineno}", original_id=line.split("\t", 1)[0])
            kind = line[0]
            if kind == "T":
                m = _T_RE.match(line)
                if not m:
                    issues.append(self._parse_err(doc, ref, line))
                    continue
                tid, label, offs, covered = m.groups()
                try:
                    segs = [tuple(int(x) for x in part.split()) for part in offs.split(";")]
                    if any(len(s) != 2 for s in segs):
                        raise ValueError
                except ValueError:
                    issues.append(self._parse_err(doc, ref, line))
                    continue
                span = Span(id=tid, label=label, segments=[(a, b) for a, b in segs], origin=ref)  # type: ignore[misc]
                n = len(doc.text)
                if all(0 <= a < b <= n for a, b in span.segments):
                    actual = span.covered_text(doc.text)
                    if actual != covered and _flat(actual) != _flat(covered):
                        issues.append(Issue(code=IssueCode.SPAN_TEXT_MISMATCH,
                                            severity="blocking" if strict else "warning", stage="read_source",
                                            document_id=doc.document_id, path=f"{doc.document_id}/spans/{tid}",
                                            expected=covered, observed=actual, origin=ref,
                                            message=f"text in .ann ({covered!r}) differs from text slice ({actual!r})"))
                if tid in spans:
                    issues.append(Issue(code=IssueCode.DUPLICATE_ID, severity="blocking", stage="read_source",
                                        document_id=doc.document_id, path=f"{doc.document_id}/spans/{tid}",
                                        origin=ref, message=f"duplicate id {tid}"))
                    continue
                spans[tid] = span
                doc.spans.append(span)
            elif kind == "R":
                m = _R_RE.match(line)
                if not m:
                    issues.append(self._parse_err(doc, ref, line))
                    continue
                rid, label, r1, a1, r2, a2 = m.groups()
                doc.relations.append(Relation(id=rid, label=label, source=a1, target=a2, roles=(r1, r2), origin=ref))
            elif kind in "AM":
                m = _A_RE.match(line)
                if not m:
                    issues.append(self._parse_err(doc, ref, line))
                    continue
                pending_attrs.append((m.group(1), m.group(2), m.group(3), m.group(4), ref))
            elif kind == "#":
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="info", stage="read_source",
                                    document_id=doc.document_id, origin=ref, observed="note",
                                    message="annotator note ignored (not part of the verified profile)"))
            else:
                what = {"E": "event", "N": "normalization", "*": "equivalence"}.get(kind, "unknown line type")
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=ref, observed=what,
                                    message=f"{what} annotation is outside the supported profile; decide how to handle it"))
        for aid, name, target, value, ref in pending_attrs:
            if target in spans:
                spans[target].attributes[name] = True if value is None else value
            else:
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="read_source",
                                    document_id=doc.document_id, origin=ref, observed=target,
                                    message=f"attribute {aid} targets {target}, which is not a text-bound annotation"))
        return issues

    @staticmethod
    def _parse_err(doc: Document, ref: SourceRef, line: str) -> Issue:
        return Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source", document_id=doc.document_id,
                     origin=ref, observed=line[:200], message="cannot parse BRAT line")

    # --- write
    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult:
        out = Path(out)
        res = WriteResult()
        for doc in docs:
            base = out / doc.document_id
            base.parent.mkdir(parents=True, exist_ok=True)
            with open(f"{base}.txt", "w", encoding="utf-8", newline="") as fh:
                fh.write(doc.text)
            lines: list[str] = []
            tid: dict[str, str] = {}
            def bad_name(name: str, what: str, path: str, doc: Document = doc) -> bool:
                # BRAT separates fields with spaces: a type, attribute or role name cannot contain any
                if name and not re.search(r"\s", name):
                    return False
                res.issues.append(Issue(
                    code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                    document_id=doc.document_id, path=path, observed=name,
                    message=f"BRAT {what} names cannot be empty or contain spaces; rename {name!r} in the "
                            "mapping (e.g. with '_' instead of spaces). Not written"))
                return True

            kept = [s for s in sorted(doc.spans, key=lambda s: (s.start, s.end, s.label, s.id))
                    if not bad_name(s.label, "type", f"{doc.document_id}/spans/{s.id}")]
            for i, s in enumerate(kept, start=1):
                tid[s.id] = f"T{i}"
                offs = ";".join(f"{a} {b}" for a, b in s.segments)
                lines.append(f"T{i}\t{s.label} {offs}\t{_flat(s.covered_text(doc.text))}")
            a = 0
            for s in kept:
                for name, val in sorted(s.attributes.items()):
                    if val is False:
                        continue
                    if bad_name(name, "attribute", f"{doc.document_id}/spans/{s.id}/attributes/{name}") or (
                            val is not True and bad_name(str(val), "attribute value",
                                                         f"{doc.document_id}/spans/{s.id}/attributes/{name}")):
                        continue
                    a += 1
                    lines.append(f"A{a}\t{name} {tid[s.id]}" + ("" if val is True else f" {val}"))
            for i, r in enumerate(doc.relations, start=1):
                rpath = f"{doc.document_id}/relations/{r.id}"
                if bad_name(r.label, "relation type", rpath) or any(bad_name(x, "role", rpath) for x in r.roles[:2]):
                    continue
                if r.source not in tid or r.target not in tid:
                    res.issues.append(Issue(code=IssueCode.DANGLING_RELATION, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=f"{doc.document_id}/relations/{r.id}",
                                            message="relation endpoint missing; not written"))
                    continue
                lines.append(f"R{i}\t{r.label} {r.roles[0]}:{tid[r.source]} {r.roles[1]}:{tid[r.target]}")
            with open(f"{base}.ann", "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines) + ("\n" if lines else ""))
            res.files += [f"{base}.txt", f"{base}.ann"]
            res.id_map[doc.document_id] = f"{doc.document_id}.txt"
        if schema is not None and not schema.inferred:
            conf = out / "annotation.conf"
            conf.write_text(self._format_conf(schema), encoding="utf-8")
            res.files.append(str(conf))
        return res

    # --- schema
    def read_schema(self, path: Path | None, corpus: Corpus | None = None) -> Schema:
        if path is None or not Path(path).exists():
            if corpus is None:  # annotation.conf is optional in BRAT: any type name is accepted
                return Schema(format="brat", inferred=True, controls={"open_vocabulary": True})
            return Schema.infer(corpus, "brat")
        return self._parse_conf(Path(path))

    def _parse_conf(self, path: Path) -> Schema:
        schema = Schema(format="brat", source_path=str(path))
        section = None
        event_types: set[str] = set()
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
            if not line.strip():
                continue
            m = re.match(r"^\s*\[(\w+)\]\s*$", line)
            if m:
                section = {"spans": "entities"}.get(m.group(1), m.group(1))  # brat's legacy section alias
                continue
            body = line.strip()
            if body.startswith("!"):
                body = body[1:]
            # "Name|Alias|..." declares one type with display aliases: the stored name is the first
            first = re.split(r"\s", body, maxsplit=1)
            if "|" in first[0] and not first[0].startswith("<"):
                body = first[0].split("|", 1)[0] + (body[len(first[0]):])
            if section == "events":
                # an event type is also the label of its text-bound trigger; events themselves are
                # outside the verified profile and are reported when the corpus is read
                name = re.split(r"\s", body, maxsplit=1)[0]
                if name and not name.startswith(("-", "<")):
                    schema.span_types[name] = SpanType(name=name)
                    event_types.add(name)
                continue
            if section == "entities":
                if body.startswith("<"):
                    continue
                schema.span_types[body] = SpanType(name=body)
            elif section == "relations":
                if body.startswith("<"):
                    continue
                name, _, args = body.partition("\t") if "\t" in body else body.partition(" ")
                rt = RelationType(name=name.strip())
                parts = [p.strip() for p in args.split(",") if ":" in p and not p.strip().startswith("<")]
                if len(parts) >= 2:
                    (r1, t1), (r2, t2) = (p.split(":", 1) for p in parts[:2])
                    rt.roles = (r1.strip(), r2.strip())
                    rt.source_types = _arg_types(t1)
                    rt.target_types = _arg_types(t2)
                if rt.name in schema.relation_types:  # several argument signatures: union
                    old = schema.relation_types[rt.name]
                    for attr in ("source_types", "target_types"):
                        a, b = getattr(old, attr), getattr(rt, attr)
                        setattr(old, attr, None if a is None or b is None else sorted(set(a) | set(b)))
                else:
                    schema.relation_types[rt.name] = rt
            elif section == "attributes":
                name, _, args = body.partition("\t") if "\t" in body else body.partition(" ")
                targets: list[str] = []
                values: list[str] | None = None
                for p in args.split(","):
                    k, _, v = p.strip().partition(":")
                    if k == "Arg":
                        targets = [x.strip() for x in v.split("|")]
                    elif k == "Value":
                        values = [x.strip() for x in v.split("|")]
                for t in targets:
                    if t in ("<ENTITY>", "<EVENT>"):
                        for st in schema.span_types.values():
                            if (st.name in event_types) == (t == "<EVENT>"):
                                st.attributes[name.strip()] = values
                    elif t in schema.span_types:
                        schema.span_types[t].attributes[name.strip()] = values
        return schema

    @staticmethod
    def _format_conf(schema: Schema) -> str:
        out = ["[entities]"] + sorted(schema.span_types)
        out += ["", "[relations]"]
        for rt in sorted(schema.relation_types.values(), key=lambda r: r.name):
            s = "|".join(rt.source_types) if rt.source_types else "<ANY>"
            t = "|".join(rt.target_types) if rt.target_types else "<ANY>"
            out.append(f"{rt.name}\t{rt.roles[0]}:{s}, {rt.roles[1]}:{t}")
        out += ["", "[events]", "", "[attributes]"]
        attrs: dict[str, tuple[list[str], list[str] | None]] = {}
        for st in sorted(schema.span_types.values(), key=lambda s: s.name):
            for a, vals in st.attributes.items():
                targets, old = attrs.setdefault(a, ([], vals))
                targets.append(st.name)
                if vals and old is not None:
                    attrs[a] = (targets, sorted(set(old) | set(vals)))
        for a, (targets, vals) in sorted(attrs.items()):
            out.append(f"{a}\tArg:{'|'.join(targets)}" + (f", Value:{'|'.join(vals)}" if vals else ""))
        return "\n".join(out) + "\n"


def _arg_types(spec: str) -> list[str] | None:
    """Argument types of a relation in annotation.conf; None means any (brat's <ANY>/<ENTITY>)."""
    types = [x.strip() for x in spec.split("|") if x.strip()]
    return None if not types or any(t in ("<ANY>", "<ENTITY>") for t in types) else types

"""BioC XML adapter (BioCreative interoperability format).

Profile ``bioc-xml``: ``collection/document/passage`` with ``annotation``
(``infon key="type"`` = label, one or more ``location offset length``) and
``relation`` (``infon key="type"`` = label, two ``node refid role``).

* Passage offsets are document offsets; the reader places each passage text at
  its offset (gaps become spaces) so the annotation offsets stay valid.
* Several ``location`` elements make a discontinuous span.
* Other annotation infons become span attributes; relation infons other than
  the type become relation attributes.
* A relation with a number of nodes other than two is reported, never dropped.
* The writer stores each document as one passage at offset 0, so the text is
  kept exactly.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from lxml import etree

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
from ._common import files_under, schema_or_infer
from .base import Adapter, Capabilities, Feature


class BiocXmlAdapter(Adapter):
    name = "bioc"
    DEFAULTS = {"type_infon": "type", "offset_unit": "codepoint", "source": "corpus-transfer"}

    def o(self, key: str) -> str:
        v = self.opt(key)
        return str(v) if v not in (None, "") else self.DEFAULTS[key]

    def capabilities(self) -> Capabilities:
        feats = [Feature.SPAN_CONTIGUOUS, Feature.SPAN_DISCONTINUOUS, Feature.SPAN_NESTED, Feature.SPAN_OVERLAP,
                 Feature.SPAN_ATTRIBUTE, Feature.RELATION_BINARY_DIRECTED, Feature.RELATION_ATTRIBUTE]
        return Capabilities(
            format=self.name, profile="bioc-xml",
            description="BioC XML collections (passages, annotations with locations, relations with nodes)",
            read=feats, write=feats, offset_unit=self.o("offset_unit"),
            options={"type_infon": "infon key holding the label (default type)",
                     "offset_unit": "how offsets are counted: codepoint | utf8 | utf16",
                     "source": "value written in <source>"},
            defaults=dict(self.DEFAULTS),
            input_hint="A BioC .xml file, or a ZIP with several of them.",
            schema_hint="Optional label list (.txt one label per line, or JSON).",
        )

    def read_schema(self, path: Path | None, corpus: Corpus | None = None) -> Schema:
        return schema_or_infer(path, corpus, self.name)

    # --- read
    def read(self, path: Path, schema: Schema | None = None) -> ReadResult:
        path = Path(path)
        unit, tkey = self.o("offset_unit"), self.o("type_infon")
        if unit not in UNITS:
            raise ValueError(f"unknown offset unit {unit!r}")
        docs: list[Document] = []
        issues: list[Issue] = []
        files = files_under(path, (".xml", ".bioc"))
        if not files:
            issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                message="no BioC .xml file found"))
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
        for f in files:
            try:
                tree = etree.parse(str(f), parser)
            except etree.XMLSyntaxError as e:
                issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                    message=f"invalid XML: {e}", origin=SourceRef(file=f.name)))
                continue
            for dn, del_ in enumerate(tree.getroot().iter("document"), start=1):
                did = (del_.findtext("id") or "").strip() or f"{f.stem}-{dn:04d}"
                docs.append(self._document(del_, did, f.name, unit, tkey, issues))
        return ReadResult(corpus=Corpus(documents=docs), issues=issues)

    def _document(self, del_, did: str, fname: str, unit: str, tkey: str, issues: list[Issue]) -> Document:
        # text: passages placed at their offsets (offsets in `unit`, converted once the text is known)
        pieces: list[tuple[int, str]] = []
        for p in del_.findall("passage"):
            txt = p.findtext("text") or ""
            try:
                off = int(p.findtext("offset") or "0")
            except ValueError:
                off = 0
            pieces.append((off, txt))
        text = ""
        for off, txt in sorted(pieces):
            # gap filler: offsets are in `unit`; spaces are one unit long in every unit
            cur = len(text) if unit == "codepoint" else OffsetConverter(text, unit).length
            if off > cur:
                text += " " * (off - cur)
            elif off < cur and txt:
                issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="warning", stage="read_source",
                                    document_id=did, origin=SourceRef(file=fname, locator=f"passage @{off}"),
                                    message="passages overlap; the later passage is appended after the earlier one"))
            text += txt
        doc = Document(document_id=did, text=text, meta={"source_file": fname})
        conv = OffsetConverter(text, unit) if unit != "codepoint" else None
        seen: set[str] = set()
        for an, a in enumerate(del_.iter("annotation"), start=1):
            aid = a.get("id") or f"T{an}"
            ref = SourceRef(file=fname, locator=f"annotation {aid}", original_id=a.get("id"))
            infons = {i.get("key", ""): _value(i.text or "") for i in a.findall("infon")}
            label = str(infons.pop(tkey, ""))
            segs = []
            try:
                for loc in a.findall("location"):
                    st = int(loc.get("offset", ""))
                    en = st + int(loc.get("length", ""))
                    if conv is not None:
                        st, en = conv.to_codepoint(st), conv.to_codepoint(en)
                    segs.append((st, en))
            except (ValueError, OffsetError) as e:
                issues.append(Issue(code=IssueCode.INVALID_OFFSET, severity="blocking", stage="read_source",
                                    document_id=did, origin=ref, message=f"bad location: {e}"))
                continue
            if not label or not segs:
                issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                    document_id=did, origin=ref,
                                    message=f"annotation needs an infon {tkey!r} and at least one location"))
                continue
            if aid in seen:
                issues.append(Issue(code=IssueCode.DUPLICATE_ID, severity="blocking", stage="read_source",
                                    document_id=did, origin=ref, message=f"duplicate annotation id {aid}"))
                continue
            seen.add(aid)
            segs.sort()
            span = Span(id=aid, label=label, segments=segs, attributes=dict(infons), origin=ref)
            covered = a.findtext("text")
            if covered is not None and 0 <= span.start and span.end <= len(text):
                actual = span.covered_text(text)
                if covered != actual and covered.replace(" ", "") != actual.replace(" ", ""):
                    issues.append(Issue(code=IssueCode.SPAN_TEXT_MISMATCH, severity="error", stage="read_source",
                                        document_id=did, path=f"{did}/spans/{aid}", origin=ref, expected=covered,
                                        observed=actual, message="annotation <text> differs from the text at its "
                                        "location"))
            doc.spans.append(span)
        for rn, r in enumerate(del_.iter("relation"), start=1):
            rid = r.get("id") or f"R{rn}"
            ref = SourceRef(file=fname, locator=f"relation {rid}", original_id=r.get("id"))
            infons = {i.get("key", ""): _value(i.text or "") for i in r.findall("infon")}
            label = str(infons.pop(tkey, ""))
            nodes = r.findall("node")
            if len(nodes) != 2 or not label:
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="read_source",
                                    document_id=did, path=f"{did}/relations/{rid}", origin=ref,
                                    observed={"nodes": len(nodes), "type": label},
                                    message="only typed relations with exactly two nodes are supported"))
                continue
            if rid in seen:
                rid = f"rel:{rid}"
            seen.add(rid)
            doc.relations.append(Relation(id=rid, label=label, source=nodes[0].get("refid", ""),
                                          target=nodes[1].get("refid", ""),
                                          roles=(nodes[0].get("role") or "Arg1", nodes[1].get("role") or "Arg2"),
                                          attributes=dict(infons), origin=ref))
        return doc

    # --- write
    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        unit, tkey = self.o("offset_unit"), self.o("type_infon")
        res = WriteResult()
        root = etree.Element("collection")
        etree.SubElement(root, "source").text = self.o("source")
        etree.SubElement(root, "date").text = ""
        etree.SubElement(root, "key").text = "corpus-transfer.key"
        for doc in sorted(docs, key=lambda d: d.document_id):
            bad = [i for i, ch in enumerate(doc.text) if (ord(ch) < 0x20 and ch not in "\t\n\r") or
                   0xD800 <= ord(ch) <= 0xDFFF or ch in "￾￿"]
            if bad:
                res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                        document_id=doc.document_id, observed=bad[:10],
                                        message="text contains characters XML cannot hold; document not written"))
                continue
            conv = OffsetConverter(doc.text, unit) if unit != "codepoint" else None
            d = etree.SubElement(root, "document")
            etree.SubElement(d, "id").text = doc.document_id
            p = etree.SubElement(d, "passage")
            etree.SubElement(p, "offset").text = "0"
            etree.SubElement(p, "text").text = doc.text
            for s in sorted(doc.spans, key=lambda s: (s.start, s.end, s.label, s.id)):
                a = etree.SubElement(p, "annotation", id=s.id)
                etree.SubElement(a, "infon", key=tkey).text = s.label
                for k, v in sorted(s.attributes.items()):
                    if k == tkey:
                        res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking",
                                                stage="write", document_id=doc.document_id,
                                                path=f"{doc.document_id}/spans/{s.id}", observed=k,
                                                message=f"attribute named like the label infon ({tkey!r})"))
                        continue
                    etree.SubElement(a, "infon", key=k).text = _infon(v)
                for st, en in s.segments:
                    if conv is not None:
                        st, en = conv.from_codepoint(st), conv.from_codepoint(en)
                    etree.SubElement(a, "location", offset=str(st), length=str(en - st))
                etree.SubElement(a, "text").text = s.covered_text(doc.text)
            for r in doc.relations:
                rel = etree.SubElement(p, "relation", id=r.id)
                etree.SubElement(rel, "infon", key=tkey).text = r.label
                for k, v in sorted(r.attributes.items()):
                    etree.SubElement(rel, "infon", key=k).text = _infon(v)
                etree.SubElement(rel, "node", refid=r.source, role=r.roles[0])
                etree.SubElement(rel, "node", refid=r.target, role=r.roles[1])
            res.id_map[doc.document_id] = doc.document_id
        target = out / "collection.bioc.xml"
        target.write_bytes(etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=False,
                                          doctype="<!DOCTYPE collection SYSTEM \"BioC.dtd\">"))
        res.files.append(str(target))
        return res


def _infon(v: object) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return ",".join(str(x) for x in v)
    return str(v)


def _value(text: str) -> str | bool:
    """Binary attributes are written as ``true``/``false`` infons."""
    return {"true": True, "false": False}.get(text, text)

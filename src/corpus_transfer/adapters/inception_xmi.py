"""INCEpTION / UIMA CAS XMI adapter (requires ``dkpro-cassis``).

Profile ``inception-xmi`` (configurable through options):

* span layer:      ``span_type`` (default DKPro ``NamedEntity``), label feature
  ``span_feature`` (default ``value``); other primitive features become span
  attributes;
* relation layer:  ``relation_type`` (default ``webanno.custom.Relation``),
  label feature ``relation_feature`` (default ``label``), endpoints
  ``Governor`` (source) and ``Dependent`` (target), following the INCEpTION
  convention that a relation annotation spans its dependent;
* document id:     ``DocumentMetaData.documentTitle`` (without ``.xmi``), else ``documentId``, otherwise the
  file name.

UIMA offsets are UTF-16 code units; ``dkpro-cassis`` converts them to code
points on load and back on save.  Discontinuous spans are not representable.

The schema is read from a JSON *profile* file::

    {"typesystem": "TypeSystem.xml", "span_type": "...", "span_feature": "value",
     "relation_type": "...", "relation_feature": "label",
     "span_labels": ["PER", ...], "relation_labels": ["EMPLOYS", ...]}

or directly from a ``TypeSystem.xml`` (labels are then an open vocabulary,
because INCEpTION keeps tag sets in the project, not in the type system).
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
from ..core.schema import RelationType, Schema, SpanType
from .base import Adapter, Capabilities, Feature

NE = "de.tudarmstadt.ukp.dkpro.core.api.ner.type.NamedEntity"
DMD = "de.tudarmstadt.ukp.dkpro.core.api.metadata.type.DocumentMetaData"
SENT = "de.tudarmstadt.ukp.dkpro.core.api.segmentation.type.Sentence"
TOKEN = "de.tudarmstadt.ukp.dkpro.core.api.segmentation.type.Token"
PRIMITIVE = {"uima.cas.String", "uima.cas.Boolean", "uima.cas.Integer", "uima.cas.Float", "uima.cas.Double"}
_SKIP_FEATURES = {"begin", "end", "sofa", "identifier"}

DEFAULTS = {
    "span_type": NE,
    "span_feature": "value",
    "relation_type": "webanno.custom.Relation",
    "relation_feature": "label",
    "governor": "Governor",
    "dependent": "Dependent",
}


def _cassis():
    try:
        import cassis  # noqa: F401
    except ImportError as e:  # pragma: no cover
        raise RuntimeError("the INCEpTION adapter needs dkpro-cassis: pip install 'corpus-transfer[inception]'") from e
    return cassis


class InceptionXmiAdapter(Adapter):
    name = "inception-xmi"

    def p(self, key: str) -> str:
        return str(self.options.get(key, DEFAULTS[key]))

    def capabilities(self) -> Capabilities:
        feats = [
            Feature.SPAN_CONTIGUOUS,
            Feature.SPAN_NESTED,
            Feature.SPAN_OVERLAP,
            Feature.SPAN_ATTRIBUTE,
            Feature.RELATION_BINARY_DIRECTED,
            Feature.DOC_METADATA,
        ]
        return Capabilities(
            format="inception-xmi",
            profile="inception-xmi",
            description="UIMA CAS XMI (XML 1.0) as imported/exported by INCEpTION; one .xmi per document",
            read=feats,
            write=feats,
            offset_unit="utf16 (converted by dkpro-cassis)",
            options={k: f"default {v}" for k, v in DEFAULTS.items()}
            | {"typesystem": "path to TypeSystem.xml (reading)", "add_segmentation": "true|false (default true)"},
            input_hint="A ZIP of .xmi files (with TypeSystem.xml), e.g. an INCEpTION project export.",
            schema_hint="Profile (JSON) or TypeSystem.xml (optional; otherwise the source labels are kept).",
        )

    # --- schema
    def read_schema(self, path: Path | None, corpus: Corpus | None = None) -> Schema:
        if path is None:
            if corpus is None:  # no project yet: default DKPro layers, any tag; the package lists the tags used
                sch = Schema(format="inception-xmi", inferred=True)
                sch.controls = {"open_vocabulary": True, **{k: self.p(k) for k in DEFAULTS}}
                return sch
            sch = Schema.infer(corpus, "inception-xmi")
            sch.controls = {k: self.p(k) for k in DEFAULTS}
            return sch
        path = Path(path)
        schema = Schema(format="inception-xmi", source_path=str(path))
        if path.suffix == ".json":
            prof = json.loads(path.read_text(encoding="utf-8"))
            for k in DEFAULTS:
                if k in prof:
                    self.options.setdefault(k, prof[k])
            if prof.get("typesystem"):
                self.options.setdefault("typesystem", str((path.parent / prof["typesystem"]).resolve()))
            for lab in prof.get("span_labels", []):
                schema.span_types[lab] = SpanType(name=lab)
            for lab in prof.get("relation_labels", []):
                schema.relation_types[lab] = RelationType(name=lab)
            schema.controls["open_vocabulary"] = not prof.get("span_labels")
        else:
            self.options.setdefault("typesystem", str(path))
            schema.controls["open_vocabulary"] = True
        schema.controls.update({k: self.p(k) for k in DEFAULTS})
        return schema

    # --- typesys
    def _typesystem(self, existing: str | None = None):
        cassis = _cassis()
        if existing and Path(existing).exists():
            with open(existing, "rb") as fh:
                ts = cassis.load_typesystem(fh)
        else:
            ts = cassis.load_dkpro_core_typesystem()
        if not ts.contains_type(DMD):
            t = ts.create_type(DMD, supertypeName="uima.tcas.DocumentAnnotation")
            for f in ("documentTitle", "documentId", "documentUri", "collectionId", "documentBaseUri"):
                ts.create_feature(t, f, "uima.cas.String")
        if not ts.contains_type(self.p("span_type")):
            t = ts.create_type(self.p("span_type"))
            ts.create_feature(t, self.p("span_feature"), "uima.cas.String")
        st = ts.get_type(self.p("span_type"))
        if not ts.contains_type(self.p("relation_type")):
            rt = ts.create_type(self.p("relation_type"))
            ts.create_feature(rt, self.p("governor"), st)
            ts.create_feature(rt, self.p("dependent"), st)
            ts.create_feature(rt, self.p("relation_feature"), "uima.cas.String")
        return ts

    # --- write
    def write(self, docs: Iterable[Document], schema: Schema | None, out: Path) -> WriteResult:
        cassis = _cassis()
        docs = list(docs)
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        ts = self._typesystem(self.options.get("typesystem"))
        res = WriteResult()
        span_t, rel_t = ts.get_type(self.p("span_type")), ts.get_type(self.p("relation_type"))
        span_feats = {f.name: f for f in span_t.all_features}
        add_seg = str(self.opt("add_segmentation", "true")).lower() != "false"
        used: set[str] = set()
        for doc in sorted(docs, key=lambda d: d.document_id):
            cas = cassis.Cas(typesystem=ts)
            cas.sofa_string = doc.text
            cas.add(ts.get_type(DMD)(begin=0, end=len(doc.text), documentId=doc.document_id,
                                     documentTitle=doc.document_id))
            if add_seg:
                _add_segmentation(cas, ts, doc.text)
            fs_by_id: dict[str, Any] = {}
            for s in sorted(doc.spans, key=lambda s: (s.start, s.end, s.label, s.id)):
                path = f"{doc.document_id}/spans/{s.id}"
                if len(s.segments) != 1:
                    res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=path, observed="span.discontinuous",
                                            message="UIMA spans in this profile are contiguous; span not written"))
                    continue
                kwargs: dict[str, Any] = {self.p("span_feature"): s.label}
                for a, v in s.attributes.items():
                    if a not in span_feats:
                        res.issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="blocking", stage="write",
                                                document_id=doc.document_id, path=path, observed=a,
                                                message=f"span type has no feature {a!r}; attribute not written"))
                        continue
                    kwargs[a] = ",".join(v) if isinstance(v, list) else v
                fs = span_t(begin=s.segments[0][0], end=s.segments[0][1], **kwargs)
                cas.add(fs)
                fs_by_id[s.id] = fs
            for r in doc.relations:
                if r.source not in fs_by_id or r.target not in fs_by_id:
                    res.issues.append(Issue(code=IssueCode.DANGLING_RELATION, severity="blocking", stage="write",
                                            document_id=doc.document_id, path=f"{doc.document_id}/relations/{r.id}",
                                            message="relation endpoint was not written; relation skipped"))
                    continue
                dep = fs_by_id[r.target]
                cas.add(rel_t(begin=dep.begin, end=dep.end, **{self.p("governor"): fs_by_id[r.source],
                                                                self.p("dependent"): dep,
                                                                self.p("relation_feature"): r.label}))
            fname = _safe_name(doc.document_id, used) + ".xmi"
            cas.to_xmi(str(out / fname))
            res.files.append(str(out / fname))
            res.id_map[doc.document_id] = fname
        ts_path = out / "TypeSystem.xml"
        ts.to_xml(str(ts_path))
        res.files.append(str(ts_path))
        if schema is None or schema.controls.get("open_vocabulary"):
            # the layers and tag sets to set up in the INCEpTION project before importing
            prof = {k: self.p(k) for k in DEFAULTS}
            prof["span_labels"] = sorted({s.label for d in docs for s in d.spans})
            prof["relation_labels"] = sorted({r.label for d in docs for r in d.relations if r.label})
            prof_path = out / "inception-profile.json"
            prof_path.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
            res.files.append(str(prof_path))
        return res

    # --- read
    def read(self, path: Path, schema: Schema | None = None) -> ReadResult:
        cassis = _cassis()
        path = Path(path)
        files = [path] if path.is_file() else sorted(path.rglob("*.xmi"))
        tsfile = self.options.get("typesystem")
        if not tsfile:
            for cand in ([path.parent] if path.is_file() else [path]):
                for name in ("TypeSystem.xml", "typesystem.xml"):
                    if (cand / name).exists():
                        tsfile = str(cand / name)
        ts = self._typesystem(tsfile)
        issues: list[Issue] = []
        docs: list[Document] = []
        for f in files:
            rel = str(f.relative_to(path if path.is_dir() else path.parent))
            try:
                with open(f, "rb") as fh:
                    cas = cassis.load_cas_from_xmi(fh, typesystem=ts, lenient=True)
            except Exception as e:  # noqa: BLE001
                issues.append(Issue(code=IssueCode.PARSE_ERROR, severity="blocking", stage="read_source",
                                    origin=SourceRef(file=rel), message=f"cannot load XMI: {e}"))
                continue
            text = cas.sofa_string or ""
            doc_id = f.stem
            try:
                md = list(cas.select(DMD))
                # INCEpTION annotation exports put the annotator's user name in documentId and the
                # uploaded file name in documentTitle, so the title (minus ".xmi") identifies the document.
                title = md[0].get("documentTitle") if md else None
                if title:
                    doc_id = title[:-4] if title.lower().endswith(".xmi") else title
                elif md and md[0].get("documentId"):
                    doc_id = md[0].get("documentId")
            except Exception:  # noqa: BLE001
                pass
            doc = Document(document_id=doc_id, text=text, meta={"source_file": rel})
            ids: dict[int, str] = {}
            span_t = ts.get_type(self.p("span_type"))
            prim = [f2.name for f2 in span_t.all_features
                    if f2.name not in _SKIP_FEATURES and f2.name != self.p("span_feature")
                    and getattr(f2.rangeType, "name", f2.rangeType) in PRIMITIVE]
            for fs in cas.select(self.p("span_type")):
                sid = f"x{fs.xmiID}"
                ids[fs.xmiID] = sid
                label = fs.get(self.p("span_feature"))
                ref = SourceRef(file=rel, locator=f"xmi:id={fs.xmiID}", original_id=str(fs.xmiID))
                if label is None:
                    issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="warning", stage="read_source",
                                        document_id=doc_id, origin=ref, observed="unlabelled span",
                                        message="span has no label feature value; read with empty label"))
                attrs = {a: fs.get(a) for a in prim if fs.get(a) is not None}
                doc.spans.append(Span(id=sid, label=label or "", segments=[(fs.begin, fs.end)], attributes=attrs,
                                      origin=ref))
            if ts.contains_type(self.p("relation_type")):
                for fs in cas.select(self.p("relation_type")):
                    gov, dep = fs.get(self.p("governor")), fs.get(self.p("dependent"))
                    ref = SourceRef(file=rel, locator=f"xmi:id={fs.xmiID}", original_id=str(fs.xmiID))
                    src = ids.get(getattr(gov, "xmiID", None), f"missing-{getattr(gov, 'xmiID', None)}")
                    tgt = ids.get(getattr(dep, "xmiID", None), f"missing-{getattr(dep, 'xmiID', None)}")
                    doc.relations.append(Relation(id=f"x{fs.xmiID}", label=fs.get(self.p("relation_feature")) or "",
                                                  source=src, target=tgt, roles=("Governor", "Dependent"), origin=ref))
            docs.append(doc)
        return ReadResult(corpus=Corpus(documents=docs), issues=issues)


def _is_blank(ch: str) -> bool:
    import unicodedata

    return ch.isspace() or unicodedata.category(ch) in ("Zs", "Zl", "Zp", "Cc", "Cf")


def _trimmed(text: str, b: int, e: int) -> tuple[int, int]:
    while b < e and _is_blank(text[b]):
        b += 1
    while e > b and _is_blank(text[e - 1]):
        e -= 1
    return b, e


def _add_segmentation(cas: Any, ts: Any, text: str) -> None:
    """Whitespace tokens and line-based sentences, so that INCEpTION can display the document.

    Tokens and sentences never start or end with whitespace or format characters
    (e.g. ZERO WIDTH JOINER), which INCEpTION's CasDoctor rejects.
    """
    import re

    sent_t, tok_t = ts.get_type(SENT), ts.get_type(TOKEN)
    for m in re.finditer(r"[^\r\n]+", text):
        b, e = _trimmed(text, m.start(), m.end())
        if b < e:
            cas.add(sent_t(begin=b, end=e))
    for m in re.finditer(r"\S+", text):
        b, e = _trimmed(text, m.start(), m.end())
        if b < e:
            cas.add(tok_t(begin=b, end=e))


def _safe_name(doc_id: str, used: set[str]) -> str:
    base = "".join(c if c.isalnum() or c in "-_." else "_" for c in doc_id) or "doc"
    name, k = base, 1
    while name in used:
        k += 1
        name = f"{base}_{k}"
    used.add(name)
    return name

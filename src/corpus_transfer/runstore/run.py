"""A *run* is a directory holding every artifact of one transfer.

::

    <run>/
      run.json                     configuration (paths, formats, adapter options)
      source.normalized.jsonl      source corpus, internal form
      source_schema.json / target_schema.json
      source_issues.json           issues found while reading the source
      mapping.draft.json           deterministic draft (inspect)
      mapping.approved.json        copy of the mapping used by convert
      expected.normalized.jsonl    expected target corpus (after mapping)
      changes.json / blocked.json / id_map.json
      target/                      import package (only when nothing blocks)
      target_draft/                draft package (--draft)
      readback.normalized.jsonl    target package read back through the adapter
      observed/                    export(s) from the target tool
      report.json / report.html
      run-manifest.json
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .. import __version__
from ..adapters.base import get_adapter
from ..core.manifest import RunManifest, sha256_path
from ..core.mapping import ApplyResult, Change, Mapping, apply_mapping, draft_mapping
from ..core.mapping.apply import validate_mapping
from ..core.model import Corpus, Issue, IssueCode
from ..core.report import Report
from ..core.schema import Schema
from ..core.validate import structural_features, validate_corpus
from ..core.verify import verify


class RunConfig(BaseModel):
    run_id: str
    source: str
    source_format: str
    source_schema: str | None = None
    source_options: dict[str, Any] = Field(default_factory=dict)
    target_schema: str | None = None
    target_format: str
    target_options: dict[str, Any] = Field(default_factory=dict)
    created_at: str


#: ``progress(stage_text, fraction_or_None)``: called between the steps of a long operation.
ProgressFn = Callable[[str, float | None], None]


def _noop(_stage: str, _fraction: float | None = None) -> None:
    return None


def _new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]


def _dump(path: Path, obj: Any) -> None:
    if isinstance(obj, BaseModel):
        path.write_text(obj.model_dump_json(indent=2), encoding="utf-8")
    else:
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=lambda o: o.model_dump(mode="json")),
                        encoding="utf-8")


class Run:
    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        cfg = self.dir / "run.json"
        if not cfg.exists():
            raise FileNotFoundError(f"{self.dir} is not a run directory (run.json missing); run 'inspect' first")
        self.config = RunConfig.model_validate_json(cfg.read_text(encoding="utf-8"))

    # --- helpers
    def p(self, name: str) -> Path:
        return self.dir / name

    def source_adapter(self):
        return get_adapter(self.config.source_format, **self.config.source_options)

    def target_adapter(self):
        return get_adapter(self.config.target_format, **self.config.target_options)

    def target_schema(self) -> Schema:
        return Schema.model_validate_json(self.p("target_schema.json").read_text(encoding="utf-8"))

    def source_schema(self) -> Schema:
        return Schema.model_validate_json(self.p("source_schema.json").read_text(encoding="utf-8"))

    def manifest(self) -> RunManifest:
        if self.p("run-manifest.json").exists():
            return RunManifest.load(self.p("run-manifest.json"))
        return RunManifest(run_id=self.config.run_id)

    def _report(self, rep: Report, manifest: RunManifest) -> Report:
        rep.run_id = self.config.run_id
        rep.tool_version = __version__
        rep.save(self.p("report.json"))
        rep.to_html(self.p("report.html"), title=f"corpus-transfer report · {self.config.run_id}")
        manifest.counts = {"annotations_by_status": rep.summary["annotations_by_status"],
                           "issues_by_code": rep.summary["issues_by_code"],
                           "changes_by_kind": rep.summary["changes_by_kind"]}
        manifest.verification_level = rep.verification_level
        manifest.outputs["report.json"] = sha256_path(self.p("report.json"))
        manifest.save(self.p("run-manifest.json"))
        return rep

    # --- inspect
    @classmethod
    def inspect(cls, out: str | Path, source: str | Path, source_format: str, target_format: str,
                target_schema: str | Path | None, source_schema: str | Path | None = None,
                source_options: dict[str, Any] | None = None,
                target_options: dict[str, Any] | None = None,
                progress: ProgressFn | None = None) -> tuple[Run, Report]:
        step = progress or _noop
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        cfg = RunConfig(run_id=_new_run_id(), source=str(Path(source).resolve()), source_format=source_format,
                        source_schema=str(Path(source_schema).resolve()) if source_schema else None,
                        source_options=source_options or {}, target_format=target_format,
                        target_schema=str(Path(target_schema).resolve()) if target_schema else None,
                        target_options=target_options or {},
                        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        _dump(out / "run.json", cfg)
        run = cls(out)
        sa, ta = run.source_adapter(), run.target_adapter()
        step(f"reading the source corpus ({source_format})", 0.05)
        if source_schema:  # some formats (Label Studio) need their schema to interpret the data
            s_schema = sa.read_schema(Path(source_schema), None)
            rr = sa.read(Path(source), s_schema)
        else:
            rr = sa.read(Path(source))
            s_schema = sa.read_schema(None, rr.corpus)
        corpus = rr.corpus
        if not corpus.documents and not any(i.is_blocking for i in rr.issues):
            raise ValueError(f"no {source_format} document was found in the upload: check the source format "
                             "(and its options) or the files in the archive")
        n = corpus.stats()
        step(f"read {n['documents']} document(s), {n['spans']} span(s), {n['relations']} relation(s); "
             "reading the target schema", 0.45)
        t_schema = ta.read_schema(Path(target_schema) if target_schema else None, None)
        step("checking offsets, ids and labels of the source", 0.6)
        issues = list(rr.issues) + validate_corpus(corpus, "read_source", s_schema)
        # capability check against the target writer
        feats = structural_features(corpus)
        supported = {f.value for f in ta.capabilities().write}
        for feat, n in feats.items():
            if feat not in supported:
                issues.append(Issue(code=IssueCode.UNSUPPORTED_STRUCTURE, severity="warning", stage="schema",
                                    observed=feat, expected=sorted(supported),
                                    message=f"{n} annotation(s) use {feat}, which the {ta.name} writer cannot "
                                    "represent; they will block conversion unless dropped or decided"))
        corpus.to_jsonl(str(out / "source.normalized.jsonl"))
        _dump(out / "source_schema.json", s_schema)
        _dump(out / "target_schema.json", t_schema)
        _dump(out / "source_issues.json", issues)
        step("drafting the label mapping", 0.85)
        draft, notes = draft_mapping(corpus, s_schema, t_schema)
        draft.save(out / "mapping.draft.json")
        _dump(out / "mapping.draft.notes.json", notes)
        m = RunManifest(run_id=cfg.run_id)
        m.adapters = {"source": sa.capabilities().model_dump(mode="json"),
                      "target": ta.capabilities().model_dump(mode="json")}
        m.inputs = {"source": sha256_path(source)}
        if source_schema:
            m.inputs["source_schema"] = sha256_path(source_schema)
        if target_schema:
            m.inputs["target_schema"] = sha256_path(target_schema)
        m.schemas = {"source": s_schema.sha256(), "target": t_schema.sha256()}
        m.normalized["source"] = corpus.canonical_sha256()
        rep = Report(issues=issues, stats={
            "source": cfg.source, "source_format": source_format, **{f"source_{k}": v for k, v in corpus.stats().items()},
            "source_labels": corpus.labels(), "structures": feats, "target_format": target_format,
            "target_span_labels": sorted(t_schema.span_types), "target_relation_labels": sorted(t_schema.relation_types),
        })
        step("writing the report", 0.95)
        return run, run._report(rep, m)

    # --- convert
    def convert(self, mapping_path: str | Path, draft: bool = False,
                progress: ProgressFn | None = None) -> tuple[Report, ApplyResult]:
        step = progress or _noop
        step("loading the mapping and the source corpus", 0.05)
        mapping = Mapping.load(mapping_path)
        if Path(mapping_path).resolve() != self.p("mapping.approved.json").resolve():
            shutil.copyfile(mapping_path, self.p("mapping.approved.json"))
        corpus = Corpus.from_jsonl(str(self.p("source.normalized.jsonl")))
        s_schema, t_schema = self.source_schema(), self.target_schema()
        src_issues = [Issue.model_validate(x) for x in json.loads(self.p("source_issues.json").read_text("utf-8"))]
        for iss in src_issues:
            if iss.document_id in mapping.excluded_documents:
                iss.status = "excluded"
            elif any(a.matches(iss) for a in mapping.accepted_source_issues):
                iss.status = "approved"
        pending = [i for i in validate_mapping(mapping, None, None, corpus)
                   if i.code == IssueCode.MAPPING_PENDING_REVIEW]
        step(f"applying the mapping to {len(corpus)} document(s)", 0.2)
        res = apply_mapping(corpus, mapping, s_schema, t_schema)
        res.issues = pending_summary(pending) + res.issues
        ta = self.target_adapter()
        # formats that cannot keep the exact text (token formats) state the form they can keep
        prepared, prep_issues = ta.prepare(res.expected.documents)
        if prep_issues or prepared is not res.expected.documents:
            res.expected = Corpus(documents=prepared)
            res.issues += prep_issues
        issues = src_issues + res.issues
        res.expected.to_jsonl(str(self.p("expected.normalized.jsonl")))
        _dump(self.p("changes.json"), res.changes)
        _dump(self.p("blocked.json"), res.blocked)
        blocking = [i for i in issues if i.is_blocking]
        for d in ("target", "target_draft", "readback.normalized.jsonl"):
            p = self.p(d)
            if p.is_dir():
                shutil.rmtree(p)
            elif p.exists():
                p.unlink()
        out_dir = self.p("target_draft" if (blocking or draft) else "target")
        step(f"writing the {self.config.target_format} package"
             + (" (draft: blocking issues remain)" if out_dir.name == "target_draft" else ""), 0.45)
        wr = ta.write(res.expected.documents, t_schema, out_dir)
        issues += wr.issues
        if any(i.is_blocking for i in wr.issues) and out_dir.name == "target":
            out_dir.rename(self.p("target_draft"))
            out_dir = self.p("target_draft")
            wr.files = [f.replace("/target/", "/target_draft/") for f in wr.files]
        _dump(self.p("id_map.json"), wr.id_map)
        # step 4: read the written file back through the target adapter
        step("reading the package back and comparing it with the expected corpus", 0.7)
        rb = ta.read(out_dir if self.config.target_format != "labelstudio" else out_dir / "target_import.json",
                     t_schema)
        for i in rb.issues:
            i.stage = "readback"
        rb.corpus.to_jsonl(str(self.p("readback.normalized.jsonl")))
        v = verify(res.expected, rb.corpus, stage="readback", changes=res.changes, id_map=wr.id_map,
                   blocked=res.blocked)
        rep = Report(issues=issues + rb.issues, changes=res.changes, stats={
            **{f"source_{k}": val for k, val in corpus.stats().items()},
            **{f"expected_{k}": val for k, val in res.expected.stats().items()},
            "mapping": str(Path(mapping_path).resolve()), "package": str(out_dir),
            "official_package": out_dir.name == "target",
        })
        rep.add_verification(v)
        m = self.manifest()
        m.mapping_sha256 = mapping.sha256()
        m.llm_used = mapping.provenance.llm.used
        m.normalized["expected"] = res.expected.canonical_sha256()
        m.normalized["readback"] = rb.corpus.canonical_sha256()
        m.outputs = {Path(f).relative_to(self.dir).as_posix(): sha256_path(f) for f in wr.files}
        step("writing the report", 0.95)
        return self._report(rep, m), res

    # --- verify
    def verify(self, observed: str | Path, target_tool_version: str | None = None,
               progress: ProgressFn | None = None) -> Report:
        step = progress or _noop
        if not self.p("expected.normalized.jsonl").exists():
            raise FileNotFoundError("run 'convert' before 'verify'")
        obs_dir = self.p("observed")
        obs_dir.mkdir(exist_ok=True)
        observed = Path(observed)
        dest = obs_dir / observed.name
        if observed.resolve() != dest.resolve():
            (shutil.copytree(observed, dest, dirs_exist_ok=True) if observed.is_dir() else shutil.copyfile(observed, dest))
        step("loading the expected corpus", 0.1)
        expected = Corpus.from_jsonl(str(self.p("expected.normalized.jsonl")))
        changes = [Change.model_validate(c) for c in json.loads(self.p("changes.json").read_text("utf-8"))]
        blocked = json.loads(self.p("blocked.json").read_text("utf-8"))
        id_map = json.loads(self.p("id_map.json").read_text("utf-8")) if self.p("id_map.json").exists() else {}
        ta = self.target_adapter()
        step(f"reading the export of the target tool ({self.config.target_format})", 0.3)
        rr = ta.read(dest, self.target_schema())
        for i in rr.issues:
            i.stage = "post_import"
        step(f"comparing {len(rr.corpus)} exported document(s) with {len(expected)} expected", 0.65)
        v = verify(expected, rr.corpus, stage="post_import", changes=changes, id_map=id_map, blocked=blocked)
        rr.issues = _fold_text_consequences(rr.issues, v.issues)
        prev = Report.load(self.p("report.json")) if self.p("report.json").exists() else Report()
        kept = [i for i in prev.issues if i.stage not in ("readback", "post_import")]
        rep = Report(issues=kept + rr.issues, changes=changes, stats={
            **prev.stats, "observed": str(dest), **{f"observed_{k}": val for k, val in rr.corpus.stats().items()},
            "target_tool_version": target_tool_version,
        })
        rep.add_verification(v)
        m = self.manifest()
        m.inputs["observed"] = sha256_path(dest)
        m.normalized["observed"] = rr.corpus.canonical_sha256()
        m.target_tool_version = target_tool_version
        step("writing the report", 0.95)
        return self._report(rep, m)


def _fold_text_consequences(read_issues: list[Issue], verify_issues: list[Issue]) -> list[Issue]:
    """Span-text mismatches in a document whose text changed are consequences of TEXT_CHANGED:
    count them in that issue instead of listing each one."""
    changed = {i.document_id: i for i in verify_issues if i.code == IssueCode.TEXT_CHANGED}
    kept = []
    for i in read_issues:
        if i.code == IssueCode.SPAN_TEXT_MISMATCH and i.document_id in changed:
            tc = changed[i.document_id]
            if isinstance(tc.observed, dict):
                tc.observed["span_text_mismatches"] = tc.observed.get("span_text_mismatches", 0) + 1
            continue
        kept.append(i)
    return kept


def pending_summary(pending: list[Issue]) -> list[Issue]:
    """Label-level pending issues are informational; per-annotation blocking issues come from apply."""
    for i in pending:
        i.severity = "info"
    return pending

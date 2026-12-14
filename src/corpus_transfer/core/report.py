"""Machine-readable report (report.json) and a single-file HTML report."""

from __future__ import annotations

import html
import json
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .mapping.apply import Change
from .model import Issue
from .verify import AnnotationOutcome, DocumentOutcome, VerifyResult

REPORT_VERSION = 1


class Report(BaseModel):
    report_version: int = REPORT_VERSION
    run_id: str | None = None
    tool_version: str | None = None
    #: none | readback | post_import | diff
    verification_level: str = "none"
    post_import_verified: bool = False
    stats: dict[str, Any] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list)
    annotations: list[AnnotationOutcome] = Field(default_factory=list)
    documents: list[DocumentOutcome] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)

    def add_verification(self, v: VerifyResult) -> None:
        self.issues.extend(v.issues)
        self.annotations = v.annotations
        self.documents = v.documents
        self.verification_level = {"readback": "readback", "post_import": "post_import"}.get(v.stage, v.stage)
        if v.stage == "post_import":
            self.post_import_verified = True

    def finalize(self) -> Report:
        status = Counter(a.status for a in self.annotations)
        if self.verification_level in ("none", "readback"):
            status["not_verified_after_import"] = sum(1 for a in self.annotations if a.status in
                                                      ("preserved", "approved_change"))
        self.summary = {
            "issues_by_severity": dict(Counter(i.severity for i in self.issues)),
            "issues_by_code": dict(sorted(Counter(i.code.value for i in self.issues).items())),
            "issues_by_stage": dict(Counter(i.stage for i in self.issues)),
            "annotations_by_status": dict(sorted(status.items())),
            "changes_by_kind": dict(sorted(Counter(c.kind for c in self.changes).items())),
            "documents_by_status": dict(Counter(d.status for d in self.documents)),
            "blocking": sum(1 for i in self.issues if i.is_blocking),
            "unexpected_differences": status.get("unexpected_difference", 0)
            + sum(1 for i in self.issues if i.code.value in ("SPAN_UNEXPECTED", "RELATION_UNEXPECTED",
                                                               "DOCUMENT_UNEXPECTED")),
        }
        return self

    @property
    def exit_code(self) -> int:
        s = self.summary or self.finalize().summary
        return 1 if s["blocking"] or s["unexpected_differences"] or any(
            i.severity == "error" for i in self.issues) else 0

    def save(self, path: str | Path) -> None:
        self.finalize()
        Path(path).write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> Report:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def to_html(self, path: str | Path, title: str = "corpus-transfer report") -> None:
        Path(path).write_text(render_html(self, title), encoding="utf-8")


_SEV_COLOR = {"blocking": "#b42318", "error": "#c4320a", "warning": "#b54708", "info": "#475467"}
_STATUS_COLOR = {"preserved": "#067647", "approved_change": "#175cd3", "blocked": "#b42318",
                 "unexpected_difference": "#c4320a", "ambiguous": "#b54708", "not_compared": "#475467",
                 "not_verified_after_import": "#667085"}


def _fmt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return html.escape(json.dumps(v, ensure_ascii=False))
    return html.escape(str(v))


def render_html(rep: Report, title: str) -> str:
    rep.finalize()
    s = rep.summary
    level = {"none": "level: not verified", "readback": "level: file read-back only (not verified after import)",
             "post_import": "level: post-import (export of the target tool)", "diff": "level: corpus diff"}.get(rep.verification_level,
                                                                                rep.verification_level)

    blocking, unexpected = s.get("blocking", 0), s.get("unexpected_differences", 0)
    errors = sum(i.severity == "error" for i in rep.issues)
    ok = rep.exit_code == 0
    outcome = ("PASS: no blocking issue, error or unexpected difference" if ok else
               f"FAIL: {blocking} blocking, {errors} error(s), {unexpected} unexpected difference(s)")

    def tiles(d: dict[str, int], colors: dict[str, str] | None = None) -> str:
        return "".join(f'<div class="tile"><div class="n" style="color:{(colors or {}).get(k, "#101828")}">{v}</div>'
                       f'<div class="k">{html.escape(k)}</div></div>' for k, v in d.items()) or "<em>none</em>"

    rows = []
    for i in rep.issues:
        origin = ""
        if i.origin:
            origin = html.escape(" ".join(x for x in (i.origin.file, i.origin.locator) if x))
        rows.append(
            f'<tr data-sev="{i.severity}" data-code="{i.code.value}" data-stage="{i.stage}">'
            f'<td><span class="pill" style="background:{_SEV_COLOR[i.severity]}">{i.severity}</span></td>'
            f"<td><code>{i.code.value}</code></td><td>{i.stage}</td><td>{_fmt(i.document_id)}</td>"
            f"<td><code>{_fmt(i.path)}</code></td><td>{_fmt(i.message)}</td>"
            f'<td class="j">{_fmt(i.expected)}</td><td class="j">{_fmt(i.observed)}</td><td>{origin}</td></tr>')
    chg = "".join(f"<tr><td>{c.kind}</td><td><code>{_fmt(c.path)}</code></td><td>{_fmt(c.rule)}</td>"
                  f'<td class="j">{_fmt(c.before)}</td><td class="j">{_fmt(c.after)}</td></tr>' for c in rep.changes)
    codes = sorted({i.code.value for i in rep.issues})
    opts = "".join(f'<option value="{c}">{c}</option>' for c in codes)
    stats = "".join(f"<tr><td>{html.escape(k)}</td><td>{_fmt(v)}</td></tr>" for k, v in rep.stats.items())
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;color:#101828;background:#f9fafb}}
header{{background:#fff;border-bottom:1px solid #eaecf0;padding:16px 24px}}
main{{padding:16px 24px;max-width:1400px}}
h1{{font-size:20px;margin:0}} h2{{font-size:16px;margin:24px 0 8px}}
.meta{{color:#475467;margin-top:4px}}
.tiles{{display:flex;flex-wrap:wrap;gap:8px}}
.tile{{background:#fff;border:1px solid #eaecf0;border-radius:8px;padding:8px 12px;min-width:120px}}
.tile .n{{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums}} .tile .k{{color:#475467;font-size:12px}}
table{{border-collapse:collapse;width:100%;background:#fff;border:1px solid #eaecf0}}
th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #eaecf0;vertical-align:top}}
th{{background:#f2f4f7;font-weight:600;position:sticky;top:0}}
td.j{{font-family:ui-monospace,monospace;font-size:12px;max-width:320px;word-break:break-word}}
.pill{{color:#fff;border-radius:10px;padding:1px 8px;font-size:12px}}
.bar{{display:flex;gap:8px;margin:8px 0}} select,input{{padding:4px 6px}}
.level{{display:inline-block;padding:2px 8px;border-radius:4px;background:{'#ecfdf3' if rep.post_import_verified else '#fffaeb'};
  color:{'#067647' if rep.post_import_verified else '#b54708'};font-weight:600}}
.outcome{{display:inline-block;padding:2px 8px;border-radius:4px;font-weight:600;margin-left:4px;
  background:{'#ecfdf3' if ok else '#fef3f2'};color:{'#067647' if ok else '#b42318'}}}
</style></head><body>
<header><h1>{html.escape(title)}</h1>
<div class="meta">run <code>{_fmt(rep.run_id)}</code> · corpus-transfer {_fmt(rep.tool_version)} ·
<span class="level">{html.escape(level)}</span>
<span class="outcome">{html.escape(outcome)}</span></div></header>
<main>
<h2>Annotations by status</h2><div class="tiles">{tiles(s['annotations_by_status'], _STATUS_COLOR)}</div>
<h2>Issues by severity</h2><div class="tiles">{tiles(s['issues_by_severity'], _SEV_COLOR)}</div>
<h2>Intended changes (approved mapping)</h2><div class="tiles">{tiles(s['changes_by_kind'])}</div>
<h2>Issues ({len(rep.issues)})</h2>
<div class="bar"><select id="fsev"><option value="">all severities</option><option>blocking</option><option>error</option>
<option>warning</option><option>info</option></select><select id="fcode"><option value="">all codes</option>{opts}</select>
<input id="ftext" placeholder="filter text / document"></div>
<table id="issues"><thead><tr><th>severity</th><th>code</th><th>stage</th><th>document</th><th>path</th><th>message</th>
<th>expected</th><th>observed</th><th>source</th></tr></thead><tbody>{''.join(rows)}</tbody></table>
<h2>Inputs</h2><table>{stats}</table>
<h2>Intended changes ({len(rep.changes)})</h2>
<table><thead><tr><th>kind</th><th>path</th><th>rule</th><th>before</th><th>after</th></tr></thead><tbody>{chg}</tbody></table>
</main>
<script>
const f=()=>{{const s=document.getElementById('fsev').value,c=document.getElementById('fcode').value,
t=document.getElementById('ftext').value.toLowerCase();
for(const r of document.querySelectorAll('#issues tbody tr')){{
r.style.display=(!s||r.dataset.sev===s)&&(!c||r.dataset.code===c)&&(!t||r.textContent.toLowerCase().includes(t))?'':'none'}}}};
for(const id of ['fsev','fcode','ftext'])document.getElementById(id).addEventListener('input',f);
</script></body></html>"""

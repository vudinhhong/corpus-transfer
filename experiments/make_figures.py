"""Figures for the paper, drawn from the experiment results (vector PDF).

fig1_architecture.pdf  - components and data flow
fig2_workflow.pdf      - run workflow with the three verification levels
fig5_detection.pdf     - E2: detection rate per fault operator, tool vs. baselines (+ false alarms)
fig6_scaling.pdf       - E4: run time per stage against corpus size
(fig3/fig4 are screenshots, made by screenshots.py.)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch  # noqa: E402

INK, MUTED, GRID = "#1f2328", "#59636e", "#d8dee4"
# blue, orange, aqua, yellow: still distinguishable in grey and for colour-blind readers
C = ["#257de0", "#f47230", "#00b894", "#f2a600"]
HATCH = ["", "///", "\\\\\\", "..."]
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 8, "axes.edgecolor": MUTED,
                     "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED, "text.color": INK,
                     "axes.spines.top": False, "axes.spines.right": False, "pdf.fonttype": 42})


def box(ax, x, y, w, h, title, lines=(), fc="#f6f8fa", ec=MUTED, bold=True, first=0.068, dy=0.036):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.008,rounding_size=0.012", fc=fc, ec=ec, lw=0.8))
    ax.text(x + w / 2, y + h - 0.025, title, ha="center", va="top", fontsize=8, fontweight="bold" if bold else None)
    for i, t in enumerate(lines):
        ax.text(x + w / 2, y + h - first - i * dy, t, ha="center", va="top", fontsize=6.6, color=MUTED)


def arrow(ax, a, b, text=None, rad=0.0, color=INK, style="-|>", ls="-"):
    ax.add_patch(FancyArrowPatch(a, b, arrowstyle=style, mutation_scale=8, lw=0.8, color=color, ls=ls,
                                 connectionstyle=f"arc3,rad={rad}"))
    if text:
        ax.text((a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + 0.015, text, ha="center", va="bottom", fontsize=6.3,
                color=MUTED)


def fig_architecture(out: Path) -> None:
    fig, ax = plt.subplots(figsize=(7.2, 3.9))
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    # interfaces
    box(ax, 0.03, 0.80, 0.94, 0.16, "Interfaces", ["CLI: inspect · suggest · convert · verify · diff · roundtrip",
                                                   "Python API  ·  local web UI (FastAPI)  ·  Docker images"],
        fc="#eef4fc", ec=C[0])
    # adapters
    box(ax, 0.03, 0.08, 0.22, 0.66, "Format adapters", ["BRAT standoff", "Label Studio JSON", "INCEpTION UIMA XMI",
                                                        "", "read → model + issues", "write → package + id map",
                                                        "declared capabilities", "entry-point plugins"])
    # core
    box(ax, 0.29, 0.08, 0.44, 0.66, "Core", [], fc="#ffffff")
    box(ax, 0.305, 0.47, 0.20, 0.19, "Internal model", ["code-point offsets", "text kept verbatim"], bold=True)
    box(ax, 0.515, 0.47, 0.20, 0.19, "Mapping", ["rules · decisions", "schema hashes"])
    box(ax, 0.305, 0.25, 0.20, 0.19, "Validation", ["structure census", "source issues"])
    box(ax, 0.515, 0.25, 0.20, 0.19, "Verification", ["document matching", "multisets · pairing"])
    box(ax, 0.305, 0.10, 0.41, 0.12, "Offset conversion", ["code point ↔ UTF-16 ↔ UTF-8, checked"])
    # run store
    box(ax, 0.77, 0.08, 0.20, 0.66, "Run store", ["manifest: hashes,", "tool versions", "normalized source",
                                                  "approved mapping", "target package", "report (JSON, HTML)", "",
                                                  "integration clients:", "Label Studio,", "INCEpTION (AERO)"])
    for x in (0.14, 0.51, 0.87):
        arrow(ax, (x, 0.80), (x, 0.745))
    arrow(ax, (0.25, 0.55), (0.30, 0.55))
    arrow(ax, (0.30, 0.30), (0.25, 0.30))
    arrow(ax, (0.72, 0.45), (0.77, 0.45))
    fig.savefig(out / "fig1_architecture.pdf", bbox_inches="tight")
    plt.close(fig)


def fig_workflow(out: Path) -> None:
    fig, ax = plt.subplots(figsize=(7.2, 3.2))
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1.16)
    ax.axis("off")
    steps = [("inspect", ["read source", "census + issues", "draft mapping"]),
             ("review", ["approve rules,", "decisions,", "accepted issues"]),
             ("convert", ["apply mapping", "→ expected corpus", "write + read back"]),
             ("import / export", ["target tool", "(Label Studio,", "INCEpTION)"]),
             ("verify", ["compare export", "with expected", "→ report"])]
    w, gap, y, h = 0.16, 0.04, 0.52, 0.36
    xs = [0.02 + i * (w + gap) for i in range(len(steps))]
    for i, (x, (t, ls)) in enumerate(zip(xs, steps, strict=True)):
        human = t == "review"
        box(ax, x, y, w, h, t, ls, fc="#fff4ec" if human else "#f6f8fa", ec=C[1] if human else MUTED,
            first=0.10, dy=0.065)
        if i:
            arrow(ax, (xs[i - 1] + w, y + h / 2), (x, y + h / 2))
    # verification levels
    lv = [(xs[0], "L1 source checks", "UNSUPPORTED_STRUCTURE, offsets, text"),
          (xs[2], "L2 read-back", "package re-read with the target adapter"),
          (xs[4] - 0.06, "L3 post-import", "export of the real tool")]
    for x, t, d in lv:
        ax.text(x + 0.005, 0.40, t, fontsize=7, fontweight="bold", color=C[0])
        ax.text(x + 0.005, 0.33, d, fontsize=6.3, color=MUTED)
    stat = "annotation status:  preserved · approved_change · blocked · unexpected_difference · ambiguous · not_compared"
    ax.text(0.5, 0.17, stat, ha="center", fontsize=7)
    ax.text(0.5, 0.07, "exit code 0 = verified, 1 = blocking or unexpected difference, 2 = usage error",
            ha="center", fontsize=6.6, color=MUTED)
    arrow(ax, (xs[1] + w / 2, y + h), (xs[4] + w / 2, y + h), rad=-0.12, color=MUTED, ls="--")
    ax.text((xs[1] + xs[4] + w) / 2, 1.10, "schema or mapping changed after approval ⇒ hash mismatch ⇒ review again",
            ha="center", fontsize=6.5, color=MUTED)
    fig.savefig(out / "fig2_workflow.pdf", bbox_inches="tight")
    plt.close(fig)


def fig_detection(res: dict, out: Path) -> None:
    """Annotated matrix: rows = injected fault (or benign variation), columns = method."""
    from matplotlib.colors import LinearSegmentedColormap

    syn = res["synthetic (vi)"]["stats"]
    rows = [k for k in syn if not k.startswith("benign")] + [k for k in syn if k.startswith("benign")]
    cols = [("tool_detected", "corpus-\ntransfer"), ("b1_counts", "B1\ncounts"), ("b2_strings", "B2\nstrings"),
            ("b3_rawdiff", "B3\nraw diff")]
    good = LinearSegmentedColormap.from_list("good", ["#ffffff", "#a9cdf5", C[0]])
    bad = LinearSegmentedColormap.from_list("bad", ["#ffffff", "#f9c3a3", C[1]])
    fig, ax = plt.subplots(figsize=(4.8, 4.4))
    for r, name in enumerate(rows):
        benign = name.startswith("benign")
        for c, (k, _) in enumerate(cols):
            v = 100 * syn[name].get(k, 0) / syn[name]["trials"]
            ax.add_patch(plt.Rectangle((c + 0.04, r + 0.06), 0.92, 0.88, color=(bad if benign else good)(v / 100),
                                       lw=0))
            ax.text(c + 0.5, r + 0.5, f"{v:.0f}", ha="center", va="center", fontsize=7.5,
                    color="white" if v > 70 else INK)
    nf = sum(not r.startswith("benign") for r in rows)
    ax.axhline(nf, color=INK, lw=0.8)
    ax.set_xlim(0, len(cols))
    ax.set_ylim(len(rows), 0)
    ax.set_xticks([c + 0.5 for c in range(len(cols))], [lab for _, lab in cols])
    ax.xaxis.tick_top()
    ax.set_yticks([r + 0.5 for r in range(len(rows))],
                  [n.replace("benign: ", "benign: ") for n in rows])
    ax.tick_params(length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.text(len(cols) + 0.3, nf / 2, "injected faults: % detected\n(higher is better)", rotation=270,
            ha="center", va="center", fontsize=6.8, color=MUTED)
    ax.text(len(cols) + 0.12, nf + (len(rows) - nf) / 2, "benign:\n% false\nalarms", ha="left", va="center",
            fontsize=6.4, color=MUTED)
    fig.tight_layout()
    fig.savefig(out / "fig5_detection.pdf", bbox_inches="tight")
    plt.close(fig)


def fig_scaling(rows: list[dict], out: Path) -> None:
    stages = [("read_source", "read BRAT"), ("apply_mapping", "apply mapping"),
              ("write_and_readback", "write + read back"), ("verify_export", "verify export")]
    fig, ax = plt.subplots(figsize=(4.6, 2.7))
    labels = [f"{r['documents']:,}\n({(r['spans'] + r['relations']) / 1000:.0f}k ann.)" for r in rows]
    left = [0.0] * len(rows)
    for j, (k, lab) in enumerate(stages):
        v = [r["seconds"][k] for r in rows]
        ax.barh(range(len(rows)), v, left=left, height=0.55, color=C[j], hatch=HATCH[j], edgecolor="white",
                lw=0.6, label=lab)
        left = [a + b for a, b in zip(left, v, strict=True)]
    for i, r in enumerate(rows):
        ax.text(left[i] + max(left) * 0.01, i, f"{r['total_seconds']:.1f} s", va="center", fontsize=7)
    ax.set_yticks(range(len(rows)), labels)
    ax.set_xlabel("wall-clock time (s), median of 3 runs")
    ax.set_ylabel("documents")
    ax.set_xlim(0, max(left) * 1.15)
    ax.xaxis.grid(True, color=GRID, lw=0.5)
    ax.set_axisbelow(True)
    ax.legend(ncol=2, loc="lower right", frameon=False, fontsize=6.8)
    fig.tight_layout()
    fig.savefig(out / "fig6_scaling.pdf", bbox_inches="tight")
    plt.close(fig)


def main(results: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    fig_architecture(out)
    fig_workflow(out)
    if (results / "e2_faults.json").exists():
        fig_detection(json.loads((results / "e2_faults.json").read_text()), out)
    if (results / "scaling.json").exists():
        fig_scaling(json.loads((results / "scaling.json").read_text()), out)
    print("figures:", sorted(p.name for p in out.iterdir()))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))

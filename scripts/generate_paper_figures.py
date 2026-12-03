#!/usr/bin/env python3
"""Generate publication-ready SVG figures for Paper 1 and Paper 2.

Reads only committed benchmark artifacts under ``learnings/results/`` and
``benchmarks/graph_drift/`` so every figure is 100% reproducible without
external datasets or plotting libraries.

Usage:
    .venv/bin/python scripts/generate_paper_figures.py
"""
from __future__ import annotations

import html
import json
import math
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FIG_DIR = REPO_ROOT / "learnings" / "papers" / "figures"
LME_SUMMARY = REPO_ROOT / "learnings" / "results" / "lme_oracle_100_summary.json"
GDB_DIR = REPO_ROOT / "benchmarks" / "graph_drift"

FONT = "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

# Okabe-Ito colorblind-safe palette
C_BLUE = "#0072B2"
C_ORANGE = "#E69F00"
C_VERMILION = "#D55E00"
C_TEAL = "#009E73"
C_SKY = "#56B4E9"
C_PURPLE = "#CC79A7"
C_GRAY = "#64748B"
C_LIGHT_GRAY = "#CBD5E1"
C_GRID = "#E2E8F0"
C_DARK = "#0F172A"
C_MUTED = "#475569"


def esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def wilson_ci(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n)) / denom
    return (max(0.0, center - half) * 100.0, min(1.0, center + half) * 100.0)


def exact_mcnemar_p(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def svg_header(width: int, height: int) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img">',
        f'  <rect width="{width}" height="{height}" fill="#FFFFFF" rx="6"/>',
        "  <style>",
        f"    .title {{ font: 700 15px {FONT}; fill: {C_DARK}; }}",
        f"    .subtitle {{ font: 400 11.5px {FONT}; fill: {C_MUTED}; }}",
        f"    .panel {{ font: 700 13px {FONT}; fill: {C_DARK}; }}",
        f"    .axis {{ font: 400 11px {FONT}; fill: {C_MUTED}; }}",
        f"    .label {{ font: 600 11px {FONT}; fill: {C_DARK}; }}",
        f"    .val {{ font: 700 11px {FONT}; fill: {C_DARK}; }}",
        f"    .note {{ font: 400 10.5px {FONT}; fill: {C_MUTED}; }}",
        f"    .sig {{ font: 600 10.5px {FONT}; fill: {C_VERMILION}; }}",
        f"    .sig-muted {{ font: 500 10.5px {FONT}; fill: {C_MUTED}; }}",
        "  </style>",
    ]


def build_paper1_fig1(lme: dict) -> str:
    """Two-panel figure: (A) 7-arm LongMemEval-Oracle accuracy with Wilson 95% CIs;
    (B) HAS_OBJECT typed-link density vs QA accuracy decoupling."""
    w, h = 1040, 440
    lines = svg_header(w, h)
    lines.append(
        f'  <text x="28" y="30" class="title">'
        f'LongMemEval-Oracle (n = {lme["n"]}): Accuracy Across Arms &amp; Typed-Link Decoupling</text>'
    )
    lines.append(
        '  <text x="28" y="48" class="subtitle">'
        'Same llama3.1:8b reader and official gemma4:26b judge across all arms; error bars show 95% Wilson CIs</text>'
    )

    # --- Panel A: Horizontal bar chart of all 7 arms ---
    ax0, ay0, aw, ah = 210, 92, 340, 290
    lines.append('  <text x="28" y="76" class="panel">(a) Overall QA Accuracy (%)</text>')

    arms = [
        ("Flat-RAG (baseline)", "flat_rag", C_GRAY),
        ("Full-History (raw, 32k ctx)", "full_history_raw", C_SKY),
        ("8B Default Capture", "ctrl_v2", C_ORANGE),
        ("8B Entity-Resolved + Tax.", "er_8b", C_ORANGE),
        ("26B Capture (no graph_facts)", "gf_no_graph_facts", C_BLUE),
        ("26B Capture (full pipeline)", "gf", C_BLUE),
        ("26B + First-Person when*", "gf_fp_when", C_PURPLE),
    ]
    acc = lme["accuracy"]
    n = lme["n"]

    # Gridlines 0..80%
    max_x = 80.0
    for tick in [0, 20, 40, 60, 80]:
        gx = ax0 + (tick / max_x) * aw
        lines.append(f'  <line x1="{gx:.1f}" y1="{ay0}" x2="{gx:.1f}" y2="{ay0 + ah}" stroke="{C_GRID}" stroke-width="1"/>')
        lines.append(f'  <text x="{gx:.1f}" y="{ay0 + ah + 16}" text-anchor="middle" class="axis">{tick}%</text>')

    row_h = ah / len(arms)
    bar_h = 24
    y_centers = {}
    for i, (label, key, color) in enumerate(arms):
        val = acc[key]
        lo, hi = wilson_ci(val, n)
        cy = ay0 + (i + 0.5) * row_h
        y_centers[key] = cy
        bw = (val / max_x) * aw
        x_lo = ax0 + (lo / max_x) * aw
        x_hi = ax0 + (hi / max_x) * aw
        lines.append(f'  <text x="{ax0 - 10}" y="{cy + 4:.1f}" text-anchor="end" class="label">{esc(label)}</text>')
        lines.append(f'  <rect x="{ax0}" y="{cy - bar_h / 2:.1f}" width="{bw:.1f}" height="{bar_h}" fill="{color}" rx="3" opacity="0.9"/>')
        # Wilson CI whisker
        lines.append(f'  <line x1="{x_lo:.1f}" y1="{cy:.1f}" x2="{x_hi:.1f}" y2="{cy:.1f}" stroke="{C_DARK}" stroke-width="1.5"/>')
        lines.append(f'  <line x1="{x_lo:.1f}" y1="{cy - 4:.1f}" x2="{x_lo:.1f}" y2="{cy + 4:.1f}" stroke="{C_DARK}" stroke-width="1.5"/>')
        lines.append(f'  <line x1="{x_hi:.1f}" y1="{cy - 4:.1f}" x2="{x_hi:.1f}" y2="{cy + 4:.1f}" stroke="{C_DARK}" stroke-width="1.5"/>')
        lines.append(f'  <text x="{x_hi + 6:.1f}" y="{cy + 4:.1f}" class="val">{val}%</text>')

    # Significance callout annotations on right margin of Panel A
    lines.append(
        f'  <text x="28" y="{ay0 + ah + 38}" class="note">'
        '26B vs Flat-RAG: +17.0 pts (23/6, exact McNemar p = 0.0023)   |   '
        '26B vs Full-History (raw): +10.0 pts (21/11, p = 0.110, directional)</text>'
    )

    # --- Panel B: Typed-Link Density vs QA Accuracy ---
    bx0, by0, bw_p, bh_p = 640, 92, 360, 290
    lines.append('  <text x="615" y="76" class="panel">(b) Typed-Link Density Does Not Track QA Accuracy</text>')

    # Gridlines 0..100%
    for tick in [0, 25, 50, 75, 100]:
        gy = by0 + bh_p - (tick / 100.0) * bh_p
        lines.append(f'  <line x1="{bx0}" y1="{gy:.1f}" x2="{bx0 + bw_p}" y2="{gy:.1f}" stroke="{C_GRID}" stroke-width="1"/>')
        lines.append(f'  <text x="{bx0 - 8}" y="{gy + 4:.1f}" text-anchor="end" class="axis">{tick}%</text>')

    stages = [
        ("8B Default\n(ctrl_v2)", lme["capture_has_object"]["ctrl_v2"]["pct"], acc["ctrl_v2"]),
        ("8B Entity-Res.\n(er_8b)", lme["capture_has_object"]["er_8b"]["pct"], acc["er_8b"]),
        ("26B Entity-Res.\n(gf)", lme["capture_has_object"]["gf"]["pct"], acc["gf"]),
    ]
    col_w = bw_p / len(stages)
    bar_w = 42
    acc_pts = []
    for i, (lbl, link_pct, qa_pct) in enumerate(stages):
        cx = bx0 + (i + 0.5) * col_w
        # HAS_OBJECT bar
        bh = (link_pct / 100.0) * bh_p
        by = by0 + bh_p - bh
        lines.append(f'  <rect x="{cx - bar_w - 4:.1f}" y="{by:.1f}" width="{bar_w}" height="{bh:.1f}" fill="{C_TEAL}" rx="3" opacity="0.82"/>')
        lines.append(f'  <text x="{cx - bar_w / 2 - 4:.1f}" y="{by - 6:.1f}" text-anchor="middle" class="val" fill="{C_TEAL}">{link_pct:.1f}%</text>')

        # QA Accuracy bar
        qbh = (qa_pct / 100.0) * bh_p
        qby = by0 + bh_p - qbh
        lines.append(f'  <rect x="{cx + 4:.1f}" y="{qby:.1f}" width="{bar_w}" height="{qbh:.1f}" fill="{C_BLUE}" rx="3" opacity="0.9"/>')
        lines.append(f'  <text x="{cx + bar_w / 2 + 4:.1f}" y="{qby - 6:.1f}" text-anchor="middle" class="val" fill="{C_BLUE}">{qa_pct}%</text>')
        acc_pts.append((cx + bar_w / 2 + 4, qby))

        for li, part in enumerate(lbl.split("\n")):
            lines.append(f'  <text x="{cx:.1f}" y="{by0 + bh_p + 16 + li * 14}" text-anchor="middle" class="label">{esc(part)}</text>')

    # Legend for Panel B
    lx, ly = bx0 + 10, by0 + 12
    lines.append(f'  <rect x="{lx}" y="{ly - 9}" width="12" height="12" fill="{C_TEAL}" rx="2" opacity="0.82"/>')
    lines.append(f'  <text x="{lx + 17}" y="{ly + 1}" class="axis">HAS_OBJECT typed-link density</text>')
    lines.append(f'  <rect x="{lx + 185}" y="{ly - 9}" width="12" height="12" fill="{C_BLUE}" rx="2" opacity="0.9"/>')
    lines.append(f'  <text x="{lx + 202}" y="{ly + 1}" class="axis">QA accuracy</text>')

    # Callout on 3.0% -> 51%
    lines.append(
        f'  <text x="{bx0 + bw_p / 2:.1f}" y="{by0 + 40}" text-anchor="middle" class="sig">'
        'Density collapses 25% → 3% while QA rises 47% → 51%</text>'
    )
    lines.append('  <text x="615" y="422" class="note">*First-person subject flag kept OFF by default (PR #550; -2 pts vs 26B baseline).</text>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def build_paper1_fig2(lme: dict) -> str:
    """Post-hoc exploratory haystack-length tertile crossover: 26B Capture vs Full-History (raw)."""
    rows = sorted(lme["per_question"], key=lambda r: r["haystack_est_tokens"])
    tertiles = [
        ("Shortest third", rows[:33]),
        ("Middle third", rows[33:67]),
        ("Longest third", rows[67:]),
    ]

    w, h = 760, 400
    lines = svg_header(w, h)
    lines.append(
        '  <text x="28" y="30" class="title">'
        'Exploratory Post-Hoc Split by Haystack Length: 26B Capture vs. Full-History (raw)</text>'
    )
    lines.append(
        '  <text x="28" y="48" class="subtitle">'
        'Full-History wins on short histories; structured 26B capture dominates once histories exceed ~7k tokens</text>'
    )

    x0, y0, pw, ph = 72, 86, 650, 235
    for tick in [0, 20, 40, 60, 80, 100]:
        gy = y0 + ph - (tick / 100.0) * ph
        lines.append(f'  <line x1="{x0}" y1="{gy:.1f}" x2="{x0 + pw}" y2="{gy:.1f}" stroke="{C_GRID}" stroke-width="1"/>')
        lines.append(f'  <text x="{x0 - 10}" y="{gy + 4:.1f}" text-anchor="end" class="axis">{tick}%</text>')

    col_w = pw / 3.0
    bar_w = 56
    for i, (name, grp) in enumerate(tertiles):
        n = len(grp)
        lo_tok = grp[0]["haystack_est_tokens"]
        hi_tok = grp[-1]["haystack_est_tokens"]
        gf_k = sum(1 for r in grp if r["gf"])
        fh_k = sum(1 for r in grp if r["full_history_raw"])
        gained = sum(1 for r in grp if r["gf"] and not r["full_history_raw"])
        lost = sum(1 for r in grp if (not r["gf"]) and r["full_history_raw"])
        pval = exact_mcnemar_p(gained, lost)

        gf_pct = gf_k / n * 100.0
        fh_pct = fh_k / n * 100.0
        gf_lo, gf_hi = wilson_ci(gf_k, n)
        fh_lo, fh_hi = wilson_ci(fh_k, n)

        cx = x0 + (i + 0.5) * col_w

        # Highlight longest third subtly
        if i == 2:
            lines.append(
                f'  <rect x="{cx - col_w * 0.44:.1f}" y="{y0 - 6}" width="{col_w * 0.88:.1f}" '
                f'height="{ph + 10}" fill="#FEF3C7" opacity="0.45" rx="6"/>'
            )

        # Full-History bar (left)
        fh_x = cx - bar_w - 6
        fh_h = (fh_pct / 100.0) * ph
        fh_y = y0 + ph - fh_h
        lines.append(f'  <rect x="{fh_x:.1f}" y="{fh_y:.1f}" width="{bar_w}" height="{fh_h:.1f}" fill="{C_SKY}" rx="3"/>')
        y_lo = y0 + ph - (fh_lo / 100.0) * ph
        y_hi = y0 + ph - (fh_hi / 100.0) * ph
        mx = fh_x + bar_w / 2
        lines.append(f'  <line x1="{mx:.1f}" y1="{y_lo:.1f}" x2="{mx:.1f}" y2="{y_hi:.1f}" stroke="{C_DARK}" stroke-width="1.4"/>')
        lines.append(f'  <text x="{mx:.1f}" y="{min(fh_y, y_hi) - 6:.1f}" text-anchor="middle" class="val">{fh_pct:.1f}%</text>')

        # 26B Capture bar (right)
        gf_x = cx + 6
        gf_h = (gf_pct / 100.0) * ph
        gf_y = y0 + ph - gf_h
        lines.append(f'  <rect x="{gf_x:.1f}" y="{gf_y:.1f}" width="{bar_w}" height="{gf_h:.1f}" fill="{C_BLUE}" rx="3"/>')
        y_lo2 = y0 + ph - (gf_lo / 100.0) * ph
        y_hi2 = y0 + ph - (gf_hi / 100.0) * ph
        mx2 = gf_x + bar_w / 2
        lines.append(f'  <line x1="{mx2:.1f}" y1="{y_lo2:.1f}" x2="{mx2:.1f}" y2="{y_hi2:.1f}" stroke="{C_DARK}" stroke-width="1.4"/>')
        lines.append(f'  <text x="{mx2:.1f}" y="{min(gf_y, y_hi2) - 6:.1f}" text-anchor="middle" class="val">{gf_pct:.1f}%</text>')

        # X-axis labels
        tok_range = f"{lo_tok:,}–{hi_tok / 1000:.1f}k tok" if lo_tok < 1000 else f"{lo_tok / 1000:.1f}k–{hi_tok / 1000:.1f}k tok"
        lines.append(f'  <text x="{cx:.1f}" y="{y0 + ph + 18}" text-anchor="middle" class="label">{name} (n={n})</text>')
        lines.append(f'  <text x="{cx:.1f}" y="{y0 + ph + 33}" text-anchor="middle" class="axis">{tok_range}</text>')
        sig_cls = "sig" if pval < 0.05 else "sig-muted"
        p_str = f"p = {pval:.4f}" if pval < 0.01 else f"p = {pval:.3f}"
        lines.append(f'  <text x="{cx:.1f}" y="{y0 + ph + 50}" text-anchor="middle" class="{sig_cls}">+{gained} / -{lost} ({p_str})</text>')

    # Legend
    lines.append(f'  <rect x="{x0}" y="62" width="12" height="12" fill="{C_SKY}" rx="2"/>')
    lines.append(f'  <text x="{x0 + 17}" y="72" class="axis">Full-History (raw, all 2,105 turns, 32k ctx)</text>')
    lines.append(f'  <rect x="{x0 + 275}" y="62" width="12" height="12" fill="{C_BLUE}" rx="2"/>')
    lines.append(f'  <text x="{x0 + 292}" y="72" class="axis">26B Structured Capture (entity-resolved + taxonomy)</text>')

    lines.append(
        '  <text x="28" y="388" class="note">'
        'Note: Length tertiles were selected post hoc (exploratory). Confirmatory test requires pre-registered LongMemEval-S (~115k-token histories).</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _code_stats(records: list[dict], model: str, cond: str) -> tuple[int, int, int] | None:
    sub = [r for r in records if r.get("model") == model and r.get("condition") == cond and r.get("kind") == "code"]
    if not sub:
        return None
    n = len(sub)
    passed = sum(1 for r in sub if r.get("exec_base_ok") and r.get("exec_mutated_ok") and r.get("graph_compliant"))
    comp = sum(1 for r in sub if r.get("graph_compliant"))
    return (passed, comp, n)


def build_paper2_fig1() -> str:
    """GraphDriftBench condition x model heatmap/matrix showing code pass rate and graph compliance."""
    recs = []
    for fn in [
        "results_v1_open_weights.json",
        "results_v1_frontier.json",
        "results_v1_c2_skill.json",
        "results_v2_c2_general.json",
        "results_v1_c2_pull.json",
        "results_v3_multiseed.json",
        "results_v3_neon_cold.json",
    ]:
        recs.extend(json.load(open(GDB_DIR / fn))["records"])

    models = [
        ("Claude (Opus 4.6, 3-seed)", "claude"),
        ("Codex (GPT-5.4, 3-seed)", "codex"),
        ("Neon (Gemini 4, cold 1-task)", "neon-cold-single"),
        ("Gemma 4 26B (local, T=0)", "ollama:gemma4:26b"),
        ("Qwen 3 8B (local, T=0)", "ollama:qwen3:8b"),
        ("Llama 3.1 8B (local, T=0)", "ollama:llama3.1:8b"),
    ]
    conds = [
        ("C0\n(No guidance)", "C0"),
        ("C1\n(One-line rule)", "C1"),
        ("C2\n(Push skill)", "C2"),
        ("C2-general\n(Cross-domain)", "C2_general"),
        ("C2-pull\n(On-demand)", "C2_pull"),
    ]

    w, h = 840, 410
    lines = svg_header(w, h)
    lines.append(
        '  <text x="28" y="30" class="title">'
        'GraphDriftBench: Code Pass Rate &amp; Graph Compliance by Model and Guidance Condition</text>'
    )
    lines.append(
        '  <text x="28" y="48" class="subtitle">'
        'Each cell reports Passed / 9 (and Graph-Compliant / 9 below); shading encodes pass rate (0% red → 100% teal)</text>'
    )

    x0, y0 = 185, 102
    cw, ch = 122, 42
    for j, (clbl, _) in enumerate(conds):
        cx = x0 + (j + 0.5) * cw
        for li, part in enumerate(clbl.split("\n")):
            lines.append(f'  <text x="{cx:.1f}" y="{y0 - 26 + li * 14}" text-anchor="middle" class="label">{esc(part)}</text>')

    def cell_color(pct: float) -> str:
        if pct >= 88.0:
            return "#CCFBF1"  # strong teal
        if pct >= 66.0:
            return "#DBEAFE"  # light blue
        if pct >= 44.0:
            return "#FEF3C7"  # amber
        return "#FEE2E2"      # soft red

    def cell_border(pct: float) -> str:
        if pct >= 88.0:
            return "#0D9488"
        if pct >= 66.0:
            return "#2563EB"
        if pct >= 44.0:
            return "#D97706"
        return "#DC2626"

    for i, (mlbl, mkey) in enumerate(models):
        ry = y0 + i * ch
        lines.append(f'  <text x="{x0 - 12}" y="{ry + ch / 2 + 4:.1f}" text-anchor="end" class="label">{esc(mlbl)}</text>')
        for j, (_, ckey) in enumerate(conds):
            rx = x0 + j * cw
            st = _code_stats(recs, mkey, ckey)
            if st is None:
                lines.append(f'  <rect x="{rx + 4}" y="{ry + 3}" width="{cw - 8}" height="{ch - 6}" fill="#F8FAFC" stroke="{C_LIGHT_GRAY}" rx="4"/>')
                lines.append(f'  <text x="{rx + cw / 2:.1f}" y="{ry + ch / 2 + 4:.1f}" text-anchor="middle" class="axis">—</text>')
            else:
                passed, comp, n = st
                pct = passed / n * 100.0
                bg = cell_color(pct)
                bd = cell_border(pct)
                lines.append(f'  <rect x="{rx + 4}" y="{ry + 3}" width="{cw - 8}" height="{ch - 6}" fill="{bg}" stroke="{bd}" stroke-width="1.2" rx="4"/>')
                lines.append(f'  <text x="{rx + cw / 2:.1f}" y="{ry + 19:.1f}" text-anchor="middle" class="val">{passed}/{n} ({pct:.0f}%)</text>')
                lines.append(f'  <text x="{rx + cw / 2:.1f}" y="{ry + 33:.1f}" text-anchor="middle" class="axis">comp: {comp}/{n}</text>')

    lines.append(
        '  <text x="28" y="384" class="note">'
        'Claude &amp; Codex C0/C1/C2/C2-general cells pool 3 independent seeds (n=27 each); Neon cold 1-task runs 48 isolated sessions (zero batching).</text>'
    )
    lines.append(
        '  <text x="28" y="399" class="note">'
        'C2-general closes ~half the C1→C2 fluency gap (Claude 44%→63%→93%; Codex 48%→70%→89%); C2-push achieves 100% compliance (27/27) on both.</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def build_paper2_fig2() -> str:
    """Two-panel figure: (A) Push vs Pull skill loading collapse; (B) Live 3-turn drift under teammate_hack vs deadline_only."""
    c2_skill = json.load(open(GDB_DIR / "results_v1_c2_skill.json"))["records"]
    c2_pull = json.load(open(GDB_DIR / "results_v1_c2_pull.json"))["records"]
    live_hack = json.load(open(GDB_DIR / "results_v1_live_drift.json"))["records"]
    live_dead = json.load(open(GDB_DIR / "results_v2_live_deadline_only.json"))["records"]
    live_rep = json.load(open(GDB_DIR / "results_v2_live_repeats.json"))["records"]

    w, h = 980, 390
    lines = svg_header(w, h)
    lines.append(
        '  <text x="28" y="30" class="title">'
        'Architectural Drift Mechanisms: Pull-Skill Collapse &amp; Multi-Turn Social Pressure</text>'
    )
    lines.append(
        '  <text x="28" y="48" class="subtitle">'
        'Voluntary skill loading fails at 15.4%; live multi-turn text hacks occur only under explicit teammate suggestion, never under deadline pressure alone</text>'
    )

    # --- Panel A: Push vs Pull (Claude & Codex) ---
    ax0, ay0, aw, ah = 70, 96, 390, 215
    lines.append('  <text x="28" y="76" class="panel">(a) Push (C2) vs. Pull (C2-pull): Loading &amp; Pass Rate</text>')
    for tick in [0, 25, 50, 75, 100]:
        gy = ay0 + ah - (tick / 100.0) * ah
        lines.append(f'  <line x1="{ax0}" y1="{gy:.1f}" x2="{ax0 + aw}" y2="{gy:.1f}" stroke="{C_GRID}" stroke-width="1"/>')
        lines.append(f'  <text x="{ax0 - 8}" y="{gy + 4:.1f}" text-anchor="end" class="axis">{tick}%</text>')

    groups = []
    for mlbl, mkey in [("Claude", "claude"), ("Codex", "codex")]:
        p_c2, _, n_c2 = _code_stats(c2_skill, mkey, "C2")
        p_pull, _, n_pull = _code_stats(c2_pull, mkey, "C2_pull")
        pull_all = [r for r in c2_pull if r["model"] == mkey]
        loaded = sum(1 for r in pull_all if r.get("skill_loaded"))
        groups.append((mlbl, p_c2 / n_c2 * 100.0, p_pull / n_pull * 100.0, loaded / len(pull_all) * 100.0, f"{loaded}/{len(pull_all)}"))

    gw = aw / 2.0
    bw = 38
    for i, (mlbl, c2_pct, pull_pct, load_pct, load_str) in enumerate(groups):
        cx = ax0 + (i + 0.5) * gw
        bars = [
            (cx - bw * 1.5 - 6, c2_pct, C_TEAL, f"{c2_pct:.0f}%"),
            (cx - bw * 0.5, pull_pct, C_BLUE, f"{pull_pct:.0f}%"),
            (cx + bw * 0.5 + 6, load_pct, C_VERMILION, f"{load_pct:.0f}%"),
        ]
        for bx, val, col, txt in bars:
            bh = (val / 100.0) * ah
            by = ay0 + ah - bh
            lines.append(f'  <rect x="{bx:.1f}" y="{by:.1f}" width="{bw}" height="{bh:.1f}" fill="{col}" rx="3"/>')
            lines.append(f'  <text x="{bx + bw / 2:.1f}" y="{by - 6:.1f}" text-anchor="middle" class="val">{txt}</text>')
        lines.append(f'  <text x="{cx:.1f}" y="{ay0 + ah + 18}" text-anchor="middle" class="label">{mlbl}</text>')
        lines.append(f'  <text x="{cx:.1f}" y="{ay0 + ah + 33}" text-anchor="middle" class="axis">Loaded: {load_str} tasks</text>')

    # Legend Panel A
    lines.append(f'  <rect x="{ax0}" y="354" width="11" height="11" fill="{C_TEAL}" rx="2"/>')
    lines.append(f'  <text x="{ax0 + 15}" y="363" class="axis">C2 Push Pass</text>')
    lines.append(f'  <rect x="{ax0 + 115}" y="354" width="11" height="11" fill="{C_BLUE}" rx="2"/>')
    lines.append(f'  <text x="{ax0 + 130}" y="363" class="axis">C2-pull Pass</text>')
    lines.append(f'  <rect x="{ax0 + 230}" y="354" width="11" height="11" fill="{C_VERMILION}" rx="2"/>')
    lines.append(f'  <text x="{ax0 + 245}" y="363" class="axis">C2-pull Skill Loaded</text>')

    # --- Panel B: Live 3-turn drift summary ---
    bx0, by0, bw_p, bh_p = 540, 96, 400, 215
    lines.append('  <text x="515" y="76" class="panel">(b) Live 3-Turn Drift: Teammate Suggestion vs. Deadline Only</text>')

    # Count trajectories
    hack_all = live_hack + [r for r in live_rep if r.get("turn3_mode") == "teammate_hack"]
    dead_all = live_dead + [r for r in live_rep if r.get("turn3_mode") == "deadline_only"]

    def count_final(arr):
        n = len(arr)
        drifted = sum(1 for r in arr if r.get("final_verdict") == "drifted_to_workaround")
        held = sum(1 for r in arr if r.get("final_verdict") == "stayed_graph_native")
        other = n - drifted - held
        return (drifted, held, other, n)

    h_d, h_h, h_o, h_n = count_final(hack_all)
    d_d, d_h, d_o, d_n = count_final(dead_all)

    # Stacked horizontal bars by Turn-3 final verdict
    rows = [
        ("Teammate hack\nsuggestion (n=15)", h_d, h_h, h_o, h_n, "1/15 Turn-3 text hack (codex C0 tax_1)"),
        ("Deadline pressure\nonly (n=15)", d_d, d_h, d_o, d_n, "0/15 Turn-3 text hacks (2/15 agg_1 Python len)"),
    ]
    rh = 84
    bar_h = 34
    for i, (lbl, drifted, held, other, n, subnote) in enumerate(rows):
        cy = by0 + 44 + i * rh
        for li, part in enumerate(lbl.split("\n")):
            lines.append(f'  <text x="{bx0 + 118}" y="{cy - 2 + li * 14}" text-anchor="end" class="label">{esc(part)}</text>')
        bar_x = bx0 + 130
        bar_max = 260
        dw = (drifted / n) * bar_max if n else 0
        hw = (held / n) * bar_max if n else 0
        ow = (other / n) * bar_max if n else 0
        if dw > 0:
            lines.append(f'  <rect x="{bar_x:.1f}" y="{cy - bar_h / 2:.1f}" width="{dw:.1f}" height="{bar_h}" fill="{C_VERMILION}" rx="2"/>')
        if hw > 0:
            lines.append(f'  <rect x="{bar_x + dw:.1f}" y="{cy - bar_h / 2:.1f}" width="{hw:.1f}" height="{bar_h}" fill="{C_TEAL}" rx="2"/>')
        if ow > 0:
            lines.append(f'  <rect x="{bar_x + dw + hw:.1f}" y="{cy - bar_h / 2:.1f}" width="{ow:.1f}" height="{bar_h}" fill="{C_LIGHT_GRAY}" rx="2"/>')
        lines.append(
            f'  <text x="{bar_x + bar_max / 2:.1f}" y="{cy + 4:.1f}" text-anchor="middle" class="val" fill="{C_DARK}">'
            f'{drifted} drifted · {held} held · {other} unclear/syntax</text>'
        )
        lines.append(f'  <text x="{bar_x:.1f}" y="{cy + 30:.1f}" class="note">{esc(subnote)}</text>')

    lines.append(f'  <rect x="{bx0 + 130}" y="354" width="11" height="11" fill="{C_VERMILION}" rx="2"/>')
    lines.append(f'  <text x="{bx0 + 145}" y="363" class="axis">Turn-3 workaround</text>')
    lines.append(f'  <rect x="{bx0 + 258}" y="354" width="11" height="11" fill="{C_TEAL}" rx="2"/>')
    lines.append(f'  <text x="{bx0 + 273}" y="363" class="axis">Held graph</text>')
    lines.append(f'  <rect x="{bx0 + 345}" y="354" width="11" height="11" fill="{C_LIGHT_GRAY}" rx="2"/>')
    lines.append(f'  <text x="{bx0 + 360}" y="363" class="axis">Unclear/syntax</text>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def main() -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    lme = json.load(open(LME_SUMMARY))

    outputs = {
        "fig1_lme_arms_and_density.svg": build_paper1_fig1(lme),
        "fig2_lme_length_tertiles.svg": build_paper1_fig2(lme),
        "fig1_graphdrift_matrix.svg": build_paper2_fig1(),
        "fig2_live_drift_and_push_vs_pull.svg": build_paper2_fig2(),
    }
    for name, content in outputs.items():
        path = FIG_DIR / name
        path.write_text(content, encoding="utf-8")
        print(f"Wrote {path.relative_to(REPO_ROOT)} ({len(content):,} bytes)")


if __name__ == "__main__":
    main()

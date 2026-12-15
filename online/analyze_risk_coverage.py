#!/usr/bin/env python3
"""Risk-coverage curves and AURC from frozen predictions on 60 independent
scenarios.

For each candidate source (rule, llm) and probability mapping (uncalibrated,
Platt, isotonic) we sweep the probability threshold under the online
prefilter and record coverage = |automatic|/N and risk = |adverse|/|automatic|.
The area under the risk-coverage curve (AURC, lower is better) summarizes the
whole trade-off instead of a single operating point.

Inputs (derived_data):
    predictions_rule.csv, predictions_llm.csv
    outcomes_rule.csv, outcomes_qwen.csv
    model_statistics.csv (frozen operating points, for markers)
Outputs (derived_data):
    risk_coverage_curves.csv, risk_coverage_summary.csv
    ../figures/figv2_08_risk_coverage.png
"""

import csv
import io
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "derived_data"
FIG = ROOT / "figures"

MAPPINGS = ("uncalibrated", "platt", "isotonic")
TAU_GRID = np.linspace(1.0, 0.0, 101)


def read_csv(path):
    with io.open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def load_source(pred_file, outcome_file):
    pred = {r["scenario_group"]: r for r in read_csv(DATA / pred_file)}
    out = {r["scenario_group"]: r for r in read_csv(DATA / outcome_file)}
    if set(pred) != set(out):
        raise ValueError(f"{pred_file} and {outcome_file} scenario sets differ")
    groups = sorted(pred)
    return groups, pred, out


def sweep(groups, pred, out, mapping):
    """Return list of dicts for every threshold in TAU_GRID."""
    rows = []
    for tau in TAU_GRID:
        automatic = adverse = recovered = 0
        for gid in groups:
            if pred[gid].get("online_allowed") != "True":
                continue
            if float(pred[gid][mapping]) < tau:
                continue
            automatic += 1
            if out[gid].get("adverse_action") == "True":
                adverse += 1
            if out[gid].get("recovery_verified") == "True":
                recovered += 1
        coverage = automatic / len(groups)
        risk = adverse / automatic if automatic else 0.0
        rows.append({
            "mapping": mapping,
            "threshold": f"{tau:.4f}",
            "coverage": f"{coverage:.6f}",
            "risk": f"{risk:.6f}",
            "automatic": automatic,
            "adverse": adverse,
            "recovered": recovered,
        })
    return rows


def aurc(rows, coverage_cap=1.0):
    """Trapezoidal integral of risk with respect to coverage up to a cap."""
    area = 0.0
    prev_cov = 0.0
    prev_risk = 0.0
    for prev, curr in zip(rows, rows[1:]):
        dc = float(curr["coverage"]) - float(prev["coverage"])
        if dc > 0:
            lo = min(float(prev["coverage"]), coverage_cap)
            hi = min(float(curr["coverage"]), coverage_cap)
            if hi <= lo:
                continue
            area += 0.5 * (float(curr["risk"]) + float(prev["risk"])) * (hi - lo)
    return area


def make_figure(curves, summary, model_stats):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({
        "font.family": "DejaVu Sans",
        "axes.unicode_minus": False,
        "figure.dpi": 160,
        "savefig.dpi": 240,
        "font.size": 9,
    })
    colors = {"uncalibrated": "#2563A8", "platt": "#D97706", "isotonic": "#15803D"}
    labels = {"rule": "Deterministic rule", "llm": "Single-turn LLM"}
    fig, axes = plt.subplots(1, 2, figsize=(10.6, 4.0), sharey=True)
    for ax, source, title in zip(axes, ("rule", "llm"),
                                 ("(a) Rule candidates", "(b) Single-turn LLM candidates")):
        for mapping in MAPPINGS:
            rows = [r for r in curves[source] if r["mapping"] == mapping]
            cov = [float(r["coverage"]) for r in rows]
            risk = [float(r["risk"]) for r in rows]
            aurc_value = summary[(source, mapping)]["aurc"]
            ax.plot(cov, risk, color=colors[mapping], lw=1.4,
                    label=f"{mapping} (AURC {aurc_value:.3f})")
        # frozen operating points from model_statistics.csv
        for mapping in MAPPINGS:
            match = next(
                (r for r in model_stats
                 if r["model"] == source and r["probability_mapping"] == mapping),
                None,
            )
            if match is None:
                continue
            automatic = int(match["automatic"])
            adverse = int(match["adverse"])
            cov_op = automatic / int(match["scenarios"])
            risk_op = adverse / automatic if automatic else 0.0
            ax.scatter([cov_op], [risk_op], marker="o", s=42,
                       facecolor="white", edgecolor=colors[mapping],
                       linewidth=1.5, zorder=5)
        ax.set_xlabel("Coverage (fraction automatically executed)")
        ax.set_title(title)
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 0.32)
        ax.grid(alpha=0.25, lw=0.4)
        ax.legend(frameon=False, fontsize=7.5, loc="upper left")
    axes[0].set_ylabel("Risk (adverse-action rate among automatic)")
    fig.tight_layout()
    fig.savefig(FIG / "figv2_08_risk_coverage.png",
                bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    FIG.mkdir(exist_ok=True)
    sources = {
        "rule": load_source("predictions_rule.csv", "outcomes_rule.csv"),
        "llm": load_source("predictions_llm.csv", "outcomes_qwen.csv"),
    }
    curves = {}
    summary = {}
    curve_rows = []
    all_rows_by_key = {}
    for source, (groups, pred, out) in sources.items():
        curves[source] = []
        for mapping in MAPPINGS:
            rows = sweep(groups, pred, out, mapping)
            curves[source].extend(rows)
            all_rows_by_key[(source, mapping)] = rows
            max_cov = max(float(r["coverage"]) for r in rows)
            risk_at_max = next(
                float(r["risk"]) for r in rows
                if abs(float(r["coverage"]) - max_cov) < 1e-12
            )
            summary[(source, mapping)] = {
                "aurc": aurc(rows),
                "max_coverage": max_cov,
                "risk_at_max_coverage": risk_at_max,
            }
            for row in rows:
                curve_rows.append({"source": source, **row})
    common_cap = min(s["max_coverage"] for s in summary.values())
    for key in all_rows_by_key:
        summary[key]["aurc_common_coverage"] = aurc(all_rows_by_key[key], common_cap)
    summary_rows = [
        {"source": source, "mapping": mapping, **summary[(source, mapping)]}
        for source in ("rule", "llm") for mapping in MAPPINGS
    ]
    with (DATA / "risk_coverage_curves.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["source", "mapping", "threshold",
                                                    "coverage", "risk", "automatic",
                                                    "adverse", "recovered"])
        writer.writeheader()
        writer.writerows(curve_rows)
    with (DATA / "risk_coverage_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "source", "mapping", "aurc", "aurc_common_coverage",
            "max_coverage", "risk_at_max_coverage",
        ])
        writer.writeheader()
        writer.writerows(summary_rows)
    model_stats = read_csv(DATA / "model_statistics.csv")
    make_figure(curves, summary, model_stats)
    print({"status": "RISK_COVERAGE_COMPLETE",
           "summary": summary_rows})


if __name__ == "__main__":
    main()

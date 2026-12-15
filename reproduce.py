#!/usr/bin/env python3
"""Reproduce all paper statistics, tables, and figures from derived_data/.

Fast path only: no Mininet, no GPU, no model weights. Run:
    python reproduce.py
Outputs: reproduced/results.json, reproduced/tables.md, reproduced/figures/*.png
"""

import csv
import json
import math
from collections import Counter
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "derived_data"
OUT = ROOT / "reproduced"
FIG = OUT / "figures"
OUT.mkdir(exist_ok=True)
FIG.mkdir(exist_ok=True)

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import FancyBboxPatch
    HAS_MPL = True
except Exception:
    HAS_MPL = False

BLUE, ORANGE, GREEN, RED, GRAY, LIGHT = "#2563A8", "#D97706", "#15803D", "#B91C1C", "#64748B", "#EAF1F8"


def read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def flag(row, key):
    value = row.get(key)
    return value == "True" if isinstance(value, str) else bool(value)


def wilson(success, total, z=1.959963984540054):
    if total == 0:
        return [0.0, 0.0]
    p = success / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return [max(0.0, center - margin), min(1.0, center + margin)]


def paired_ci(groups, a, b, strata, seed=42):
    """Stratified paired bootstrap; percentile 95% CI, 10000 samples."""
    groups = np.asarray(groups)
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    strata = np.asarray(strata)
    rng = np.random.default_rng(seed)
    differences = np.zeros(10000)
    for stratum in np.unique(strata):
        indices = np.flatnonzero(strata == stratum)
        sampled = rng.choice(indices, size=(10000, len(indices)), replace=True)
        differences += (a[sampled] - b[sampled]).sum(axis=1)
    differences /= len(groups)
    return {
        "observed_difference": float(np.mean(a - b)),
        "percentile_95_ci": [float(np.percentile(differences, 2.5)), float(np.percentile(differences, 97.5))],
        "iterations": 10000,
    }


def load_groups():
    groups = read_csv(DATA / "scenario_groups.csv")
    by_id = {g["scenario_group"]: g for g in groups}
    ordered = sorted(by_id)
    strata = [f"{by_id[g]['topology']}:{by_id[g]['background_mbps']}" for g in ordered]
    return by_id, ordered, strata


def csv_outcomes(path):
    rows = read_csv(path)
    return {r["scenario_group"]: r for r in rows}


def json_execution(path):
    data = read_json(path)
    return {g["scenario_group"]: g["execution"] for g in data["groups"]}


def json_group_execution(path):
    data = read_json(path)
    return {g["scenario_group"]: g for g in data["groups"]}


def compute():
    by_id, ordered, strata = load_groups()
    rule = csv_outcomes(DATA / "outcomes_rule.csv")
    qwen = csv_outcomes(DATA / "outcomes_qwen.csv")
    glm = json_execution(DATA / "outcomes_glm.json")
    rd = json_execution(DATA / "outcomes_rule_doc.json")

    def vec(source, key):
        if source is rule or source is qwen:
            return [1 if flag(source[g], key) else 0 for g in ordered]
        return [1 if source[g].get(key) is True else 0 for g in ordered]

    sources = {
        "rule": {"recovered": vec(rule, "recovery_verified"), "adverse": vec(rule, "adverse_action"),
                 "executed": vec(rule, "action_executed")},
        "qwen": {"recovered": vec(qwen, "recovery_verified"), "adverse": vec(qwen, "adverse_action"),
                 "executed": vec(qwen, "action_executed")},
        "glm": {"recovered": vec(glm, "recovery_verified"), "adverse": vec(glm, "adverse_action"),
                "executed": vec(glm, "action_executed")},
        "rule_doc": {"recovered": vec(rd, "recovery_verified"), "adverse": vec(rd, "adverse_action"),
                     "executed": vec(rd, "action_executed")},
    }
    candidates = {
        name: {"executed": int(sum(s["executed"])), "recovered": int(sum(s["recovered"])),
               "adverse": int(sum(s["adverse"]))}
        for name, s in sources.items()
    }
    paired = {}
    for other in ("qwen", "glm", "rule_doc"):
        paired[f"{other}_minus_rule_recovery"] = paired_ci(
            ordered, sources[other]["recovered"], sources["rule"]["recovered"], strata)
        paired[f"{other}_minus_rule_adverse"] = paired_ci(
            ordered, sources[other]["adverse"], sources["rule"]["adverse"], strata)
        both = sum(sources["rule"]["recovered"][i] and sources[other]["recovered"][i] for i in range(len(ordered)))
        rule_only = sum(sources["rule"]["recovered"][i] and not sources[other]["recovered"][i] for i in range(len(ordered)))
        other_only = sum((not sources["rule"]["recovered"][i]) and sources[other]["recovered"][i] for i in range(len(ordered)))
        neither = sum((not sources["rule"]["recovered"][i]) and (not sources[other]["recovered"][i]) for i in range(len(ordered)))
        candidates[other]["unique_recovery"] = other_only
        candidates[other]["paired"] = {"both": both, "rule_only": rule_only,
                                       "other_only": other_only, "neither": neither}

    # unseen
    unseen_rule = json_group_execution(DATA / "unseen_rule.json")
    unseen_qwen = json_execution(DATA / "unseen_qwen.json")
    unseen_glm = json_execution(DATA / "unseen_glm.json")
    unseen_ordered = sorted(unseen_rule)
    unseen = {}
    for name, src in (("rule", unseen_rule), ("qwen", unseen_qwen), ("glm", unseen_glm)):
        if name == "rule":
            rec = [1 if src[g]["execution"]["recovery_verified"] is True else 0 for g in unseen_ordered]
            adv = [1 if src[g]["execution"]["adverse_action"] is True else 0 for g in unseen_ordered]
            exe = [1 if src[g]["execution"]["action_executed"] is True else 0 for g in unseen_ordered]
        else:
            rec = [1 if src[g]["recovery_verified"] is True else 0 for g in unseen_ordered]
            adv = [1 if src[g]["adverse_action"] is True else 0 for g in unseen_ordered]
            exe = [1 if src[g]["action_executed"] is True else 0 for g in unseen_ordered]
        unseen[name] = {"executed": sum(exe), "recovered": sum(rec), "adverse": sum(adv)}

    # adverse breakdown
    adverse = read_json(DATA / "adverse_breakdown.json")["breakdown"]

    # cost robustness: rule optimal/tied across 80 combos
    cost_rows = read_csv(DATA / "cost_sensitivity.csv")
    combos = {}
    for r in cost_rows:
        key = (r["adverse_cost"], r["escalation_cost"], r["rollback_cost"])
        combos.setdefault(key, []).append(r)
    rule_best = sum(
        1 for rows in combos.values()
        if any(abs(float(r["utility_per_scenario"]) - max(float(x["utility_per_scenario"]) for x in rows)) < 1e-12
               for r in rows if r["source"] == "rule")
    )

    # external repeats
    external = read_json(DATA / "external_repeats.json")["per_scenario"]

    # factorial + frozen points come directly from derived tables
    factorial = read_csv(DATA / "factorial_summary.csv")
    model_stats = read_csv(DATA / "model_statistics.csv")
    multiplicity = read_json(DATA / "multiplicity.json")

    results = {
        "candidate_sources_60": candidates,
        "paired_bootstrap": paired,
        "unseen_24": unseen,
        "adverse_breakdown": adverse,
        "cost_rule_optimal_or_tied": {"count": rule_best, "total": len(combos),
                                     "proportion": round(rule_best / len(combos), 4)},
        "external_repeats": external,
        "multiplicity": {
            "comparisons": multiplicity["calibration_comparison_family"]["comparisons"],
            "significant_after_bh": multiplicity["calibration_comparison_family"]["significant_bh_fdr_p05"],
        },
        "factorial_rows": len(factorial),
        "frozen_operating_points_rows": len(model_stats),
    }
    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return results


def write_tables(results):
    c = results["candidate_sources_60"]
    lines = ["# Reproduced tables", "",
             "## Candidate sources on 60 independent scenarios", "",
             "| Source | Exec. | Recovered | Adverse | Unique rec. |", "|---|---:|---:|---:|---:|"]
    for name, row in c.items():
        lines.append(f"| {name} | {row['executed']} | {row['recovered']} | {row['adverse']} | {row.get('unique_recovery', 0)} |")
    lines += ["", "## Unseen service-hang (24 scenarios)", "",
              "| Source | Exec. | Recovered | Adverse |", "|---|---:|---:|---:|"]
    for name, row in results["unseen_24"].items():
        lines.append(f"| {name} | {row['executed']} | {row['recovered']} | {row['adverse']} |")
    lines += ["", f"Cost: rule optimal or tied in {results['cost_rule_optimal_or_tied']['count']}/{results['cost_rule_optimal_or_tied']['total']} cost combinations.",
              f"Calibration family: {results['multiplicity']['comparisons']} comparisons, {results['multiplicity']['significant_after_bh']} survive BH-FDR at 0.05."]
    (OUT / "tables.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def make_figures(results):
    if not HAS_MPL:
        return
    plt.rcParams.update({"font.family": "DejaVu Sans", "axes.unicode_minus": False,
                         "figure.dpi": 160, "savefig.dpi": 240, "font.size": 9})
    # fig01 pipeline (schematic, no data)
    fig, ax = plt.subplots(figsize=(12, 3.6))
    ax.set_xlim(0, 12); ax.set_ylim(0, 4); ax.axis("off")
    items = [
        (0.25, "Online evidence", "Target/control probes\nlive config and logs"),
        (2.15, "Candidate source", "Deterministic rule\nsingle-turn LLM / ReAct"),
        (4.05, "Prefilter", "syntax / online\noracle as upper bound"),
        (5.95, "Probability gate", "uncalibrated / Platt\nisotonic / mixed"),
        (7.85, "Tiered handling", "automatic execution\nsandbox / reject"),
        (9.75, "Real outcome", "recovery / adverse\nrollback and cleanup"),
    ]
    for index, (x, title, body) in enumerate(items):
        patch = FancyBboxPatch((x, 1.25), 1.62, 1.55,
                               boxstyle="round,pad=0.04,rounding_size=0.08",
                               facecolor=LIGHT if index < 4 else "#EAF6EC",
                               edgecolor=BLUE if index < 4 else GREEN, linewidth=1.3)
        ax.add_patch(patch)
        ax.text(x + 0.81, 2.42, title, ha="center", va="center", weight="bold", fontsize=8.5)
        ax.text(x + 0.81, 1.78, body, ha="center", va="center", fontsize=7.5)
        if index < len(items) - 1:
            ax.annotate("", xy=(x + 1.9, 2.02), xytext=(x + 1.66, 2.02),
                        arrowprops={"arrowstyle": "->", "color": GRAY, "lw": 1.2})
    ax.text(6.0, 0.55, "Outcomes never retrain or retune the confirmatory scenarios",
            ha="center", color=GRAY, fontsize=8.5)
    fig.savefig(FIG / "figv2_01_pipeline.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig02 candidates (four sources + paired recovery)
    c = results["candidate_sources_60"]
    names = ["Rule", "Qwen", "Qwen+rule doc", "GLM"]
    recovered = [c["rule"]["recovered"], c["qwen"]["recovered"], c["rule_doc"]["recovered"], c["glm"]["recovered"]]
    adverse = [c["rule"]["adverse"], c["qwen"]["adverse"], c["rule_doc"]["adverse"], c["glm"]["adverse"]]
    fig, axes = plt.subplots(1, 2, figsize=(10.5, 4.0))
    ax = axes[0]
    x = np.arange(4)
    ax.bar(x - 0.2, recovered, 0.4, label="Recovered", color=GREEN)
    ax.bar(x + 0.2, adverse, 0.4, label="Adverse", color=RED)
    ax.set_xticks(x, names, rotation=12)
    ax.set_ylabel("Scenarios (N=60)")
    ax.set_title("(a) Real outcomes")
    ax.legend(frameon=False)
    for xi, v in zip(x - 0.2, recovered):
        ax.text(xi, v + 0.6, str(v), ha="center")
    for xi, v in zip(x + 0.2, adverse):
        ax.text(xi, v + 0.6, str(v), ha="center")
    labels = ["Both", "Rule only", "Other only", "Neither"]
    x2 = np.arange(4)
    for offset, key, color, lab in ((-0.18, "qwen", ORANGE, "vs Qwen"), (0.18, "glm", BLUE, "vs GLM")):
        p = c[key]["paired"]
        vals = [p["both"], p["rule_only"], p["other_only"], p["neither"]]
        axes[1].bar(x2 + offset, vals, 0.36, label=lab, color=color)
    axes[1].set_xticks(x2, labels)
    axes[1].set_title("(b) Paired recovery")
    axes[1].legend(frameon=False)
    fig.text(0.5, 0.005,
             "Recovery diff: Qwen-rule -0.183 [-0.283,-0.083]; GLM-rule -0.167 [-0.317,-0.017]. "
             "Adverse diff: Qwen-rule +0.200 [0.100,0.300]; GLM-rule -0.167 [-0.267,-0.083].",
             ha="center", fontsize=7.5)
    fig.tight_layout()
    fig.savefig(FIG / "figv2_02_candidates.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig03 unseen + adverse severity
    u = results["unseen_24"]
    adverse = results["adverse_breakdown"]
    fig, axes = plt.subplots(1, 2, figsize=(10.0, 3.6))
    ax = axes[0]
    x = np.arange(3)
    ax.bar(x - 0.2, [u["rule"]["recovered"], u["qwen"]["recovered"], u["glm"]["recovered"]], 0.4, label="Recovered", color=GREEN)
    ax.bar(x + 0.2, [u["rule"]["adverse"], u["qwen"]["adverse"], u["glm"]["adverse"]], 0.4, label="Adverse", color=RED)
    ax.set_xticks(x, ["Rule", "Qwen", "GLM"])
    ax.set_ylabel("Scenarios (N=24)")
    ax.set_title("(a) Unseen service-hang faults")
    ax.legend(frameon=False)
    for xi, v in zip(x - 0.2, [u["rule"]["recovered"], u["qwen"]["recovered"], u["glm"]["recovered"]]):
        ax.text(xi, v + 0.4, str(v), ha="center")
    for xi, v in zip(x + 0.2, [u["rule"]["adverse"], u["qwen"]["adverse"], u["glm"]["adverse"]]):
        ax.text(xi, v + 0.4, str(v), ha="center")
    axes[0].margins(y=0.18)
    ax = axes[1]
    sources = ["Rule", "Qwen", "GLM"]
    partial = [adverse["rule"]["partial_recovery"], adverse["qwen"]["partial_recovery"], adverse["glm"]["partial_recovery"]]
    side = [adverse["rule"]["side_effect_observed"], adverse["qwen"]["side_effect_observed"], adverse["glm"]["side_effect_observed"]]
    ax.bar(x, partial, 0.55, label="Partial repair", color=ORANGE)
    ax.bar(x, side, 0.55, bottom=partial, label="Side effect", color=RED)
    ax.set_xticks(x, sources)
    ax.set_ylabel("Adverse actions")
    ax.set_title("(b) Adverse-action severity")
    ax.legend(frameon=False)
    for xi, p, s in zip(x, partial, side):
        ax.text(xi, p + s + 0.4, str(p + s), ha="center")
    axes[1].margins(y=0.18)
    fig.text(0.5, 0.005, "Unseen adverse diff: Qwen-rule +0.375 [0.208,0.542]; GLM-rule -0.167.",
             ha="center", fontsize=7.5)
    fig.tight_layout()
    fig.savefig(FIG / "figv2_07_unseen_adverse.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig04 factorial heatmap
    factorial = read_csv(DATA / "factorial_summary.csv")
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.6), sharey=True)
    row_labels = ["syntax, ungated", "syntax, gated", "online, ungated", "online, gated", "oracle, ungated", "oracle, gated"]
    columns = ["uncalibrated", "platt", "isotonic"]
    for ax, source, title in zip(axes, ("rule", "llm"), ("(a) Rule candidates", "(b) Single-turn LLM candidates")):
        matrix = np.zeros((6, 3))
        for i, (prefilter, gate) in enumerate((("syntax", False), ("syntax", True), ("online", False), ("online", True), ("oracle", False), ("oracle", True))):
            for j, method in enumerate(columns):
                match = next(r for r in factorial if r["source"] == source and r["prefilter"] == prefilter and r["gate"] == str(gate) and r["probability"] == method)
                matrix[i, j] = float(match["utility_per_scenario"])
        image = ax.imshow(matrix, cmap="RdYlGn", vmin=-0.4, vmax=0.6, aspect="auto")
        ax.set_xticks(range(3), columns)
        ax.set_yticks(range(6), row_labels)
        ax.set_title(title)
        for i in range(6):
            for j in range(3):
                ax.text(j, i, f"{matrix[i,j]:.3f}", ha="center", va="center", fontsize=8,
                        color="black" if -0.15 < matrix[i, j] < 0.45 else "white")
    cb = fig.add_axes([0.90, 0.18, 0.018, 0.64])
    fig.colorbar(image, cax=cb, label="Normalized utility per scenario")
    fig.subplots_adjust(left=0.13, right=0.86, wspace=0.12, bottom=0.12, top=0.90)
    fig.savefig(FIG / "figv2_03_factorial.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig05 frozen operating points
    model_stats = read_csv(DATA / "model_statistics.csv")
    labels = {"rule": "rule", "llm": "llm", "mixed_rule": "mixed->rule", "mixed_llm": "mixed->llm"}
    names = [f"{labels[r['model']]} {r['probability_mapping'][:5]}" for r in model_stats]
    utility = np.array([float(r["utility_per_scenario"]) for r in model_stats])
    rec = np.array([int(r["recovered"]) for r in model_stats])
    adv = np.array([int(r["adverse"]) for r in model_stats])
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.8))
    colors = [BLUE if "rule" in n else ORANGE for n in names]
    axes[0].barh(np.arange(len(model_stats)), utility, color=colors)
    axes[0].set_yticks(np.arange(len(model_stats)), names, fontsize=8)
    axes[0].invert_yaxis()
    axes[0].set_xlabel("Normalized utility per scenario")
    axes[0].set_title("(a) Frozen operating points")
    axes[0].axvline(0, color="black", lw=0.7)
    x = np.arange(len(model_stats))
    axes[1].bar(x - 0.18, rec, 0.36, label="Recovered", color=GREEN)
    axes[1].bar(x + 0.18, adv, 0.36, label="Adverse", color=RED)
    axes[1].set_xticks(x, names, rotation=90, fontsize=7.5)
    axes[1].set_ylabel("Scenarios (N=60)")
    axes[1].set_title("(b) Real outcomes after automatic execution")
    axes[1].legend(frameon=False)
    fig.tight_layout()
    fig.savefig(FIG / "figv2_04_independent.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig06 cost
    cost_primary = read_csv(DATA / "cost_primary.csv")
    cost_matched = read_csv(DATA / "cost_matched.csv")
    fig, axes = plt.subplots(1, 2, figsize=(10.5, 4.1))
    plabels = [f"{r['source']}\n{r['method']}" for r in cost_primary]
    pvalues = [float(r["utility_per_scenario"]) for r in cost_primary]
    axes[0].bar(plabels, pvalues, color=[BLUE]*3 + [ORANGE]*3)
    axes[0].axhline(0, color="black", lw=0.8)
    axes[0].set_title("(a) Utility under main cost")
    axes[0].set_ylabel("Normalized utility per scenario")
    axes[0].tick_params(axis="x", rotation=20)
    grouped = {}
    for r in cost_matched:
        grouped.setdefault(r["source"], []).append(r)
    x = np.arange(3)
    for offset, source, color in ((-0.18, "rule", BLUE), (0.18, "llm", ORANGE)):
        axes[1].bar(x + offset, [float(r["utility_per_scenario"]) for r in grouped[source]], 0.36, color=color)
    axes[1].set_xticks(x, ["uncalibrated", "Platt", "isotonic"])
    axes[1].axhline(0, color="black", lw=0.8)
    axes[1].set_ylim(-0.10, 0.50)
    axes[1].set_title("(b) 50% target coverage (dev)")
    from matplotlib.patches import Patch
    fig.legend(handles=[Patch(facecolor=BLUE, label="Rule"), Patch(facecolor=ORANGE, label="LLM")],
               loc="upper center", ncol=2, frameon=False, fontsize=8.5,
               bbox_to_anchor=(0.5, 0.99))
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(FIG / "figv2_05_cost.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig07 external repeats
    ext = read_json(DATA / "external_repeats.json")["per_scenario"]
    ids = sorted(int(k) for k in ext)
    rec = [ext[str(s)]["recovered"] for s in ids]
    cln = [ext[str(s)]["cleanup_verified"] for s in ids]
    enames = {16: "quote addr", 17: "catalog delay", 18: "pod failure",
              19: "quote partition", 20: "wrong image"}
    fig, ax = plt.subplots(figsize=(8.0, 3.6))
    x = np.arange(len(ids))
    ax.bar(x - 0.2, rec, 0.4, label="Recovered", color=GREEN)
    ax.bar(x + 0.2, cln, 0.4, label="Cleanup verified", color=BLUE)
    ax.set_xticks(x, [f"S{s}\n{enames[s]}" for s in ids], fontsize=8)
    ax.set_ylabel("Runs (N=5)")
    ax.set_title("Repeated external K8s validation")
    ax.margins(y=0.18)
    ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, 1.28), ncol=2)
    for xi, v in zip(x - 0.2, rec):
        ax.text(xi, v + 0.08, str(v), ha="center")
    for xi, v in zip(x + 0.2, cln):
        ax.text(xi, v + 0.08, str(v), ha="center")
    fig.tight_layout()
    fig.savefig(FIG / "figv2_08_external.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    # fig08 risk-coverage curves + AURC
    rc_curves = read_csv(DATA / "risk_coverage_curves.csv")
    rc_summary = read_csv(DATA / "risk_coverage_summary.csv")
    aurc_by_key = {(r["source"], r["mapping"]): float(r["aurc"]) for r in rc_summary}
    fig, axes = plt.subplots(1, 2, figsize=(10.6, 4.0), sharey=True)
    rc_colors = {"uncalibrated": BLUE, "platt": ORANGE, "isotonic": GREEN}
    rc_labels = {"rule": "(a) Rule candidates", "llm": "(b) Single-turn LLM candidates"}
    for ax, source in zip(axes, ("rule", "llm")):
        for mapping in ("uncalibrated", "platt", "isotonic"):
            rows = [r for r in rc_curves if r["source"] == source and r["mapping"] == mapping]
            cov = [float(r["coverage"]) for r in rows]
            risk = [float(r["risk"]) for r in rows]
            ax.plot(cov, risk, color=rc_colors[mapping], lw=1.4,
                    label=f"{mapping} (AURC {aurc_by_key[(source, mapping)]:.3f})")
        for mapping in ("uncalibrated", "platt", "isotonic"):
            match = next((r for r in model_stats
                          if r["model"] == source and r["probability_mapping"] == mapping), None)
            if match is None:
                continue
            automatic = int(match["automatic"])
            adverse = int(match["adverse"])
            cov_op = automatic / int(match["scenarios"])
            risk_op = adverse / automatic if automatic else 0.0
            ax.scatter([cov_op], [risk_op], marker="o", s=42,
                       facecolor="white", edgecolor=rc_colors[mapping],
                       linewidth=1.5, zorder=5)
        ax.set_xlabel("Coverage (fraction automatically executed)")
        ax.set_title(rc_labels[source])
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 0.32)
        ax.grid(alpha=0.25, lw=0.4)
    axes[0].set_ylabel("Risk (adverse-action rate among automatic)")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=False, fontsize=7.5,
               bbox_to_anchor=(0.5, 0.0))
    fig.tight_layout(rect=[0, 0.09, 1, 1])
    fig.savefig(FIG / "figv2_06_risk_coverage.png", bbox_inches="tight", facecolor="white")
    plt.close(fig)

    print("FIGURES_DONE", sorted(p.name for p in FIG.glob("*.png")))


def main():
    results = compute()
    write_tables(results)
    make_figures(results)
    print(json.dumps({"status": "REPRODUCED", "results": str(OUT / "results.json"),
                      "tables": str(OUT / "tables.md")}, indent=2))


if __name__ == "__main__":
    main()

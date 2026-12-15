#!/usr/bin/env python3
"""T6：效用权重稳健性 + 校准比较族的多重比较校正（BH-FDR）。"""

import csv
import json
import sys
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
COST = {"adverse_cost": 2.0, "escalation_cost": 0.25, "rollback_cost": 0.25}


def read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def outcome_map(path):
    return {
        row["scenario_group"]: {
            "rollback": row["rollback_attempted"] == "True",
            "adverse": row["adverse_action"] == "True",
        }
        for row in read_csv(path)
    }


def stats(rows, probability, threshold, outcome_by_group):
    automatic = recovered = adverse = rollback = 0
    utilities = []
    auto_vector = []
    rec_vector = []
    adv_vector = []
    for index, row in enumerate(rows):
        auto = row["online_allowed"] == "True" and probability[index] >= threshold
        outcome = outcome_by_group[row["scenario_group"]]
        rec = auto and row["recovery_verified"] == "True"
        adv = auto and outcome["adverse"]
        rb = auto and outcome["rollback"]
        automatic += int(auto)
        recovered += int(rec)
        adverse += int(adv)
        rollback += int(rb)
        auto_vector.append(int(auto))
        rec_vector.append(int(rec))
        adv_vector.append(int(adv))
        utilities.append(
            float(rec)
            - COST["adverse_cost"] * float(adv)
            - COST["escalation_cost"] * float(not auto)
            - COST["rollback_cost"] * float(rb)
        )
    return {
        "automatic": automatic,
        "recovered": recovered,
        "adverse": adverse,
        "rollback": rollback,
        "utility_per_scenario": float(np.mean(utilities)),
        "auto_vector": auto_vector,
        "rec_vector": rec_vector,
        "adv_vector": adv_vector,
        "utility_vector": utilities,
    }


def paired_bootstrap_p(groups, a, b, seed=42):
    groups = np.asarray(groups)
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    unique, inverse = np.unique(groups, return_inverse=True)
    counts = np.bincount(inverse)
    sum_a = np.bincount(inverse, weights=a)
    sum_b = np.bincount(inverse, weights=b)
    rng = np.random.default_rng(seed)
    sampled = rng.integers(0, len(unique), size=(10000, len(unique)))
    diffs = (sum_a[sampled] - sum_b[sampled]).sum(axis=1) / counts[sampled].sum(axis=1)
    observed = float(np.mean(a - b))
    less = float(np.mean(diffs <= 0))
    greater = float(np.mean(diffs >= 0))
    p = min(1.0, 2 * min(less, greater))
    return {
        "observed_difference": observed,
        "percentile_95_ci": [float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5))],
        "bootstrap_p": p,
    }


def bh_fdr(p_values):
    order = np.argsort(p_values)
    n = len(p_values)
    adjusted = np.ones(n)
    previous = 1.0
    for rank in range(n, 0, -1):
        index = order[rank - 1]
        candidate = p_values[index] * n / rank
        previous = min(previous, candidate)
        adjusted[index] = min(1.0, previous)
    return adjusted


def main():
    if len(sys.argv) != 2:
        raise SystemExit("用法: analyze_multiplicity.py <输出目录>")
    output = Path(sys.argv[1])
    if output.exists():
        raise SystemExit(f"拒绝覆盖：{output}")
    output.mkdir(parents=True)

    # ---- Part A：效用权重稳健性 ----
    cost_rows = read_csv(ROOT / "online/results/cost-evaluation-v1/cost_sensitivity.csv")
    combos = {}
    for row in cost_rows:
        key = (row["adverse_cost"], row["escalation_cost"], row["rollback_cost"])
        combos.setdefault(key, []).append(row)
    if len(combos) != 80:
        raise SystemExit(f"期望80组成本组合，实际{len(combos)}")
    rule_wins = 0
    source_wins = {}
    for key, rows in combos.items():
        best = max(float(r["utility_per_scenario"]) for r in rows)
        best_rows = [r for r in rows if abs(float(r["utility_per_scenario"]) - best) < 1e-12]
        if any(r["source"] == "rule" for r in best_rows):
            rule_wins += 1
        for r in best_rows:
            source_wins[r["source"]] = source_wins.get(r["source"], 0) + 1
    rule_optimal_or_tied = rule_wins

    # ---- Part B：校准比较族多重比较 ----
    model_summary = read_csv(ROOT / "online/results/confirmatory-v2-analysis/model_summary.csv")
    thresholds = {
        (row["model"], row["probability_mapping"]): float(row["threshold"])
        for row in model_summary
    }
    source_data = {
        "rule": {
            "predictions": read_csv(ROOT / "online/results/rule-on-confirmatory-v2/predictions.csv"),
            "outcomes": outcome_map(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv"),
        },
        "llm": {
            "predictions": read_csv(ROOT / "online/results/llm-on-confirmatory-v2/predictions.csv"),
            "outcomes": outcome_map(ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv"),
        },
        "mixed_rule": {
            "predictions": read_csv(ROOT / "online/results/mixed-on-rule-confirmatory-v2/predictions.csv"),
            "outcomes": outcome_map(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv"),
        },
        "mixed_llm": {
            "predictions": read_csv(ROOT / "online/results/mixed-on-llm-confirmatory-v2/predictions.csv"),
            "outcomes": outcome_map(ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv"),
        },
    }
    vectors = {}
    for model, data in source_data.items():
        predictions = sorted(data["predictions"], key=lambda r: r["scenario_group"])
        groups = [r["scenario_group"] for r in predictions]
        for method in ("uncalibrated", "platt", "isotonic"):
            probability = np.array([float(r[method]) for r in predictions])
            threshold = thresholds[(model, method)]
            vectors[(model, method)] = {
                "groups": groups,
                **stats(predictions, probability, threshold, data["outcomes"]),
            }

    calibration_comparisons = []
    for model in source_data:
        base = vectors[(model, "uncalibrated")]
        for method in ("platt", "isotonic"):
            current = vectors[(model, method)]
            for endpoint in ("utility_vector", "rec_vector", "adv_vector", "auto_vector"):
                calibration_comparisons.append({
                    "comparison": f"{model}:{method}_minus_uncalibrated:{endpoint.replace('_vector','')}",
                    "model": model,
                    "method": method,
                    "endpoint": endpoint.replace("_vector", ""),
                    **paired_bootstrap_p(
                        base["groups"], current[endpoint], base[endpoint]
                    ),
                })

    p_values = np.array([c["bootstrap_p"] for c in calibration_comparisons])
    adjusted = bh_fdr(p_values)
    for index, comparison in enumerate(calibration_comparisons):
        comparison["bh_fdr_adjusted_p"] = float(adjusted[index])
        comparison["significant_after_bh"] = bool(adjusted[index] < 0.05)

    significant_before = sum(c["bootstrap_p"] < 0.05 for c in calibration_comparisons)
    significant_after = sum(c["significant_after_bh"] for c in calibration_comparisons)

    result = {
        "status": "MULTIPLICITY_AND_UTILITY_ROBUSTNESS_COMPLETE",
        "utility_weight_robustness": {
            "cost_combos": len(combos),
            "rule_optimal_or_tied": rule_optimal_or_tied,
            "rule_optimal_or_tied_proportion": rule_optimal_or_tied / len(combos),
            "source_best_counts": source_wins,
        },
        "calibration_comparison_family": {
            "comparisons": len(calibration_comparisons),
            "significant_nominal_p05": significant_before,
            "significant_bh_fdr_p05": significant_after,
            "method": "10000 paired bootstrap two-sided p, Benjamini-Hochberg FDR",
            "rows": calibration_comparisons,
        },
    }
    (output / "multiplicity.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    with (output / "calibration_comparisons.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["comparison", "model", "method", "endpoint", "observed_difference",
                        "percentile_95_ci", "bootstrap_p", "bh_fdr_adjusted_p", "significant_after_bh"],
        )
        writer.writeheader()
        for row in calibration_comparisons:
            writer.writerow({k: row.get(k) for k in writer.fieldnames})
    print(json.dumps({
        "rule_optimal_or_tied": f"{rule_optimal_or_tied}/80",
        "significant_nominal": significant_before,
        "significant_after_bh": significant_after,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

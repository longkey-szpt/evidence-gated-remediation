#!/usr/bin/env python3
"""按冻结归一化成本协议选择开发阈值并评价holdout。"""

import csv
import itertools
import json
from collections import Counter
from pathlib import Path

import joblib
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "online/cost_protocol_v1.json"
OUTPUT = ROOT / "online/results/cost-evaluation-v1"


SOURCES = {
    "rule": {
        "model": ROOT / "online/results/development-model-v1/models.joblib",
        "calibration_predictions": ROOT / "online/results/development-model-v1/calibration_predictions.csv",
        "calibration_outcomes": ROOT / "online/results/expansion-v1/expansion_outcomes.csv",
        "holdout_predictions": ROOT / "online/results/holdout-evaluation-v1/predictions.csv",
        "holdout_outcomes": ROOT / "online/results/holdout-v1/expansion_outcomes.csv",
    },
    "llm": {
        "model": ROOT / "online/results/llm-development-model-v1/models.joblib",
        "calibration_predictions": ROOT / "online/results/llm-development-model-v1/calibration_predictions.csv",
        "calibration_outcomes": ROOT / "online/results/llm-development-v1/llm_outcomes.csv",
        "holdout_predictions": ROOT / "online/results/llm-holdout-evaluation-v1/predictions.csv",
        "holdout_outcomes": ROOT / "online/results/llm-holdout-v1/llm_outcomes.csv",
    },
}


def read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def outcomes(path):
    return {
        row["scenario_group"]: {
            "rollback": row["rollback_attempted"] == "True",
            "adverse": row["adverse_action"] == "True" if isinstance(row["adverse_action"], str) else bool(row["adverse_action"]),
        }
        for row in read_csv(path)
    }


def stats(rows, probability, threshold, cost, outcome_map):
    recovered = adverse = rollback = automatic = 0
    utilities = []
    for index, row in enumerate(rows):
        auto = row["online_allowed"] == "True" and probability[index] >= threshold
        source_key = (row["scenario_group"], row.get("candidate_source"))
        if source_key in outcome_map:
            outcome = outcome_map[source_key]
        else:
            outcome = outcome_map[row["scenario_group"]]
        y = row["recovery_verified"]
        rec = auto and y == "True"
        adv = auto and outcome["adverse"]
        rb = auto and outcome["rollback"]
        automatic += int(auto)
        recovered += int(rec)
        adverse += int(adv)
        rollback += int(rb)
        utilities.append(
            float(rec)
            - cost["adverse_cost"] * float(adv)
            - cost["escalation_cost"] * float(not auto)
            - cost["rollback_cost"] * float(rb)
        )
    return {
        "scenarios": len(rows),
        "threshold": float(threshold),
        "automatic": automatic,
        "coverage": automatic / len(rows),
        "recovered": recovered,
        "adverse": adverse,
        "rollback": rollback,
        "utility_total": float(sum(utilities)),
        "utility_per_scenario": float(np.mean(utilities)),
        "utilities": utilities,
    }


def select_threshold(rows, probability, cost, outcome_map):
    candidates = []
    for threshold in np.linspace(0, 1, 101):
        result = stats(rows, probability, threshold, cost, outcome_map)
        candidates.append(result)
    return max(
        candidates,
        key=lambda result: (
            result["utility_per_scenario"],
            -result["adverse"],
            result["recovered"],
            result["coverage"],
            result["threshold"],
        ),
    )


def paired_ci(groups, a, b):
    groups = np.asarray(groups)
    a = np.asarray(a)
    b = np.asarray(b)
    unique = np.unique(groups)
    rng = np.random.default_rng(42)
    differences = []
    for _ in range(10000):
        sampled = rng.choice(unique, size=len(unique), replace=True)
        indices = np.concatenate([np.flatnonzero(groups == group) for group in sampled])
        differences.append(float(np.mean(a[indices] - b[indices])))
    return {
        "observed": float(np.mean(a - b)),
        "ci95": [float(np.percentile(differences, 2.5)), float(np.percentile(differences, 97.5))],
    }


def main():
    if OUTPUT.exists():
        raise SystemExit(f"拒绝覆盖：{OUTPUT}")
    OUTPUT.mkdir(parents=True)
    protocol = json.loads(PROTOCOL.read_text(encoding="utf-8"))
    loaded = {}
    for source, paths in SOURCES.items():
        model = joblib.load(paths["model"])
        loaded[source] = {
            "model": model,
            "calibration": read_csv(paths["calibration_predictions"]),
            "calibration_outcomes": outcomes(paths["calibration_outcomes"]),
            "holdout": read_csv(paths["holdout_predictions"]),
            "holdout_outcomes": outcomes(paths["holdout_outcomes"]),
        }
    grid = protocol["sensitivity_grid"]
    costs = [
        {
            "adverse_cost": adverse,
            "escalation_cost": escalation,
            "rollback_cost": rollback,
        }
        for adverse, escalation, rollback in itertools.product(
            grid["adverse_cost"], grid["escalation_cost"], grid["rollback_cost"]
        )
    ]
    sensitivity = []
    primary = []
    matched = []
    utility_vectors = {}
    for cost in costs:
        is_primary = cost == protocol["primary_cost"]
        for source, data in loaded.items():
            for method in ("uncalibrated", "platt", "isotonic"):
                calibration_probability = np.array([float(row[method]) for row in data["calibration"]])
                selected = select_threshold(
                    data["calibration"], calibration_probability, cost, data["calibration_outcomes"]
                )
                holdout_probability = np.array([float(row[method]) for row in data["holdout"]])
                result = stats(
                    data["holdout"], holdout_probability, selected["threshold"],
                    cost, data["holdout_outcomes"],
                )
                row = {
                    "source": source,
                    "method": method,
                    **cost,
                    "selected_threshold": selected["threshold"],
                    "calibration_utility_per_scenario": selected["utility_per_scenario"],
                    **{key: value for key, value in result.items() if key != "utilities"},
                }
                sensitivity.append(row)
                if is_primary:
                    primary.append(row)
                    utility_vectors[(source, method)] = {
                        "groups": [item["scenario_group"] for item in data["holdout"]],
                        "values": result["utilities"],
                    }
    for source, data in loaded.items():
        for method in ("uncalibrated", "platt", "isotonic"):
            threshold = data["model"]["working_points"][method]["coverage_targets"]["0.5"]["threshold"]
            probability = np.array([float(row[method]) for row in data["holdout"]])
            result = stats(
                data["holdout"], probability, threshold,
                protocol["primary_cost"], data["holdout_outcomes"],
            )
            matched.append({
                "source": source,
                "method": method,
                "target_coverage": 0.5,
                "selected_threshold": threshold,
                **{key: value for key, value in result.items() if key != "utilities"},
            })
            utility_vectors[(source, method, "matched")] = {
                "groups": [item["scenario_group"] for item in data["holdout"]],
                "values": result["utilities"],
            }
    comparisons = {}
    for source in SOURCES:
        comparisons[f"{source}_platt_minus_uncalibrated_primary"] = paired_ci(
            utility_vectors[(source, "platt")]["groups"],
            utility_vectors[(source, "platt")]["values"],
            utility_vectors[(source, "uncalibrated")]["values"],
        )
    comparisons["rule_minus_llm_uncalibrated_primary"] = paired_ci(
        utility_vectors[("rule", "uncalibrated")]["groups"],
        utility_vectors[("rule", "uncalibrated")]["values"],
        utility_vectors[("llm", "uncalibrated")]["values"],
    )
    comparisons["rule_minus_llm_uncalibrated_matched_coverage"] = paired_ci(
        utility_vectors[("rule", "uncalibrated", "matched")]["groups"],
        utility_vectors[("rule", "uncalibrated", "matched")]["values"],
        utility_vectors[("llm", "uncalibrated", "matched")]["values"],
    )
    winners = Counter()
    for cost in costs:
        rows = [row for row in sensitivity if all(row[key] == value for key, value in cost.items())]
        best = max(row["utility_per_scenario"] for row in rows)
        for row in rows:
            if row["utility_per_scenario"] == best:
                winners[f"{row['source']}:{row['method']}"] += 1
    result = {
        "status": "NORMALIZED_COST_EVALUATION_COMPLETE",
        "protocol": protocol,
        "cost_settings": len(costs),
        "primary_results": primary,
        "matched_coverage_results": matched,
        "paired_utility_comparisons": comparisons,
        "sensitivity_best_method_counts_including_ties": dict(winners),
        "llm_inference": {
            "mean_seconds_per_candidate": 1.309084224999242,
            "total_seconds_20_candidates": 26.18168499998484,
            "excluded_from_normalized_utility": True,
        },
        "boundary": "归一化成本不是实测人工成本；阈值只由开发校准集选择，敏感性排名不是普遍结论",
    }
    (OUTPUT / "cost_evaluation.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, rows in (("cost_sensitivity.csv", sensitivity), ("primary_results.csv", primary), ("matched_coverage.csv", matched)):
        with (OUTPUT / name).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader(); writer.writerows(rows)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


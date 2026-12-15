#!/usr/bin/env python3
"""一次性评价冻结开发模型；不在holdout上重新训练或选择阈值。"""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path

import joblib
import numpy as np

from train_development_model import frame, metrics, online_allowed, route_metrics


ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "online/results/development-model-v1"
DATA = ROOT / "online/results/holdout-v1/expansion_outcomes.csv"
OUTPUT = ROOT / "online/results/holdout-evaluation-v1"


def wilson(successes, total, z=1.959963984540054):
    if not total:
        return [None, None]
    p = successes / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return [float(center - margin), float(center + margin)]


def paired_bootstrap(groups, values_a, values_b, iterations=10000):
    groups = np.asarray(groups)
    values_a = np.asarray(values_a, dtype=float)
    values_b = np.asarray(values_b, dtype=float)
    unique = np.unique(groups)
    rng = np.random.default_rng(42)
    observed = float(np.mean(values_a - values_b))
    differences = []
    for _ in range(iterations):
        sampled = rng.choice(unique, size=len(unique), replace=True)
        indices = np.concatenate([np.flatnonzero(groups == group) for group in sampled])
        differences.append(float(np.mean(values_a[indices] - values_b[indices])))
    return {
        "comparison": "platt_minus_uncalibrated",
        "unit": "scenario_group",
        "groups": len(unique),
        "observed_difference": observed,
        "percentile_95_ci": [float(np.percentile(differences, 2.5)), float(np.percentile(differences, 97.5))],
        "iterations": iterations,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--expected", type=int, default=20)
    parser.add_argument("--data-role", default="prospective_holdout")
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit(f"拒绝覆盖：{args.output}")
    freeze = json.loads((args.model_dir / "FROZEN.json").read_text(encoding="utf-8"))
    model_hash = hashlib.sha256((args.model_dir / "models.joblib").read_bytes()).hexdigest()
    if model_hash != freeze["models_joblib_sha256"]:
        raise ValueError("模型哈希与冻结记录不一致")
    model = joblib.load(args.model_dir / "models.joblib")
    with args.data.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if len(rows) != args.expected or any(row["data_role"] != args.data_role for row in rows):
        raise ValueError("holdout数量或角色错误")
    labeled = [row for row in rows if row["action_executed"] == "True"]
    y_labeled = np.array([row["recovery_verified"] == "True" for row in labeled], dtype=int)
    include_source = model.get("include_source", False)
    scores = model["pipeline"].decision_function(frame(rows, include_source))
    probabilities = {
        "uncalibrated": 1 / (1 + np.exp(-scores)),
        "platt": model["platt"].predict_proba(scores.reshape(-1, 1))[:, 1],
        "isotonic": model["isotonic"].predict(scores),
    }
    labeled_scores = model["pipeline"].decision_function(frame(labeled, include_source))
    labeled_probabilities = {
        "uncalibrated": 1 / (1 + np.exp(-labeled_scores)),
        "platt": model["platt"].predict_proba(labeled_scores.reshape(-1, 1))[:, 1],
        "isotonic": model["isotonic"].predict(labeled_scores),
    }
    allowed = np.array([online_allowed(row) for row in rows])
    y_all = np.array([
        1 if row["recovery_verified"] == "True"
        else 0 if row["recovery_verified"] == "False"
        else -1
        for row in rows
    ])
    working = {}
    for name, probability in probabilities.items():
        points = {"online_no_probability_gate": {"threshold": 0.0}}
        points.update(model["working_points"][name]["coverage_targets"])
        points["risk_constraint"] = model["working_points"][name]["risk_constraint"]
        working[name] = {}
        for point_name, point in points.items():
            result = route_metrics(y_all, probability, allowed, point["threshold"])
            automatic = allowed & (probability >= point["threshold"])
            adverse = int(((y_all == 0) & automatic).sum())
            recovered = int(((y_all == 1) & automatic).sum())
            result.update({
                "selection_source": "development_calibration_frozen",
                "adverse_wilson_95_ci": wilson(adverse, int(automatic.sum())),
                "recovered_automatic_count": recovered,
                "automatic_adverse_per_all_scenarios": adverse / len(rows),
                "automatic_recovery_per_all_scenarios": recovered / len(rows),
            })
            working[name][point_name] = result
    comparisons = {}
    for point_name in ("risk_constraint", "0.25", "0.5", "0.75"):
        platt_threshold = model["working_points"]["platt"]["coverage_targets"][point_name]["threshold"] if point_name != "risk_constraint" else model["working_points"]["platt"]["risk_constraint"]["threshold"]
        raw_threshold = model["working_points"]["uncalibrated"]["coverage_targets"][point_name]["threshold"] if point_name != "risk_constraint" else model["working_points"]["uncalibrated"]["risk_constraint"]["threshold"]
        platt_auto = allowed & (probabilities["platt"] >= platt_threshold)
        raw_auto = allowed & (probabilities["uncalibrated"] >= raw_threshold)
        groups = [row["scenario_group"] for row in rows]
        comparisons[point_name] = {
            "adverse_automatic_per_all_scenarios": paired_bootstrap(
                groups, (y_all == 0) & platt_auto, (y_all == 0) & raw_auto
            ),
            "recovery_automatic_per_all_scenarios": paired_bootstrap(
                groups, (y_all == 1) & platt_auto, (y_all == 1) & raw_auto
            ),
        }
    sweep = []
    for name, probability in probabilities.items():
        for threshold in np.linspace(0, 1, 101):
            sweep.append({
                "method": name,
                **route_metrics(y_all, probability, allowed, threshold),
            })
    predictions = []
    for index, row in enumerate(rows):
        predictions.append({
            "scenario_group": row["scenario_group"],
            "fault_for_posthoc_evaluation": row["fault_for_posthoc_evaluation"],
            "recovery_verified": row["recovery_verified"],
            "online_allowed": bool(allowed[index]),
            **{name: float(probability[index]) for name, probability in probabilities.items()},
        })
    result = {
        "status": "PROSPECTIVE_HOLDOUT_EVALUATED_ONCE_SMALL_SAMPLE",
        "model_sha256": model_hash,
        "data_sha256": hashlib.sha256(args.data.read_bytes()).hexdigest(),
        "scenario_groups": len(rows),
        "executed_for_outcome_labels": len(labeled),
        "recovered_among_executed": int(y_labeled.sum()),
        "adverse_among_executed": int((1 - y_labeled).sum()),
        "probability_metrics_on_executed": {
            name: metrics(y_labeled, probability)
            for name, probability in labeled_probabilities.items()
        },
        "frozen_working_points": working,
        "paired_bootstrap_platt_minus_uncalibrated": comparisons,
        "interpretation_boundary": "20个独立场景组的小样本评价；区间和分子分母优先，不作生产环境或普遍优势结论",
    }
    args.output.mkdir(parents=True)
    (args.output / "metrics.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (args.output / "predictions.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(predictions[0]))
        writer.writeheader(); writer.writerows(predictions)
    with (args.output / "risk_coverage.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(sweep[0]))
        writer.writeheader(); writer.writerows(sweep)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


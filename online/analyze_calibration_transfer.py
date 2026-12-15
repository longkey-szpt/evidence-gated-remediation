#!/usr/bin/env python3

import csv
import json
from pathlib import Path

import numpy as np

from evaluate_cost import read_csv, select_threshold, stats


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "online/results/calibration-transfer-v2"
COST = {"adverse_cost": 2.0, "escalation_cost": 0.25, "rollback_cost": 0.25}


def outcome_map(path, source=None):
    result = {}
    for row in read_csv(path):
        key = row["scenario_group"] if source is None else (row["scenario_group"], source)
        result[key] = {
            "rollback": row["rollback_attempted"] == "True",
            "adverse": row["adverse_action"] == "True",
        }
    return result


def main():
    if OUTPUT.exists():
        raise SystemExit(f"拒绝覆盖：{OUTPUT}")
    OUTPUT.mkdir(parents=True)
    configurations = [
        ("rule_specific_on_rule", "development-model-v1", "holdout-evaluation-v1", "holdout-v1/expansion_outcomes.csv", "rule"),
        ("llm_specific_on_llm", "llm-development-model-v1", "llm-holdout-evaluation-v1", "llm-holdout-v1/llm_outcomes.csv", "llm"),
        ("rule_on_llm", "development-model-v1", "rule-on-llm-evaluation-v1", "llm-holdout-v1/llm_outcomes.csv", "llm"),
        ("llm_on_rule", "llm-development-model-v1", "llm-on-rule-evaluation-v1", "holdout-v1/expansion_outcomes.csv", "rule"),
        ("mixed_on_rule", "mixed-development-model-v1", "mixed-on-rule-evaluation-v1", "holdout-v1/expansion_outcomes.csv", "rule"),
        ("mixed_on_llm", "mixed-development-model-v1", "mixed-on-llm-evaluation-v1", "llm-holdout-v1/llm_outcomes.csv", "llm"),
    ]
    primary_thresholds = {
        (row["source"], row["method"]): float(row["selected_threshold"])
        for row in read_csv(ROOT / "online/results/cost-evaluation-v1/primary_results.csv")
    }
    rows = []
    for name, model_dir, evaluation_dir, outcome_path, source in configurations:
        metrics = json.loads((ROOT / f"online/results/{evaluation_dir}/metrics.json").read_text(encoding="utf-8"))
        predictions = read_csv(ROOT / f"online/results/{evaluation_dir}/predictions.csv")
        outcomes = outcome_map(ROOT / f"online/results/{outcome_path}")
        for method in ("uncalibrated", "platt", "isotonic"):
            if model_dir.startswith("mixed"):
                calibration = read_csv(ROOT / "online/results/mixed-development-model-v1/calibration_predictions.csv")
                raw_calibration = [
                    row for row in read_csv(ROOT / "online/results/mixed-development-v1/mixed_outcomes.csv")
                    if row["data_role"] == "development_calibration"
                ]
                if len(calibration) != len(raw_calibration):
                    raise ValueError("混合校准元数据长度不一致")
                for prediction, raw in zip(calibration, raw_calibration):
                    if prediction["scenario_group"] != raw["scenario_group"] or prediction["recovery_verified"] != raw["recovery_verified"]:
                        raise ValueError("混合校准元数据顺序不一致")
                    prediction["candidate_source"] = raw["candidate_source"]
                mixed_outcomes = {}
                for raw in raw_calibration:
                    mixed_outcomes[(raw["scenario_group"], raw["candidate_source"])] = {
                        "rollback": raw["rollback_attempted"] == "True",
                        "adverse": raw["adverse_action"] == "True",
                    }
                probabilities = np.array([float(row[method]) for row in calibration])
                threshold = select_threshold(
                    calibration, probabilities, COST, mixed_outcomes
                )["threshold"]
            else:
                threshold = primary_thresholds[(source, method)]
            result = stats(
                predictions, np.array([float(row[method]) for row in predictions]),
                threshold, COST, outcomes,
            )
            probability_metrics = metrics["probability_metrics_on_executed"][method]
            rows.append({
                "configuration": name,
                "candidate_source": source,
                "method": method,
                "selected_threshold": threshold,
                "brier": probability_metrics["brier"],
                "ece": probability_metrics["ece_5bin"],
                "log_loss": probability_metrics["log_loss"],
                "auc": probability_metrics["roc_auc"],
                "automatic": result["automatic"],
                "coverage": result["coverage"],
                "recovered": result["recovered"],
                "adverse": result["adverse"],
                "rollback": result["rollback"],
                "utility_per_scenario": result["utility_per_scenario"],
            })
    with (OUTPUT / "transfer_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader(); writer.writerows(rows)
    lookup = {(row["configuration"], row["method"]): row for row in rows}
    comparisons = []
    for method in ("uncalibrated", "platt", "isotonic"):
        comparisons.extend([
            {"method": method, "comparison": "mixed_on_rule_minus_rule_specific", "difference": lookup[("mixed_on_rule", method)]["utility_per_scenario"] - lookup[("rule_specific_on_rule", method)]["utility_per_scenario"]},
            {"method": method, "comparison": "mixed_on_llm_minus_llm_specific", "difference": lookup[("mixed_on_llm", method)]["utility_per_scenario"] - lookup[("llm_specific_on_llm", method)]["utility_per_scenario"]},
            {"method": method, "comparison": "rule_on_llm_minus_llm_specific", "difference": lookup[("rule_on_llm", method)]["utility_per_scenario"] - lookup[("llm_specific_on_llm", method)]["utility_per_scenario"]},
            {"method": method, "comparison": "llm_on_rule_minus_rule_specific", "difference": lookup[("llm_on_rule", method)]["utility_per_scenario"] - lookup[("rule_specific_on_rule", method)]["utility_per_scenario"]},
        ])
    (OUTPUT / "analysis.json").write_text(json.dumps({
        "status": "MIXED_AND_CROSS_SOURCE_CALIBRATION_EVALUATION_COMPLETE",
        "summary": rows,
        "utility_differences": comparisons,
        "boundary": "20组holdout的候选来源迁移评价；概率指标与真实处置效用分别报告，不作普遍迁移结论",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"rows": len(rows), "comparisons": comparisons}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


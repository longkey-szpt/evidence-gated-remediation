#!/usr/bin/env python3

import csv
import json
from collections import Counter
from pathlib import Path

import numpy as np

from evaluate_cost import stats


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "online/results/confirmatory-v2-analysis"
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


def main():
    if OUTPUT.exists():
        raise SystemExit(f"拒绝覆盖：{OUTPUT}")
    OUTPUT.mkdir(parents=True)
    groups = {}
    for manifest in sorted((ROOT / "online/results/confirmatory-v2").glob("*/expansion_manifest.json")):
        for group in json.loads(manifest.read_text(encoding="utf-8"))["groups"]:
            groups[group["scenario_group"]] = group
    source_data = {
        "rule": {
            "outcomes": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv")},
            "predictions": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/rule-on-confirmatory-v2/predictions.csv")},
            "evaluation": "rule-on-confirmatory-v2",
        },
        "llm": {
            "outcomes": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv")},
            "predictions": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/llm-on-confirmatory-v2/predictions.csv")},
            "evaluation": "llm-on-confirmatory-v2",
        },
        "mixed_rule": {
            "outcomes": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv")},
            "predictions": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/mixed-on-rule-confirmatory-v2/predictions.csv")},
            "evaluation": "mixed-on-rule-confirmatory-v2",
        },
        "mixed_llm": {
            "outcomes": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv")},
            "predictions": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/mixed-on-llm-confirmatory-v2/predictions.csv")},
            "evaluation": "mixed-on-llm-confirmatory-v2",
        },
    }
    primary_thresholds = {
        (row["configuration"], row["method"]): float(row["selected_threshold"])
        for row in read_csv(ROOT / "online/results/calibration-transfer-v2/transfer_summary.csv")
    }
    model_rows = []
    for name, data in source_data.items():
        evaluation = json.loads((ROOT / f"online/results/{data['evaluation']}/metrics.json").read_text(encoding="utf-8"))
        for method in ("uncalibrated", "platt", "isotonic"):
            probability_metrics = evaluation["probability_metrics_on_executed"][method]
            if name == "mixed_rule":
                threshold = primary_thresholds[("mixed_on_rule", method)]
            elif name == "mixed_llm":
                threshold = primary_thresholds[("mixed_on_llm", method)]
            elif name == "rule":
                threshold = primary_thresholds[("rule_specific_on_rule", method)]
            else:
                threshold = primary_thresholds[("llm_specific_on_llm", method)]
            predictions = list(data["predictions"].values())
            result = stats(
                predictions,
                np.array([float(row[method]) for row in predictions]),
                threshold, COST, outcome_map(
                    ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv"
                    if name in ("rule", "mixed_rule")
                    else ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv"
                ),
            )
            model_rows.append({
                "model": name,
                "probability_mapping": method,
                "threshold": threshold,
                "brier": probability_metrics["brier"],
                "ece": probability_metrics["ece_5bin"],
                "log_loss": probability_metrics["log_loss"],
                "auc": probability_metrics["roc_auc"],
                "automatic": result["automatic"],
                "coverage": result["coverage"],
                "recovered": result["recovered"],
                "adverse": result["adverse"],
                "utility_per_scenario": result["utility_per_scenario"],
            })
    group_rows = []
    for topology in ("tree", "asymmetric"):
        for background in (0, 25, 75):
            ids = [gid for gid, group in groups.items() if group["topology"] == topology and group["background_mbps"] == background]
            for source in ("rule", "llm"):
                outcomes = source_data[source]["outcomes"]
                rows = [outcomes[gid] for gid in ids]
                group_rows.append({
                    "topology": topology,
                    "background_mbps": background,
                    "source": source,
                    "scenarios": len(rows),
                    "executed": sum(row["action_executed"] == "True" for row in rows),
                    "recovered": sum(row["recovery_verified"] == "True" for row in rows),
                    "adverse": sum(row["adverse_action"] == "True" for row in rows),
                    "rollback_succeeded": sum(row["rollback_succeeded"] == "True" for row in rows),
                })
    with (OUTPUT / "model_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(model_rows[0]))
        writer.writeheader(); writer.writerows(model_rows)
    with (OUTPUT / "topology_load_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(group_rows[0]))
        writer.writeheader(); writer.writerows(group_rows)
    (OUTPUT / "analysis.json").write_text(json.dumps({
        "status": "CONFIRMATORY_V2_TOPOLOGY_LOAD_EVALUATION_COMPLETE",
        "scenario_groups": len(groups),
        "topology_load_cells": len(group_rows),
        "model_results": model_rows,
        "group_results": group_rows,
        "boundary": "new independent topology/load data; no model retraining or threshold retuning on this batch",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"model_rows": len(model_rows), "group_rows": len(group_rows)}, indent=2))


if __name__ == "__main__":
    main()


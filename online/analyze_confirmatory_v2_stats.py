#!/usr/bin/env python3
"""独立拓扑/负载批次的配对统计；不重训模型或重选阈值。"""

import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

import numpy as np

from evaluate_cost import stats
from evaluate_holdout import wilson


ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "online/results/confirmatory-v2-analysis"
OUTPUT = ROOT / "online/results/confirmatory-v2-statistics-stratified"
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


def comparison(label, groups, a, b, strata=None):
    groups = np.asarray(groups)
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    unique, inverse = np.unique(groups, return_inverse=True)
    counts = np.bincount(inverse)
    sum_a = np.bincount(inverse, weights=a)
    sum_b = np.bincount(inverse, weights=b)
    rng = np.random.default_rng(42)
    if strata is None:
        sampled = rng.integers(0, len(unique), size=(10000, len(unique)))
        differences = (
            (sum_a[sampled] - sum_b[sampled]).sum(axis=1)
            / counts[sampled].sum(axis=1)
        )
    else:
        strata = np.asarray(strata)
        if len(strata) != len(groups):
            raise ValueError("分层变量与场景组数量不一致")
        differences = np.zeros(10000)
        for stratum in np.unique(strata):
            indices = np.flatnonzero(strata == stratum)
            sampled = rng.choice(indices, size=(10000, len(indices)), replace=True)
            differences += (a[sampled] - b[sampled]).sum(axis=1)
        differences /= len(groups)
    return {
        "comparison": label,
        "unit": "scenario_group",
        "groups": len(unique),
        "observed_difference": float(np.mean(a - b)),
        "percentile_95_ci": [
            float(np.percentile(differences, 2.5)),
            float(np.percentile(differences, 97.5)),
        ],
        "iterations": 10000,
    }


def main():
    if OUTPUT.exists():
        raise SystemExit(f"拒绝覆盖：{OUTPUT}")
    groups = {}
    for manifest in sorted((ROOT / "online/results/confirmatory-v2").glob("*/expansion_manifest.json")):
        for group in json.loads(manifest.read_text(encoding="utf-8"))["groups"]:
            if group["scenario_group"] in groups:
                raise ValueError(f"重复场景：{group['scenario_group']}")
            groups[group["scenario_group"]] = group
    if len(groups) != 60:
        raise ValueError(f"独立场景数量不是60：{len(groups)}")

    rule_outcomes = read_csv(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv")
    llm_outcomes = read_csv(ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv")
    for source, rows in (("rule", rule_outcomes), ("llm", llm_outcomes)):
        if {row["scenario_group"] for row in rows} != set(groups):
            raise ValueError(f"{source}结局与冻结场景清单不一致")
        if any(row["data_role"] != "confirmatory_v2" for row in rows):
            raise ValueError(f"{source}含非confirmatory_v2记录")
        if any(row["cleanup_verified"] != "True" for row in rows):
            raise ValueError(f"{source}存在清理失败")

    all_seeds = [int(row["group_seed"]) for row in rule_outcomes]
    if len(set(all_seeds)) != 60:
        raise ValueError("独立批次seed不唯一")
    previous_outcomes = [
        ROOT / "online/results/expansion-v1/expansion_outcomes.csv",
        ROOT / "online/results/holdout-v1/expansion_outcomes.csv",
    ]
    previous_seeds = {
        int(row["group_seed"])
        for path in previous_outcomes
        for row in read_csv(path)
    }
    if previous_seeds.intersection(all_seeds):
        raise ValueError("独立批次与开发或holdout seed重合")

    source_data = {
        "rule": ("rule-on-confirmatory-v2", rule_outcomes),
        "llm": ("llm-on-confirmatory-v2", llm_outcomes),
        "mixed_rule": ("mixed-on-rule-confirmatory-v2", rule_outcomes),
        "mixed_llm": ("mixed-on-llm-confirmatory-v2", llm_outcomes),
    }
    analysis = json.loads((WORK / "analysis.json").read_text(encoding="utf-8"))
    thresholds = {
        (row["model"], row["probability_mapping"]): row["threshold"]
        for row in analysis["model_results"]
    }
    vectors = {}
    summaries = []
    for model, (evaluation, outcomes) in source_data.items():
        predictions = read_csv(ROOT / f"online/results/{evaluation}/predictions.csv")
        predictions.sort(key=lambda row: row["scenario_group"])
        outcome_rows = sorted(outcomes, key=lambda row: row["scenario_group"])
        outcome_by_group = {
            row["scenario_group"]: {
                "rollback": row["rollback_attempted"] == "True",
                "adverse": row["adverse_action"] == "True",
            }
            for row in outcome_rows
        }
        recovery_by_group = {
            row["scenario_group"]: row["recovery_verified"] == "True"
            for row in outcome_rows
        }
        scenario_groups = [row["scenario_group"] for row in predictions]
        for method in ("uncalibrated", "platt", "isotonic"):
            probability = np.array([float(row[method]) for row in predictions])
            threshold = thresholds[(model, method)]
            result = stats(predictions, probability, threshold, COST, outcome_by_group)
            automatic = np.array([
                row["online_allowed"] == "True" and float(row[method]) >= threshold
                for row in predictions
            ])
            recovered = np.array([
                bool(auto) and recovery_by_group[gid]
                for auto, gid in zip(automatic, scenario_groups)
            ])
            adverse = np.array([
                bool(auto) and outcome_by_group[gid]["adverse"]
                for auto, gid in zip(automatic, scenario_groups)
            ])
            key = (model, method)
            vectors[key] = {
                "groups": scenario_groups,
                "utility": np.array(result["utilities"]),
                "automatic": automatic,
                "recovered": recovered,
                "adverse": adverse,
            }
            summaries.append({
                "model": model,
                "probability_mapping": method,
                "threshold": threshold,
                "scenarios": len(predictions),
                "automatic": result["automatic"],
                "coverage": result["coverage"],
                "recovered": result["recovered"],
                "adverse": result["adverse"],
                "adverse_wilson_95_ci": wilson(result["adverse"], result["automatic"]),
                "utility_per_scenario": result["utility_per_scenario"],
            })

    comparisons = []
    for model in source_data:
        base = vectors[(model, "uncalibrated")]
        for method in ("platt", "isotonic"):
            current = vectors[(model, method)]
            if current["groups"] != base["groups"]:
                raise ValueError("配对场景顺序不一致")
            for endpoint in ("utility", "recovered", "adverse", "automatic"):
                comparisons.append(comparison(
                    f"{model}:{method}_minus_uncalibrated:{endpoint}",
                    base["groups"], current[endpoint], base[endpoint],
                    [f"{groups[gid]['topology']}:{groups[gid]['background_mbps']}" for gid in base["groups"]],
                ))
    for source in ("rule", "llm"):
        for method in ("uncalibrated", "platt", "isotonic"):
            specific = vectors[(source, method)]
            mixed = vectors[(f"mixed_{source}", method)]
            for endpoint in ("utility", "recovered", "adverse", "automatic"):
                comparisons.append(comparison(
                    f"{source}:mixed_minus_specific:{method}:{endpoint}",
                    specific["groups"], mixed[endpoint], specific[endpoint],
                    [f"{groups[gid]['topology']}:{groups[gid]['background_mbps']}" for gid in specific["groups"]],
                ))

    rule_by_group = {row["scenario_group"]: row for row in rule_outcomes}
    llm_by_group = {row["scenario_group"]: row for row in llm_outcomes}
    scenario_groups = sorted(groups)
    candidate_source_comparison = {
        "llm_minus_rule_recovery": comparison(
            "llm_minus_rule_recovery",
            scenario_groups,
            [llm_by_group[gid]["recovery_verified"] == "True" for gid in scenario_groups],
            [rule_by_group[gid]["recovery_verified"] == "True" for gid in scenario_groups],
            [f"{groups[gid]['topology']}:{groups[gid]['background_mbps']}" for gid in scenario_groups],
        ),
        "llm_minus_rule_adverse": comparison(
            "llm_minus_rule_adverse",
            scenario_groups,
            [llm_by_group[gid]["adverse_action"] == "True" for gid in scenario_groups],
            [rule_by_group[gid]["adverse_action"] == "True" for gid in scenario_groups],
            [f"{groups[gid]['topology']}:{groups[gid]['background_mbps']}" for gid in scenario_groups],
        ),
    }

    strata = []
    for topology in ("tree", "asymmetric"):
        for background in (0, 25, 75):
            ids = sorted(
                gid for gid, group in groups.items()
                if group["topology"] == topology and group["background_mbps"] == background
            )
            for model, method in (
                ("rule", "platt"), ("rule", "isotonic"),
                ("llm", "platt"), ("llm", "isotonic"),
                ("mixed_rule", "platt"), ("mixed_llm", "isotonic"),
            ):
                vector = vectors[(model, method)]
                indices = [vector["groups"].index(gid) for gid in ids]
                strata.append({
                    "topology": topology,
                    "background_mbps": background,
                    "model": model,
                    "probability_mapping": method,
                    "scenarios": len(ids),
                    "automatic": int(vector["automatic"][indices].sum()),
                    "recovered": int(vector["recovered"][indices].sum()),
                    "adverse": int(vector["adverse"][indices].sum()),
                    "utility_per_scenario": float(vector["utility"][indices].mean()),
                })

    OUTPUT.mkdir(parents=True)
    for name, rows in (
        ("model_statistics.csv", summaries),
        ("paired_comparisons.csv", comparisons),
        ("stratified_working_points.csv", strata),
    ):
        with (OUTPUT / name).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    input_files = [
        ROOT / "online/confirmatory_v2_protocol.json",
        ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv",
        ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv",
        WORK / "analysis.json",
    ]
    result = {
        "status": "CONFIRMATORY_V2_PAIRED_STATISTICS_COMPLETE",
        "independent_unit": "scenario_group",
        "scenario_groups": len(groups),
        "reference_episodes_excluded": 60,
        "unique_seeds": len(set(all_seeds)),
        "seed_overlap_with_development_or_holdout": 0,
        "topology_counts": Counter(group["topology"] for group in groups.values()),
        "background_counts": Counter(str(group["background_mbps"]) for group in groups.values()),
        "model_and_thresholds": "frozen before confirmatory_v2; no retraining or retuning",
        "interval_method": "10000 paired bootstrap samples stratified by six topology/load cells; each cell contains all ten fault templates; 95% percentile interval",
        "multiplicity": "all calibration comparisons are reported as a complete exploratory family; no selected p-value or winner-only claim",
        "probability_metric_scope": "executed candidates only; not immune to selection effects",
        "candidate_source_comparison": candidate_source_comparison,
        "model_results": summaries,
        "paired_comparisons": comparisons,
        "input_sha256": {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in input_files
        },
    }
    (OUTPUT / "statistics.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "status": result["status"],
        "scenario_groups": len(groups),
        "comparisons": len(comparisons),
        "output": str(OUTPUT),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""规则/LLM×预过滤×概率映射×门控的全因子映射与36个真实验证单元。"""

import csv
import itertools
import json
from pathlib import Path

import numpy as np

from llm_candidate_adapter import COMPONENT_BY_CASE
from online_policy import link_for_host, online_prefilter, oracle_prefilter, syntax_prefilter


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "online/results/full-factorial-v2"
COST = {"adverse_cost": 2.0, "escalation_cost": 0.25, "rollback_cost": 0.25}


def read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def groups():
    result = []
    for manifest in sorted((ROOT / "online/results/holdout-v1").glob("*/expansion_manifest.json")):
        result.extend(json.loads(manifest.read_text(encoding="utf-8"))["groups"])
    result.sort(key=lambda group: group["scenario_group"])
    return result


def truth(group, candidate):
    case = group.get("composite_case") or group["fault"]
    components = COMPONENT_BY_CASE[case]
    if len(components) > 1:
        action = "composite_atomic_repair"
    else:
        action = {
            "link_down": "link_up", "service_crash": "restart_http",
            "link_packet_loss": "clear_netem", "link_excessive_delay": "clear_netem",
            "bandwidth_congestion": "stop_congestion", "route_misconfiguration": "delete_bad_route",
        }[components[0]]
    return {
        "expected_action": action,
        "expected_target": "srv1:80" if action == "restart_http" else link_for_host(group["target_host"]),
        "expected_components": components,
    }


def bootstrap(groups, values):
    groups = np.asarray(groups)
    values = np.asarray(values, dtype=float)
    unique = np.unique(groups)
    rng = np.random.default_rng(42)
    samples = []
    for _ in range(10000):
        selected = rng.choice(unique, size=len(unique), replace=True)
        indices = np.concatenate([np.flatnonzero(groups == group) for group in selected])
        samples.append(float(values[indices].mean()))
    return {
        "observed": float(values.mean()),
        "ci95": [float(np.percentile(samples, 2.5)), float(np.percentile(samples, 97.5))],
    }


def main():
    if OUTPUT.exists():
        raise SystemExit(f"拒绝覆盖：{OUTPUT}")
    plans = OUTPUT / "validation_plans"
    plans.mkdir(parents=True)
    group_list = groups()
    group_by_id = {group["scenario_group"]: group for group in group_list}
    source_data = {
        "rule": {
            "outcomes": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/holdout-v1/expansion_outcomes.csv")},
            "predictions": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/holdout-evaluation-v1/predictions.csv")},
        },
        "llm": {
            "outcomes": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/llm-holdout-v1/llm_outcomes.csv")},
            "predictions": {row["scenario_group"]: row for row in read_csv(ROOT / "online/results/llm-holdout-evaluation-v1/predictions.csv")},
        },
    }
    primary_thresholds = {
        (row["source"], row["method"]): float(row["selected_threshold"])
        for row in read_csv(ROOT / "online/results/cost-evaluation-v1/primary_results.csv")
    }
    records = []
    cells = []
    for source, prefilter, probability, gate in itertools.product(
        ("rule", "llm"), ("syntax", "online", "oracle"),
        ("uncalibrated", "platt", "isotonic"), (False, True),
    ):
        combo_index = len(cells)
        group = group_list[(combo_index * 7) % len(group_list)]
        cells.append({
            "cell_id": f"cell-{combo_index:02d}-{source}-{prefilter}-{probability}-gate{int(gate)}",
            "scenario_group": group["scenario_group"],
            "source": source,
            "prefilter": prefilter,
            "probability": probability,
            "gate": gate,
        })
    cell_by_key = {
        (cell["source"], cell["prefilter"], cell["probability"], cell["gate"]): cell
        for cell in cells
    }
    for source, data in source_data.items():
        source_plan_dir = plans / source
        source_plan_dir.mkdir()
        for group in group_list:
            gid = group["scenario_group"]
            outcome = data["outcomes"][gid]
            directory = Path(outcome["source_directory"])
            evidence = json.loads((directory / "online_evidence.json").read_text(encoding="utf-8"))
            candidate = json.loads((directory / "candidate_action.json").read_text(encoding="utf-8"))
            (source_plan_dir / f"{gid}.json").write_text(json.dumps(candidate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            expected_truth = truth(group, candidate)
            for prefilter, probability, gate in itertools.product(
                ("syntax", "online", "oracle"),
                ("uncalibrated", "platt", "isotonic"), (False, True),
            ):
                if prefilter == "syntax":
                    allowed = syntax_prefilter(candidate)["allowed"]
                elif prefilter == "online":
                    allowed = online_prefilter(candidate, evidence)["allowed"]
                else:
                    allowed = oracle_prefilter(candidate, expected_truth)["allowed"]
                score = float(data["predictions"][gid][probability])
                threshold = primary_thresholds[(source, probability)]
                automatic = allowed and (not gate or score >= threshold)
                recovered = automatic and outcome["recovery_verified"] == "True"
                adverse = automatic and outcome["adverse_action"] == "True"
                rollback = automatic and outcome["rollback_attempted"] == "True"
                utility = (
                    float(recovered)
                    - COST["adverse_cost"] * float(adverse)
                    - COST["escalation_cost"] * float(not automatic)
                    - COST["rollback_cost"] * float(rollback)
                )
                cell = cell_by_key[(source, prefilter, probability, gate)]
                records.append({
                    "scenario_group": gid,
                    "fault": group["fault"],
                    "composite_case": group.get("composite_case"),
                    "source": source,
                    "prefilter": prefilter,
                    "probability": probability,
                    "gate": gate,
                    "score": score,
                    "threshold": threshold,
                    "prefilter_allowed": allowed,
                    "automatic": automatic,
                    "recovered": recovered,
                    "adverse": adverse,
                    "rollback": rollback,
                    "utility": utility,
                    "outcome_origin": "real_syntax_execution_mapped_once",
                    "validation_cell_id": cell["cell_id"] if gid == cell["scenario_group"] else None,
                })
    summary = []
    for key in itertools.product(
        ("rule", "llm"), ("syntax", "online", "oracle"),
        ("uncalibrated", "platt", "isotonic"), (False, True),
    ):
        source, prefilter, probability, gate = key
        rows = [
            row for row in records
            if (row["source"], row["prefilter"], row["probability"], row["gate"]) == key
        ]
        summary.append({
            "source": source, "prefilter": prefilter,
            "probability": probability, "gate": gate,
            "scenarios": len(rows),
            "automatic": sum(row["automatic"] for row in rows),
            "coverage": sum(row["automatic"] for row in rows) / len(rows),
            "recovered": sum(row["recovered"] for row in rows),
            "adverse": sum(row["adverse"] for row in rows),
            "rollback": sum(row["rollback"] for row in rows),
            "utility_total": sum(row["utility"] for row in rows),
            "utility_per_scenario": sum(row["utility"] for row in rows) / len(rows),
        })
    comparisons = []
    for source, prefilter, probability in itertools.product(
        ("rule", "llm"), ("syntax", "online", "oracle"),
        ("uncalibrated", "platt", "isotonic"),
    ):
        no_gate = [row for row in records if row["source"] == source and row["prefilter"] == prefilter and row["probability"] == probability and not row["gate"]]
        gated = [row for row in records if row["source"] == source and row["prefilter"] == prefilter and row["probability"] == probability and row["gate"]]
        no_gate.sort(key=lambda row: row["scenario_group"])
        gated.sort(key=lambda row: row["scenario_group"])
        groups_array = [row["scenario_group"] for row in no_gate]
        for metric in ("recovered", "adverse", "utility"):
            differences = np.array([row[metric] for row in gated], dtype=float) - np.array([row[metric] for row in no_gate], dtype=float)
            comparisons.append({
                "source": source, "prefilter": prefilter, "probability": probability,
                "metric": f"gated_minus_no_gate_{metric}",
                **bootstrap(groups_array, differences),
            })
    with (OUTPUT / "factorial_records.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(records[0]))
        writer.writeheader(); writer.writerows(records)
    with (OUTPUT / "factorial_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(summary[0]))
        writer.writeheader(); writer.writerows(summary)
    with (OUTPUT / "paired_comparisons.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(comparisons[0]))
        writer.writeheader(); writer.writerows(comparisons)
    validation = []
    for cell in cells:
        group = group_by_id[cell["scenario_group"]]
        source = cell["source"]
        validation.append({
            **cell,
            "fault": group["fault"],
            "composite_case": group.get("composite_case"),
            "target_host": group["target_host"],
            "control_host": group["control_host"],
            "background_mbps": group["background_mbps"],
            "seed": group["seed"],
            "candidate_plan": f"validation_plans/{source}/{group['scenario_group']}.json",
            "route_override": "automatic" if next(
                row["automatic"] for row in records
                if row["scenario_group"] == group["scenario_group"]
                and row["source"] == source
                and row["prefilter"] == cell["prefilter"]
                and row["probability"] == cell["probability"]
                and row["gate"] == cell["gate"]
            ) else "reject_escalate",
        })
    (OUTPUT / "validation_cells.json").write_text(json.dumps({
        "usage": "36_frozen_route_real_execution_cells",
        "cells": validation,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (OUTPUT / "analysis.json").write_text(json.dumps({
        "status": "FULL_FACTORIAL_MAPPING_COMPLETE_REAL_VALIDATION_PENDING",
        "factors": {
            "candidate_source": ["rule", "llm"],
            "prefilter": ["syntax", "online", "oracle"],
            "probability": ["uncalibrated", "platt", "isotonic"],
            "gate": [False, True],
        },
        "combinations": len(summary),
        "scenario_method_records": len(records),
        "real_validation_cells": len(validation),
        "outcome_semantics": "same frozen candidate and real syntax outcome mapped once per scenario; not 720 new executions",
        "summary": summary,
        "paired_comparisons": comparisons,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "records": len(records), "combinations": len(summary),
        "validation_cells": len(validation),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


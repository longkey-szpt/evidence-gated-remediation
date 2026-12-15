#!/usr/bin/env python3
"""T4：把不良动作拆成部分修复/新副作用/回滚失败，并做主分析敏感性。"""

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


def paired_bootstrap_p(groups, a, b, seed=42):
    groups = np.asarray(groups)
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    strata = None
    rng = np.random.default_rng(seed)
    unique, inverse = np.unique(groups, return_inverse=True)
    counts = np.bincount(inverse)
    sum_a = np.bincount(inverse, weights=a)
    sum_b = np.bincount(inverse, weights=b)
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


def breakdown(rows):
    """rows: list of dicts with string 'True'/'False' flags."""
    def flag(row, key):
        value = row.get(key)
        return value == "True" if isinstance(value, str) else bool(value)

    executed = sum(flag(r, "action_executed") for r in rows)
    recovered = sum(flag(r, "recovery_verified") for r in rows)
    adverse = sum(flag(r, "adverse_action") for r in rows)
    partial = sum(flag(r, "partial_recovery") for r in rows)
    side_effect = sum(flag(r, "side_effect_observed") for r in rows)
    rollback_attempted = sum(flag(r, "rollback_attempted") for r in rows)
    rollback_succeeded = sum(
        flag(r, "rollback_attempted") and flag(r, "rollback_succeeded") for r in rows
    )
    rollback_failed = rollback_attempted - rollback_succeeded
    severe = sum(
        flag(r, "action_executed")
        and (flag(r, "side_effect_observed") or (flag(r, "rollback_attempted") and not flag(r, "rollback_succeeded")))
        for r in rows
    )
    benign_partial = sum(
        flag(r, "action_executed")
        and flag(r, "partial_recovery")
        and not flag(r, "side_effect_observed")
        and (not flag(r, "rollback_attempted") or flag(r, "rollback_succeeded"))
        for r in rows
    )
    return {
        "executed": executed,
        "recovered": recovered,
        "adverse_combined": adverse,
        "partial_recovery": partial,
        "side_effect_observed": side_effect,
        "rollback_attempted": rollback_attempted,
        "rollback_succeeded": rollback_succeeded,
        "rollback_failed": rollback_failed,
        "severe_adverse": severe,
        "benign_partial": benign_partial,
        "severe_adverse_rate": severe / executed if executed else None,
    }


def normalize(rows):
    """把字符串 'True'/'False' 统一为 bool，避免 CSV 字符串真值陷阱。"""
    normalized = []
    for row in rows:
        item = dict(row)
        for key in (
            "action_executed",
            "recovery_verified",
            "adverse_action",
            "partial_recovery",
            "side_effect_observed",
            "rollback_attempted",
            "rollback_succeeded",
        ):
            value = item.get(key)
            if isinstance(value, str):
                item[key] = value == "True"
            elif value is None:
                item[key] = False
            else:
                item[key] = bool(value)
        normalized.append(item)
    return normalized


def main():
    if len(sys.argv) != 2:
        raise SystemExit("用法: analyze_adverse_breakdown.py <输出目录>")
    output = Path(sys.argv[1])
    if output.exists():
        raise SystemExit(f"拒绝覆盖：{output}")
    output.mkdir(parents=True)

    rule_rows = normalize(read_csv(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv"))
    qwen_rows = normalize(read_csv(ROOT / "online/results/llm-confirmatory-v2/llm_outcomes.csv"))
    glm_manifest = json.loads(
        (ROOT / "online/results/glm4_execution_manifest.json").read_text(encoding="utf-8")
    )
    glm_rows = []
    for group in glm_manifest["groups"]:
        execution = group["execution"]
        glm_rows.append({
            "scenario_group": group["scenario_group"],
            "action_executed": execution.get("action_executed") is True,
            "recovery_verified": execution.get("recovery_verified") is True,
            "adverse_action": execution.get("adverse_action") is True,
            "partial_recovery": execution.get("partial_recovery") is True,
            "side_effect_observed": execution.get("side_effect_observed") is True,
            "rollback_attempted": execution.get("rollback_attempted") is True,
            "rollback_succeeded": execution.get("rollback_succeeded") is True,
        })

    sources = {"rule": rule_rows, "qwen": qwen_rows, "glm": normalize(glm_rows)}
    stats = {name: breakdown(rows) for name, rows in sources.items()}

    groups = [row["scenario_group"] for row in rule_rows]
    comparisons = {}
    for other in ("qwen", "glm"):
        a_severe = [1 if r["action_executed"] and (r["side_effect_observed"] or (r["rollback_attempted"] and not r["rollback_succeeded"])) else 0 for r in sources[other]]
        rule_severe = [1 if r["action_executed"] and (r["side_effect_observed"] or (r["rollback_attempted"] and not r["rollback_succeeded"])) else 0 for r in rule_rows]
        comparisons[f"{other}_minus_rule_severe_adverse"] = paired_bootstrap_p(groups, a_severe, rule_severe)
        comparisons[f"{other}_minus_rule_recovery"] = paired_bootstrap_p(
            groups,
            [1 if r["recovery_verified"] else 0 for r in sources[other]],
            [1 if r["recovery_verified"] else 0 for r in rule_rows],
        )

    result = {
        "status": "ADVERSE_BREAKDOWN_COMPLETE",
        "cost_protocol": COST,
        "breakdown": stats,
        "note": "severe_adverse = executed AND (side_effect OR rollback_failed); benign_partial excludes side effect and rollback failure",
        "paired": comparisons,
    }
    (output / "adverse_breakdown.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    with (output / "adverse_breakdown.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["source"] + list(stats["rule"]))
        writer.writeheader()
        for name, row in stats.items():
            writer.writerow({"source": name, **row})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

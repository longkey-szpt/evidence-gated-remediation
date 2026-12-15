#!/usr/bin/env python3
"""未见故障上规则候选 vs LLM候选的配对对比；不重训、不重选阈值。"""

import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np


def paired_ci(groups, a, b, strata, seed=42):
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
        "percentile_95_ci": [
            float(np.percentile(differences, 2.5)),
            float(np.percentile(differences, 97.5)),
        ],
        "iterations": 10000,
        "unit": "scenario_group",
    }


def main():
    if len(sys.argv) < 4:
        raise SystemExit(
            "用法: analyze_unseen_rule_vs_llm.py <rule_manifest.json> <llm_manifest.json> <输出目录>"
        )
    rule_manifest_path = Path(sys.argv[1])
    llm_manifest_path = Path(sys.argv[2])
    output = Path(sys.argv[3])
    if output.exists():
        raise SystemExit(f"拒绝覆盖：{output}")
    output.mkdir(parents=True)

    rule_manifest = json.loads(rule_manifest_path.read_text(encoding="utf-8"))
    llm_manifest = json.loads(llm_manifest_path.read_text(encoding="utf-8"))
    rule_groups = {g["scenario_group"]: g for g in rule_manifest["groups"]}
    llm_groups = {g["scenario_group"]: g for g in llm_manifest["groups"]}
    scenario_groups = sorted(rule_groups)
    if set(scenario_groups) != set(llm_groups):
        raise SystemExit("规则与LLM场景清单不一致")

    def outcome(groups, key):
        return {
            gid: groups[gid]["execution"].get(key) is True
            for gid in scenario_groups
        }

    rule_recovered = outcome(rule_groups, "recovery_verified")
    llm_recovered = outcome(llm_groups, "recovery_verified")
    rule_adverse = outcome(rule_groups, "adverse_action")
    llm_adverse = outcome(llm_groups, "adverse_action")
    rule_executed = outcome(rule_groups, "action_executed")
    llm_executed = outcome(llm_groups, "action_executed")
    strata = [
        f"{rule_groups[gid]['topology']}:{rule_groups[gid]['background_mbps']}"
        for gid in scenario_groups
    ]

    both = sum(llm_recovered[g] and rule_recovered[g] for g in scenario_groups)
    rule_only = sum(rule_recovered[g] and not llm_recovered[g] for g in scenario_groups)
    llm_only = sum(llm_recovered[g] and not rule_recovered[g] for g in scenario_groups)
    neither = sum(not llm_recovered[g] and not rule_recovered[g] for g in scenario_groups)

    result = {
        "status": "UNSEEN_RULE_VS_LLM_COMPARISON_COMPLETE",
        "scenario_groups": len(scenario_groups),
        "rule": {
            "executed": sum(rule_executed.values()),
            "recovered": sum(rule_recovered.values()),
            "adverse": sum(rule_adverse.values()),
            "status_counts": dict(Counter(rule_groups[g]["execution"]["status"] for g in scenario_groups)),
        },
        "llm": {
            "executed": sum(llm_executed.values()),
            "recovered": sum(llm_recovered.values()),
            "adverse": sum(llm_adverse.values()),
            "status_counts": dict(Counter(llm_groups[g]["execution"]["status"] for g in scenario_groups)),
        },
        "paired": {
            "both_recovered": both,
            "rule_only_recovered": rule_only,
            "llm_only_recovered": llm_only,
            "neither_recovered": neither,
            "llm_only_scenarios": [
                g for g in scenario_groups
                if llm_recovered[g] and not rule_recovered[g]
            ],
            "rule_only_scenarios": [
                g for g in scenario_groups
                if rule_recovered[g] and not llm_recovered[g]
            ],
            "recovery_difference_bootstrap": paired_ci(
                scenario_groups,
                [llm_recovered[g] for g in scenario_groups],
                [rule_recovered[g] for g in scenario_groups],
                strata,
            ),
            "adverse_difference_bootstrap": paired_ci(
                scenario_groups,
                [llm_adverse[g] for g in scenario_groups],
                [rule_adverse[g] for g in scenario_groups],
                strata,
            ),
        },
        "boundary": "unseen service-hang fault family; rules lack hang detection; same closed action library for both sources",
    }
    (output / "unseen_rule_vs_llm.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

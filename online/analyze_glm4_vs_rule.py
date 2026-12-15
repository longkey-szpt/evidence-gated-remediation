#!/usr/bin/env python3
"""第二模型(GLM-4-9B)候选 vs 规则候选的60组配对对比；不重训、不重选阈值。"""

import csv
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]


def read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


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
    if len(sys.argv) < 3:
        raise SystemExit(
            "用法: analyze_glm4_vs_rule.py <glm4_execution_manifest.json> <输出目录>"
        )
    manifest_path = Path(sys.argv[1])
    output = Path(sys.argv[2])
    if output.exists():
        raise SystemExit(f"拒绝覆盖：{output}")
    output.mkdir(parents=True)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    glm_groups = {g["scenario_group"]: g for g in manifest["groups"]}
    rule_outcomes = {
        row["scenario_group"]: row
        for row in read_csv(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv")
    }
    scenario_groups = sorted(glm_groups)
    if set(scenario_groups) != set(rule_outcomes):
        raise SystemExit("GLM场景清单与规则结局不一致")
    if len(scenario_groups) != 60:
        raise SystemExit(f"期望60组，实际{len(scenario_groups)}")

    generation = json.loads(
        (ROOT / "online/results/llm-confirmatory-v2-glm4-v2/generation_summary.json").read_text(
            encoding="utf-8"
        )
    )

    def flag(execution, key):
        return execution.get(key) is True

    glm_recovered = {
        gid: flag(glm_groups[gid]["execution"], "recovery_verified")
        for gid in scenario_groups
    }
    glm_adverse = {
        gid: flag(glm_groups[gid]["execution"], "adverse_action")
        for gid in scenario_groups
    }
    glm_executed = {
        gid: flag(glm_groups[gid]["execution"], "action_executed")
        for gid in scenario_groups
    }
    rule_recovered = {
        gid: rule_outcomes[gid]["recovery_verified"] == "True"
        for gid in scenario_groups
    }
    rule_adverse = {
        gid: rule_outcomes[gid]["adverse_action"] == "True"
        for gid in scenario_groups
    }
    strata = [
        f"{glm_groups[gid]['topology']}:{glm_groups[gid]['background_mbps']}"
        for gid in scenario_groups
    ]

    both = sum(glm_recovered[g] and rule_recovered[g] for g in scenario_groups)
    rule_only = sum(rule_recovered[g] and not glm_recovered[g] for g in scenario_groups)
    glm_only = sum(glm_recovered[g] and not rule_recovered[g] for g in scenario_groups)
    neither = sum(not glm_recovered[g] and not rule_recovered[g] for g in scenario_groups)

    glm_executed_count = sum(glm_executed.values())
    glm_recovered_count = sum(glm_recovered.values())
    glm_adverse_count = sum(glm_adverse.values())
    rule_recovered_count = sum(rule_recovered.values())
    rule_adverse_count = sum(rule_adverse.values())

    status_counts_glm = Counter(
        glm_groups[g]["execution"]["status"] for g in scenario_groups
    )
    partial_glm = sum(
        flag(glm_groups[g]["execution"], "partial_recovery") for g in scenario_groups
    )
    side_effect_glm = sum(
        flag(glm_groups[g]["execution"], "side_effect_observed") for g in scenario_groups
    )

    result = {
        "status": "GLM4_VS_RULE_PAIRED_COMPARISON_COMPLETE",
        "model": "GLM-4-9B-Chat Q4_K_M",
        "candidate_source": "glm4_9b_chat_rag_online_v1",
        "scenario_groups": len(scenario_groups),
        "schema_compliance": {
            "parseable": generation["parseable"],
            "syntax_allowed": generation["syntax_allowed"],
            "online_allowed": generation["online_allowed"],
            "actions": generation["actions"],
        },
        "glm_execution": {
            "executed": glm_executed_count,
            "recovered": glm_recovered_count,
            "adverse": glm_adverse_count,
            "partial_recovery": partial_glm,
            "side_effect_observed": side_effect_glm,
            "status_counts": dict(status_counts_glm),
        },
        "rule_execution": {
            "recovered": rule_recovered_count,
            "adverse": rule_adverse_count,
        },
        "paired": {
            "both_recovered": both,
            "rule_only_recovered": rule_only,
            "glm_only_recovered": glm_only,
            "neither_recovered": neither,
            "rule_only_scenarios": [
                g for g in scenario_groups
                if rule_recovered[g] and not glm_recovered[g]
            ],
            "glm_only_scenarios": [
                g for g in scenario_groups
                if glm_recovered[g] and not rule_recovered[g]
            ],
            "recovery_difference_bootstrap": paired_ci(
                scenario_groups,
                [glm_recovered[g] for g in scenario_groups],
                [rule_recovered[g] for g in scenario_groups],
                strata,
            ),
            "adverse_difference_bootstrap": paired_ci(
                scenario_groups,
                [glm_adverse[g] for g in scenario_groups],
                [rule_adverse[g] for g in scenario_groups],
                strata,
            ),
        },
        "boundary": "same frozen prompt, evidence, thresholds and executor as Qwen2.5-7B run; only the local model differs",
    }
    (output / "glm4_vs_rule.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

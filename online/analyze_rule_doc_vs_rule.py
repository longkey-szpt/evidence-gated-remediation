#!/usr/bin/env python3
"""规则库增强LLM候选 vs 规则候选的60组配对对比。"""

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
    if len(sys.argv) != 3:
        raise SystemExit("用法: analyze_rule_doc_vs_rule.py <rule_doc_manifest.json> <输出目录>")
    manifest_path = Path(sys.argv[1])
    output = Path(sys.argv[2])
    if output.exists():
        raise SystemExit(f"拒绝覆盖：{output}")
    output.mkdir(parents=True)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rule_doc = {g["scenario_group"]: g for g in manifest["groups"]}
    rule = {
        row["scenario_group"]: row
        for row in read_csv(ROOT / "online/results/confirmatory-v2/expansion_outcomes.csv")
    }
    scenario_groups = sorted(rule_doc)
    if set(scenario_groups) != set(rule):
        raise SystemExit("rule-doc场景清单与规则结局不一致")

    generation = json.loads(
        (ROOT / "online/results/llm-confirmatory-v2-rule-doc/generation_summary.json").read_text(
            encoding="utf-8"
        )
    )

    def flag(group, key):
        return group["execution"].get(key) is True

    rule_doc_rec = {g: flag(rule_doc[g], "recovery_verified") for g in scenario_groups}
    rule_doc_adv = {g: flag(rule_doc[g], "adverse_action") for g in scenario_groups}
    rule_doc_exec = {g: flag(rule_doc[g], "action_executed") for g in scenario_groups}
    rule_rec = {g: rule[g]["recovery_verified"] == "True" for g in scenario_groups}
    rule_adv = {g: rule[g]["adverse_action"] == "True" for g in scenario_groups}
    strata = [
        f"{rule_doc[g]['topology']}:{rule_doc[g]['background_mbps']}"
        for g in scenario_groups
    ]

    both = sum(rule_doc_rec[g] and rule_rec[g] for g in scenario_groups)
    rule_only = sum(rule_rec[g] and not rule_doc_rec[g] for g in scenario_groups)
    rule_doc_only = sum(rule_doc_rec[g] and not rule_rec[g] for g in scenario_groups)
    neither = sum(not rule_doc_rec[g] and not rule_rec[g] for g in scenario_groups)

    result = {
        "status": "RULE_DOC_VS_RULE_COMPARISON_COMPLETE",
        "model": "Qwen2.5-7B-Instruct Q4_K_M + rule library documentation",
        "candidate_source": "qwen25_7b_rule_doc_online_v1",
        "scenario_groups": len(scenario_groups),
        "schema_compliance": {
            "parseable": generation["parseable"],
            "syntax_allowed": generation["syntax_allowed"],
            "online_allowed": generation["online_allowed"],
            "actions": generation["actions"],
        },
        "rule_doc_execution": {
            "executed": sum(rule_doc_exec.values()),
            "recovered": sum(rule_doc_rec.values()),
            "adverse": sum(rule_doc_adv.values()),
            "status_counts": dict(Counter(rule_doc[g]["execution"]["status"] for g in scenario_groups)),
        },
        "rule_execution": {
            "recovered": sum(rule_rec.values()),
            "adverse": sum(rule_adv.values()),
        },
        "paired": {
            "both_recovered": both,
            "rule_only_recovered": rule_only,
            "rule_doc_only_recovered": rule_doc_only,
            "neither_recovered": neither,
            "rule_doc_only_scenarios": [
                g for g in scenario_groups
                if rule_doc_rec[g] and not rule_rec[g]
            ],
            "rule_only_scenarios": [
                g for g in scenario_groups
                if rule_rec[g] and not rule_doc_rec[g]
            ],
            "recovery_difference_bootstrap": paired_ci(
                scenario_groups,
                [rule_doc_rec[g] for g in scenario_groups],
                [rule_rec[g] for g in scenario_groups],
                strata,
            ),
            "adverse_difference_bootstrap": paired_ci(
                scenario_groups,
                [rule_doc_adv[g] for g in scenario_groups],
                [rule_adv[g] for g in scenario_groups],
                strata,
            ),
        },
        "boundary": "rule-doc baseline injects the deterministic evidence-to-component rules into the same frozen prompt; execution and thresholds unchanged",
    }
    (output / "rule_doc_vs_rule.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

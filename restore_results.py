#!/usr/bin/env python3
"""Restore derived_data/ into online/results/ so analysis scripts can run.

This is a verification helper: it lays the delivered derived data back into the
directory layout the analysis scripts expect, then you can rerun the
analyze_*.py chain to confirm it reproduces the paper numbers.
"""

import csv
import json
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "derived_data"
RESULTS = ROOT / "online/results"


def copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return str(dst.relative_to(ROOT))


def main():
    if RESULTS.exists():
        shutil.rmtree(RESULTS)
    RESULTS.mkdir(parents=True)

    # flat CSV/JSON -> their analysis-script paths
    pairs = {
        "outcomes_rule.csv": "confirmatory-v2/expansion_outcomes.csv",
        "outcomes_qwen.csv": "llm-confirmatory-v2/llm_outcomes.csv",
        "qwen_analysis.json": "llm-confirmatory-v2/analysis.json",
        "outcomes_glm.json": "glm4_execution_manifest.json",
        "outcomes_rule_doc.json": "rule_doc_execution_manifest.json",
        "factorial_summary.csv": "full-factorial-v2/factorial_summary.csv",
        "model_summary.csv": "confirmatory-v2-analysis/model_summary.csv",
        "topology_load_summary.csv": "confirmatory-v2-analysis/topology_load_summary.csv",
        "model_statistics.csv": "confirmatory-v2-statistics-stratified/model_statistics.csv",
        "paired_comparisons.csv": "confirmatory-v2-statistics-stratified/paired_comparisons.csv",
        "stratified_working_points.csv": "confirmatory-v2-statistics-stratified/stratified_working_points.csv",
        "statistics.json": "confirmatory-v2-statistics-stratified/statistics.json",
        "cost_sensitivity.csv": "cost-evaluation-v1/cost_sensitivity.csv",
        "cost_primary.csv": "cost-evaluation-v1/primary_results.csv",
        "cost_matched.csv": "cost-evaluation-v1/matched_coverage.csv",
        "transfer_summary.csv": "calibration-transfer-v2/transfer_summary.csv",
        "react_analysis.json": "react-holdout-v1/analysis.json",
        "react_outcomes.csv": "react-holdout-v1/llm_outcomes.csv",
        "external_repeats.json": "external-repeats-v2/repeats_aggregate.json",
        "external_runs.json": "external-repeats-v2/repeats_manifest.json",
        "adverse_breakdown.json": "adverse-breakdown-v2/adverse_breakdown.json",
        "multiplicity.json": "multiplicity-v1/multiplicity.json",
        "calibration_comparisons.csv": "multiplicity-v1/calibration_comparisons.csv",
        "glm4_vs_rule.json": "glm4-analysis/glm4_vs_rule.json",
        "rule_doc_vs_rule.json": "rule-doc-analysis/rule_doc_vs_rule.json",
        "unseen_qwen_vs_rule.json": "unseen-analysis-qwen/unseen_rule_vs_llm.json",
        "unseen_glm_vs_rule.json": "unseen-analysis-glm4/unseen_rule_vs_llm.json",
        "glm_generation_summary.json": "llm-confirmatory-v2-glm4-v2/generation_summary.json",
        "rule_doc_generation_summary.json": "llm-confirmatory-v2-rule-doc/generation_summary.json",
        "dev_expansion_outcomes.csv": "expansion-v1/expansion_outcomes.csv",
        "holdout_expansion_outcomes.csv": "holdout-v1/expansion_outcomes.csv",
        "dev_llm_outcomes.csv": "llm-development-v1/llm_outcomes.csv",
        "holdout_llm_outcomes.csv": "llm-holdout-v1/llm_outcomes.csv",
    }
    for src_name, dst_rel in pairs.items():
        src = DATA / src_name
        if src.exists():
            print("OK   ", copy(src, RESULTS / dst_rel))

    # evaluation dirs: predictions + metrics + risk_coverage
    eval_map = {
        "rule": "rule-on-confirmatory-v2",
        "llm": "llm-on-confirmatory-v2",
        "mixed_rule": "mixed-on-rule-confirmatory-v2",
        "mixed_llm": "mixed-on-llm-confirmatory-v2",
    }
    pred_map = {
        "rule": "predictions_rule.csv",
        "llm": "predictions_llm.csv",
        "mixed_rule": "predictions_mixed_rule.csv",
        "mixed_llm": "predictions_mixed_llm.csv",
    }
    for key, target_dir in eval_map.items():
        copy(DATA / pred_map[key], RESULTS / target_dir / "predictions.csv")
        copy(DATA / "evaluations" / key / "metrics.json", RESULTS / target_dir / "metrics.json")
        risk = DATA / "evaluations" / key / "risk_coverage.csv"
        if risk.exists():
            copy(risk, RESULTS / target_dir / "risk_coverage.csv")

    # unseen manifests
    copy(DATA / "unseen_rule.json",
         RESULTS / "unseen-v1/20261211T084003Z_online_expansion/expansion_manifest.json")
    copy(DATA / "unseen_qwen.json", RESULTS / "unseen-v1/qwen_execution_manifest.json")
    copy(DATA / "unseen_glm.json", RESULTS / "unseen-v1/glm4_execution_manifest.json")

    # rebuild a minimal 60-group expansion_manifest from scenario_groups.csv
    groups = []
    with (DATA / "scenario_groups.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            groups.append({
                "scenario_group": row["scenario_group"],
                "topology": row["topology"],
                "background_mbps": float(row["background_mbps"]),
                "fault": row["fault"],
                "composite_case": row["composite_case"] or None,
            })
    manifest = {
        "usage": "new_independent_confirmatory_not_for_training",
        "groups": groups,
        "restored_from": "derived_data/scenario_groups.csv",
    }
    target = RESULTS / "confirmatory-v2/20261210T090706Z_online_expansion/expansion_manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("OK   ", target.relative_to(ROOT))
    print("RESTORE_DONE")


if __name__ == "__main__":
    main()

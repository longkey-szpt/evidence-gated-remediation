#!/usr/bin/env python3
"""Refresh derived_data/ from a fresh online/results/ after a full rerun.

This is an assistant for Stage 7 of RUNBOOK.md. It scans the produced
online/results/ tree, copies the files referenced by the paper into
derived_data/, and reports any file it cannot locate so you can copy it by hand
using docs/DATA_PROVENANCE.json.
"""

import csv
import json
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "online/results"
DATA = ROOT / "derived_data"


def copy(src, dst):
    if not Path(src).exists():
        print(f"MISSING {src}")
        return False
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    print(f"OK      {src} -> {dst}")
    return True


def first_glob(pattern):
    matches = sorted(RESULTS.glob(pattern))
    return matches[0] if matches else None


def main():
    pairs = [
        ("confirmatory-v2/expansion_outcomes.csv", "outcomes_rule.csv"),
        ("llm-confirmatory-v2/llm_outcomes.csv", "outcomes_qwen.csv"),
        ("llm-confirmatory-v2/analysis.json", "qwen_analysis.json"),
        ("full-factorial-v2/factorial_summary.csv", "factorial_summary.csv"),
        ("confirmatory-v2-analysis/model_summary.csv", "model_summary.csv"),
        ("confirmatory-v2-analysis/topology_load_summary.csv", "topology_load_summary.csv"),
        ("confirmatory-v2-statistics-stratified/model_statistics.csv", "model_statistics.csv"),
        ("confirmatory-v2-statistics-stratified/paired_comparisons.csv", "paired_comparisons.csv"),
        ("confirmatory-v2-statistics-stratified/stratified_working_points.csv", "stratified_working_points.csv"),
        ("confirmatory-v2-statistics-stratified/statistics.json", "statistics.json"),
        ("cost-evaluation-v1/cost_sensitivity.csv", "cost_sensitivity.csv"),
        ("cost-evaluation-v1/primary_results.csv", "cost_primary.csv"),
        ("cost-evaluation-v1/matched_coverage.csv", "cost_matched.csv"),
        ("calibration-transfer-v2/transfer_summary.csv", "transfer_summary.csv"),
        ("react-holdout-v1/analysis.json", "react_analysis.json"),
        ("react-holdout-v1/llm_outcomes.csv", "react_outcomes.csv"),
        ("external-repeats-v2/repeats_aggregate.json", "external_repeats.json"),
        ("external-repeats-v2/repeats_manifest.json", "external_runs.json"),
        ("adverse-breakdown-v2/adverse_breakdown.json", "adverse_breakdown.json"),
        ("multiplicity-v1/multiplicity.json", "multiplicity.json"),
        ("multiplicity-v1/calibration_comparisons.csv", "calibration_comparisons.csv"),
        ("glm4-analysis/glm4_vs_rule.json", "glm4_vs_rule.json"),
        ("rule-doc-analysis/rule_doc_vs_rule.json", "rule_doc_vs_rule.json"),
        ("unseen-analysis-qwen/unseen_rule_vs_llm.json", "unseen_qwen_vs_rule.json"),
        ("unseen-analysis-glm4/unseen_rule_vs_llm.json", "unseen_glm_vs_rule.json"),
        ("rule-on-confirmatory-v2/predictions.csv", "predictions_rule.csv"),
        ("llm-on-confirmatory-v2/predictions.csv", "predictions_llm.csv"),
        ("mixed-on-rule-confirmatory-v2/predictions.csv", "predictions_mixed_rule.csv"),
        ("mixed-on-llm-confirmatory-v2/predictions.csv", "predictions_mixed_llm.csv"),
        ("expansion-v1/expansion_outcomes.csv", "dev_expansion_outcomes.csv"),
        ("holdout-v1/expansion_outcomes.csv", "holdout_expansion_outcomes.csv"),
        ("llm-development-v1/llm_outcomes.csv", "dev_llm_outcomes.csv"),
        ("llm-holdout-v1/llm_outcomes.csv", "holdout_llm_outcomes.csv"),
    ]
    for src, dst in pairs:
        copy(RESULTS / src, DATA / dst)

    # execution manifests are timestamped; locate by glob
    manifest_map = [
        ("llm-confirmatory-v2-glm4*/*/llm_execution_manifest.json", "outcomes_glm.json"),
        ("llm-confirmatory-v2-rule-doc*/*/llm_execution_manifest.json", "outcomes_rule_doc.json"),
    ]
    for pattern, dst in manifest_map:
        src = first_glob(pattern)
        if src:
            copy(src, DATA / dst)
        else:
            print(f"MISSING {pattern}")

    factorial_validation = first_glob("factorial-validation/*/validation_manifest.json")
    if factorial_validation:
        copy(factorial_validation, DATA / "factorial_validation.json")
    else:
        print("MISSING factorial-validation/*/validation_manifest.json")

    # unseen manifests
    unseen_rule = first_glob("unseen-v1/*/expansion_manifest.json")
    if unseen_rule:
        copy(unseen_rule, DATA / "unseen_rule.json")
    for pattern, dst in [
        ("llm-unseen-qwen*/*/llm_execution_manifest.json", "unseen_qwen.json"),
        ("llm-unseen-glm4*/*/llm_execution_manifest.json", "unseen_glm.json"),
    ]:
        src = first_glob(pattern)
        if src:
            copy(src, DATA / dst)
        else:
            print(f"MISSING {pattern}")

    print("EXPORT_DONE. Run 'python reproduce.py' to regenerate statistics and figures.")


if __name__ == "__main__":
    main()

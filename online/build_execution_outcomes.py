#!/usr/bin/env python3
"""Convert LLM external-candidate execution manifests into flat outcome CSVs.

This glue reproduces the rich llm_outcomes.csv schema the training and analysis
scripts expect: features and the candidate are re-read from each per-episode
execution directory (online_evidence.json, candidate_action.json), so the LLM
probability model trains on the same feature columns as the rule model.
"""

import argparse
import csv
import json
from pathlib import Path


FIELDS = [
    "scenario_group", "data_role", "candidate_source", "candidate_origin",
    "feature_scope", "feature_affected_host", "feature_target_packet_loss_percent",
    "feature_target_avg_rtt_ms", "feature_control_packet_loss_percent",
    "feature_control_avg_rtt_ms", "feature_service_process_running",
    "feature_traffic_process_running", "feature_bad_route_present",
    "feature_supported_components", "fault_for_posthoc_evaluation",
    "candidate_action", "candidate_target", "candidate_components",
    "parseable", "online_allowed_at_generation", "online_allowed_at_execution",
    "diagnosis_correct", "action_executed", "action_succeeded", "state_changed",
    "no_op", "recovery_verified", "side_effect_observed", "partial_recovery",
    "rollback_attempted", "rollback_succeeded", "adverse_action",
    "cleanup_verified", "status", "episode_id", "source_directory",
    "group_seed", "replicate",
]


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_row(group, execution, episode_dir, candidate_source, role):
    evidence = read_json(episode_dir / "online_evidence.json")
    candidate = read_json(episode_dir / "candidate_action.json")
    affected = evidence.get("affected_host")
    control = next((name for name in evidence.get("hosts", {}) if name != affected), None)
    target = evidence.get("hosts", {}).get(affected or "", {})
    control_host = evidence.get("hosts", {}).get(control or "", {})
    target_ping = target.get("ping", {})
    control_ping = control_host.get("ping", {})
    return {
        "scenario_group": group["scenario_group"],
        "data_role": role,
        "candidate_source": candidate_source,
        "candidate_origin": "natural",
        "feature_scope": evidence.get("scope", ""),
        "feature_affected_host": affected or "",
        "feature_target_packet_loss_percent": target_ping.get("packet_loss_percent", ""),
        "feature_target_avg_rtt_ms": target_ping.get("avg_rtt_ms", ""),
        "feature_control_packet_loss_percent": control_ping.get("packet_loss_percent", ""),
        "feature_control_avg_rtt_ms": control_ping.get("avg_rtt_ms", ""),
        "feature_service_process_running": evidence.get("service", {}).get("process_running", ""),
        "feature_traffic_process_running": evidence.get("traffic", {}).get("process_running", ""),
        "feature_bad_route_present": evidence.get("route", {}).get("bad_gateway_present", ""),
        "feature_supported_components": json.dumps(evidence.get("supported_components", [])),
        "fault_for_posthoc_evaluation": group.get("fault", ""),
        "candidate_action": candidate.get("action", ""),
        "candidate_target": candidate.get("target", ""),
        "candidate_components": json.dumps(candidate.get("components") or []),
        "parseable": "",
        "online_allowed_at_generation": "",
        "online_allowed_at_execution": "",
        "diagnosis_correct": execution.get("diagnosis_correct"),
        "action_executed": execution.get("action_executed"),
        "action_succeeded": execution.get("action_succeeded"),
        "state_changed": execution.get("state_changed"),
        "no_op": execution.get("no_op"),
        "recovery_verified": execution.get("recovery_verified"),
        "side_effect_observed": execution.get("side_effect_observed"),
        "partial_recovery": execution.get("partial_recovery"),
        "rollback_attempted": execution.get("rollback_attempted"),
        "rollback_succeeded": execution.get("rollback_succeeded"),
        "adverse_action": execution.get("adverse_action"),
        "cleanup_verified": execution.get("cleanup_verified"),
        "status": execution.get("status", ""),
        "episode_id": execution.get("episode_id", ""),
        "source_directory": str(episode_dir),
        "group_seed": group.get("seed", ""),
        "replicate": group.get("replicate", ""),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--exec-output", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--candidate-source", type=str, required=True)
    parser.add_argument("--data-role", type=str, default="confirmatory_v2")
    parser.add_argument("--role-map", type=Path, default=None,
                        help="reference CSV whose data_role is copied by scenario_group")
    args = parser.parse_args()
    if args.out.exists():
        raise SystemExit(f"拒绝覆盖：{args.out}")
    role_map = {}
    if args.role_map:
        for row in csv.DictReader(args.role_map.open(encoding="utf-8", newline="")):
            role_map[row["scenario_group"]] = row["data_role"]
    manifests = sorted(args.exec_output.glob("*/llm_execution_manifest.json"))
    if not manifests:
        raise SystemExit(f"未找到执行manifest：{args.exec_output}")
    rows = []
    for manifest in manifests:
        payload = read_json(manifest)
        for group in payload["groups"]:
            execution = group["execution"]
            episode_id = execution.get("episode_id", "")
            episode_dir = manifest.parent / "executions" / episode_id
            role = role_map.get(group["scenario_group"], group.get("data_role", args.data_role))
            rows.append(build_row(group, execution, episode_dir, args.candidate_source, role))
    rows.sort(key=lambda r: r["scenario_group"])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"OUTCOMES_WRITTEN rows={len(rows)} -> {args.out}")


if __name__ == "__main__":
    main()

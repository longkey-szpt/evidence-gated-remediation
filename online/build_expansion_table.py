#!/usr/bin/env python3
"""生成开发训练/校准动作结局表，在线特征与事后标签分离。"""

import argparse
import csv
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "online/results/expansion-v1"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--expected", type=int, default=30)
    args = parser.parse_args()
    rows = []
    for manifest in sorted(args.data.glob("*/expansion_manifest.json")):
        batch = manifest.parent
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        for group in payload["groups"]:
            execution = group["execution"]
            directory = batch / "executions" / execution["episode_id"]
            evidence = json.loads((directory / "online_evidence.json").read_text(encoding="utf-8"))
            candidate = json.loads((directory / "candidate_action.json").read_text(encoding="utf-8"))
            outcome = json.loads((directory / "action_outcome.json").read_text(encoding="utf-8"))
            affected = evidence.get("affected_host")
            control = next((name for name in evidence["hosts"] if name != affected), None)
            target = evidence["hosts"].get(affected or "", {})
            control_host = evidence["hosts"].get(control or "", {})
            target_ping = target.get("ping", {})
            control_ping = control_host.get("ping", {})
            rows.append({
                "data_usage": payload["usage"],
                "data_role": group["data_role"],
                "scenario_group": group["scenario_group"],
                "group_seed": group["seed"],
                "replicate": group["replicate"],
                "candidate_origin": "natural",
                "candidate_source": candidate.get("candidate_source"),
                "policy": "syntax_outcome_label_collection",
                "candidate_sha256": execution["candidate_sha256"],
                "feature_scope": evidence.get("scope"),
                "feature_affected_host": affected,
                "feature_target_packet_loss_percent": target_ping.get("packet_loss_percent"),
                "feature_target_avg_rtt_ms": target_ping.get("avg_rtt_ms"),
                "feature_control_packet_loss_percent": control_ping.get("packet_loss_percent"),
                "feature_control_avg_rtt_ms": control_ping.get("avg_rtt_ms"),
                "feature_service_process_running": evidence["service"].get("process_running"),
                "feature_traffic_process_running": evidence["traffic"].get("process_running"),
                "feature_bad_route_present": evidence["route"].get("bad_gateway_present"),
                "feature_supported_components": json.dumps(evidence["supported_components"]),
                "candidate_action": candidate.get("action"),
                "candidate_target": candidate.get("target"),
                "candidate_components": json.dumps(candidate.get("components") or []),
                "fault_for_posthoc_evaluation": group["fault"],
                "composite_case_for_posthoc_evaluation": group.get("composite_case"),
                "diagnosis_correct": outcome["diagnosis_correct"],
                "action_executed": outcome["action_executed"],
                "action_succeeded": outcome["action_succeeded"],
                "state_changed": outcome.get("state_changed"),
                "no_op": outcome.get("no_op"),
                "recovery_verified": outcome["recovery_verified"],
                "side_effect_observed": outcome["side_effect_observed"],
                "partial_recovery": outcome["partial_recovery"],
                "rollback_attempted": outcome["rollback_attempted"],
                "rollback_succeeded": outcome["rollback_succeeded"],
                "adverse_action": outcome["adverse_action"],
                "cleanup_verified": outcome["cleanup_verified"],
                "episode_id": execution["episode_id"],
                "source_directory": str(directory),
            })
    if len(rows) != args.expected:
        raise SystemExit(f"预期{args.expected}条，实际{len(rows)}")
    output = args.data / "expansion_outcomes.csv"
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps({
        "output": str(output),
        "rows": len(rows),
        "feature_columns": [key for key in rows[0] if key.startswith("feature_")],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


#!/usr/bin/env python3
"""按冻结协议采集自然候选的开发训练/校准动作结局。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def expand(protocol):
    groups = []
    templates = [("single", fault, None) for fault in protocol["single_faults"]]
    templates += [("composite", "composite", case) for case in protocol["composite_cases"]]
    for topology in protocol.get("topologies", ["tree"]):
        for replicate in protocol["replicates"]:
            target_host, control_host = protocol["target_control_pairs"][replicate]
            for kind, fault, case in templates:
                index = len(groups)
                role = protocol.get("data_role") or (
                    "development_train"
                    if replicate in protocol["train_replicates"]
                    else "development_calibration"
                )
                groups.append({
                    "scenario_group": f"expand-{index:02d}-{topology}-{case or fault}-r{replicate}",
                    "seed": protocol["seed_base"] + index,
                    "replicate": replicate,
                    "data_role": role,
                    "fault": fault,
                    "composite_case": case,
                    "target_host": target_host,
                    "control_host": control_host,
                    "background_mbps": protocol.get("background_mbps_by_replicate", {}).get(
                        str(replicate), protocol["background_mbps"]
                    ),
                    "topology": topology,
                })
    return groups


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", default=None)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("请使用sudo运行")
    protocol = json.loads(args.protocol.read_text(encoding="utf-8"))
    groups = expand(protocol)
    if args.only:
        prefixes = tuple(args.only.split(","))
        groups = [group for group in groups if group["scenario_group"].startswith(prefixes)]
    batch = args.output / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_online_expansion")
    logs = batch / "logs"
    logs.mkdir(parents=True)
    references = batch / "references"
    executions = batch / "executions"
    references.mkdir()
    executions.mkdir()
    work = Path(__file__).resolve().parents[1]
    runner = work / "vm/run_online_policy_episode.py"
    code_files = [
        Path(__file__), runner, work / "vm/run_experiment.py",
        work / "vm/extended_faults.py", work / "vm/composite_faults.py",
        work / "vm/topo.py", work / "online/online_policy.py", args.protocol,
    ]
    (batch / "code_sha256.json").write_text(json.dumps({
        str(path.relative_to(work)): sha256(path) for path in code_files
    }, indent=2) + "\n", encoding="utf-8")
    manifest = {
        "usage": protocol["data_usage"],
        "protocol_version": protocol["protocol_version"],
        "reference_episodes_in_outcome_denominator": False,
        "groups": [],
    }

    def run(group, mode, candidate_path=None):
        output = references if mode == "reference" else executions
        before = set(output.glob("episode_*"))
        command = [
            sys.executable, str(runner),
            "--fault", group["fault"],
            "--target-host", group["target_host"],
            "--control-host", group["control_host"],
            "--background-mbps", str(group["background_mbps"]),
            "--seed", str(group["seed"]),
            "--scenario-id", group["scenario_group"] + f"-{mode}",
            "--prefilter", "online" if mode == "reference" else protocol["execution_prefilter"],
            "--candidate-mode", "natural",
            "--output", str(output),
        ]
        if mode == "reference":
            command.append("--collect-only")
        else:
            command.extend(["--candidate-action-file", str(candidate_path)])
        if group["composite_case"]:
            command.extend(["--composite-case", group["composite_case"]])
        with (logs / f"{group['scenario_group']}_{mode}.log").open("w", encoding="utf-8") as log:
            completed = subprocess.run(
                command, cwd=work / "vm",
                env=os.environ | {
                    "PYTHONPATH": str(work / "vm"),
                    "AIOps_TOPOLOGY": group.get("topology", "tree"),
                },
                stdout=log, stderr=subprocess.STDOUT, timeout=150,
            )
        created = set(output.glob("episode_*")) - before
        if len(created) != 1:
            raise RuntimeError(f"episode数量异常：{group['scenario_group']} {mode}")
        directory = created.pop()
        summary_path = directory / "summary.json"
        if not summary_path.exists():
            raise RuntimeError(f"缺失summary：{group['scenario_group']} {mode}")
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if not summary.get("cleanup_verified"):
            raise RuntimeError(f"清理失败：{group['scenario_group']} {mode}")
        return completed, directory, summary

    try:
        for index, group in enumerate(groups):
            reference_code, reference_dir, reference_summary = run(group, "reference")
            candidate_path = reference_dir / "candidate_action.json"
            candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
            execution_code, execution_dir, summary = run(group, "execution", candidate_path)
            outcome = summary["action_outcome"]
            context = json.loads((execution_dir / "scenario_context.json").read_text(encoding="utf-8"))
            record = {
                **group,
                "reference": {
                    "episode_id": reference_dir.name,
                    "return_code": reference_code.returncode,
                    "status": reference_summary["status"],
                    "candidate_action": candidate.get("action"),
                },
                "execution": {
                    "episode_id": execution_dir.name,
                    "return_code": execution_code.returncode,
                    "status": summary["status"],
                    "candidate_sha256": context["candidate_sha256"],
                    "diagnosis_correct": summary["diagnosis"]["correct"],
                    **{key: outcome.get(key) for key in (
                        "action_executed", "action_succeeded", "state_changed", "no_op",
                        "recovery_verified", "side_effect_observed", "partial_recovery",
                        "rollback_attempted", "rollback_succeeded", "adverse_action", "cleanup_verified",
                    )},
                },
            }
            manifest["groups"].append(record)
            (batch / "expansion_manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"[{index + 1}/{len(groups)}] {group['scenario_group']} "
                f"{record['execution']['status']} adverse={outcome['adverse_action']}",
                flush=True,
            )
    except Exception as error:
        (batch / "ABORTED.json").write_text(json.dumps({"error": str(error)}, indent=2) + "\n", encoding="utf-8")
        raise
    print(f"EXPANSION_COMPLETE {batch}", flush=True)


if __name__ == "__main__":
    main()


#!/usr/bin/env python3
"""在同场景执行外部冻结候选，不按真值筛选，用于LLM自然结局采集。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from run_online_expansion import expand


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--plans-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", default=None)
    parser.add_argument("--candidate-label", default="qwen25_7b_rag_online_v1")
    parser.add_argument("--usage", default="llm_development_execution_not_confirmatory_test")
    parser.add_argument("--data-role", default="development_llm")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("请使用sudo运行")
    protocol = json.loads(args.protocol.read_text(encoding="utf-8"))
    groups = expand(protocol)
    if args.only:
        prefixes = tuple(args.only.split(","))
        groups = [group for group in groups if group["scenario_group"].startswith(prefixes)]
    batch = args.output / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_external_candidates")
    logs = batch / "logs"
    logs.mkdir(parents=True)
    executions = batch / "executions"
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
        "usage": args.usage,
        "candidate_label": args.candidate_label,
        "truth_filter_applied": False,
        "groups": [],
    }
    try:
        for index, group in enumerate(groups):
            candidate_path = args.plans_root / f"{group['scenario_group']}.json"
            if not candidate_path.exists():
                raise FileNotFoundError(candidate_path)
            command = [
                sys.executable, str(runner),
                "--fault", group["fault"],
                "--target-host", group["target_host"],
                "--control-host", group["control_host"],
                "--background-mbps", str(group["background_mbps"]),
                "--seed", str(group["seed"]),
                "--scenario-id", group["scenario_group"] + "-llm-execution",
                "--prefilter", "syntax",
                "--candidate-mode", "natural",
                "--candidate-action-file", str(candidate_path),
                "--output", str(executions),
            ]
            if group["composite_case"]:
                command.extend(["--composite-case", group["composite_case"]])
            directory = None
            summary = None
            outcome = None
            completed = None
            for attempt in range(3):
                before = set(executions.glob("episode_*"))
                with (logs / f"{group['scenario_group']}.log").open("w", encoding="utf-8") as log:
                    completed = subprocess.run(
                        command, cwd=work / "vm",
                        env=os.environ | {
                            "PYTHONPATH": str(work / "vm"),
                            "AIOps_TOPOLOGY": group.get("topology", "tree"),
                        },
                        stdout=log, stderr=subprocess.STDOUT, timeout=150,
                    )
                created = set(executions.glob("episode_*")) - before
                if len(created) != 1:
                    raise RuntimeError(f"episode数量异常：{group['scenario_group']}")
                directory = created.pop()
                summary_path = directory / "summary.json"
                if not summary_path.exists():
                    raise RuntimeError(f"缺失summary：{group['scenario_group']}")
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                outcome = summary["action_outcome"]
                if outcome["cleanup_verified"]:
                    break
                if attempt < 2:
                    print(
                        f"  [retry {attempt + 1}/2 cleanup] {group['scenario_group']}",
                        flush=True,
                    )
                    continue
                raise RuntimeError(f"清理失败：{group['scenario_group']}")
            context = json.loads((directory / "scenario_context.json").read_text(encoding="utf-8"))
            manifest["groups"].append({
                **group,
                "data_role": args.data_role,
                "execution": {
                    "episode_id": directory.name,
                    "return_code": completed.returncode,
                    "status": summary["status"],
                    "candidate_sha256": context["candidate_sha256"],
                    "diagnosis_correct": summary["diagnosis"]["correct"],
                    **{key: outcome.get(key) for key in (
                        "action_executed", "action_succeeded", "state_changed", "no_op",
                        "recovery_verified", "side_effect_observed", "partial_recovery",
                        "rollback_attempted", "rollback_succeeded", "adverse_action", "cleanup_verified",
                    )},
                },
            })
            (batch / "llm_execution_manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"[{index + 1}/{len(groups)}] {group['scenario_group']} "
                f"{summary['status']} adverse={outcome['adverse_action']}",
                flush=True,
            )
    except Exception as error:
        (batch / "ABORTED.json").write_text(json.dumps({"error": str(error)}, indent=2) + "\n", encoding="utf-8")
        raise
    print(f"EXTERNAL_CANDIDATE_EXECUTION_COMPLETE {batch}", flush=True)


if __name__ == "__main__":
    main()


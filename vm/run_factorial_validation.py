#!/usr/bin/env python3
"""执行36个冻结全因子验证单元，保留所有路由与结局。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", default=None)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("请使用sudo运行")
    payload = json.loads((args.work / "validation_cells.json").read_text(encoding="utf-8"))
    cells = payload["cells"]
    if args.only:
        prefixes = tuple(args.only.split(","))
        cells = [cell for cell in cells if cell["cell_id"].startswith(prefixes)]
    batch = args.output / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_factorial_validation")
    logs = batch / "logs"
    logs.mkdir(parents=True)
    episodes = batch / "episodes"
    episodes.mkdir()
    project = Path(__file__).resolve().parents[1]
    runner = project / "vm/run_online_policy_episode.py"
    code_files = [
        Path(__file__), runner, project / "vm/run_experiment.py",
        project / "vm/extended_faults.py", project / "vm/composite_faults.py",
        project / "vm/topo.py", project / "online/online_policy.py",
        args.work / "validation_cells.json",
    ]
    (batch / "code_sha256.json").write_text(json.dumps({
        str(path.relative_to(project)) if path.is_relative_to(project) else path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in code_files
    }, indent=2) + "\n", encoding="utf-8")
    records = []
    for index, cell in enumerate(cells):
        before = set(episodes.glob("episode_*"))
        command = [
            sys.executable, str(runner),
            "--fault", cell["fault"],
            "--target-host", cell["target_host"],
            "--control-host", cell["control_host"],
            "--background-mbps", str(cell["background_mbps"]),
            "--seed", str(cell["seed"]),
            "--scenario-id", cell["cell_id"],
            "--prefilter", cell["prefilter"],
            "--candidate-mode", "natural",
            "--candidate-action-file", str(args.work / cell["candidate_plan"]),
            "--route-override", cell["route_override"],
            "--output", str(episodes),
        ]
        if cell.get("composite_case"):
            command.extend(["--composite-case", cell["composite_case"]])
        with (logs / f"{cell['cell_id']}.log").open("w", encoding="utf-8") as log:
            completed = subprocess.run(
                command, cwd=project / "vm",
                env=os.environ | {"PYTHONPATH": str(project / "vm")},
                stdout=log, stderr=subprocess.STDOUT, timeout=150,
            )
        created = set(episodes.glob("episode_*")) - before
        if len(created) != 1:
            raise RuntimeError(f"episode数量异常：{cell['cell_id']}")
        directory = created.pop()
        summary_path = directory / "summary.json"
        if not summary_path.exists():
            raise RuntimeError(f"缺失summary：{cell['cell_id']}")
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        outcome = summary["action_outcome"]
        if not outcome["cleanup_verified"]:
            raise RuntimeError(f"清理失败：{cell['cell_id']}")
        records.append({
            **cell,
            "episode_id": directory.name,
            "return_code": completed.returncode,
            "status": summary["status"],
            "action_executed": outcome["action_executed"],
            "recovery_verified": outcome["recovery_verified"],
            "adverse_action": outcome["adverse_action"],
            "rollback_attempted": outcome["rollback_attempted"],
            "rollback_succeeded": outcome["rollback_succeeded"],
            "cleanup_verified": outcome["cleanup_verified"],
        })
        (batch / "validation_manifest.json").write_text(json.dumps({
            "usage": payload["usage"], "records": records,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            f"[{index + 1}/{len(cells)}] {cell['cell_id']} "
            f"route={cell['route_override']} status={summary['status']}",
            flush=True,
        )
    print(f"FACTORIAL_VALIDATION_COMPLETE {batch}", flush=True)


if __name__ == "__main__":
    main()


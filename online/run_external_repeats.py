#!/usr/bin/env python3
"""T5：ITBench 场景16-20各重复N次，记录每次恢复与清理，并做Wilson区间汇总。"""

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "online/run_external_recommended_actions.py"
KUBECTL = Path(os.environ.get("AIOps_KUBECTL", str(ROOT / "confirmatory/external/bin/kubectl.exe")))
CONTEXT = "kind-aiops-confirmatory"


def force_clean_chaos():
    """每次试验前强制清空残留 chaos，保证试验间隔离。"""
    for resource in ("networkchaos", "podchaos", "schedule"):
        completed = subprocess.run(
            [str(KUBECTL), "--context", CONTEXT, "delete", resource, "--all",
             "-n", "chaos-mesh", "--ignore-not-found", "--wait=true", "--timeout=30s"],
            capture_output=True, text=True, timeout=90,
        )
        if completed.returncode != 0:
            for name in _lingering_names(resource):
                subprocess.run(
                    [str(KUBECTL), "--context", CONTEXT, "patch", resource, name,
                     "-n", "chaos-mesh", "-p", '{"metadata":{"finalizers":[]}}',
                     "--type=merge"],
                    capture_output=True, text=True, timeout=30,
                )


def _lingering_names(resource):
    completed = subprocess.run(
        [str(KUBECTL), "--context", CONTEXT, "get", resource, "-n", "chaos-mesh",
         "-o", "jsonpath={.items[*].metadata.name}"],
        capture_output=True, text=True, timeout=30,
    )
    return completed.stdout.split()


def wilson(success, total, z=1.959963984540054):
    if total == 0:
        return [0.0, 0.0]
    p = success / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return [max(0.0, center - margin), min(1.0, center + margin)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenarios", default="16,17,18,19,20")
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit(f"拒绝覆盖：{args.output}")
    args.output.mkdir(parents=True)
    scenarios = [int(value) for value in args.scenarios.split(",")]
    manifest = {"reps_per_scenario": args.reps, "runs": []}
    manifest_path = args.output / "repeats_manifest.json"

    for sid in scenarios:
        for rep in range(args.reps):
            force_clean_chaos()
            run_dir = args.output / f"scenario-{sid:02d}" / f"rep-{rep:02d}"
            run_dir.mkdir(parents=True)
            started = time.monotonic()
            try:
                completed = subprocess.run(
                    [sys.executable, str(RUNNER), "--scenario-id", str(sid), "--output", str(run_dir)],
                    capture_output=True, text=True, timeout=1200,
                )
                returncode = completed.returncode
                stdout_tail = completed.stdout.strip().splitlines()[-1] if completed.stdout.strip() else ""
            except subprocess.TimeoutExpired:
                returncode = -1
                stdout_tail = "TIMEOUT"
            record = {
                "scenario_id": sid,
                "rep": rep,
                "returncode": returncode,
                "duration_seconds": round(time.monotonic() - started, 1),
                "stdout_tail": stdout_tail,
            }
            summaries = list(run_dir.glob("scenario-*/summary.json"))
            if summaries:
                summary = json.loads(summaries[0].read_text(encoding="utf-8"))
                record.update(summary)
            manifest["runs"].append(record)
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"[{sid} rep{rep}] rc={record['returncode']} "
                f"recovered={record.get('recovered')} cleanup={record.get('cleanup_verified')} "
                f"{record['duration_seconds']}s",
                flush=True,
            )

    per_scenario = {}
    for sid in scenarios:
        rows = [r for r in manifest["runs"] if r["scenario_id"] == sid]
        recovered = sum(1 for r in rows if r.get("recovered") is True)
        cleanup = sum(1 for r in rows if r.get("cleanup_verified") is True)
        executed = sum(1 for r in rows if r.get("action_executed") is True)
        per_scenario[sid] = {
            "scenario_id": sid,
            "runs": len(rows),
            "recovered": recovered,
            "cleanup_verified": cleanup,
            "action_executed": executed,
            "recovery_rate": recovered / len(rows) if rows else None,
            "recovery_wilson_95_ci": wilson(recovered, len(rows)),
            "cleanup_wilson_95_ci": wilson(cleanup, len(rows)),
        }
    aggregate = {
        "status": "EXTERNAL_REPEATS_COMPLETE",
        "reps_per_scenario": args.reps,
        "per_scenario": per_scenario,
    }
    (args.output / "repeats_aggregate.json").write_text(
        json.dumps(aggregate, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(aggregate, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

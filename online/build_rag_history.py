#!/usr/bin/env python3
"""只从早期train清单构建冻结RAG历史，不使用当前开发或holdout结果。"""

import csv
import hashlib
import json
from pathlib import Path

from llm_candidate_adapter import COMPONENT_BY_CASE


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "online/rag_history_v1.json"


def main():
    sources = [
        ROOT / "dataset/single-fault-v1.0-schema16/episode_manifest.csv",
        ROOT / "dataset/composite-v1.0-schema16/episode_manifest.csv",
    ]
    cases = []
    for source in sources:
        with source.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        keys = sorted({row["fault"] if row["fault"] != "composite" else row["composite_case"] for row in rows})
        for key in keys:
            selected = [
                row for row in rows
                if row["split"] == "train"
                and (row["fault"] if row["fault"] != "composite" else row["composite_case"]) == key
                and row["status"] == "recovered"
                and row["closed_loop_success"] == "True"
            ][:2]
            for row in selected:
                components = COMPONENT_BY_CASE[key]
                action = (
                    "composite_atomic_repair" if len(components) > 1
                    else {
                        "link_down": "link_up",
                        "service_crash": "restart_http",
                        "link_packet_loss": "clear_netem",
                        "link_excessive_delay": "clear_netem",
                        "bandwidth_congestion": "stop_congestion",
                        "route_misconfiguration": "delete_bad_route",
                    }[components[0]]
                )
                target = (
                    "srv1:80" if action == "restart_http"
                    else f"{row['target_host']}-{row['access_switch']}"
                )
                cases.append({
                    "history_id": f"history-{len(cases):02d}",
                    "episode_id": row["episode_id"],
                    "components": components,
                    "action": action,
                    "target": target,
                    "outcome": "recovered",
                    "source_split": "train",
                    "source_directory": row["source_directory"],
                })
    if len(cases) != 20:
        raise ValueError(f"预期20个历史案例，实际{len(cases)}")
    result = {
        "version": "rag-history-v1",
        "usage": "early_train_cases_only",
        "source_manifests": [
            {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sources
        ],
        "cases": cases,
    }
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(OUTPUT), "cases": len(cases)}, ensure_ascii=False))


if __name__ == "__main__":
    main()


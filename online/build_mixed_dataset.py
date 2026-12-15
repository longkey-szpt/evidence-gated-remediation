#!/usr/bin/env python3

import csv
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "online/results/mixed-development-v1"


def read(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def main():
    if OUTPUT.exists():
        raise SystemExit(f"拒绝覆盖：{OUTPUT}")
    OUTPUT.mkdir(parents=True)
    rule = read(ROOT / "online/results/expansion-v1/expansion_outcomes.csv")
    llm = read(ROOT / "online/results/llm-development-v1/llm_outcomes.csv")
    rows = rule + llm
    if len(rows) != 60:
        raise ValueError(f"预期60条混合记录，实际{len(rows)}")
    split_by_group = {}
    for row in rows:
        group = row["scenario_group"]
        role = row["data_role"]
        if group in split_by_group and split_by_group[group] != role:
            raise ValueError(f"同场景跨角色：{group}")
        split_by_group[group] = role
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    with (OUTPUT / "mixed_outcomes.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    (OUTPUT / "dataset_audit.json").write_text(json.dumps({
        "records": len(rows),
        "scenario_groups": len(split_by_group),
        "candidate_sources": {source: sum(row["candidate_source"] == source for row in rows) for source in {row["candidate_source"] for row in rows}},
        "roles": {role: sum(row["data_role"] == role for row in rows) for role in set(split_by_group.values())},
        "group_role_isolation": True,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"rows": len(rows), "groups": len(split_by_group)}, indent=2))


if __name__ == "__main__":
    main()


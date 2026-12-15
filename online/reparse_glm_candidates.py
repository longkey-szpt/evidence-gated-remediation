#!/usr/bin/env python3
"""用修复后的共享解析器重建GLM候选，不重新推理；保持与Qwen相同的执行口径。"""

import json
import statistics
from collections import Counter
from pathlib import Path

from llm_candidate_adapter import candidate_from_response, parse_json_response
from online_policy import online_prefilter, syntax_prefilter


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "online/results/llm-confirmatory-v2-glm4"
TARGET = ROOT / "online/results/llm-confirmatory-v2-glm4-v2"
CANDIDATE_SOURCE = "glm4_9b_chat_rag_online_v1"
MODEL_NAME = "GLM-4-9B-Chat Q4_K_M"


def main():
    if TARGET.exists():
        raise SystemExit(f"拒绝覆盖：{TARGET}")
    TARGET.mkdir(parents=True)
    plans = TARGET / "plans"
    plans.mkdir()
    records = [
        json.loads(line)
        for line in (SOURCE / "responses.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(records) != 60:
        raise SystemExit(f"期望60条记录，实际{len(records)}")
    rebuilt = []
    for record in records:
        parsed = parse_json_response(record["raw_response"])
        candidate = candidate_from_response(parsed, record["raw_response"])
        candidate["candidate_source"] = CANDIDATE_SOURCE
        evidence = json.loads(
            (Path(record["reference_directory"]) / "online_evidence.json").read_text(encoding="utf-8")
        )
        syntax = syntax_prefilter(candidate)
        online = online_prefilter(candidate, evidence)
        rebuilt.append({
            **record,
            "parsed": parsed,
            "candidate": candidate,
            "syntax": syntax,
            "online": online,
        })
        (plans / f"{record['scenario_group']}.json").write_text(
            json.dumps(candidate, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    actions = Counter(record["candidate"].get("action") or "escalate_or_parse_failure" for record in rebuilt)
    summary = {
        "status": "GENERATION_COMPLETE",
        "model": MODEL_NAME,
        "model_seed": 42,
        "temperature": 0,
        "history_version": "rag-history-v1",
        "parser_note": "reparsed_with_shared_adapter_v2",
        "responses": len(rebuilt),
        "parseable": sum(record["parsed"] is not None for record in rebuilt),
        "syntax_allowed": sum(record["syntax"]["allowed"] for record in rebuilt),
        "online_allowed": sum(record["online"]["allowed"] for record in rebuilt),
        "actions": dict(actions),
        "mean_latency_seconds": statistics.fmean(record["latency_seconds"] for record in rebuilt),
        "max_single_request_tpm": max(record["single_request_tpm"] for record in rebuilt),
        "truth_filter_applied": False,
        "execution_pending": True,
        "source_data": str(SOURCE),
    }
    (TARGET / "generation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

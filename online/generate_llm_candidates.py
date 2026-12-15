#!/usr/bin/env python3
"""用冻结在线证据生成Qwen+RAG自然候选，支持断点续跑。"""

import argparse
import hashlib
import json
import statistics
import time
from collections import Counter
from pathlib import Path

from llama_cpp import Llama

from llm_candidate_adapter import (
    build_prompt,
    build_prompt_rule_doc,
    candidate_from_response,
    parse_json_response,
    retrieve_history,
)
from online_policy import online_prefilter, syntax_prefilter


ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "models/Qwen2.5-7B-Instruct-GGUF/qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf"


def load_scenarios(data, expected):
    groups = []
    for manifest in sorted(data.glob("*/expansion_manifest.json")):
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        for group in payload["groups"]:
            groups.append({
                **group,
                "reference_directory": str(manifest.parent / "references" / group["reference"]["episode_id"]),
            })
    groups.sort(key=lambda group: group["scenario_group"])
    if len(groups) != expected or len({group["scenario_group"] for group in groups}) != expected:
        raise ValueError(f"参考场景不是{expected}组")
    return groups


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--max-new", type=int)
    parser.add_argument("--data", type=Path, default=ROOT / "online/results/expansion-v1")
    parser.add_argument("--expected", type=int, default=30)
    parser.add_argument("--model-path", type=Path, default=MODEL)
    parser.add_argument("--model-name", type=str, default="Qwen2.5-7B-Instruct Q4_K_M")
    parser.add_argument(
        "--candidate-source",
        type=str,
        default="qwen25_7b_rag_online_v1",
    )
    parser.add_argument("--rule-doc", action="store_true")
    args = parser.parse_args()
    if args.output.exists() and not args.resume:
        raise SystemExit(f"拒绝覆盖：{args.output}")
    args.output.mkdir(parents=True, exist_ok=True)
    plans = args.output / "plans"
    plans.mkdir(exist_ok=True)
    response_path = args.output / "responses.jsonl"
    existing = []
    if response_path.exists():
        existing = [
            json.loads(line) for line in response_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    completed = {record["scenario_group"] for record in existing}
    scenarios = [group for group in load_scenarios(args.data, args.expected) if group["scenario_group"] not in completed]
    if args.max_new is not None:
        scenarios = scenarios[: args.max_new]
    history = json.loads((ROOT / "online/rag_history_v1.json").read_text(encoding="utf-8"))
    model = Llama(
        model_path=str(args.model_path), n_ctx=4096, n_batch=256,
        n_gpu_layers=-1, seed=42, verbose=False,
    )
    new_records = []
    with response_path.open("a", encoding="utf-8") as handle:
        for index, group in enumerate(scenarios):
            directory = Path(group["reference_directory"])
            evidence = json.loads((directory / "online_evidence.json").read_text(encoding="utf-8"))
            cases = retrieve_history(evidence, history)
            prompt = (
                build_prompt_rule_doc(evidence, cases)
                if args.rule_doc
                else build_prompt(evidence, cases)
            )
            prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            started = time.perf_counter()
            response = model.create_chat_completion(
                messages=[
                    {
                        "role": "system",
                        "content": "你只输出符合用户给定词表的JSON候选，不读取或猜测任何故障真值。",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0, max_tokens=256, seed=42,
            )
            latency = time.perf_counter() - started
            text = response["choices"][0]["message"]["content"].strip()
            parsed = parse_json_response(text)
            candidate = candidate_from_response(parsed, text)
            candidate["candidate_source"] = args.candidate_source
            usage = response.get("usage", {})
            tpm = usage.get("total_tokens", 0) / latency * 60
            if tpm > 2500000:
                raise RuntimeError(f"TPM超过限制：{tpm}")
            record = {
                "scenario_group": group["scenario_group"],
                "reference_directory": str(directory),
                "raw_response": text,
                "raw_response_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "parsed": parsed,
                "candidate": candidate,
                "parseable": parsed is not None,
                "history_ids": [case["history_id"] for case in cases],
                "prompt_sha256": prompt_sha256,
                "latency_seconds": latency,
                "usage": usage,
                "single_request_tpm": tpm,
                "syntax": syntax_prefilter(candidate),
                "online": online_prefilter(candidate, evidence),
            }
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            (plans / f"{group['scenario_group']}.json").write_text(
                json.dumps(candidate, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            new_records.append(record)
            print(
                f"[{index + 1}/{len(scenarios)}] {group['scenario_group']} "
                f"action={candidate.get('action')} online={record['online']['allowed']}",
                flush=True,
            )
    all_records = existing + new_records
    actions = Counter(record["candidate"].get("action") or "escalate_or_parse_failure" for record in all_records)
    result = {
        "status": "GENERATION_COMPLETE" if len(all_records) == args.expected else "GENERATION_PARTIAL",
        "model": args.model_name,
        "model_seed": 42,
        "temperature": 0,
        "history_version": "rag-history-v1",
        "rule_doc_augmented": bool(args.rule_doc),
        "responses": len(all_records),
        "new_responses_this_run": len(new_records),
        "parseable": sum(record["parseable"] for record in all_records),
        "syntax_allowed": sum(record["syntax"]["allowed"] for record in all_records),
        "online_allowed": sum(record["online"]["allowed"] for record in all_records),
        "actions": dict(actions),
        "mean_latency_seconds": statistics.fmean(record["latency_seconds"] for record in all_records),
        "max_single_request_tpm": max(record["single_request_tpm"] for record in all_records),
        "truth_filter_applied": False,
        "execution_pending": True,
        "source_data": str(args.data),
    }
    (args.output / "generation_summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


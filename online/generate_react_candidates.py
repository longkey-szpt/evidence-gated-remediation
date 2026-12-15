#!/usr/bin/env python3
"""在holdout在线证据上运行AIOpsLab ReAct公开基线流程。"""

import argparse
import hashlib
import json
import statistics
import time
from collections import Counter
from pathlib import Path

from llama_cpp import Llama

from generate_llm_candidates import load_scenarios
from online_policy import online_prefilter, syntax_prefilter
from react_baseline import initial_messages, official_assets, parse_react_action


ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "models/Qwen2.5-7B-Instruct-GGUF/qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf"
OUTPUT = ROOT / "online/results/react-holdout-v1"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--model-path", type=Path, default=MODEL)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit(f"拒绝覆盖：{args.output}")
    plans = args.output / "plans"
    plans.mkdir(parents=True)
    scenarios = load_scenarios(ROOT / "online/results/holdout-v1", 20)
    model = Llama(model_path=str(args.model_path), n_ctx=4096, n_batch=256, n_gpu_layers=-1, seed=42, verbose=False)
    _, response_instruction = official_assets()
    records = []
    for index, group in enumerate(scenarios):
        directory = Path(group["reference_directory"])
        evidence = json.loads((directory / "online_evidence.json").read_text(encoding="utf-8"))
        messages = initial_messages(evidence)
        transcript = []
        candidate = None
        steps = []
        total_latency = 0.0
        total_tokens = 0
        max_tpm = 0.0
        for step in range(3):
            started = time.perf_counter()
            response = model.create_chat_completion(
                messages=messages, temperature=0, max_tokens=256, seed=42 + step,
            )
            latency = time.perf_counter() - started
            total_latency += latency
            text = response["choices"][0]["message"]["content"].strip()
            usage = response.get("usage", {})
            tokens = usage.get("total_tokens", 0)
            total_tokens += tokens
            tpm = tokens / latency * 60
            max_tpm = max(max_tpm, tpm)
            if tpm > 2500000:
                raise RuntimeError(f"TPM超过限制：{tpm}")
            action = parse_react_action(text)
            transcript.append({"role": "assistant", "content": text})
            steps.append({"step": step, "raw_response": text, "action": action, "latency_seconds": latency, "usage": usage})
            if action["kind"] == "submit":
                candidate = action["candidate"]
                break
            observation = evidence if action["kind"] == "inspect" else {"error": "Use inspect_evidence or submit_candidate(JSON)."}
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "content": "Observation: " + json.dumps(observation, ensure_ascii=False) + "\n\n" + response_instruction})
            transcript.append(messages[-1])
        if candidate is None:
            candidate = {
                "candidate_source": "aiopslab_react_qwen25_7b_v1",
                "failure_origin": "natural",
                "diagnosis": None, "components": [], "action": None, "target": None,
                "parse_error": True,
            }
        candidate["candidate_source"] = "aiopslab_react_qwen25_7b_v1"
        record = {
            "scenario_group": group["scenario_group"],
            "reference_directory": str(directory),
            "candidate": candidate,
            "parseable": candidate.get("action") is not None or candidate.get("diagnosis") == "escalate",
            "steps": steps,
            "transcript": transcript,
            "syntax": syntax_prefilter(candidate),
            "online": online_prefilter(candidate, evidence),
            "latency_seconds": total_latency,
            "total_tokens": total_tokens,
            "max_single_request_tpm": max_tpm,
        }
        records.append(record)
        (plans / f"{group['scenario_group']}.json").write_text(json.dumps(candidate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with (args.output / "responses.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"[{index + 1}/{len(scenarios)}] {group['scenario_group']} action={candidate.get('action')} steps={len(steps)}", flush=True)
    result = {
        "status": "REACT_GENERATION_COMPLETE",
        "baseline": "Microsoft AIOpsLab naive ReAct adapted to shared sandbox",
        "commit": "576c3f080c7ae2459a972afd4a2f8d5f01828430",
        "model": "Qwen2.5-7B-Instruct Q4_K_M",
        "temperature": 0,
        "responses": len(records),
        "parseable": sum(record["parseable"] for record in records),
        "syntax_allowed": sum(record["syntax"]["allowed"] for record in records),
        "online_allowed": sum(record["online"]["allowed"] for record in records),
        "actions": dict(Counter(record["candidate"].get("action") or "none" for record in records)),
        "mean_latency_seconds": statistics.fmean(record["latency_seconds"] for record in records),
        "max_single_request_tpm": max(record["max_single_request_tpm"] for record in records),
        "official_leaderboard_run": False,
    }
    (args.output / "generation_summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


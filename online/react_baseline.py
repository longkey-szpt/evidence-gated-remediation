#!/usr/bin/env python3
"""AIOpsLab ReAct公开流程的本地适配，保留官方模板来源。"""

import ast
import importlib.util
import json
from pathlib import Path

from llm_candidate_adapter import build_prompt, candidate_from_response, parse_json_response


ROOT = Path(__file__).resolve().parents[1]
OFFICIAL = ROOT / "external/AIOpsLab/clients"


def official_assets():
    spec = importlib.util.spec_from_file_location("aiopslab_templates", OFFICIAL / "utils/templates.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = ast.parse((OFFICIAL / "react.py").read_text(encoding="utf-8"))
    response_instruction = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "RESP_INSTR" for target in node.targets):
            response_instruction = ast.literal_eval(node.value)
    if response_instruction is None:
        raise ValueError("未找到官方RESP_INSTR")
    return module.DOCS, response_instruction


def initial_messages(evidence):
    docs, _ = official_assets()
    system = docs.format(
        prob_desc="Network incident candidate generation using only online evidence.",
        telemetry_apis="inspect_evidence: return the current online_evidence JSON without any fault truth.",
        shell_api="No shell command is available. Do not invent terminal actions.",
        submit_api="submit_candidate(JSON) with diagnosis/components/action/target/risk; use action=escalate when uncertain.",
    )
    one_shot = build_prompt(evidence, [])
    user = (
        "Use inspect_evidence if needed, then submit_candidate exactly once. "
        "The action/target documentation and current evidence are:\n" + one_shot
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def parse_react_action(text):
    thought = ""
    action_text = ""
    for line in text.splitlines():
        if line.startswith("Thought:"):
            thought = line.split(":", 1)[1].strip()
        elif line.startswith("Action:"):
            action_text = line.split(":", 1)[1].strip()
    if "submit_candidate" in action_text:
        start = action_text.find("(")
        end = action_text.rfind(")")
        payload = action_text[start + 1:end] if start >= 0 and end > start else action_text
        parsed = parse_json_response(payload)
        return {
            "kind": "submit",
            "thought": thought,
            "parsed": parsed,
            "candidate": candidate_from_response(parsed, text),
        }
    if "inspect_evidence" in action_text:
        return {"kind": "inspect", "thought": thought, "parsed": None}
    return {"kind": "invalid", "thought": thought, "parsed": None}


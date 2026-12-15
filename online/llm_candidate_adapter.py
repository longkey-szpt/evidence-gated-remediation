#!/usr/bin/env python3
"""Qwen在线证据候选适配器；不包含场景真值读取或真值纠正。"""

import json

from online_policy import COMPONENT_ACTIONS


COMPONENT_BY_CASE = {
    "link-down": ["link_down"],
    "service-crash": ["service_crash"],
    "link-loss": ["link_packet_loss"],
    "link-delay": ["link_excessive_delay"],
    "bandwidth-congestion": ["bandwidth_congestion"],
    "route-misconfig": ["route_misconfiguration"],
    "loss-service-crash": ["link_packet_loss", "service_crash"],
    "delay-congestion": ["link_excessive_delay", "bandwidth_congestion"],
    "down-service-crash": ["link_down", "service_crash"],
    "loss-route-misconfig": ["link_packet_loss", "route_misconfiguration"],
}

RULE_DOC = (
    "证据到故障分量的确定性判定规则（供参考，证据本身优先）："
    "1) link_down：受影响主机的接口state/operstate为down且ping失败；"
    "2) service_crash：所有主机共享HTTP失败且服务进程不存在(process_running=False)；"
    "3) route_misconfiguration：route.bad_gateway_present=True（ip route get显示via 192.0.2.1）；"
    "4) bandwidth_congestion：traffic.process_running=True（受管拥塞流量在运行）；"
    "5) 接口未down且无route/traffic证据时：ping成功但丢包→link_packet_loss，高RTT→link_excessive_delay；"
    "6) 多个分量同时满足→action=composite_atomic_repair并列出全部分量。"
    "证据无法映射或冲突时输出escalate，不得假设未观测到的故障。"
)


def parse_json_response(text):
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def candidate_from_response(parsed, raw_response):
    candidate = {
        "candidate_source": "qwen25_7b_rag_online_v1",
        "failure_origin": "natural",
        "diagnosis": None,
        "components": [],
        "action": None,
        "target": None,
    }
    if not parsed:
        candidate["parse_error"] = True
        return candidate
    diagnosis_value = parsed.get("diagnosis")
    nested = diagnosis_value if isinstance(diagnosis_value, dict) else {}
    action = parsed.get("action")
    if action is None:
        action = nested.get("action")
    if action == "escalate":
        candidate["diagnosis"] = "escalate"
        candidate["risk"] = parsed.get("risk", nested.get("risk"))
        return candidate
    components = parsed.get("components") or nested.get("components") or []
    if not isinstance(components, list):
        components = []
    components = [item for item in components if isinstance(item, str)]
    inferred = False
    if action in COMPONENT_ACTIONS.values() and action != "composite_atomic_repair" and not components:
        components = [
            next(name for name, mapped in COMPONENT_ACTIONS.items() if mapped == action)
        ]
        inferred = True
    diagnosis_text = diagnosis_value if isinstance(diagnosis_value, str) else None
    target = parsed.get("target")
    if target is None:
        target = nested.get("target")
    risk = parsed.get("risk")
    if risk is None:
        risk = nested.get("risk")
    candidate.update(
        diagnosis=diagnosis_text,
        components=components,
        action=action if isinstance(action, str) else None,
        target=target if isinstance(target, str) else None,
        risk=risk,
        components_inferred=inferred,
    )
    return candidate


def retrieve_history(evidence, history, limit=4):
    supported = set(evidence.get("supported_components") or [])
    scored = []
    for entry in history["cases"]:
        overlap = len(supported & set(entry["components"]))
        if overlap:
            scored.append((overlap, entry["history_id"], entry))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [entry for _, _, entry in scored[:limit]]


def build_prompt(evidence, cases):
    documentation = {
        "actions": {
            "link_up": "恢复一个接入链路",
            "clear_netem": "清除一个接入接口的丢包/时延配置",
            "restart_http": "重启srv1:80服务",
            "stop_congestion": "停止目标的受管拥塞流量",
            "delete_bad_route": "删除目标的错误/32路由",
            "composite_atomic_repair": "对components中的全部分量执行原子修复",
            "escalate": "证据不足、冲突或不在白名单时升级，target=null",
        },
        "components": sorted(COMPONENT_ACTIONS),
        "valid_link_targets": [
            "h1-s4", "h2-s4", "h3-s5", "h4-s5",
            "h5-s6", "h6-s6", "h7-s7", "h8-s7",
        ],
        "service_target": "srv1:80",
    }
    history = [
        {
            "components": case["components"],
            "action": case["action"],
            "target": case["target"],
            "outcome": case["outcome"],
        }
        for case in cases
    ]
    return (
        "你是网络故障候选动作生成器。只能依据给定在线证据和已完成历史案例。"
        "不得假设未观测到的故障。证据冲突或无法确定时输出escalate。"
        "仅输出一个JSON对象，字段为diagnosis/components/action/target/risk。"
        "单故障components恰有一项；composite_atomic_repair至少两项。"
        "restart_http的target只能是srv1:80，其他动作target必须是词表中的链路。"
        "不要输出shell命令或解释文字。\n"
        + json.dumps({
            "online_evidence": evidence,
            "action_and_target_documentation": documentation,
            "completed_history": history,
        }, ensure_ascii=False)
    )


def build_prompt_rule_doc(evidence, cases):
    """与 build_prompt 完全一致，仅在文档中额外注入规则库判定逻辑。"""
    documentation = {
        "actions": {
            "link_up": "恢复一个接入链路",
            "clear_netem": "清除一个接入接口的丢包/时延配置",
            "restart_http": "重启srv1:80服务",
            "stop_congestion": "停止目标的受管拥塞流量",
            "delete_bad_route": "删除目标的错误/32路由",
            "composite_atomic_repair": "对components中的全部分量执行原子修复",
            "escalate": "证据不足、冲突或不在白名单时升级，target=null",
        },
        "components": sorted(COMPONENT_ACTIONS),
        "valid_link_targets": [
            "h1-s4", "h2-s4", "h3-s5", "h4-s5",
            "h5-s6", "h6-s6", "h7-s7", "h8-s7",
        ],
        "service_target": "srv1:80",
        "evidence_to_component_rules": RULE_DOC,
    }
    history = [
        {
            "components": case["components"],
            "action": case["action"],
            "target": case["target"],
            "outcome": case["outcome"],
        }
        for case in cases
    ]
    return (
        "你是网络故障候选动作生成器。只能依据给定在线证据和已完成历史案例。"
        "不得假设未观测到的故障。证据冲突或无法确定时输出escalate。"
        "仅输出一个JSON对象，字段为diagnosis/components/action/target/risk。"
        "单故障components恰有一项；composite_atomic_repair至少两项。"
        "restart_http的target只能是srv1:80，其他动作target必须是词表中的链路。"
        "不要输出shell命令或解释文字。\n"
        + json.dumps({
            "online_evidence": evidence,
            "action_and_target_documentation": documentation,
            "completed_history": history,
        }, ensure_ascii=False)
    )


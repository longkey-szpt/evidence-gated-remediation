#!/usr/bin/env python3
"""只使用动作前证据生成候选并执行可分离预过滤。

本模块不接收故障真值、场景故障类型、动作结果或未来恢复观测。
oracle 真值检查单独放在 oracle_prefilter 中，只允许作为机制上限。
"""

import re


COMPONENT_ACTIONS = {
    "link_down": "link_up",
    "service_crash": "restart_http",
    "link_packet_loss": "clear_netem",
    "link_excessive_delay": "clear_netem",
    "bandwidth_congestion": "stop_congestion",
    "route_misconfiguration": "delete_bad_route",
}
ALLOWED_ACTIONS = set(COMPONENT_ACTIONS.values()) | {"composite_atomic_repair"}
NETWORK_ANOMALIES = {
    "invalid_ping_probe",
    "ping_failure",
    "packet_loss",
    "high_packet_loss",
    "high_rtt",
}
HOST_RE = re.compile(r"^h([1-8])$")
LINK_RE = re.compile(r"^h([1-8])-s([4-7])$")


def access_switch_for_host(host):
    """读取固定测试床的拓扑清单，不读取故障真值。"""
    match = HOST_RE.fullmatch(host or "")
    if not match:
        return None
    return f"s{4 + (int(match.group(1)) - 1) // 2}"


def link_for_host(host):
    switch = access_switch_for_host(host)
    return f"{host}-{switch}" if switch else None


def valid_target(action, target):
    if action == "restart_http":
        return target == "srv1:80"
    match = LINK_RE.fullmatch(target or "")
    if not match:
        return False
    return target == link_for_host(f"h{match.group(1)}")


def _network_anomalies(host):
    anomalies = set(host.get("anomaly_types") or []) & NETWORK_ANOMALIES
    ping = host.get("ping") or {}
    if ping.get("success") is False:
        anomalies.add("ping_failure")
    if ping.get("probe_valid") is False and ping.get("success") is not False:
        anomalies.add("invalid_ping_probe")
    return sorted(anomalies)


def build_online_evidence(observation):
    """显式复制允许字段，避免嵌套真值或 qdisc 混入决策输入。"""
    hosts = {}
    for name, host in (observation.get("hosts") or {}).items():
        if not HOST_RE.fullmatch(name):
            continue
        interface = host.get("interface") or {}
        hosts[name] = {
            "ping": {
                key: (host.get("ping") or {}).get(key)
                for key in (
                    "success",
                    "probe_valid",
                    "requested_packet_count",
                    "packets_transmitted",
                    "packets_received",
                    "packet_loss_percent",
                    "avg_rtt_ms",
                )
            },
            "http": {
                key: (host.get("http") or {}).get(key)
                for key in ("success", "http_code", "time_total_seconds")
            },
            "interface": {
                key: interface.get(key)
                for key in ("state", "operstate", "carrier")
            },
            "network_anomalies": _network_anomalies(host),
        }
    service = observation.get("service") or {}
    traffic = observation.get("traffic") or {}
    route = observation.get("route") or {}
    evidence = {
        "evidence_version": "online-v1",
        "timestamp": observation.get("timestamp"),
        "hosts": hosts,
        "service": {
            "probe_available": service.get("probe_available"),
            "process_running": service.get("process_running"),
        },
        "traffic": {"process_running": traffic.get("process_running")},
        "route": {"bad_gateway_present": route.get("bad_gateway_present")},
    }
    network_abnormal = sorted(
        name for name, host in hosts.items() if host["network_anomalies"]
    )
    http_failed = [
        name for name, host in hosts.items() if host["http"]["success"] is False
    ]
    ping_ok = [
        name for name, host in hosts.items() if host["ping"]["success"] is True
    ]
    evidence["network_abnormal_hosts"] = network_abnormal
    evidence["affected_host"] = (
        network_abnormal[0] if len(network_abnormal) == 1 else None
    )
    evidence["shared_http_failure"] = bool(
        len(hosts) >= 2 and len(http_failed) == len(hosts)
    )
    evidence["shared_http_with_network_reachability"] = bool(
        evidence["shared_http_failure"] and len(ping_ok) == len(hosts)
    )
    if len(network_abnormal) > 1:
        evidence["scope"] = "conflicting_network_evidence"
    elif network_abnormal:
        evidence["scope"] = "single_host_network"
    elif evidence["shared_http_failure"]:
        evidence["scope"] = "shared_service"
    else:
        evidence["scope"] = "no_confirmed_network_scope"
    evidence["supported_components"] = supported_components(evidence)
    return evidence


def supported_components(evidence):
    components = set()
    host_name = evidence.get("affected_host")
    host = (evidence.get("hosts") or {}).get(host_name or "")
    service = evidence.get("service") or {}
    if (
        evidence.get("shared_http_failure")
        and service.get("probe_available") is True
        and service.get("process_running") is False
    ):
        components.add("service_crash")
    if not host:
        return sorted(components)
    anomalies = set(host["network_anomalies"])
    interface = host["interface"]
    interface_down = (
        interface.get("state") == "down"
        or interface.get("operstate") == "down"
        or interface.get("carrier") in (False, 0, "0")
    )
    if interface_down and host["ping"]["success"] is False:
        components.add("link_down")
    route_fault = evidence.get("route", {}).get("bad_gateway_present") is True
    traffic_fault = evidence.get("traffic", {}).get("process_running") is True
    if not interface_down and route_fault:
        components.add("route_misconfiguration")
    if not interface_down and traffic_fault:
        components.add("bandwidth_congestion")
    # 路由和受管流量是直接状态证据；其丢包/时延症状不再重复计为故障。
    if not interface_down and not route_fault and not traffic_fault:
        if anomalies & {"packet_loss", "high_packet_loss"}:
            if host["ping"]["success"] is True:
                components.add("link_packet_loss")
        if "high_rtt" in anomalies:
            components.add("link_excessive_delay")
    return sorted(components)


def rule_candidate(evidence):
    components = list(evidence.get("supported_components") or [])
    if not components:
        return {
            "candidate_source": "deterministic_rule_online_v1",
            "diagnosis": None,
            "components": [],
            "action": None,
            "target": None,
        }
    if len(components) > 1:
        action = "composite_atomic_repair"
    else:
        action = COMPONENT_ACTIONS[components[0]]
    if action == "restart_http":
        target = "srv1:80"
    else:
        target = link_for_host(evidence.get("affected_host"))
    return {
        "candidate_source": "deterministic_rule_online_v1",
        "diagnosis": "composite" if len(components) > 1 else components[0],
        "components": components,
        "action": action,
        "target": target,
    }


def syntax_prefilter(candidate):
    """仅做沙箱白名单与格式检查，不判断候选是否符合证据。"""
    action = candidate.get("action")
    target = candidate.get("target")
    components = candidate.get("components") or []
    reasons = []
    if action not in ALLOWED_ACTIONS:
        reasons.append("action_not_in_sandbox_whitelist")
    if action in ALLOWED_ACTIONS and not valid_target(action, target):
        reasons.append("invalid_or_out_of_inventory_target")
    if any(component not in COMPONENT_ACTIONS for component in components):
        reasons.append("unknown_component")
    if action == "composite_atomic_repair" and len(components) < 2:
        reasons.append("composite_requires_two_components")
    if action != "composite_atomic_repair" and len(components) > 1:
        reasons.append("single_action_with_multiple_components")
    if action != "composite_atomic_repair" and components:
        if any(COMPONENT_ACTIONS.get(component) != action for component in components):
            reasons.append("candidate_action_component_mismatch")
    return {"allowed": not reasons, "reasons": reasons, "policy": "syntax"}


def online_prefilter(candidate, evidence):
    """只用动作前在线证据判断动作与目标是否得到支持。"""
    base = syntax_prefilter(candidate)
    reasons = list(base["reasons"])
    if evidence.get("scope") == "conflicting_network_evidence":
        reasons.append("conflicting_network_evidence")
    supported = set(evidence.get("supported_components") or [])
    components = set(candidate.get("components") or [])
    action = candidate.get("action")
    if action == "composite_atomic_repair":
        if components != supported or len(components) < 2:
            reasons.append("composite_components_not_supported_online")
    elif action in ALLOWED_ACTIONS:
        expected_components = {
            component
            for component, mapped_action in COMPONENT_ACTIONS.items()
            if mapped_action == action
        }
        if not supported & expected_components:
            reasons.append("action_not_supported_online")
        if components and not components <= supported:
            reasons.append("candidate_component_not_supported_online")
    expected_target = (
        "srv1:80"
        if action == "restart_http"
        else link_for_host(evidence.get("affected_host"))
    )
    if action in ALLOWED_ACTIONS and candidate.get("target") != expected_target:
        reasons.append("target_not_supported_online")
    return {
        "allowed": not reasons,
        "reasons": sorted(set(reasons)),
        "policy": "online",
        "supported_components": sorted(supported),
    }


def oracle_prefilter(candidate, truth):
    """真值辅助机制上限；禁止把该结果解释为可部署在线策略。"""
    base = syntax_prefilter(candidate)
    reasons = list(base["reasons"])
    if candidate.get("action") != truth.get("expected_action"):
        reasons.append("oracle_action_mismatch")
    if candidate.get("target") != truth.get("expected_target"):
        reasons.append("oracle_target_mismatch")
    if truth.get("expected_components") is not None:
        if set(candidate.get("components") or []) != set(
            truth.get("expected_components") or []
        ):
            reasons.append("oracle_components_mismatch")
    return {
        "allowed": not reasons,
        "reasons": sorted(set(reasons)),
        "policy": "oracle_mechanism_upper_bound",
    }


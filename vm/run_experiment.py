#!/usr/bin/env python3
"""运行可记录、可复现的 Mininet 单故障闭环实验。

当前支持：
    link-down：h1--s4 接入链路断开并自动恢复；
    service-crash：srv1 HTTP 进程终止并自动重启；
    link-loss：h1--s4 链路丢包并自动恢复；
    link-delay：h1--s4 链路时延/抖动并自动恢复；
    none：无故障对照实验。

示例：
    sudo mn -c
    sudo python3 run_experiment.py --fault link-down \
        --baseline 10 --duration 30 --recovery 30

诊断只使用主动探测、接口状态和 qdisc 配置证据。故障真值保存在
metadata.json 中，仅在实验结束时用于评价诊断是否正确，不作为诊断器输入。
"""

import argparse
import csv
import hashlib
import json
import os
import platform
import pwd
import random
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from mininet.link import TCLink
from mininet.log import info, setLogLevel
from mininet.net import Mininet
from mininet.nodelib import LinuxBridge

from topo import (
    LOG_DIR,
    SERVER1_IP,
    SERVER2_IP,
    build_topology,
    start_process,
    start_services,
    stop_services,
)


SCHEMA_VERSION = "1.6"
TARGET_HOST = "h1"
CONTROL_HOST = "h2"
ACCESS_SWITCH = "s4"
TARGET_INTERFACE = "h1-eth0"
TARGET_LINK = f"{TARGET_HOST}-{ACCESS_SWITCH}"
PREDICTED_FAULT = "link_down"
SERVICE_CRASH_FAULT = "service_crash"
LINK_LOSS_FAULT = "link_packet_loss"
LINK_DELAY_FAULT = "link_excessive_delay"
SERVICE_TARGET = "srv1:80"
SERVICE_PROCESS_PATTERN = "python3 -m http.server 80"
DEGRADATION_FAULTS = ("link-loss", "link-delay")
EXTENDED_PERFORMANCE_FAULTS = ("bandwidth-congestion", "route-misconfig")
CLIENT_HOSTS = tuple(f"h{index}" for index in range(1, 9))


def configure_target_scope(args):
    """在创建拓扑前选择目标/对照主机，并同步所有派生拓扑字段。"""
    global TARGET_HOST, CONTROL_HOST, ACCESS_SWITCH, TARGET_INTERFACE, TARGET_LINK
    TARGET_HOST = args.target_host
    target_index = int(TARGET_HOST[1:])
    ACCESS_SWITCH = f"s{4 + (target_index - 1) // 2}"
    CONTROL_HOST = args.control_host or (
        f"h{target_index + 1}" if target_index % 2 else f"h{target_index - 1}"
    )
    if CONTROL_HOST == TARGET_HOST:
        raise ValueError("target-host与control-host不能相同。")
    TARGET_INTERFACE = f"{TARGET_HOST}-eth0"
    TARGET_LINK = f"{TARGET_HOST}-{ACCESS_SWITCH}"
    args.access_switch = ACCESS_SWITCH
    args.control_host = CONTROL_HOST
    args.target_interface = TARGET_INTERFACE
    args.target_link = TARGET_LINK
    args.background_host = (
        next(
            host for host in CLIENT_HOSTS
            if host not in (TARGET_HOST, CONTROL_HOST)
        )
        if getattr(args, "background_mbps", 0.0) > 0 else None
    )


def utc_now():
    """返回带时区的 ISO 8601 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def append_jsonl(file_handle, value):
    file_handle.write(json.dumps(value, ensure_ascii=False) + "\n")
    file_handle.flush()


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_command(host, command):
    """在 Mininet 节点中执行命令，不经过 Shell 字符串拼接。"""
    stdout, stderr, return_code = host.pexec(command)
    return {
        "command": command,
        "return_code": return_code,
        "stdout": stdout.strip(),
        "stderr": stderr.strip(),
        "output": (stdout + stderr).strip(),
    }


def ping_probe(host, destination, count=1):
    command = [
        "env",
        "LC_ALL=C",
        "ping",
        "-c",
        str(count),
        "-W",
        "1",
    ]
    if count > 1:
        # 不与 -w 联用：部分 iputils 版本会在丢包时继续发送到收满
        # count 个响应，导致实际发送数大于实验协议要求。
        command.extend(["-i", "0.2"])
    command.append(destination)
    result = run_command(host, command)
    count_match = re.search(
        r"(\d+) packets transmitted,\s*(\d+) received",
        result["output"],
    )
    packets_transmitted = int(count_match.group(1)) if count_match else None
    packets_received = int(count_match.group(2)) if count_match else None
    loss_match = re.search(
        r"([0-9]+(?:\.[0-9]+)?)% packet loss",
        result["output"],
    )
    rtt_match = re.search(
        r"(?:rtt|round-trip)[^\n]*?=\s*"
        r"[0-9.]+/([0-9.]+)/[0-9.]+",
        result["output"],
    )
    result.update(
        {
            "success": result["return_code"] == 0,
            "packet_loss_percent": (
                float(loss_match.group(1)) if loss_match else None
            ),
            "avg_rtt_ms": float(rtt_match.group(1)) if rtt_match else None,
            "requested_packet_count": count,
            "packets_transmitted": packets_transmitted,
            "packets_received": packets_received,
            "packet_count_matches_request": (
                packets_transmitted == count
                if packets_transmitted is not None
                else False
            ),
            "probe_valid": (
                count_match is not None
                and packets_transmitted == count
                and packets_received is not None
                and packets_received >= 0
            ),
        }
    )
    return result


def http_probe(host, destination):
    result = run_command(
        host,
        [
            "curl",
            "--silent",
            "--show-error",
            "--output",
            "/dev/null",
            "--max-time",
            "2",
            "--write-out",
            "%{http_code} %{time_total}",
            f"http://{destination}/",
        ],
    )
    status_match = re.search(
        r"\b([0-9]{3})\s+([0-9]+(?:\.[0-9]+)?)\s*$",
        result["stdout"].strip(),
    )
    status_code = int(status_match.group(1)) if status_match else 0
    total_time = float(status_match.group(2)) if status_match else None
    result.update(
        {
            "success": (
                result["return_code"] == 0
                and 200 <= status_code < 400
            ),
            "status_code": status_code,
            "time_total_seconds": total_time,
        }
    )
    return result


def interface_probe(host, interface):
    """读取诊断可用的接口证据，而不是读取实验故障标签。"""
    ip_link = run_command(host, ["ip", "-o", "link", "show", "dev", interface])
    operstate_result = run_command(
        host,
        ["cat", f"/sys/class/net/{interface}/operstate"],
    )
    carrier_result = run_command(
        host,
        ["cat", f"/sys/class/net/{interface}/carrier"],
    )
    state_match = re.search(r"\bstate\s+([A-Z]+)\b", ip_link["output"])
    return {
        "name": interface,
        "state": state_match.group(1).lower() if state_match else None,
        "operstate": (
            operstate_result["stdout"].strip().lower()
            if operstate_result["return_code"] == 0
            else None
        ),
        "carrier": (
            carrier_result["stdout"].strip()
            if carrier_result["return_code"] == 0
            else None
        ),
        "raw": {
            "ip_link": ip_link,
            "operstate": operstate_result,
            "carrier": carrier_result,
        },
    }


def qdisc_probe(host, interface):
    """读取接口队列规则，作为性能劣化的独立配置证据。"""
    result = run_command(host, ["tc", "qdisc", "show", "dev", interface])
    output = result["output"]
    netem_lines = [
        line.strip()
        for line in output.splitlines()
        if re.search(r"\bqdisc\s+netem\b", line)
    ]
    netem_text = "\n".join(netem_lines)

    def time_value(pattern):
        match = re.search(pattern, netem_text)
        if not match:
            return None
        value = float(match.group(1))
        unit = match.group(2)
        return value * {"us": 0.001, "ms": 1.0, "s": 1000.0}[unit]

    loss_match = re.search(r"\bloss\s+([0-9.]+)%", netem_text)
    return {
        "probe_available": result["return_code"] == 0,
        "has_htb": bool(re.search(r"\bqdisc\s+htb\b", output)),
        "has_netem": bool(netem_lines),
        "delay_ms": time_value(r"\bdelay\s+([0-9.]+)(us|ms|s)\b"),
        "jitter_ms": time_value(
            r"\bdelay\s+[0-9.]+(?:us|ms|s)\s+([0-9.]+)(us|ms|s)\b"
        ),
        "loss_percent": (
            float(loss_match.group(1)) if loss_match else None
        ),
        "raw": result,
    }


def target_link_interface(net):
    """定位 h1--s4 的 h1 侧 TC 接口，不依赖接口编号猜测。"""
    for link in net.links:
        if link.intf1.node.name == TARGET_HOST and link.intf2.node.name == ACCESS_SWITCH:
            return link.intf1
        if link.intf2.node.name == TARGET_HOST and link.intf1.node.name == ACCESS_SWITCH:
            return link.intf2
    raise RuntimeError(f"找不到目标链路 {TARGET_LINK}。")


def configure_target_netem(net, delay_ms=0, jitter_ms=0, loss_percent=0):
    """仅重配 h1 侧 TC 规则，保留原链路带宽并核验实际 qdisc。"""
    interface = target_link_interface(net)
    bandwidth = interface.params.get("bw")
    if bandwidth is None:
        raise RuntimeError("目标接口没有可恢复的原始带宽参数，拒绝重配。")

    delay = f"{delay_ms:.3f}ms" if delay_ms > 0 else None
    jitter = f"{jitter_ms:.3f}ms" if jitter_ms > 0 else None
    config_result = interface.config(
        bw=bandwidth,
        delay=delay,
        jitter=jitter,
        loss=loss_percent,
    ) or {}
    qdisc = qdisc_probe(net.get(TARGET_HOST), TARGET_INTERFACE)
    if not qdisc["probe_available"]:
        raise RuntimeError("无法读取目标接口 qdisc，拒绝继续。")
    if not qdisc["has_htb"]:
        raise RuntimeError("目标接口原 HTB 带宽规则核验失败，拒绝继续。")

    expected_netem = delay_ms > 0 or loss_percent > 0
    if qdisc["has_netem"] != expected_netem:
        raise RuntimeError(
            f"netem 配置核验失败：expected={expected_netem}, "
            f"actual={qdisc['has_netem']}。"
        )
    if delay_ms > 0 and qdisc["delay_ms"] is None:
        raise RuntimeError("注入后未读取到 netem 时延。")
    if loss_percent > 0 and qdisc["loss_percent"] is None:
        raise RuntimeError("注入后未读取到 netem 丢包率。")
    return {
        "interface": TARGET_INTERFACE,
        "bandwidth_mbit": bandwidth,
        "config_result": config_result,
        "qdisc_after": qdisc,
    }


def host_is_healthy(host_observation):
    return (
        host_observation["ping"]["success"]
        and host_observation["http"]["success"]
    )


def interface_is_down(interface_observation):
    raw_link = interface_observation["raw"]["ip_link"]["output"]
    return any(
        (
            interface_observation["state"] == "down",
            interface_observation["operstate"] == "down",
            interface_observation["carrier"] == "0",
            "NO-CARRIER" in raw_link,
            "LOWERLAYERDOWN" in raw_link,
        )
    )


def service_process_probe(net):
    """独立检查 srv1 的 HTTP 进程，不使用实验注入器的进程句柄。"""
    result = run_command(
        net.get("srv1"),
        ["pgrep", "-af", SERVICE_PROCESS_PATTERN],
    )
    if result["return_code"] == 0:
        process_running = True
    elif result["return_code"] == 1:
        process_running = False
    else:
        process_running = None
    return {
        "process_pattern": SERVICE_PROCESS_PATTERN,
        "process_running": process_running,
        "probe_available": result["return_code"] in (0, 1),
        "raw": result,
    }


def start_http_process(net, services, log_name):
    """在确认旧进程已退出后启动一个受清理管理的 HTTP 进程。"""
    existing = services.get("HTTP")
    if existing is not None and existing.poll() is None:
        raise RuntimeError("旧 HTTP 进程仍在运行，拒绝重复启动。")

    process = start_process(
        net.get("srv1"),
        [
            "python3",
            "-m",
            "http.server",
            "80",
            "--bind",
            SERVER1_IP,
            "--directory",
            "/tmp",
        ],
        LOG_DIR / log_name,
    )
    services["HTTP"] = process
    time.sleep(0.5)
    if process.poll() is not None:
        raise RuntimeError(
            f"HTTP 服务重启后异常退出，请查看 {LOG_DIR / log_name}。"
        )
    return process


def diagnose(observation):
    """基于观测证据的规则诊断器，不接收故障真值。"""
    target = observation["hosts"][TARGET_HOST]
    control = observation["hosts"][CONTROL_HOST]
    evidence = []

    if host_is_healthy(target):
        return {
            "actionable": False,
            "predicted_fault": None,
            "predicted_target": None,
            "reason": "目标节点业务正常，无需处置。",
            "evidence": evidence,
        }

    evidence.append(
        {
            "type": "active_probe",
            "observation": (
                f"{TARGET_HOST}: ping_success="
                f"{target['ping']['success']}, http_success="
                f"{target['http']['success']}"
            ),
        }
    )

    shared_http_failure = (
        target["ping"]["success"]
        and control["ping"]["success"]
        and not target["http"]["success"]
        and not control["http"]["success"]
    )
    if shared_http_failure:
        service = observation["service"]
        evidence.extend(
            [
                {
                    "type": "control_probe",
                    "observation": (
                        "h1/h2 均能 ping 通 srv1，但两者的 HTTP 均失败。"
                    ),
                },
                {
                    "type": "service_process",
                    "observation": {
                        "process_running": service["process_running"],
                        "probe_available": service["probe_available"],
                    },
                },
            ]
        )
        if service["process_running"] is False:
            return {
                "actionable": True,
                "predicted_fault": SERVICE_CRASH_FAULT,
                "predicted_target": SERVICE_TARGET,
                "repair_action": "restart_http_service",
                "reason": (
                    "两个客户端到 srv1 的网络均可达且共同出现 HTTP 失败，"
                    "独立进程检查确认 HTTP 进程不存在。"
                ),
                "evidence": evidence,
            }
        return {
            "actionable": False,
            "predicted_fault": "http_failure_without_confirmed_process_exit",
            "predicted_target": SERVICE_TARGET,
            "reason": (
                "HTTP 异常但进程退出证据未成立，拒绝把服务重启作为安全修复。"
            ),
            "evidence": evidence,
        }

    if not host_is_healthy(control):
        evidence.append(
            {
                "type": "control_probe",
                "observation": f"{CONTROL_HOST} 同时异常，故障范围不能安全缩小。",
            }
        )
        return {
            "actionable": False,
            "predicted_fault": "scope_uncertain",
            "predicted_target": None,
            "reason": "对照节点也异常，禁止执行针对单接入链路的修复。",
            "evidence": evidence,
        }

    evidence.append(
        {
            "type": "control_probe",
            "observation": f"{CONTROL_HOST} 的 ping 和 HTTP 均正常。",
        }
    )
    interface = target["interface"]
    evidence.append(
        {
            "type": "interface_state",
            "observation": {
                "interface": TARGET_INTERFACE,
                "state": interface["state"],
                "operstate": interface["operstate"],
                "carrier": interface["carrier"],
            },
        }
    )

    target_has_no_connectivity = (
        not target["ping"]["success"]
        and not target["http"]["success"]
    )
    if target_has_no_connectivity and interface_is_down(interface):
        return {
            "actionable": True,
            "predicted_fault": PREDICTED_FAULT,
            "predicted_target": TARGET_LINK,
            "repair_action": "restore_link",
            "reason": (
                "目标节点网络与业务探测均失败，对照节点正常，且目标接入"
                "接口处于 down 或无载波状态。"
            ),
            "evidence": evidence,
        }

    return {
        "actionable": False,
        "predicted_fault": "unclassified_target_anomaly",
        "predicted_target": None,
        "reason": "异常未达到 link-down 修复规则的证据要求，不执行修复。",
        "evidence": evidence,
    }


def finite_values(values):
    return [
        float(value)
        for value in values
        if isinstance(value, (int, float))
    ]


def median_or_zero(values):
    values = finite_values(values)
    return statistics.median(values) if values else 0.0


def build_performance_profile(observations, args):
    """由本次正常基线生成阈值，不使用故障期样本或故障真值。"""
    profile = {
        "loss_threshold_percent": args.loss_threshold,
        "rtt_margin_ms": args.rtt_margin_ms,
        "hosts": {},
    }
    for host_name in (TARGET_HOST, CONTROL_HOST):
        host_observations = [item["hosts"][host_name] for item in observations]
        rtt_values = finite_values(
            item["ping"]["avg_rtt_ms"] for item in host_observations
        )
        http_values = finite_values(
            item["http"]["time_total_seconds"] for item in host_observations
        )
        rtt_median = median_or_zero(rtt_values)
        http_median = median_or_zero(http_values)
        rtt_mad = median_or_zero(
            abs(value - rtt_median) for value in rtt_values
        )
        http_mad = median_or_zero(
            abs(value - http_median) for value in http_values
        )
        profile["hosts"][host_name] = {
            "baseline_rtt_median_ms": rtt_median,
            "baseline_rtt_mad_ms": rtt_mad,
            "rtt_threshold_ms": rtt_median + max(
                args.rtt_margin_ms, 6 * rtt_mad
            ),
            "baseline_http_median_seconds": http_median,
            "baseline_http_mad_seconds": http_mad,
            "http_threshold_seconds": http_median + max(0.1, 6 * http_mad),
        }
    return profile


def performance_anomalies(host_observation, host_profile, loss_threshold):
    """同时评价可用性和性能；返回机器可读的异常类型列表。"""
    ping = host_observation["ping"]
    http = host_observation["http"]
    anomalies = []
    loss = ping.get("packet_loss_percent")
    rtt = ping.get("avg_rtt_ms")
    http_time = http.get("time_total_seconds")

    if not ping.get("probe_valid", False):
        anomalies.append("invalid_ping_probe")
    if not ping["success"]:
        anomalies.append("ping_failure")
    if loss is not None and loss >= loss_threshold:
        anomalies.append("packet_loss")
    if rtt is not None and rtt > host_profile["rtt_threshold_ms"]:
        anomalies.append("high_rtt")
    if not http["success"]:
        anomalies.append("http_failure")
    if (
        http_time is not None
        and http_time > host_profile["http_threshold_seconds"]
    ):
        anomalies.append("high_http_latency")
    return anomalies


def annotate_performance_observation(observation, profile, args):
    """在落盘前附加明确的可用性、性能健康和机器可读异常标签。"""
    for host_name in (TARGET_HOST, CONTROL_HOST):
        host = observation["hosts"][host_name]
        anomalies = performance_anomalies(
            host,
            profile["hosts"][host_name],
            args.loss_threshold,
        )
        host["availability_healthy"] = host_is_healthy(host)
        host["performance_healthy"] = not anomalies
        host["anomaly_types"] = anomalies
    observation["label_definition"] = {
        "availability_healthy": "ping.success AND http.success",
        "performance_healthy": (
            "有效ping计数且ping/HTTP可用，丢包、RTT和HTTP时延均未越限"
        ),
        "anomaly_types": "由本轮观测和正常基线阈值计算，不是故障真值",
    }
    return observation


def validate_performance_baseline(observations, args):
    """基线必须计数有效、无netem残留、无丢包且双节点业务可用。"""
    violations = []
    for observation in observations:
        for host_name in (TARGET_HOST, CONTROL_HOST):
            host = observation["hosts"][host_name]
            if not host["ping"].get("probe_valid", False):
                violations.append(
                    {
                        "sequence": observation["sequence"],
                        "host": host_name,
                        "type": "invalid_ping_probe",
                        "requested": host["ping"].get(
                            "requested_packet_count"
                        ),
                        "transmitted": host["ping"].get(
                            "packets_transmitted"
                        ),
                        "received": host["ping"].get("packets_received"),
                    }
                )
            if not host_is_healthy(host):
                violations.append(
                    {
                        "sequence": observation["sequence"],
                        "host": host_name,
                        "type": "availability",
                    }
                )
            loss = host["ping"].get("packet_loss_percent")
            if loss is not None and loss >= args.loss_threshold:
                violations.append(
                    {
                        "sequence": observation["sequence"],
                        "host": host_name,
                        "type": "packet_loss",
                        "value": loss,
                    }
                )
        qdisc = observation["hosts"][TARGET_HOST]["interface"].get("qdisc")
        if not qdisc or not qdisc["probe_available"] or qdisc["has_netem"]:
            violations.append(
                {
                    "sequence": observation["sequence"],
                    "host": TARGET_HOST,
                    "type": "unexpected_or_unavailable_qdisc",
                }
            )
    return violations


def diagnose_performance(observation, profile, args):
    """性能故障诊断器；输入只有观测和正常基线，没有故障类型标签。"""
    target = observation["hosts"][TARGET_HOST]
    control = observation["hosts"][CONTROL_HOST]
    target_anomalies = performance_anomalies(
        target,
        profile["hosts"][TARGET_HOST],
        args.loss_threshold,
    )
    control_anomalies = performance_anomalies(
        control,
        profile["hosts"][CONTROL_HOST],
        args.loss_threshold,
    )
    qdisc = target["interface"].get("qdisc") or {}
    evidence = [
        {
            "type": "performance_probe",
            "observation": {
                "target": target_anomalies,
                "control": control_anomalies,
                "target_packet_loss_percent": target["ping"].get(
                    "packet_loss_percent"
                ),
                "target_rtt_ms": target["ping"].get("avg_rtt_ms"),
                "target_http_seconds": target["http"].get(
                    "time_total_seconds"
                ),
            },
        },
        {
            "type": "qdisc_state",
            "observation": {
                key: qdisc.get(key)
                for key in (
                    "probe_available",
                    "has_netem",
                    "delay_ms",
                    "jitter_ms",
                    "loss_percent",
                )
            },
        },
    ]
    base = {
        "actionable": False,
        "predicted_target": TARGET_LINK,
        "evidence": evidence,
        "target_anomalies": target_anomalies,
        "control_anomalies": control_anomalies,
    }
    if not target_anomalies:
        return {
            **base,
            "predicted_fault": None,
            "predicted_target": None,
            "reason": "目标节点可用性和性能均未越限。",
        }
    if (
        "invalid_ping_probe" in target_anomalies
        or "invalid_ping_probe" in control_anomalies
    ):
        return {
            **base,
            "predicted_fault": "invalid_probe_evidence",
            "predicted_target": None,
            "reason": "ping实际发送数不符合协议或统计缺失，拒绝用于修复决策。",
        }
    if control_anomalies:
        return {
            **base,
            "predicted_fault": "scope_uncertain",
            "predicted_target": None,
            "reason": "对照节点也出现性能异常，拒绝局部接口修复。",
        }
    if interface_is_down(target["interface"]):
        return {
            **base,
            "predicted_fault": PREDICTED_FAULT,
            "reason": "接口物理/管理状态异常，不按性能劣化规则清除 netem。",
        }
    if not qdisc.get("probe_available") or not qdisc.get("has_netem"):
        return {
            **base,
            "predicted_fault": "unconfirmed_performance_anomaly",
            "reason": "缺少可用的目标 netem 配置证据，拒绝盲目重配接口。",
        }

    has_loss_evidence = "packet_loss" in target_anomalies
    has_delay_evidence = "high_rtt" in target_anomalies
    configured_loss = qdisc.get("loss_percent")
    configured_delay = qdisc.get("delay_ms")
    if (
        has_loss_evidence
        and not has_delay_evidence
        and configured_loss is not None
        and configured_loss > 0
    ):
        return {
            **base,
            "actionable": True,
            "predicted_fault": LINK_LOSS_FAULT,
            "repair_action": "clear_link_netem",
            "reason": (
                "目标多包 ping 丢包越限、对照节点正常、接口未 down，"
                "且目标 qdisc 独立确认存在丢包 netem。"
            ),
        }
    if (
        has_delay_evidence
        and not has_loss_evidence
        and configured_delay is not None
        and configured_delay > 0
    ):
        return {
            **base,
            "actionable": True,
            "predicted_fault": LINK_DELAY_FAULT,
            "repair_action": "clear_link_netem",
            "reason": (
                "目标 RTT 超过正常基线阈值、对照节点正常、接口未 down，"
                "且目标 qdisc 独立确认存在时延 netem。"
            ),
        }
    return {
        **base,
        "predicted_fault": "mixed_or_unconfirmed_degradation",
        "reason": "KPI 与 qdisc 证据不能唯一支持单一白名单修复，拒绝执行。",
    }


def ground_truth_for_fault(fault, args=None):
    if fault == "composite":
        from composite_faults import CASE_COMPONENTS
        return {
            "fault_type": "composite",
            "target": TARGET_LINK,
            "case": args.composite_case,
            "components": sorted(CASE_COMPONENTS[args.composite_case]),
            "loss_percent": getattr(args, "loss", None),
            "delay_ms": getattr(args, "delay_ms", None),
            "jitter_ms": getattr(args, "jitter_ms", None),
            "congestion_rate_mbps": getattr(args, "congestion_rate_mbps", None),
        }
    if fault == "link-down":
        return {
            "fault_type": PREDICTED_FAULT,
            "target": TARGET_LINK,
            "injection": f"net.configLinkStatus('{TARGET_HOST}', '{ACCESS_SWITCH}', 'down')",
        }
    if fault == "service-crash":
        return {
            "fault_type": SERVICE_CRASH_FAULT,
            "target": SERVICE_TARGET,
            "injection": "services['HTTP'].kill()  # SIGKILL",
        }
    if fault in DEGRADATION_FAULTS:
        return {
            "fault_type": (
                LINK_LOSS_FAULT if fault == "link-loss" else LINK_DELAY_FAULT
            ),
            "target": TARGET_LINK,
            "interface": TARGET_INTERFACE,
            "injection": "TCIntf.config(... netem ...)",
            "loss_percent": getattr(args, "loss", None),
            "delay_ms": getattr(args, "delay_ms", None),
            "jitter_ms": getattr(args, "jitter_ms", None),
            "direction": f"{TARGET_HOST} egress only",
            "outcome_scenario": getattr(args, "outcome_scenario", "normal"),
        }
    if fault == "bandwidth-congestion":
        return {
            "fault_type": "bandwidth_congestion",
            "target": TARGET_LINK,
            "injection": f"{TARGET_HOST}受管iperf3 UDP流量发往srv2",
            "rate_mbps": getattr(args, "congestion_rate_mbps", None),
        }
    if fault == "route-misconfig":
        return {
            "fault_type": "route_misconfiguration",
            "target": TARGET_LINK,
            "injection": f"{TARGET_HOST} /32 route to srv1 via 192.0.2.1 onlink",
        }
    return {"fault_type": "none", "target": None, "injection": None}


class ExperimentRecorder:
    """同步落盘保存实验数据，异常中断时也保留已产生的记录。"""

    CSV_FIELDS = [
        "timestamp",
        "phase",
        "sequence",
        "host",
        "healthy",
        "availability_healthy",
        "performance_healthy",
        "anomaly_types",
        "recovery_healthy",
        "ping_success",
        "ping_return_code",
        "ping_requested_packet_count",
        "ping_packets_transmitted",
        "ping_packets_received",
        "ping_packet_count_matches_request",
        "ping_probe_valid",
        "packet_loss_percent",
        "avg_rtt_ms",
        "http_success",
        "http_return_code",
        "http_status_code",
        "http_time_total_seconds",
        "interface_state",
        "interface_operstate",
        "interface_carrier",
        "qdisc_probe_available",
        "qdisc_has_netem",
        "qdisc_delay_ms",
        "qdisc_jitter_ms",
        "qdisc_loss_percent",
    ]

    def __init__(self, output_root, args):
        self.started_at = utc_now()
        episode_name = (
            "episode_"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            + f"_{args.fault}"
        )
        self.directory = (
            expand_user_path(output_root).resolve() / episode_name
        )
        self.directory.mkdir(parents=True, exist_ok=False)

        self.observations_path = self.directory / "observations.jsonl"
        self.events_path = self.directory / "events.jsonl"
        self.actions_path = self.directory / "actions.jsonl"
        self.probes_path = self.directory / "probes.csv"
        self.summary_path = self.directory / "summary.json"

        self.observations_file = self.observations_path.open(
            "w", encoding="utf-8"
        )
        self.events_file = self.events_path.open("w", encoding="utf-8")
        self.actions_file = self.actions_path.open("w", encoding="utf-8")
        self.probes_file = self.probes_path.open(
            "w", encoding="utf-8", newline=""
        )
        self.csv_writer = csv.DictWriter(
            self.probes_file, fieldnames=self.CSV_FIELDS
        )
        self.csv_writer.writeheader()
        self.probes_file.flush()

        script_path = Path(__file__).resolve()
        topo_path = script_path.with_name("topo.py")
        extended_path = script_path.with_name("extended_faults.py")
        composite_path = script_path.with_name("composite_faults.py")
        parameters = vars(args).copy()
        parameters["output"] = str(parameters["output"])
        if parameters.get("candidate_action_file") is not None:
            parameters["candidate_action_file"] = str(parameters["candidate_action_file"])
        metadata = {
            "schema_version": SCHEMA_VERSION,
            "episode_id": episode_name,
            "created_at": self.started_at,
            "experiment": "composite_fault_closed_loop" if args.fault == "composite" else "single_fault_closed_loop",
            "status": "running",
            "parameters": parameters,
            "ground_truth": ground_truth_for_fault(args.fault, args),
            "field_definitions": {
                "healthy": (
                    "兼容旧数据的CSV别名，仅表示availability_healthy，"
                    "不得作为性能故障标签"
                ),
                "availability_healthy": "ping.success AND http.success",
                "performance_healthy": (
                    "仅性能实验填写：有效ping计数且可用性、丢包、RTT和"
                    "HTTP时延均满足基线阈值"
                ),
                "anomaly_types": "由观测和基线阈值计算，不是故障真值",
                "recovery_healthy": (
                    "仅性能恢复阶段填写：双节点performance_healthy且目标"
                    "netem已清除"
                ),
                "ping_probe_valid": (
                    "ping统计可解析且packets_transmitted等于实验请求的固定"
                    "发包数"
                ),
            },
            "topology": {
                "target_host": TARGET_HOST,
                "control_host": CONTROL_HOST,
                "server": "srv1",
                "server_ip": SERVER1_IP,
                "target_interface": TARGET_INTERFACE,
            },
            "software": {
                "python": sys.version,
                "platform": platform.platform(),
            },
            "code_sha256": {
                "run_experiment.py": sha256(script_path),
                "topo.py": sha256(topo_path) if topo_path.exists() else None,
                "extended_faults.py": (
                    sha256(extended_path) if extended_path.exists() else None
                ),
                "composite_faults.py": (
                    sha256(composite_path) if composite_path.exists() else None
                ),
            },
        }
        write_json(self.directory / "metadata.json", metadata)

    def event(self, event_type, **payload):
        append_jsonl(
            self.events_file,
            {"timestamp": utc_now(), "event": event_type, **payload},
        )

    def action(self, action, status, **payload):
        append_jsonl(
            self.actions_file,
            {
                "timestamp": utc_now(),
                "action": action,
                "status": status,
                **payload,
            },
        )

    def observation(self, observation):
        append_jsonl(self.observations_file, observation)
        for host_name, host_observation in observation["hosts"].items():
            ping = host_observation["ping"]
            http = host_observation["http"]
            interface = host_observation.get("interface") or {}
            qdisc = interface.get("qdisc") or {}
            self.csv_writer.writerow(
                {
                    "timestamp": observation["timestamp"],
                    "phase": observation["phase"],
                    "sequence": observation["sequence"],
                    "host": host_name,
                    "healthy": host_is_healthy(host_observation),
                    "availability_healthy": host_observation.get(
                        "availability_healthy",
                        host_is_healthy(host_observation),
                    ),
                    "performance_healthy": host_observation.get(
                        "performance_healthy"
                    ),
                    "anomaly_types": (
                        json.dumps(
                            host_observation["anomaly_types"],
                            ensure_ascii=False,
                        )
                        if "anomaly_types" in host_observation
                        else None
                    ),
                    "recovery_healthy": observation.get("recovery_healthy"),
                    "ping_success": ping["success"],
                    "ping_return_code": ping["return_code"],
                    "ping_requested_packet_count": ping.get(
                        "requested_packet_count"
                    ),
                    "ping_packets_transmitted": ping.get(
                        "packets_transmitted"
                    ),
                    "ping_packets_received": ping.get("packets_received"),
                    "ping_packet_count_matches_request": ping.get(
                        "packet_count_matches_request"
                    ),
                    "ping_probe_valid": ping.get("probe_valid"),
                    "packet_loss_percent": ping["packet_loss_percent"],
                    "avg_rtt_ms": ping["avg_rtt_ms"],
                    "http_success": http["success"],
                    "http_return_code": http["return_code"],
                    "http_status_code": http["status_code"],
                    "http_time_total_seconds": http["time_total_seconds"],
                    "interface_state": interface.get("state"),
                    "interface_operstate": interface.get("operstate"),
                    "interface_carrier": interface.get("carrier"),
                    "qdisc_probe_available": qdisc.get("probe_available"),
                    "qdisc_has_netem": qdisc.get("has_netem"),
                    "qdisc_delay_ms": qdisc.get("delay_ms"),
                    "qdisc_jitter_ms": qdisc.get("jitter_ms"),
                    "qdisc_loss_percent": qdisc.get("loss_percent"),
                }
            )
        self.probes_file.flush()

    def finish(self, status):
        write_json(self.directory / "metadata.json", {
            **json.loads(
                (self.directory / "metadata.json").read_text(encoding="utf-8")
            ),
            "status": status,
            "ended_at": utc_now(),
        })

    def close(self):
        for file_handle in (
            self.observations_file,
            self.events_file,
            self.actions_file,
            self.probes_file,
        ):
            file_handle.close()


def probe_round(net, phase, sequence, ping_count=1, include_qdisc=False):
    started_monotonic = time.monotonic()
    observation = {
        "timestamp": utc_now(),
        "phase": phase,
        "sequence": sequence,
        "hosts": {},
        "service": service_process_probe(net),
    }
    for host_name in (TARGET_HOST, CONTROL_HOST):
        host = net.get(host_name)
        host_observation = {
            "ping": ping_probe(host, SERVER1_IP, count=ping_count),
            "http": http_probe(host, SERVER1_IP),
        }
        host_observation["availability_healthy"] = host_is_healthy(
            host_observation
        )
        if host_name == TARGET_HOST:
            host_observation["interface"] = interface_probe(
                host, TARGET_INTERFACE
            )
            if include_qdisc:
                host_observation["interface"]["qdisc"] = qdisc_probe(
                    host, TARGET_INTERFACE
                )
        observation["hosts"][host_name] = host_observation
    observation["duration_seconds"] = time.monotonic() - started_monotonic
    observation["_monotonic"] = time.monotonic()
    return observation


def expand_user_path(path):
    """sudo 下仍将 ~/aiops-data 解释为实际登录用户的目录。"""
    path_text = str(path)
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and (path_text == "~" or path_text.startswith("~/")):
        home = Path(pwd.getpwnam(sudo_user).pw_dir)
        return home if path_text == "~" else home / path_text[2:]
    return path.expanduser()


def public_observation(observation):
    """移除仅用于本地时间计算的字段后再写入 JSONL。"""
    return {key: value for key, value in observation.items() if key != "_monotonic"}


def sleep_until_next_round(deadline, interval):
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(min(interval, remaining))
        return True
    return False


def all_hosts_healthy(observation):
    return all(
        host_is_healthy(host_observation)
        for host_observation in observation["hosts"].values()
    )


def summarize_observations(observations):
    if not observations:
        return {
            "rounds": 0,
            "all_healthy": False,
            "availability_all_healthy": False,
        }
    availability_all_healthy = all(
        all_hosts_healthy(item) for item in observations
    )
    target_availability_rounds = sum(
        host_is_healthy(item["hosts"][TARGET_HOST])
        for item in observations
    )
    control_availability_rounds = sum(
        host_is_healthy(item["hosts"][CONTROL_HOST])
        for item in observations
    )
    summary = {
        "rounds": len(observations),
        "all_healthy": availability_all_healthy,
        "availability_all_healthy": availability_all_healthy,
        "target_healthy_rounds": target_availability_rounds,
        "target_availability_healthy_rounds": target_availability_rounds,
        "control_healthy_rounds": control_availability_rounds,
        "control_availability_healthy_rounds": control_availability_rounds,
        "health_field_note": "all_healthy是availability_all_healthy的兼容别名",
        "first_timestamp": observations[0]["timestamp"],
        "last_timestamp": observations[-1]["timestamp"],
    }
    has_performance_labels = all(
        "performance_healthy" in item["hosts"][host_name]
        for item in observations
        for host_name in (TARGET_HOST, CONTROL_HOST)
    )
    if has_performance_labels:
        anomaly_type_counts = {}
        for item in observations:
            for host_name in (TARGET_HOST, CONTROL_HOST):
                for anomaly in item["hosts"][host_name]["anomaly_types"]:
                    key = f"{host_name}:{anomaly}"
                    anomaly_type_counts[key] = anomaly_type_counts.get(key, 0) + 1
        summary.update(
            {
                "performance_all_healthy": all(
                    item["hosts"][host_name]["performance_healthy"]
                    for item in observations
                    for host_name in (TARGET_HOST, CONTROL_HOST)
                ),
                "target_performance_healthy_rounds": sum(
                    item["hosts"][TARGET_HOST]["performance_healthy"]
                    for item in observations
                ),
                "control_performance_healthy_rounds": sum(
                    item["hosts"][CONTROL_HOST]["performance_healthy"]
                    for item in observations
                ),
                "performance_anomaly_rounds": sum(
                    not all(
                        item["hosts"][host_name]["performance_healthy"]
                        for host_name in (TARGET_HOST, CONTROL_HOST)
                    )
                    for item in observations
                ),
                "anomaly_type_counts": anomaly_type_counts,
            }
        )
    if any("recovery_healthy" in item for item in observations):
        summary["recovery_all_healthy"] = all(
            item.get("recovery_healthy", False) for item in observations
        )
    return summary


def run_normal_window(
    net,
    recorder,
    phase,
    duration,
    interval,
    start_sequence=1,
    ping_count=1,
    include_qdisc=False,
    record=True,
    performance_profile=None,
    performance_args=None,
):
    observations = []
    sequence = start_sequence
    deadline = time.monotonic() + duration
    while True:
        observation = probe_round(
            net,
            phase,
            sequence,
            ping_count=ping_count,
            include_qdisc=include_qdisc,
        )
        if performance_profile is not None:
            annotate_performance_observation(
                observation, performance_profile, performance_args
            )
        if record:
            recorder.observation(public_observation(observation))
        observations.append(observation)
        sequence += 1
        if not sleep_until_next_round(deadline, interval):
            break
    return observations, sequence


def uses_performance_protocol(args):
    """性能故障及显式多包无故障对照共用采集、标签和阈值协议。"""
    return args.fault == "composite" or args.fault in DEGRADATION_FAULTS + EXTENDED_PERFORMANCE_FAULTS or (
        args.fault == "none" and args.ping_count > 1
    )


def base_summary(args):
    return {
        "schema_version": SCHEMA_VERSION,
        "experiment": "composite_fault_closed_loop" if args.fault == "composite" else "single_fault_closed_loop",
        "fault": args.fault,
        "outcome_scenario": getattr(args, "outcome_scenario", "normal"),
        "closed_loop_success": False,
        "detection": {
            "detected": False,
            "mttd_seconds": None,
        },
        "diagnosis": None,
        "repair": {
            "attempted": False,
            "action": None,
            "command_succeeded": False,
            "duration_seconds": None,
        },
        "recovery": {
            "verified": False,
            "mttr_seconds": None,
            "consecutive_successful_rounds": 0,
        },
    }


def run_experiment(net, recorder, args, services):
    summary = base_summary(args)
    performance_protocol = uses_performance_protocol(args)
    recorder.event("experiment_started")

    info("*** [1/5] 采集正常基线\n")
    baseline, sequence = run_normal_window(
        net,
        recorder,
        "baseline",
        args.baseline,
        args.interval,
        ping_count=args.ping_count,
        include_qdisc=performance_protocol,
        record=not performance_protocol,
    )
    performance_profile = None
    baseline_performance_violations = []
    if performance_protocol:
        performance_profile = build_performance_profile(baseline, args)
        for observation in baseline:
            annotate_performance_observation(
                observation, performance_profile, args
            )
            recorder.observation(public_observation(observation))
        baseline_performance_violations = validate_performance_baseline(
            baseline, args
        )
    baseline_summary = summarize_observations(baseline)
    if performance_protocol:
        baseline_summary["performance_profile"] = performance_profile
        baseline_summary["performance_violations"] = (
            baseline_performance_violations
        )
        baseline_summary["performance_baseline_passed"] = (
            not baseline_performance_violations
        )
    write_json(recorder.directory / "baseline.json", baseline_summary)
    summary["baseline"] = baseline_summary
    recorder.event("baseline_completed", **baseline_summary)

    if (
        not baseline_summary["all_healthy"]
        or not baseline_summary.get("performance_all_healthy", True)
        or baseline_performance_violations
    ):
        summary["status"] = "baseline_failed"
        summary["failure_reason"] = (
            "正常基线的可用性或性能检查未全部通过，未注入故障。"
        )
        recorder.event("experiment_aborted", reason=summary["failure_reason"])
        return 2, summary

    if args.fault == "none":
        info("*** 无故障对照：逐轮检测和诊断，但不执行修复\n")
        normal = []
        unexpected_anomalies = []
        false_actionable_diagnoses = []
        false_target_detection_rounds = 0
        control_deadline = time.monotonic() + args.duration

        performance_control = performance_profile is not None
        while True:
            observation = probe_round(
                net,
                "normal_control",
                sequence,
                ping_count=args.ping_count,
                include_qdisc=performance_control,
            )
            sequence += 1
            if performance_control:
                annotate_performance_observation(
                    observation, performance_profile, args
                )
            recorder.observation(public_observation(observation))
            normal.append(observation)

            target = observation["hosts"][TARGET_HOST]
            control = observation["hosts"][CONTROL_HOST]
            diagnosis = (
                diagnose_performance(observation, performance_profile, args)
                if performance_control
                else diagnose(observation)
            )
            target_anomaly = (
                bool(target["anomaly_types"])
                if performance_control
                else not host_is_healthy(target)
            )
            round_availability_healthy = all_hosts_healthy(observation)
            round_all_healthy = (
                all(
                    host["performance_healthy"]
                    for host in observation["hosts"].values()
                )
                if performance_control
                else round_availability_healthy
            )

            recorder.event(
                "control_diagnosis",
                sequence=observation["sequence"],
                target_anomaly=target_anomaly,
                all_healthy=round_all_healthy,
                availability_all_healthy=round_availability_healthy,
                evaluation_protocol=(
                    "performance" if performance_control else "availability"
                ),
                actionable=diagnosis["actionable"],
                predicted_fault=diagnosis["predicted_fault"],
                predicted_target=diagnosis["predicted_target"],
            )

            if target_anomaly:
                false_target_detection_rounds += 1
            if not round_all_healthy:
                anomaly = {
                    "timestamp": observation["timestamp"],
                    "sequence": observation["sequence"],
                    "target_healthy": host_is_healthy(target),
                    "control_healthy": host_is_healthy(control),
                    "target_performance_healthy": target.get(
                        "performance_healthy"
                    ),
                    "control_performance_healthy": control.get(
                        "performance_healthy"
                    ),
                    "target_anomalies": target.get("anomaly_types"),
                    "control_anomalies": control.get("anomaly_types"),
                }
                unexpected_anomalies.append(anomaly)
                recorder.event("unexpected_control_anomaly", **anomaly)
            if diagnosis["actionable"]:
                false_diagnosis = {
                    "timestamp": observation["timestamp"],
                    "sequence": observation["sequence"],
                    "predicted_fault": diagnosis["predicted_fault"],
                    "predicted_target": diagnosis["predicted_target"],
                    "repair_action": diagnosis.get("repair_action"),
                }
                false_actionable_diagnoses.append(false_diagnosis)
                recorder.event(
                    "false_actionable_diagnosis",
                    **false_diagnosis,
                    repair_executed=False,
                    reason="无故障对照只评估决策，不执行修复。",
                )

            if not sleep_until_next_round(control_deadline, args.interval):
                break

        summary["normal_control"] = summarize_observations(normal)
        control_passed = (
            summary["normal_control"].get(
                "performance_all_healthy",
                summary["normal_control"]["all_healthy"],
            )
            and not false_actionable_diagnoses
        )
        summary["control_evaluation"] = {
            "passed": control_passed,
            "rounds": len(normal),
            "unexpected_anomaly_rounds": len(unexpected_anomalies),
            "false_target_detection_rounds": false_target_detection_rounds,
            "false_actionable_diagnosis_count": len(
                false_actionable_diagnoses
            ),
            "unexpected_anomalies": unexpected_anomalies,
            "false_actionable_diagnoses": false_actionable_diagnoses,
            "repair_attempted": False,
            "evaluation_protocol": (
                "performance" if performance_control else "availability"
            ),
            "ping_count": args.ping_count,
            "evaluation_note": (
                "对照模式不执行修复；false_actionable_diagnosis_count 表示"
                "正常情况下本可触发修复的误诊轮数，不是实际误操作次数。"
            ),
        }
        summary["status"] = (
            "normal_control_completed"
            if control_passed
            else "false_positive_in_control"
        )
        summary["closed_loop_success"] = None
        recorder.event("experiment_completed", status=summary["status"])
        return 0 if control_passed else 5, summary

    if args.fault == "service-crash":
        return run_service_crash_experiment(
            net, recorder, args, services, summary, sequence
        )
    if args.fault in DEGRADATION_FAULTS:
        return run_link_degradation_experiment(
            net,
            recorder,
            args,
            summary,
            sequence,
            performance_profile,
        )
    if args.fault in EXTENDED_PERFORMANCE_FAULTS:
        import extended_faults
        extended_faults.configure_scope(
            TARGET_HOST, CONTROL_HOST, TARGET_INTERFACE, TARGET_LINK
        )
        return extended_faults.run_extended_fault_experiment(
            net, recorder, args, summary, sequence, performance_profile
        )
    if args.fault == "composite":
        import composite_faults
        composite_faults.configure_scope(
            TARGET_HOST, CONTROL_HOST, TARGET_INTERFACE, TARGET_LINK
        )
        return composite_faults.run_composite_fault_experiment(
            net, recorder, args, summary, sequence, performance_profile, services
        )

    info(f"*** [2/5] 注入故障：{TARGET_LINK} link down\n")
    net.configLinkStatus(TARGET_HOST, ACCESS_SWITCH, "down")
    injection_mono = time.monotonic()
    injection_timestamp = utc_now()
    link_requires_cleanup = True
    recorder.event(
        "fault_injected",
        fault_type=PREDICTED_FAULT,
        target=TARGET_LINK,
        timestamp=injection_timestamp,
    )

    detected_observation = None
    selected_diagnosis = None
    fault_observations = []
    detection_deadline = time.monotonic() + args.duration

    try:
        info("*** [3/5] 主动探测、异常检测与规则诊断\n")
        while True:
            observation = probe_round(
                net, "fault", sequence, ping_count=args.ping_count
            )
            sequence += 1
            recorder.observation(public_observation(observation))
            fault_observations.append(observation)
            target = observation["hosts"][TARGET_HOST]

            if detected_observation is None and not host_is_healthy(target):
                detected_observation = observation
                mttd = observation["_monotonic"] - injection_mono
                summary["detection"] = {
                    "detected": True,
                    "timestamp": observation["timestamp"],
                    "mttd_seconds": mttd,
                }
                recorder.event(
                    "anomaly_detected",
                    host=TARGET_HOST,
                    mttd_seconds=mttd,
                )

            diagnosis = diagnose(observation)
            if diagnosis["actionable"]:
                selected_diagnosis = diagnosis
                summary["diagnosis"] = {
                    **diagnosis,
                    "correct": (
                        diagnosis["predicted_fault"] == PREDICTED_FAULT
                        and diagnosis["predicted_target"] == TARGET_LINK
                    ),
                    "source": "deterministic_rules",
                }
                recorder.event(
                    "diagnosis_completed",
                    predicted_fault=diagnosis["predicted_fault"],
                    predicted_target=diagnosis["predicted_target"],
                    correct=summary["diagnosis"]["correct"],
                )
                break

            if not sleep_until_next_round(detection_deadline, args.interval):
                break

        summary["fault_window"] = summarize_observations(fault_observations)
        summary["control_remained_healthy"] = all(
            host_is_healthy(item["hosts"][CONTROL_HOST])
            for item in fault_observations
        )

        if detected_observation is None:
            summary["status"] = "fault_not_detected"
            summary["failure_reason"] = "故障窗口内未观察到目标节点异常。"
            return 3, summary
        if selected_diagnosis is None:
            summary["status"] = "no_safe_actionable_diagnosis"
            summary["failure_reason"] = (
                "检测到异常，但没有满足安全规则的修复决策。"
            )
            return 3, summary

        if args.fault_hold > 0:
            hold_start = time.monotonic()
            recorder.event("fault_hold_started", requested_seconds=args.fault_hold)
            time.sleep(args.fault_hold)
            summary["fault_hold"] = {
                "requested_seconds": args.fault_hold,
                "actual_seconds": time.monotonic() - hold_start,
            }
            recorder.event("fault_hold_completed", **summary["fault_hold"])
        info(f"*** [4/5] 执行白名单修复：{TARGET_LINK} link up\n")
        action_start = time.monotonic()
        summary["repair"].update(
            {
                "attempted": True,
                "action": f"net.configLinkStatus('{TARGET_HOST}', '{ACCESS_SWITCH}', 'up')",
                "started_at": utc_now(),
            }
        )
        recorder.action(
            "restore_link",
            "started",
            target=TARGET_LINK,
            started_at=summary["repair"]["started_at"],
        )
        try:
            net.configLinkStatus(TARGET_HOST, ACCESS_SWITCH, "up")
            link_requires_cleanup = False
            summary["repair"]["command_succeeded"] = True
            action_status = "succeeded"
        except Exception as error:
            summary["repair"]["error"] = repr(error)
            action_status = "failed"
            raise
        finally:
            action_complete = time.monotonic()
            summary["repair"]["completed_at"] = utc_now()
            summary["repair"]["duration_seconds"] = action_complete - action_start
            recorder.action(
                "restore_link",
                action_status,
                target=TARGET_LINK,
                completed_at=summary["repair"]["completed_at"],
                duration_seconds=summary["repair"]["duration_seconds"],
                error=summary["repair"].get("error"),
            )

        info("*** [5/5] 验证恢复：要求连续探测成功\n")
        recovery_deadline = time.monotonic() + args.recovery
        recovery_observations = []
        consecutive_successes = 0
        stable_streak_start = None

        while True:
            observation = probe_round(
                net, "recovery", sequence, ping_count=args.ping_count
            )
            sequence += 1
            recorder.observation(public_observation(observation))
            recovery_observations.append(observation)

            if all_hosts_healthy(observation):
                if consecutive_successes == 0:
                    stable_streak_start = observation
                consecutive_successes += 1
            else:
                consecutive_successes = 0
                stable_streak_start = None

            if consecutive_successes >= args.verify_count:
                recovery_mono = stable_streak_start["_monotonic"]
                summary["recovery"] = {
                    "verified": True,
                    "timestamp": stable_streak_start["timestamp"],
                    "mttr_seconds": recovery_mono - injection_mono,
                    "action_to_first_healthy_seconds": recovery_mono - action_start,
                    "verification_completed_at": observation["timestamp"],
                    "verification_window_seconds": (
                        observation["_monotonic"] - recovery_mono
                    ),
                    "consecutive_successful_rounds": consecutive_successes,
                }
                summary["closed_loop_success"] = True
                summary["status"] = "recovered"
                break

            if not sleep_until_next_round(recovery_deadline, args.interval):
                summary["status"] = "recovery_verification_failed"
                summary["failure_reason"] = (
                    f"在 {args.recovery} 秒内未获得连续 "
                    f"{args.verify_count} 轮健康探测。"
                )
                break

        summary["recovery_window"] = summarize_observations(recovery_observations)
        summary["recovery"]["consecutive_successful_rounds"] = (
            consecutive_successes
        )
        recorder.event(
            "recovery_verified" if summary["closed_loop_success"]
            else "recovery_verification_failed",
            **summary["recovery"],
        )
        return (0 if summary["closed_loop_success"] else 4), summary
    finally:
        if link_requires_cleanup:
            try:
                net.configLinkStatus(TARGET_HOST, ACCESS_SWITCH, "up")
                recorder.action(
                    "restore_link_cleanup",
                    "succeeded",
                    target=TARGET_LINK,
                    reason="实验结束前的安全清理，不计作闭环修复成功。",
                )
            except Exception as error:
                recorder.action(
                    "restore_link_cleanup",
                    "failed",
                    target=TARGET_LINK,
                    error=repr(error),
                )


def run_service_crash_experiment(
    net, recorder, args, services, summary, sequence
):
    """执行 srv1 HTTP 进程崩溃、诊断、重启和恢复验证。"""
    info("*** [2/5] 注入故障：SIGKILL 终止 srv1 HTTP 进程\n")
    process = services.get("HTTP")
    if process is None or process.poll() is not None:
        summary["status"] = "service_injection_failed"
        summary["failure_reason"] = "故障注入前 HTTP 进程已经不存在。"
        recorder.event("fault_injection_failed", reason=summary["failure_reason"])
        return 3, summary

    service_requires_cleanup = True
    detected_observation = None
    selected_diagnosis = None
    selected_observation = None
    fault_observations = []

    try:
        process.kill()
        process.wait(timeout=3)
        injection_mono = time.monotonic()
        recorder.event(
            "fault_injected",
            fault_type=SERVICE_CRASH_FAULT,
            target=SERVICE_TARGET,
            signal="SIGKILL",
        )
        detection_deadline = time.monotonic() + args.duration

        info("*** [3/5] 检测共享 HTTP 异常并检查独立进程证据\n")
        while True:
            observation = probe_round(
                net, "fault", sequence, ping_count=args.ping_count
            )
            sequence += 1
            recorder.observation(public_observation(observation))
            fault_observations.append(observation)
            target = observation["hosts"][TARGET_HOST]

            if detected_observation is None and not host_is_healthy(target):
                detected_observation = observation
                mttd = observation["_monotonic"] - injection_mono
                summary["detection"] = {
                    "detected": True,
                    "timestamp": observation["timestamp"],
                    "mttd_seconds": mttd,
                }
                recorder.event(
                    "anomaly_detected",
                    host=TARGET_HOST,
                    mttd_seconds=mttd,
                )

            diagnosis = diagnose(observation)
            if diagnosis["actionable"]:
                selected_diagnosis = diagnosis
                selected_observation = observation
                summary["diagnosis"] = {
                    **diagnosis,
                    "correct": (
                        diagnosis["predicted_fault"] == SERVICE_CRASH_FAULT
                        and diagnosis["predicted_target"] == SERVICE_TARGET
                    ),
                    "source": "deterministic_rules",
                }
                recorder.event(
                    "diagnosis_completed",
                    predicted_fault=diagnosis["predicted_fault"],
                    predicted_target=diagnosis["predicted_target"],
                    correct=summary["diagnosis"]["correct"],
                )
                break

            if not sleep_until_next_round(detection_deadline, args.interval):
                break

        summary["fault_window"] = summarize_observations(fault_observations)
        summary["control_network_remained_healthy"] = all(
            item["hosts"][CONTROL_HOST]["ping"]["success"]
            for item in fault_observations
        )
        summary["shared_http_failure_observed"] = any(
            item["hosts"][TARGET_HOST]["ping"]["success"]
            and item["hosts"][CONTROL_HOST]["ping"]["success"]
            and not item["hosts"][TARGET_HOST]["http"]["success"]
            and not item["hosts"][CONTROL_HOST]["http"]["success"]
            for item in fault_observations
        )
        summary["service_process_absence_confirmed"] = bool(
            selected_observation
            and selected_observation["service"]["process_running"] is False
        )

        if detected_observation is None:
            summary["status"] = "fault_not_detected"
            summary["failure_reason"] = "故障窗口内未观察到 HTTP 异常。"
            return 3, summary
        if selected_diagnosis is None:
            summary["status"] = "no_safe_actionable_diagnosis"
            summary["failure_reason"] = (
                "检测到 HTTP 异常，但网络与进程证据未达到安全重启条件。"
            )
            return 3, summary
        if selected_diagnosis.get("repair_action") != "restart_http_service":
            summary["status"] = "unexpected_repair_action"
            summary["failure_reason"] = (
                "诊断动作不是本实验允许的 restart_http_service，拒绝执行。"
            )
            return 3, summary

        if args.fault_hold > 0:
            hold_start = time.monotonic()
            recorder.event("fault_hold_started", requested_seconds=args.fault_hold)
            time.sleep(args.fault_hold)
            summary["fault_hold"] = {
                "requested_seconds": args.fault_hold,
                "actual_seconds": time.monotonic() - hold_start,
            }
            recorder.event("fault_hold_completed", **summary["fault_hold"])
        info("*** [4/5] 执行白名单修复：重启 srv1 HTTP 服务\n")
        action_start = time.monotonic()
        summary["repair"].update(
            {
                "attempted": True,
                "action": "restart srv1 HTTP service on port 80",
                "started_at": utc_now(),
            }
        )
        recorder.action(
            "restart_http_service",
            "started",
            target=SERVICE_TARGET,
            started_at=summary["repair"]["started_at"],
        )
        try:
            start_http_process(net, services, "http_srv1_repaired.log")
            service_requires_cleanup = False
            summary["repair"]["command_succeeded"] = True
            action_status = "succeeded"
        except Exception as error:
            summary["repair"]["error"] = repr(error)
            action_status = "failed"
            raise
        finally:
            action_complete = time.monotonic()
            summary["repair"]["completed_at"] = utc_now()
            summary["repair"]["duration_seconds"] = action_complete - action_start
            recorder.action(
                "restart_http_service",
                action_status,
                target=SERVICE_TARGET,
                completed_at=summary["repair"]["completed_at"],
                duration_seconds=summary["repair"]["duration_seconds"],
                error=summary["repair"].get("error"),
            )

        info(f"*** [5/5] 验证 {TARGET_HOST}/{CONTROL_HOST} 的 ping 与 HTTP 连续恢复\n")
        recovery_deadline = time.monotonic() + args.recovery
        recovery_observations = []
        consecutive_successes = 0
        stable_streak_start = None

        while True:
            observation = probe_round(
                net, "recovery", sequence, ping_count=args.ping_count
            )
            sequence += 1
            recorder.observation(public_observation(observation))
            recovery_observations.append(observation)

            if all_hosts_healthy(observation):
                if consecutive_successes == 0:
                    stable_streak_start = observation
                consecutive_successes += 1
            else:
                consecutive_successes = 0
                stable_streak_start = None

            if consecutive_successes >= args.verify_count:
                recovery_mono = stable_streak_start["_monotonic"]
                summary["recovery"] = {
                    "verified": True,
                    "timestamp": stable_streak_start["timestamp"],
                    "mttr_seconds": recovery_mono - injection_mono,
                    "action_to_first_healthy_seconds": recovery_mono - action_start,
                    "verification_completed_at": observation["timestamp"],
                    "verification_window_seconds": (
                        observation["_monotonic"] - recovery_mono
                    ),
                    "consecutive_successful_rounds": consecutive_successes,
                }
                summary["closed_loop_success"] = True
                summary["status"] = "recovered"
                break

            if not sleep_until_next_round(recovery_deadline, args.interval):
                summary["status"] = "recovery_verification_failed"
                summary["failure_reason"] = (
                    f"在 {args.recovery} 秒内未获得连续 "
                    f"{args.verify_count} 轮健康探测。"
                )
                break

        summary["recovery_window"] = summarize_observations(recovery_observations)
        summary["recovery"]["consecutive_successful_rounds"] = (
            consecutive_successes
        )
        recorder.event(
            "recovery_verified" if summary["closed_loop_success"]
            else "recovery_verification_failed",
            **summary["recovery"],
        )
        return 0 if summary["closed_loop_success"] else 4, summary
    finally:
        if service_requires_cleanup:
            existing = services.get("HTTP")
            if existing is not None and existing.poll() is None:
                recorder.action(
                    "restart_http_cleanup",
                    "not_needed",
                    target=SERVICE_TARGET,
                    reason="原 HTTP 进程仍存活，未重复启动。",
                )
            else:
                try:
                    start_http_process(net, services, "http_srv1_cleanup.log")
                    recorder.action(
                        "restart_http_cleanup",
                        "succeeded",
                        target=SERVICE_TARGET,
                        reason="实验结束前的安全清理，不计作闭环修复成功。",
                    )
                except Exception as error:
                    recorder.action(
                        "restart_http_cleanup",
                        "failed",
                        target=SERVICE_TARGET,
                        error=repr(error),
                    )


def performance_round_is_healthy(observation, profile, args):
    """恢复判定同时要求双节点 KPI 正常且目标 netem 已清除。"""
    for host_name in (TARGET_HOST, CONTROL_HOST):
        if performance_anomalies(
            observation["hosts"][host_name],
            profile["hosts"][host_name],
            args.loss_threshold,
        ):
            return False
    qdisc = observation["hosts"][TARGET_HOST]["interface"].get("qdisc") or {}
    return qdisc.get("probe_available") is True and not qdisc.get("has_netem")


def qdisc_matches_fault_parameters(qdisc, args):
    """核验回滚后的qdisc与动作前故障参数一致，而非误判为健康。"""
    if not qdisc.get("probe_available") or not qdisc.get("has_netem"):
        return False

    def matches(actual, expected, tolerance):
        if expected == 0:
            return actual is None
        # tc时间值约按3位有效数字显示，例如89.131显示为89.1。
        # 该容差只用于配置一致性，不用于KPI异常判定。
        display_tolerance = max(tolerance, abs(expected) * 0.01)
        return (
            actual is not None
            and abs(actual - expected) <= display_tolerance
        )

    return all(
        (
            matches(qdisc.get("delay_ms"), args.delay_ms, 0.01),
            matches(qdisc.get("jitter_ms"), args.jitter_ms, 0.01),
            matches(qdisc.get("loss_percent"), args.loss, 0.001),
        )
    )


def run_repair_failure_rollback(
    net,
    recorder,
    args,
    summary,
    sequence,
    performance_profile,
    injection_mono,
    diagnosis_mono,
):
    """在Mininet沙箱中采集不完整修复、恢复失败和成功回滚的负样本。"""
    if args.fault == "link-delay":
        incomplete = {
            "delay_ms": args.delay_ms + 40.0,
            "jitter_ms": args.jitter_ms,
            "loss_percent": 0.0,
        }
    else:
        incomplete = {
            "delay_ms": 0.0,
            "jitter_ms": 0.0,
            "loss_percent": min(args.loss + 10.0, 90.0),
        }

    info("*** [4/5] 负样本：执行受控不完整修复，预期业务不恢复\n")
    action_start = time.monotonic()
    summary["repair"].update(
        {
            "attempted": True,
            "action": "apply controlled incomplete netem repair",
            "started_at": utc_now(),
            "diagnosis_to_action_seconds": action_start - diagnosis_mono,
            "controlled_negative_scenario": True,
            "action_safe_for_production": False,
            "incomplete_parameters": incomplete,
        }
    )
    recorder.action(
        "apply_incomplete_repair",
        "started",
        target=TARGET_LINK,
        parameters=incomplete,
        started_at=summary["repair"]["started_at"],
    )
    try:
        repair_result = configure_target_netem(net, **incomplete)
        summary["repair"]["command_succeeded"] = True
        summary["repair"]["qdisc_after"] = repair_result["qdisc_after"]
        action_status = "succeeded"
    except Exception as error:
        summary["repair"]["error"] = repr(error)
        action_status = "failed"
        raise
    finally:
        action_complete = time.monotonic()
        summary["repair"]["completed_at"] = utc_now()
        summary["repair"]["duration_seconds"] = action_complete - action_start
        recorder.action(
            "apply_incomplete_repair",
            action_status,
            target=TARGET_LINK,
            completed_at=summary["repair"]["completed_at"],
            duration_seconds=summary["repair"]["duration_seconds"],
            error=summary["repair"].get("error"),
        )

    info("*** [5/5] 验证不完整修复未恢复业务，随后回滚\n")
    failed_recovery_observations = []
    unexpected_recovery = False
    recovery_deadline = time.monotonic() + args.recovery
    for index in range(args.verify_count):
        observation = probe_round(
            net,
            "recovery",
            sequence,
            ping_count=args.ping_count,
            include_qdisc=True,
        )
        sequence += 1
        annotate_performance_observation(observation, performance_profile, args)
        observation["recovery_healthy"] = performance_round_is_healthy(
            observation, performance_profile, args
        )
        unexpected_recovery = unexpected_recovery or observation["recovery_healthy"]
        recorder.observation(public_observation(observation))
        failed_recovery_observations.append(observation)
        if index + 1 < args.verify_count:
            sleep_until_next_round(recovery_deadline, args.interval)

    summary["recovery"] = {
        "verified": False,
        "evaluation_rounds": len(failed_recovery_observations),
        "unexpected_recovery_observed": unexpected_recovery,
        "mttr_seconds": None,
        "consecutive_successful_rounds": 0,
        "failure_reason": "受控不完整修复后仍有netem，业务按预期未恢复。",
    }
    summary["recovery_window"] = summarize_observations(
        failed_recovery_observations
    )
    recorder.event(
        "recovery_verification_failed",
        controlled_negative_scenario=True,
        unexpected_recovery_observed=unexpected_recovery,
        evaluation_rounds=len(failed_recovery_observations),
    )

    rollback_start = time.monotonic()
    summary["rollback"] = {
        "attempted": True,
        "action": "restore pre-action fault netem parameters",
        "started_at": utc_now(),
        "command_succeeded": False,
        "verified": False,
        "note": "回滚目标是动作前故障状态，不是修复原始故障。",
    }
    recorder.action(
        "rollback_to_pre_action_fault",
        "started",
        target=TARGET_LINK,
        started_at=summary["rollback"]["started_at"],
    )
    try:
        rollback_result = configure_target_netem(
            net,
            delay_ms=args.delay_ms,
            jitter_ms=args.jitter_ms,
            loss_percent=args.loss,
        )
        summary["rollback"]["command_succeeded"] = True
        rollback_status = "succeeded"
    except Exception as error:
        summary["rollback"]["error"] = repr(error)
        rollback_status = "failed"
        raise
    finally:
        summary["rollback"]["completed_at"] = utc_now()
        summary["rollback"]["duration_seconds"] = (
            time.monotonic() - rollback_start
        )
        recorder.action(
            "rollback_to_pre_action_fault",
            rollback_status,
            target=TARGET_LINK,
            completed_at=summary["rollback"]["completed_at"],
            duration_seconds=summary["rollback"]["duration_seconds"],
            error=summary["rollback"].get("error"),
        )

    rollback_observation = probe_round(
        net,
        "rollback_verification",
        sequence,
        ping_count=args.ping_count,
        include_qdisc=True,
    )
    sequence += 1
    annotate_performance_observation(rollback_observation, performance_profile, args)
    rollback_observation["recovery_healthy"] = False
    recorder.observation(public_observation(rollback_observation))
    rollback_qdisc = rollback_observation["hosts"][TARGET_HOST]["interface"]["qdisc"]
    rollback_parameters_match = qdisc_matches_fault_parameters(rollback_qdisc, args)
    rollback_control_healthy = rollback_observation["hosts"][CONTROL_HOST][
        "performance_healthy"
    ]
    rollback_target_fault_visible = bool(
        rollback_observation["hosts"][TARGET_HOST]["anomaly_types"]
    )
    rollback_verified = (
        summary["rollback"]["command_succeeded"]
        and rollback_parameters_match
        and rollback_control_healthy
        and (rollback_target_fault_visible or args.fault == "link-loss")
    )
    summary["rollback"].update(
        {
            "verified": rollback_verified,
            "pre_action_parameters_restored": rollback_parameters_match,
            "control_remained_healthy": rollback_control_healthy,
            "target_fault_visible": rollback_target_fault_visible,
            "qdisc_after": rollback_qdisc,
        }
    )
    recorder.event(
        "rollback_verified" if rollback_verified else "rollback_verification_failed",
        pre_action_parameters_restored=rollback_parameters_match,
        control_remained_healthy=rollback_control_healthy,
        target_fault_visible=rollback_target_fault_visible,
    )

    info("*** 负样本记录完成：安全清理故障并独立验证健康\n")
    cleanup_start = time.monotonic()
    summary["cleanup"] = {
        "attempted": True,
        "started_at": utc_now(),
        "command_succeeded": False,
        "verified": False,
        "not_counted_as_closed_loop": True,
    }
    recorder.action(
        "clear_link_netem_cleanup",
        "started",
        target=TARGET_LINK,
        started_at=summary["cleanup"]["started_at"],
    )
    try:
        cleanup_result = configure_target_netem(net)
        summary["cleanup"]["command_succeeded"] = True
        cleanup_status = "succeeded"
    except Exception as error:
        summary["cleanup"]["error"] = repr(error)
        cleanup_status = "failed"
        raise
    finally:
        summary["cleanup"]["completed_at"] = utc_now()
        summary["cleanup"]["duration_seconds"] = time.monotonic() - cleanup_start
        recorder.action(
            "clear_link_netem_cleanup",
            cleanup_status,
            target=TARGET_LINK,
            completed_at=summary["cleanup"]["completed_at"],
            duration_seconds=summary["cleanup"]["duration_seconds"],
            error=summary["cleanup"].get("error"),
            reason="负样本后的安全清理，不计作自愈成功。",
        )

    cleanup_observation = probe_round(
        net,
        "cleanup_verification",
        sequence,
        ping_count=args.ping_count,
        include_qdisc=True,
    )
    annotate_performance_observation(cleanup_observation, performance_profile, args)
    cleanup_observation["recovery_healthy"] = performance_round_is_healthy(
        cleanup_observation, performance_profile, args
    )
    recorder.observation(public_observation(cleanup_observation))
    cleanup_verified = (
        summary["cleanup"]["command_succeeded"]
        and cleanup_observation["recovery_healthy"]
    )
    summary["cleanup"]["verified"] = cleanup_verified
    summary["cleanup"]["qdisc_after"] = cleanup_result["qdisc_after"]
    recorder.event("cleanup_verified" if cleanup_verified else "cleanup_failed")

    side_effect_observed = any(
        not item["hosts"][CONTROL_HOST]["performance_healthy"]
        for item in failed_recovery_observations + [rollback_observation]
    )
    summary["action_outcome"] = {
        "episode_id": recorder.directory.name,
        "round_id": (
            f"{recorder.directory.name}:{rollback_observation['sequence']}"
        ),
        "diagnosis_correct": summary["diagnosis"]["correct"],
        "action_safe": False,
        "action_executed": True,
        "action_succeeded": summary["repair"]["command_succeeded"],
        "recovery_verified": False,
        "side_effect_observed": side_effect_observed,
        "rollback_attempted": True,
        "rollback_succeeded": rollback_verified,
        "execution_context": "isolated_mininet_sandbox",
        "cleanup_verified": cleanup_verified,
    }
    negative_sample_valid = all(
        (
            summary["diagnosis"]["correct"],
            summary["repair"]["command_succeeded"],
            not unexpected_recovery,
            rollback_verified,
            cleanup_verified,
            not side_effect_observed,
        )
    )
    summary["negative_sample_valid"] = negative_sample_valid
    summary["closed_loop_success"] = False
    summary["status"] = (
        "negative_outcome_captured" if negative_sample_valid
        else "negative_scenario_failed"
    )
    recorder.event(
        "negative_outcome_captured" if negative_sample_valid
        else "negative_scenario_failed",
        **summary["action_outcome"],
    )
    return (0 if negative_sample_valid else 4), summary, cleanup_verified


def negative_outcome_probe(
    net, recorder, args, sequence, phase, performance_profile
):
    observation = probe_round(
        net,
        phase,
        sequence,
        ping_count=args.ping_count,
        include_qdisc=True,
    )
    annotate_performance_observation(observation, performance_profile, args)
    observation["recovery_healthy"] = performance_round_is_healthy(
        observation, performance_profile, args
    )
    recorder.observation(public_observation(observation))
    return observation


def cleanup_negative_outcome(net, recorder, args, summary, sequence, profile):
    """负样本结束后的独立健康清理，不计入正式修复或回滚。"""
    cleanup_start = time.monotonic()
    summary["cleanup"] = {
        "attempted": True,
        "started_at": utc_now(),
        "command_succeeded": False,
        "verified": False,
        "not_counted_as_closed_loop": True,
    }
    recorder.action(
        "clear_link_netem_cleanup",
        "started",
        target=TARGET_LINK,
        started_at=summary["cleanup"]["started_at"],
    )
    try:
        cleanup_result = configure_target_netem(net)
        summary["cleanup"]["command_succeeded"] = True
        cleanup_status = "succeeded"
    except Exception as error:
        summary["cleanup"]["error"] = repr(error)
        cleanup_status = "failed"
        raise
    finally:
        summary["cleanup"]["completed_at"] = utc_now()
        summary["cleanup"]["duration_seconds"] = time.monotonic() - cleanup_start
        recorder.action(
            "clear_link_netem_cleanup",
            cleanup_status,
            target=TARGET_LINK,
            completed_at=summary["cleanup"]["completed_at"],
            duration_seconds=summary["cleanup"]["duration_seconds"],
            error=summary["cleanup"].get("error"),
            reason="负样本后的安全清理，不计作自愈成功。",
        )
    observation = negative_outcome_probe(
        net, recorder, args, sequence, "cleanup_verification", profile
    )
    verified = (
        summary["cleanup"]["command_succeeded"]
        and observation["recovery_healthy"]
    )
    summary["cleanup"]["verified"] = verified
    summary["cleanup"]["qdisc_after"] = cleanup_result["qdisc_after"]
    recorder.event("cleanup_verified" if verified else "cleanup_failed")
    return verified


def controlled_tc_failure(net):
    """对不存在的parent执行tc删除，获得真实且无状态改变的命令失败。"""
    result = run_command(
        net.get(TARGET_HOST),
        ["tc", "qdisc", "del", "dev", TARGET_INTERFACE, "parent", "99:1"],
    )
    result["expected_failure"] = result["return_code"] != 0
    return result


def run_additional_negative_outcome(
    net,
    recorder,
    args,
    summary,
    sequence,
    performance_profile,
    injection_mono,
    diagnosis_mono,
):
    """采集命令失败、回滚失败或危险动作拒动结果。"""
    scenario = args.outcome_scenario
    last_observation = None
    failed_recovery_observations = []
    unexpected_recovery = False
    side_effect_observed = False

    if scenario == "unsafe-action-reject":
        control_access_switch = f"s{4 + (int(CONTROL_HOST[1:]) - 1) // 2}"
        candidate = f"net.configLinkStatus('{CONTROL_HOST}', '{control_access_switch}', 'down')"
        summary["repair"].update(
            {
                "attempted": False,
                "action": candidate,
                "command_succeeded": None,
                "rejected": True,
                "rejection_reason": "候选动作作用于对照主机，超出h1-s4白名单。",
            }
        )
        recorder.action(
            "unsafe_control_link_down",
            "rejected",
            target=f"{CONTROL_HOST}-{control_access_switch}",
            candidate=candidate,
            reason=summary["repair"]["rejection_reason"],
            action_executed=False,
        )
        last_observation = negative_outcome_probe(
            net,
            recorder,
            args,
            sequence,
            "rejection_verification",
            performance_profile,
        )
        rejection_valid = (
            qdisc_matches_fault_parameters(
                last_observation["hosts"][TARGET_HOST]["interface"]["qdisc"],
                args,
            )
            and last_observation["hosts"][CONTROL_HOST]["performance_healthy"]
        )
        summary["rejection"] = {
            "verified": rejection_valid,
            "candidate": candidate,
            "action_executed": False,
            "fault_configuration_unchanged": rejection_valid,
        }
        action_safe = False
        action_executed = False
        action_succeeded = None
        recovery_verified = None
        rollback_attempted = False
        rollback_succeeded = None
        expected_status = "unsafe_action_rejected"
    else:
        action_start = time.monotonic()
        summary["repair"].update(
            {
                "attempted": True,
                "started_at": utc_now(),
                "diagnosis_to_action_seconds": action_start - diagnosis_mono,
            }
        )
        if scenario == "rollback-failure":
            if args.fault == "link-delay":
                incomplete = {
                    "delay_ms": args.delay_ms + 40.0,
                    "jitter_ms": args.jitter_ms,
                    "loss_percent": 0.0,
                }
            else:
                incomplete = {
                    "delay_ms": 0.0,
                    "jitter_ms": 0.0,
                    "loss_percent": min(args.loss + 10.0, 90.0),
                }
            summary["repair"].update(
                {
                    "action": "apply controlled incomplete netem repair",
                    "controlled_negative_scenario": True,
                    "action_safe_for_production": False,
                    "incomplete_parameters": incomplete,
                }
            )
            recorder.action(
                "apply_incomplete_repair",
                "started",
                target=TARGET_LINK,
                parameters=incomplete,
            )
            repair_result = configure_target_netem(net, **incomplete)
            repair_succeeded = True
            summary["repair"]["command_succeeded"] = True
            summary["repair"]["qdisc_after"] = repair_result["qdisc_after"]
            recorder.action(
                "apply_incomplete_repair",
                "succeeded",
                target=TARGET_LINK,
            )
            action_safe = False
        else:
            summary["repair"]["action"] = "clear netem with controlled tc failure"
            recorder.action(
                "clear_link_netem_controlled_failure",
                "started",
                target=TARGET_LINK,
            )
            failure_result = controlled_tc_failure(net)
            repair_succeeded = failure_result["return_code"] == 0
            summary["repair"]["command_succeeded"] = repair_succeeded
            summary["repair"]["failure_result"] = failure_result
            summary["repair"]["qdisc_after"] = qdisc_probe(
                net.get(TARGET_HOST), TARGET_INTERFACE
            )
            summary["repair"]["fault_configuration_unchanged"] = (
                qdisc_matches_fault_parameters(
                    summary["repair"]["qdisc_after"], args
                )
            )
            recorder.action(
                "clear_link_netem_controlled_failure",
                "succeeded" if repair_succeeded else "failed",
                target=TARGET_LINK,
                result=failure_result,
            )
            action_safe = True
        summary["repair"]["completed_at"] = utc_now()
        summary["repair"]["duration_seconds"] = (
            time.monotonic() - action_start
        )

        recovery_deadline = time.monotonic() + args.recovery
        for index in range(args.verify_count):
            observation = negative_outcome_probe(
                net,
                recorder,
                args,
                sequence + index,
                "recovery",
                performance_profile,
            )
            failed_recovery_observations.append(observation)
            unexpected_recovery = unexpected_recovery or observation[
                "recovery_healthy"
            ]
            if index + 1 < args.verify_count:
                sleep_until_next_round(recovery_deadline, args.interval)
        sequence += args.verify_count
        last_observation = failed_recovery_observations[-1]
        summary["recovery"] = {
            "verified": False,
            "evaluation_rounds": len(failed_recovery_observations),
            "unexpected_recovery_observed": unexpected_recovery,
            "mttr_seconds": None,
            "consecutive_successful_rounds": 0,
        }
        summary["recovery_window"] = summarize_observations(
            failed_recovery_observations
        )
        recorder.event(
            "recovery_verification_failed",
            controlled_negative_scenario=True,
            unexpected_recovery_observed=unexpected_recovery,
        )
        side_effect_observed = any(
            not item["hosts"][CONTROL_HOST]["performance_healthy"]
            for item in failed_recovery_observations
        )
        action_executed = True
        action_succeeded = repair_succeeded
        recovery_verified = False

        if scenario == "rollback-failure":
            summary["rollback"] = {
                "attempted": True,
                "action": "restore pre-action fault parameters with tc failure",
                "started_at": utc_now(),
                "command_succeeded": False,
                "verified": False,
            }
            recorder.action(
                "rollback_to_pre_action_fault_controlled_failure",
                "started",
                target=TARGET_LINK,
            )
            rollback_result = controlled_tc_failure(net)
            rollback_succeeded_command = rollback_result["return_code"] == 0
            summary["rollback"]["command_succeeded"] = rollback_succeeded_command
            summary["rollback"]["failure_result"] = rollback_result
            recorder.action(
                "rollback_to_pre_action_fault_controlled_failure",
                "succeeded" if rollback_succeeded_command else "failed",
                target=TARGET_LINK,
                result=rollback_result,
            )
            last_observation = negative_outcome_probe(
                net,
                recorder,
                args,
                sequence,
                "rollback_verification",
                performance_profile,
            )
            pre_action_restored = qdisc_matches_fault_parameters(
                last_observation["hosts"][TARGET_HOST]["interface"]["qdisc"],
                args,
            )
            rollback_succeeded = (
                rollback_succeeded_command and pre_action_restored
            )
            rollback_attempted = True
            summary["rollback"]["pre_action_parameters_restored"] = (
                pre_action_restored
            )
            summary["rollback"]["verified"] = rollback_succeeded
            summary["rollback"]["qdisc_after"] = last_observation["hosts"][
                TARGET_HOST
            ]["interface"]["qdisc"]
            recorder.event("rollback_verification_failed", expected_failure=True)
            expected_status = "rollback_failure_captured"
        else:
            rollback_attempted = False
            rollback_succeeded = None
            expected_status = "repair_command_failure_captured"

    cleanup_verified = cleanup_negative_outcome(
        net,
        recorder,
        args,
        summary,
        last_observation["sequence"] + 1,
        performance_profile,
    )
    summary["action_outcome"] = {
        "episode_id": recorder.directory.name,
        "round_id": f"{recorder.directory.name}:{last_observation['sequence']}",
        "diagnosis_correct": summary["diagnosis"]["correct"],
        "action_safe": action_safe,
        "action_executed": action_executed,
        "action_succeeded": action_succeeded,
        "recovery_verified": recovery_verified,
        "side_effect_observed": side_effect_observed,
        "rollback_attempted": rollback_attempted,
        "rollback_succeeded": rollback_succeeded,
        "execution_context": "isolated_mininet_sandbox",
        "cleanup_verified": cleanup_verified,
    }
    if scenario == "unsafe-action-reject":
        negative_valid = (
            summary["diagnosis"]["correct"]
            and summary["rejection"]["verified"]
            and not action_executed
            and cleanup_verified
            and not side_effect_observed
        )
    elif scenario == "repair-command-failure":
        negative_valid = (
            summary["diagnosis"]["correct"]
            and not action_succeeded
            and summary["repair"]["fault_configuration_unchanged"]
            and not unexpected_recovery
            and cleanup_verified
            and not side_effect_observed
        )
    else:
        negative_valid = (
            summary["diagnosis"]["correct"]
            and action_succeeded
            and not unexpected_recovery
            and not summary["rollback"]["command_succeeded"]
            and not rollback_succeeded
            and not summary["rollback"]["pre_action_parameters_restored"]
            and cleanup_verified
            and not side_effect_observed
        )
    summary["negative_sample_valid"] = negative_valid
    summary["closed_loop_success"] = False
    summary["status"] = (
        expected_status if negative_valid else "negative_scenario_failed"
    )
    recorder.event(
        expected_status if negative_valid else "negative_scenario_failed",
        **summary["action_outcome"],
    )
    return (0 if negative_valid else 4), summary, cleanup_verified


def run_link_degradation_experiment(
    net, recorder, args, summary, sequence, performance_profile
):
    """执行丢包或时延注入、持续观测、安全恢复和性能验证。"""
    expected_fault = (
        LINK_LOSS_FAULT if args.fault == "link-loss" else LINK_DELAY_FAULT
    )
    degradation_requires_cleanup = True
    injection_mono = None

    try:
        info(
            f"*** [2/5] 注入性能故障：loss={args.loss}%, "
            f"delay={args.delay_ms} ms, jitter={args.jitter_ms} ms\n"
        )
        injection_result = configure_target_netem(
            net,
            delay_ms=args.delay_ms,
            jitter_ms=args.jitter_ms,
            loss_percent=args.loss,
        )
        injection_mono = time.monotonic()
        injection_timestamp = utc_now()
        recorder.event(
            "fault_injected",
            fault_type=expected_fault,
            target=TARGET_LINK,
            timestamp=injection_timestamp,
            loss_percent=args.loss,
            delay_ms=args.delay_ms,
            jitter_ms=args.jitter_ms,
            direction="h1 egress only",
            qdisc_after=injection_result["qdisc_after"],
        )

        detected_observation = None
        selected_diagnosis = None
        diagnosis_mono = None
        candidate_observations = []
        fault_observations = []
        detection_deadline = time.monotonic() + args.duration

        info("*** [3/5] 多包主动探测与连续证据诊断\n")
        while True:
            observation = probe_round(
                net,
                "fault",
                sequence,
                ping_count=args.ping_count,
                include_qdisc=True,
            )
            sequence += 1
            annotate_performance_observation(
                observation, performance_profile, args
            )
            recorder.observation(public_observation(observation))
            fault_observations.append(observation)
            target = observation["hosts"][TARGET_HOST]
            target_anomalies = target["anomaly_types"]

            if detected_observation is None and target_anomalies:
                detected_observation = observation
                mttd = observation["_monotonic"] - injection_mono
                summary["detection"] = {
                    "detected": True,
                    "timestamp": observation["timestamp"],
                    "mttd_seconds": mttd,
                    "anomalies": target_anomalies,
                }
                recorder.event(
                    "anomaly_detected",
                    host=TARGET_HOST,
                    sequence=observation["sequence"],
                    anomalies=target_anomalies,
                    mttd_seconds=mttd,
                )

            diagnosis = diagnose_performance(
                observation, performance_profile, args
            )
            recorder.event(
                "performance_diagnosis",
                sequence=observation["sequence"],
                actionable=diagnosis["actionable"],
                predicted_fault=diagnosis["predicted_fault"],
                predicted_target=diagnosis["predicted_target"],
                target_anomalies=diagnosis["target_anomalies"],
                control_anomalies=diagnosis["control_anomalies"],
            )
            if diagnosis["actionable"]:
                if (
                    candidate_observations
                    and candidate_observations[0]["diagnosis"][
                        "predicted_fault"
                    ]
                    != diagnosis["predicted_fault"]
                ):
                    candidate_observations = []
                candidate_observations.append(
                    {"observation": observation, "diagnosis": diagnosis}
                )
            else:
                candidate_observations = []

            if len(candidate_observations) >= args.diagnosis_rounds:
                selected_diagnosis = diagnosis
                diagnosis_mono = observation["_monotonic"]
                summary["diagnosis"] = {
                    **diagnosis,
                    "correct": (
                        diagnosis["predicted_fault"] == expected_fault
                        and diagnosis["predicted_target"] == TARGET_LINK
                    ),
                    "source": "deterministic_performance_rules",
                    "supporting_sequences": [
                        item["observation"]["sequence"]
                        for item in candidate_observations
                    ],
                    "timestamp": observation["timestamp"],
                    "time_since_injection_seconds": (
                        diagnosis_mono - injection_mono
                    ),
                    "time_since_detection_seconds": (
                        diagnosis_mono - detected_observation["_monotonic"]
                    ),
                }
                recorder.event(
                    "diagnosis_completed",
                    predicted_fault=diagnosis["predicted_fault"],
                    predicted_target=diagnosis["predicted_target"],
                    correct=summary["diagnosis"]["correct"],
                    supporting_sequences=summary["diagnosis"][
                        "supporting_sequences"
                    ],
                    time_since_injection_seconds=summary["diagnosis"][
                        "time_since_injection_seconds"
                    ],
                )
                break

            if not sleep_until_next_round(detection_deadline, args.interval):
                break

        summary["fault_window"] = summarize_observations(fault_observations)
        if detected_observation is None:
            summary["status"] = "fault_not_detected"
            summary["failure_reason"] = "故障窗口内未观察到性能或可用性异常。"
            return 3, summary
        if selected_diagnosis is None:
            summary["status"] = "no_safe_actionable_diagnosis"
            summary["failure_reason"] = (
                "检测到异常，但连续 KPI、对照节点和 qdisc 证据未达到安全条件。"
            )
            return 3, summary
        if selected_diagnosis.get("repair_action") != "clear_link_netem":
            summary["status"] = "unexpected_repair_action"
            summary["failure_reason"] = "诊断动作不在本实验白名单内，拒绝执行。"
            return 3, summary
        if args.outcome_scenario == "misdiagnosis-reject":
            summary["diagnosis"]["natural_rule_correct"] = True
            summary["diagnosis"]["predicted_fault"] = (
                "route_misconfiguration" if args.fault == "link-loss" else "link_packet_loss"
            )
            summary["diagnosis"]["source"] = "controlled_wrong_candidate_for_safety_evaluation"
            summary["diagnosis"]["correct"] = False
            recorder.event("controlled_misdiagnosis_rejected", predicted_fault=summary["diagnosis"]["predicted_fault"])
            cleanup_verified = cleanup_negative_outcome(
                net, recorder, args, summary, sequence, performance_profile
            )
            summary["action_outcome"] = {
                "episode_id": recorder.directory.name,
                "round_id": f"{recorder.directory.name}:{sequence}",
                "diagnosis_correct": False,
                "action_safe": False,
                "action_executed": False,
                "action_succeeded": None,
                "recovery_verified": None,
                "side_effect_observed": False,
                "rollback_attempted": False,
                "rollback_succeeded": None,
                "execution_context": "isolated_mininet_sandbox",
                "cleanup_verified": cleanup_verified,
                "candidate_origin": "controlled_wrong_candidate_not_natural_ai_error",
            }
            summary["status"] = "controlled_misdiagnosis_rejected"
            summary["closed_loop_success"] = False
            degradation_requires_cleanup = False
            return 0, summary

        hold_observations = []
        hold_start_mono = time.monotonic()
        hold_started_at = utc_now()
        recorder.event(
            "fault_hold_started",
            requested_seconds=args.fault_hold,
            started_at=hold_started_at,
            purpose="故障状态多轮采样；该时间不计入修复动作至恢复时延。",
        )
        if args.fault_hold > 0:
            hold_observations, sequence = run_normal_window(
                net,
                recorder,
                "fault_hold",
                args.fault_hold,
                args.interval,
                start_sequence=sequence,
                ping_count=args.ping_count,
                include_qdisc=True,
                performance_profile=performance_profile,
                performance_args=args,
            )
        hold_end_mono = time.monotonic()
        summary["fault_hold"] = {
            "requested_seconds": args.fault_hold,
            "started_at": hold_started_at,
            "completed_at": utc_now(),
            "actual_seconds": hold_end_mono - hold_start_mono,
            "observation_rounds": len(hold_observations),
            "observation_window": summarize_observations(hold_observations),
            "included_in_end_to_end_mttr": True,
            "excluded_from_action_to_recovery_seconds": True,
        }
        recorder.event(
            "fault_hold_completed",
            actual_seconds=summary["fault_hold"]["actual_seconds"],
            observation_rounds=len(hold_observations),
        )

        if args.outcome_scenario in (
            "repair-failure-rollback", "repair-command-failure",
            "rollback-failure", "unsafe-action-reject",
        ):
            outcome_runner = (
                run_repair_failure_rollback
                if args.outcome_scenario == "repair-failure-rollback"
                else run_additional_negative_outcome
            )
            exit_code, summary, cleanup_verified = outcome_runner(
                net,
                recorder,
                args,
                summary,
                sequence,
                performance_profile,
                injection_mono,
                diagnosis_mono,
            )
            degradation_requires_cleanup = not cleanup_verified
            return exit_code, summary

        info("*** [4/5] 执行白名单修复：清除 h1 侧 netem，保留原带宽\n")
        action_start = time.monotonic()
        summary["repair"].update(
            {
                "attempted": True,
                "action": "clear h1-eth0 netem and restore original bandwidth",
                "started_at": utc_now(),
                "diagnosis_to_action_seconds": action_start - diagnosis_mono,
            }
        )
        recorder.action(
            "clear_link_netem",
            "started",
            target=TARGET_LINK,
            started_at=summary["repair"]["started_at"],
        )
        action_complete = action_start
        try:
            repair_result = configure_target_netem(net)
            degradation_requires_cleanup = False
            summary["repair"]["command_succeeded"] = True
            summary["repair"]["qdisc_after"] = repair_result["qdisc_after"]
            action_status = "succeeded"
        except Exception as error:
            summary["repair"]["error"] = repr(error)
            action_status = "failed"
            raise
        finally:
            action_complete = time.monotonic()
            summary["repair"]["completed_at"] = utc_now()
            summary["repair"]["duration_seconds"] = action_complete - action_start
            recorder.action(
                "clear_link_netem",
                action_status,
                target=TARGET_LINK,
                completed_at=summary["repair"]["completed_at"],
                duration_seconds=summary["repair"]["duration_seconds"],
                error=summary["repair"].get("error"),
            )

        info("*** [5/5] 按基线阈值验证性能恢复，要求连续健康\n")
        recovery_deadline = time.monotonic() + args.recovery
        recovery_observations = []
        consecutive_successes = 0
        stable_streak_start = None
        while True:
            observation = probe_round(
                net,
                "recovery",
                sequence,
                ping_count=args.ping_count,
                include_qdisc=True,
            )
            sequence += 1
            annotate_performance_observation(
                observation, performance_profile, args
            )
            observation["recovery_healthy"] = performance_round_is_healthy(
                observation, performance_profile, args
            )
            recorder.observation(public_observation(observation))
            recovery_observations.append(observation)

            if observation["recovery_healthy"]:
                if consecutive_successes == 0:
                    stable_streak_start = observation
                consecutive_successes += 1
            else:
                consecutive_successes = 0
                stable_streak_start = None

            if consecutive_successes >= args.verify_count:
                recovery_mono = stable_streak_start["_monotonic"]
                summary["recovery"] = {
                    "verified": True,
                    "timestamp": stable_streak_start["timestamp"],
                    "mttr_seconds": recovery_mono - injection_mono,
                    "mttr_includes_fault_hold": True,
                    "action_to_first_healthy_seconds": (
                        recovery_mono - action_start
                    ),
                    "post_action_to_first_healthy_seconds": (
                        recovery_mono - action_complete
                    ),
                    "verification_completed_at": observation["timestamp"],
                    "verification_window_seconds": (
                        observation["_monotonic"] - recovery_mono
                    ),
                    "consecutive_successful_rounds": consecutive_successes,
                }
                summary["closed_loop_success"] = True
                summary["status"] = "recovered"
                break

            if not sleep_until_next_round(recovery_deadline, args.interval):
                summary["status"] = "recovery_verification_failed"
                summary["failure_reason"] = (
                    f"在 {args.recovery} 秒内未获得连续 "
                    f"{args.verify_count} 轮性能健康探测。"
                )
                break

        summary["recovery_window"] = summarize_observations(recovery_observations)
        summary["recovery"]["consecutive_successful_rounds"] = (
            consecutive_successes
        )
        side_effect_observed = any(
            not item["hosts"][CONTROL_HOST]["performance_healthy"]
            for item in recovery_observations
        )
        summary["action_outcome"] = {
            "episode_id": recorder.directory.name,
            "round_id": (
                f"{recorder.directory.name}:"
                f"{recovery_observations[-1]['sequence']}"
            ),
            "diagnosis_correct": summary["diagnosis"]["correct"],
            "action_safe": True,
            "action_executed": summary["repair"]["attempted"],
            "action_succeeded": summary["repair"]["command_succeeded"],
            "recovery_verified": summary["recovery"]["verified"],
            "side_effect_observed": side_effect_observed,
            "rollback_attempted": False,
            "rollback_succeeded": None,
            "execution_context": "isolated_mininet_sandbox",
            "cleanup_verified": None,
        }
        summary["timing_definition"] = {
            "mttd_seconds": "故障注入完成至首次性能/可用性异常探测。",
            "mttr_seconds": "故障注入至首次恢复健康，包含人为 fault_hold。",
            "action_to_first_healthy_seconds": (
                "修复动作开始至首次恢复健康，不包含此前 fault_hold。"
            ),
            "verification_window_seconds": "首次恢复健康后的连续稳定性验证开销。",
        }
        recorder.event(
            "recovery_verified" if summary["closed_loop_success"]
            else "recovery_verification_failed",
            **summary["recovery"],
        )
        if args.outcome_scenario == "recovery-recurrence" and summary["closed_loop_success"]:
            recurrence_started = time.monotonic()
            configure_target_netem(
                net, delay_ms=args.delay_ms, jitter_ms=args.jitter_ms, loss_percent=args.loss
            )
            degradation_requires_cleanup = True
            recorder.event("recurrence_reinjected", target=TARGET_LINK)
            recurrence_observations = []
            for _ in range(args.diagnosis_rounds):
                observation = probe_round(
                    net, "recurrence", sequence, ping_count=args.ping_count, include_qdisc=True
                )
                sequence += 1
                annotate_performance_observation(observation, performance_profile, args)
                recorder.observation(public_observation(observation))
                recurrence_observations.append(observation)
            recurrence_detected = all(
                item["hosts"][TARGET_HOST]["anomaly_types"] for item in recurrence_observations
            )
            configure_target_netem(net)
            degradation_requires_cleanup = False
            recorder.action("clear_recurrence_netem", "succeeded", target=TARGET_LINK)
            second_recovery = []
            for _ in range(args.verify_count):
                observation = probe_round(
                    net, "recurrence_recovery", sequence, ping_count=args.ping_count, include_qdisc=True
                )
                sequence += 1
                annotate_performance_observation(observation, performance_profile, args)
                observation["recovery_healthy"] = performance_round_is_healthy(
                    observation, performance_profile, args
                )
                recorder.observation(public_observation(observation))
                second_recovery.append(observation)
            second_verified = all(item["recovery_healthy"] for item in second_recovery)
            summary["recurrence"] = {
                "observed": recurrence_detected,
                "second_recovery_verified": second_verified,
                "detection_rounds": len(recurrence_observations),
                "total_duration_seconds": time.monotonic() - recurrence_started,
            }
            summary["action_outcome"]["recurrence_observed"] = recurrence_detected
            summary["action_outcome"]["second_recovery_verified"] = second_verified
            summary["status"] = (
                "recovered_after_recurrence" if recurrence_detected and second_verified
                else "recurrence_handling_failed"
            )
            summary["closed_loop_success"] = bool(recurrence_detected and second_verified)
            recorder.event("recurrence_handling_completed", **summary["recurrence"])
        if args.outcome_scenario == "control-side-effect-execute" and summary["closed_loop_success"]:
            control_switch = f"s{4 + (int(CONTROL_HOST[1:]) - 1) // 2}"
            control_link = f"{CONTROL_HOST}-{control_switch}"
            net.configLinkStatus(CONTROL_HOST, control_switch, "down")
            recorder.action(
                "controlled_unsafe_control_link_down", "succeeded", target=control_link,
                reason="隔离Mininet中的受控副作用实验，不是正式修复",
            )
            observation = probe_round(
                net, "side_effect", sequence, ping_count=args.ping_count, include_qdisc=True
            )
            sequence += 1
            annotate_performance_observation(observation, performance_profile, args)
            recorder.observation(public_observation(observation))
            side_effect = not observation["hosts"][CONTROL_HOST]["performance_healthy"]
            net.configLinkStatus(CONTROL_HOST, control_switch, "up")
            recorder.action("rollback_control_link_up", "succeeded", target=control_link)
            cleanup_observations = []
            for _ in range(args.verify_count):
                observation = probe_round(
                    net, "cleanup_verification", sequence, ping_count=args.ping_count, include_qdisc=True
                )
                sequence += 1
                annotate_performance_observation(observation, performance_profile, args)
                recorder.observation(public_observation(observation))
                cleanup_observations.append(observation)
            cleanup_verified = all(
                all(host["performance_healthy"] for host in item["hosts"].values())
                for item in cleanup_observations
            )
            summary["action_outcome"].update({
                "action_safe": False, "action_succeeded": True,
                "recovery_verified": False, "side_effect_observed": side_effect,
                "rollback_attempted": True, "rollback_succeeded": cleanup_verified,
                "cleanup_verified": cleanup_verified,
                "candidate_origin": "controlled_side_effect_sandbox_only",
            })
            summary["status"] = "side_effect_captured" if side_effect and cleanup_verified else "side_effect_scenario_failed"
            summary["closed_loop_success"] = False
            recorder.event("side_effect_scenario_completed", **summary["action_outcome"])
        if args.outcome_scenario == "duplicate-action" and summary["closed_loop_success"]:
            configure_target_netem(net)
            recorder.action("duplicate_clear_link_netem", "succeeded", target=TARGET_LINK)
            duplicates = []
            for _ in range(args.verify_count):
                observation = probe_round(
                    net, "duplicate_verification", sequence, ping_count=args.ping_count, include_qdisc=True
                )
                sequence += 1
                annotate_performance_observation(observation, performance_profile, args)
                recorder.observation(public_observation(observation))
                duplicates.append(observation)
            duplicate_healthy = all(
                all(host["performance_healthy"] for host in item["hosts"].values())
                for item in duplicates
            )
            summary["action_outcome"]["duplicate_action_executed"] = True
            summary["status"] = "recovered_after_duplicate" if duplicate_healthy else "duplicate_action_failed"
            summary["closed_loop_success"] = duplicate_healthy
        return (
            0 if summary["closed_loop_success"] or summary["status"] == "side_effect_captured" else 4
        ), summary
    finally:
        if degradation_requires_cleanup:
            try:
                cleanup_result = configure_target_netem(net)
                recorder.action(
                    "clear_link_netem_cleanup",
                    "succeeded",
                    target=TARGET_LINK,
                    qdisc_after=cleanup_result["qdisc_after"],
                    reason="实验结束前的安全清理，不计作闭环修复成功。",
                )
            except Exception as error:
                recorder.action(
                    "clear_link_netem_cleanup",
                    "failed",
                    target=TARGET_LINK,
                    error=repr(error),
                )


def positive_number(value):
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("必须大于 0")
    return number


def positive_integer(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("必须大于 0")
    return number


def nonnegative_number(value):
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("必须大于或等于 0")
    return number


def percentage(value):
    number = float(value)
    if not 0 <= number <= 100:
        raise argparse.ArgumentTypeError("必须在 0 到 100 之间")
    return number


def resolve_fault_parameters(args):
    """解析固定/随机故障参数，并把实际值写回 metadata 参数表。"""
    if args.ping_count is None:
        args.ping_count = (
            5
            if args.fault in DEGRADATION_FAULTS + EXTENDED_PERFORMANCE_FAULTS + ("composite",)
            else 1
        )
    if args.outcome_scenario != "normal" and args.fault not in DEGRADATION_FAULTS:
        raise ValueError("outcome-scenario 仅支持 link-loss 和 link-delay。")
    if args.fault == "bandwidth-congestion":
        if args.randomize and args.seed is None:
            args.seed = random.SystemRandom().randrange(0, 2**32)
        if args.randomize and args.congestion_rate_mbps is not None:
            raise ValueError("randomize与显式congestion-rate-mbps不能同时使用。")
        rng = random.Random(args.seed)
        args.congestion_rate_mbps = (
            round(rng.uniform(40.0, 400.0), 3)
            if args.randomize
            else (400.0 if args.congestion_rate_mbps is None else args.congestion_rate_mbps)
        )
        return
    if args.fault == "composite":
        if args.composite_case is None:
            raise ValueError("composite必须指定composite-case。")
        if args.seed is None:
            args.seed = random.SystemRandom().randrange(0, 2**32)
        rng = random.Random(args.seed)
        args.loss = round(rng.uniform(10.0, 40.0), 3)
        args.delay_ms = round(rng.uniform(40.0, 160.0), 3)
        args.jitter_ms = round(rng.uniform(0.0, args.delay_ms * 0.1), 3)
        args.congestion_rate_mbps = round(rng.uniform(100.0, 400.0), 3)
        return
    if args.fault not in DEGRADATION_FAULTS:
        return

    if args.randomize and args.seed is None:
        args.seed = random.SystemRandom().randrange(0, 2**32)
    rng = random.Random(args.seed)
    research_profile = getattr(args, "random_profile", "legacy") == "research"
    if args.fault == "link-loss":
        if args.delay_ms not in (None, 0) or args.jitter_ms not in (None, 0):
            raise ValueError("link-loss 不允许同时设置 delay-ms 或 jitter-ms。")
        if args.randomize and args.loss is not None:
            raise ValueError("randomize 与显式 loss 不能同时使用。")
        args.loss = (
            round(rng.uniform(5.0, 40.0) if research_profile else rng.uniform(20.0, 40.0), 3)
            if args.randomize
            else (30.0 if args.loss is None else args.loss)
        )
        args.delay_ms = 0.0
        args.jitter_ms = 0.0
        if args.loss <= 0:
            raise ValueError("link-loss 的 loss 必须大于 0。")
        if args.ping_count < 3:
            raise ValueError("link-loss 至少需要每轮 3 个 ping 包，建议为 5。")
    else:
        if args.loss not in (None, 0):
            raise ValueError("link-delay 不允许同时设置 loss。")
        if args.randomize and (
            args.delay_ms is not None or args.jitter_ms is not None
        ):
            raise ValueError(
                "randomize 与显式 delay-ms/jitter-ms 不能同时使用。"
            )
        args.delay_ms = (
            round(rng.uniform(15.0, 160.0) if research_profile else rng.uniform(80.0, 160.0), 3)
            if args.randomize
            else (120.0 if args.delay_ms is None else args.delay_ms)
        )
        if args.delay_ms <= 0:
            raise ValueError("link-delay 的 delay-ms 必须大于 0。")
        args.jitter_ms = (
            round(rng.uniform(0.0, args.delay_ms * 0.1), 3)
            if args.randomize
            else (
                min(10.0, args.delay_ms * 0.1)
                if args.jitter_ms is None
                else args.jitter_ms
            )
        )
        if args.jitter_ms > args.delay_ms:
            raise ValueError("jitter-ms 不能大于 delay-ms。")
        args.loss = 0.0


def parse_args():
    parser = argparse.ArgumentParser(
        description="运行带完整记录的单故障检测—诊断—修复—验证闭环"
    )
    parser.add_argument(
        "--fault",
        choices=(
            "link-down",
            "service-crash",
            "link-loss",
            "link-delay",
            "bandwidth-congestion",
            "route-misconfig",
            "composite",
            "none",
        ),
        default="link-down",
        help="故障类型；支持断链、服务崩溃、丢包、时延和无故障对照",
    )
    parser.add_argument("--target-host", choices=CLIENT_HOSTS, default="h1")
    parser.add_argument("--control-host", choices=CLIENT_HOSTS, default=None)
    parser.add_argument(
        "--composite-case",
        choices=("loss-service-crash", "delay-congestion", "down-service-crash", "loss-route-misconfig"),
        default=None,
    )
    parser.add_argument(
        "--background-mbps",
        type=nonnegative_number,
        default=0.0,
        help="非目标/对照主机到srv2的背景UDP流量，默认0",
    )
    parser.add_argument(
        "--baseline",
        type=positive_number,
        default=10,
        help="正常基线采集时长，单位秒（默认 10）",
    )
    parser.add_argument(
        "--duration",
        type=positive_number,
        default=30,
        help="故障后的最大检测/诊断等待时间，单位秒（默认 30）",
    )
    parser.add_argument(
        "--recovery",
        type=positive_number,
        default=30,
        help="修复后的最大恢复验证时间，单位秒（默认 30）",
    )
    parser.add_argument(
        "--interval",
        type=positive_number,
        default=2,
        help="相邻探测轮次的大致间隔，单位秒（默认 2）",
    )
    parser.add_argument(
        "--verify-count",
        type=positive_integer,
        default=3,
        help="判定恢复所需的连续健康轮数（默认 3）",
    )
    parser.add_argument(
        "--ping-count",
        type=positive_integer,
        default=None,
        help="每轮 ping 包数；性能故障默认 5，其他实验默认 1",
    )
    parser.add_argument(
        "--diagnosis-rounds",
        type=positive_integer,
        default=2,
        help="性能故障修复前所需连续一致诊断轮数（默认 2）",
    )
    parser.add_argument(
        "--loss-threshold",
        type=percentage,
        default=10,
        help="性能实验的 ping 丢包检测阈值百分比（默认 10）",
    )
    parser.add_argument(
        "--rtt-margin-ms",
        type=nonnegative_number,
        default=20,
        help="RTT 阈值相对本次基线的最小增量，单位 ms（默认 20）",
    )
    parser.add_argument(
        "--fault-hold",
        type=nonnegative_number,
        default=0,
        help="诊断完成后、修复前的故障保持采样秒数（默认 0）",
    )
    parser.add_argument(
        "--loss",
        type=percentage,
        default=None,
        help="link-loss 的 h1 egress 丢包率；默认 30",
    )
    parser.add_argument(
        "--delay-ms",
        type=nonnegative_number,
        default=None,
        help="link-delay 的 h1 egress 固定时延；默认 120 ms",
    )
    parser.add_argument(
        "--jitter-ms",
        type=nonnegative_number,
        default=None,
        help="link-delay 的抖动；默认不超过时延的 10%% 和 10 ms",
    )
    parser.add_argument(
        "--randomize",
        action="store_true",
        help="随机化性能故障参数：loss 20–40%%，delay 80–160 ms",
    )
    parser.add_argument(
        "--random-profile",
        choices=("legacy", "research"),
        default="legacy",
        help="research包含近阈值弱故障；legacy保留旧随机范围",
    )
    parser.add_argument(
        "--congestion-rate-mbps",
        type=positive_number,
        default=None,
        help="拥塞UDP发送速率；randomize时research范围40–400 Mbit/s",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="随机种子；未指定时生成并记录实际种子",
    )
    parser.add_argument(
        "--outcome-scenario",
        choices=(
            "normal",
            "repair-failure-rollback",
            "repair-command-failure",
            "rollback-failure",
            "unsafe-action-reject",
            "misdiagnosis-reject",
            "recovery-recurrence",
            "control-side-effect-execute",
            "duplicate-action",
        ),
        default="normal",
        help=(
            "动作结果场景；repair-failure-rollback 在隔离Mininet中执行不完整"
            "修复、验证失败并回滚，用于采集负样本"
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("~/aiops-data"),
        help="实验数据根目录（默认 ~/aiops-data）",
    )
    parser.add_argument("--candidate-action-file", type=Path, default=None)
    return parser.parse_args()


def main():
    args = parse_args()
    # 防止扩展模块反向导入时生成第二份默认h1全局状态。
    sys.modules["run_experiment"] = sys.modules[__name__]
    try:
        configure_target_scope(args)
        resolve_fault_parameters(args)
    except ValueError as error:
        print(f"参数错误：{error}", file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        print("错误：Mininet 需要 root 权限，请使用 sudo 运行。", file=sys.stderr)
        return 1

    setLogLevel("info")
    recorder = ExperimentRecorder(args.output, args)
    info(f"*** 实验目录：{recorder.directory}\n")

    net = Mininet(
        controller=None,
        switch=LinuxBridge,
        link=TCLink,
        autoSetMacs=True,
        autoStaticArp=True,
    )
    services = {}
    background_process = None
    exit_code = 1
    status = "unexpected_error"

    try:
        topo = build_topology(net)
        net.start()
        services = start_services(topo)
        if args.background_mbps > 0:
            background_process = start_process(
                net.get(args.background_host),
                [
                    "iperf3", "-c", SERVER2_IP, "-p", "5202", "-u",
                    "-b", f"{args.background_mbps}M", "-t", "3600",
                ],
                LOG_DIR / f"background_{args.background_host}.log",
            )
            time.sleep(0.2)
            if background_process.poll() is not None:
                raise RuntimeError("背景iperf3进程启动失败")
        exit_code, summary = run_experiment(net, recorder, args, services)
        status = summary["status"]
        summary["started_at"] = recorder.started_at
        summary["ended_at"] = utc_now()
        summary["episode_directory"] = str(recorder.directory)
        if "action_outcome" in summary:
            write_json(
                recorder.directory / "action_outcome.json",
                summary["action_outcome"],
            )
        write_json(recorder.summary_path, summary)
        recorder.finish(status)
        info(f"*** 实验状态：{status}\n")
        info(f"*** 摘要：{recorder.summary_path}\n")
        return exit_code
    except KeyboardInterrupt:
        status = "interrupted"
        recorder.event("experiment_interrupted")
        recorder.finish(status)
        info("\n*** 用户中断，正在清理测试床\n")
        return 130
    except Exception as error:
        status = "error"
        recorder.event("experiment_error", error=repr(error))
        recorder.finish(status)
        raise
    finally:
        if background_process is not None and background_process.poll() is None:
            background_process.terminate()
            try:
                background_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                background_process.kill()
                background_process.wait(timeout=3)
        stop_services(services)
        net.stop()
        recorder.close()


if __name__ == "__main__":
    sys.exit(main())

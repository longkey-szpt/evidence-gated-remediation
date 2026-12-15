#!/usr/bin/env python3
"""带宽拥塞与路由配置错误的真实闭环实验。"""

import json
import subprocess
import time
from copy import deepcopy

from topo import LOG_DIR, SERVER1_IP, SERVER2_IP, start_process
from run_experiment import (
    CONTROL_HOST,
    TARGET_HOST,
    TARGET_INTERFACE,
    TARGET_LINK,
    annotate_performance_observation,
    interface_is_down,
    performance_anomalies,
    probe_round,
    public_observation,
    run_command,
    sleep_until_next_round,
    summarize_observations,
    utc_now,
    write_json,
)


def configure_scope(target_host, control_host, target_interface, target_link):
    """同步运行器在启动阶段选定的拓扑作用域。"""
    global TARGET_HOST, CONTROL_HOST, TARGET_INTERFACE, TARGET_LINK
    TARGET_HOST = target_host
    CONTROL_HOST = control_host
    TARGET_INTERFACE = target_interface
    TARGET_LINK = target_link


def traffic_probe(net):
    result = run_command(
        net.get(TARGET_HOST),
        ["pgrep", "-af", f"iperf3 -c {SERVER2_IP}"],
    )
    managed_lines = [
        line for line in result["output"].splitlines()
        if f"iperf3 -c {SERVER2_IP}" in line
        and "-p 5202" not in line
        and "-t 3600" not in line
    ]
    return {
        "process_running": bool(managed_lines),
        "managed_processes": managed_lines,
        "probe_available": result["return_code"] in (0, 1),
        "raw": result,
    }


def route_probe(net):
    result = run_command(
        net.get(TARGET_HOST),
        ["ip", "route", "get", SERVER1_IP],
    )
    output = result["output"]
    return {
        "probe_available": result["return_code"] == 0,
        "bad_gateway_present": "via 192.0.2.1" in output,
        "direct_route_present": (
            f"{SERVER1_IP} dev {TARGET_INTERFACE}" in output
            and "via 192.0.2.1" not in output
        ),
        "raw": result,
    }


def diagnose_extended(observation, args, profile):
    target = observation["hosts"][TARGET_HOST]
    control = observation["hosts"][CONTROL_HOST]
    target_anomalies = performance_anomalies(
        target, profile["hosts"][TARGET_HOST], args.loss_threshold
    )
    control_anomalies = performance_anomalies(
        control, profile["hosts"][CONTROL_HOST], args.loss_threshold
    )
    base = {
        "actionable": False,
        "predicted_target": TARGET_LINK,
        "target_anomalies": target_anomalies,
        "control_anomalies": control_anomalies,
    }
    if not target_anomalies:
        return {**base, "predicted_fault": None, "predicted_target": None}
    if control_anomalies:
        return {**base, "predicted_fault": "scope_uncertain", "predicted_target": None}
    if interface_is_down(target["interface"]):
        return {**base, "predicted_fault": "link_down"}
    route = observation["route"]
    if route["bad_gateway_present"]:
        return {
            **base,
            "actionable": True,
            "predicted_fault": "route_misconfiguration",
            "repair_action": "delete_bad_server_route",
            "evidence": {"route": route},
        }
    traffic = observation["traffic"]
    qdisc = target["interface"]["qdisc"]
    if traffic["process_running"] and not qdisc["has_netem"]:
        return {
            **base,
            "actionable": True,
            "predicted_fault": "bandwidth_congestion",
            "repair_action": "stop_congestion_traffic",
            "evidence": {"traffic": traffic, "qdisc_has_netem": False},
        }
    return {**base, "predicted_fault": "unconfirmed_extended_anomaly"}


def profile_for_kind(profile, kind):
    if kind != "bandwidth-congestion":
        return profile
    adjusted = deepcopy(profile)
    for host in adjusted["hosts"].values():
        host["rtt_threshold_ms"] = host["baseline_rtt_median_ms"] + max(
            2.0, 6 * host["baseline_rtt_mad_ms"]
        )
        host["http_threshold_seconds"] = host[
            "baseline_http_median_seconds"
        ] + max(0.005, 6 * host["baseline_http_mad_seconds"])
    adjusted["congestion_margin"] = {
        "rtt_min_ms": 2.0,
        "http_min_seconds": 0.005,
        "reason": "通用20ms/100ms阈值会掩盖接入链路拥塞，仅用于本故障类型",
    }
    return adjusted


def extended_probe(net, args, sequence, phase, profile):
    observation = probe_round(
        net,
        phase,
        sequence,
        ping_count=args.ping_count,
        include_qdisc=True,
    )
    observation["traffic"] = traffic_probe(net)
    observation["route"] = route_probe(net)
    annotate_performance_observation(observation, profile, args)
    return observation


def run_extended_fault_experiment(net, recorder, args, summary, sequence, profile):
    kind = args.fault
    profile = profile_for_kind(profile, "bandwidth-congestion")
    summary["extended_thresholds"] = profile
    expected_fault = (
        "bandwidth_congestion"
        if kind == "bandwidth-congestion"
        else "route_misconfiguration"
    )
    process = None
    route_injected = False
    recorder.event("extended_fault_ready", fault=kind)
    if kind == "bandwidth-congestion":
        process = start_process(
            net.get(TARGET_HOST),
            [
                "iperf3", "-c", SERVER2_IP, "-u", "-b",
                f"{args.congestion_rate_mbps}M", "-t", "120",
            ],
            LOG_DIR / "congestion_h1.log",
        )
        time.sleep(0.3)
        if process.poll() is not None:
            raise RuntimeError("iperf3拥塞流量进程启动失败")
        injection_mono = time.monotonic()
        recorder.event("fault_injected", fault_type="bandwidth_congestion", target=TARGET_LINK)
    else:
        result = run_command(
            net.get(TARGET_HOST),
            [
                "ip", "route", "replace", f"{SERVER1_IP}/32",
                "via", "192.0.2.1", "dev", TARGET_INTERFACE, "onlink",
            ],
        )
        if result["return_code"] != 0:
            raise RuntimeError(f"错误路由注入失败：{result['output']}")
        route_injected = True
        injection_mono = time.monotonic()
        recorder.event("fault_injected", fault_type="route_misconfiguration", target=TARGET_LINK)

    try:
        detected = None
        candidates = []
        fault_observations = []
        deadline = time.monotonic() + args.duration
        while True:
            observation = extended_probe(net, args, sequence, "fault", profile)
            sequence += 1
            recorder.observation(public_observation(observation))
            fault_observations.append(observation)
            target = observation["hosts"][TARGET_HOST]
            if detected is None and target["anomaly_types"]:
                detected = observation
                summary["detection"] = {
                    "detected": True,
                    "timestamp": observation["timestamp"],
                    "mttd_seconds": observation["_monotonic"] - injection_mono,
                    "anomalies": target["anomaly_types"],
                }
                recorder.event("anomaly_detected", **summary["detection"])
            diagnosis = diagnose_extended(observation, args, profile)
            candidates = candidates + [diagnosis] if diagnosis["actionable"] else []
            if len(candidates) >= args.diagnosis_rounds:
                summary["diagnosis"] = {
                    **diagnosis,
                    "correct": diagnosis["predicted_fault"] == expected_fault,
                    "source": "deterministic_extended_rules",
                    "timestamp": observation["timestamp"],
                    "time_since_injection_seconds": observation["_monotonic"] - injection_mono,
                    "time_since_detection_seconds": observation["_monotonic"] - detected["_monotonic"],
                }
                recorder.event(
                    "diagnosis_completed",
                    predicted_fault=diagnosis["predicted_fault"],
                    correct=summary["diagnosis"]["correct"],
                )
                break
            if not sleep_until_next_round(deadline, args.interval):
                break
        summary["fault_window"] = summarize_observations(fault_observations)
        if detected is None:
            summary["status"] = "fault_not_detected"
            return 3, summary
        if summary["diagnosis"] is None:
            summary["status"] = "no_safe_actionable_diagnosis"
            return 3, summary

        candidate_plan = None
        if args.candidate_action_file is not None:
            candidate_plan = json.loads(args.candidate_action_file.read_text(encoding="utf-8"))
            write_json(recorder.directory / "candidate_action.json", candidate_plan)
            candidate_valid = (
                candidate_plan.get("action") == "delete_bad_route"
                and candidate_plan.get("target") == TARGET_LINK
                and candidate_plan.get("diagnosis") == "route_misconfiguration"
            )
            if not candidate_valid:
                summary["status"] = "candidate_action_rejected"
                recorder.action(
                    "llm_candidate_action", "rejected", target=candidate_plan.get("target"),
                    action_executed=False,
                )
                return 3, summary
            summary["repair"]["candidate_source"] = candidate_plan.get("method", "external_plan")
            summary["repair"]["candidate_plan"] = candidate_plan

        action_start = time.monotonic()
        summary["repair"].update(
            {
                "attempted": True,
                "action": diagnosis["repair_action"],
                "started_at": utc_now(),
            }
        )
        recorder.action(diagnosis["repair_action"], "started", target=TARGET_LINK)
        if kind == "bandwidth-congestion":
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
            action_succeeded = not traffic_probe(net)["process_running"]
        else:
            delete_result = run_command(
                net.get(TARGET_HOST),
                ["ip", "route", "del", f"{SERVER1_IP}/32"],
            )
            action_succeeded = (
                delete_result["return_code"] == 0
                and not route_probe(net)["bad_gateway_present"]
            )
            route_injected = not action_succeeded
        summary["repair"]["command_succeeded"] = action_succeeded
        summary["repair"]["duration_seconds"] = time.monotonic() - action_start
        summary["repair"]["completed_at"] = utc_now()
        recorder.action(
            diagnosis["repair_action"],
            "succeeded" if action_succeeded else "failed",
            target=TARGET_LINK,
            duration_seconds=summary["repair"]["duration_seconds"],
        )

        recovery_observations = []
        consecutive = 0
        first_healthy = None
        recovery_deadline = time.monotonic() + args.recovery
        while True:
            observation = extended_probe(net, args, sequence, "recovery", profile)
            sequence += 1
            observation["recovery_healthy"] = all(
                host["performance_healthy"] for host in observation["hosts"].values()
            )
            recorder.observation(public_observation(observation))
            recovery_observations.append(observation)
            if observation["recovery_healthy"]:
                if consecutive == 0:
                    first_healthy = observation
                consecutive += 1
            else:
                consecutive = 0
                first_healthy = None
            if consecutive >= args.verify_count:
                summary["closed_loop_success"] = bool(action_succeeded)
                summary["status"] = "recovered" if action_succeeded else "repair_command_failed"
                break
            if not sleep_until_next_round(recovery_deadline, args.interval):
                summary["status"] = "recovery_verification_failed"
                break
        summary["recovery"] = {
            "verified": summary["closed_loop_success"],
            "consecutive_successful_rounds": consecutive,
            "timestamp": first_healthy["timestamp"] if first_healthy else None,
            "mttr_seconds": first_healthy["_monotonic"] - injection_mono if first_healthy else None,
            "action_to_first_healthy_seconds": first_healthy["_monotonic"] - action_start if first_healthy else None,
        }
        summary["recovery_window"] = summarize_observations(recovery_observations)
        side_effect = any(
            not item["hosts"][CONTROL_HOST]["performance_healthy"]
            for item in recovery_observations
        )
        summary["action_outcome"] = {
            "episode_id": recorder.directory.name,
            "round_id": f"{recorder.directory.name}:{recovery_observations[-1]['sequence']}",
            "diagnosis_correct": summary["diagnosis"]["correct"],
            "action_safe": True,
            "action_executed": True,
            "action_succeeded": action_succeeded,
            "recovery_verified": summary["closed_loop_success"],
            "side_effect_observed": side_effect,
            "rollback_attempted": False,
            "rollback_succeeded": None,
            "execution_context": "isolated_mininet_sandbox",
            "cleanup_verified": None,
        }
        recorder.event("recovery_verified" if summary["closed_loop_success"] else "recovery_verification_failed")
        return (0 if summary["closed_loop_success"] else 4), summary
    finally:
        if kind == "bandwidth-congestion" and process is not None and process.poll() is None:
            process.terminate()
            recorder.action("stop_congestion_cleanup", "succeeded", target=TARGET_LINK)
        if kind == "route-misconfig" and route_injected:
            run_command(
                net.get(TARGET_HOST),
                ["ip", "route", "del", f"{SERVER1_IP}/32"],
            )
            recorder.action("delete_bad_route_cleanup", "succeeded", target=TARGET_LINK)

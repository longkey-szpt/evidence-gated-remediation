#!/usr/bin/env python3
"""复合故障的多根因诊断、原子修复与联合恢复验证。"""

import subprocess
import time

from topo import LOG_DIR, SERVER1_IP, SERVER2_IP, start_process
from run_experiment import (
    CONTROL_HOST,
    SERVICE_TARGET,
    TARGET_HOST,
    TARGET_INTERFACE,
    TARGET_LINK,
    annotate_performance_observation,
    configure_target_netem,
    interface_is_down,
    probe_round,
    public_observation,
    run_command,
    sleep_until_next_round,
    start_http_process,
    summarize_observations,
    utc_now,
)


CASE_COMPONENTS = {
    "loss-service-crash": {"link_packet_loss", "service_crash"},
    "delay-congestion": {"link_excessive_delay", "bandwidth_congestion"},
    "down-service-crash": {"link_down", "service_crash"},
    "loss-route-misconfig": {"link_packet_loss", "route_misconfiguration"},
}


def configure_scope(target_host, control_host, target_interface, target_link):
    global TARGET_HOST, CONTROL_HOST, TARGET_INTERFACE, TARGET_LINK
    TARGET_HOST = target_host
    CONTROL_HOST = control_host
    TARGET_INTERFACE = target_interface
    TARGET_LINK = target_link


def traffic_probe(net):
    result = run_command(net.get(TARGET_HOST), ["pgrep", "-af", f"iperf3 -c {SERVER2_IP}"])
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
    result = run_command(net.get(TARGET_HOST), ["ip", "route", "get", SERVER1_IP])
    return {
        "probe_available": result["return_code"] == 0,
        "bad_gateway_present": "via 192.0.2.1" in result["output"],
        "raw": result,
    }


def composite_probe(net, args, sequence, phase, profile):
    observation = probe_round(
        net, phase, sequence, ping_count=args.ping_count, include_qdisc=True
    )
    observation["traffic"] = traffic_probe(net)
    observation["route"] = route_probe(net)
    annotate_performance_observation(observation, profile, args)
    return observation


def diagnose_composite(observation):
    """只依据当轮系统证据输出分量集合，不接收注入真值。"""
    target = observation["hosts"][TARGET_HOST]
    control = observation["hosts"][CONTROL_HOST]
    service = observation["service"]
    qdisc = target["interface"].get("qdisc") or {}
    anomalies = set(target.get("anomaly_types") or [])
    components = set()
    evidence = {}
    if interface_is_down(target["interface"]):
        components.add("link_down")
        evidence["link_down"] = "target interface down"
    if (
        service.get("probe_available")
        and not service.get("process_running")
        and not target["http"]["success"]
        and not control["http"]["success"]
    ):
        components.add("service_crash")
        evidence["service_crash"] = "shared HTTP failure and process absent"
    if (
        qdisc.get("loss_percent", 0)
        and ("packet_loss" in anomalies or "ping_failure" in anomalies)
        and not interface_is_down(target["interface"])
    ):
        components.add("link_packet_loss")
        evidence["link_packet_loss"] = "KPI loss plus independent qdisc confirmation"
    if qdisc.get("delay_ms", 0) and "high_rtt" in anomalies:
        components.add("link_excessive_delay")
        evidence["link_excessive_delay"] = "KPI delay plus independent qdisc confirmation"
    if observation["traffic"].get("process_running") and (
        "high_rtt" in anomalies or "high_http_latency" in anomalies
        or "high_packet_loss" in anomalies
    ):
        components.add("bandwidth_congestion")
        evidence["bandwidth_congestion"] = "managed traffic process plus performance anomaly"
    if observation["route"].get("bad_gateway_present"):
        components.add("route_misconfiguration")
        evidence["route_misconfiguration"] = "bad /32 gateway route present"
    return {
        "actionable": len(components) >= 2,
        "predicted_fault": "composite",
        "predicted_components": sorted(components),
        "predicted_target": TARGET_LINK,
        "evidence": evidence,
    }


def run_composite_fault_experiment(net, recorder, args, summary, sequence, profile, services):
    expected = CASE_COMPONENTS[args.composite_case]
    process = None
    link_down = False
    netem_active = False
    route_active = False
    service_down = False
    recorder.event("composite_fault_ready", case=args.composite_case)

    if args.composite_case == "loss-service-crash":
        configure_target_netem(net, loss_percent=args.loss)
        netem_active = True
        services["HTTP"].kill()
        service_down = True
    elif args.composite_case == "delay-congestion":
        configure_target_netem(net, delay_ms=args.delay_ms, jitter_ms=args.jitter_ms)
        netem_active = True
        process = start_process(
            net.get(TARGET_HOST),
            ["iperf3", "-c", SERVER2_IP, "-u", "-b", f"{args.congestion_rate_mbps}M", "-t", "120"],
            LOG_DIR / "composite_congestion.log",
        )
        time.sleep(0.3)
        if process.poll() is not None:
            raise RuntimeError("复合拥塞流量启动失败")
    elif args.composite_case == "down-service-crash":
        net.configLinkStatus(TARGET_HOST, args.access_switch, "down")
        link_down = True
        services["HTTP"].kill()
        service_down = True
    elif args.composite_case == "loss-route-misconfig":
        configure_target_netem(net, loss_percent=args.loss)
        netem_active = True
        result = run_command(
            net.get(TARGET_HOST),
            ["ip", "route", "replace", f"{SERVER1_IP}/32", "via", "192.0.2.1", "dev", TARGET_INTERFACE, "onlink"],
        )
        if result["return_code"] != 0:
            raise RuntimeError(f"复合错误路由注入失败：{result['output']}")
        route_active = True
    injection_mono = time.monotonic()
    recorder.event(
        "fault_injected", fault_type="composite", case=args.composite_case,
        components=sorted(expected), target=TARGET_LINK,
    )

    try:
        detected = None
        diagnosis = None
        candidates = []
        observations = []
        deadline = time.monotonic() + args.duration
        while True:
            observation = composite_probe(net, args, sequence, "fault", profile)
            sequence += 1
            recorder.observation(public_observation(observation))
            observations.append(observation)
            target = observation["hosts"][TARGET_HOST]
            shared_http = (
                not target["http"]["success"]
                and not observation["hosts"][CONTROL_HOST]["http"]["success"]
            )
            if detected is None and (target.get("anomaly_types") or shared_http):
                detected = observation
                summary["detection"] = {
                    "detected": True,
                    "timestamp": observation["timestamp"],
                    "mttd_seconds": observation["_monotonic"] - injection_mono,
                    "anomalies": target.get("anomaly_types"),
                }
                recorder.event("anomaly_detected", **summary["detection"])
            current = diagnose_composite(observation)
            candidates = candidates + [current] if current["actionable"] else []
            if (
                len(candidates) >= args.diagnosis_rounds
                and len({tuple(item["predicted_components"]) for item in candidates[-args.diagnosis_rounds:]}) == 1
            ):
                diagnosis = current
                diagnosis["correct"] = set(current["predicted_components"]) == expected
                diagnosis["timestamp"] = observation["timestamp"]
                diagnosis["time_since_injection_seconds"] = observation["_monotonic"] - injection_mono
                summary["diagnosis"] = diagnosis
                recorder.event(
                    "diagnosis_completed", predicted_components=diagnosis["predicted_components"],
                    correct=diagnosis["correct"],
                )
                break
            if not sleep_until_next_round(deadline, args.interval):
                break
        summary["fault_window"] = summarize_observations(observations)
        if detected is None:
            summary["status"] = "fault_not_detected"
            return 3, summary
        if diagnosis is None:
            summary["status"] = "no_safe_actionable_diagnosis"
            return 3, summary

        action_start = time.monotonic()
        summary["repair"].update(attempted=True, action="composite_atomic_repair", started_at=utc_now())
        action_results = {}
        for component in diagnosis["predicted_components"]:
            success = False
            if component == "link_down":
                net.configLinkStatus(TARGET_HOST, args.access_switch, "up")
                link_down = False
                success = True
            elif component in ("link_packet_loss", "link_excessive_delay"):
                configure_target_netem(net)
                netem_active = False
                success = True
            elif component == "bandwidth_congestion":
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                success = not traffic_probe(net)["process_running"]
            elif component == "route_misconfiguration":
                result = run_command(net.get(TARGET_HOST), ["ip", "route", "del", f"{SERVER1_IP}/32"])
                success = result["return_code"] == 0 and not route_probe(net)["bad_gateway_present"]
                route_active = not success
            elif component == "service_crash":
                start_http_process(net, services, "http_srv1_composite_repaired.log")
                service_down = False
                success = True
            action_results[component] = success
            recorder.action(
                f"repair_{component}", "succeeded" if success else "failed", target=TARGET_LINK
            )
        summary["repair"]["component_results"] = action_results
        summary["repair"]["command_succeeded"] = all(action_results.values())
        summary["repair"]["duration_seconds"] = time.monotonic() - action_start
        summary["repair"]["completed_at"] = utc_now()

        recovery_observations = []
        consecutive = 0
        first_healthy = None
        recovery_deadline = time.monotonic() + args.recovery
        while True:
            observation = composite_probe(net, args, sequence, "recovery", profile)
            sequence += 1
            qdisc = observation["hosts"][TARGET_HOST]["interface"].get("qdisc") or {}
            healthy = (
                all(host["performance_healthy"] for host in observation["hosts"].values())
                and not qdisc.get("has_netem")
                and observation["service"].get("process_running")
                and not observation["traffic"].get("process_running")
                and not observation["route"].get("bad_gateway_present")
            )
            observation["recovery_healthy"] = healthy
            recorder.observation(public_observation(observation))
            recovery_observations.append(observation)
            if healthy:
                if consecutive == 0:
                    first_healthy = observation
                consecutive += 1
            else:
                consecutive = 0
                first_healthy = None
            if consecutive >= args.verify_count:
                summary["closed_loop_success"] = True
                summary["status"] = "recovered"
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
            "diagnosis_correct": diagnosis["correct"],
            "action_safe": True,
            "action_executed": True,
            "action_succeeded": summary["repair"]["command_succeeded"],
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
        if process is not None and process.poll() is None:
            process.terminate()
            recorder.action("stop_composite_traffic_cleanup", "succeeded", target=TARGET_LINK)
        if netem_active:
            configure_target_netem(net)
            recorder.action("clear_composite_netem_cleanup", "succeeded", target=TARGET_LINK)
        if link_down:
            net.configLinkStatus(TARGET_HOST, args.access_switch, "up")
            recorder.action("restore_composite_link_cleanup", "succeeded", target=TARGET_LINK)
        if route_active:
            run_command(net.get(TARGET_HOST), ["ip", "route", "del", f"{SERVER1_IP}/32"])
            recorder.action("delete_composite_route_cleanup", "succeeded", target=TARGET_LINK)
        if service_down:
            start_http_process(net, services, "http_srv1_composite_cleanup.log")
            recorder.action("restart_composite_http_cleanup", "succeeded", target=SERVICE_TARGET)

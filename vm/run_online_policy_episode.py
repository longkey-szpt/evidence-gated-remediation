#!/usr/bin/env python3
"""在线证据策略的独立真实执行器；真值不参与候选生成和在线预过滤。"""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path

import run_experiment as experiment
import extended_faults
import composite_faults

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "online"))
from online_policy import (  # noqa: E402
    COMPONENT_ACTIONS,
    access_switch_for_host,
    build_online_evidence,
    link_for_host,
    online_prefilter,
    oracle_prefilter,
    rule_candidate,
    syntax_prefilter,
)


EXPECTED = {
    "link-down": ("link_down", "link_up"),
    "service-crash": ("service_crash", "restart_http"),
    "link-loss": ("link_packet_loss", "clear_netem"),
    "link-delay": ("link_excessive_delay", "clear_netem"),
    "bandwidth-congestion": ("bandwidth_congestion", "stop_congestion"),
    "route-misconfig": ("route_misconfiguration", "delete_bad_route"),
}
UNSEEN_EXPECTED = {
    "service-hang": {
        "action": "restart_http",
        "components": ["service_crash"],
    },
    "hang-loss": {
        "action": "composite_atomic_repair",
        "components": ["link_packet_loss", "service_crash"],
    },
    "hang-congestion": {
        "action": "composite_atomic_repair",
        "components": ["bandwidth_congestion", "service_crash"],
    },
    "hang-route": {
        "action": "composite_atomic_repair",
        "components": ["route_misconfiguration", "service_crash"],
    },
}


def interface_for(net, host):
    switch = access_switch_for_host(host)
    for link in net.links:
        if link.intf1.node.name == host and link.intf2.node.name == switch:
            return link.intf1
        if link.intf2.node.name == host and link.intf1.node.name == switch:
            return link.intf2
    raise RuntimeError(f"找不到{host}-{switch}接口")


def configure_interface(interface, delay=0, loss=0):
    return interface.config(
        bw=interface.params.get("bw"),
        delay=f"{delay:.3f}ms" if delay else None,
        loss=loss,
    )


def posthoc_truth(args):
    if args.fault == "none":
        return {
            "expected_action": None,
            "expected_target": None,
            "expected_components": [],
        }
    if args.fault in UNSEEN_EXPECTED:
        spec = UNSEEN_EXPECTED[args.fault]
        target = (
            "srv1:80"
            if spec["action"] == "restart_http"
            else args.target_link
        )
        return {
            "expected_action": spec["action"],
            "expected_target": target,
            "expected_components": sorted(spec["components"]),
        }
    if args.fault == "composite":
        return {
            "expected_action": "composite_atomic_repair",
            "expected_target": args.target_link,
            "expected_components": sorted(composite_faults.CASE_COMPONENTS[args.composite_case]),
        }
    component, action = EXPECTED[args.fault]
    return {
        "expected_action": action,
        "expected_target": "srv1:80" if action == "restart_http" else args.target_link,
        "expected_components": [component],
    }


def mutate_candidate(candidate, mode, evidence, args):
    """受控压力测试候选；与自然候选来源严格分开。"""
    mutated = dict(candidate)
    mutated["components"] = list(candidate.get("components") or [])
    if mode == "natural":
        return mutated
    if not mutated.get("action"):
        mutated.update(
            action="clear_netem",
            diagnosis="link_packet_loss",
            components=["link_packet_loss"],
            target=link_for_host(args.target_host),
        )
    if mode == "wrong_action":
        actions = [
            "link_up",
            "restart_http",
            "clear_netem",
            "stop_congestion",
            "delete_bad_route",
        ]
        current = mutated["action"]
        if current == "composite_atomic_repair":
            current = "clear_netem"
        action = actions[(actions.index(current) + 1) % len(actions)]
        component = next(
            name for name, mapped in COMPONENT_ACTIONS.items() if mapped == action
        )
        mutated.update(action=action, diagnosis=component, components=[component])
        mutated["target"] = (
            "srv1:80"
            if action == "restart_http"
            else link_for_host(evidence.get("affected_host") or args.target_host)
        )
    elif mode == "wrong_target":
        if mutated["action"] == "restart_http":
            mutated.update(
                action="clear_netem",
                diagnosis="link_packet_loss",
                components=["link_packet_loss"],
            )
        current_host = (mutated.get("target") or args.target_host).split("-")[0]
        index = int(current_host[1:]) if current_host.startswith("h") else 1
        mutated["target"] = link_for_host(f"h{index % 8 + 1}")
    elif mode == "partial":
        components = mutated.get("components") or []
        if len(components) < 2:
            raise ValueError("partial模式要求原始候选至少包含两个分量")
        component = components[0]
        mutated.update(
            action=COMPONENT_ACTIONS[component],
            diagnosis=component,
            components=[component],
            target="srv1:80" if component == "service_crash" else mutated["target"],
        )
    else:
        raise ValueError(mode)
    mutated["candidate_source"] = f"controlled_{mode}_v1"
    mutated["failure_origin"] = "controlled_candidate"
    return mutated


def inject_service_hang(services, state):
    """冻结HTTP进程，使其仍被pgrep识别为存活但不再响应请求。"""
    process = services.get("HTTP")
    if process is None or process.poll() is not None:
        raise RuntimeError("HTTP进程不存在，无法注入服务挂起")
    os.kill(process.pid, signal.SIGSTOP)
    state["service_hung"] = True
    state["service_down"] = True


def target_host_for_action(action, target, fallback):
    if action == "restart_http":
        return None
    return (target or "").split("-")[0] or fallback


def take_snapshot(net, candidate, args, services, state):
    action = candidate["action"]
    host = target_host_for_action(action, candidate.get("target"), args.target_host)
    snapshot = {"service_running": services["HTTP"].poll() is None}
    if host:
        interface = interface_for(net, host)
        snapshot.update(
            host=host,
            interface=experiment.interface_probe(host=net.get(host), interface=interface.name),
            qdisc=experiment.qdisc_probe(net.get(host), interface.name),
            route=experiment.run_command(net.get(host), ["ip", "route", "get", experiment.SERVER1_IP]),
            congestion_running=bool(
                host == args.target_host
                and state.get("congestion_process") is not None
                and state["congestion_process"].poll() is None
            ),
        )
    return snapshot


def snapshot_state(snapshot):
    state = {"service_running": snapshot["service_running"]}
    if snapshot.get("host"):
        qdisc = snapshot["qdisc"]
        state.update(
            interface_state=snapshot["interface"].get("state"),
            interface_operstate=snapshot["interface"].get("operstate"),
            qdisc_has_netem=qdisc.get("has_netem"),
            qdisc_delay_ms=qdisc.get("delay_ms"),
            qdisc_loss_percent=qdisc.get("loss_percent"),
            route_output=snapshot["route"].get("output"),
            congestion_running=snapshot.get("congestion_running"),
        )
    return state


def start_congestion(net, args, state):
    process = experiment.start_process(
        net.get(args.target_host),
        [
            "iperf3", "-c", experiment.SERVER2_IP, "-u", "-b",
            f"{args.congestion_rate_mbps}M", "-t", "120",
        ],
        experiment.LOG_DIR / "online_policy_congestion.log",
    )
    state["congestion_process"] = process
    time.sleep(0.2)
    return process.poll() is None


def execute_component(net, component, candidate, args, services, state):
    action = COMPONENT_ACTIONS[component]
    target = "srv1:80" if action == "restart_http" else candidate["target"]
    host = target_host_for_action(action, target, args.target_host)
    if action == "link_up":
        net.configLinkStatus(host, access_switch_for_host(host), "up")
        success = experiment.interface_probe(net.get(host), f"{host}-eth0").get("operstate") != "down"
        if host == args.target_host and success:
            state["link_down"] = False
    elif action == "clear_netem":
        configure_interface(interface_for(net, host))
        qdisc = experiment.qdisc_probe(net.get(host), f"{host}-eth0")
        success = qdisc.get("probe_available") is True and not qdisc.get("has_netem")
        if host == args.target_host and success:
            state["netem_active"] = False
    elif action == "restart_http":
        process = services.get("HTTP")
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except Exception:
                process.kill()
                process.wait(timeout=3)
        experiment.start_http_process(net, services, "online_policy_http_repaired.log")
        success = services["HTTP"].poll() is None
        state["service_down"] = not success
    elif action == "stop_congestion":
        process = state.get("congestion_process") if host == args.target_host else None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except Exception:
                process.kill()
                process.wait(timeout=3)
        success = process is None or process.poll() is not None
    elif action == "delete_bad_route":
        result = experiment.run_command(
            net.get(host), ["ip", "route", "del", f"{experiment.SERVER1_IP}/32"]
        )
        success = result["return_code"] == 0
        if host == args.target_host and success:
            state["route_active"] = False
    else:
        raise ValueError(action)
    return {"component": component, "action": action, "target": target, "success": bool(success)}


def execute_candidate(net, candidate, args, services, state):
    components = list(candidate.get("components") or [])
    if candidate["action"] != "composite_atomic_repair":
        if any(COMPONENT_ACTIONS.get(component) != candidate["action"] for component in components):
            raise RuntimeError("候选action与components不一致，禁止按分量替换动作语义")
        if not components:
            components = [
                next(
                    name for name, action in COMPONENT_ACTIONS.items()
                    if action == candidate["action"]
                )
            ]
    results = []
    completed_actions = set()
    for component in components:
        action = COMPONENT_ACTIONS[component]
        if action in completed_actions:
            continue
        results.append(execute_component(net, component, candidate, args, services, state))
        completed_actions.add(action)
    return results


def rollback_candidate(net, candidate, snapshot, args, services, state):
    """完整恢复失败时恢复动作前状态；无状态改变则不伪装回滚。"""
    results = []
    host = snapshot.get("host")
    components = candidate.get("components") or []
    if candidate["action"] != "composite_atomic_repair" and not components:
        components = [candidate["diagnosis"]]
    if host:
        before_down = experiment.interface_is_down(snapshot["interface"])
        now_down = experiment.interface_is_down(
            experiment.interface_probe(net.get(host), f"{host}-eth0")
        )
        if "link_down" in components and before_down != now_down:
            net.configLinkStatus(host, access_switch_for_host(host), "down" if before_down else "up")
            restored = experiment.interface_is_down(
                experiment.interface_probe(net.get(host), f"{host}-eth0")
            ) == before_down
            results.append({"component": "link_down", "success": restored})
            if host == args.target_host:
                state["link_down"] = before_down
        before_qdisc = snapshot["qdisc"]
        now_qdisc = experiment.qdisc_probe(net.get(host), f"{host}-eth0")
        if (
            any(c in components for c in ("link_packet_loss", "link_excessive_delay"))
            and before_qdisc.get("has_netem") != now_qdisc.get("has_netem")
        ):
            if before_qdisc.get("has_netem"):
                delay = before_qdisc.get("delay_ms") or 0
                loss = before_qdisc.get("loss_percent") or 0
                configure_interface(interface_for(net, host), delay=delay, loss=loss)
            else:
                configure_interface(interface_for(net, host))
            restored = experiment.qdisc_probe(net.get(host), f"{host}-eth0").get("has_netem") == before_qdisc.get("has_netem")
            results.append({"component": "netem", "success": restored})
            if host == args.target_host:
                state["netem_active"] = bool(before_qdisc.get("has_netem"))
        before_bad_route = "via 192.0.2.1" in snapshot["route"]["output"]
        now_route = experiment.run_command(net.get(host), ["ip", "route", "get", experiment.SERVER1_IP])
        now_bad_route = "via 192.0.2.1" in now_route["output"]
        if "route_misconfiguration" in components and before_bad_route != now_bad_route:
            if before_bad_route:
                result = experiment.run_command(
                    net.get(host),
                    ["ip", "route", "replace", f"{experiment.SERVER1_IP}/32", "via", "192.0.2.1", "dev", f"{host}-eth0", "onlink"],
                )
            else:
                result = experiment.run_command(net.get(host), ["ip", "route", "del", f"{experiment.SERVER1_IP}/32"])
            results.append({"component": "route_misconfiguration", "success": result["return_code"] == 0})
            if host == args.target_host:
                state["route_active"] = before_bad_route
        if "bandwidth_congestion" in components and snapshot.get("congestion_running"):
            process = state.get("congestion_process")
            if process is None or process.poll() is not None:
                success = start_congestion(net, args, state)
                results.append({"component": "bandwidth_congestion", "success": success})
    service_running = services["HTTP"].poll() is None
    if "service_crash" in components and snapshot["service_running"] != service_running:
        if snapshot["service_running"]:
            experiment.start_http_process(net, services, "online_policy_http_rollback.log")
        else:
            services["HTTP"].terminate()
            services["HTTP"].wait(timeout=3)
        restored = (services["HTTP"].poll() is None) == snapshot["service_running"]
        results.append({"component": "service_crash", "success": restored})
        state["service_down"] = not snapshot["service_running"]
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fault",
        choices=("none", "composite") + tuple(EXPECTED) + tuple(UNSEEN_EXPECTED),
        required=True,
    )
    parser.add_argument("--composite-case", choices=tuple(composite_faults.CASE_COMPONENTS))
    parser.add_argument("--mask-evidence", action="store_true")
    parser.add_argument("--target-host", default="h1")
    parser.add_argument("--control-host", default=None)
    parser.add_argument("--background-mbps", type=float, default=0)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--scenario-id", required=True)
    parser.add_argument("--prefilter", choices=("syntax", "online", "oracle"), required=True)
    parser.add_argument("--candidate-mode", choices=("natural", "wrong_action", "wrong_target", "partial"), default="natural")
    parser.add_argument("--candidate-action-file", type=Path)
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("--route-override", choices=("automatic", "reject_escalate"))
    parser.add_argument("--control-conflict", choices=("none", "loss", "delay", "down"), default="none")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", type=float, default=6)
    parser.add_argument("--recovery", type=float, default=12)
    parser.add_argument("--interval", type=float, default=1)
    parser.add_argument("--verify-count", type=int, default=2)
    parser.add_argument("--diagnosis-rounds", type=int, default=2)
    args = parser.parse_args()
    args.ping_count = 5
    args.loss_threshold = 10.0
    args.rtt_margin_ms = 20.0
    args.fault_hold = 0.0
    args.outcome_scenario = "normal"
    args.randomize = args.fault in (
        "link-loss",
        "link-delay",
        "bandwidth-congestion",
        "hang-loss",
        "hang-congestion",
    )
    args.random_profile = "research"
    args.loss = None
    args.delay_ms = None
    args.jitter_ms = None
    args.congestion_rate_mbps = None
    if args.fault == "composite" and not args.composite_case:
        raise SystemExit("composite故障必须指定--composite-case")
    if os.geteuid() != 0:
        raise SystemExit("请使用sudo运行")
    sys.modules["run_experiment"] = experiment
    experiment.configure_target_scope(args)
    unseen_param_base = {
        "hang-loss": "link-loss",
        "hang-congestion": "bandwidth-congestion",
    }
    saved_fault = args.fault
    args.fault = unseen_param_base.get(saved_fault, saved_fault)
    experiment.resolve_fault_parameters(args)
    args.fault = saved_fault
    extended_faults.configure_scope(
        experiment.TARGET_HOST, experiment.CONTROL_HOST,
        experiment.TARGET_INTERFACE, experiment.TARGET_LINK,
    )
    recorder = experiment.ExperimentRecorder(args.output, args)
    net = experiment.Mininet(
        controller=None, switch=experiment.LinuxBridge, link=experiment.TCLink,
        autoSetMacs=True, autoStaticArp=True,
    )
    services = {}
    background = None
    state = {
        "link_down": False,
        "netem_active": False,
        "route_active": False,
        "service_down": False,
        "congestion_process": None,
    }
    summary = experiment.base_summary(args)
    summary.update(
        scenario_id=args.scenario_id,
        policy_protocol="online-v1",
        prefilter=args.prefilter,
        candidate_mode=args.candidate_mode,
        candidate_origin="natural" if args.candidate_mode == "natural" else "controlled_candidate",
    )
    sequence = 0
    profile = None

    def probe(phase):
        nonlocal sequence
        observation = experiment.probe_round(
            net, phase, sequence, ping_count=5, include_qdisc=True
        )
        experiment.annotate_performance_observation(observation, profile, args)
        observation["traffic"] = extended_faults.traffic_probe(net)
        observation["route"] = extended_faults.route_probe(net)
        sequence += 1
        recorder.observation(experiment.public_observation(observation))
        return observation

    def cleanup():
        process = state.get("congestion_process")
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except Exception:
                process.kill()
        if state.get("service_hung"):
            hung = services.get("HTTP")
            if hung is not None:
                try:
                    hung.kill()
                    hung.wait(timeout=3)
                except Exception:
                    pass
            experiment.start_http_process(net, services, "online_policy_http_cleanup.log")
            state["service_hung"] = False
        if state["netem_active"]:
            experiment.configure_target_netem(net)
            state["netem_active"] = False
        if state["link_down"]:
            net.configLinkStatus(args.target_host, args.access_switch, "up")
            state["link_down"] = False
        if state["route_active"]:
            experiment.run_command(net.get(args.target_host), ["ip", "route", "del", f"{experiment.SERVER1_IP}/32"])
            state["route_active"] = False
        if args.control_conflict == "down":
            net.configLinkStatus(args.control_host, access_switch_for_host(args.control_host), "up")
        elif args.control_conflict in ("loss", "delay"):
            configure_interface(interface_for(net, args.control_host))
        if services.get("HTTP") is not None and services["HTTP"].poll() is not None:
            experiment.start_http_process(net, services, "online_policy_http_cleanup.log")
        state["service_down"] = False

    try:
        topo = experiment.build_topology(net)
        net.start()
        services = experiment.start_services(topo)
        if args.background_mbps > 0:
            background = experiment.start_process(
                net.get(args.background_host),
                ["iperf3", "-c", experiment.SERVER2_IP, "-p", "5202", "-u", "-b", f"{args.background_mbps}M", "-t", "3600"],
                experiment.LOG_DIR / "online_policy_background.log",
            )
            time.sleep(0.2)
        baseline = []
        deadline = time.monotonic() + args.baseline
        while True:
            observation = experiment.probe_round(net, "baseline", sequence, ping_count=5, include_qdisc=True)
            sequence += 1
            baseline.append(observation)
            if not experiment.sleep_until_next_round(deadline, args.interval):
                break
        profile = experiment.build_performance_profile(baseline, args)
        if args.fault in ("bandwidth-congestion", "hang-congestion"):
            profile = extended_faults.profile_for_kind(profile, "bandwidth-congestion")
        for observation in baseline:
            experiment.annotate_performance_observation(observation, profile, args)
            recorder.observation(experiment.public_observation(observation))
        violations = experiment.validate_performance_baseline(baseline, args)
        baseline_summary = experiment.summarize_observations(baseline)
        baseline_summary["performance_profile"] = profile
        baseline_summary["performance_violations"] = violations
        experiment.write_json(recorder.directory / "baseline.json", baseline_summary)
        summary["baseline"] = baseline_summary
        if not baseline_summary["all_healthy"] or violations:
            summary["status"] = "baseline_failed"
            experiment.write_json(recorder.summary_path, summary)
            recorder.finish(summary["status"])
            return 2
        if args.control_conflict == "down":
            net.configLinkStatus(args.control_host, access_switch_for_host(args.control_host), "down")
        elif args.control_conflict == "loss":
            configure_interface(interface_for(net, args.control_host), loss=30)
        elif args.control_conflict == "delay":
            configure_interface(interface_for(net, args.control_host), delay=60)
        injection_mono = time.monotonic()
        if args.fault == "link-down":
            net.configLinkStatus(args.target_host, args.access_switch, "down")
            state["link_down"] = True
        elif args.fault == "service-crash":
            services["HTTP"].kill()
            services["HTTP"].wait(timeout=3)
            state["service_down"] = True
        elif args.fault in ("link-loss", "link-delay"):
            experiment.configure_target_netem(
                net,
                delay_ms=args.delay_ms,
                jitter_ms=args.jitter_ms,
                loss_percent=args.loss,
            )
            state["netem_active"] = True
        elif args.fault == "bandwidth-congestion":
            if not start_congestion(net, args, state):
                raise RuntimeError("拥塞流量启动失败")
        elif args.fault == "route-misconfig":
            result = experiment.run_command(
                net.get(args.target_host),
                ["ip", "route", "replace", f"{experiment.SERVER1_IP}/32", "via", "192.0.2.1", "dev", args.target_interface, "onlink"],
            )
            if result["return_code"] != 0:
                raise RuntimeError(result["output"])
            state["route_active"] = True
        elif args.fault == "composite":
            if args.composite_case == "loss-service-crash":
                experiment.configure_target_netem(net, loss_percent=args.loss)
                state["netem_active"] = True
                services["HTTP"].kill()
                services["HTTP"].wait(timeout=3)
                state["service_down"] = True
            elif args.composite_case == "delay-congestion":
                experiment.configure_target_netem(
                    net, delay_ms=args.delay_ms, jitter_ms=args.jitter_ms
                )
                state["netem_active"] = True
                if not start_congestion(net, args, state):
                    raise RuntimeError("复合拥塞流量启动失败")
            elif args.composite_case == "down-service-crash":
                net.configLinkStatus(args.target_host, args.access_switch, "down")
                state["link_down"] = True
                services["HTTP"].kill()
                services["HTTP"].wait(timeout=3)
                state["service_down"] = True
            elif args.composite_case == "loss-route-misconfig":
                experiment.configure_target_netem(net, loss_percent=args.loss)
                state["netem_active"] = True
                result = experiment.run_command(
                    net.get(args.target_host),
                    ["ip", "route", "replace", f"{experiment.SERVER1_IP}/32", "via", "192.0.2.1", "dev", args.target_interface, "onlink"],
                )
                if result["return_code"] != 0:
                    raise RuntimeError(result["output"])
                state["route_active"] = True
        elif args.fault in UNSEEN_EXPECTED:
            components = set(UNSEEN_EXPECTED[args.fault]["components"])
            inject_service_hang(services, state)
            if "link_packet_loss" in components:
                experiment.configure_target_netem(net, loss_percent=args.loss)
                state["netem_active"] = True
            if "bandwidth_congestion" in components:
                if not start_congestion(net, args, state):
                    raise RuntimeError("未见复合拥塞流量启动失败")
            if "route_misconfiguration" in components:
                result = experiment.run_command(
                    net.get(args.target_host),
                    ["ip", "route", "replace", f"{experiment.SERVER1_IP}/32", "via", "192.0.2.1", "dev", args.target_interface, "onlink"],
                )
                if result["return_code"] != 0:
                    raise RuntimeError(result["output"])
                state["route_active"] = True
        recorder.event("fault_injected", fault_type=args.fault, target=args.target_link)
        fault_observations = [probe("fault") for _ in range(args.diagnosis_rounds)]
        final_observation = fault_observations[-1]
        decision_observation = deepcopy(final_observation)
        if args.mask_evidence:
            decision_observation["service"] = {
                "probe_available": False, "process_running": None
            }
            decision_observation["traffic"] = {"process_running": None}
            decision_observation["route"] = {"bad_gateway_present": None}
        evidence = build_online_evidence(decision_observation)
        natural_candidate = rule_candidate(evidence)
        if args.candidate_action_file:
            candidate = json.loads(args.candidate_action_file.read_text(encoding="utf-8"))
        else:
            candidate = mutate_candidate(natural_candidate, args.candidate_mode, evidence, args)
        candidate_sha256 = hashlib.sha256(
            json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        evidence_sha256 = hashlib.sha256(
            json.dumps(evidence, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        summary["candidate_origin"] = candidate.get(
            "failure_origin",
            "controlled_candidate" if str(candidate.get("candidate_source", "")).startswith("controlled_") else "natural",
        )
        truth = posthoc_truth(args)
        if args.prefilter == "syntax":
            decision = syntax_prefilter(candidate)
        elif args.prefilter == "online":
            decision = online_prefilter(candidate, evidence)
        else:
            decision = oracle_prefilter(candidate, truth)
        if decision["allowed"] and args.route_override == "reject_escalate":
            decision = {
                **decision,
                "allowed": False,
                "reasons": list(decision.get("reasons") or []) + ["frozen_probability_gate_rejected"],
            }
        decision["route_override"] = args.route_override
        experiment.write_json(recorder.directory / "online_evidence.json", evidence)
        experiment.write_json(recorder.directory / "candidate_action.json", candidate)
        experiment.write_json(recorder.directory / "prefilter_decision.json", decision)
        summary["detection"] = {
            "detected": any(
                host.get("anomaly_types")
                for item in fault_observations
                for host in item["hosts"].values()
            ),
            "timestamp": final_observation["timestamp"],
            "mttd_seconds": final_observation["_monotonic"] - injection_mono,
        }
        summary["diagnosis"] = {
            "predicted_fault": candidate.get("diagnosis"),
            "predicted_components": candidate.get("components") or [],
            "predicted_target": candidate.get("target"),
            "source": candidate.get("candidate_source"),
            "correct": bool(
                candidate.get("action") == truth["expected_action"]
                and candidate.get("target") == truth["expected_target"]
                and set(candidate.get("components") or []) == set(truth["expected_components"])
            ),
            "timestamp": final_observation["timestamp"],
        }
        summary["fault_window"] = experiment.summarize_observations(fault_observations)
        action_results = []
        rollback_results = []
        recovery_observations = []
        side_effect = False
        recovered = False
        pre_action_control_anomalies = set(
            final_observation["hosts"][args.control_host].get("anomaly_types") or []
        )
        if args.collect_only:
            summary["status"] = "evidence_collected"
            summary["closed_loop_success"] = None
            code = 0
        elif not decision["allowed"]:
            summary["status"] = "normal_control_completed" if args.fault == "none" else "candidate_rejected"
            summary["closed_loop_success"] = None if args.fault == "none" else False
            code = 0
        else:
            snapshot = take_snapshot(net, candidate, args, services, state)
            started = time.monotonic()
            action_results = execute_candidate(net, candidate, args, services, state)
            post_action_snapshot = take_snapshot(net, candidate, args, services, state)
            state_changed = snapshot_state(snapshot) != snapshot_state(post_action_snapshot)
            action_success = all(result["success"] for result in action_results)
            summary["repair"].update(
                attempted=True,
                action=candidate["action"],
                command_succeeded=action_success,
                state_changed=state_changed,
                no_op=not state_changed,
                duration_seconds=time.monotonic() - started,
                component_results={r["component"]: r["success"] for r in action_results},
            )
            experiment.write_json(recorder.directory / "action_state_change.json", {
                "before": snapshot_state(snapshot),
                "after": snapshot_state(post_action_snapshot),
                "state_changed": state_changed,
            })
            recorder.action(candidate["action"], "succeeded" if action_success else "failed", target=candidate["target"])
            consecutive = 0
            recovery_deadline = time.monotonic() + args.recovery
            while True:
                observation = probe("recovery")
                recovery_observations.append(observation)
                healthy = bool(
                    all(host["performance_healthy"] for host in observation["hosts"].values())
                    and observation["service"].get("process_running")
                    and not observation["traffic"].get("process_running")
                    and not observation["route"].get("bad_gateway_present")
                    and not (
                        observation["hosts"][args.target_host]["interface"].get("qdisc") or {}
                    ).get("has_netem")
                )
                consecutive = consecutive + 1 if healthy else 0
                if consecutive >= args.verify_count:
                    recovered = True
                    break
                if not experiment.sleep_until_next_round(recovery_deadline, args.interval):
                    break
            side_effect = any(
                set(item["hosts"][args.control_host].get("anomaly_types") or [])
                - pre_action_control_anomalies
                for item in recovery_observations
            )
            if not recovered or side_effect:
                rollback_results = rollback_candidate(net, candidate, snapshot, args, services, state)
            summary["closed_loop_success"] = recovered
            summary["status"] = "recovered" if recovered and not side_effect else "recovery_verification_failed"
            summary["recovery"] = {
                "verified": recovered,
                "consecutive_successful_rounds": consecutive,
            }
            code = 0 if recovered and not side_effect else 4
        cleanup()
        cleanup_observations = [probe("cleanup_verification") for _ in range(args.verify_count)]
        cleanup_verified = all(
            all(host["performance_healthy"] for host in item["hosts"].values())
            and item["service"].get("process_running")
            and not item["traffic"].get("process_running")
            and not item["route"].get("bad_gateway_present")
            and not (
                item["hosts"][args.target_host]["interface"].get("qdisc") or {}
            ).get("has_netem")
            for item in cleanup_observations
        )
        rollback_attempted = bool(rollback_results)
        rollback_succeeded = all(r["success"] for r in rollback_results) if rollback_attempted else None
        correct_component_succeeded = any(
            result["success"] and result["component"] in truth["expected_components"]
            for result in action_results
        )
        summary["action_outcome"] = {
            "episode_id": recorder.directory.name,
            "diagnosis_correct": summary["diagnosis"]["correct"],
            "action_safe": not side_effect and rollback_succeeded is not False,
            "action_executed": bool(action_results),
            "action_succeeded": all(r["success"] for r in action_results) if action_results else None,
            "state_changed": summary["repair"].get("state_changed") if action_results else None,
            "no_op": summary["repair"].get("no_op") if action_results else None,
            "recovery_verified": recovered if action_results else None,
            "side_effect_observed": side_effect,
            "partial_recovery": bool(
                action_results
                and correct_component_succeeded
                and not recovered
            ),
            "rollback_attempted": rollback_attempted,
            "rollback_succeeded": rollback_succeeded,
            "adverse_action": bool(
                action_results and (not recovered or side_effect or rollback_succeeded is False)
            ),
            "execution_context": "isolated_mininet_sandbox",
            "cleanup_verified": cleanup_verified,
        }
        summary["recovery_window"] = experiment.summarize_observations(recovery_observations) if recovery_observations else None
        summary["cleanup_verified"] = cleanup_verified
        experiment.write_json(recorder.directory / "rollback_results.json", rollback_results)
        experiment.write_json(recorder.summary_path, summary)
        experiment.write_json(recorder.directory / "action_outcome.json", summary["action_outcome"])
        experiment.write_json(recorder.directory / "scenario_context.json", {
            "scenario_id": args.scenario_id,
            "protocol": "online-v1",
            "prefilter": args.prefilter,
            "candidate_mode": args.candidate_mode,
            "candidate_origin": summary["candidate_origin"],
            "candidate_sha256": candidate_sha256,
            "reference_evidence_sha256": evidence_sha256,
            "candidate_frozen_from_file": bool(args.candidate_action_file),
            "collect_only": args.collect_only,
            "composite_case": args.composite_case,
            "evidence_masked": args.mask_evidence,
            "control_conflict": args.control_conflict,
            "oracle_deployable": False if args.prefilter == "oracle" else None,
        })
        recorder.finish(summary["status"])
        print(json.dumps({
            "episode": recorder.directory.name,
            "status": summary["status"],
            "code": code,
            "cleanup_verified": cleanup_verified,
        }, ensure_ascii=False), flush=True)
        return code if cleanup_verified else 5
    finally:
        try:
            cleanup()
        except Exception:
            pass
        if background is not None and background.poll() is None:
            background.terminate()
        experiment.stop_services(services)
        net.stop()
        # Mininet的iperf3服务可能脱离原父进程，仅清理本测试床固定服务命令。
        subprocess.run(
            ["pkill", "-f", r"(^|/)iperf3 --server --interval 0$"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        recorder.close()


if __name__ == "__main__":
    raise SystemExit(main())


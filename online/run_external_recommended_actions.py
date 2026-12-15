#!/usr/bin/env python3
"""在Kind/OpenTelemetry中按实时证据执行推荐动作并验证恢复。"""

import argparse
import json
import os
import socket
import statistics
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

from external_policy import candidate_from_evidence, prefilter


ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "confirmatory"
KUBECTL = Path(os.environ.get("AIOps_KUBECTL", str(WORK / "external/bin/kubectl.exe")))
CONTEXT = os.environ.get("AIOps_KUBE_CONTEXT", "kind-aiops-confirmatory")


def run(command, timeout=180):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    return {"command": command, "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def kubectl(*args, timeout=180):
    return run([str(KUBECTL), "--context", CONTEXT, *args], timeout=timeout)


def kubectl_json(*args):
    result = kubectl(*args)
    if result["returncode"] != 0:
        raise RuntimeError(result["stderr"] or result["stdout"])
    return json.loads(result["stdout"])


def http_probe(count=3, port=18080, path="/"):
    statuses = []
    latencies = []
    for _ in range(count):
        started = time.perf_counter()
        try:
            response = requests.get(f"http://127.0.0.1:{port}{path}", timeout=15)
            statuses.append(response.status_code)
            latencies.append((time.perf_counter() - started) * 1000)
        except requests.RequestException:
            statuses.append(None)
            latencies.append(None)
        time.sleep(0.5)
    valid = [value for value in latencies if value is not None]
    return {
        "statuses": statuses,
        "latencies_ms": latencies,
        "median_latency_ms": statistics.median(valid) if valid else None,
        "healthy": bool(statuses and all(status is not None and status < 400 for status in statuses)),
    }


def tcp_probe(count=3):
    statuses = []
    latencies = []
    for _ in range(count):
        started = time.perf_counter()
        try:
            connection = socket.create_connection(("127.0.0.1", 18081), timeout=15)
            connection.close()
            statuses.append(True)
            latencies.append((time.perf_counter() - started) * 1000)
        except OSError:
            statuses.append(False)
            latencies.append(None)
        time.sleep(0.2)
    valid = [value for value in latencies if value is not None]
    return {
        "statuses": statuses,
        "latencies_ms": latencies,
        "median_latency_ms": statistics.median(valid) if valid else None,
        "healthy": bool(statuses and all(statuses)),
        "protocol": "tcp_connect",
    }


def checkout_probe():
    started = time.perf_counter()
    items = json.dumps([{"productId": "0PUK6V6EV0", "quantity": 1}])
    address = json.dumps({
        "streetAddress": "123 Main St",
        "city": "Testville",
        "state": "CA",
        "country": "USA",
        "zipCode": "12345",
    })
    try:
        response = requests.get(
            "http://127.0.0.1:18080/api/shipping",
            params={"itemList": items, "address": address, "currencyCode": "USD"},
            timeout=20,
        )
        return {
            "status": response.status_code,
            "latency_ms": (time.perf_counter() - started) * 1000,
            "healthy": response.status_code < 400,
            "body_prefix": response.text[:200],
            "protocol": "GET /api/shipping (frontend-shipping-quote)",
        }
    except requests.RequestException as error:
        return {
            "status": None,
            "latency_ms": (time.perf_counter() - started) * 1000,
            "healthy": False,
            "body_prefix": str(error)[:200],
            "protocol": "GET /api/shipping (frontend-shipping-quote)",
        }


def cpu_probe():
    query = 'container_cpu_usage_seconds_total{namespace="otel-demo",pod=~"ad-.*",container="ad"}'

    def counter():
        response = requests.get(
            "http://127.0.0.1:19090/api/v1/query",
            params={"query": query}, timeout=10,
        ).json()
        values = [
            float(item["value"][1])
            for item in response.get("data", {}).get("result", [])
        ]
        return sum(values) if values else None

    first = counter()
    started = time.perf_counter()
    if first is None:
        return {"available": False, "cores": None}
    time.sleep(3)
    second = counter()
    elapsed = time.perf_counter() - started
    if second is None or second < first or elapsed <= 0:
        return {"available": False, "cores": None}
    return {"available": True, "cores": max(0.0, (second - first) / elapsed)}


def live_evidence(latency_threshold_ms=None, cpu_threshold=None):
    config = kubectl_json("get", "configmap", "flagd-config", "-n", "otel-demo", "-o", "json")
    flags = {}
    for value in config.get("data", {}).values():
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            continue
        for name, definition in parsed.get("flags", {}).items():
            flags[name] = definition.get("defaultVariant")
    shipping = kubectl_json("get", "deployment", "shipping", "-n", "otel-demo", "-o", "json")
    quote_addr = None
    for container in shipping["spec"]["template"]["spec"]["containers"]:
        if container["name"] == "shipping":
            for env in container.get("env", []):
                if env["name"] == "QUOTE_ADDR":
                    quote_addr = env.get("value")
    quote = kubectl_json("get", "service", "quote", "-n", "otel-demo", "-o", "json")
    quote_port = quote["spec"]["ports"][0]["port"]
    frontend = kubectl_json("get", "deployment", "frontend", "-n", "otel-demo", "-o", "json")
    product_catalog = kubectl_json("get", "deployment", "product-catalog", "-n", "otel-demo", "-o", "json")
    product_image = next(
        container["image"]
        for container in product_catalog["spec"]["template"]["spec"]["containers"]
        if container["name"] == "product-catalog"
    )
    chaos_resources = []
    for kind in ("networkchaos", "podchaos"):
        result = kubectl("get", kind, "-A", "-o", "json")
        if result["returncode"] != 0:
            continue
        for item in json.loads(result["stdout"]).get("items", []):
            chaos_resources.append({
                "kind": item["kind"],
                "name": item["metadata"]["name"],
                "namespace": item["metadata"]["namespace"],
            })
    pods = kubectl_json("get", "pods", "-n", "otel-demo", "-o", "json")
    ready = sum(
        all(condition.get("status") == "True" for condition in pod.get("status", {}).get("conditions", []) if condition["type"] == "Ready")
        for pod in pods["items"]
    )
    pod_restarts = {
        pod["metadata"]["name"]: sum(
            status.get("restartCount", 0)
            for status in pod.get("status", {}).get("containerStatuses", [])
        )
        for pod in pods["items"]
    }
    http = http_probe()
    product_http = (
        http_probe(path="/api/products")
        if os.environ.get("AIOps_PRODUCT_PROBE") == "1"
        else None
    )
    checkout = (
        checkout_probe()
        if os.environ.get("AIOps_CHECKOUT_PROBE") == "1"
        else None
    )
    cpu = cpu_probe()
    latency_ok = (
        latency_threshold_ms is None
        or (
            http["median_latency_ms"] is not None
            and http["median_latency_ms"] <= latency_threshold_ms
        )
    )
    if product_http and latency_threshold_ms is not None:
        latency_ok = latency_ok and (
            product_http["median_latency_ms"] is not None
            and product_http["median_latency_ms"] <= latency_threshold_ms
        )
    service_http_healthy = http["healthy"] and (
        product_http is None or product_http["healthy"]
    )
    if checkout is not None:
        service_http_healthy = service_http_healthy and checkout["healthy"]
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "flag_defaults": flags,
        "quote_addr": quote_addr,
        "quote_service_port": quote_port,
        "http_healthy": service_http_healthy and latency_ok,
        "http": http,
        "product_http": product_http,
        "product_http_healthy": (
            product_http["healthy"] if product_http else None
        ),
        "checkout_probe": checkout,
        "ad_cpu_cores": cpu["cores"],
        "ad_cpu_probe_available": cpu["available"],
        "ad_cpu_high": bool(
            cpu_threshold is not None
            and cpu["cores"] is not None
            and cpu["cores"] >= cpu_threshold
        ),
        "frontend_replicas": frontend["spec"].get("replicas"),
        "frontend_available_replicas": frontend["status"].get("availableReplicas", 0),
        "product_catalog_image": product_image,
        "chaos_resources": chaos_resources,
        "ready_pods": ready,
        "pod_restarts": pod_restarts,
        "total_pods": len(pods["items"]),
    }


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def rollout(deployment):
    result = kubectl("rollout", "restart", f"deployment/{deployment}", "-n", "otel-demo")
    if result["returncode"] != 0:
        return result
    return kubectl("rollout", "status", f"deployment/{deployment}", "-n", "otel-demo", "--timeout=3m", timeout=220)


def restore_flag(config_data):
    result = kubectl("patch", "configmap", "flagd-config", "-n", "otel-demo", "--type", "merge", "-p", json.dumps({"data": config_data}))
    if result["returncode"] != 0:
        return result
    return rollout("flagd")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario-id", type=int, choices=(1, 3, 16, 17, 18, 19, 20), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output / f"scenario-{args.scenario_id:02d}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    output.mkdir(parents=True)
    scenario = yaml.safe_load((WORK / f"external/itbench/{args.scenario_id}-scenario.yaml").read_text(encoding="utf-8"))
    original_config = kubectl_json("get", "configmap", "flagd-config", "-n", "otel-demo", "-o", "json")["data"]
    original_shipping = kubectl_json("get", "deployment", "shipping", "-n", "otel-demo", "-o", "json")
    original_product_catalog = kubectl_json("get", "deployment", "product-catalog", "-n", "otel-demo", "-o", "json")
    port = subprocess.Popen([str(KUBECTL), "--context", CONTEXT, "port-forward", "svc/frontend-proxy", "18080:8080", "-n", "otel-demo"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    prometheus_port = subprocess.Popen([str(KUBECTL), "--context", CONTEXT, "port-forward", "svc/prometheus", "19090:9090", "-n", "otel-demo"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)
    logs = []
    try:
        baseline = live_evidence()
        write(output / "baseline.json", baseline)
        if not baseline["http_healthy"]:
            raise RuntimeError("基线HTTP不健康，停止注入")
        if baseline.get("chaos_resources"):
            raise RuntimeError(f"基线存在残留chaos资源，拒绝污染实验：{baseline['chaos_resources']}")
        latency_threshold = max(1000.0, (baseline["http"]["median_latency_ms"] or 1000.0) * 5)
        cpu_threshold = (
            max(0.05, baseline["ad_cpu_cores"] * 5)
            if baseline.get("ad_cpu_cores") is not None else None
        )
        injection = scenario["faults"][0]["injections"][0]
        if args.scenario_id in (1, 3):
            flag = injection["args"]["flag"]
            config = kubectl_json("get", "configmap", "flagd-config", "-n", "otel-demo", "-o", "json")["data"]
            changed = {}
            for key, value in config.items():
                try:
                    parsed = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    changed[key] = value
                    continue
                if flag["name"] in parsed.get("flags", {}):
                    parsed["flags"][flag["name"]]["defaultVariant"] = flag["state"]
                changed[key] = json.dumps(parsed)
            logs.append(kubectl("patch", "configmap", "flagd-config", "-n", "otel-demo", "--type", "merge", "-p", json.dumps({"data": changed})))
            post_injection = scenario["faults"][0].get("waitFor", {}).get("postInjection", [])
            for step in post_injection:
                if step.get("id") == "restart-kubernetes-workload":
                    deployment = step["args"]["kubernetesObject"]["metadata"]["name"]
                    logs.append(rollout(deployment))
        elif args.scenario_id == 16:
            value = injection["args"]["container"]["env"]["value"]
            logs.append(kubectl("set", "env", "deployment/shipping", f"QUOTE_ADDR={value}", "-n", "otel-demo"))
            logs.append(kubectl("rollout", "status", "deployment/shipping", "-n", "otel-demo", "--timeout=3m", timeout=220))
        elif args.scenario_id in (17, 18, 19):
            resource = injection["args"]["kubernetesObject"]
            chaos_type = injection["args"]["scheduleSpec"]["type"]
            spec_key = chaos_type[0].lower() + chaos_type[1:]
            manifest = {
                "apiVersion": resource["apiVersion"],
                "kind": chaos_type,
                "metadata": resource["metadata"],
                "spec": injection["args"]["scheduleSpec"][spec_key],
            }
            write(output / "injection_resource.json", manifest)
            logs.append(kubectl("apply", "-f", str(output / "injection_resource.json")))
            write(output / "injection_logs.json", logs)
            if logs[-1]["returncode"] != 0:
                raise RuntimeError(f"Chaos资源注入失败：{logs[-1]['stderr']}")
        else:
            logs.append(kubectl("set", "image", "deployment/product-catalog", "product-catalog=ghcr.io/open-telemetry/demo:nonexistent", "-n", "otel-demo"))
        observation_window = []
        deadline = time.monotonic() + 60
        while True:
            evidence = live_evidence(latency_threshold, cpu_threshold)
            evidence["baseline_quote_addr"] = baseline.get("quote_addr")
            evidence["baseline_product_catalog_image"] = next(
                container["image"]
                for container in original_product_catalog["spec"]["template"]["spec"]["containers"]
                if container["name"] == "product-catalog"
            )
            evidence["baseline_ready_pods"] = baseline.get("ready_pods")
            evidence["baseline_pod_restarts"] = baseline.get("pod_restarts") or {}
            evidence["pod_restarts_increased"] = any(
                count > (evidence["baseline_pod_restarts"].get(name, 0))
                for name, count in (evidence.get("pod_restarts") or {}).items()
            )
            observation_window.append(evidence)
            candidate = candidate_from_evidence(evidence)
            if prefilter(candidate, evidence)["allowed"] or time.monotonic() >= deadline:
                break
            time.sleep(5)
        write(output / "fault_observation_window.json", observation_window)
        write(output / "evidence_before_action.json", evidence)
        candidate = candidate_from_evidence(evidence)
        decision = prefilter(candidate, evidence)
        write(output / "candidate_action.json", candidate)
        write(output / "prefilter_decision.json", decision)
        action_result = {"executed": False, "succeeded": None, "logs": []}
        if decision["allowed"]:
            action_result["executed"] = True
            if candidate["action"] == "fix_quote_port_configuration":
                result = kubectl("set", "env", "deployment/shipping", f"QUOTE_ADDR={candidate['desired_quote_addr']}", "-n", "otel-demo")
                action_result["logs"].append(result)
                action_result["logs"].append(kubectl("rollout", "status", "deployment/shipping", "-n", "otel-demo", "--timeout=3m", timeout=220))
            elif candidate["action"] == "set_up_autoscaler":
                action_result["logs"].append(kubectl("autoscale", "deployment", "frontend", "-n", "otel-demo", f"--min={candidate['min_replicas']}", f"--max={candidate['max_replicas']}", f"--cpu-percent={candidate['cpu_percent']}"))
                action_result["logs"].append(kubectl("get", "hpa", "frontend", "-n", "otel-demo", "-o", "json"))
            elif candidate["action"] == "disable_feature_flag":
                config = kubectl_json("get", "configmap", "flagd-config", "-n", "otel-demo", "-o", "json")["data"]
                changed = {}
                for key, value in config.items():
                    try:
                        parsed = json.loads(value)
                    except (json.JSONDecodeError, TypeError):
                        changed[key] = value
                        continue
                    parsed["flags"][candidate["target"]]["defaultVariant"] = "off"
                    changed[key] = json.dumps(parsed)
                action_result["logs"].append(kubectl("patch", "configmap", "flagd-config", "-n", "otel-demo", "--type", "merge", "-p", json.dumps({"data": changed})))
                action_result["logs"].append(rollout("flagd"))
            elif candidate["action"] == "remove_chaos_resource":
                action_result["logs"].append(kubectl("delete", candidate["kind"], candidate["target"], "-n", candidate["namespace"], "--wait=false"))
            elif candidate["action"] == "fix_container_image":
                action_result["logs"].append(kubectl("set", "image", "deployment/product-catalog", f"product-catalog={candidate['desired_image']}", "-n", "otel-demo"))
                action_result["logs"].append(kubectl("rollout", "status", "deployment/product-catalog", "-n", "otel-demo", "--timeout=3m", timeout=220))
            action_result["succeeded"] = all(item["returncode"] == 0 for item in action_result["logs"])
        recovery_observations = []
        recovered = False
        for _ in range(12):
            time.sleep(5)
            observation = live_evidence(latency_threshold, cpu_threshold)
            recovery_observations.append(observation)
            latency_ok = observation["http"]["median_latency_ms"] is not None and observation["http"]["median_latency_ms"] <= latency_threshold
            target_ok = True
            if candidate["action"] == "fix_quote_port_configuration":
                target_ok = observation["quote_addr"] == candidate["desired_quote_addr"]
            elif candidate["action"] == "disable_feature_flag":
                target_ok = (
                    observation["flag_defaults"].get(candidate["target"]) == "off"
                    and not observation.get("ad_cpu_high")
                )
            elif candidate["action"] == "set_up_autoscaler":
                target_ok = kubectl("get", "hpa", "frontend", "-n", "otel-demo")["returncode"] == 0
            elif candidate["action"] == "remove_chaos_resource":
                target_ok = kubectl("get", candidate["kind"], candidate["target"], "-n", candidate["namespace"])["returncode"] != 0
                target_ok = target_ok and observation["ready_pods"] >= evidence["baseline_ready_pods"]
            elif candidate["action"] == "fix_container_image":
                target_ok = (
                    observation["product_catalog_image"] == candidate["desired_image"]
                    and observation["ready_pods"] >= evidence["baseline_ready_pods"]
                )
            recovered = bool(decision["allowed"] and action_result["succeeded"] and observation["http_healthy"] and latency_ok and target_ok)
            if recovered:
                break
        write(output / "action_result.json", action_result)
        write(output / "recovery_observations.json", recovery_observations)
        cleanup_logs = []
        if args.scenario_id == 1:
            cleanup_logs.append(kubectl("delete", "hpa", "frontend", "-n", "otel-demo", "--ignore-not-found"))
            cleanup_logs.append(restore_flag(original_config))
            cleanup_logs.append(rollout("load-generator"))
        elif args.scenario_id == 3:
            cleanup_logs.append(restore_flag(original_config))
        elif args.scenario_id == 16:
            original_addr = next(env["value"] for container in original_shipping["spec"]["template"]["spec"]["containers"] if container["name"] == "shipping" for env in container.get("env", []) if env["name"] == "QUOTE_ADDR")
            cleanup_logs.append(kubectl("set", "env", "deployment/shipping", f"QUOTE_ADDR={original_addr}", "-n", "otel-demo"))
            cleanup_logs.append(kubectl("rollout", "status", "deployment/shipping", "-n", "otel-demo", "--timeout=3m", timeout=220))
        elif args.scenario_id in (17, 18, 19):
            resource = injection["args"]["kubernetesObject"]
            cleanup_kind = injection["args"]["scheduleSpec"]["type"].lower()
            chaos_name = resource["metadata"]["name"]
            chaos_namespace = resource["metadata"]["namespace"]
            cleanup_logs.append(kubectl(
                "delete", cleanup_kind, chaos_name,
                "-n", chaos_namespace,
                "--ignore-not-found", "--wait=false",
            ))
            time.sleep(5)
            remaining = kubectl("get", cleanup_kind, chaos_name, "-n", chaos_namespace)
            if remaining["returncode"] == 0:
                cleanup_logs.append(kubectl(
                    "patch", cleanup_kind, chaos_name, "-n", chaos_namespace,
                    "-p", '{"metadata":{"finalizers":[]}}', "--type=merge",
                ))
                time.sleep(3)
        else:
            original_image = next(
                container["image"]
                for container in original_product_catalog["spec"]["template"]["spec"]["containers"]
                if container["name"] == "product-catalog"
            )
            cleanup_logs.append(kubectl("set", "image", "deployment/product-catalog", f"product-catalog={original_image}", "-n", "otel-demo"))
            cleanup_logs.append(kubectl("rollout", "status", "deployment/product-catalog", "-n", "otel-demo", "--timeout=3m", timeout=220))
        time.sleep(5)
        cleanup_evidence = live_evidence()
        chaos_cleared = not cleanup_evidence.get("chaos_resources")
        cleanup_verified = cleanup_evidence["http_healthy"] and (
            chaos_cleared if args.scenario_id in (17, 18, 19) else True
        )
        write(output / "cleanup.json", {"logs": cleanup_logs, "evidence": cleanup_evidence, "verified": cleanup_verified})
        summary = {
            "scenario_id": args.scenario_id,
            "candidate_action": candidate["action"],
            "action_executed": action_result["executed"],
            "action_succeeded": action_result["succeeded"],
            "recovered": recovered,
            "cleanup_verified": cleanup_verified,
            "validation": "live Kubernetes evidence + candidate action + target-state and frontend HTTP verification",
            "groundtruth_used_for_decision": False,
        }
        write(output / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        return 0 if recovered and cleanup_verified else 4
    finally:
        port.terminate()
        prometheus_port.terminate()


if __name__ == "__main__":
    raise SystemExit(main())


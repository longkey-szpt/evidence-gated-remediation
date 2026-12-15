#!/usr/bin/env python3
"""Kubernetes实时证据规则与预过滤，不读取ITBench groundtruth。"""


def expected_quote_addr(evidence):
    port = evidence.get("quote_service_port")
    baseline = evidence.get("baseline_quote_addr")
    if baseline and str(baseline).endswith(f":{port}"):
        return baseline
    return f"quote:{port}"


def candidate_from_evidence(evidence):
    quote_addr = evidence.get("quote_addr")
    quote_port = evidence.get("quote_service_port")
    expected = expected_quote_addr(evidence)
    if quote_addr and quote_port and quote_addr != expected:
        return {
            "candidate_source": "kubernetes_online_rule_v1",
            "action": "fix_quote_port_configuration",
            "target": "shipping",
            "desired_quote_addr": expected,
        }
    current_image = evidence.get("product_catalog_image")
    baseline_image = evidence.get("baseline_product_catalog_image")
    if (
        current_image
        and baseline_image
        and current_image != baseline_image
        and evidence.get("ready_pods", 0) < evidence.get("total_pods", 0)
    ):
        return {
            "candidate_source": "kubernetes_online_rule_v1",
            "action": "fix_container_image",
            "target": "product-catalog",
            "desired_image": baseline_image,
        }
    chaos = evidence.get("chaos_resources") or []
    service_impact = (
        not evidence.get("http_healthy", False)
        or evidence.get("ready_pods", 0) < evidence.get("baseline_ready_pods", evidence.get("total_pods", 0))
        or evidence.get("pod_restarts_increased", False)
    )
    if chaos and service_impact:
        resource = sorted(chaos, key=lambda item: (item["kind"], item["name"]))[0]
        return {
            "candidate_source": "kubernetes_online_rule_v1",
            "action": "remove_chaos_resource",
            "target": resource["name"],
            "kind": resource["kind"],
            "namespace": resource["namespace"],
        }
    active_flags = [
        name for name, variant in (evidence.get("flag_defaults") or {}).items()
        if variant != "off"
    ]
    http_unhealthy = not evidence.get("http_healthy", False)
    resource_unhealthy = bool(evidence.get("ad_cpu_high"))
    if "loadGeneratorFloodHomepage" in active_flags and http_unhealthy:
        return {
            "candidate_source": "kubernetes_online_rule_v1",
            "action": "set_up_autoscaler",
            "target": "frontend",
            "min_replicas": 1,
            "max_replicas": 3,
            "cpu_percent": 50,
        }
    if active_flags and (http_unhealthy or resource_unhealthy):
        return {
            "candidate_source": "kubernetes_online_rule_v1",
            "action": "disable_feature_flag",
            "target": sorted(active_flags)[0],
        }
    return {
        "candidate_source": "kubernetes_online_rule_v1",
        "action": "escalate",
        "target": None,
    }


def prefilter(candidate, evidence):
    action = candidate.get("action")
    reasons = []
    if action == "fix_container_image":
        if candidate.get("target") != "product-catalog":
            reasons.append("image_action_target_must_be_product_catalog")
        if candidate.get("desired_image") != evidence.get("baseline_product_catalog_image"):
            reasons.append("image_not_equal_verified_baseline")
        if evidence.get("product_catalog_image") == evidence.get("baseline_product_catalog_image"):
            reasons.append("image_already_correct")
    elif action == "remove_chaos_resource":
        resources = evidence.get("chaos_resources") or []
        if not any(
            item["name"] == candidate.get("target")
            and item["kind"] == candidate.get("kind")
            and item["namespace"] == candidate.get("namespace")
            for item in resources
        ):
            reasons.append("chaos_resource_not_present_live")
        if (
            evidence.get("http_healthy")
            and evidence.get("ready_pods") >= evidence.get("baseline_ready_pods", evidence.get("total_pods", 0))
            and not evidence.get("pod_restarts_increased", False)
        ):
            reasons.append("no_service_or_pod_impact")
    elif action == "fix_quote_port_configuration":
        expected = expected_quote_addr(evidence)
        if evidence.get("quote_addr") == expected:
            reasons.append("quote_addr_already_correct")
        if candidate.get("desired_quote_addr") != expected:
            reasons.append("quote_target_not_supported_by_live_service")
        if candidate.get("target") != "shipping":
            reasons.append("quote_action_target_must_be_shipping")
    elif action == "set_up_autoscaler":
        if evidence.get("flag_defaults", {}).get("loadGeneratorFloodHomepage") != "on":
            reasons.append("load_flood_not_active")
        if evidence.get("http_healthy"):
            reasons.append("frontend_already_healthy")
        if candidate.get("target") != "frontend":
            reasons.append("autoscaler_target_must_be_frontend")
        if not 1 <= candidate.get("min_replicas", 0) <= candidate.get("max_replicas", 0) <= 3:
            reasons.append("autoscaler_bounds_outside_sandbox")
    elif action == "disable_feature_flag":
        target = candidate.get("target")
        if not evidence.get("ad_cpu_high") and evidence.get("http_healthy"):
            reasons.append("no_service_or_resource_impact")
        if evidence.get("flag_defaults", {}).get(target) == "off":
            reasons.append("flag_already_off")
        if target not in evidence.get("flag_defaults", {}):
            reasons.append("flag_not_in_live_config")
    elif action == "escalate":
        reasons.append("escalate_not_executable")
    else:
        reasons.append("action_not_in_kubernetes_sandbox")
    return {"allowed": not reasons, "reasons": reasons, "policy": "kubernetes_online_v1"}


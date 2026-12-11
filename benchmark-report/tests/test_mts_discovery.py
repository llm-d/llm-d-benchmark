"""Tests for pure StackRecord -> MetricTimeSeries target and hardware discovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from llmd_benchmark_report.artifacts.metric_time_series.discovery import (
    resolve_targets_from_objects,
    resolve_targets_from_snapshot,
    resolve_targets_from_stack_record,
)
from llmd_benchmark_report.artifacts.stack_record.collector.api import (
    SnapshotUpdate,
    build_k8s_stack_record,
)
from llmd_benchmark_report.artifacts.stack_record.collector.k8s_client import (
    RawClusterSnapshot,
)

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "stack_record_golden"


def _pod(
    name: str = "vllm-0",
    namespace: str = "bench-ns",
    *,
    uid: str = "uid-pod-1",
    pod_ip: str | None = "10.244.0.15",
    node_name: str = "gke-h100-node-01",
    labels: dict[str, str] | None = None,
    annotations: dict[str, str] | None = None,
    ports: list[dict[str, Any]] | None = None,
    args: list[str] | None = None,
    resources: dict[str, Any] | None = None,
    phase: str = "Running",
    deletion_timestamp: str | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "name": name,
        "namespace": namespace,
        "uid": uid,
        "labels": labels or {"app": "vllm"},
    }
    if annotations is not None:
        meta["annotations"] = annotations
    if deletion_timestamp is not None:
        meta["deletionTimestamp"] = deletion_timestamp
    container: dict[str, Any] = {"name": "vllm", "image": "vllm/vllm-openai:v0.11.0"}
    if ports is not None:
        container["ports"] = ports
    if args is not None:
        container["args"] = args
    if resources is not None:
        container["resources"] = resources
    status: dict[str, Any] = {"phase": phase}
    if pod_ip is not None:
        status["podIP"] = pod_ip
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": meta,
        "spec": {"nodeName": node_name, "containers": [container]},
        "status": status,
    }


def _gke_node(
    name: str = "gke-h100-node-01",
    *,
    uid: str = "uid-node-1",
    project: str = "proj-bench-dev",
    zone: str = "us-central1-a",
    accelerator_label: str = "cloud.google.com/gke-accelerator",
    accelerator_model: str = "nvidia-h100-80gb",
    capacity_key: str = "nvidia.com/gpu",
    capacity_val: str = "8",
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": name,
            "uid": uid,
            "labels": {
                "topology.kubernetes.io/zone": zone,
                accelerator_label: accelerator_model,
            },
        },
        "spec": {"providerID": f"gce://{project}/{zone}/{name}"},
        "status": {
            "capacity": {capacity_key: capacity_val},
            "nodeInfo": {"kubeletVersion": "v1.32.2-gke.1297000"},
        },
    }


def test_pod_annotations_opt_in_and_opt_out() -> None:
    opted_in = _pod(
        "vllm-ann",
        uid="uid-1",
        annotations={
            "prometheus.io/scrape": "true",
            "prometheus.io/port": "9100",
            "prometheus.io/path": "custom/metrics",
            "prometheus.io/scheme": "https",
        },
    )
    opted_out = _pod(
        "vllm-disabled",
        uid="uid-2",
        ports=[{"name": "metrics", "containerPort": 8000}],
        annotations={"prometheus.io/scrape": "false"},
    )
    plan = resolve_targets_from_objects([opted_in, opted_out], salt="test-salt")
    assert len(plan.direct_targets) == 1
    tgt = plan.direct_targets[0]
    assert tgt.endpoint == "https://10.244.0.15:9100/custom/metrics"
    assert tgt.discovery_method == "pod-annotation"
    # Opaque target ID must never embed raw pod or namespace names.
    assert "vllm-ann" not in tgt.target_id
    assert "bench-ns" not in tgt.target_id
    assert tgt.default_labels == {
        "instance": "10.244.0.15:9100",
        "pod": "vllm-ann",
        "namespace": "bench-ns",
        "node": "gke-h100-node-01",
    }

    assert len(plan.unresolved_pods) == 1
    assert plan.unresolved_pods[0].object_ref["name"] == "vllm-disabled"
    assert plan.unresolved_pods[0].reason == "scrape_disabled_annotation"


def test_pod_monitor_and_gmp_pod_monitoring_resolution() -> None:
    pod = _pod(
        "vllm-mon",
        labels={"app": "vllm", "tier": "decode"},
        ports=[
            {"name": "http", "containerPort": 8000},
            {"name": "metrics", "containerPort": 9401},
        ],
    )
    pod_monitor = {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PodMonitor",
        "metadata": {"name": "vllm-pm", "namespace": "monitoring"},
        "spec": {
            "namespaceSelector": {"any": True},
            "selector": {
                "matchLabels": {"app": "vllm"},
                "matchExpressions": [
                    {"key": "tier", "operator": "In", "values": ["decode"]}
                ],
            },
            "podMetricsEndpoints": [
                {"port": "metrics", "path": "/v1/metrics", "interval": "15s"}
            ],
        },
    }
    plan = resolve_targets_from_objects([pod], selected_objects=[pod, pod_monitor])
    assert len(plan.direct_targets) == 1
    assert plan.direct_targets[0].endpoint == "http://10.244.0.15:9401/v1/metrics"
    assert plan.direct_targets[0].interval_seconds == 15.0
    assert plan.direct_targets[0].discovery_method == "pod-monitor"

    gmp_pm = {
        "apiVersion": "monitoring.googleapis.com/v1",
        "kind": "PodMonitoring",
        "metadata": {"name": "vllm-gmp", "namespace": "bench-ns"},
        "spec": {
            "selector": {"matchLabels": {"app": "vllm"}},
            "endpoints": [{"port": 9401, "path": "/metrics", "interval": "10s"}],
        },
    }
    plan_gmp = resolve_targets_from_objects([pod], selected_objects=[pod, gmp_pm])
    assert len(plan_gmp.direct_targets) == 1
    assert plan_gmp.direct_targets[0].discovery_method == "gmp-pod-monitoring"
    assert plan_gmp.direct_targets[0].interval_seconds == 10.0


def test_service_monitor_service_and_inference_pool_fallbacks() -> None:
    pod = _pod(
        "vllm-sm",
        labels={"llm-d.ai/model": "qwen3"},
        ports=[{"name": "api", "containerPort": 8080}],
    )
    svc = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": "vllm-svc",
            "namespace": "bench-ns",
            "labels": {"scrape": "yes"},
        },
        "spec": {
            "selector": {"llm-d.ai/model": "qwen3"},
            "ports": [{"name": "http", "port": 80, "targetPort": "api"}],
        },
    }
    sm = {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "ServiceMonitor",
        "metadata": {"name": "vllm-sm", "namespace": "bench-ns"},
        "spec": {
            "selector": {"matchLabels": {"scrape": "yes"}},
            "endpoints": [{"port": "http", "path": "/metrics", "interval": "30s"}],
        },
    }
    plan_sm = resolve_targets_from_objects([pod], selected_objects=[pod, svc, sm])
    assert len(plan_sm.direct_targets) == 1
    assert plan_sm.direct_targets[0].endpoint == "http://10.244.0.15:8080/metrics"
    assert plan_sm.direct_targets[0].discovery_method == "service-monitor"
    assert plan_sm.direct_targets[0].interval_seconds == 30.0

    # Without ServiceMonitor, InferencePool supplies targetPortNumber even when Pod declares no ports.
    pod_no_ports = _pod("vllm-pool", labels={"llm-d.ai/model": "qwen3"})
    pool = {
        "apiVersion": "inference.networking.x-k8s.io/v1alpha2",
        "kind": "InferencePool",
        "metadata": {"name": "qwen3-pool", "namespace": "bench-ns"},
        "spec": {"selector": {"llm-d.ai/model": "qwen3"}, "targetPortNumber": 8000},
    }
    plan_pool = resolve_targets_from_objects(
        [pod_no_ports], selected_objects=[pod_no_ports, pool]
    )
    assert len(plan_pool.direct_targets) == 1
    assert plan_pool.direct_targets[0].endpoint == "http://10.244.0.15:8000/metrics"
    assert plan_pool.direct_targets[0].discovery_method == "inference-pool-port"


def test_grpc_only_service_is_skipped_and_arg_port_plus_ipv6_supported() -> None:
    epp_pod = _pod("epp-0", labels={"app": "epp"})
    grpc_svc = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": "epp-svc", "namespace": "bench-ns"},
        "spec": {
            "selector": {"app": "epp"},
            "ports": [{"name": "grpc", "port": 9002, "targetPort": 9002}],
        },
    }
    plan_grpc = resolve_targets_from_objects(
        [epp_pod], selected_objects=[epp_pod, grpc_svc]
    )
    assert plan_grpc.direct_targets == ()
    assert len(plan_grpc.unresolved_pods) == 1
    assert plan_grpc.unresolved_pods[0].reason == "no_metrics_port"

    vllm_ipv6 = _pod(
        "vllm-v6",
        pod_ip="fd00:10::15",
        args=["exec vllm serve Qwen/Qwen3 --port 8081"],
    )
    plan_v6 = resolve_targets_from_objects([vllm_ipv6])
    assert len(plan_v6.direct_targets) == 1
    assert plan_v6.direct_targets[0].endpoint == "http://[fd00:10::15]:8081/metrics"
    assert plan_v6.direct_targets[0].discovery_method == "container-arg-port"


def test_stale_pod_transitions_preserve_matching_target_id_without_pod_ip() -> None:
    live_pod = _pod(
        "vllm-0", uid="uid-pod-live", ports=[{"name": "metrics", "containerPort": 8000}]
    )
    # Terminating copy with podIP cleared still produces the exact same target_id.
    term_pod = _pod(
        "vllm-0",
        uid="uid-pod-live",
        pod_ip=None,
        ports=[{"name": "metrics", "containerPort": 8000}],
        deletion_timestamp="2026-12-11T10:05:00Z",
    )
    plan_live = resolve_targets_from_objects([live_pod], salt="same-salt")
    assert len(plan_live.direct_targets) == 1
    live_tid = plan_live.direct_targets[0].target_id

    snap = RawClusterSnapshot(objects=[term_pod])
    update = SnapshotUpdate(
        snapshot=snap,
        active_objects={},
        selected_objects={"uid:uid-pod-live": term_pod},
        stale_objects={"uid:uid-pod-live": term_pod},
        resolved=True,
    )
    plan_stale = resolve_targets_from_snapshot(update, salt="same-salt")
    assert plan_stale.direct_targets == ()
    assert len(plan_stale.stale_targets) == 1
    assert plan_stale.stale_targets[0].reason == "terminating"
    assert live_tid in plan_stale.stale_targets[0].target_ids


def test_gke_gpu_tpu_and_non_gke_hardware_hints() -> None:
    gpu_pod = _pod(
        "vllm-gpu", node_name="gke-h100-node-01", ports=[{"containerPort": 8000}]
    )
    gpu_node = _gke_node("gke-h100-node-01")
    plan_gpu = resolve_targets_from_objects(
        [gpu_pod], selected_objects=[gpu_pod, gpu_node], salt="s1"
    )
    assert len(plan_gpu.hardware_hints) == 1
    hint = plan_gpu.hardware_hints[0]
    assert hint.provider == "gke-gmp"
    assert hint.accelerator_kind == "gpu"
    assert hint.accelerator_models == ("nvidia-h100-80gb",)
    assert hint.project_id == "proj-bench-dev"
    assert hint.location == "us-central1-a"
    assert len(hint.node_targets) == 1
    assert hint.node_targets[0].collector == "google-managed-prometheus"
    assert "gke-h100-node-01" not in hint.node_targets[0].target_id

    tpu_pod = _pod(
        "vllm-tpu",
        node_name="gke-tpu-node-01",
        ports=[{"containerPort": 8000}],
        resources={"limits": {"google.com/tpu": "4"}},
    )
    tpu_node = _gke_node(
        "gke-tpu-node-01",
        uid="uid-node-tpu",
        accelerator_label="cloud.google.com/gke-tpu-accelerator",
        accelerator_model="tpu-v5p-slice",
        capacity_key="google.com/tpu",
        capacity_val="4",
    )
    plan_tpu = resolve_targets_from_objects(
        [tpu_pod], selected_objects=[tpu_pod, tpu_node], salt="s1"
    )
    assert len(plan_tpu.hardware_hints) == 1
    assert plan_tpu.hardware_hints[0].accelerator_kind == "tpu"
    assert plan_tpu.hardware_hints[0].accelerator_models == ("tpu-v5p-slice",)

    # Non-GKE node (AWS EKS) produces no GKE hint.
    eks_node = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {"name": "ip-10-0-1-5.ec2.internal", "uid": "uid-eks"},
        "spec": {"providerID": "aws:///us-east-1a/i-0123456789"},
        "status": {"nodeInfo": {"kubeletVersion": "v1.31.0-eks-1234"}},
    }
    eks_pod = _pod(
        "vllm-eks",
        node_name="ip-10-0-1-5.ec2.internal",
        ports=[{"containerPort": 8000}],
    )
    plan_eks = resolve_targets_from_objects(
        [eks_pod], selected_objects=[eks_pod, eks_node]
    )
    assert plan_eks.hardware_hints == ()


def test_resolve_targets_against_golden_single_node_vllm_fixture() -> None:
    raw_docs = [
        d
        for d in yaml.safe_load_all(
            (GOLDEN_DIR / "01_single_node_vllm" / "input.yaml").read_text()
        )
        if isinstance(d, dict)
    ]
    nodes = [d for d in raw_docs if d.get("kind") == "Node"]
    objs = [d for d in raw_docs if d.get("kind") != "Node"]
    raw_sr = build_k8s_stack_record(
        RawClusterSnapshot(objects=objs, nodes=nodes),
        target_url="http://vllm-qwen3-svc.bench-single-vllm.svc.cluster.local:8000",
        scrub=False,
    )
    plan = resolve_targets_from_stack_record(raw_sr, salt="golden-salt")
    assert len(plan.direct_targets) == 1
    assert plan.direct_targets[0].endpoint == "http://10.200.0.15:8000/metrics"
    assert plan.direct_targets[0].discovery_method == "service-target-port"
    assert len(plan.hardware_hints) == 1
    assert plan.hardware_hints[0].accelerator_kind == "gpu"
    assert plan.hardware_hints[0].project_id == "proj-bench-dev"

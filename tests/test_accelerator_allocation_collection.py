"""Accelerator counts come from DRA claims and extended resources, never from one alone.

On a Dynamic Resource Allocation cluster the pod spec requests no
``nvidia.com/gpu``; the GPUs live in a ResourceClaim. Counting only container
requests yields zero accelerator-hours there, so collect_accelerator_allocation() reads both and
records where each pod's count came from.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import PodStartupTimes

HARNESS_DIR = Path(__file__).resolve().parent.parent / "workload" / "harnesses"
COLLECT_METRICS = HARNESS_DIR / "collect_metrics.sh"
ACCELERATOR_ACCOUNTING = HARNESS_DIR / "accelerator_accounting.py"

_FAKE_KUBECTL = """#!/usr/bin/env bash
if [[ "$*" == *"get pods"* ]]; then
  cat "$PODS_PAYLOAD"
elif [[ "$*" == *"get resourceclaims"* ]]; then
  if [[ "${CLAIMS_FAIL:-0}" == "1" ]]; then
    echo "resourceclaims is forbidden" >&2
    exit 1
  fi
  cat "$CLAIMS_PAYLOAD"
else
  echo '{"items":[]}'
fi
"""


def _pod(
    name: str,
    *,
    node: str = "node-1",
    ready: bool = True,
    model: str = "m",
    accelerators: str | None = None,
    claims: list[str] | None = None,
    labels: dict | None = None,
    init_accelerators: str | None = None,
    sidecar_init_accelerators: str | None = None,
) -> dict:
    status: dict = {
        "phase": "Running",
        "conditions": [
            {
                "type": "PodScheduled",
                "status": "True",
                "lastTransitionTime": "2026-10-01T00:00:30Z",
            },
            {
                "type": "Ready",
                "status": "True" if ready else "False",
                "lastTransitionTime": "2026-10-01T00:05:30Z",
            },
        ],
    }
    if claims:
        status["resourceClaimStatuses"] = [
            {"name": "accelerators", "resourceClaimName": claim} for claim in claims
        ]
    spec: dict = {
        "nodeName": node,
        "containers": [{"name": "vllm", "resources": {}}],
    }
    if accelerators is not None:
        spec["containers"][0]["resources"] = {
            "requests": {"nvidia.com/gpu": accelerators},
            "limits": {"nvidia.com/gpu": accelerators},
        }
    if init_accelerators is not None or sidecar_init_accelerators is not None:
        init = spec.setdefault("initContainers", [])
        if init_accelerators is not None:
            init.append(
                {
                    "name": "setup",
                    "resources": {
                        "requests": {"nvidia.com/gpu": init_accelerators},
                        "limits": {"nvidia.com/gpu": init_accelerators},
                    },
                }
            )
        if sidecar_init_accelerators is not None:
            init.append(
                {
                    "name": "sidecar",
                    "restartPolicy": "Always",
                    "resources": {
                        "requests": {"nvidia.com/gpu": sidecar_init_accelerators},
                        "limits": {"nvidia.com/gpu": sidecar_init_accelerators},
                    },
                }
            )
    pod_labels = {"llm-d.ai/model": model, "llm-d.ai/role": "decode"}
    if labels is not None:
        pod_labels = labels
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": "2026-10-01T00:00:00Z",
            "labels": pod_labels,
        },
        "spec": spec,
        "status": status,
    }


def _result(request: str, driver: str, device: str) -> dict:
    # resource.k8s.io/v1 allocation results. ``pool`` is the node name on some
    # clusters, so it must never drive classification.
    return {
        "request": request,
        "driver": driver,
        "pool": "worker-node-1",
        "device": device,
    }


def _claim(
    name: str,
    device_class: str | None = None,
    devices: int = 1,
    *,
    request_name: str = "gpu",
    requests: list[dict] | None = None,
    results: list[dict] | None = None,
) -> dict:
    """A real ``resource.k8s.io/v1`` ResourceClaim shape.

    ``deviceClassName`` lives under ``spec.devices.requests[].exactly`` (or
    ``firstAvailable[]``); the allocation carries opaque driver config whose
    ``requests`` are plain strings -- shapes the collector must survive
    unchanged. With ``device_class=None`` the request uses inline
    ``deviceRequest`` constraints, so only the allocating driver can classify.
    """
    if requests is None:
        exactly = (
            {"deviceClassName": device_class}
            if device_class
            else {"deviceRequest": {"count": devices}}
        )
        requests = [{"name": request_name, "exactly": exactly}]
    if results is None:
        results = [
            _result(request_name, "gpu.nvidia.com", f"gpu-{d}") for d in range(devices)
        ]
    return {
        "apiVersion": "resource.k8s.io/v1",
        "kind": "ResourceClaim",
        "metadata": {"name": name},
        "spec": {"devices": {"requests": requests}},
        "status": {
            "allocation": {
                "devices": {
                    "config": [
                        {
                            "requests": [request_name],
                            "opaque": {"driver": "gpu.nvidia.com"},
                        }
                    ],
                    "results": results,
                }
            }
        },
    }


def _run(
    tmp_path: Path,
    pods: list[dict],
    claims: list[dict] | None = None,
    *,
    claims_fail: bool = False,
    env: dict | None = None,
) -> tuple[dict, dict]:
    pods_payload = tmp_path / "pods.json"
    claims_payload = tmp_path / "claims.json"
    pods_payload.write_text(json.dumps({"items": pods}))
    claims_payload.write_text(json.dumps({"items": claims or []}))

    fake_kubectl = tmp_path / "kubectl"
    fake_kubectl.write_text(_FAKE_KUBECTL)
    fake_kubectl.chmod(0o755)

    # The sourced shell functions resolve accelerator_accounting.py next to themselves.
    functions = tmp_path / "collect_metrics_functions.sh"
    functions.write_text(
        COLLECT_METRICS.read_text().split("# Main command dispatcher")[0]
    )
    shutil.copy(ACCELERATOR_ACCOUNTING, tmp_path / ACCELERATOR_ACCOUNTING.name)

    subprocess.run(
        ["bash", "-c", f"source {functions}; collect_accelerator_allocation"],
        env={
            **os.environ,
            "KUBECTL_CMD": str(fake_kubectl),
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(tmp_path),
            "PODS_PAYLOAD": str(pods_payload),
            "CLAIMS_PAYLOAD": str(claims_payload),
            "CLAIMS_FAIL": "1" if claims_fail else "0",
            **(env or {}),
        },
        check=True,
        capture_output=True,
    )

    processed = tmp_path / "metrics" / "processed"
    snapshots = json.loads(
        (processed / "accelerator_allocation_timeseries.json").read_text()
    )["snapshots"]
    startup_file = processed / "pod_startup_times.json"
    startup = json.loads(startup_file.read_text()) if startup_file.exists() else {}
    return snapshots[-1], startup


def test_dra_claim_devices_are_counted(tmp_path: Path) -> None:
    # The requested class is authoritative even when the allocating driver's
    # own name says nothing about accelerators, and the opaque config block
    # (whose requests are plain strings) must not crash classification.
    snapshot, startup = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-gpus"])],
        [
            _claim(
                "m-decode-a-gpus",
                "gpu.nvidia.com",
                8,
                results=[
                    _result("gpu", "compute.example.com", f"gpu-{d}") for d in range(8)
                ],
            )
        ],
    )

    pod = snapshot["pods"][0]
    assert pod["accelerators"] == 8
    assert pod["accelerator_source"] == "dra"
    assert snapshot["scheduled_accelerators"] == 8
    assert snapshot["ready_accelerators"] == 8

    entry = {p["name"]: p for p in startup["pods"]}["m-decode-a"]
    assert entry["accelerators"] == 8
    assert entry["scheduled_timestamp"] == "2026-10-01T00:00:30Z"
    assert entry["cold_start_seconds"] == 300.0
    # The enriched startup times must stay valid BenchmarkReport data.
    PodStartupTimes(**startup)


def test_clock_skew_clamps_cold_start_to_zero(tmp_path: Path) -> None:
    # A kubelet clock ahead of the control plane can stamp Ready before the
    # scheduler's PodScheduled transition. cold_start_seconds is ge=0 in the
    # schema, so the delta is clamped -- never negative.
    pod = _pod("m-decode-a")
    for condition in pod["status"]["conditions"]:
        if condition["type"] == "Ready":
            condition["lastTransitionTime"] = "2026-10-01T00:00:20Z"  # 10s "early"
    _, startup = _run(tmp_path, [pod])
    entry = {p["name"]: p for p in startup["pods"]}["m-decode-a"]
    assert entry["cold_start_seconds"] == 0.0
    PodStartupTimes(**startup)


def test_enrich_update_clamps_clock_skewed_cold_start(tmp_path: Path) -> None:
    # Same guard on the enrich path, which recomputes cold_start_seconds from
    # an entry the collector's earlier pass wrote.
    import importlib.util

    module_path = (
        Path(__file__).resolve().parent.parent
        / "workload"
        / "harnesses"
        / "accelerator_accounting.py"
    )
    spec = importlib.util.spec_from_file_location("accelerator_accounting", module_path)
    accounting = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(accounting)

    startup_path = tmp_path / "pod_startup_times.json"
    startup_path.write_text(
        json.dumps(
            {
                "collected_at": "",
                "pods": [
                    {
                        "name": "m-decode-a",
                        "node": "node-1",
                        "model": "m",
                        "creation_timestamp": "2026-10-01T00:00:00Z",
                        "ready_timestamp": "2026-10-01T00:00:20Z",
                        "startup_seconds": 20.0,
                        "cold_start_seconds": None,
                    }
                ],
            }
        )
    )
    snapshot = {
        "timestamp": "2026-10-01T00:06:00Z",
        "pods": [
            {
                "name": "m-decode-a",
                "accelerators": 0,
                "accelerator_source": "none",
                "scheduled": True,
                "ready": True,
            }
        ],
    }
    accounting.enrich_startup_times(
        str(startup_path), {"items": [_pod("m-decode-a")]}, snapshot
    )
    entry = json.loads(startup_path.read_text())["pods"][0]
    # scheduled_timestamp (00:00:30, from the pod) lands after ready_timestamp
    # (00:00:20, written by the earlier pass): clamped, not -10.0.
    assert entry["cold_start_seconds"] == 0.0


def test_extended_resource_requests_are_counted_once(tmp_path: Path) -> None:
    snapshot, _ = _run(tmp_path, [_pod("m-decode-a", accelerators="8")])

    pod = snapshot["pods"][0]
    assert pod["accelerators"] == 8
    assert pod["accelerator_source"] == "container"
    assert snapshot["scheduled_accelerators"] == 8


def test_unscheduled_pod_holds_no_accelerators(tmp_path: Path) -> None:
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", node="", ready=False, claims=["m-decode-a-gpus"])],
        [_claim("m-decode-a-gpus", "nvidia.com/gpu", 8)],
    )

    assert snapshot["pods"][0]["scheduled"] is False
    assert snapshot["scheduled_accelerators"] == 0
    assert snapshot["ready_accelerators"] == 0


def test_non_accelerator_claim_devices_are_not_billed(tmp_path: Path) -> None:
    # A NIC claim whose driver name happens to contain "gpu" must not be
    # billed: the requested class is authoritative, and the driver only
    # classifies when no class is declared.
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-nic"])],
        [
            _claim(
                "m-decode-a-nic",
                "example.com/nic",
                2,
                request_name="nic",
                results=[
                    _result("nic", "gpu-pool.nic.example.com", f"nic-{d}")
                    for d in range(2)
                ],
            )
        ],
    )

    assert snapshot["pods"][0]["accelerators"] == 0
    assert snapshot["pods"][0]["accelerator_source"] == "none"


def test_claim_driver_classifies_when_no_class_is_declared(tmp_path: Path) -> None:
    # Inline deviceRequest constraints carry no class name; the allocating
    # driver classifies.
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-gpus"])],
        [_claim("m-decode-a-gpus", None, 8)],
    )
    assert snapshot["pods"][0]["accelerators"] == 8
    assert snapshot["pods"][0]["accelerator_source"] == "dra"

    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-nic"])],
        [
            _claim(
                "m-decode-a-nic",
                None,
                2,
                request_name="nic",
                results=[
                    _result("nic", "nic.example.com", f"nic-{d}") for d in range(2)
                ],
            )
        ],
    )
    assert snapshot["pods"][0]["accelerators"] == 0
    assert snapshot["pods"][0]["accelerator_source"] == "none"


def test_mixed_claim_bills_only_accelerator_results(tmp_path: Path) -> None:
    claim = _claim(
        "m-decode-a-mixed",
        requests=[
            {"name": "gpu", "exactly": {"deviceClassName": "gpu.nvidia.com"}},
            {"name": "nic", "exactly": {"deviceClassName": "example.com/nic"}},
        ],
        results=[
            _result("gpu", "gpu.nvidia.com", "gpu-0"),
            _result("gpu", "gpu.nvidia.com", "gpu-1"),
            _result("nic", "nic.example.com", "nic-0"),
            _result("nic", "nic.example.com", "nic-1"),
        ],
    )

    snapshot, _ = _run(
        tmp_path, [_pod("m-decode-a", claims=["m-decode-a-mixed"])], [claim]
    )

    assert snapshot["pods"][0]["accelerators"] == 2
    assert snapshot["pods"][0]["accelerator_source"] == "dra"


def test_first_available_subrequests_are_classified_per_candidate(
    tmp_path: Path,
) -> None:
    first_available = [
        {
            "name": "accelerators",
            "firstAvailable": [
                {"name": "nic-opt", "deviceClassName": "example.com/nic"},
                {"name": "gpu-opt", "deviceClassName": "gpu.nvidia.com"},
            ],
        }
    ]
    settled_on_gpu = _claim(
        "m-decode-a-fa",
        requests=first_available,
        results=[_result("accelerators/gpu-opt", "gpu.nvidia.com", "gpu-0")],
    )
    snapshot, _ = _run(
        tmp_path, [_pod("m-decode-a", claims=["m-decode-a-fa"])], [settled_on_gpu]
    )
    assert snapshot["pods"][0]["accelerators"] == 1

    # The scheduler settled on the non-accelerator candidate: its subrequest
    # name (<request>/<subrequest.name>, per resource.k8s.io/v1) must resolve
    # to the NIC class, not fall back to the union of all candidates.
    settled_on_nic = _claim(
        "m-decode-a-fa-nic",
        requests=first_available,
        results=[_result("accelerators/nic-opt", "nic.example.com", "nic-0")],
    )
    snapshot, _ = _run(
        tmp_path, [_pod("m-decode-a", claims=["m-decode-a-fa-nic"])], [settled_on_nic]
    )
    assert snapshot["pods"][0]["accelerators"] == 0
    assert snapshot["pods"][0]["accelerator_source"] == "none"


def test_v1beta1_device_class_name_is_classified(tmp_path: Path) -> None:
    claim = {
        "apiVersion": "resource.k8s.io/v1beta1",
        "kind": "ResourceClaim",
        "metadata": {"name": "m-decode-a-beta1"},
        "spec": {
            "devices": {
                "requests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}]
            }
        },
        "status": {
            "allocation": {
                "devices": {"results": [_result("gpu", "gpu.nvidia.com", "gpu-0")]}
            }
        },
    }

    snapshot, _ = _run(
        tmp_path, [_pod("m-decode-a", claims=["m-decode-a-beta1"])], [claim]
    )

    assert snapshot["pods"][0]["accelerators"] == 1
    assert snapshot["pods"][0]["accelerator_source"] == "dra"


def test_unavailable_resourceclaims_do_not_fail_collection(tmp_path: Path) -> None:
    snapshot, _ = _run(
        tmp_path, [_pod("m-decode-a", accelerators="8")], claims_fail=True
    )

    assert snapshot["scheduled_accelerators"] == 8
    assert "collection_error" not in snapshot


def test_default_accelerators_per_pod_is_the_last_resort(tmp_path: Path) -> None:
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a")],
        env={"LLMDBENCH_ACCELERATORS_PER_POD": "4"},
    )

    assert snapshot["pods"][0]["accelerators"] == 4
    assert snapshot["pods"][0]["accelerator_source"] == "default"


def test_default_accelerators_skip_non_serving_pods(tmp_path: Path) -> None:
    # The fallback exists for serving stacks that model accelerators as pods; routers
    # and other infrastructure in the same namespace must not be billed.
    router = {
        "metadata": {
            "name": "router-7d4f9b8c5-podx",
            "creationTimestamp": "2026-10-01T00:00:00Z",
            "labels": {"app.kubernetes.io/name": "llm-d-router"},
        },
        "spec": {"nodeName": "node-1", "containers": [{"name": "router"}]},
        "status": {
            "phase": "Running",
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True",
                    "lastTransitionTime": "2026-10-01T00:01:00Z",
                }
            ],
        },
    }
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a"), router],
        env={"LLMDBENCH_ACCELERATORS_PER_POD": "4"},
    )

    by_name = {p["name"]: p for p in snapshot["pods"]}
    assert by_name["m-decode-a"]["accelerators"] == 4
    assert by_name["m-decode-a"]["accelerator_source"] == "default"
    assert by_name["router-7d4f9b8c5-podx"]["accelerators"] == 0
    assert by_name["router-7d4f9b8c5-podx"]["accelerator_source"] == "none"
    assert snapshot["scheduled_accelerators"] == 4


def test_model_filter_excludes_other_stacks(tmp_path: Path) -> None:
    snapshot, _ = _run(
        tmp_path,
        [
            _pod("m-decode-a", accelerators="8", model="m"),
            _pod("other-decode-b", accelerators="8", model="other"),
        ],
        env={"LLMDBENCH_HARNESS_STACK_NAME": "m"},
    )

    assert [p["name"] for p in snapshot["pods"]] == ["m-decode-a"]
    assert snapshot["scheduled_accelerators"] == 8


def test_model_filter_scale_to_zero_bills_nothing(tmp_path: Path) -> None:
    # The measured stack scaled to zero; another labelled stack in the shared
    # namespace must not be billed to this stage.
    snapshot, _ = _run(
        tmp_path,
        [_pod("other-decode-b", accelerators="8", model="other")],
        env={"LLMDBENCH_HARNESS_STACK_NAME": "m"},
    )

    assert snapshot["pods"] == []
    assert snapshot["scheduled_accelerators"] == 0
    assert snapshot["ready_accelerators"] == 0


def test_model_filter_keeps_unlabelled_standalone_pods(tmp_path: Path) -> None:
    # A standalone stack whose pods carry no llm-d.ai/model label is the only
    # thing running: the filter must not drop it.
    pod = _pod(
        "standalone-abc",
        accelerators="8",
        labels={"stood-up-via": "standalone", "app": "llmdbench"},
    )
    snapshot, _ = _run(tmp_path, [pod], env={"LLMDBENCH_HARNESS_STACK_NAME": "m"})

    assert snapshot["scheduled_accelerators"] == 8


def test_claims_rbac_failure_is_recorded_when_pods_use_claims(tmp_path: Path) -> None:
    # An unreadable ResourceClaim list must not read as "no accelerators".
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-gpus"])],
        [_claim("m-decode-a-gpus", "gpu.nvidia.com", 8)],
        claims_fail=True,
    )

    assert snapshot["pods"][0]["accelerators"] == 0
    assert (
        snapshot["collection_error"]
        == "kubectl get resourceclaims failed (see raw/collection_debug.log)"
    )


def test_shared_claim_is_billed_once(tmp_path: Path) -> None:
    claim = _claim("shared-claim", "gpu.nvidia.com", 2)
    snapshot, _ = _run(
        tmp_path,
        [
            _pod("m-decode-a", claims=["shared-claim"]),
            _pod("m-decode-b", claims=["shared-claim"]),
        ],
        [claim],
    )

    by_name = {p["name"]: p for p in snapshot["pods"]}
    assert by_name["m-decode-a"]["accelerators"] == 2
    assert by_name["m-decode-b"]["accelerators"] == 0
    assert snapshot["scheduled_accelerators"] == 2


def test_regular_init_container_does_not_stack_on_app_container(tmp_path: Path) -> None:
    # Regular initContainers run sequentially before the app starts: the pod's
    # effective demand is max(app, init), not app + init.
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", accelerators="1", init_accelerators="1")],
    )
    assert snapshot["pods"][0]["accelerators"] == 1

    # A larger init container's peak is what the node reserved.
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", accelerators="1", init_accelerators="2")],
    )
    assert snapshot["pods"][0]["accelerators"] == 2


def test_sidecar_init_container_stacks_on_app_container(tmp_path: Path) -> None:
    # Sidecar initContainers (restartPolicy: Always) run alongside the app.
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", accelerators="1", sidecar_init_accelerators="1")],
    )
    assert snapshot["pods"][0]["accelerators"] == 2


def test_habana_and_intel_extended_resources_are_counted(tmp_path: Path) -> None:
    pod = _pod("m-decode-a")
    pod["spec"]["containers"][0]["resources"] = {
        "requests": {"habana.ai/gaudi": "2"},
        "limits": {"habana.ai/gaudi": "2"},
    }
    snapshot, _ = _run(tmp_path, [pod])
    assert snapshot["pods"][0]["accelerators"] == 2
    assert snapshot["pods"][0]["accelerator_source"] == "container"

    pod = _pod("m-decode-a")
    pod["spec"]["containers"][0]["resources"] = {
        "requests": {"gpu.intel.com/xe": "2"},
        "limits": {"gpu.intel.com/xe": "2"},
    }
    snapshot, _ = _run(tmp_path, [pod])
    assert snapshot["pods"][0]["accelerators"] == 2


def test_startup_times_skip_non_serving_pods(tmp_path: Path) -> None:
    # Routers, EPPs, and sidecars must not pollute pod_startup_times.json.
    router = {
        "metadata": {
            "name": "router-7d4f9b8c-podx",
            "creationTimestamp": "2026-10-01T00:00:00Z",
            "labels": {"app.kubernetes.io/name": "llm-d-router"},
        },
        "spec": {"nodeName": "node-1", "containers": [{"name": "router"}]},
        "status": {
            "phase": "Running",
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True",
                    "lastTransitionTime": "2026-10-01T00:01:00Z",
                }
            ],
        },
    }
    _, startup = _run(tmp_path, [router])

    assert startup.get("pods", []) == []


def test_startup_entry_node_is_backfilled(tmp_path: Path) -> None:
    # A pod first seen while Pending gets an empty node; once it schedules,
    # the empty value must not stick.
    pre = tmp_path / "metrics" / "processed"
    pre.mkdir(parents=True)
    (pre / "pod_startup_times.json").write_text(
        json.dumps(
            {
                "collected_at": "",
                "pods": [
                    {"name": "m-decode-a", "node": "", "model": "m", "role": "decode"}
                ],
            }
        )
    )
    _, startup = _run(tmp_path, [_pod("m-decode-a", accelerators="1")])

    entry = {p["name"]: p for p in startup["pods"]}["m-decode-a"]
    assert entry["node"] == "node-1"
    assert entry["accelerators"] == 1
    assert entry["accelerator_source"] == "container"
    assert entry["scheduled_timestamp"] == "2026-10-01T00:00:30Z"
    PodStartupTimes(**startup)

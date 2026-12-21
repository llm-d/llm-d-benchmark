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
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": "2026-10-01T00:00:00Z",
            "labels": {"llm-d.ai/model": model, "llm-d.ai/role": "decode"},
        },
        "spec": spec,
        "status": status,
    }


def _claim(name: str, device_class: str, devices: int) -> dict:
    return {
        "metadata": {"name": name},
        "status": {
            "allocation": {
                "devices": {
                    "config": [{"requests": [{"deviceClassName": device_class}]}],
                    "results": [
                        {"driver": "gpu.nvidia.com", "pool": "node-1", "device": d}
                        for d in range(devices)
                    ],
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
    snapshot, startup = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-gpus"])],
        [_claim("m-decode-a-gpus", "nvidia.com/gpu", 8)],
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
    snapshot, _ = _run(
        tmp_path,
        [_pod("m-decode-a", claims=["m-decode-a-nic"])],
        [_claim("m-decode-a-nic", "example.com/nic", 2)],
    )

    assert snapshot["pods"][0]["accelerators"] == 0
    assert snapshot["pods"][0]["accelerator_source"] == "none"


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

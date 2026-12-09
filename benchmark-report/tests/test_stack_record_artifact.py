"""Tests for the registered StackRecord artifact schema, scrubbing, and publication gates."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from llmd_benchmark_report.artifacts import (
    ARTIFACT_SCHEMA_VERSION,
    Producer,
    PublicationPolicy,
    Run,
    ScrubPolicy,
    StackRecord,
    artifact_model,
    evaluate_publication,
    load_artifact,
)
from llmd_benchmark_report.artifacts.stack_record import (
    DockerObservation,
    DockerRead,
    DockerSection,
    KubernetesSection,
    Observation,
    Read,
    compute_stack_hash,
)

RL_POLICY_PATH = (
    Path(__file__).resolve().parent.parent
    / "llmd_benchmark_report"
    / "artifacts"
    / "stack_record"
    / "policies"
    / "rl_publication_policy.yaml"
)


def _sample_pod(
    *,
    name: str = "vllm-decode-0",
    namespace: str = "bench-ns",
    uid: str = "pod-uid-1",
    image: str = "vllm/vllm-openai:v0.10.0@sha256:" + "a" * 64,
    restart_count: int = 0,
    extra_env: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": uid,
            "labels": {"app.kubernetes.io/name": "vllm"},
        },
        "spec": {
            "nodeName": "worker-node-0",
            "containers": [
                {
                    "name": "vllm",
                    "image": image,
                    "args": [
                        "--model",
                        "Qwen/Qwen3-32B",
                        "--tensor-parallel-size",
                        "4",
                    ],
                    "env": [
                        {"name": "VLLM_ATTENTION_BACKEND", "value": "FLASHINFER"},
                        *(extra_env or []),
                    ],
                }
            ],
        },
        "status": {
            "phase": "Running",
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True",
                    "lastTransitionTime": "2026-12-08T10:00:00Z",
                }
            ],
            "containerStatuses": [
                {
                    "name": "vllm",
                    "image": image,
                    "imageID": "docker-pullable://" + image,
                    "ready": True,
                    "restartCount": restart_count,
                }
            ],
        },
    }


def _sample_node() -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": "worker-node-0",
            "uid": "node-uid-0",
            "labels": {
                "kubernetes.io/arch": "amd64",
                "cloud.google.com/gke-accelerator": "nvidia-h100-80gb",
            },
        },
        "spec": {"providerID": "gce://private-project/us-central1-a/worker-node-0"},
        "status": {
            "capacity": {"nvidia.com/gpu": "8", "cpu": "64"},
            "allocatable": {"nvidia.com/gpu": "8", "cpu": "64"},
            "nodeInfo": {"architecture": "amd64", "operatingSystem": "linux"},
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }


def _build_raw_k8s_record(
    *,
    events_obs0: list[dict[str, Any]] | None = None,
    events_obs1: list[dict[str, Any]] | None = None,
    reads_obs0: list[Read] | None = None,
) -> StackRecord:
    pol = ScrubPolicy.for_profile("public")
    pod = _sample_pod(extra_env=[{"name": "HF_TOKEN", "value": "hf_abcdefghijklmnop"}])
    node = _sample_node()
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "creds", "namespace": "bench-ns", "uid": "sec-uid-1"},
        "data": {"token": "c2VjcmV0"},
    }
    obs0_events = events_obs0 or [
        {"type": "ADDED", "object": pod},
        {"type": "ADDED", "object": node},
        {"type": "ADDED", "object": secret},
    ]
    observations = [
        Observation(
            time=datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc),
            events=obs0_events,
            reads=reads_obs0
            or [
                Read(
                    resourceAttributes={
                        "verb": "list",
                        "resource": "pods",
                        "namespace": "bench-ns",
                    },
                    status={"status": "Success", "code": 200},
                )
            ],
        )
    ]
    if events_obs1 is not None:
        observations.append(
            Observation(
                time=datetime.datetime(
                    2026, 12, 8, 10, 5, tzinfo=datetime.timezone.utc
                ),
                events=events_obs1,
                reads=[],
            )
        )

    raw_initial = [ev["object"] for ev in obs0_events]
    return StackRecord(
        kind="stack-record",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="run-123", cid="cluster-prod-1", pid="pod-bench-1"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        stack_hash=compute_stack_hash(raw_initial, [], pol),
        anonymized=False,
        scrub_policy=pol.to_ref(),
        kubernetes=KubernetesSection(
            targets=[
                {
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "namespace": "bench-ns",
                    "name": "vllm-decode-0",
                    "uid": "pod-uid-1",
                }
            ],
            observations=observations,
        ),
    )


def test_stack_record_registers_and_loads_via_registry() -> None:
    assert artifact_model("stack-record", ARTIFACT_SCHEMA_VERSION) is StackRecord
    raw = _build_raw_k8s_record()
    pub = raw.anonymize(
        policy=ScrubPolicy.for_profile("public"), salt="fixed-test-salt"
    )

    loaded = load_artifact(pub.to_dict())
    assert isinstance(loaded, StackRecord)
    assert loaded.stack_hash == pub.stack_hash
    assert loaded.validate() == []


def test_stack_record_public_vs_secrets_only_and_publication_gate() -> None:
    raw = _build_raw_k8s_record()

    # Public profile: drops Secret, pseudonymizes names, passes public publication gate.
    pub = raw.anonymize(policy=ScrubPolicy.for_profile("public"), salt="test-salt-1")
    assert pub.anonymized is True
    assert pub.scrub_policy is not None and pub.scrub_policy.profile == "public"
    dumped = pub.to_json()
    assert "bench-ns" not in dumped
    assert "vllm-decode-0" not in dumped
    assert "hf_abcdefghijklmnop" not in dumped
    assert "private-project" not in dumped
    assert pub.validate() == []
    assert pub.validate_for_publication() == []

    # secrets-only profile: drops Secret and HF_TOKEN, keeps pod/ns/node names,
    # passes validate(), and is rejected by public publication gate.
    internal = raw.anonymize(policy=ScrubPolicy.for_profile("secrets-only"))
    assert internal.anonymized is True
    assert internal.scrub_policy is not None
    assert internal.scrub_policy.profile == "secrets-only"
    internal_json = internal.to_json()
    assert "bench-ns" in internal_json
    assert "vllm-decode-0" in internal_json
    assert "hf_abcdefghijklmnop" not in internal_json
    assert all(obj.get("kind") != "Secret" for obj in internal.objects_at())
    assert internal.validate() == []

    pub_issues = evaluate_publication(internal)
    assert any(i.rule == "publication-scrub-policy-mismatch" for i in pub_issues)


def test_stack_record_forward_compatible_prism_deserialization() -> None:
    pub = _build_raw_k8s_record().anonymize(salt="test-salt-2")
    future_dict = pub.to_dict()
    future_dict["version"] = "0.2.4"
    future_dict["future_top_level_field"] = {"experimental": True}
    future_dict["kubernetes"]["future_k8s_field"] = "ignored-for-readers"

    with pytest.raises(ValidationError):
        StackRecord.from_dict(future_dict, allow_unknown=False)

    compat = StackRecord.from_json(json.dumps(future_dict), allow_unknown=True)
    assert compat.version == "0.2.4"
    assert compat.stack_hash == pub.stack_hash

    minor_bump = {**future_dict, "version": "0.3.0"}
    with pytest.raises(ValueError, match="Incompatible"):
        StackRecord.from_dict(minor_bump, allow_unknown=True)


def test_stack_record_rl_policy_allows_autoscaling_pod_added() -> None:
    new_pod = _sample_pod(name="vllm-decode-1", uid="pod-uid-2")
    raw = _build_raw_k8s_record(events_obs1=[{"type": "ADDED", "object": new_pod}])
    pub = raw.anonymize(salt="test-salt-3")

    default_issues = pub.validate_for_publication()
    assert any(i.rule == "publication-pod-added" for i in default_issues)

    rl_policy = PublicationPolicy.load(RL_POLICY_PATH)
    rl_issues = pub.validate_for_publication(pub_policy=rl_policy)
    assert rl_issues == []


def test_stack_record_docker_section_scrubs_and_validates() -> None:
    pol = ScrubPolicy.for_profile("public")
    obs = DockerObservation(
        time=datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc),
        version={"Version": "27.1.0"},
        info={"Name": "private-gpu-host-01", "NCPU": 64},
        containers=[
            {
                "Id": "abcdef1234567890",
                "Name": "/vllm-server",
                "Config": {
                    "Image": "vllm/vllm-openai:v0.10.0",
                    "Cmd": ["--model", "Qwen/Qwen3-32B"],
                    "Env": [
                        "HF_TOKEN=hf_abcdefghijklmnop",
                        "VLLM_ATTENTION_BACKEND=FLASHINFER",
                    ],
                },
            }
        ],
        reads=[DockerRead(path="/containers/json", ok=True)],
    )
    raw = StackRecord(
        kind="stack-record",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="docker-run-1"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        stack_hash=compute_stack_hash(
            [], [], pol, docker_observation=obs.model_dump(mode="json")
        ),
        anonymized=False,
        scrub_policy=pol.to_ref(),
        docker=DockerSection(
            targets=[{"id": "abcdef1234567890", "name": "vllm-server"}],
            observations=[obs],
        ),
    )
    pub = raw.anonymize(salt="docker-salt")
    assert pub.validate() == []
    assert pub.validate_for_publication() == []
    dumped = pub.to_json()
    assert "private-gpu-host-01" not in dumped
    assert "hf_abcdefghijklmnop" not in dumped
    assert "FLASHINFER" in dumped

"""Tests for the registered StackRecord artifact schema, scrubbing, and publication gates."""

from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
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
    OutOfBand,
    Read,
    compute_stack_hash,
)
from llmd_benchmark_report.artifacts.stack_record.contract import HttpRequest

DEFAULT_SCRUB_POLICY_PATH = (
    Path(__file__).resolve().parent.parent
    / "llmd_benchmark_report"
    / "artifacts"
    / "scrub"
    / "policies"
    / "default_scrub_policy.yaml"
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
    reads_obs1: list[Read] | None = None,
    docker: DockerSection | None = None,
    out_of_band: list[OutOfBand] | None = None,
    policy: ScrubPolicy | None = None,
) -> StackRecord:
    pol = policy or ScrubPolicy.for_profile("public")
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
            if reads_obs0 is not None
            else [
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
    if events_obs1 is not None or reads_obs1 is not None:
        observations.append(
            Observation(
                time=datetime.datetime(
                    2026, 12, 8, 10, 5, tzinfo=datetime.timezone.utc
                ),
                events=events_obs1 or [],
                reads=reads_obs1 or [],
            )
        )

    raw_initial = [ev["object"] for ev in obs0_events]
    oob_list = out_of_band or []
    docker_obs0 = (
        docker.observations[0].model_dump(mode="json")
        if docker is not None and docker.observations
        else None
    )
    return StackRecord(
        kind="stack-record",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="run-123", cid="cluster-prod-1", pid="pod-bench-1"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        stack_hash=compute_stack_hash(
            raw_initial,
            [e.model_dump(mode="json") for e in oob_list],
            pol,
            docker_observation=docker_obs0,
        ),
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
        docker=docker,
        out_of_band=oob_list,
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


def _rules(issues: list[Any]) -> set[str]:
    return {i.rule for i in issues}


def _sample_docker_container(
    *,
    container_id: str = "abcdef1234567890",
    name: str = "/vllm-server",
    image_id: str | None = "sha256:" + "d" * 64,
    config_image: str = "vllm/vllm-openai:v0.10.0",
    restart_count: int = 0,
    oom_killed: bool = False,
) -> dict[str, Any]:
    ctr: dict[str, Any] = {
        "Id": container_id,
        "Name": name,
        "RestartCount": restart_count,
        "State": {"Status": "running", "Running": True, "OOMKilled": oom_killed},
        "Config": {
            "Image": config_image,
            "Cmd": ["--model", "Qwen/Qwen3-32B"],
            "Env": [
                "HF_TOKEN=hf_abcdefghijklmnop",
                "VLLM_ATTENTION_BACKEND=FLASHINFER",
            ],
        },
    }
    if image_id is not None:
        ctr["Image"] = image_id
    return ctr


def _build_docker_record(observations: list[DockerObservation]) -> StackRecord:
    pol = ScrubPolicy.for_profile("public")
    return StackRecord(
        kind="stack-record",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="docker-run-1"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        stack_hash=compute_stack_hash(
            [],
            [],
            pol,
            docker_observation=(
                observations[0].model_dump(mode="json") if observations else None
            ),
        ),
        anonymized=False,
        scrub_policy=pol.to_ref(),
        docker=DockerSection(
            targets=[{"id": "abcdef1234567890", "name": "vllm-server"}],
            observations=observations,
        ),
    )


def test_stack_record_docker_section_scrubs_and_validates() -> None:
    obs = DockerObservation(
        time=datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc),
        version={"Version": "27.1.0"},
        info={"Name": "private-gpu-host-01", "NCPU": 64},
        containers=[_sample_docker_container()],
        reads=[DockerRead(path="/containers/json", ok=True)],
    )
    pub = _build_docker_record([obs]).anonymize(salt="docker-salt")
    assert pub.validate() == []
    assert pub.validate_for_publication() == []
    dumped = pub.to_json()
    assert "private-gpu-host-01" not in dumped
    assert "hf_abcdefghijklmnop" not in dumped
    assert "FLASHINFER" in dumped


def test_mixed_k8s_and_docker_record_checks_docker_independently() -> None:
    t0 = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc)
    healthy = _build_raw_k8s_record(
        docker=DockerSection(
            observations=[
                DockerObservation(
                    time=t0,
                    containers=[_sample_docker_container()],
                    reads=[DockerRead(path="/containers/json", ok=True)],
                )
            ]
        )
    ).anonymize(salt="mixed-ok")
    assert healthy.validate_for_publication() == []

    broken = _build_raw_k8s_record(
        docker=DockerSection(
            observations=[
                DockerObservation(
                    time=t0,
                    containers=[],
                    reads=[
                        DockerRead(
                            path="/containers/json", ok=False, error="permission denied"
                        )
                    ],
                )
            ]
        )
    ).anonymize(salt="mixed-bad")
    assert {"publication-no-containers", "publication-read-failed"} <= _rules(
        broken.validate_for_publication()
    )


def test_docker_publication_checks_oom_restarts_and_image_digests() -> None:
    t0 = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc)
    t1 = datetime.datetime(2026, 12, 8, 10, 5, tzinfo=datetime.timezone.utc)

    # OOMKilled and missing resolved image digest (unpinned :latest).
    bad_single = _build_docker_record(
        [
            DockerObservation(
                time=t0,
                containers=[
                    _sample_docker_container(
                        image_id=None,
                        config_image="vllm/vllm-openai:latest",
                        oom_killed=True,
                    )
                ],
            )
        ]
    ).anonymize(salt="docker-bad")
    assert {"publication-container-oom-killed", "publication-missing-image-digest"} == (
        _rules(bad_single.validate_for_publication())
    )

    # Pinned Config.Image digest or matching obs.images RepoDigests satisfies the check.
    pinned = _build_docker_record(
        [
            DockerObservation(
                time=t0,
                containers=[
                    _sample_docker_container(
                        image_id=None,
                        config_image="vllm/vllm-openai:latest@sha256:" + "e" * 64,
                    )
                ],
            )
        ]
    ).anonymize(salt="docker-pinned")
    assert pinned.validate_for_publication() == []

    via_repo_digests = _build_docker_record(
        [
            DockerObservation(
                time=t0,
                containers=[
                    _sample_docker_container(
                        image_id=None, config_image="vllm/vllm-openai:latest"
                    )
                ],
                images=[
                    {
                        "Id": "sha256:" + "f" * 64,
                        "RepoTags": ["vllm/vllm-openai:latest"],
                        "RepoDigests": ["vllm/vllm-openai@sha256:" + "f" * 64],
                    }
                ],
            )
        ]
    ).anonymize(salt="docker-repodigest")
    assert via_repo_digests.validate_for_publication() == []

    # Pre-run restarts that stay flat pass (matching Kubernetes); increases fail unless allowed.
    flat = _build_docker_record(
        [
            DockerObservation(
                time=t0, containers=[_sample_docker_container(restart_count=2)]
            ),
            DockerObservation(
                time=t1, containers=[_sample_docker_container(restart_count=2)]
            ),
        ]
    ).anonymize(salt="docker-flat")
    assert flat.validate_for_publication() == []

    restarted = _build_docker_record(
        [
            DockerObservation(
                time=t0, containers=[_sample_docker_container(restart_count=0)]
            ),
            DockerObservation(
                time=t1, containers=[_sample_docker_container(restart_count=9)]
            ),
        ]
    ).anonymize(salt="docker-restarted")
    assert _rules(restarted.validate_for_publication()) == {
        "publication-container-restarted"
    }
    allow_restarts = PublicationPolicy.load().with_overrides(
        allow_container_restarts=True
    )
    assert restarted.validate_for_publication(pub_policy=allow_restarts) == []


def test_events_read_failure_requires_fallback_success_while_watch_is_tolerated() -> (
    None
):
    forbidden = {"status": "Failure", "reason": "Forbidden", "code": 403}
    ok = {"status": "Success", "code": 200}

    def _ev_read(group: str, ns: str, status: dict[str, Any]) -> Read:
        return Read(
            resourceAttributes={
                "verb": "list",
                "group": group,
                "resource": "events",
                "namespace": ns,
            },
            status=status,
        )

    # Single failed events read blocks publication.
    denied = _build_raw_k8s_record(
        reads_obs0=[_ev_read("events.k8s.io", "bench-ns", forbidden)]
    ).anonymize(salt="ev-denied")
    assert "publication-read-failed" in _rules(denied.validate_for_publication())

    # Both events.k8s.io and core/v1 failing blocks publication.
    both_denied = _build_raw_k8s_record(
        reads_obs0=[
            _ev_read("events.k8s.io", "bench-ns", forbidden),
            _ev_read("", "bench-ns", forbidden),
        ]
    ).anonymize(salt="ev-both-denied")
    assert "publication-read-failed" in _rules(both_denied.validate_for_publication())

    # Failed events.k8s.io followed by successful core/v1 fallback in the same namespace passes.
    fallback_ok = _build_raw_k8s_record(
        reads_obs0=[
            _ev_read("events.k8s.io", "bench-ns", forbidden),
            _ev_read("", "bench-ns", ok),
        ]
    ).anonymize(salt="ev-fallback-ok")
    assert fallback_ok.validate_for_publication() == []

    # Success in one namespace does not mask a failure in another.
    other_ns = _build_raw_k8s_record(
        reads_obs0=[
            _ev_read("", "bench-ns", ok),
            _ev_read("", "other-ns", forbidden),
        ]
    ).anonymize(salt="ev-other-ns")
    assert "publication-read-failed" in _rules(other_ns.validate_for_publication())

    # Watch 403 remains tolerated.
    watch_denied = _build_raw_k8s_record(
        reads_obs0=[
            Read(
                resourceAttributes={
                    "verb": "watch",
                    "resource": "pods",
                    "namespace": "bench-ns",
                },
                status=forbidden,
            )
        ]
    ).anonymize(salt="watch-denied")
    assert watch_denied.validate_for_publication() == []


def test_authorization_bearer_jwt_scrubbed_and_audited_in_stack_record() -> None:
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8-"
    )
    pod = _sample_pod()
    pod["spec"]["containers"][0]["command"] = [
        "sh",
        "-c",
        f"curl -H 'Authorization: Bearer {jwt}'",
    ]
    pub = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": pod},
            {"type": "ADDED", "object": _sample_node()},
        ]
    ).anonymize(salt="auth-salt")
    assert jwt not in pub.to_json()
    assert pub.validate() == []

    # An unscrubbed Authorization header inside an anonymized record fails validate().
    tampered = pub.model_copy(deep=True)
    assert tampered.kubernetes is not None
    tampered.kubernetes.observations[0].events[0]["object"]["spec"]["containers"][0][
        "command"
    ] = ["sh", "-c", f"curl -H 'Authorization: Bearer {jwt}'"]
    assert "privacy-audit-sensitive_pattern_detected" in _rules(tampered.validate())


def test_default_policies_are_project_neutral_and_opt_in_kinds_work() -> None:
    default_pol = PublicationPolicy.load()
    rl_pol = PublicationPolicy.load(RL_POLICY_PATH)
    assert default_pol.kinds_requiring_out_of_band == frozenset()
    assert rl_pol.kinds_requiring_out_of_band == frozenset()
    assert default_pol.tolerated_read_failures == ({"verb": "watch"},)
    assert rl_pol.tolerated_read_failures == ({"verb": "watch"},)

    worker_pool = {
        "apiVersion": "ate.dev/v1",
        "kind": "WorkerPool",
        "metadata": {"name": "wp-0", "namespace": "bench-ns", "uid": "wp-uid-1"},
        "spec": {},
    }
    pub = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": _sample_pod()},
            {"type": "ADDED", "object": _sample_node()},
            {"type": "ADDED", "object": worker_pool},
        ]
    ).anonymize(salt="wp-salt")
    assert pub.validate_for_publication() == []
    strict = default_pol.with_overrides(
        kinds_requiring_out_of_band={"WorkerPool.ate.dev"}
    )
    assert "publication-missing-out-of-band" in _rules(
        pub.validate_for_publication(pub_policy=strict)
    )


def test_k8s_publication_failing_cases_and_custom_hardware_label() -> None:
    base_pod = _sample_pod()
    base_node = _sample_node()
    deploy = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "vllm", "namespace": "bench-ns", "uid": "dep-uid-1"},
        "spec": {"replicas": 1},
    }
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "bench", "namespace": "bench-ns", "uid": "job-uid-1"},
        "spec": {"suspend": False},
    }

    restarted_pod = copy.deepcopy(base_pod)
    restarted_pod["status"]["containerStatuses"][0]["restartCount"] = 2
    restarted_pod["status"]["conditions"][0]["status"] = "False"

    transition_pod = _sample_pod(name="vllm-decode-1", uid="pod-uid-2")
    transition_pod_after = copy.deepcopy(transition_pod)
    transition_pod_after["status"]["conditions"][0]["lastTransitionTime"] = (
        "2026-12-08T10:03:00Z"
    )

    deploy_scaled = copy.deepcopy(deploy)
    deploy_scaled["spec"]["replicas"] = 3

    job_suspended = copy.deepcopy(job)
    job_suspended["spec"]["suspend"] = True

    oom_event = {
        "apiVersion": "events.k8s.io/v1",
        "kind": "Event",
        "metadata": {"name": "ev-oom", "namespace": "bench-ns", "uid": "ev-uid-1"},
        "reason": "OOMKilling",
        "regarding": {
            "kind": "Pod",
            "namespace": "bench-ns",
            "name": "vllm-decode-0",
            "uid": "pod-uid-1",
        },
    }

    failing = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": base_pod},
            {"type": "ADDED", "object": transition_pod},
            {"type": "ADDED", "object": base_node},
            {"type": "ADDED", "object": deploy},
            {"type": "ADDED", "object": job},
        ],
        events_obs1=[
            {"type": "MODIFIED", "object": restarted_pod},
            {"type": "MODIFIED", "object": transition_pod_after},
            {"type": "MODIFIED", "object": deploy_scaled},
            {"type": "MODIFIED", "object": job_suspended},
            {"type": "ADDED", "object": oom_event},
        ],
        reads_obs1=[
            Read(
                resourceAttributes={
                    "verb": "list",
                    "resource": "pods",
                    "namespace": "bench-ns",
                },
                status={"status": "Failure", "reason": "Forbidden", "code": 403},
            )
        ],
    ).anonymize(salt="fail-cases")
    assert {
        "publication-container-restarted",
        "publication-readiness-lost",
        "publication-readiness-transition",
        "publication-replicas-changed",
        "publication-job-suspended-or-failed",
        "publication-disqualifying-event",
        "publication-read-failed",
    } <= _rules(failing.validate_for_publication())

    # Private image without out_of_band fails; adding a matching out_of_band entry passes.
    private_pod = _sample_pod(
        image="us-docker.pkg.dev/private-proj/team/vllm:v0.10.0@sha256:" + "b" * 64
    )
    priv_no_oob = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": private_pod},
            {"type": "ADDED", "object": base_node},
        ]
    ).anonymize(salt="priv-1")
    assert "publication-private-image-without-runtime-config" in _rules(
        priv_no_oob.validate_for_publication()
    )
    priv_with_oob = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": private_pod},
            {"type": "ADDED", "object": base_node},
        ],
        out_of_band=[
            OutOfBand(
                target={
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "namespace": "bench-ns",
                    "name": "vllm-decode-0",
                    "uid": "pod-uid-1",
                },
                request=HttpRequest(method="GET", path="/server_info"),
                response={"engine": "vllm", "model": "Qwen/Qwen3-32B"},
            )
        ],
    ).anonymize(salt="priv-2")
    assert priv_with_oob.validate_for_publication() == []

    # Non-GKE GPU Node fails by default and passes with an extended ScrubPolicy.
    gpu_pod = _sample_pod()
    gpu_pod["spec"]["containers"][0]["resources"] = {"limits": {"nvidia.com/gpu": "1"}}
    nfd_node = _sample_node()
    nfd_node["metadata"]["labels"] = {
        "kubernetes.io/arch": "amd64",
        "nvidia.com/gpu.product": "NVIDIA-H100-80GB-HBM3",
    }
    unidentified = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": gpu_pod},
            {"type": "ADDED", "object": nfd_node},
        ]
    ).anonymize(salt="nfd-1")
    assert "publication-unidentified-accelerator" in _rules(
        unidentified.validate_for_publication()
    )
    raw_pol = yaml.safe_load(DEFAULT_SCRUB_POLICY_PATH.read_text(encoding="utf-8"))
    raw_pol["public_node_label_values"]["nvidia.com/gpu.product"] = [
        "NVIDIA-H100-80GB-HBM3"
    ]
    custom_pol = ScrubPolicy.from_dict(raw_pol)
    identified = _build_raw_k8s_record(
        events_obs0=[
            {"type": "ADDED", "object": gpu_pod},
            {"type": "ADDED", "object": nfd_node},
        ],
        policy=custom_pol,
    ).anonymize(policy=custom_pol, salt="nfd-2")
    assert identified.validate_for_publication(policy=custom_pol) == []

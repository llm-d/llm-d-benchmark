"""Tests for PayloadRef, crash-safe ChunkedParquetWriter, and shared artifact scrubber."""

from __future__ import annotations

import builtins
import json
from pathlib import Path
from typing import Any

import pytest

from llmd_benchmark_report.artifacts import (
    ARTIFACT_SCHEMA_VERSION,
    ArtifactHeader,
    ChunkedParquetWriter,
    IdentityMap,
    PayloadRef,
    PolicyScrubber,
    ScrubPolicy,
    alias_scope,
    generate_run_salt,
    is_compatible_schema_version,
    read_parquet_payload,
    sha256_file,
    validate_payload_ref,
)


def test_payload_ref_validates_paths_and_digests(tmp_path: Path) -> None:
    p = tmp_path / "metrics.parquet"
    p.write_bytes(b"sample-bytes")
    digest = sha256_file(p)

    good = PayloadRef(
        format="parquet",
        paths=["metrics.parquet"],
        sha256={"metrics.parquet": digest},
        row_count=10,
        complete=True,
        schema_version=ARTIFACT_SCHEMA_VERSION,
    )
    assert validate_payload_ref(good, base_dir=tmp_path) == []

    # Corrupted file triggers sha256 mismatch.
    p.write_bytes(b"tampered")
    issues = validate_payload_ref(good, base_dir=tmp_path)
    assert [i.rule for i in issues] == ["payload.sha256-mismatch"]

    # Path traversal and duplicate paths are rejected without touching disk.
    unsafe = PayloadRef(
        format="parquet", paths=["../escape.parquet", "a.parquet", "a.parquet"]
    )
    rules = {i.rule for i in validate_payload_ref(unsafe)}
    assert "payload.unsafe-path" in rules
    assert "payload.duplicate-path" in rules

    # Unknown sha256 key is flagged.
    extra_hash = PayloadRef(
        format="parquet",
        paths=["metrics.parquet"],
        sha256={"other.parquet": digest},
    )
    assert any(
        i.rule == "payload.unknown-sha256-key" for i in validate_payload_ref(extra_hash)
    )


def test_chunked_parquet_crash_safety_and_compaction(tmp_path: Path) -> None:
    pa = pytest.importorskip("pyarrow")
    schema = pa.schema(
        [
            ("metric_name", pa.string()),
            ("target_id", pa.string()),
            ("timestamp_ms", pa.int64()),
            ("value", pa.float64()),
        ]
    )

    flushed_refs: list[PayloadRef] = []
    writer = ChunkedParquetWriter(
        tmp_path,
        schema=schema,
        subdir="payload",
        final_filename="metrics.parquet",
        schema_version=ARTIFACT_SCHEMA_VERSION,
        flush_rows=2,
        flush_interval_sec=3600.0,
        on_flush=flushed_refs.append,
    )

    # First 2 rows trigger chunk 0 flush.
    writer.append_row(
        {
            "metric_name": "vllm:num_requests_running",
            "target_id": "pod-0",
            "timestamp_ms": 2000,
            "value": 4.0,
        }
    )
    writer.append_row(
        {
            "metric_name": "vllm:kv_cache_usage_perc",
            "target_id": "pod-0",
            "timestamp_ms": 1000,
            "value": 0.25,
        }
    )
    assert len(flushed_refs) == 1
    assert flushed_refs[0].complete is False
    assert flushed_refs[0].paths == ["payload/part-00000.parquet"]

    # Next 2 rows trigger chunk 1 flush.
    writer.append_rows(
        [
            {
                "metric_name": "vllm:kv_cache_usage_perc",
                "target_id": "pod-0",
                "timestamp_ms": 2000,
                "value": 0.50,
            },
            {
                "metric_name": "vllm:num_requests_running",
                "target_id": "pod-0",
                "timestamp_ms": 1000,
                "value": 2.0,
            },
        ]
    )
    assert len(flushed_refs) == 2
    crash_ref = flushed_refs[-1]
    assert crash_ref.complete is False
    assert crash_ref.paths == [
        "payload/part-00000.parquet",
        "payload/part-00001.parquet",
    ]

    # Simulate SIGKILL: read directly from the uncompacted crash_ref without calling close().
    crashed_table = read_parquet_payload(crash_ref, tmp_path)
    assert crashed_table.num_rows == 4

    # Column pruning + predicate pushdown work across multi-chunk crashed payloads.
    filtered = read_parquet_payload(
        crash_ref,
        tmp_path,
        columns=["timestamp_ms", "value"],
        filters=[("metric_name", "=", "vllm:kv_cache_usage_perc")],
    )
    assert filtered.num_rows == 2
    assert set(filtered.column_names) == {"timestamp_ms", "value"}

    # Clean exit compacts and sorts into one file, deleting temp chunks.
    final_ref = writer.close(
        compact=True,
        sort_by=[("metric_name", "ascending"), ("timestamp_ms", "ascending")],
    )
    assert final_ref.complete is True
    assert final_ref.paths == ["payload/metrics.parquet"]
    assert final_ref.row_count == 4
    assert not (tmp_path / "payload/part-00000.parquet").exists()
    assert not (tmp_path / "payload/part-00001.parquet").exists()

    final_table = read_parquet_payload(final_ref, tmp_path)
    assert final_table.column("metric_name").to_pylist() == [
        "vllm:kv_cache_usage_perc",
        "vllm:kv_cache_usage_perc",
        "vllm:num_requests_running",
        "vllm:num_requests_running",
    ]
    assert final_table.column("timestamp_ms").to_pylist() == [1000, 2000, 1000, 2000]


def test_parquet_missing_dependency_error_is_actionable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_import = builtins.__import__

    def _block_pyarrow(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pyarrow" or name.startswith("pyarrow."):
            raise ImportError("no pyarrow")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_pyarrow)
    ref = PayloadRef(format="parquet", paths=["metrics.parquet"])
    with pytest.raises(ImportError, match="llmd-benchmark-report\\[parquet\\]"):
        read_parquet_payload(ref, tmp_path)


def test_scrub_profiles_public_vs_secrets_only() -> None:
    secret_obj = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "hf-creds", "namespace": "prod-bench"},
        "data": {"token": "c2VjcmV0"},
    }
    pod_obj = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "vllm-decode-0",
            "namespace": "prod-bench",
            "labels": {"app.kubernetes.io/name": "vllm", "team": "internal-perf"},
        },
        "spec": {
            "nodeName": "gke-cluster-pool-0",
            "containers": [
                {
                    "name": "vllm",
                    "image": "us-docker.pkg.dev/private-proj/llm/vllm:v0.10",
                    "env": [
                        {"name": "HF_TOKEN", "value": "hf_abcdefghijklmnop"},
                        {"name": "VLLM_ATTENTION_BACKEND", "value": "FLASHINFER"},
                        {"name": "API_KEY", "value": "sk-1234567890abcdef"},
                    ],
                }
            ],
        },
    }

    # secrets-only profile: drops Secret objects and strips credentials, keeps pod/ns/registry names.
    secrets_policy = ScrubPolicy.for_profile("secrets-only")
    assert secrets_policy.profile == "secrets-only"
    assert secrets_policy.to_ref().profile == "secrets-only"
    secrets_scrubber = PolicyScrubber(secrets_policy)
    assert secrets_scrubber.project_native_object(secret_obj, salt="unused") is None

    internal_pod = secrets_scrubber.project_native_object(pod_obj, salt="unused")
    assert internal_pod is not None
    assert internal_pod["metadata"]["name"] == "vllm-decode-0"
    assert internal_pod["metadata"]["namespace"] == "prod-bench"
    assert internal_pod["spec"]["nodeName"] == "gke-cluster-pool-0"
    assert (
        internal_pod["spec"]["containers"][0]["image"]
        == "us-docker.pkg.dev/private-proj/llm/vllm:v0.10"
    )
    env_by_name = {
        e["name"]: e["value"] for e in internal_pod["spec"]["containers"][0]["env"]
    }
    assert env_by_name["VLLM_ATTENTION_BACKEND"] == "FLASHINFER"
    assert "hf_abcdefghijklmnop" not in env_by_name["HF_TOKEN"]
    assert "sk-1234567890abcdef" not in env_by_name["API_KEY"]

    # public profile: pseudonymizes pod/ns/node, redacts private registry, passes audit.
    public_policy = ScrubPolicy.for_profile("public")
    assert public_policy.profile == "public"
    public_scrubber = PolicyScrubber(public_policy)
    salt = generate_run_salt()
    with alias_scope():
        id_map = IdentityMap.from_k8s_objects([pod_obj], salt)
        public_pod = public_scrubber.project_native_object(
            pod_obj, salt=salt, identity_map=id_map
        )
    assert public_pod is not None
    assert public_pod["metadata"]["name"] == id_map.pseudonymize_resource(
        "Pod", "vllm-decode-0"
    )
    assert public_pod["metadata"]["namespace"] == id_map.pseudonymize_namespace(
        "prod-bench"
    )
    assert public_pod["spec"]["nodeName"] == id_map.pseudonymize_resource(
        "Node", "gke-cluster-pool-0"
    )
    serialized = json.dumps(public_pod)
    assert "prod-bench" not in serialized
    assert "private-proj" not in serialized
    assert "hf_abcdefghijklmnop" not in serialized
    assert public_scrubber.audit_serialized_json(serialized) == []


@pytest.mark.parametrize("profile", ["public", "secrets-only"])
def test_scrub_and_audit_catch_authorization_bearer_and_jwt(profile: str) -> None:
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    basic = "dXNlcjpzdXBlcnNlY3JldA=="
    opaque_bearer = "tok_9f8e7d6c5b4a3210"
    pod_obj = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "probe-0", "namespace": "prod-bench"},
        "spec": {
            "containers": [
                {
                    "name": "probe",
                    "image": "curlimages/curl:8.10.0",
                    "command": [
                        "sh",
                        "-c",
                        f"curl -H 'Authorization: Bearer {jwt}' -H 'Proxy-Authorization: Basic {basic}'",
                    ],
                    "args": [
                        f"Bearer {opaque_bearer}",
                        f"--extra={jwt}",
                    ],
                }
            ]
        },
    }
    policy = ScrubPolicy.for_profile(profile)
    scrubber = PolicyScrubber(policy)
    with alias_scope():
        id_map = IdentityMap.from_k8s_objects([pod_obj], "fixed-salt")
        scrubbed = scrubber.project_native_object(
            pod_obj,
            salt="fixed-salt",
            identity_map=id_map if profile == "public" else None,
        )
    assert scrubbed is not None
    serialized = json.dumps(scrubbed)
    assert jwt not in serialized
    assert basic not in serialized
    assert opaque_bearer not in serialized
    assert "Authorization:" not in serialized
    assert "<REDACTED_AUTH_HEADER>" in serialized
    assert "<REDACTED_TOKEN>" in serialized
    assert scrubber.audit_serialized_json(serialized) == []

    # Unscrubbed strings containing each shape fail the privacy audit.
    for sample, expected_rule in (
        (f"curl -H 'Authorization: Bearer {jwt}'", "authorization_header"),
        (f"curl -H 'authorization: basic {basic}'", "authorization_header"),
        (f"Bearer {opaque_bearer}", "bearer_token"),
        (f"raw={jwt}", "jwt"),
    ):
        reasons = scrubber.audit_serialized_json(json.dumps({"cmd": sample}))
        assert f"sensitive_pattern_detected:{expected_rule}" in reasons


def test_artifact_header_ignores_extra_and_does_not_break() -> None:
    hdr = ArtifactHeader.model_validate(
        {
            "kind": "metric-time-series",
            "version": ARTIFACT_SCHEMA_VERSION,
            "run": {"uid": "run-1"},
            "payload": {
                "format": "parquet",
                "paths": ["metrics.parquet"],
                "complete": True,
            },
        }
    )
    assert hdr.kind == "metric-time-series"
    assert hdr.run is not None and hdr.run.uid == "run-1"


def test_schema_version_compatibility_tracks_minor_line_for_0_x() -> None:
    assert ARTIFACT_SCHEMA_VERSION == "0.2.3"
    assert is_compatible_schema_version("0.2.3", ("0.2.3",)) is True
    assert is_compatible_schema_version("0.2.4", ("0.2.3",)) is True
    assert is_compatible_schema_version("0.3.0", ("0.2.3",)) is False
    assert is_compatible_schema_version("1.0.0", ("0.2.3",)) is False
    assert is_compatible_schema_version("1.4.0", ("1.0.0",)) is True
    assert is_compatible_schema_version("2.0.0", ("1.0.0",)) is False

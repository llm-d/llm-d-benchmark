"""Tests for MetricTimeSeries schema, co-scrubbing with StackRecord, and Parquet I/O."""

from __future__ import annotations

import datetime
import json
import math
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from llmd_benchmark_report.artifacts import (
    ARTIFACT_SCHEMA_VERSION,
    MetricSample,
    MetricTimeSeries,
    MetricTimeSeriesParquetWriter,
    Producer,
    Run,
    ScrubPolicy,
    StackRecord,
    artifact_model,
    load_artifact,
    read_metric_time_series_rows,
)
from llmd_benchmark_report.artifacts.metric_time_series import (
    BackendInfo,
    CollectionProvenance,
    ScrapeTarget,
    SkippedPlane,
    StageWindow,
    TimeWindow,
    to_epoch_ms,
)
from llmd_benchmark_report.artifacts.stack_record import (
    KubernetesSection,
    Observation,
    compute_stack_hash,
)

UTC = datetime.timezone.utc


def _sample_header() -> MetricTimeSeries:
    t0 = datetime.datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    t1 = datetime.datetime(2026, 12, 8, 12, 5, 0, tzinfo=UTC)
    return MetricTimeSeries(
        kind="metric-time-series",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="mts-run-1", cid="cluster-internal-01", pid="bench-pod-01"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        window=TimeWindow(
            start=t0,
            end=t1,
            clipped=False,
            stages=[StageWindow(stage_id=0, start=t0, end=t1, label="rate-20qps")],
        ),
        targets=[
            ScrapeTarget(
                id="pod-0",
                source="stack-record",
                collector="direct-scrape",
                object={
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "namespace": "bench-ns",
                    "name": "vllm-decode-0",
                    "uid": "pod-uid-1",
                },
                endpoint="http://10.244.0.15:8000/metrics",
                interval_seconds=1.0,
                active_from=t0,
            ),
            ScrapeTarget(
                id="node-0",
                source="stack-record",
                collector="google-managed-prometheus",
                object={
                    "apiVersion": "v1",
                    "kind": "Node",
                    "name": "worker-node-0",
                    "uid": "node-uid-0",
                },
                interval_seconds=15.0,
                active_from=t0,
            ),
        ],
        provenance=CollectionProvenance(
            backends=[
                BackendInfo(
                    collector="direct-scrape",
                    dialect="openmetrics",
                    interval_seconds=1.0,
                ),
                BackendInfo(
                    collector="google-managed-prometheus",
                    dialect="gmp",
                    interval_seconds=15.0,
                    endpoint="https://monitoring.googleapis.com/v1/projects/proj-demo-1/location/global/prometheus",
                ),
            ],
            skipped=[
                SkippedPlane(
                    plane="agent-substrate",
                    reason="Forbidden",
                    fallback="skipped",
                    resourceAttributes={
                        "verb": "list",
                        "group": "ate.dev",
                        "resource": "workerpools",
                        "namespace": "bench-ns",
                    },
                )
            ],
        ),
    )


def _sample_raw_stack_record() -> tuple[StackRecord, list[dict[str, Any]]]:
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "vllm-decode-0",
            "namespace": "bench-ns",
            "uid": "pod-uid-1",
            "labels": {"app.kubernetes.io/name": "vllm"},
        },
        "spec": {
            "nodeName": "worker-node-0",
            "containers": [
                {
                    "name": "vllm",
                    "image": "vllm/vllm-openai:v0.10.0",
                    "args": ["--model", "Qwen/Qwen3-32B"],
                }
            ],
        },
    }
    node = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": "worker-node-0",
            "uid": "node-uid-0",
            "labels": {"kubernetes.io/arch": "amd64"},
        },
    }
    pol = ScrubPolicy.for_profile("public")
    t0 = datetime.datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    sr = StackRecord(
        kind="stack-record",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="mts-run-1", cid="cluster-internal-01", pid="bench-pod-01"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        stack_hash=compute_stack_hash([pod, node], [], pol),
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
            observations=[
                Observation(
                    time=t0,
                    events=[
                        {"type": "ADDED", "object": pod},
                        {"type": "ADDED", "object": node},
                    ],
                    reads=[],
                )
            ],
        ),
    )
    return sr, [pod, node]


def test_metric_time_series_registry_validation_and_prism_compat() -> None:
    assert (
        artifact_model("metric-time-series", ARTIFACT_SCHEMA_VERSION)
        is MetricTimeSeries
    )
    hdr = _sample_header()
    assert hdr.validate() == []

    loaded = load_artifact(hdr.to_dict())
    assert isinstance(loaded, MetricTimeSeries)
    assert loaded.run.uid == "mts-run-1"

    # Naive timestamp and inverted window are caught.
    bad = hdr.model_copy(deep=True)
    bad.window.start = datetime.datetime(2026, 12, 8, 12, 10, 0)
    rules = {i.rule for i in bad.validate()}
    assert "metric-time-series.naive-timestamp" in rules

    # Prism forward compatibility (additive patch bump + unknown fields).
    future = hdr.to_dict()
    future["version"] = "0.2.4"
    future["future_extension"] = {"hint": True}
    with pytest.raises(ValidationError):
        MetricTimeSeries.from_dict(future, allow_unknown=False)
    compat = MetricTimeSeries.from_json(json.dumps(future), allow_unknown=True)
    assert compat.version == "0.2.4"

    with pytest.raises(ValueError, match="Incompatible"):
        MetricTimeSeries.from_dict({**future, "version": "0.3.0"}, allow_unknown=True)


def test_parquet_writer_crash_safety_co_scrubbing_and_selective_reads(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
    raw_sr, k8s_objects = _sample_raw_stack_record()
    hdr = _sample_header()
    t0 = hdr.window.start
    t1 = t0 + datetime.timedelta(seconds=15)
    t2 = t0 + datetime.timedelta(seconds=30)

    writer = MetricTimeSeriesParquetWriter(
        hdr,
        tmp_path,
        flush_rows=2,
        flush_interval_sec=3600.0,
        anonymize=True,
        scrub_policy=ScrubPolicy.for_profile("public"),
        seed_k8s_objects=k8s_objects,
    )

    # Flush chunk 0 (2 rows) with raw pod/ns/node/IP/secret values.
    writer.record_samples(
        target_id="pod-0",
        timestamp=t0,
        samples=[
            MetricSample(
                metric_name="vllm:kv_cache_usage_perc",
                value=0.42,
                metric_type="gauge",
                labels={
                    "pod": "vllm-decode-0",
                    "namespace": "bench-ns",
                    "instance": "10.244.0.15:8000",
                    "model_name": "Qwen/Qwen3-32B",
                    "api_key": "sk-secretvalue12345",
                },
            ),
            MetricSample(
                metric_name="DCGM_FI_DEV_GPU_UTIL",
                value=91.5,
                metric_type="gauge",
                labels={
                    "Hostname": "worker-node-0",
                    "exported_pod": "vllm-decode-0",
                    "exported_namespace": "bench-ns",
                    "gpu": "0",
                    "UUID": "GPU-12345678-aaaa-bbbb",
                },
            ),
        ],
    )

    # Mid-run disk check (simulating SIGKILL before close()):
    # 1. Header on disk already exists with complete=False and zero raw leaks.
    mid_header_raw = (tmp_path / "metric-time-series.json").read_text(encoding="utf-8")
    for raw_secret in (
        "vllm-decode-0",
        "bench-ns",
        "worker-node-0",
        "10.244.0.15",
        "proj-demo-1",
        "sk-secretvalue12345",
    ):
        assert raw_secret not in mid_header_raw

    crashed_artifact = MetricTimeSeries.from_json(mid_header_raw)
    assert crashed_artifact.payload is not None
    assert crashed_artifact.payload.complete is False
    assert crashed_artifact.validate(base_dir=tmp_path) == []

    crashed_rows = read_metric_time_series_rows(crashed_artifact, tmp_path)
    assert crashed_rows.num_rows == 2
    all_labels_text = " ".join(crashed_rows.column("labels_json").to_pylist())
    for raw_secret in (
        "vllm-decode-0",
        "bench-ns",
        "worker-node-0",
        "10.244.0.15",
        "GPU-12345678-aaaa-bbbb",
        "sk-secretvalue12345",
    ):
        assert raw_secret not in all_labels_text

    # Add a second batch including NaN and mark target stale, then close + compact.
    writer.mark_target_stale("pod-0", stale_at=t2, reason="terminating")
    writer.record_samples(
        target_id="pod-0",
        timestamp=t1,
        samples=[
            MetricSample(
                metric_name="vllm:kv_cache_usage_perc",
                value=0.68,
                labels={"pod": "vllm-decode-0", "namespace": "bench-ns"},
            ),
            MetricSample(
                metric_name="vllm:e2e_request_latency_seconds",
                value=float("nan"),
                labels={"pod": "vllm-decode-0", "namespace": "bench-ns"},
            ),
        ],
    )
    final_mts = writer.close(compact=True)
    assert final_mts.payload is not None
    assert final_mts.payload.complete is True
    assert final_mts.payload.paths == ["metric-time-series-payload/metrics.parquet"]
    assert final_mts.payload.row_count == 4
    assert final_mts.validate(base_dir=tmp_path) == []

    # 1:1 co-scrubbing alias parity between StackRecord and MetricTimeSeries Parquet rows!
    scrubbed_sr = writer.anonymize_stack_record(raw_sr)
    assert scrubbed_sr.validate() == []
    sr_objects = scrubbed_sr.objects_at()
    sr_pod = next(o for o in sr_objects if o.get("kind") == "Pod")
    sr_node = next(o for o in sr_objects if o.get("kind") == "Node")
    sr_pod_name = sr_pod["metadata"]["name"]
    sr_ns_name = sr_pod["metadata"]["namespace"]
    sr_node_name = sr_node["metadata"]["name"]

    mts_pod_target = final_mts.target_by_id("pod-0")
    assert mts_pod_target is not None and mts_pod_target.object is not None
    assert mts_pod_target.object["name"] == sr_pod_name
    assert mts_pod_target.object["namespace"] == sr_ns_name
    assert mts_pod_target.stale_reason == "terminating"

    # Selective analytical query: filter to 1 metric + time window + 2 columns.
    kv_table = read_metric_time_series_rows(
        final_mts,
        tmp_path,
        metric_names=["vllm:kv_cache_usage_perc"],
        start_ms=to_epoch_ms(t0),
        end_ms=to_epoch_ms(t1),
        columns=["timestamp_ms", "labels_json", "value"],
    )
    assert kv_table.num_rows == 2
    assert set(kv_table.column_names) == {"timestamp_ms", "labels_json", "value"}
    kv_labels = [json.loads(x) for x in kv_table.column("labels_json").to_pylist()]
    assert all(lbl["pod"] == sr_pod_name for lbl in kv_labels)
    assert all(lbl["namespace"] == sr_ns_name for lbl in kv_labels)

    # Verify GPU row joined to Node alias from StackRecord.
    gpu_table = read_metric_time_series_rows(
        final_mts, tmp_path, metric_names=["DCGM_FI_DEV_GPU_UTIL"]
    )
    gpu_lbl = json.loads(gpu_table.column("labels_json").to_pylist()[0])
    assert gpu_lbl["Hostname"] == sr_node_name
    assert gpu_lbl["exported_pod"] == sr_pod_name
    assert gpu_lbl["gpu"] == "0"

    # Verify NaN round-tripped cleanly in Parquet.
    lat_table = read_metric_time_series_rows(
        final_mts, tmp_path, metric_names=["vllm:e2e_request_latency_seconds"]
    )
    assert math.isnan(lat_table.column("value").to_pylist()[0])


def test_parquet_writer_secrets_only_profile_preserves_identities(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
    hdr = _sample_header()
    writer = MetricTimeSeriesParquetWriter(
        hdr,
        tmp_path,
        anonymize=True,
        scrub_policy=ScrubPolicy.for_profile("secrets-only"),
    )
    writer.record_samples(
        target_id="pod-0",
        timestamp=hdr.window.start,
        samples=[
            MetricSample(
                metric_name="vllm:num_requests_running",
                value=3.0,
                labels={
                    "pod": "vllm-decode-0",
                    "namespace": "bench-ns",
                    "instance": "10.244.0.15:8000",
                    "hf_token": "hf_abcdefghijklmnop",
                },
            )
        ],
    )
    final_mts = writer.close(compact=True)
    assert final_mts.scrub_policy is not None
    assert final_mts.scrub_policy.profile == "secrets-only"
    assert final_mts.validate(base_dir=tmp_path) == []

    tbl = read_metric_time_series_rows(final_mts, tmp_path)
    lbl = json.loads(tbl.column("labels_json").to_pylist()[0])
    assert lbl["pod"] == "vllm-decode-0"
    assert lbl["namespace"] == "bench-ns"
    assert lbl["instance"] == "10.244.0.15:8000"
    assert "hf_abcdefghijklmnop" not in lbl["hf_token"]

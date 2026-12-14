"""Aggressive cross-artifact reconciliation tests for StackRecord <-> MetricTimeSeries."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from llmd_benchmark_report.artifacts import (
    ARTIFACT_SCHEMA_VERSION,
    MetricSample,
    MetricTimeSeries,
    MetricTimeSeriesParquetWriter,
    Producer,
    Run,
    ScrubPolicy,
    StackRecord,
)
from llmd_benchmark_report.artifacts.metric_time_series import (
    CollectionProvenance,
    ScrapeTarget,
    SkippedPlane,
    TimeWindow,
    reconcile_stack_and_metrics,
    resolve_targets_from_stack_record,
)
from llmd_benchmark_report.artifacts.stack_record import (
    KubernetesSection,
    Observation,
    compute_stack_hash,
)
from llmd_benchmark_report.artifacts.stack_record.collector.api import (
    build_k8s_stack_record,
)
from llmd_benchmark_report.artifacts.stack_record.collector.k8s_client import (
    RawClusterSnapshot,
)

UTC = datetime.timezone.utc
GOLDEN_DIR = Path(__file__).parent / "fixtures" / "stack_record_golden"


def _make_raw_pair(
    tmp_path: Path,
    *,
    anonymize: bool = True,
    scrub_profile: str = "public",
    include_mid_run_pod_deletion: bool = False,
) -> tuple[StackRecord, MetricTimeSeries, list[dict[str, Any]]]:
    t0 = datetime.datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    t1 = datetime.datetime(2026, 12, 11, 10, 2, 0, tzinfo=UTC)
    t2 = datetime.datetime(2026, 12, 11, 10, 5, 0, tzinfo=UTC)

    pod_a: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "vllm-decode-0",
            "namespace": "bench-ns",
            "uid": "uid-pod-a",
            "labels": {"app": "vllm"},
        },
        "spec": {
            "nodeName": "gke-h100-node-01",
            "containers": [
                {
                    "name": "vllm",
                    "image": "vllm/vllm-openai:v0.11.0",
                    "ports": [{"name": "metrics", "containerPort": 8000}],
                }
            ],
        },
        "status": {"phase": "Running", "podIP": "10.244.0.15"},
    }
    pod_b: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "vllm-decode-1",
            "namespace": "bench-ns",
            "uid": "uid-pod-b",
            "labels": {"app": "vllm"},
        },
        "spec": {
            "nodeName": "gke-h100-node-01",
            "containers": [
                {
                    "name": "vllm",
                    "image": "vllm/vllm-openai:v0.11.0",
                    "ports": [{"name": "metrics", "containerPort": 8000}],
                }
            ],
        },
        "status": {"phase": "Running", "podIP": "10.244.0.16"},
    }
    node: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": "gke-h100-node-01",
            "uid": "uid-node-1",
            "labels": {"cloud.google.com/gke-accelerator": "nvidia-h100-80gb"},
        },
        "spec": {"providerID": "gce://proj-demo/us-central1-a/gke-h100-node-01"},
        "status": {"nodeInfo": {"kubeletVersion": "v1.32.2-gke.1297000"}},
    }

    obs0_events = [
        {"type": "ADDED", "object": pod_a},
        {"type": "ADDED", "object": node},
    ]
    observations = [Observation(time=t0, events=obs0_events, reads=[])]
    if include_mid_run_pod_deletion:
        observations.append(
            Observation(
                time=t1,
                events=[
                    {"type": "DELETED", "object": pod_a},
                    {"type": "ADDED", "object": pod_b},
                ],
                reads=[],
            )
        )
    else:
        observations.append(Observation(time=t2, events=[], reads=[]))

    pol = ScrubPolicy.for_profile(scrub_profile)
    raw_sr = StackRecord(
        kind="stack-record",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="run-1", cid="cluster-xyz", eid="exp-42"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        stack_hash=compute_stack_hash([pod_a, node], [], pol),
        anonymized=False,
        scrub_policy=pol.to_ref(),
        kubernetes=KubernetesSection(
            targets=[
                {
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "namespace": "bench-ns",
                    "name": "vllm-decode-0",
                    "uid": "uid-pod-a",
                }
            ],
            observations=observations,
        ),
    )

    k8s_objs = [pod_a, pod_b, node] if include_mid_run_pod_deletion else [pod_a, node]
    targets = [
        ScrapeTarget(
            id="pod-aaa111",
            source="stack-record",
            collector="direct-scrape",
            object={
                "apiVersion": "v1",
                "kind": "Pod",
                "namespace": "bench-ns",
                "name": "vllm-decode-0",
                "uid": "uid-pod-a",
            },
            endpoint="http://10.244.0.15:8000/metrics",
            interval_seconds=5.0,
            active_from=t0,
            stale_at=t1 if include_mid_run_pod_deletion else None,
            stale_reason="deleted" if include_mid_run_pod_deletion else None,
        ),
        ScrapeTarget(
            id="node-111aaa",
            source="stack-record",
            collector="google-managed-prometheus",
            object={
                "apiVersion": "v1",
                "kind": "Node",
                "name": "gke-h100-node-01",
                "uid": "uid-node-1",
            },
            interval_seconds=15.0,
            active_from=t0,
        ),
        ScrapeTarget(
            id="load-generator",
            source="load-generator",
            collector="in-process",
            interval_seconds=5.0,
            active_from=t0,
        ),
    ]
    if include_mid_run_pod_deletion:
        targets.append(
            ScrapeTarget(
                id="pod-bbb222",
                source="stack-record",
                collector="direct-scrape",
                object={
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "namespace": "bench-ns",
                    "name": "vllm-decode-1",
                    "uid": "uid-pod-b",
                },
                endpoint="http://10.244.0.16:8000/metrics",
                interval_seconds=5.0,
                active_from=t1,
            )
        )

    hdr = MetricTimeSeries(
        kind="metric-time-series",
        version=ARTIFACT_SCHEMA_VERSION,
        run=Run(uid="run-1", cid="cluster-xyz", eid="exp-42"),
        producer=Producer(name="inference-perf", version="1.0.0"),
        window=TimeWindow(start=t0, end=t2),
        targets=targets,
    )

    writer = MetricTimeSeriesParquetWriter(
        hdr,
        tmp_path,
        anonymize=anonymize,
        scrub_policy=pol,
        seed_k8s_objects=k8s_objs,
    )
    writer.record_samples(
        target_id="pod-aaa111",
        timestamp=t0 + datetime.timedelta(seconds=10),
        samples=[
            MetricSample(
                metric_name="vllm:num_requests_running",
                value=4.0,
                metric_type="gauge",
                labels={
                    "pod": "vllm-decode-0",
                    "namespace": "bench-ns",
                    "node": "gke-h100-node-01",
                },
            )
        ],
    )
    writer.record_samples(
        target_id="node-111aaa",
        timestamp=t0 + datetime.timedelta(seconds=30),
        samples=[
            MetricSample(
                metric_name="DCGM_FI_DEV_GPU_UTIL",
                value=88.0,
                metric_type="gauge",
                labels={
                    "Hostname": "gke-h100-node-01",
                    "exported_pod": "vllm-decode-0",
                    "exported_namespace": "bench-ns",
                    "gpu": "0",
                },
            )
        ],
    )
    writer.record_samples(
        target_id="load-generator",
        timestamp=t0 + datetime.timedelta(seconds=10),
        samples=[
            MetricSample(
                metric_name="inference_perf_in_flight_requests",
                value=12.0,
                metric_type="gauge",
                labels={"stage": "0"},
            )
        ],
    )
    if include_mid_run_pod_deletion:
        writer.record_samples(
            target_id="pod-bbb222",
            timestamp=t1 + datetime.timedelta(seconds=10),
            samples=[
                MetricSample(
                    metric_name="vllm:num_requests_running",
                    value=6.0,
                    labels={
                        "pod": "vllm-decode-1",
                        "namespace": "bench-ns",
                        "node": "gke-h100-node-01",
                    },
                )
            ],
        )

    final_mts = writer.close(compact=True)
    final_sr = writer.anonymize_stack_record(raw_sr) if anonymize else raw_sr
    return final_sr, final_mts, k8s_objs


def test_clean_co_scrubbed_and_unscrubbed_reconciliation_with_pod_churn(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
    sr, mts, _ = _make_raw_pair(
        tmp_path / "scrubbed", anonymize=True, include_mid_run_pod_deletion=True
    )
    assert (
        reconcile_stack_and_metrics(
            sr, mts, base_dir=tmp_path / "scrubbed", check_coverage=True
        )
        == []
    )

    sr_raw, mts_raw, _ = _make_raw_pair(tmp_path / "raw", anonymize=False)
    assert (
        reconcile_stack_and_metrics(
            sr_raw, mts_raw, base_dir=tmp_path / "raw", check_coverage=True
        )
        == []
    )


def test_mismatched_hmac_salts_fail_both_header_and_parquet_reconciliation(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
    sr_dir = tmp_path / "run"
    raw_sr, mts, _ = _make_raw_pair(sr_dir, anonymize=False)
    # Re-write mts with salt A, but scrub StackRecord independently with salt B.
    pol = ScrubPolicy.for_profile("public")
    writer_a = MetricTimeSeriesParquetWriter(
        mts, tmp_path / "a", anonymize=True, scrub_policy=pol, salt="salt-AAA"
    )
    writer_a.record_samples(
        target_id="pod-aaa111",
        timestamp=mts.window.start + datetime.timedelta(seconds=5),
        samples=[
            MetricSample(
                metric_name="vllm:num_requests_running",
                value=1.0,
                labels={
                    "pod": "vllm-decode-0",
                    "namespace": "bench-ns",
                    "node": "gke-h100-node-01",
                },
            )
        ],
    )
    mts_a = writer_a.close(compact=True)
    sr_b = raw_sr.anonymize(policy=pol, salt="salt-BBB")

    issues = reconcile_stack_and_metrics(sr_b, mts_a, base_dir=tmp_path / "a")
    rules = {i.rule for i in issues}
    assert "reconcile.run-cid-mismatch" in rules
    assert "reconcile.unknown-target-object" in rules
    assert "reconcile.orphan-parquet-node-label" in rules


def test_anonymization_profile_and_run_id_mismatches_are_caught(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    sr_pub, mts_pub, _ = _make_raw_pair(
        tmp_path / "pub", anonymize=True, scrub_profile="public"
    )
    sr_raw, _, _ = _make_raw_pair(tmp_path / "raw", anonymize=False)

    rules = {i.rule for i in reconcile_stack_and_metrics(sr_raw, mts_pub)}
    assert "reconcile.anonymization-mismatch" in rules

    sr_sec, _, _ = _make_raw_pair(
        tmp_path / "sec", anonymize=True, scrub_profile="secrets-only"
    )
    rules_prof = {i.rule for i in reconcile_stack_and_metrics(sr_sec, mts_pub)}
    assert "reconcile.scrub-profile-mismatch" in rules_prof

    bad_eid = mts_pub.model_copy(deep=True)
    bad_eid.run.eid = "different-exp"
    assert "reconcile.run-eid-mismatch" in {
        i.rule for i in reconcile_stack_and_metrics(sr_pub, bad_eid)
    }


def test_uid_mismatch_deleted_pod_lifecycle_and_disjoint_windows(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
    sr, mts, _ = _make_raw_pair(
        tmp_path / "churn", anonymize=False, include_mid_run_pod_deletion=True
    )

    # UID mismatch (same pod name recreated with different UID).
    bad_uid = mts.model_copy(deep=True)
    assert bad_uid.targets[0].object is not None
    bad_uid.targets[0].object["uid"] = "uid-different-pod"
    assert "reconcile.target-uid-mismatch" in {
        i.rule for i in reconcile_stack_and_metrics(sr, bad_uid)
    }

    # Target active_from strictly after DELETED observation + skew.
    bad_life = mts.model_copy(deep=True)
    bad_life.targets[0].active_from = mts.window.end + datetime.timedelta(minutes=10)
    assert "reconcile.target-active-after-deletion" in {
        i.rule for i in reconcile_stack_and_metrics(sr, bad_life, window_skew_sec=5.0)
    }

    # Disjoint collection window (hours away).
    bad_win = mts.model_copy(deep=True)
    bad_win.window.start = mts.window.start + datetime.timedelta(hours=3)
    bad_win.window.end = mts.window.end + datetime.timedelta(hours=3)
    assert "reconcile.disjoint-time-window" in {
        i.rule for i in reconcile_stack_and_metrics(sr, bad_win)
    }


def test_parquet_orphan_target_id_out_of_window_and_misrouted_pod_label(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
    sr, base_mts, _ = _make_raw_pair(
        tmp_path / "base", anonymize=False, include_mid_run_pod_deletion=True
    )

    # Write a Parquet payload containing: (1) unknown target_id, (2) out-of-window timestamp,
    # (3) row under pod-aaa111 carrying pod="vllm-decode-1" (misrouted scrape), and
    # (4) row on Node carrying a co-tenant pod not in StackRecord.
    bad_dir = tmp_path / "bad_pq"
    writer = MetricTimeSeriesParquetWriter(base_mts, bad_dir, anonymize=False)
    in_win = base_mts.window.start + datetime.timedelta(seconds=20)
    writer.record_samples(
        target_id="pod-nonexistent",
        timestamp=in_win,
        samples=[MetricSample(metric_name="vllm:num_requests_running", value=1.0)],
    )
    writer.record_samples(
        target_id="pod-aaa111",
        timestamp=base_mts.window.start - datetime.timedelta(hours=1),
        samples=[MetricSample(metric_name="vllm:num_requests_running", value=1.0)],
    )
    writer.record_samples(
        target_id="pod-aaa111",
        timestamp=in_win,
        samples=[
            MetricSample(
                metric_name="vllm:num_requests_running",
                value=2.0,
                labels={"pod": "vllm-decode-1", "namespace": "other-ns"},
            )
        ],
    )
    writer.record_samples(
        target_id="node-111aaa",
        timestamp=in_win,
        samples=[
            MetricSample(
                metric_name="DCGM_FI_DEV_GPU_UTIL",
                value=50.0,
                labels={
                    "Hostname": "gke-h100-node-01",
                    "exported_pod": "other-tenant-pod",
                },
            )
        ],
    )
    bad_mts = writer.close(compact=True)

    issues = reconcile_stack_and_metrics(
        sr, bad_mts, base_dir=bad_dir, window_skew_sec=10.0
    )
    rules = {i.rule for i in issues}
    assert "reconcile.orphan-parquet-target-id" in rules
    assert "reconcile.sample-outside-window" in rules
    assert "reconcile.parquet-target-label-mismatch" in rules
    assert "reconcile.orphan-parquet-pod-label" in rules

    # Allowing shared-node co-tenant pods clears only orphan-parquet-pod-label on the Node target.
    issues_shared = reconcile_stack_and_metrics(
        sr, bad_mts, base_dir=bad_dir, window_skew_sec=10.0, allow_shared_node_pods=True
    )
    assert "reconcile.orphan-parquet-pod-label" not in {i.rule for i in issues_shared}


def test_coverage_check_respects_skipped_plane(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    sr, mts, _ = _make_raw_pair(tmp_path / "cov", anonymize=False)
    # Remove the Node target -> check_coverage flags uncovered node.
    no_node = mts.model_copy(deep=True)
    no_node.targets = [t for t in no_node.targets if t.id != "node-111aaa"]
    rules = {
        i.rule for i in reconcile_stack_and_metrics(sr, no_node, check_coverage=True)
    }
    assert "reconcile.uncovered-stack-node" in rules

    # Recording SkippedPlane(plane="node-hardware", ...) satisfies coverage cleanly.
    no_node.provenance = CollectionProvenance(
        skipped=[
            SkippedPlane(plane="node-hardware", reason="Forbidden", fallback="skipped")
        ]
    )
    assert reconcile_stack_and_metrics(sr, no_node, check_coverage=True) == []


def test_end_to_end_golden_vllm_discovery_to_co_scrubbed_reconciliation(
    tmp_path: Path,
) -> None:
    pytest.importorskip("pyarrow")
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
        run_uid="golden-e2e-1",
        scrub=False,
    )
    salt = "golden-shared-salt"
    plan = resolve_targets_from_stack_record(raw_sr, salt=salt)
    assert len(plan.direct_targets) == 1
    assert len(plan.hardware_hints) == 1

    obs_time = (
        raw_sr.kubernetes.observations[0].time
        if raw_sr.kubernetes
        else datetime.datetime.now(UTC)
    )
    t_end = obs_time + datetime.timedelta(seconds=60)
    all_targets = [
        plan.direct_targets[0].to_scrape_target(
            active_from=obs_time, default_interval_seconds=5.0
        ),
        plan.hardware_hints[0]
        .node_targets[0]
        .to_scrape_target(active_from=obs_time, default_interval_seconds=15.0),
    ]
    hdr = MetricTimeSeries(
        kind="metric-time-series",
        version=ARTIFACT_SCHEMA_VERSION,
        run=raw_sr.run.model_copy(deep=True),
        producer=Producer(name="inference-perf", version="1.0.0"),
        window=TimeWindow(start=obs_time, end=t_end),
        targets=all_targets,
    )
    writer = MetricTimeSeriesParquetWriter(
        hdr,
        tmp_path,
        anonymize=True,
        scrub_policy=ScrubPolicy.for_profile("public"),
        salt=salt,
        seed_k8s_objects=raw_sr.objects_at(),
    )
    writer.record_samples(
        target_id=plan.direct_targets[0].target_id,
        timestamp=obs_time + datetime.timedelta(seconds=5),
        samples=[
            MetricSample(
                metric_name="vllm:kv_cache_usage_perc",
                value=0.35,
                metric_type="gauge",
                labels=dict(plan.direct_targets[0].default_labels),
            )
        ],
    )
    writer.record_samples(
        target_id=plan.hardware_hints[0].node_targets[0].target_id,
        timestamp=obs_time + datetime.timedelta(seconds=15),
        samples=[
            MetricSample(
                metric_name="DCGM_FI_DEV_GPU_UTIL",
                value=94.0,
                metric_type="gauge",
                labels={
                    "Hostname": plan.hardware_hints[0].nodes[0]["name"],
                    "exported_pod": plan.direct_targets[0].object_ref["name"],
                    "exported_namespace": plan.direct_targets[0].object_ref[
                        "namespace"
                    ],
                    "gpu": "0",
                },
            )
        ],
    )
    final_mts = writer.close(compact=True)
    scrubbed_sr = writer.anonymize_stack_record(raw_sr)

    assert scrubbed_sr.validate() == []
    assert final_mts.validate(base_dir=tmp_path) == []
    assert (
        reconcile_stack_and_metrics(
            scrubbed_sr, final_mts, base_dir=tmp_path, check_coverage=True
        )
        == []
    )


def test_reregistering_a_target_keeps_the_time_it_was_first_seen(
    tmp_path: Path,
) -> None:
    """A collector registers its targets again on every cluster snapshot. The target's
    ``active_from`` must stay at the first registration, not move to the last one.
    """
    pytest.importorskip("pyarrow")
    _, base_mts, _ = _make_raw_pair(tmp_path / "base", anonymize=False)
    writer = MetricTimeSeriesParquetWriter(base_mts, tmp_path / "out", anonymize=False)
    first = base_mts.targets[0]
    assert first.active_from is not None

    later = first.model_copy(deep=True)
    later.active_from = first.active_from + datetime.timedelta(minutes=5)
    writer.register_target(later)

    earlier = first.model_copy(deep=True)
    earlier.active_from = first.active_from - datetime.timedelta(minutes=1)
    writer.register_target(earlier)

    unset = first.model_copy(deep=True)
    unset.active_from = None
    writer.register_target(unset)

    final_mts = writer.close(compact=True)
    registered = next(t for t in final_mts.targets if t.id == first.id)
    assert registered.active_from == first.active_from - datetime.timedelta(minutes=1)

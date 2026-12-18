"""Cross-artifact reconciliation validator between StackRecord and MetricTimeSeries.

Verifies that a ``MetricTimeSeries`` header (and optionally its Apache Parquet
payload rows) joins cleanly to a companion ``StackRecord`` across scrubbing,
HMAC salt alignment, Kubernetes object references, pod lifecycle/deletion times,
time windows, and Parquet label values.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..base import ValidationIssue
from ..stack_record.contract import StackRecord
from .contract import MetricTimeSeries, ScrapeTarget, _is_zoned, to_epoch_ms
from .label_scrub import LabelScrubPolicy
from .parquet_io import read_metric_time_series_rows


@dataclass
class _ObservedObjectIndex:
    """All Kubernetes objects observed across every observation of a StackRecord."""

    by_triple: dict[tuple[str, str, str], list[dict[str, Any]]] = field(
        default_factory=dict
    )
    by_uid: dict[str, dict[str, Any]] = field(default_factory=dict)
    deleted_at_uid: dict[str, datetime.datetime] = field(default_factory=dict)
    deleted_at_triple: dict[tuple[str, str, str], datetime.datetime] = field(
        default_factory=dict
    )
    known_pods: set[str] = field(default_factory=set)
    known_namespaces: set[str] = field(default_factory=set)
    known_nodes: set[str] = field(default_factory=set)
    known_services: set[str] = field(default_factory=set)
    active_pod_triples: set[tuple[str, str, str]] = field(default_factory=set)
    node_triples: set[tuple[str, str, str]] = field(default_factory=set)
    obs_times: list[datetime.datetime] = field(default_factory=list)


def _index_stack_record(stack_record: StackRecord) -> _ObservedObjectIndex:
    idx = _ObservedObjectIndex()
    if stack_record.kubernetes is None:
        return idx

    for obs in stack_record.kubernetes.observations:
        idx.obs_times.append(obs.time)
        for ev in obs.events:
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("type") or "")
            obj = ev.get("object")
            if not isinstance(obj, dict):
                continue
            kind = str(obj.get("kind") or "")
            meta = obj.get("metadata")
            if not isinstance(meta, dict):
                meta = {}
            ns = str(meta.get("namespace") or "")
            name = str(meta.get("name") or "")
            uid = str(meta.get("uid") or "")
            triple = (kind, ns, name)

            idx.by_triple.setdefault(triple, []).append(obj)
            if uid:
                idx.by_uid[uid] = obj

            if ns:
                idx.known_namespaces.add(ns)
            if kind == "Pod" and name:
                idx.known_pods.add(name)
            elif kind == "Node" and name:
                idx.known_nodes.add(name)
                idx.node_triples.add(triple)
            elif kind == "Service" and name:
                idx.known_services.add(name)

            if etype == "DELETED":
                if uid:
                    idx.deleted_at_uid[uid] = obs.time
                idx.deleted_at_triple[triple] = obs.time
            elif etype in ("ADDED", "MODIFIED"):
                # Re-added (same key) clears any earlier deletion marker.
                if uid:
                    idx.deleted_at_uid.pop(uid, None)
                idx.deleted_at_triple.pop(triple, None)

    for obj in stack_record.objects_at():
        if obj.get("kind") != "Pod":
            continue
        meta = obj.get("metadata") or {}
        phase = str((obj.get("status") or {}).get("phase") or "")
        if meta.get("deletionTimestamp") or phase in ("Succeeded", "Failed"):
            continue
        idx.active_pod_triples.add(
            ("Pod", str(meta.get("namespace") or ""), str(meta.get("name") or ""))
        )

    return idx


def _reconcile_parquet_payload(
    *,
    mts: MetricTimeSeries,
    base_dir: Path,
    sr_index: _ObservedObjectIndex,
    targets_by_id: dict[str, ScrapeTarget],
    label_policy: LabelScrubPolicy,
    window_skew_sec: float,
    allow_shared_node_pods: bool,
    verify_sha256: bool,
    issues: list[ValidationIssue],
) -> None:
    if mts.payload is None:
        return

    try:
        table = read_metric_time_series_rows(
            mts,
            base_dir,
            columns=["timestamp_ms", "target_id", "labels_json"],
            verify_sha256=verify_sha256,
        )
    except ImportError:
        issues.append(
            ValidationIssue(
                rule="reconcile.parquet-reader-unavailable",
                path="payload",
                message="pyarrow is required to reconcile MetricTimeSeries Parquet rows",
            )
        )
        return
    except Exception as exc:
        issues.append(
            ValidationIssue(
                rule="reconcile.parquet-read-failed",
                path="payload",
                message=f"failed to read Parquet payload: {exc}",
            )
        )
        return

    skew_ms = int(round(window_skew_sec * 1000))
    win_start_ms = (
        to_epoch_ms(mts.window.start) - skew_ms if _is_zoned(mts.window.start) else None
    )
    win_end_ms = (
        to_epoch_ms(mts.window.end) + skew_ms if _is_zoned(mts.window.end) else None
    )

    ts_col = table.column("timestamp_ms").to_pylist()
    tid_col = table.column("target_id").to_pylist()
    lbl_col = table.column("labels_json").to_pylist()

    seen_errors: set[tuple[str, str]] = set()

    def add_once(rule: str, key: str, path: str, message: str) -> None:
        sig = (rule, key)
        if sig not in seen_errors:
            seen_errors.add(sig)
            issues.append(ValidationIssue(rule=rule, path=path, message=message))

    for row_idx, (ts_ms, tid, raw_labels) in enumerate(zip(ts_col, tid_col, lbl_col)):
        if win_start_ms is not None and win_end_ms is not None:
            if ts_ms < win_start_ms or ts_ms > win_end_ms:
                add_once(
                    "reconcile.sample-outside-window",
                    f"{tid}:{ts_ms < win_start_ms}",
                    f"payload.rows[{row_idx}].timestamp_ms",
                    f"sample timestamp_ms={ts_ms} falls outside window [{win_start_ms}, {win_end_ms}]",
                )

        tgt: ScrapeTarget | None = None
        if tid is not None:
            tgt = targets_by_id.get(str(tid))
            if tgt is None:
                add_once(
                    "reconcile.orphan-parquet-target-id",
                    str(tid),
                    f"payload.rows[{row_idx}].target_id",
                    f"Parquet row references unknown target_id {tid!r}",
                )
                continue

        if tgt is None or tgt.source != "stack-record":
            continue

        try:
            labels = json.loads(raw_labels) if raw_labels else {}
        except ValueError:
            add_once(
                "reconcile.invalid-parquet-labels-json",
                str(raw_labels)[:64],
                f"payload.rows[{row_idx}].labels_json",
                "Parquet row labels_json is not valid JSON",
            )
            continue
        if not isinstance(labels, dict):
            continue

        tgt_obj = tgt.object or {}
        tgt_kind = str(tgt_obj.get("kind") or "")
        tgt_name = str(tgt_obj.get("name") or "")
        tgt_ns = str(tgt_obj.get("namespace") or "")

        for k, v in labels.items():
            key = str(k)
            val = str(v)
            if not val:
                continue

            if key in label_policy.pod_name_labels:
                if tgt_kind == "Pod" and tgt_name and val != tgt_name:
                    add_once(
                        "reconcile.parquet-target-label-mismatch",
                        f"pod:{tid}:{val}",
                        f"payload.rows[{row_idx}].labels_json.{key}",
                        f"row target_id {tid!r} belongs to Pod {tgt_name!r}, but label {key!r} is {val!r}",
                    )
                elif val not in sr_index.known_pods and not (
                    allow_shared_node_pods and tgt_kind == "Node"
                ):
                    add_once(
                        "reconcile.orphan-parquet-pod-label",
                        f"{key}:{val}",
                        f"payload.rows[{row_idx}].labels_json.{key}",
                        f"Parquet label {key}={val!r} does not match any Pod in StackRecord",
                    )

            elif key in label_policy.namespace_labels:
                if tgt_kind == "Pod" and tgt_ns and val != tgt_ns:
                    add_once(
                        "reconcile.parquet-target-label-mismatch",
                        f"ns:{tid}:{val}",
                        f"payload.rows[{row_idx}].labels_json.{key}",
                        f"row target_id {tid!r} belongs to namespace {tgt_ns!r}, but label {key!r} is {val!r}",
                    )
                elif val not in sr_index.known_namespaces and not (
                    allow_shared_node_pods and tgt_kind == "Node"
                ):
                    add_once(
                        "reconcile.orphan-parquet-namespace-label",
                        f"{key}:{val}",
                        f"payload.rows[{row_idx}].labels_json.{key}",
                        f"Parquet label {key}={val!r} does not match any namespace in StackRecord",
                    )

            elif key in label_policy.node_name_labels:
                if tgt_kind == "Node" and tgt_name and val != tgt_name:
                    add_once(
                        "reconcile.parquet-target-label-mismatch",
                        f"node:{tid}:{val}",
                        f"payload.rows[{row_idx}].labels_json.{key}",
                        f"row target_id {tid!r} belongs to Node {tgt_name!r}, but label {key!r} is {val!r}",
                    )
                elif val not in sr_index.known_nodes:
                    add_once(
                        "reconcile.orphan-parquet-node-label",
                        f"{key}:{val}",
                        f"payload.rows[{row_idx}].labels_json.{key}",
                        f"Parquet label {key}={val!r} does not match any Node in StackRecord",
                    )


def reconcile_stack_and_metrics(
    stack_record: StackRecord,
    metric_time_series: MetricTimeSeries,
    *,
    base_dir: Path | str | None = None,
    verify_parquet_rows: bool = True,
    verify_sha256: bool = True,
    check_coverage: bool = False,
    allow_shared_node_pods: bool = False,
    window_skew_sec: float = 300.0,
    label_policy: LabelScrubPolicy | None = None,
) -> list[ValidationIssue]:
    """Validate that ``metric_time_series`` reconciles cleanly with ``stack_record``.

    Checks anonymization/scrub-profile parity, run identity alignment, Kubernetes
    target object & UID joins across all ``StackRecord`` observations, lifecycle
    timestamps, observation window overlap, and (when ``base_dir`` is given)
    Parquet row-level ``target_id``, timestamp, and K8s label joins.
    """
    issues: list[ValidationIssue] = []

    def add(rule: str, path: str, message: str) -> None:
        issues.append(ValidationIssue(rule=rule, path=path, message=message))

    # 1. Anonymization and scrub-policy parity.
    if stack_record.anonymized != metric_time_series.anonymized:
        add(
            "reconcile.anonymization-mismatch",
            "anonymized",
            (
                f"StackRecord.anonymized={stack_record.anonymized} does not match "
                f"MetricTimeSeries.anonymized={metric_time_series.anonymized}"
            ),
        )
    elif stack_record.anonymized and metric_time_series.anonymized:
        sr_profile = (
            stack_record.scrub_policy.profile if stack_record.scrub_policy else None
        )
        mts_profile = (
            metric_time_series.scrub_policy.profile
            if metric_time_series.scrub_policy
            else None
        )
        if sr_profile != mts_profile:
            add(
                "reconcile.scrub-profile-mismatch",
                "scrub_policy.profile",
                f"StackRecord profile {sr_profile!r} != MetricTimeSeries profile {mts_profile!r}",
            )

    # 2. Run identity alignment (catches mismatched clusters or mismatched HMAC salts).
    if stack_record.run.cid and metric_time_series.run.cid:
        if stack_record.run.cid != metric_time_series.run.cid:
            add(
                "reconcile.run-cid-mismatch",
                "run.cid",
                (
                    f"StackRecord.run.cid={stack_record.run.cid!r} != "
                    f"MetricTimeSeries.run.cid={metric_time_series.run.cid!r} "
                    "(different cluster or mismatched co-scrubbing salt)"
                ),
            )
    if stack_record.run.eid and metric_time_series.run.eid:
        if stack_record.run.eid != metric_time_series.run.eid:
            add(
                "reconcile.run-eid-mismatch",
                "run.eid",
                f"StackRecord.run.eid={stack_record.run.eid!r} != MetricTimeSeries.run.eid={metric_time_series.run.eid!r}",
            )

    # 3. Index Kubernetes objects across all StackRecord observations.
    sr_index = _index_stack_record(stack_record)
    stack_sourced_targets = [
        (i, t)
        for i, t in enumerate(metric_time_series.targets)
        if t.source == "stack-record"
    ]
    if stack_record.kubernetes is None and stack_sourced_targets:
        add(
            "reconcile.missing-kubernetes-section",
            "kubernetes",
            "MetricTimeSeries has stack-record targets, but StackRecord has no kubernetes section",
        )

    # 4. Observation window overlap.
    skew_delta = datetime.timedelta(seconds=window_skew_sec)
    if (
        sr_index.obs_times
        and _is_zoned(metric_time_series.window.start)
        and _is_zoned(metric_time_series.window.end)
    ):
        sr_start = min(sr_index.obs_times)
        sr_end = max(sr_index.obs_times)
        if (
            metric_time_series.window.end < sr_start - skew_delta
            or metric_time_series.window.start > sr_end + skew_delta
        ):
            add(
                "reconcile.disjoint-time-window",
                "window",
                (
                    f"MetricTimeSeries window [{metric_time_series.window.start.isoformat()}, "
                    f"{metric_time_series.window.end.isoformat()}] does not overlap StackRecord "
                    f"observations [{sr_start.isoformat()}, {sr_end.isoformat()}]"
                ),
            )

    # 5. Reconcile each stack-record target against observed K8s objects and lifecycle.
    covered_triples: set[tuple[str, str, str]] = set()
    for idx, tgt in stack_sourced_targets:
        tp = f"targets[{idx}]"
        if not isinstance(tgt.object, dict) or not tgt.object:
            add(
                "reconcile.missing-target-object",
                f"{tp}.object",
                f"stack-record target {tgt.id!r} must carry a Kubernetes ObjectReference",
            )
            continue

        kind = str(tgt.object.get("kind") or "")
        ns = str(tgt.object.get("namespace") or "")
        name = str(tgt.object.get("name") or "")
        uid = str(tgt.object.get("uid") or "")
        triple = (kind, ns, name)

        matched_objs = sr_index.by_triple.get(triple)
        if not matched_objs:
            add(
                "reconcile.unknown-target-object",
                f"{tp}.object",
                f"target {tgt.id!r} references {kind}/{ns}/{name} not found in any StackRecord observation",
            )
            continue

        covered_triples.add(triple)
        if uid:
            observed_uids = {
                str((o.get("metadata") or {}).get("uid") or "")
                for o in matched_objs
                if (o.get("metadata") or {}).get("uid")
            }
            if observed_uids and uid not in observed_uids:
                add(
                    "reconcile.target-uid-mismatch",
                    f"{tp}.object.uid",
                    (
                        f"target {tgt.id!r} uid {uid!r} does not match StackRecord uid(s) "
                        f"{sorted(observed_uids)} for {kind}/{ns}/{name}"
                    ),
                )

        deleted_at = (
            sr_index.deleted_at_uid.get(uid) if uid else None
        ) or sr_index.deleted_at_triple.get(triple)
        if (
            deleted_at is not None
            and tgt.active_from is not None
            and _is_zoned(tgt.active_from)
            and tgt.active_from > deleted_at + skew_delta
        ):
            add(
                "reconcile.target-active-after-deletion",
                f"{tp}.active_from",
                (
                    f"target {tgt.id!r} active_from={tgt.active_from.isoformat()} is after "
                    f"StackRecord DELETED observation at {deleted_at.isoformat()}"
                ),
            )

        if (
            tgt.stale_at is not None
            and _is_zoned(tgt.stale_at)
            and _is_zoned(metric_time_series.window.start)
            and _is_zoned(metric_time_series.window.end)
        ):
            if (
                tgt.stale_at < metric_time_series.window.start - skew_delta
                or tgt.stale_at > metric_time_series.window.end + skew_delta
            ):
                add(
                    "reconcile.stale-outside-window",
                    f"{tp}.stale_at",
                    f"target {tgt.id!r} stale_at={tgt.stale_at.isoformat()} falls outside collection window",
                )

    # 6. Optional coverage completeness check against StackRecord Pods and Nodes.
    if check_coverage and stack_record.kubernetes is not None:
        skipped_planes = {
            s.plane for s in (metric_time_series.provenance.skipped or [])
        }
        if "serving-pods" not in skipped_planes:
            for triple in sorted(sr_index.active_pod_triples):
                if triple not in covered_triples:
                    add(
                        "reconcile.uncovered-stack-pod",
                        "targets",
                        f"active StackRecord Pod {triple[1]}/{triple[2]} has no MetricTimeSeries target",
                    )
        if "node-hardware" not in skipped_planes:
            for triple in sorted(sr_index.node_triples):
                if triple not in covered_triples:
                    add(
                        "reconcile.uncovered-stack-node",
                        "targets",
                        f"StackRecord Node {triple[2]} has no hardware MetricTimeSeries target or node-hardware skip",
                    )

    # 7. Parquet row-level reconciliation (target_id, timestamps, and K8s labels).
    if (
        base_dir is not None
        and verify_parquet_rows
        and metric_time_series.payload is not None
    ):
        targets_by_id = {t.id: t for t in metric_time_series.targets}
        _reconcile_parquet_payload(
            mts=metric_time_series,
            base_dir=Path(base_dir),
            sr_index=sr_index,
            targets_by_id=targets_by_id,
            label_policy=label_policy or LabelScrubPolicy.load(),
            window_skew_sec=window_skew_sec,
            allow_shared_node_pods=allow_shared_node_pods,
            verify_sha256=verify_sha256,
            issues=issues,
        )

    return issues

"""Crash-safe Apache Parquet writer and analytical reader for ``MetricTimeSeries``.

Requires the optional ``llmd-benchmark-report[parquet]`` extra (``pyarrow``).
Rows use a flat relational schema designed for DuckDB, BigQuery, and Prism:

- ``timestamp_ms`` (``int64``): UTC Unix epoch milliseconds.
- ``metric_name`` (``string``): Raw Prometheus metric name.
- ``target_id`` (``string``, nullable): Joins to ``MetricTimeSeries.targets[].id`` and ``StackRecord``.
- ``labels_json`` (``string``): Canonical sorted JSON map of scrubbed Prometheus labels.
- ``value`` (``float64``): IEEE-754 sample value (preserves ``NaN`` and ``Inf``).
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..base import ARTIFACT_SCHEMA_VERSION
from ..payload import (
    ChunkedParquetWriter,
    PayloadRef,
    atomic_write_bytes,
    read_parquet_payload,
)
from ..scrub import (
    IdentityMap,
    PolicyScrubber,
    ScrubPolicy,
    alias_scope,
    generate_run_salt,
)
from ..stack_record.contract import StackRecord
from .contract import (
    BackendInfo,
    MetricMetadata,
    MetricTimeSeries,
    ScrapeError,
    ScrapeTarget,
    SkippedPlane,
    StageWindow,
    to_epoch_ms,
)
from .label_scrub import (
    LabelScrubPolicy,
    scrub_prometheus_labels,
)

METRIC_TIME_SERIES_PARQUET_SCHEMA_VERSION = ARTIFACT_SCHEMA_VERSION
METRIC_TIME_SERIES_SORT_ORDER: tuple[tuple[str, str], ...] = (
    ("metric_name", "ascending"),
    ("target_id", "ascending"),
    ("labels_json", "ascending"),
    ("timestamp_ms", "ascending"),
)


def metric_time_series_arrow_schema() -> Any:
    """Return the PyArrow schema for ``metric-time-series`` Parquet payloads."""
    try:
        import pyarrow as pa  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Apache Parquet support requires pyarrow. "
            "Install it with: pip install 'llmd-benchmark-report[parquet]'"
        ) from exc

    return pa.schema(
        [
            pa.field("timestamp_ms", pa.int64(), nullable=False),
            pa.field("metric_name", pa.string(), nullable=False),
            pa.field("target_id", pa.string(), nullable=True),
            pa.field("labels_json", pa.string(), nullable=False),
            pa.field("value", pa.float64(), nullable=False),
        ]
    )


@dataclass(frozen=True)
class MetricSample:
    """One scraped or queried Prometheus sample ready to be written to Parquet."""

    metric_name: str
    value: float
    labels: dict[str, str] = field(default_factory=dict)
    metric_type: str | None = None
    unit: str | None = None


def _canonical_labels_json(labels: Mapping[str, str]) -> str:
    if not labels:
        return "{}"
    return json.dumps(
        {str(k): str(v) for k, v in labels.items()},
        sort_keys=True,
        separators=(",", ":"),
    )


class MetricTimeSeriesParquetWriter:
    """Crash-safe, co-scrubbing Parquet writer for ``MetricTimeSeries``.

    Buffers samples in memory, scrubs Prometheus labels under one ephemeral
    per-run HMAC key before bytes touch disk, flushes atomic numbered Parquet
    chunks (``part-00000.parquet``, ...), and atomically updates the companion
    JSON header after every flush so a mid-run ``SIGKILL`` leaves a valid,
    directly queryable Parquet artifact with ``payload.complete = False``.

    On normal exit, :meth:`close` compacts chunks into one sorted Parquet file,
    removes superseded chunk files, and writes the finalized header with
    ``payload.complete = True``.
    """

    def __init__(
        self,
        header: MetricTimeSeries,
        base_dir: Path | str,
        *,
        header_filename: str = "metric-time-series.json",
        payload_subdir: str = "metric-time-series-payload",
        final_filename: str = "metrics.parquet",
        flush_rows: int = 50_000,
        flush_interval_sec: float = 120.0,
        compression: str = "zstd",
        anonymize: bool = True,
        scrub_policy: ScrubPolicy | None = None,
        label_policy: LabelScrubPolicy | None = None,
        salt: str | None = None,
        seed_k8s_objects: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.header_path = self.base_dir / header_filename
        self._anonymize = anonymize
        self._scrubber = PolicyScrubber(scrub_policy)
        self._scrub_policy = self._scrubber.policy
        self._label_policy = label_policy or LabelScrubPolicy.load()
        self._salt = salt or generate_run_salt()
        self._identity_map = (
            IdentityMap.from_k8s_objects(
                list(seed_k8s_objects),
                self._salt,
                public_namespaces=self._scrub_policy.public_system_namespaces,
            )
            if seed_k8s_objects
            else IdentityMap(
                salt=self._salt,
                public_namespaces=self._scrub_policy.public_system_namespaces,
            )
        )

        # Keep an un-anonymized working copy of the header while writing so new
        # targets/metrics/window.end updates can be scrubbed consistently on each write.
        self._raw_header = header.model_copy(deep=True)
        self._targets_by_id: dict[str, ScrapeTarget] = {
            t.id: t for t in self._raw_header.targets
        }
        self._closed = False
        self._final_artifact: MetricTimeSeries | None = None

        self._writer = ChunkedParquetWriter(
            self.base_dir,
            schema=metric_time_series_arrow_schema(),
            subdir=payload_subdir,
            final_filename=final_filename,
            schema_version=METRIC_TIME_SERIES_PARQUET_SCHEMA_VERSION,
            flush_rows=flush_rows,
            flush_interval_sec=flush_interval_sec,
            compression=compression,
            on_flush=self._write_header_snapshot,
        )

    def _build_header(self, payload_ref: PayloadRef | None) -> MetricTimeSeries:
        hdr = self._raw_header.model_copy(deep=True)
        hdr.targets = list(self._targets_by_id.values())
        hdr.payload = payload_ref
        if self._anonymize:
            hdr = hdr.anonymize_header(
                policy=self._scrub_policy,
                label_policy=self._label_policy,
                salt=self._salt,
                identity_map=self._identity_map,
            )
        return hdr

    def _write_header_snapshot(self, payload_ref: PayloadRef) -> None:
        hdr = self._build_header(payload_ref)
        atomic_write_bytes(self.header_path, hdr.to_json().encode("utf-8"))

    @property
    def salt(self) -> str:
        """Ephemeral per-run HMAC salt shared across MTS and StackRecord co-scrubbing."""
        return self._salt

    def set_run_identity(
        self,
        *,
        cid: str | None = None,
        eid: str | None = None,
        uid: str | None = None,
        pid: str | None = None,
    ) -> None:
        """Align run metadata fields (such as cluster UID ``cid``) with ``StackRecord``."""
        if cid is not None:
            self._raw_header.run.cid = cid
        if eid is not None:
            self._raw_header.run.eid = eid
        if uid is not None:
            self._raw_header.run.uid = uid
        if pid is not None:
            self._raw_header.run.pid = pid

    def set_stages(self, stages: Sequence[StageWindow]) -> None:
        """Set benchmark stage windows on the header for downstream stage slicing."""
        self._raw_header.window.stages = [s.model_copy(deep=True) for s in stages]

    def add_backend(self, backend: BackendInfo) -> None:
        """Record a telemetry backend in ``provenance.backends`` (deduplicated by collector+endpoint)."""
        for existing in self._raw_header.provenance.backends:
            if (
                existing.collector == backend.collector
                and existing.endpoint == backend.endpoint
            ):
                return
        self._raw_header.provenance.backends.append(backend.model_copy(deep=True))

    def add_skipped_plane(self, skipped: SkippedPlane) -> None:
        """Record an RBAC or reachability skip in ``provenance.skipped``."""
        if self._raw_header.provenance.skipped is None:
            self._raw_header.provenance.skipped = []
        self._raw_header.provenance.skipped.append(skipped.model_copy(deep=True))

    def record_scrape_result(
        self,
        target_id: str,
        *,
        succeeded: bool,
        error: ScrapeError | None = None,
        max_errors: int = 20,
    ) -> None:
        """Update per-target scrape attempt/failure counters on the header."""
        tgt = self._targets_by_id.get(target_id)
        if tgt is None:
            return
        tgt.scrape_stats.attempts += 1
        if succeeded:
            tgt.scrape_stats.succeeded += 1
        else:
            tgt.scrape_stats.failed += 1
            if error is not None:
                if tgt.scrape_stats.errors is None:
                    tgt.scrape_stats.errors = []
                if len(tgt.scrape_stats.errors) < max_errors:
                    tgt.scrape_stats.errors.append(error.model_copy(deep=True))

    def register_target(self, target: ScrapeTarget) -> None:
        """Add or update a ``ScrapeTarget`` entry in the header."""
        existing = self._targets_by_id.get(target.id)
        copy = target.model_copy(deep=True)
        if existing is not None:
            # A target that is registered again (for example on every cluster snapshot)
            # keeps the time it was first seen.
            if existing.active_from is not None and (
                copy.active_from is None or existing.active_from < copy.active_from
            ):
                copy.active_from = existing.active_from
            if copy.scrape_stats.attempts == 0 and existing.scrape_stats.attempts > 0:
                copy.scrape_stats = existing.scrape_stats.model_copy(deep=True)
        self._targets_by_id[target.id] = copy

    def mark_target_stale(
        self,
        target_id: str,
        *,
        stale_at: datetime.datetime,
        reason: str,
    ) -> None:
        """Mark an existing target stale (terminating, deleted, or detached)."""
        tgt = self._targets_by_id.get(target_id)
        if tgt is None:
            return
        tgt.stale_at = stale_at
        tgt.stale_reason = reason

    def record_samples(
        self,
        *,
        timestamp: datetime.datetime,
        samples: Sequence[MetricSample],
        target_id: str | None = None,
    ) -> PayloadRef | None:
        """Scrub (when enabled) and append one scrape/query batch of samples."""
        if self._closed:
            raise RuntimeError("Cannot record samples to a closed writer")
        ts_ms = to_epoch_ms(timestamp)
        if timestamp > self._raw_header.window.end:
            self._raw_header.window.end = timestamp

        rows: list[dict[str, Any]] = []
        with alias_scope():
            for sample in samples:
                if sample.metric_name not in self._raw_header.metrics and (
                    sample.metric_type is not None or sample.unit is not None
                ):
                    self._raw_header.metrics[sample.metric_name] = MetricMetadata(
                        type=sample.metric_type,
                        unit=sample.unit,
                    )
                labels = (
                    scrub_prometheus_labels(
                        sample.labels,
                        scrubber=self._scrubber,
                        label_policy=self._label_policy,
                        identity_map=self._identity_map,
                        salt=self._salt,
                    )
                    if self._anonymize
                    else dict(sample.labels)
                )
                rows.append(
                    {
                        "timestamp_ms": ts_ms,
                        "metric_name": sample.metric_name,
                        "target_id": target_id,
                        "labels_json": _canonical_labels_json(labels),
                        "value": float(sample.value),
                    }
                )
        return self._writer.append_rows(rows)

    def flush(self) -> PayloadRef | None:
        """Force an immediate crash-safe Parquet chunk flush and header rewrite."""
        return self._writer.flush()

    def anonymize_stack_record(self, raw_stack_record: StackRecord) -> StackRecord:
        """Scrub a companion ``StackRecord`` under the exact same ephemeral HMAC salt."""
        return raw_stack_record.anonymize(
            policy=self._scrub_policy,
            salt=self._salt,
        )

    def close(
        self,
        *,
        compact: bool = True,
        row_group_size: int | None = None,
    ) -> MetricTimeSeries:
        """Finalize Parquet payload, atomically write final header, and return it."""
        if self._closed:
            assert self._final_artifact is not None
            return self._final_artifact
        payload_ref = self._writer.close(
            compact=compact,
            sort_by=METRIC_TIME_SERIES_SORT_ORDER if compact else None,
            row_group_size=row_group_size,
        )
        final_header = self._build_header(payload_ref)
        atomic_write_bytes(self.header_path, final_header.to_json().encode("utf-8"))
        self._final_artifact = final_header
        self._closed = True
        return final_header


def read_metric_time_series_rows(
    artifact: MetricTimeSeries,
    base_dir: Path | str,
    *,
    metric_names: Sequence[str] | None = None,
    target_ids: Sequence[str] | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    columns: Sequence[str] | None = None,
    verify_sha256: bool = True,
) -> Any:
    """Read Parquet rows for ``artifact`` with PyArrow column pruning and predicate pushdown."""
    if artifact.payload is None:
        raise ValueError("MetricTimeSeries artifact has no external payload")
    filters: list[tuple[str, str, Any]] = []
    if metric_names is not None:
        filters.append(("metric_name", "in", list(metric_names)))
    if target_ids is not None:
        filters.append(("target_id", "in", list(target_ids)))
    if start_ms is not None:
        filters.append(("timestamp_ms", ">=", int(start_ms)))
    if end_ms is not None:
        filters.append(("timestamp_ms", "<=", int(end_ms)))

    return read_parquet_payload(
        artifact.payload,
        base_dir,
        columns=columns,
        filters=filters if filters else None,
        verify_sha256=verify_sha256,
    )

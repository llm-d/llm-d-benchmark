"""Metric Time Series artifact header contract and validation.

The JSON/YAML document carries the small :class:`Artifact` header (run identity,
collection window, stage boundaries, scraped/queried targets, backend provenance,
RBAC skips, and scrub policy stamp) and points at one or more Apache Parquet files
via :class:`PayloadRef` (see ``parquet_io.py``).
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..base import (
    ARTIFACT_SCHEMA_VERSION,
    Artifact,
    ValidationIssue,
    is_compatible_schema_version,
)
from ..payload import PayloadRef, validate_payload_ref
from ..registry import register
from ..scrub import (
    IdentityMap,
    PolicyScrubber,
    ScrubPolicy,
    ScrubPolicyRef,
    alias_scope,
    generate_run_salt,
    pseudonymize,
)
from ..stack_record.contract import _prune_unknown_wrapper_fields
from .label_scrub import (
    LabelScrubPolicy,
    combined_policy_digest,
    scrub_object_reference,
)

_MTS_CONFIG = ConfigDict(extra="forbid")


class StageWindow(BaseModel):
    """Benchmark load stage boundaries for slicing unclipped series into stages."""

    model_config = _MTS_CONFIG

    stage_id: int
    start: datetime.datetime = Field(
        description="Zoned RFC 3339 timestamp when the stage started."
    )
    end: datetime.datetime = Field(
        description="Zoned RFC 3339 timestamp when the stage ended."
    )
    label: str | None = Field(
        default=None,
        description="Optional human-readable stage label (e.g. 'rate-20qps').",
    )


class TimeWindow(BaseModel):
    """Full collection window of the artifact. Series are unclipped by default."""

    model_config = _MTS_CONFIG

    start: datetime.datetime = Field(
        description="Zoned RFC 3339 timestamp when telemetry collection started."
    )
    end: datetime.datetime = Field(
        description="Zoned RFC 3339 timestamp when telemetry collection ended."
    )
    clipped: bool = Field(
        default=False,
        description="False when full-resolution, unclipped series are retained.",
    )
    stages: list[StageWindow] = Field(
        default_factory=list,
        description="Per-stage windows for downstream slicing.",
    )


class MetricMetadata(BaseModel):
    """Metric type and unit stored once per unique Prometheus metric name."""

    model_config = _MTS_CONFIG

    type: str | None = Field(
        default=None,
        description="Prometheus TYPE ('counter', 'gauge', 'histogram', 'summary', 'untyped').",
    )
    unit: str | None = Field(default=None, description="Optional OpenMetrics # UNIT.")


class ScrapeError(BaseModel):
    """Structured record of one failed scrape or query attempt (no raw URLs or secrets)."""

    model_config = _MTS_CONFIG

    ts: datetime.datetime = Field(
        description="Zoned RFC 3339 timestamp of the failed attempt."
    )
    code: int | None = Field(
        default=None,
        description="HTTP status code, if a response was received.",
    )
    reason: str = Field(
        description="Short machine-readable reason (e.g. 'ConnectionRefused', 'Timeout', 'Forbidden')."
    )


class TargetScrapeStats(BaseModel):
    """Scrape or query attempt summary for one target."""

    model_config = _MTS_CONFIG

    attempts: int = 0
    succeeded: int = 0
    failed: int = 0
    errors: list[ScrapeError] | None = Field(
        default=None,
        description="Failed attempts, omitted when empty.",
    )


class ScrapeTarget(BaseModel):
    """One scraped or queried entity (serving Pod, Node, load generator, or selector)."""

    model_config = _MTS_CONFIG

    id: str = Field(description="Stable identifier referenced by Parquet `target_id`.")
    source: str = Field(
        description="How this target was discovered (e.g. 'stack-record', 'manual', 'load-generator')."
    )
    collector: str = Field(
        description="Collector backend used (e.g. 'direct-scrape', 'prometheus', 'google-managed-prometheus')."
    )
    object: dict[str, Any] | None = Field(
        default=None,
        description="core/v1 ObjectReference pointing at the Kubernetes Pod, Node, or Service in StackRecord.",
    )
    endpoint: str | None = Field(
        default=None,
        description="Scraped HTTP URL (redacted under public scrub profile).",
    )
    interval_seconds: float | None = Field(
        default=None,
        description="Actual scrape interval or PromQL query_range step in seconds.",
    )
    active_from: datetime.datetime | None = Field(
        default=None,
        description="Zoned RFC 3339 timestamp when this target entered the active scrape set.",
    )
    stale_at: datetime.datetime | None = Field(
        default=None,
        description="Zoned RFC 3339 timestamp when this target became stale (terminating, deleted, or detached).",
    )
    stale_reason: str | None = Field(
        default=None,
        description="Why this target was marked stale (e.g. 'terminating', 'deleted', 'detached').",
    )
    scrape_stats: TargetScrapeStats = Field(default_factory=TargetScrapeStats)


class BackendInfo(BaseModel):
    """Provenance for one telemetry backend used during the run."""

    model_config = _MTS_CONFIG

    collector: str = Field(
        description="Collector type (e.g. 'direct-scrape', 'prometheus', 'google-managed-prometheus')."
    )
    dialect: str | None = Field(
        default=None,
        description="Backend dialect (e.g. 'prometheus', 'gmp', 'openmetrics').",
    )
    interval_seconds: float | None = Field(
        default=None,
        description="Configured default interval/step in seconds.",
    )
    version: str | None = Field(
        default=None,
        description="Best-effort backend version (e.g. from /api/v1/status/buildinfo).",
    )
    endpoint: str | None = Field(
        default=None,
        description="Backend base URL (redacted under public scrub profile).",
    )


class SkippedPlane(BaseModel):
    """Records why a telemetry plane was skipped or fell back (for example 403 on nodes)."""

    model_config = _MTS_CONFIG

    plane: str = Field(
        description="Logical telemetry plane (e.g. 'node-hardware', 'serving-pods', 'agent-substrate')."
    )
    reason: str = Field(
        description="Why collection was degraded (e.g. 'Forbidden', 'NoCredentials', 'Unreachable')."
    )
    fallback: str | None = Field(
        default=None,
        description="Fallback applied, if any (e.g. 'manual', 'skipped').",
    )
    resourceAttributes: dict[str, Any] | None = Field(
        default=None,
        description="authorization.k8s.io/v1 ResourceAttributes of the refused K8s read, when RBAC caused the skip.",
    )


class CollectionProvenance(BaseModel):
    """Backends used and any RBAC or reachability degradations observed during collection."""

    model_config = _MTS_CONFIG

    backends: list[BackendInfo] = Field(default_factory=list)
    skipped: list[SkippedPlane] | None = Field(
        default=None,
        description="RBAC or reachability skips, omitted when empty.",
    )


def _is_zoned(dt: datetime.datetime | None) -> bool:
    return dt is None or (dt.tzinfo is not None and dt.utcoffset() is not None)


def to_epoch_ms(ts: datetime.datetime) -> int:
    """Convert a zoned datetime to UTC Unix epoch milliseconds."""
    if not _is_zoned(ts):
        raise ValueError(f"timestamp must carry timezone offset: {ts!r}")
    return round(ts.astimezone(datetime.timezone.utc).timestamp() * 1000)


def from_epoch_ms(timestamp_ms: int) -> datetime.datetime:
    """Convert UTC Unix epoch milliseconds to a zoned UTC datetime."""
    return datetime.datetime.fromtimestamp(
        timestamp_ms / 1000.0, tz=datetime.timezone.utc
    )


@register
class MetricTimeSeries(Artifact):
    """Collector-agnostic time-series artifact header referencing Parquet sample rows."""

    model_config = _MTS_CONFIG
    VERSIONS: ClassVar[tuple[str, ...]] = (ARTIFACT_SCHEMA_VERSION,)

    kind: Literal["metric-time-series"]
    version: str = ARTIFACT_SCHEMA_VERSION
    anonymized: bool = False
    scrub_policy: ScrubPolicyRef | None = None
    window: TimeWindow
    metrics: dict[str, MetricMetadata] = Field(
        default_factory=dict,
        description="Metric type and unit stored once per unique Prometheus metric name.",
    )
    targets: list[ScrapeTarget] = Field(default_factory=list)
    provenance: CollectionProvenance = Field(default_factory=CollectionProvenance)
    payload: PayloadRef | None = Field(
        default=None,
        description="Reference to external Parquet sample file(s) on disk or object storage.",
    )

    def target_by_id(self, target_id: str | None) -> ScrapeTarget | None:
        if target_id is None:
            return None
        for tgt in self.targets:
            if tgt.id == target_id:
                return tgt
        return None

    # -- serialization and forward-compatible reading (Prism) ----------------------------
    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        allow_unknown: bool = False,
    ) -> MetricTimeSeries:
        """Deserialize a ``MetricTimeSeries`` header from a dict.

        ``allow_unknown=True`` accepts future minor versions (same major version)
        and prunes unrecognized wrapper fields so downstream readers like Prism
        do not break on additive schema changes.
        """
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected a mapping, got {type(data).__name__}")
        raw = dict(data)
        if not allow_unknown:
            return cls.model_validate(raw)

        raw_version = raw.get("version")
        if isinstance(raw_version, str) and not is_compatible_schema_version(
            raw_version, cls.VERSIONS
        ):
            raise ValueError(
                f"Incompatible MetricTimeSeries version {raw_version!r} "
                f"(supported: {', '.join(cls.VERSIONS)})"
            )
        pruned = _prune_unknown_wrapper_fields(cls, raw)
        return cls.model_validate(pruned)

    @classmethod
    def from_json(
        cls,
        raw: str | bytes,
        *,
        allow_unknown: bool = False,
    ) -> MetricTimeSeries:
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            raise ValueError("MetricTimeSeries JSON must decode to an object")
        return cls.from_dict(parsed, allow_unknown=allow_unknown)

    # -- header co-scrubbing -------------------------------------------------------------
    def anonymize_header(
        self,
        *,
        policy: ScrubPolicy | None = None,
        label_policy: LabelScrubPolicy | None = None,
        salt: str | None = None,
        identity_map: IdentityMap | None = None,
    ) -> MetricTimeSeries:
        """Return a scrubbed copy of this header aligned with ``StackRecord`` aliases."""
        if self.anonymized:
            return self.model_copy(deep=True)
        with alias_scope():
            return self._anonymize_header(
                policy=policy,
                label_policy=label_policy,
                salt=salt,
                identity_map=identity_map,
            )

    def _anonymize_header(
        self,
        *,
        policy: ScrubPolicy | None,
        label_policy: LabelScrubPolicy | None,
        salt: str | None,
        identity_map: IdentityMap | None,
    ) -> MetricTimeSeries:
        scrubber = PolicyScrubber(policy)
        pol = scrubber.policy
        lpol = label_policy or LabelScrubPolicy.load()
        run_salt = (
            identity_map.salt
            if identity_map is not None
            else (salt or generate_run_salt())
        )
        id_map = identity_map or IdentityMap(
            salt=run_salt, public_namespaces=pol.public_system_namespaces
        )

        rec = self.model_copy(deep=True)
        if not scrubber.is_secrets_only:
            if rec.run.cid:
                rec.run.cid = pseudonymize("cid", rec.run.cid, run_salt)
            if rec.run.pid:
                rec.run.pid = pseudonymize("pid", rec.run.pid, run_salt)
            if rec.run.user:
                rec.run.user = pseudonymize("user", rec.run.user, run_salt)
        if rec.derived_from:
            rec.derived_from = [
                scrubber.scrub_string(str(item), identity_map=id_map)
                for item in rec.derived_from
            ]

        for tgt in rec.targets:
            if tgt.object is not None:
                tgt.object = scrub_object_reference(
                    tgt.object,
                    id_map,
                    run_salt,
                    secrets_only=scrubber.is_secrets_only,
                )
            if tgt.endpoint is not None:
                tgt.endpoint = scrubber.scrub_string(
                    tgt.endpoint, field_path="targets.endpoint", identity_map=id_map
                )
            if tgt.scrape_stats.errors:
                for err in tgt.scrape_stats.errors:
                    err.reason = scrubber.scrub_string(
                        err.reason,
                        field_path="targets.scrape_stats.errors.reason",
                        identity_map=id_map,
                    )

        for backend in rec.provenance.backends:
            if backend.endpoint is not None:
                backend.endpoint = scrubber.scrub_string(
                    backend.endpoint,
                    field_path="provenance.backends.endpoint",
                    identity_map=id_map,
                )
        if rec.provenance.skipped and not scrubber.is_secrets_only:
            for skipped in rec.provenance.skipped:
                if isinstance(skipped.resourceAttributes, dict):
                    attrs = dict(skipped.resourceAttributes)
                    if attrs.get("namespace"):
                        attrs["namespace"] = id_map.pseudonymize_namespace(
                            str(attrs["namespace"])
                        )
                    if (
                        attrs.get("name")
                        and str(attrs["name"]) not in pol.public_system_namespaces
                    ):
                        attrs["name"] = pseudonymize(
                            "name", str(attrs["name"]), run_salt
                        )
                    skipped.resourceAttributes = attrs

        rec.anonymized = True
        rec.scrub_policy = ScrubPolicyRef(
            version=f"{pol.policy_version}+{lpol.policy_version}",
            digest=combined_policy_digest(pol, lpol),
            profile=pol.profile,
        )
        return rec

    # -- validation ----------------------------------------------------------------------
    def validate(  # type: ignore[override]
        self,
        *,
        base_dir: Path | None = None,
        verify_sha256: bool = True,
    ) -> list[ValidationIssue]:
        """Structural, temporal, payload, and privacy validation."""
        issues: list[ValidationIssue] = []

        def add(rule: str, path: str, message: str) -> None:
            issues.append(ValidationIssue(rule=rule, path=path, message=message))

        if not _is_zoned(self.window.start):
            add(
                "metric-time-series.naive-timestamp",
                "window.start",
                "window.start must carry a timezone offset",
            )
        if not _is_zoned(self.window.end):
            add(
                "metric-time-series.naive-timestamp",
                "window.end",
                "window.end must carry a timezone offset",
            )
        if (
            _is_zoned(self.window.start)
            and _is_zoned(self.window.end)
            and self.window.end < self.window.start
        ):
            add(
                "metric-time-series.inverted-window",
                "window",
                "window.end must be >= window.start",
            )

        for idx, st in enumerate(self.window.stages):
            p = f"window.stages[{idx}]"
            if not _is_zoned(st.start) or not _is_zoned(st.end):
                add(
                    "metric-time-series.naive-timestamp",
                    p,
                    "stage start and end timestamps must carry timezone offsets",
                )
            elif st.end < st.start:
                add(
                    "metric-time-series.inverted-stage-window",
                    p,
                    "stage end must be >= stage start",
                )

        seen_targets: set[str] = set()
        for idx, tgt in enumerate(self.targets):
            tp = f"targets[{idx}]"
            if tgt.id in seen_targets:
                add(
                    "metric-time-series.duplicate-target-id",
                    f"{tp}.id",
                    f"duplicate target id {tgt.id!r}",
                )
            seen_targets.add(tgt.id)
            if not _is_zoned(tgt.active_from):
                add(
                    "metric-time-series.naive-timestamp",
                    f"{tp}.active_from",
                    "active_from must carry a timezone offset",
                )
            if not _is_zoned(tgt.stale_at):
                add(
                    "metric-time-series.naive-timestamp",
                    f"{tp}.stale_at",
                    "stale_at must carry a timezone offset",
                )
            if (
                tgt.active_from is not None
                and tgt.stale_at is not None
                and _is_zoned(tgt.active_from)
                and _is_zoned(tgt.stale_at)
                and tgt.stale_at < tgt.active_from
            ):
                add(
                    "metric-time-series.inverted-target-lifecycle",
                    tp,
                    "stale_at must be >= active_from",
                )
            if tgt.interval_seconds is not None and tgt.interval_seconds <= 0:
                add(
                    "metric-time-series.invalid-interval",
                    f"{tp}.interval_seconds",
                    "interval_seconds must be positive",
                )

        if self.payload is not None:
            issues.extend(
                validate_payload_ref(
                    self.payload,
                    base_dir=base_dir,
                    verify_sha256=verify_sha256,
                )
            )

        if self.anonymized:
            if self.scrub_policy is None:
                add(
                    "metric-time-series.missing-scrub-policy",
                    "scrub_policy",
                    "anonymized metric-time-series must record scrub_policy",
                )
            audit_policy = (
                ScrubPolicy.for_profile("secrets-only")
                if self.scrub_policy is not None
                and self.scrub_policy.profile == "secrets-only"
                else ScrubPolicy.for_profile("public")
            )
            for reason in PolicyScrubber(audit_policy).audit_serialized_json(
                self.model_dump_json(), allow_emails=False
            ):
                add(
                    f"metric-time-series.privacy-audit-{reason.split(':', 1)[0]}",
                    "$",
                    reason,
                )

        return issues

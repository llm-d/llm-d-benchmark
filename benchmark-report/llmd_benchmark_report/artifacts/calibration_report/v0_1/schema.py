"""calibration-report 0.1: the serving capacity R a calibration found, and how.

``llmdbenchmark calibrate serving-capacity`` writes this document. R is the
request rate one replica serves within the SLO (docs/serving-capacity.md).
"""

from typing import ClassVar, Literal

from pydantic import BaseModel, Field

from ...base import MODEL_CONFIG, Artifact, ValidationIssue
from ...registry import register


class CalibrationSlo(BaseModel):
    """The SLO a probe had to meet to pass."""

    model_config = MODEL_CONFIG.copy()

    ttft_p90_seconds: float = Field(gt=0)
    """Upper bound on the P90 time to first token, in seconds."""
    failures: int = Field(0, ge=0)
    """Failed requests a passing probe may have."""


class CalibrationProbe(BaseModel):
    """One measured stage: a request rate offered to the whole pool."""

    model_config = MODEL_CONFIG.copy()

    phase: Literal["ladder", "bisect", "hold"]
    """Search phase that ran the probe."""
    offered_rate: float = Field(gt=0)
    """Request rate offered to the whole pool, in requests per second."""
    seconds: int = Field(gt=0)
    """Length of the stage, in seconds."""
    ttft_p90: float | None = Field(None, ge=0)
    """P90 time to first token, in seconds. Null when the run reported no stage."""
    failures: int | None = Field(None, ge=0)
    """Failed requests. Null when the run reported no stage."""
    mean_latency: float | None = Field(None, ge=0)
    """Mean request latency, in seconds. Null when the run reported no stage."""
    meets_slo: bool
    """Whether the stage met ``slo``."""


@register
class CalibrationReportV01(Artifact):
    """A serving-capacity calibration: R, the rate it came from, and every probe."""

    VERSIONS: ClassVar[tuple[str, ...]] = ("0.1",)

    kind: Literal["calibration-report"]
    calibration: Literal["serving-capacity"]
    """What was calibrated."""
    slo: CalibrationSlo
    """The SLO every probe was judged against."""
    replicas: int = Field(gt=0)
    """Replicas the pool was held at while probing."""
    serving_capacity: float | None = Field(None, gt=0)
    """R: ``chosen_rate / replicas``, in requests per second per replica, rounded
    to 3 decimals. Null when no probe met the SLO."""
    chosen_rate: float | None = Field(None, gt=0)
    """The highest offered rate that met the SLO. Null when none did."""
    confirmed: bool | None = None
    """Result of the hold phase. Null when no hold ran; false when the hold
    missed and ``chosen_rate`` fell back to a lower rate that passed."""
    may_be_higher: bool = False
    """Every ladder probe passed, so R may lie above the highest rate offered."""
    probes: list[CalibrationProbe] = Field(min_length=1)
    """Every probe, in the order it ran."""

    def validate(self) -> list[ValidationIssue]:  # type: ignore[override]
        issues = []

        def issue(rule: str, path: str, message: str) -> None:
            issues.append(
                ValidationIssue(
                    rule=f"calibration-report.{rule}", path=path, message=message
                )
            )

        for i, p in enumerate(self.probes):
            met = (
                p.ttft_p90 is not None
                and p.ttft_p90 <= self.slo.ttft_p90_seconds
                and (p.failures or 0) <= self.slo.failures
            )
            if p.meets_slo != met:
                issue(
                    "meets-slo",
                    f"probes.{i}.meets_slo",
                    f"is {p.meets_slo}, but the probe's ttft_p90 and failures say {met}",
                )
        if (self.chosen_rate is None) != (self.serving_capacity is None):
            issue(
                "result",
                "serving_capacity",
                "chosen_rate and serving_capacity must be set or null together",
            )
        if self.chosen_rate is not None:
            if not any(
                p.meets_slo and p.offered_rate == self.chosen_rate for p in self.probes
            ):
                issue(
                    "chosen-rate",
                    "chosen_rate",
                    f"no probe at {self.chosen_rate} req/s met the SLO",
                )
            want = round(self.chosen_rate / self.replicas, 3)
            if self.serving_capacity is not None and self.serving_capacity != want:
                issue(
                    "serving-capacity",
                    "serving_capacity",
                    f"is {self.serving_capacity}, but chosen_rate / replicas is {want}",
                )
        if self.confirmed is not None and not any(
            p.phase == "hold" for p in self.probes
        ):
            issue("confirmed", "confirmed", "is set, but no hold probe ran")
        return issues

"""Typed run outputs: one subpackage per artifact kind."""

from .base import (
    Artifact,
    ArtifactHeader,
    Producer,
    Run,
    RunTime,
    ValidationIssue,
)
from .registry import (
    LEGACY_BENCHMARK_REPORT_VERSIONS,
    artifact_model,
    load_artifact,
    register,
)

# Kinds register on import, so load_artifact() reads them.
from .calibration_report import CalibrationReportV01  # noqa: E402

__all__ = [
    "LEGACY_BENCHMARK_REPORT_VERSIONS",
    "Artifact",
    "ArtifactHeader",
    "CalibrationReportV01",
    "Producer",
    "Run",
    "RunTime",
    "ValidationIssue",
    "artifact_model",
    "load_artifact",
    "register",
]

"""accelerator-hours in the report integrate the per-tick accelerator allocation samples.

The collector samples scheduled and ready accelerators into
``accelerator_allocation_timeseries.json``; add_metrics_to_benchmark_report() integrates
them over the stage window with a zero-order hold and embeds the result under
observability.accelerator_hours. Scheduled-to-Ready accelerator time is the cold-start overhead.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from llmdbenchmark.analysis.benchmark_report.metrics_processor import (
    add_metrics_to_benchmark_report,
)
from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import Observability

BASE = datetime(2026, 10, 1, tzinfo=timezone.utc)


def _snapshot(at: datetime, allocated: float, ready: float) -> dict:
    return {
        "timestamp": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scheduled_accelerators": allocated,
        "ready_accelerators": ready,
        "pods": [],
    }


def _report(
    tmp_path: Path,
    snapshots: list[dict],
    window: tuple[datetime, datetime] | None = None,
) -> dict:
    processed = tmp_path / "processed"
    processed.mkdir(parents=True)
    (processed / "accelerator_allocation_timeseries.json").write_text(
        json.dumps({"snapshots": snapshots})
    )
    return add_metrics_to_benchmark_report({}, str(tmp_path), time_series_window=window)


def test_allocated_ready_and_cold_start_accelerator_hours(tmp_path: Path) -> None:
    # One accelerator allocated for 2 hours, serving all but the first 480 s. A real
    # collector ticks until the stage ends, so the series reaches window end.
    report = _report(
        tmp_path,
        [
            _snapshot(BASE, 1, 0),
            _snapshot(BASE + timedelta(seconds=480), 1, 1),
            _snapshot(BASE + timedelta(seconds=7200), 1, 1),
        ],
        window=(BASE, BASE + timedelta(seconds=7200)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["units"] == "accelerator-hours"
    assert accelerator_hours["allocated_accelerator_hours"] == 2.0
    assert accelerator_hours["ready_accelerator_hours"] == pytest.approx(
        1.8667, abs=1e-4
    )
    assert accelerator_hours["cold_start_accelerator_hours"] == pytest.approx(
        0.1333, abs=1e-4
    )
    assert accelerator_hours["overhead_accelerator_fraction"] == pytest.approx(
        0.0667, abs=1e-4
    )
    assert accelerator_hours["window_seconds"] == 7200.0
    assert accelerator_hours["samples"] == 2
    assert accelerator_hours["coverage_fraction"] == 1.0
    assert accelerator_hours["peak_allocated_accelerators"] == 1.0
    assert accelerator_hours["mean_allocated_accelerators"] == 1.0
    Observability(**report["results"]["observability"])


def test_window_clips_the_integral(tmp_path: Path) -> None:
    # 1 accelerator until the scale-up at +600 s, then 4 accelerators; only +300..+900 s counts.
    report = _report(
        tmp_path,
        [
            _snapshot(BASE, 1, 1),
            _snapshot(BASE + timedelta(seconds=600), 4, 4),
            _snapshot(BASE + timedelta(seconds=1200), 4, 4),
        ],
        window=(BASE + timedelta(seconds=300), BASE + timedelta(seconds=900)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["allocated_accelerator_hours"] == pytest.approx(
        0.4167, abs=1e-4
    )
    assert accelerator_hours["window_seconds"] == 600.0
    assert accelerator_hours["samples"] == 1
    assert accelerator_hours["coverage_fraction"] == 1.0
    assert accelerator_hours["peak_allocated_accelerators"] == 4.0
    assert accelerator_hours["mean_allocated_accelerators"] == pytest.approx(2.5)

    # The series before the scale-up is held across the window start: the first
    # 300 s are billed at 1 accelerator even though no sample falls in that interval.
    assert accelerator_hours["allocated_accelerator_hours"] == pytest.approx(
        (300 * 1 + 300 * 4) / 3600, abs=1e-4
    )


def test_failed_sample_is_a_gap_not_zero_accelerators(tmp_path: Path) -> None:
    failed = _snapshot(BASE, 0, 0)
    failed["collection_error"] = "kubectl get pods failed"
    report = _report(
        tmp_path,
        [failed, _snapshot(BASE + timedelta(seconds=3600), 2, 2)],
        window=(BASE, BASE + timedelta(seconds=7200)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["collection_errors"] == 1
    assert accelerator_hours["allocated_accelerator_hours"] == 2.0
    # Half the window has no observation at all.
    assert accelerator_hours["coverage_fraction"] == 0.5


def test_stopped_early_collector_is_flagged_by_coverage(tmp_path: Path) -> None:
    # The collector dies at +1800 s of a 7200 s stage. The integral still
    # holds the last sample to window end -- a stopped collector must not make
    # the run look cheap -- but coverage reports only what was observed.
    snapshots = [
        _snapshot(BASE + timedelta(seconds=t), 16, 16) for t in range(0, 1801, 15)
    ]
    report = _report(
        tmp_path,
        snapshots,
        window=(BASE, BASE + timedelta(seconds=7200)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["allocated_accelerator_hours"] == 32.0
    assert accelerator_hours["coverage_fraction"] == pytest.approx(0.2521, abs=1e-4)


def test_single_sample_reports_no_coverage(tmp_path: Path) -> None:
    # A collector that dies after one tick observed a point, not a window:
    # coverage is ~0, consistent with a collector that died after two ticks.
    # The integral still holds the sample to window end.
    report = _report(
        tmp_path,
        [_snapshot(BASE, 8, 8)],
        window=(BASE, BASE + timedelta(seconds=7200)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["allocated_accelerator_hours"] == 16.0
    assert accelerator_hours["coverage_fraction"] == 0.0


def test_mid_window_outage_lowers_coverage(tmp_path: Path) -> None:
    # Ticks every 15 s for the whole window, but every tick in [1800, 3600)
    # failed: the outage removes a quarter of the observed span instead of
    # silently reporting coverage 1.0.
    snapshots = []
    for t in range(0, 7200, 15):
        snapshot = _snapshot(BASE + timedelta(seconds=t), 16, 16)
        if 1800 <= t < 3600:
            snapshot["collection_error"] = "kubectl get pods failed"
        snapshots.append(snapshot)
    report = _report(
        tmp_path,
        snapshots,
        window=(BASE, BASE + timedelta(seconds=7200)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["collection_errors"] == 120
    assert accelerator_hours["coverage_fraction"] == pytest.approx(0.75, abs=1e-4)


def test_collection_errors_are_windowed(tmp_path: Path) -> None:
    # An error from before the stage window does not count against this stage;
    # the window itself was fully observed.
    snapshots = [
        _snapshot(BASE - timedelta(seconds=1800), 1, 1),
        _snapshot(BASE - timedelta(seconds=900), 1, 1),
        _snapshot(BASE, 1, 1),
        _snapshot(BASE + timedelta(seconds=3600), 1, 1),
        _snapshot(BASE + timedelta(seconds=7200), 1, 1),
    ]
    snapshots[0]["collection_error"] = "kubectl get pods failed"
    report = _report(
        tmp_path,
        snapshots,
        window=(BASE, BASE + timedelta(seconds=7200)),
    )

    accelerator_hours = report["results"]["observability"]["accelerator_hours"]
    assert accelerator_hours["collection_errors"] == 0
    assert accelerator_hours["coverage_fraction"] == 1.0


def test_a_single_sample_has_no_elapsed_time(tmp_path: Path) -> None:
    report = _report(tmp_path, [_snapshot(BASE, 8, 8)])

    assert "accelerator_hours" not in report["results"]["observability"]


def test_no_samples_adds_nothing(tmp_path: Path) -> None:
    report = _report(tmp_path, [], window=(BASE, BASE + timedelta(seconds=60)))

    assert "accelerator_hours" not in report["results"]["observability"]

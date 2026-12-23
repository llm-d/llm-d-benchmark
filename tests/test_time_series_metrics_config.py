"""Tests for configurable Prometheus time-series metric selection."""

from __future__ import annotations

import json
import runpy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from llmdbenchmark.analysis.benchmark_report.metrics_processor import (
    add_metrics_to_benchmark_report,
)


def test_process_metrics_uses_configured_metric_list(
    tmp_path: Path, monkeypatch
) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    (raw_dir / "pod-1_metrics.log").write_text(
        "# Timestamp: 2026-07-14T00:00:00Z\n"
        "# Pod: pod-1\n"
        "# Namespace: bench\n"
        "vllm:custom_metric 42\n"
        "vllm:num_requests_running 7\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("METRICS_DIR", str(metrics_dir))
    monkeypatch.setenv("LLMDBENCH_TIME_SERIES_METRICS", '["vllm:custom_metric"]')

    module = runpy.run_path(
        "workload/harnesses/process_metrics.py", run_name="process_metrics_test"
    )
    summary = module["aggregate_metrics"]()

    assert set(summary["pod-1"]["metrics"]) == {"vllm:custom_metric"}
    assert set(summary["_aggregated"]["metrics"]) == {"vllm:custom_metric"}
    assert json.loads(
        (processed_dir / "time_series_metrics.json").read_text(encoding="utf-8")
    ) == ["vllm:custom_metric"]


def test_report_includes_configured_custom_metric(tmp_path: Path) -> None:
    processed_dir = tmp_path / "processed"
    processed_dir.mkdir()
    (processed_dir / "time_series_metrics.json").write_text(
        '["vllm:custom_metric"]', encoding="utf-8"
    )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps(
            {
                "pod-1": {
                    "metrics": {
                        "vllm:custom_metric": {
                            "mean": 42.0,
                            "p50": 42.0,
                            "p99": 42.0,
                            "stddev": 0.0,
                            "unit": "requests",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = add_metrics_to_benchmark_report({}, str(tmp_path))
    metric = report["results"]["observability"]["vllm_custom_metric"]

    assert metric["components"][0]["statistics"]["mean"] == 42.0
    assert metric["components"][0]["statistics"]["units"] == "requests"


def _write_scrape(raw_dir: Path, pod: str, ts: str, lines: list[str]) -> None:
    (raw_dir / f"{pod}_{ts.replace(':', '').replace('-', '')}_metrics.log").write_text(
        f"# Timestamp: {ts}\n# Pod: {pod}\n# Namespace: bench\n"
        + "\n".join(lines)
        + "\n",
        encoding="utf-8",
    )


def _summary_with(metrics: dict) -> str:
    return json.dumps({"pod-1": {"metrics": metrics}})


def test_report_embeds_time_series(tmp_path: Path) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()

    for ts, kv, mem in (
        ("2026-07-14T00:00:00Z", "0.10", "1000000000"),
        ("2026-07-14T00:00:30Z", "0.50", "2000000000"),
    ):
        _write_scrape(
            raw_dir,
            "pod-1",
            ts,
            [
                f"vllm:kv_cache_usage_perc {kv}",
                f"vllm:gpu_memory_usage_bytes {mem}",
            ],
        )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with(
            {
                "vllm:kv_cache_usage_perc": {
                    "mean": 0.3,
                    "p50": 0.3,
                    "p99": 0.5,
                    "stddev": 0.2,
                },
            }
        ),
        encoding="utf-8",
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    obs = report["results"]["observability"]

    component = obs["components"][0]
    assert component["replica_id"] == "pod-1"
    ts_block = component["time_series"]

    assert ts_block["kv_cache_usage"]["units"] == "fraction"
    assert [p["value"] for p in ts_block["kv_cache_usage"]["series"]] == [0.10, 0.50]
    assert [p["ts"] for p in ts_block["kv_cache_usage"]["series"]] == [
        "2026-07-14T00:00:00+00:00",
        "2026-07-14T00:00:30+00:00",
    ]

    assert ts_block["gpu_memory_usage"]["units"] == "bytes"
    assert [p["value"] for p in ts_block["gpu_memory_usage"]["series"]] == [1e9, 2e9]

    # Statistics come from the same scrapes as the series: p99 of [0.10, 0.50].
    stats = obs["vllm_kv_cache_usage_perc"]["components"][0]["statistics"]
    assert stats["p99"] == pytest.approx(0.496)
    assert obs["time_series_interval"]["statistics_scope"] == "run"


def test_embedded_time_series_validates_under_v0_2(tmp_path: Path) -> None:
    """The embedded block must satisfy the v0.2 schema, not just extra="allow"."""
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import Observability

    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()

    for ts, kv, util, power in (
        ("2026-07-14T00:00:00Z", "0.10", "42", "250.5"),
        ("2026-07-14T00:00:30Z", "0.50", "77", "310.0"),
    ):
        _write_scrape(
            raw_dir,
            "qwen-decode-abc",
            ts,
            [
                f"vllm:kv_cache_usage_perc {kv}",
                f"DCGM_FI_DEV_GPU_UTIL {util}",
                f"DCGM_FI_DEV_POWER_USAGE {power}",
            ],
        )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-decode-abc": {"metrics": {}}}), encoding="utf-8"
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    observability = Observability(**report["results"]["observability"])

    component = observability.components[0]
    assert component.component_label == "decode-engine"
    assert component.replica_id == "qwen-decode-abc"
    populated = {
        field
        for field, value in component.time_series.model_dump().items()
        if value is not None
    }
    assert populated == {"kv_cache_usage", "gpu_utilization", "power_consumption"}


def test_embedded_time_series_covers_serving_metrics(tmp_path: Path) -> None:
    """Scheduling, prefix-cache and pool fields embed and validate under v0.2.1."""
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import Observability

    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()

    for ts, running, waiting, hits, queries in (
        ("2026-07-14T00:00:00Z", "3", "1", "10", "100"),
        ("2026-07-14T00:00:30Z", "5", "2", "40", "200"),
    ):
        _write_scrape(
            raw_dir,
            "qwen-decode-abc",
            ts,
            [
                f"vllm:num_requests_running {running}",
                f"vllm:num_requests_waiting {waiting}",
                "vllm:num_preemptions_total 2",
                f"vllm:prefix_cache_hits_total {hits}",
                f"vllm:prefix_cache_queries_total {queries}",
                "vllm:prompt_tokens_total 5000",
                "vllm:generation_tokens_total 1200",
            ],
        )
        _write_scrape(
            raw_dir,
            "qwen-router-epp-xyz",
            ts,
            [
                "inference_pool_average_kv_cache_utilization 0.25",
                f"inference_pool_average_queue_size {waiting}",
                f"inference_pool_average_running_requests {running}",
                "inference_pool_ready_pods 1",
            ],
        )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-decode-abc": {"metrics": {}}}), encoding="utf-8"
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    observability = Observability(**report["results"]["observability"])
    by_replica = {c.replica_id: c for c in observability.components}

    decode = by_replica["qwen-decode-abc"].time_series
    assert [p.value for p in decode.num_requests_running.series] == [3.0, 5.0]
    assert [p.value for p in decode.num_requests_waiting.series] == [1.0, 2.0]
    assert decode.num_requests_running.units == "count"
    assert decode.prompt_tokens.series[0].value == 5000.0
    assert decode.generation_tokens.series[0].value == 1200.0
    # Derived from the counters, since vLLM v1 exposes no hit-rate gauge, and
    # from their deltas, since a cache reset leaves the counters running.
    assert decode.prefix_cache_hit_rate.units == "percent"
    assert [p.value for p in decode.prefix_cache_hit_rate.series] == [30.0]

    epp = by_replica["qwen-router-epp-xyz"].time_series
    assert epp.pool_avg_kv_cache_utilization.units == "fraction"
    assert epp.pool_avg_queue_size.units == "count"
    assert [p.value for p in epp.pool_ready_pods.series] == [1.0, 1.0]


def test_embedded_time_series_splits_kv_offload_by_direction(tmp_path: Path) -> None:
    """Both transfer_type directions embed separately, not as one interleaved series."""
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2_1 import Observability

    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()

    for ts, store_bytes, load_bytes, store_time, load_time in (
        ("2026-07-14T00:00:00Z", "1000", "10", "1.5", "0.5"),
        ("2026-07-14T00:00:30Z", "4000", "40", "3.0", "1.0"),
    ):
        _write_scrape(
            raw_dir,
            "qwen-decode-abc",
            ts,
            [
                f'vllm:kv_offload_total_bytes_total{{engine="0",transfer_type="GPU_to_CPU"}} {store_bytes}',
                f'vllm:kv_offload_total_bytes_total{{engine="0",transfer_type="CPU_to_GPU"}} {load_bytes}',
                f'vllm:kv_offload_total_time_total{{engine="0",transfer_type="GPU_to_CPU"}} {store_time}',
                f'vllm:kv_offload_total_time_total{{engine="0",transfer_type="CPU_to_GPU"}} {load_time}',
            ],
        )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-decode-abc": {"metrics": {}}}), encoding="utf-8"
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    observability = Observability(**report["results"]["observability"])
    decode = observability.components[0].time_series

    assert [p.value for p in decode.kv_offload_store_bytes.series] == [1000.0, 4000.0]
    assert [p.value for p in decode.kv_offload_load_bytes.series] == [10.0, 40.0]
    assert [p.value for p in decode.kv_offload_store_time.series] == [1.5, 3.0]
    assert [p.value for p in decode.kv_offload_load_time.series] == [0.5, 1.0]
    assert decode.kv_offload_store_bytes.units == "bytes"
    assert decode.kv_offload_store_time.units == "s"


def _kv_offload_time_series(tmp_path: Path, extra: list[str]) -> Any:
    """Embed two scrapes of the flat KV-offload counters plus *extra* lines."""
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2_1 import Observability

    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    for ts, store_bytes, load_bytes, store_time, load_time in (
        ("2026-07-14T00:00:00Z", "1000", "10", "1.5", "0.5"),
        ("2026-07-14T00:00:30Z", "4000", "40", "3.0", "1.0"),
    ):
        _write_scrape(
            raw_dir,
            "qwen-decode-abc",
            ts,
            [
                f'vllm:kv_offload_store_bytes_total{{engine="0"}} {store_bytes}',
                f'vllm:kv_offload_load_bytes_total{{engine="0"}} {load_bytes}',
                f'vllm:kv_offload_store_time_total{{engine="0"}} {store_time}',
                f'vllm:kv_offload_load_time_total{{engine="0"}} {load_time}',
                *extra,
            ],
        )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-decode-abc": {"metrics": {}}}), encoding="utf-8"
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    observability = Observability(**report["results"]["observability"])
    return observability.components[0].time_series


def test_embedded_time_series_reads_flat_kv_offload_names(tmp_path: Path) -> None:
    """vLLM's flat per-direction counters fill the kv_offload_* series."""
    decode = _kv_offload_time_series(tmp_path, [])

    assert [p.value for p in decode.kv_offload_store_bytes.series] == [1000.0, 4000.0]
    assert [p.value for p in decode.kv_offload_load_bytes.series] == [10.0, 40.0]
    assert [p.value for p in decode.kv_offload_store_time.series] == [1.5, 3.0]
    assert [p.value for p in decode.kv_offload_load_time.series] == [0.5, 1.0]
    assert decode.kv_offload_store_bytes.units == "bytes"
    assert decode.kv_offload_store_time.units == "s"


def test_embedded_time_series_prefers_flat_kv_offload_names(tmp_path: Path) -> None:
    """With both names exposed the flat counter wins, and nothing is summed.

    A non-CPU offloading spec (e.g. vLLM's FSOffloadingSpec) still exposes the
    transfer_type counters, but at 0.
    """
    decode = _kv_offload_time_series(
        tmp_path,
        [
            'vllm:kv_offload_total_bytes_total{engine="0",transfer_type="GPU_to_CPU"} 0',
            'vllm:kv_offload_total_bytes_total{engine="0",transfer_type="CPU_to_GPU"} 0',
            'vllm:kv_offload_total_time_total{engine="0",transfer_type="GPU_to_CPU"} 0',
            'vllm:kv_offload_total_time_total{engine="0",transfer_type="CPU_to_GPU"} 0',
        ],
    )

    assert [p.value for p in decode.kv_offload_store_bytes.series] == [1000.0, 4000.0]
    assert [p.value for p in decode.kv_offload_load_bytes.series] == [10.0, 40.0]
    assert [p.value for p in decode.kv_offload_store_time.series] == [1.5, 3.0]
    assert [p.value for p in decode.kv_offload_load_time.series] == [0.5, 1.0]


def _metrics_dir_with(tmp_path: Path, lines: list[str]) -> Path:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    _write_scrape(raw_dir, "qwen-decode-abc", "2026-07-14T00:00:00Z", lines)
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-decode-abc": {"metrics": {}}}), encoding="utf-8"
    )
    return metrics_dir


def test_v0_2_1_field_bumps_declared_version(tmp_path: Path) -> None:
    """Embedding a v0.2.1-only field must bump the report's declared version."""
    metrics_dir = _metrics_dir_with(
        tmp_path, ["vllm:kv_cache_usage_perc 0.10", "vllm:num_requests_running 3"]
    )

    report = add_metrics_to_benchmark_report({"version": "0.2"}, str(metrics_dir))

    assert report["version"] == "0.2.1"


def test_v0_2_only_fields_keep_declared_version(tmp_path: Path) -> None:
    """A report with only v0.2 hardware fields must stay at v0.2."""
    metrics_dir = _metrics_dir_with(tmp_path, ["vllm:kv_cache_usage_perc 0.10"])

    report = add_metrics_to_benchmark_report({"version": "0.2"}, str(metrics_dir))

    ts = report["results"]["observability"]["components"][0]["time_series"]
    assert set(ts) == {"kv_cache_usage"}
    assert report["version"] == "0.2"


def test_report_time_series_disabled_by_env(tmp_path: Path, monkeypatch) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    _write_scrape(
        raw_dir, "pod-1", "2026-07-14T00:00:00Z", ["vllm:kv_cache_usage_perc 0.10"]
    )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with({"vllm:kv_cache_usage_perc": {"mean": 0.1}}), encoding="utf-8"
    )

    monkeypatch.setenv("METRICS_EMBED_TIME_SERIES", "false")
    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    obs = report["results"]["observability"]
    assert "components" not in obs
    assert obs["vllm_kv_cache_usage_perc"]["components"][0]["statistics"]["mean"] == 0.1
    assert obs["time_series_interval"]["scope"] == "disabled"


def test_report_time_series_downsampled(tmp_path: Path, monkeypatch) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    for i in range(50):
        _write_scrape(
            raw_dir,
            "pod-1",
            f"2026-07-14T00:{i // 60:02d}:{i % 60:02d}Z",
            [f"vllm:kv_cache_usage_perc {i / 100:.2f}"],
        )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with({"vllm:kv_cache_usage_perc": {"mean": 0.25}}), encoding="utf-8"
    )

    monkeypatch.setenv("METRICS_TS_MAX_POINTS", "10")
    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    series = report["results"]["observability"]["components"][0]["time_series"][
        "kv_cache_usage"
    ]["series"]
    assert len(series) <= 10
    assert series[0]["value"] == 0.0
    assert series[-1]["value"] == 0.49


def _windowed_series(tmp_path: Path, window) -> list[dict]:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    for i in range(6):
        _write_scrape(
            raw_dir,
            "pod-1",
            f"2026-07-14T00:00:{i:02d}Z",
            [f"vllm:kv_cache_usage_perc {i / 100:.2f}"],
        )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with({"vllm:kv_cache_usage_perc": {"mean": 0.03}}), encoding="utf-8"
    )
    report = add_metrics_to_benchmark_report(
        {}, str(metrics_dir), time_series_window=window
    )
    return report["results"]["observability"]["components"][0]["time_series"][
        "kv_cache_usage"
    ]["series"]


def test_report_time_series_clipped_to_window(tmp_path: Path) -> None:
    """A stage window keeps only that stage's samples, not the whole run's.

    Half-open, so the sample at the end bound belongs to the next stage alone.
    """
    window = (
        datetime(2026, 7, 14, 0, 0, 2, tzinfo=timezone.utc),
        datetime(2026, 7, 14, 0, 0, 4, tzinfo=timezone.utc),
    )
    assert [p["value"] for p in _windowed_series(tmp_path, window)] == [0.02, 0.03]


def test_stage_windows_parses_every_marker_variant(tmp_path: Path) -> None:
    """Rate-based, session-based and failed stages all yield a window.

    The marker strings are a contract with inference-perf's load generator.
    """
    from llmdbenchmark.analysis import _stage_windows

    prefix = "inference_perf.loadgen.load_generator - INFO -"
    (tmp_path / "stdout.log").write_text(
        f"2026-08-11 11:51:19,607 - {prefix} Stage 0 - run started\n"
        f"2026-08-11 11:51:57,120 - {prefix} Stage 0 - run completed\n"
        f"2026-08-11 11:52:00,001 - {prefix} Stage 1 - session-based run started\n"
        f"2026-08-11 11:52:40,002 - {prefix} Stage 1 - session-based run completed\n"
        f"2026-08-11 11:53:00,003 - {prefix} Stage 2 - run started\n"
        f"2026-08-11 11:53:30,004 - {prefix} Stage 2 - run failed\n"
        f"2026-08-11 11:54:00,005 - {prefix} Stage 3 - run started\n",
        encoding="utf-8",
    )

    windows = _stage_windows(tmp_path)

    # Stage 3 never terminated, so it keeps the whole-run series.
    assert sorted(windows) == [0, 1, 2]
    assert windows[1] == (
        datetime(2026, 8, 11, 11, 52, 0, tzinfo=timezone.utc),
        datetime(2026, 8, 11, 11, 52, 40, tzinfo=timezone.utc),
    )
    assert windows[2][1] == datetime(2026, 8, 11, 11, 53, 30, tzinfo=timezone.utc)


def test_stage_windows_parses_timed_out_and_interrupted_stages(
    tmp_path: Path,
) -> None:
    """inference-perf >= 0.7.1 logs these where 0.7.0 logged "run failed"."""
    from llmdbenchmark.analysis import _stage_windows

    prefix = "inference_perf.loadgen.load_generator - INFO -"
    (tmp_path / "stdout.log").write_text(
        f"2026-08-11 11:51:19,607 - {prefix} Stage 0 - run started\n"
        f"2026-08-11 11:51:57,120 - {prefix} Stage 0 - run timed out\n"
        f"2026-08-11 11:52:00,001 - {prefix} Stage 1 - session-based run started\n"
        f"2026-08-11 11:52:40,002 - {prefix} Stage 1 - session-based run interrupted\n",
        encoding="utf-8",
    )

    windows = _stage_windows(tmp_path)

    assert windows == {
        0: (
            datetime(2026, 8, 11, 11, 51, 19, tzinfo=timezone.utc),
            datetime(2026, 8, 11, 11, 51, 57, tzinfo=timezone.utc),
        ),
        1: (
            datetime(2026, 8, 11, 11, 52, 0, tzinfo=timezone.utc),
            datetime(2026, 8, 11, 11, 52, 40, tzinfo=timezone.utc),
        ),
    }


def test_stage_windows_missing_log_returns_empty(tmp_path: Path) -> None:
    """No stdout.log leaves the caller on the whole-run series."""
    from llmdbenchmark.analysis import _stage_windows

    assert _stage_windows(tmp_path) == {}


def test_stage_windows_rejects_inverted_window(tmp_path: Path) -> None:
    """A retry that never completed leaves an end before its start.

    Each event is last-write-wins, so the second "started" overwrites the first
    while "completed" still holds the first attempt's stamp.
    """
    from llmdbenchmark.analysis import _stage_windows

    prefix = "inference_perf.loadgen.load_generator - INFO -"
    (tmp_path / "stdout.log").write_text(
        f"2026-08-11 11:51:19,607 - {prefix} Stage 0 - run started\n"
        f"2026-08-11 11:51:57,120 - {prefix} Stage 0 - run completed\n"
        f"2026-08-11 11:59:00,001 - {prefix} Stage 0 - run started\n",
        encoding="utf-8",
    )

    assert _stage_windows(tmp_path) == {}


def test_report_stage_index_matches_native_idiom() -> None:
    """Stage extraction must agree with native_to_br0_2, which names the reports."""
    from llmdbenchmark.analysis import _REPORT_STAGE_RE

    for name, expected in (
        ("benchmark_report_v0.2,_stage_0_lifecycle_metrics.json.yaml", 0),
        ("benchmark_report_v0.2,_stage_10_lifecycle_metrics.json.yaml", 10),
        ("benchmark_report_v0.2,_stage_0_session_lifecycle_metrics.json.yaml", 0),
        ("x_stage_2_stage_5.yaml", 5),
    ):
        match = _REPORT_STAGE_RE.match(name)
        assert match and int(match.group(1)) == expected, name

    assert _REPORT_STAGE_RE.match("benchmark_report_v0.2,_results.json.yaml") is None


def test_report_version_stable_when_window_clips_everything(tmp_path: Path) -> None:
    """An empty clip must not change the declared version.

    Otherwise sibling reports in one sweep disagree, and a short stage validates
    against the stricter v0.2 model while its neighbours declare v0.2.1.
    """
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    _write_scrape(
        raw_dir,
        "pod-1",
        "2026-07-14T00:00:00Z",
        ["vllm:num_requests_running 3"],
    )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with({"vllm:num_requests_running": {"mean": 3.0}}), encoding="utf-8"
    )
    empty = (
        datetime(2026, 7, 14, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 14, 1, 0, 5, tzinfo=timezone.utc),
    )

    clipped = add_metrics_to_benchmark_report(
        {"version": "0.2"}, str(metrics_dir), time_series_window=empty
    )
    whole_run = add_metrics_to_benchmark_report({"version": "0.2"}, str(metrics_dir))

    assert clipped["version"] == whole_run["version"] == "0.2.1"
    interval = clipped["results"]["observability"]["time_series_interval"]
    assert interval["scope"] == "stage"
    assert interval["datapoints"] == 0
    assert interval["datapoints_available"] == 1
    assert interval["scraped_from"] == "2026-07-14T00:00:00+00:00"
    assert (
        whole_run["results"]["observability"]["time_series_interval"]["scope"] == "run"
    )


def test_stage_statistics_cover_the_stage_and_weight_the_hit_rate(
    tmp_path: Path,
) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    # Before the stage the pod served 50,000 queries without a hit. In the
    # stage, a quiet interval (10 queries, 0 hits) is followed by a busy one
    # (10,000 queries, 9,000 hits).
    scrapes = (
        ("2026-07-14T00:00:00Z", 50_000, 0, 7),
        ("2026-07-14T00:01:00Z", 50_000, 0, 1),
        ("2026-07-14T00:01:30Z", 50_010, 0, 2),
        ("2026-07-14T00:02:00Z", 60_010, 9_000, 3),
    )
    for ts, queries, hits, running in scrapes:
        _write_scrape(
            raw_dir,
            "pod-1",
            ts,
            [
                f"vllm:prefix_cache_queries_total {queries}",
                f"vllm:prefix_cache_hits_total {hits}",
                f"vllm:num_requests_running {running}",
            ],
        )
    (processed_dir / "time_series_metrics.json").write_text(
        '["vllm:prefix_cache_hit_rate", "vllm:num_requests_running"]',
        encoding="utf-8",
    )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with(
            {
                "vllm:prefix_cache_hit_rate": {"mean": 4.2, "unit": "%"},
                "vllm:num_requests_running": {"mean": 3.25, "unit": "requests"},
            }
        ),
        encoding="utf-8",
    )
    window = (
        datetime(2026, 7, 14, 0, 1, tzinfo=timezone.utc),
        datetime(2026, 7, 14, 0, 3, tzinfo=timezone.utc),
    )

    report = add_metrics_to_benchmark_report(
        {}, str(metrics_dir), time_series_window=window
    )
    obs = report["results"]["observability"]

    assert obs["time_series_interval"]["statistics_scope"] == "stage"
    hit_rate = obs["vllm_prefix_cache_hit_rate"]["components"][0]["statistics"]
    assert hit_rate["mean"] == pytest.approx(9_000 / 10_010 * 100)
    running = obs["vllm_num_requests_running"]["components"][0]["statistics"]
    assert running["mean"] == pytest.approx(2.0)


def test_stage_reports_parse_the_scrapes_once(tmp_path: Path, monkeypatch) -> None:
    from llmdbenchmark.analysis.benchmark_report import timeseries
    from llmdbenchmark.analysis.metrics_embed import embed_metrics

    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    raw_dir.mkdir(parents=True)
    (metrics_dir / "processed").mkdir()
    for ts in ("2026-08-18T10:00:30Z", "2026-08-18T10:02:30Z"):
        _write_scrape(raw_dir, "pod-1", ts, ["vllm:num_requests_running 1"])
    (metrics_dir / "processed" / "metrics_summary.json").write_text(
        _summary_with({"vllm:num_requests_running": {"mean": 1.0}}), encoding="utf-8"
    )
    (tmp_path / "stdout.log").write_text(
        "2026-08-18 10:00:00,1 INFO Stage 0 - run started\n"
        "2026-08-18 10:01:00,1 INFO Stage 0 - run completed\n"
        "2026-08-18 10:02:00,1 INFO Stage 1 - run started\n"
        "2026-08-18 10:03:00,1 INFO Stage 1 - run completed\n",
        encoding="utf-8",
    )
    for stage in (0, 1):
        (tmp_path / f"benchmark_report_v0.2,_stage_{stage}.json.yaml").write_text(
            "run:\n  uid: x\nresults: {}\n", encoding="utf-8"
        )
    calls = []
    original = timeseries.collect_time_series_data
    monkeypatch.setattr(
        timeseries,
        "collect_time_series_data",
        lambda *args, **kwargs: calls.append(args) or original(*args, **kwargs),
    )

    assert embed_metrics(metrics_dir, tmp_path, log=None) == 2
    assert len(calls) == 1


def test_hit_rate_sums_the_engines_of_a_pod(tmp_path: Path) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    # Engine 0 hits 90 of 100 queries, engine 1 hits 0 of 100.
    for ts, queries, hits in (
        ("2026-07-14T00:00:00Z", 1000, 0),
        ("2026-07-14T00:01:00Z", 1100, 90),
    ):
        _write_scrape(
            raw_dir,
            "pod-1",
            ts,
            [
                f'vllm:prefix_cache_queries_total{{engine="0"}} {queries}',
                f'vllm:prefix_cache_hits_total{{engine="0"}} {hits}',
                f'vllm:prefix_cache_queries_total{{engine="1"}} {queries}',
                'vllm:prefix_cache_hits_total{engine="1"} 0',
            ],
        )
    (processed_dir / "time_series_metrics.json").write_text(
        '["vllm:prefix_cache_hit_rate"]', encoding="utf-8"
    )
    (processed_dir / "metrics_summary.json").write_text(
        _summary_with({"vllm:prefix_cache_hit_rate": {"mean": 0.0, "unit": "%"}}),
        encoding="utf-8",
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    obs = report["results"]["observability"]

    stats = obs["vllm_prefix_cache_hit_rate"]["components"][0]["statistics"]
    assert stats["mean"] == pytest.approx(45.0)
    series = obs["components"][0]["time_series"]["prefix_cache_hit_rate"]["series"]
    assert [p["value"] for p in series] == [pytest.approx(45.0)]


def test_epp_signals_fold_their_endpoint_series(tmp_path: Path) -> None:
    """Per-endpoint router series embed as the sum the autoscaler reads.

    The parser keeps every series of a metric in one list; embedding it as is
    would plot each endpoint's value at the same instant.
    """
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import Observability

    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    for ts, a, b in (
        ("2026-07-14T00:00:00Z", 3, 4),
        ("2026-07-14T00:00:30Z", 5, -2),
    ):
        _write_scrape(
            raw_dir,
            "qwen-router-epp-xyz",
            ts,
            [
                f'llm_d_epp_inflight_requests{{endpoint_name="decode-a"}} {a}',
                f'llm_d_epp_inflight_requests{{endpoint_name="decode-b"}} {b}',
                f'llm_d_epp_request_error_total{{error_code="ServiceUnavailable"}} {a}',
                f'llm_d_epp_request_error_total{{error_code="Internal"}} {b}',
            ],
        )
    (processed_dir / "time_series_metrics.json").write_text(
        '["llm_d_epp_inflight_requests"]', encoding="utf-8"
    )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-router-epp-xyz": {"metrics": {}}}), encoding="utf-8"
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    obs = report["results"]["observability"]
    Observability(**obs)

    component = obs["components"][0]
    assert component["component_label"] == "Inference Scheduler (EPP)"
    ts_block = component["time_series"]
    assert [p["value"] for p in ts_block["epp_inflight_requests"]["series"]] == [7, 3]
    assert [p["value"] for p in ts_block["epp_request_errors"]["series"]] == [7, 3]

    # The statistics fold the same way, so they describe the plotted series.
    entry = obs["llm_d_epp_inflight_requests"]["components"][0]
    assert entry["role"] == "epp"
    assert entry["statistics"]["mean"] == pytest.approx(5.0)


def test_pool_saturation_takes_the_highest_stage(tmp_path: Path) -> None:
    """Per-stage saturation is not additive: embed the highest, as max() reads it."""
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    processed_dir = metrics_dir / "processed"
    raw_dir.mkdir(parents=True)
    processed_dir.mkdir()
    _write_scrape(
        raw_dir,
        "qwen-router-epp-xyz",
        "2026-07-14T00:00:00Z",
        [
            'llm_d_epp_flow_control_pool_saturation{stage="prefill"} 0.4',
            'llm_d_epp_flow_control_pool_saturation{stage="decode"} 1.3',
            'llm_d_epp_flow_control_pool_saturation{stage="effective"} 1.3',
        ],
    )
    (processed_dir / "metrics_summary.json").write_text(
        json.dumps({"qwen-router-epp-xyz": {"metrics": {}}}), encoding="utf-8"
    )

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    series = report["results"]["observability"]["components"][0]["time_series"][
        "epp_flow_control_pool_saturation"
    ]
    # Unbounded (1.0 is the router's set point), so not a portion.
    assert series["units"] == "ratio"
    assert [p["value"] for p in series["series"]] == [1.3]


def _write_replica_snapshots(processed_dir: Path, desired_ready: list) -> None:
    snapshots = [
        {
            "timestamp": (
                datetime(2026, 7, 14, tzinfo=timezone.utc) + timedelta(seconds=10 * i)
            ).isoformat(),
            "namespace": "bench",
            "controllers": [
                {
                    "name": "qwen-decode",
                    "kind": "Deployment",
                    "role": "decode",
                    "desired_replicas": desired,
                    "ready_replicas": ready,
                    "available_replicas": ready,
                }
            ],
        }
        for i, (desired, ready) in enumerate(desired_ready)
    ]
    (processed_dir / "replica_status_timeseries.json").write_text(
        json.dumps({"snapshots": snapshots}), encoding="utf-8"
    )


def test_replica_counts_embed_per_controller(tmp_path: Path) -> None:
    """Desired and ready replicas embed as a step series, one component per controller.

    Only the samples around each change are kept, so downsampling a long run
    cannot drop a short scale-up.
    """
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import Observability

    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_replica_snapshots(
        processed_dir, [(1, 1), (1, 1), (2, 1), (2, 1), (2, 2), (2, 2)]
    )

    report = add_metrics_to_benchmark_report({"version": "0.2"}, str(metrics_dir))
    obs = report["results"]["observability"]
    Observability(**obs)

    assert report["version"] == "0.2.2"
    component = obs["components"][0]
    assert component["component_label"] == "decode-engine"
    assert component["replica_id"] == "qwen-decode"
    desired = component["time_series"]["desired_replicas"]["series"]
    ready = component["time_series"]["ready_replicas"]["series"]
    assert [(p["ts"][17:19], p["value"]) for p in desired] == [
        ("00", 1),
        ("10", 1),
        ("20", 2),
        ("50", 2),
    ]
    assert [(p["ts"][17:19], p["value"]) for p in ready] == [
        ("00", 1),
        ("30", 1),
        ("40", 2),
        ("50", 2),
    ]


def test_replica_counts_clip_to_the_stage_window(tmp_path: Path) -> None:
    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_replica_snapshots(processed_dir, [(1, 1), (2, 1), (3, 2), (3, 3)])
    window = (
        datetime(2026, 7, 14, 0, 0, 10, tzinfo=timezone.utc),
        datetime(2026, 7, 14, 0, 0, 30, tzinfo=timezone.utc),
    )

    report = add_metrics_to_benchmark_report(
        {}, str(metrics_dir), time_series_window=window
    )
    desired = report["results"]["observability"]["components"][0]["time_series"][
        "desired_replicas"
    ]["series"]
    assert [p["value"] for p in desired] == [2, 3]


def test_process_metrics_folds_each_scrape(tmp_path: Path, monkeypatch) -> None:
    """metrics_summary.json folds per scrape too, so its means match the report's."""
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    (metrics_dir / "processed").mkdir(parents=True)
    raw_dir.mkdir()
    for ts, a, b in (("2026-07-14T00:00:00Z", 3, 4), ("2026-07-14T00:00:30Z", 5, -2)):
        _write_scrape(
            raw_dir,
            "qwen-router-epp-xyz",
            ts,
            [
                f'llm_d_epp_inflight_requests{{endpoint_name="decode-a"}} {a}',
                f'llm_d_epp_inflight_requests{{endpoint_name="decode-b"}} {b}',
                'llm_d_epp_flow_control_pool_saturation{stage="prefill"} 0.4',
                'llm_d_epp_flow_control_pool_saturation{stage="decode"} 1.3',
            ],
        )
    monkeypatch.setenv("METRICS_DIR", str(metrics_dir))
    monkeypatch.setenv(
        "LLMDBENCH_TIME_SERIES_METRICS",
        '["llm_d_epp_inflight_requests", "llm_d_epp_flow_control_pool_saturation"]',
    )

    module = runpy.run_path(
        "workload/harnesses/process_metrics.py", run_name="process_metrics_test"
    )
    summary = module["aggregate_metrics"]()

    pod = summary["qwen-router-epp-xyz"]["metrics"]
    assert pod["llm_d_epp_inflight_requests"]["mean"] == pytest.approx(5.0)
    assert pod["llm_d_epp_flow_control_pool_saturation"]["mean"] == pytest.approx(1.3)


def test_process_metrics_folds_like_the_report() -> None:
    """The harness script cannot import the report package; keep the tables equal."""
    from llmdbenchmark.analysis.benchmark_report import metrics_processor

    module = runpy.run_path(
        "workload/harnesses/process_metrics.py", run_name="process_metrics_test"
    )
    assert module["SERIES_AGGREGATION"] == metrics_processor._SERIES_AGGREGATION


def test_replica_counts_keep_every_step(tmp_path: Path, monkeypatch) -> None:
    """More changes than the point cap: every step survives, none becomes a ramp."""
    monkeypatch.setenv("LLMDBENCH_METRICS_TS_MAX_POINTS", "8")
    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    flapping = [1 + i % 2 for i in range(12)]
    _write_replica_snapshots(processed_dir, [(d, 1) for d in flapping])

    report = add_metrics_to_benchmark_report({}, str(metrics_dir))
    desired = report["results"]["observability"]["components"][0]["time_series"][
        "desired_replicas"
    ]["series"]
    # Every sample is a change, so all 12 stay despite the cap of 8.
    assert [p["value"] for p in desired] == flapping


def test_replica_version_ignores_the_stage_window(tmp_path: Path) -> None:
    """A stage with no snapshots declares the same version as its siblings."""
    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_replica_snapshots(processed_dir, [(1, 1), (2, 2)])
    window = (
        datetime(2026, 7, 14, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 14, 1, 0, 30, tzinfo=timezone.utc),
    )

    report = add_metrics_to_benchmark_report(
        {"version": "0.2"}, str(metrics_dir), time_series_window=window
    )

    assert "components" not in report["results"]["observability"]
    assert report["version"] == "0.2.2"


def test_autoscaling_fields_declare_0_2_2_and_load(tmp_path: Path) -> None:
    """A 0.2.1 report that embeds a 0.2.2 field declares 0.2.2 and still loads.

    0.2.2 requires ``kind``, which a 0.2.1 report may omit, so it is added.
    """
    from llmd_benchmark_report import load_artifact, load_benchmark_report

    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_replica_snapshots(processed_dir, [(1, 1), (2, 2)])
    report = {"version": "0.2.1", "run": {"uid": "run"}, "results": {}}

    report = add_metrics_to_benchmark_report(report, str(metrics_dir))

    assert (report["version"], report["kind"]) == ("0.2.2", "benchmark-report")
    assert load_benchmark_report(report).version == "0.2.2"
    assert load_artifact(report).version == "0.2.2"


def test_converters_still_declare_0_2_1() -> None:
    """Only a report that embeds a 0.2.2 field declares it."""
    from llmd_benchmark_report.artifacts.benchmark_report.v0_2.schema import (
        VERSION,
        BenchmarkReportV02,
    )

    assert VERSION == "0.2.1"
    assert "0.2.2" in BenchmarkReportV02.VERSIONS
    assert "0.2.2" not in BenchmarkReportV02.LEGACY_VERSIONS


def test_saturation_units_agree_between_statistics_and_series(
    tmp_path: Path, monkeypatch
) -> None:
    metrics_dir = tmp_path / "metrics"
    raw_dir = metrics_dir / "raw"
    (metrics_dir / "processed").mkdir(parents=True)
    raw_dir.mkdir()
    _write_scrape(
        raw_dir,
        "qwen-router-epp-xyz",
        "2026-07-14T00:00:00Z",
        [
            'llm_d_epp_flow_control_pool_saturation{stage="prefill"} 0.4',
            'llm_d_epp_flow_control_pool_saturation{stage="decode"} 1.3',
        ],
    )
    monkeypatch.setenv("METRICS_DIR", str(metrics_dir))
    monkeypatch.setenv(
        "LLMDBENCH_TIME_SERIES_METRICS", '["llm_d_epp_flow_control_pool_saturation"]'
    )
    # As the harness runs it: writes processed/metrics_summary.json.
    runpy.run_path(
        "workload/harnesses/process_metrics.py", run_name="process_metrics_test"
    )["aggregate_metrics"]()

    obs = add_metrics_to_benchmark_report({}, str(metrics_dir))["results"][
        "observability"
    ]
    stats = obs["llm_d_epp_flow_control_pool_saturation"]["components"][0]
    series = obs["components"][0]["time_series"]["epp_flow_control_pool_saturation"]
    assert stats["statistics"]["units"] == series["units"] == "ratio"


def _write_controller_snapshots(processed_dir: Path, snapshots: list) -> None:
    (processed_dir / "replica_status_timeseries.json").write_text(
        json.dumps({"snapshots": snapshots}), encoding="utf-8"
    )


def _controller(name: str, role: str, desired: int, ready: int, kind="Deployment"):
    return {
        "name": name,
        "kind": kind,
        "role": role,
        "desired_replicas": desired,
        "ready_replicas": ready,
        "available_replicas": ready,
    }


def test_replica_components_are_labelled_by_controller_role(tmp_path: Path) -> None:
    """The dry-run shadow and FMA requesters are not inference engines.

    The shadow runs no pods, so only what the autoscaler asked for is embedded.
    """
    from llmdbenchmark.analysis.benchmark_report.schema_v0_2 import Observability

    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_controller_snapshots(
        processed_dir,
        [
            {
                "timestamp": "2026-07-14T00:00:00Z",
                "controllers": [
                    _controller("qwen-decode", "decode", 2, 2),
                    _controller("qwen-decode-dryrun", "decode-dryrun", 3, 0),
                    _controller("qwen-requester", "requester", 1, 1),
                ],
            }
        ],
    )

    obs = add_metrics_to_benchmark_report({}, str(metrics_dir))["results"][
        "observability"
    ]
    Observability(**obs)

    by_id = {c["replica_id"]: c for c in obs["components"]}
    assert by_id["qwen-decode"]["component_label"] == "decode-engine"
    shadow = by_id["qwen-decode-dryrun"]
    assert shadow["component_label"] == "decode-engine (autoscaling dry-run)"
    assert set(shadow["time_series"]) == {"desired_replicas"}
    assert by_id["qwen-requester"]["component_label"] == "FMA requester"


def test_replica_snapshots_mix_naive_and_utc_timestamps(tmp_path: Path) -> None:
    """A naive timestamp reads as UTC, as clip_to_window reads it, instead of failing."""
    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_controller_snapshots(
        processed_dir,
        [
            {
                "timestamp": "2026-07-14T00:00:00",
                "controllers": [_controller("qwen-decode", "decode", 1, 1)],
            },
            {
                "timestamp": "2026-07-14T00:00:10Z",
                "controllers": [_controller("qwen-decode", "decode", 2, 1)],
            },
        ],
    )

    obs = add_metrics_to_benchmark_report({}, str(metrics_dir))["results"][
        "observability"
    ]
    desired = obs["components"][0]["time_series"]["desired_replicas"]["series"]
    assert [(p["ts"], p["value"]) for p in desired] == [
        ("2026-07-14T00:00:00+00:00", 1),
        ("2026-07-14T00:00:10+00:00", 2),
    ]


def test_controllers_sharing_a_name_stay_separate(tmp_path: Path) -> None:
    metrics_dir = tmp_path / "metrics"
    processed_dir = metrics_dir / "processed"
    processed_dir.mkdir(parents=True)
    _write_controller_snapshots(
        processed_dir,
        [
            {
                "timestamp": "2026-07-14T00:00:00Z",
                "controllers": [
                    _controller("qwen-decode", "decode", 2, 2),
                    _controller("qwen-decode", "decode", 4, 4, kind="StatefulSet"),
                ],
            }
        ],
    )

    obs = add_metrics_to_benchmark_report({}, str(metrics_dir))["results"][
        "observability"
    ]
    desired = {
        c["replica_id"]: [
            p["value"] for p in c["time_series"]["desired_replicas"]["series"]
        ]
        for c in obs["components"]
    }
    assert desired == {"Deployment/qwen-decode": [2], "StatefulSet/qwen-decode": [4]}


def test_json_schema_requires_kind_after_the_legacy_revisions() -> None:
    """The JSON schema matches the model: 0.2 and 0.2.1 may omit kind, 0.2.2 may not."""
    from llmd_benchmark_report import make_json_schema

    schema = json.loads(make_json_schema("0.2.2"))
    assert "kind" not in schema["required"]
    assert {
        "if": {
            "properties": {"version": {"not": {"enum": ["0.2", "0.2.1"]}}},
            "required": ["version"],
        },
        "then": {"required": ["kind"]},
    } in schema["allOf"]

"""Mean and spread over the repeated runs of a treatment."""

from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from llmdbenchmark.analysis.repeats import write_repeats
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.steps import step_12_analyze_results

STAGE_0 = "benchmark_report_v0.2,_stage_0_lifecycle_metrics.json.yaml"
STAGE_1 = "benchmark_report_v0.2,_stage_1_lifecycle_metrics.json.yaml"
RUNS = {("stack", "a"): ["h-a-1-x", "h-a-2-y"], ("stack", "b"): ["h-b-1-z"]}


def _report(results: Path, directory: str, name: str, ttft: float) -> None:
    latency = {"time_to_first_token": {"units": "s", "p99": ttft}}
    performance = {"aggregate": {"latency": latency}, "samples": [1, 2]}
    body = {"results": {"request_performance": performance}}
    path = results / directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body), encoding="utf-8")


def _write(results: Path) -> dict:
    """Return {(treatment, pod, report): metrics} of the written summary."""
    data = yaml.safe_load(write_repeats(results, RUNS).read_text(encoding="utf-8"))
    return {
        (t["treatment"], r["pod"], r["report"]): r["metrics"]
        for t in data["treatments"]
        for r in t["reports"]
    }


TTFT = "request_performance.aggregate.latency.time_to_first_token.p99"


def test_mean_and_spread_for_each_pod_and_stage(tmp_path: Path) -> None:
    _report(tmp_path, "h-a-1-x_1", STAGE_0, 1.0)
    _report(tmp_path, "h-a-2-y_1", STAGE_0, 2.0)
    _report(tmp_path, "h-a-1-x_2", STAGE_0, 5.0)
    _report(tmp_path, "h-a-2-y_2", STAGE_0, 5.0)
    _report(tmp_path, "h-a-1-x_1", STAGE_1, 7.0)
    _report(tmp_path, "h-b-1-z_1", STAGE_0, 9.0)

    summary = _write(tmp_path)

    assert set(summary) == {
        ("a", "1", STAGE_0),
        ("a", "2", STAGE_0),
        ("a", "1", STAGE_1),
        ("b", "1", STAGE_0),
    }
    assert summary["a", "1", STAGE_0] == {
        TTFT: {
            "units": "s",
            "runs": 2,
            "mean": 1.5,
            "stddev": pytest.approx(0.5**0.5),
            "min": 1.0,
            "max": 2.0,
        }
    }
    assert summary["a", "2", STAGE_0][TTFT]["stddev"] == 0
    # The second run has no report for this stage.
    assert summary["a", "1", STAGE_1][TTFT]["runs"] == 1
    assert summary["a", "1", STAGE_1][TTFT]["stddev"] is None
    assert summary["b", "1", STAGE_0][TTFT]["mean"] == 9.0


def test_result_names_with_a_timestamp_match(tmp_path: Path) -> None:
    name = "benchmark_report_v0.2,_openai-infqps-m-{}.json.yaml"
    _report(tmp_path, "h-a-1-x_1", name.format("20261222-101500"), 1.0)
    _report(tmp_path, "h-a-2-y_1", name.format("20261222-102000"), 3.0)

    summary = _write(tmp_path)

    assert summary["a", "1", name.format("*")][TTFT]["mean"] == 2.0


@pytest.mark.parametrize("repeats", [1, 2])
def test_analysis_step_writes_the_summary_for_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repeats: int
) -> None:
    monkeypatch.setattr(step_12_analyze_results, "run_analysis", lambda *_: None)
    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, logger=Mock())
    context.repeats = repeats
    context.treatment_runs = RUNS
    _report(context.run_results_dir(), "h-a-1-x_1", STAGE_0, 1.0)

    assert step_12_analyze_results.AnalyzeResultsStep().execute(context).success
    assert (context.run_results_dir() / "repeats.yaml").exists() == (repeats > 1)

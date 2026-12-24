"""The aiperf import reads the result shape aiperf v0.13 writes.

aiperf v0.13 dropped ``loadgen`` from ``input_config``: the concurrency is the
profiling phase's (``phases[].concurrency``), a dataset is a ``datasets[]``
entry and the model a ``models.items[]`` entry. The fixture is an AgentX run
(``--scenario inferencex-agentx-mvp``, concurrency 2) replaying a public trace
dataset, from a live run with its URL, model and paths replaced.
"""

import json
import time
from pathlib import Path

import pytest

from llmd_benchmark_report import native_to_br0_2
from llmd_benchmark_report.native_to_br0_2 import import_aiperf

FIXTURE = Path(__file__).parent / "fixtures" / "aiperf_v0_13_agentx.json"


def _results() -> dict:
    return json.loads(FIXTURE.read_text())


def _import(tmp_path, results: dict):
    path = tmp_path / "profile_export_aiperf.json"
    path.write_text(json.dumps(results))
    return import_aiperf(str(path))


def test_concurrency_comes_from_the_profiling_phase(tmp_path):
    assert _import(tmp_path, _results()).scenario.load.standardized.concurrency == 2


def test_a_phase_named_profiling_without_a_kind_counts(tmp_path):
    results = _results()
    del results["input_config"]["phases"][0]["kind"]
    assert _import(tmp_path, results).scenario.load.standardized.concurrency == 2


def test_the_warmup_phase_is_not_the_concurrency(tmp_path):
    results = _results()
    results["input_config"]["phases"].insert(
        0, {"name": "warmup", "kind": "warmup", "concurrency": 7}
    )
    assert _import(tmp_path, results).scenario.load.standardized.concurrency == 2


@pytest.mark.parametrize("value", [1, 4])
def test_each_sweep_result_set_keeps_its_own_concurrency(tmp_path, value):
    results = _results()
    results["input_config"]["phases"][0]["concurrency"] = value
    assert _import(tmp_path, results).scenario.load.standardized.concurrency == value


def test_a_replayed_dataset_is_sampled_not_random(tmp_path):
    assert _import(tmp_path, _results()).scenario.load.standardized.source == "sampled"


def test_synthetic_prompts_stay_random(tmp_path):
    results = _results()
    results["input_config"]["datasets"] = [{"name": "main", "type": "synthetic"}]
    assert _import(tmp_path, results).scenario.load.standardized.source == "random"


def test_tool_version_is_the_one_aiperf_stamped(tmp_path):
    """As the release tag, the form the harness pod records (v0.13.0)."""
    report = _import(tmp_path, _results())
    assert report.scenario.load.standardized.tool_version == "v0.13.0"


@pytest.fixture
def new_york(monkeypatch):
    """A converter that is not on UTC, unlike the harness pod."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_run_time_is_the_result_sets_own_window_in_utc(tmp_path, new_york):
    """Each sweep value's report gets its own window, not the harness run's.

    aiperf's times are naive, written in the pod's zone, which is UTC: they stay
    UTC whatever zone the converter runs in.
    """
    run_time = _import(tmp_path, _results()).run.time
    assert run_time.start.isoformat() == "2026-12-10T20:13:37+00:00"
    assert run_time.end.isoformat() == "2026-12-10T20:17:07+00:00"
    assert run_time.duration == "PT210.001871S"


def test_a_time_with_an_offset_keeps_it(tmp_path, new_york):
    results = _results()
    results["start_time"] = "2026-12-10T15:13:37-05:00"
    results["end_time"] = "2026-12-10T15:17:07-05:00"
    run_time = _import(tmp_path, results).run.time
    assert run_time.start.isoformat() == "2026-12-10T15:13:37-05:00"


def test_no_result_window_keeps_the_harness_one(tmp_path, monkeypatch):
    results = _results()
    del results["start_time"]
    harness = {"start": "2026-12-10T20:11:50Z", "end": "2026-12-10T20:17:08Z"}
    real = native_to_br0_2._populate_benchmark_report_from_envars

    def with_harness_time():
        br_dict = real()
        br_dict["run"]["time"] = dict(harness)
        return br_dict

    monkeypatch.setattr(
        native_to_br0_2, "_populate_benchmark_report_from_envars", with_harness_time
    )
    time = _import(tmp_path, results).run.time
    assert (time.start.isoformat(), time.end.isoformat()) == (
        "2026-12-10T20:11:50+00:00",
        "2026-12-10T20:17:08+00:00",
    )


def test_an_engine_without_a_model_gets_the_one_aiperf_used(tmp_path, monkeypatch):
    real = native_to_br0_2._populate_benchmark_report_from_envars

    def with_unnamed_engine():
        br_dict = real()
        br_dict["scenario"]["stack"] = [
            {
                "metadata": {"label": "", "cfg_id": "x", "schema_version": "0.0.1"},
                "standardized": {
                    "kind": "inference_engine",
                    "tool": "",
                    "tool_version": "",
                    "role": "replica",
                    "replicas": 1,
                    "model": {"name": ""},
                    "accelerator": {
                        "model": "",
                        "count": 1,
                        "parallelism": {"tp": 1, "dp": 1, "dp_local": 1, "workers": 1},
                    },
                },
                "native": {"args": {}, "envars": {}},
            }
        ]
        return br_dict

    monkeypatch.setattr(
        native_to_br0_2, "_populate_benchmark_report_from_envars", with_unnamed_engine
    )
    engine = _import(tmp_path, _results()).scenario.stack[0].standardized
    assert engine.model.name == "org/model"


def test_the_metrics_are_converted(tmp_path):
    aggregate = _import(tmp_path, _results()).results.request_performance.aggregate
    assert (aggregate.requests.total, aggregate.requests.failures) == (14, 0)
    assert aggregate.latency.time_to_first_token.mean == pytest.approx(1.2756255485)
    assert aggregate.throughput.output_token_rate.mean == pytest.approx(
        138.3130539173279
    )

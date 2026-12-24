"""llmdbenchmark calibrate serving-capacity: the R search and its report."""

from __future__ import annotations

import argparse

import pytest
import yaml

from llmdbenchmark.interface import calibrate as calibrate_interface
from llmdbenchmark.run import calibrate
from llmdbenchmark.run.autoscaling_sizing import Stage

TARGET = 2.0


def _stage(i: int, rate: float, ok: bool) -> Stage:
    return Stage(
        name=f"stage_{i}",
        start=0.0,
        end=1.0,
        offered_rate=rate,
        ttft_p90=0.5 if ok else 5.0,
        failures=0,
        ttft_min=0.2,
        latency_mean=3.0,
    )


class FakePool:
    """A pool that meets the SLO up to `knee` req/s in a stage, up to `hold_knee` in a hold."""

    def __init__(self, workspace, knee, hold_knee=None, ready=(1,)):
        self.workspace, self.knee = workspace, knee
        self.hold_knee = knee if hold_knee is None else hold_knee
        self._ready, self.runs, self.resumed = list(ready), [], None

    def pause(self, replicas):
        return ["scaledobject.keda.sh/decode"]

    def resume(self, names):
        self.resumed = names

    def ready(self):
        return self._ready.pop(0) if len(self._ready) > 1 else self._ready[0]

    def drain(self, timeout_s):
        return True

    def measure(self, rates, seconds):
        self.runs.append((list(rates), seconds))
        knee = self.hold_knee if seconds > 120 else self.knee
        return [_stage(i, r, r <= knee) for i, r in enumerate(rates)]


def _search(pool, rates, **kw):
    return calibrate.search(rates, pool.measure, TARGET, 120, **kw)


def test_bisection_narrows_the_ladder_bracket(tmp_path):
    pool = FakePool(tmp_path, knee=1.4)
    probes, chosen = _search(pool, [0.5, 1, 2])
    assert [(p.phase, p.rate, p.ok) for p in probes] == [
        ("ladder", 0.5, True),
        ("ladder", 1, True),
        ("ladder", 2, False),
        ("bisect", 1.5, False),
        ("bisect", 1.25, True),
        ("bisect", 1.375, True),
    ]
    assert chosen.rate == 1.375
    # every bisection probe is its own one-stage run
    assert pool.runs[1:] == [([1.5], 120), ([1.25], 120), ([1.375], 120)]


def test_bisection_stops_when_the_bracket_is_narrow(tmp_path):
    pool = FakePool(tmp_path, knee=1.4)
    probes, chosen = _search(pool, [0.5, 1, 2], bisect_steps=10, min_gap=0.1)
    # 1.375..1.5 is within 10% of 1.375: three steps, not ten
    assert [p.rate for p in probes if p.phase == "bisect"] == [1.5, 1.25, 1.375]
    assert chosen.rate == 1.375


def test_a_pass_above_a_miss_is_noise(tmp_path):
    pool = FakePool(tmp_path, knee=10)
    pool.measure = lambda rates, s: [_stage(i, r, r != 1) for i, r in enumerate(rates)]
    probes, chosen = calibrate.search([0.5, 1, 2], pool.measure, TARGET, 120)
    # 2 passed above the miss at 1: the bracket is 0.5..1, not 2..
    assert [p.rate for p in probes if p.phase == "bisect"] == [0.75, 0.875, 0.938]
    assert chosen.rate == 0.938


def test_hold_miss_falls_back_to_the_next_lower_pass(tmp_path):
    pool = FakePool(tmp_path, knee=1.4, hold_knee=1.3)
    probes, chosen = _search(pool, [0.5, 1, 2], hold_seconds=600)
    assert (probes[-1].phase, probes[-1].rate, probes[-1].ok) == ("hold", 1.375, False)
    assert chosen.rate == 1.25
    doc = calibrate.report(probes, chosen, 1, TARGET)
    assert doc["serving_capacity"] == 1.25 and doc["confirmed"] is False


def test_hold_pass_confirms(tmp_path):
    pool = FakePool(tmp_path, knee=1.4)
    probes, chosen = _search(pool, [0.5, 1, 2], hold_seconds=600)
    assert pool.runs[-1] == ([1.375], 600)
    doc = calibrate.report(probes, chosen, 2, TARGET)
    assert doc["confirmed"] is True and doc["serving_capacity"] == 0.688


def test_hold_miss_on_the_only_pass_leaves_no_r(tmp_path):
    pool = FakePool(tmp_path, knee=0.6, hold_knee=0.1)
    probes, chosen = _search(pool, [0.5, 1], bisect_steps=0, hold_seconds=600)
    assert chosen is None
    assert calibrate.report(probes, chosen, 1, TARGET)["serving_capacity"] is None


def test_every_ladder_rate_passing_skips_bisection(tmp_path):
    pool = FakePool(tmp_path, knee=10)
    probes, chosen = _search(pool, [0.5, 1, 2])
    assert [p.phase for p in probes] == ["ladder"] * 3 and chosen.rate == 2
    assert calibrate.report(probes, chosen, 1, TARGET)["may_be_higher"] is True


def test_serving_capacity_writes_the_report(tmp_path):
    pool = FakePool(tmp_path, knee=1.4)
    lines = []
    rc = calibrate.serving_capacity(
        pool,
        [0.5, 1, 2],
        1,
        TARGET,
        120,
        hold_seconds=600,
        sleep=lambda s: None,
        out=lines.append,
    )
    assert rc == 0
    doc = yaml.safe_load((tmp_path / calibrate.REPORT_FILE).read_text())
    assert (doc["kind"], doc["version"]) == ("calibration-report", "0.1")
    assert doc["run"]["uid"] and doc["producer"]["name"] == "llm-d-benchmark"
    assert doc["calibration"] == "serving-capacity"
    assert doc["serving_capacity"] == 1.375 and doc["confirmed"] is True
    assert [p["phase"] for p in doc["probes"]] == ["ladder"] * 3 + ["bisect"] * 3 + [
        "hold"
    ]
    assert doc["probes"][2] == {
        "phase": "ladder",
        "offered_rate": 2,
        "seconds": 120,
        "ttft_p90": 5.0,
        "failures": 0,
        "mean_latency": 3.0,
        "meets_slo": False,
    }
    assert pool.runs[0] == ([0.1], 30)  # the idle-TTFT probe runs first
    assert any(line.startswith("SERVING_CAPACITY=1.375 ") for line in lines)
    assert pool.resumed == ["scaledobject.keda.sh/decode"]


def test_a_replica_change_stops_the_run(tmp_path):
    pool = FakePool(tmp_path, knee=1.4, ready=(1, 1, 1, 1, 2))
    lines = []
    rc = calibrate.serving_capacity(
        pool, [0.5, 1, 2], 1, TARGET, 120, sleep=lambda s: None, out=lines.append
    )
    assert rc == 3
    assert not (tmp_path / calibrate.REPORT_FILE).exists()
    assert pool.resumed == ["scaledobject.keda.sh/decode"]


def test_idle_floor_above_the_target_stops_before_the_ladder(tmp_path):
    pool = FakePool(tmp_path, knee=1.4)
    pool.measure = lambda rates, s: [
        Stage(name="stage_0", start=0, end=1, offered_rate=rates[0], ttft_min=3.0)
    ]
    rc = calibrate.serving_capacity(
        pool, [0.5, 1, 2], 1, TARGET, 120, sleep=lambda s: None, out=lambda s: None
    )
    assert rc == 5


def test_the_cli_registers_calibrate_serving_capacity():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    calibrate_interface.add_subcommands(sub)
    args = parser.parse_args(
        [
            "calibrate",
            "serving-capacity",
            "-p",
            "ns",
            "--rates",
            "1,2",
            "--hold-seconds",
            "600",
        ]
    )
    assert (args.command, args.calibration, args.namespace) == (
        "calibrate",
        "serving-capacity",
        "ns",
    )
    assert (args.rates, args.bisect_steps, args.hold_seconds) == ([1.0, 2.0], 3, 600)
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["calibrate", "serving-capacity", "-p", "ns", "--rates", "0,1"]
        )


def test_pool_measure_offers_the_rates_as_poisson_stages(tmp_path):
    calls = []
    (tmp_path / "run1" / "results").mkdir(parents=True)
    (tmp_path / "latest").symlink_to(tmp_path / "run1")
    pool = calibrate.Pool(
        "llmdbenchmark",
        "spec",
        "ns",
        tmp_path,
        workload="chat",
        overrides="api.streaming=true",
        run=lambda cmd, **kw: calls.append(cmd),
    )
    assert pool.measure([1.25, 2], 60) == []
    assert calls == [
        [
            "llmdbenchmark",
            "--spec",
            "spec",
            "--ws",
            str(tmp_path),
            "run",
            "-p",
            "ns",
            "-l",
            "inference-perf",
            "-w",
            "chat",
            "-o",
            "load.type=poisson,load.stages=[{rate: 1.25, duration: 60}, {rate: 2, duration: 60}],api.streaming=true",
        ]
    ]


def test_llmdbenchmark_parses_calibrate_serving_capacity():
    from llmdbenchmark.cli import build_parser

    args = build_parser().parse_args(
        ["--spec", "s", "--ws", "/w", "calibrate", "serving-capacity", "-p", "ns"]
    )
    assert (args.command, args.calibration, args.workspace) == (
        "calibrate",
        "serving-capacity",
        "/w",
    )
    assert (args.rates, args.stage_seconds, args.ttft_target) == (
        [0.25, 0.5, 1, 1.5, 2, 3],
        120,
        2.0,
    )

"""Idle accelerator-minutes and overshoot (llmdbenchmark/run/autoscaling_efficiency.py).

Behavior under test:
- demand is ceil(arrivals / R), from the scheduled rate of a poisson/constant
  stage and from the measured sends of any other load, never clamped;
- idle counts Ready replicas above demand, but not while they serve a backlog;
- overshoot is peak desired over peak demand, and a pool that started oversized
  is called out;
- each role of a prefill/decode stack is measured on its own, with its own
  accelerator count;
- a stage whose requests went out well behind schedule is called out, because the
  pool did not get the load its demand is computed from;
- the harness pods of one treatment add their load up, never mix with another
  treatment's, and the two reports of a session-replay stage count once;
- a run that cannot be measured says why instead of reporting zeros;
- step 09a writes the report when R is set, without Prometheus, with the
  accelerators the cluster's Deployments request, and only for its own stack.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

from llmdbenchmark.run import autoscaling_efficiency as eff

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _iso(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def _series(points):
    return {
        "units": "count",
        "series": [{"ts": _iso(t), "value": v} for t, v in points],
    }


def _pool(ready, desired=None, label="decode-engine", name="m-decode"):
    return {
        "component_label": label,
        "replica_id": name,
        "time_series": {
            "ready_replicas": _series(ready),
            "desired_replicas": _series(desired or ready),
        },
    }


def _sends(points):
    return {
        "component_label": "Load generator (inference-perf)",
        "replica_id": "inference-perf",
        "time_series": {"requests_sent": _series(points)},
    }


def _write(results, stages, components, load=None, exp="run-1", pod=1, **obs):
    """One harness pod's reports: *stages* is [(start, end, rate, duration)]."""
    out = results / f"{exp}_{pod}"
    out.mkdir(parents=True, exist_ok=True)
    config = {
        "type": "poisson",
        "stages": [{"rate": r, "duration": d} for _, _, r, d in stages],
        **(load or {}),
    }
    for i, (start, end, _, _) in enumerate(stages):
        report = {
            "scenario": {"load": {"native": {"config": {"load": config}}}},
            "results": {
                "observability": {
                    "time_series_interval": {"start": _iso(start), "end": _iso(end)},
                    "components": components,
                    **obs,
                }
            },
        }
        path = out / f"benchmark_report_v0.2,_stage_{i}_lifecycle_metrics.json.yaml"
        path.write_text(yaml.safe_dump(report), encoding="utf-8")
    return out


def _measure(results, capacity=1.0, accelerators=1, exp="run-1"):
    """The only pool of a run."""
    run = eff.read_run(eff._result_dirs(results, exp))
    (pool,) = eff.measure(run, capacity, lambda *_: accelerators)
    return pool


def _explained(results, accelerators=1):
    eff.write_efficiency(results, ["run-1"], results, 1.0, lambda *_: accelerators)
    return (results / "autoscaling-efficiency.txt").read_text()


# ---------------------------------------------------------------------------
# The KPIs
# ---------------------------------------------------------------------------


def test_idle_is_ready_replicas_above_demand_times_accelerators(tmp_path):
    # 3 req/s then 1 req/s at R=1; the pool of 3 shrinks to 1 only 60 s late.
    _write(
        tmp_path,
        [(0, 100, 3, 100), (100, 200, 1, 100)],
        [_pool([(0, 3), (160, 1)])],
    )
    result = _measure(tmp_path, accelerators=2)
    assert [s["idleReplicaSeconds"] for s in result["stages"]] == [0, 120]
    whole = result["wholeRun"]
    assert whole["idleReplicaSeconds"] == 120
    assert whole["idleAcceleratorMinutes"] == 4.0  # 120 replica-s x 2 / 60
    assert whole["readyAcceleratorMinutes"] == round((3 * 160 + 40) * 2 / 60, 2)
    assert whole["shortReplicaSeconds"] == 0
    assert result["overshootRatio"] == 1.0


def test_a_partly_used_replica_is_not_idle(tmp_path):
    _write(tmp_path, [(0, 60, 1.2, 60)], [_pool([(0, 2)])])
    assert _measure(tmp_path)["wholeRun"]["idleReplicaSeconds"] == 0


def test_exact_multiples_of_r_do_not_round_up(tmp_path):
    # 2.1 / 0.3 is 7.000000000000001 in floating point.
    _write(tmp_path, [(0, 60, 2.1, 60)], [_pool([(0, 7)])])
    assert _measure(tmp_path, capacity=0.3)["peakDemand"] == 7


def test_replicas_serving_a_backlog_are_not_idle(tmp_path):
    # 4 req/s for 100 s on 2 replicas (R=1) leaves 200 requests. 4 replicas from
    # t=100, when arrivals stop, need 50 s to serve them; only then are they idle.
    _write(tmp_path, [(0, 200, 4, 100)], [_pool([(0, 2), (100, 4)])])
    whole = _measure(tmp_path)["wholeRun"]
    assert whole["shortReplicaSeconds"] == 200
    assert whole["idleReplicaSeconds"] == 4 * 50


def test_the_backlog_ends_with_its_stage(tmp_path):
    # The stage ended, so its requests are done whatever R says is left.
    _write(tmp_path, [(0, 100, 4, 100), (100, 200, 1, 100)], [_pool([(0, 2)])])
    assert _measure(tmp_path)["stages"][1]["idleReplicaSeconds"] == 100


def test_scale_to_zero_saves_what_a_floor_of_one_wastes(tmp_path):
    stages = [(0, 60, 1, 60), (60, 160, 0, 100)]
    _write(tmp_path, stages, [_pool([(0, 1)])], exp="floor")
    _write(tmp_path, stages, [_pool([(0, 1), (60, 0)])], exp="zero")
    assert _measure(tmp_path, exp="floor")["wholeRun"]["idleReplicaSeconds"] == 100
    assert _measure(tmp_path, exp="zero")["wholeRun"]["idleReplicaSeconds"] == 0


def test_overshoot_is_peak_desired_over_peak_demand(tmp_path):
    # Desired reaches 6 for a demand of 2, although only 3 ever became Ready.
    _write(
        tmp_path,
        [(0, 200, 2, 200)],
        [_pool([(0, 1), (150, 3)], desired=[(0, 1), (30, 6), (90, 3)])],
    )
    result = _measure(tmp_path)
    assert (result["peakDesired"], result["peakReady"]) == (6, 3)
    assert result["overshootRatio"] == 3.0
    assert "!" not in _explained(tmp_path)


def test_a_pool_that_started_oversized_is_called_out(tmp_path):
    # It also grew to 6, so only part of the overshoot was there before.
    _write(tmp_path, [(0, 60, 2, 60)], [_pool([(0, 5), (30, 6)])])
    assert _measure(tmp_path)["overshootRatio"] == 3.0
    assert "started with 5 replicas" in _explained(tmp_path)


def test_no_load_has_no_overshoot_ratio(tmp_path):
    _write(tmp_path, [(0, 60, 0, 60)], [_pool([(0, 1)])])
    result = _measure(tmp_path)
    assert result["overshootRatio"] is None
    assert result["wholeRun"]["idleReplicaSeconds"] == 60


# ---------------------------------------------------------------------------
# Reading the reports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("load", "arrivals", "peak"),
    [
        ({}, "scheduled", 2),
        # inference-perf's default type is constant.
        ({"type": None}, "scheduled", 2),
        ({"type": "trace_replay"}, "measured", 4),
        # Its stages are generated at run time.
        ({"sweep": {"type": "linear"}}, "measured", 4),
    ],
)
def test_a_scheduled_rate_wins_over_measured_sends(tmp_path, load, arrivals, peak):
    sends = _sends([(0, 60), (30, 96)])  # 2 and 3.2 req/s around a rate of 2
    _write(tmp_path, [(0, 60, 2, 60)], [_pool([(0, 2)]), sends], load)
    assert _measure(tmp_path)["peakDemand"] == peak
    _explained(tmp_path)
    report = json.loads((tmp_path / "autoscaling-efficiency.json").read_text())
    assert report["runs"][0]["arrivals"] == arrivals


def test_a_short_last_bin_is_not_a_burst(tmp_path):
    # 5 requests in the last second join the 30 s before them: 35 / 31 s.
    sends = _sends([(0, 30), (30, 30), (60, 5)])
    load = {"type": "trace_replay"}
    _write(tmp_path, [(0, 61, None, None)], [_pool([(0, 2)]), sends], load)
    result = _measure(tmp_path)
    assert result["peakDemand"] == 2
    assert result["wholeRun"]["offeredRate"] == round(65 / 61, 3)


def test_parallel_harness_pods_add_up_and_treatments_do_not_mix(tmp_path):
    pool = [_pool([(0, 4)])]
    _write(tmp_path, [(0, 60, 2, 60)], pool, pod=1)
    _write(tmp_path, [(0, 60, 2, 60)], pool, pod=2)
    _write(tmp_path, [(0, 60, 9, 60)], pool, exp="run-10")
    result = _measure(tmp_path)
    assert result["peakDemand"] == 4
    assert result["wholeRun"]["readyAcceleratorMinutes"] == 4.0  # one pool, not two


def test_a_session_stage_with_two_reports_counts_its_load_once(tmp_path):
    out = _write(
        tmp_path,
        [(0, 60, None, None)],
        [_pool([(0, 2)]), _sends([(0, 60), (30, 60)])],
        {"type": "trace_session_replay"},
    )
    by_request = next(out.iterdir())
    by_session = by_request.name.replace("_lifecycle", "_session_lifecycle")
    (out / by_session).write_text(by_request.read_text())
    assert _measure(tmp_path)["peakDemand"] == 2


def test_closed_loop_load_is_flagged(tmp_path):
    _write(
        tmp_path,
        [(0, 60, None, 60)],
        [_pool([(0, 1)]), _sends([(0, 30), (30, 30)])],
        {"type": "concurrent"},
        load_generator={"loop": "closed"},
    )
    assert "Closed-loop" in _explained(tmp_path)


def _delays(**p99):
    """Stage summaries as load_series writes them; every report has all stages."""
    delays = {k.removeprefix("s"): {"max": v, "p99": v} for k, v in p99.items()}
    return {"loop": "open", "schedule_delay_seconds": delays}


def test_a_stage_sent_late_is_called_out(tmp_path):
    # Stage 0 is 5 s behind over 100 s, stage 1 is 86 s behind over 90 s.
    stages = [(0, 100, 2, 100), (100, 300, 8, 90)]
    pool = [_pool([(0, 2)])]
    _write(tmp_path, stages, pool, load_generator=_delays(s0=5.0, s1=85.73), pod=1)
    _write(tmp_path, stages, pool, load_generator=_delays(s0=5.0, s1=60.0), pod=2)
    text = _explained(tmp_path)
    assert "fell behind its schedule (stage 1 by 85.7s, p99)" in text
    report = json.loads((tmp_path / "autoscaling-efficiency.json").read_text())
    assert report["runs"][0]["lateSendSeconds"] == {"stage 1": 85.7}
    # Demand stays what was scheduled, the same for every strategy.
    assert report["runs"][0]["pools"][0]["peakDemand"] == 16


@pytest.mark.parametrize(
    ("load", "load_generator"),
    [
        ({}, _delays(s0=10.0)),  # at the limit
        ({}, {"loop": "open", "schedule_delay_seconds": None}),
        ({}, _delays(s0=None)),
        # Demand is what was really sent, so late sends do not distort it.
        ({"type": "trace_replay"}, _delays(s0=80.0)),
    ],
)
def test_sends_on_schedule_or_measured_are_not_called_out(
    tmp_path, load, load_generator
):
    components = [_pool([(0, 2)]), _sends([(0, 60), (30, 60), (60, 60), (90, 20)])]
    stages = [(0, 100, 2, 100)]
    _write(tmp_path, stages, components, load, load_generator=load_generator)
    assert "!" not in _explained(tmp_path)


def test_the_dry_run_shadow_is_not_part_of_the_pool(tmp_path):
    shadow = _pool([(0, 9)], label="decode-engine (autoscaling dry-run)", name="shadow")
    _write(tmp_path, [(0, 60, 1, 60)], [_pool([(0, 1)]), shadow])
    result = _measure(tmp_path)
    assert result["controllers"] == ["m-decode"]
    assert result["peakDesired"] == 1


def test_prefill_and_decode_are_measured_apart(tmp_path):
    pools = [
        _pool([(0, 2)], name="m-decode"),
        _pool([(0, 4)], label="prefill-engine", name="m-prefill"),
    ]
    _write(tmp_path, [(0, 60, 2, 60)], pools)
    held = {"decode-engine": 8, "prefill-engine": 1}
    run = eff.read_run(eff._result_dirs(tmp_path, "run-1"))
    decode, prefill = eff.measure(run, 1.0, lambda pool, _: held[pool])
    assert (decode["overshootRatio"], prefill["overshootRatio"]) == (1.0, 2.0)
    assert decode["wholeRun"]["readyAcceleratorMinutes"] == 16.0
    assert prefill["wholeRun"]["idleAcceleratorMinutes"] == 2.0


@pytest.mark.parametrize(
    ("components", "load", "obs", "reason"),
    [
        ([], {}, {}, "no replica counts"),
        ([_pool([(0, 1)])], {"type": "trace_replay"}, {}, "no scheduled rate"),
        (
            [_pool([(0, 1)])],
            {},
            {"time_series_interval": {"scope": "run", "start": None, "end": None}},
            "no time series clipped to it",
        ),
    ],
)
def test_an_unmeasurable_run_says_why(tmp_path, components, load, obs, reason):
    _write(tmp_path, [(0, 60, 1, 60)], components, load, **obs)
    _write(tmp_path, [(0, 60, 1, 60)], [_pool([(0, 1)])], exp="good")
    eff.write_efficiency(tmp_path, ["run-1", "good"], tmp_path, 1.0, lambda *_: 1)
    report = json.loads((tmp_path / "autoscaling-efficiency.json").read_text())
    bad, good = report["runs"]
    assert reason in bad["unavailable"]
    assert good["pools"][0]["overshootRatio"] == 1.0
    text = (tmp_path / "autoscaling-efficiency.txt").read_text()
    assert f"not measured: {bad['unavailable']}" in text


def test_reports_built_by_the_real_embedding_are_read(tmp_path):
    """The inputs are what metrics_processor writes, not only what this test does."""
    from llmdbenchmark.analysis.benchmark_report.metrics_processor import (
        add_metrics_to_benchmark_report,
    )

    def controller(name, role, desired, ready):
        return {
            "name": name,
            "kind": "Deployment",
            "role": role,
            "desired_replicas": desired,
            "ready_replicas": ready,
        }

    snapshots = [
        {
            "timestamp": _iso(t),
            "controllers": [
                controller("m-decode", "decode", 4 if t >= 60 else 1, 1 + (t >= 120)),
                controller("m-decode-dryrun", "decode-dryrun", 9, 0),
            ],
        }
        for t in range(0, 181, 15)
    ]
    processed = tmp_path / "metrics" / "processed"
    processed.mkdir(parents=True)
    (processed / "replica_status_timeseries.json").write_text(
        json.dumps({"snapshots": snapshots})
    )
    path = next(_write(tmp_path, [(0, 180, 1, 180)], []).iterdir())
    report = add_metrics_to_benchmark_report(
        yaml.safe_load(path.read_text()),
        str(tmp_path / "metrics"),
        time_series_window=(T0, T0 + timedelta(seconds=180)),
    )
    path.write_text(yaml.safe_dump(report))

    result = _measure(tmp_path)
    assert result["controllers"] == ["m-decode"]
    assert result["overshootRatio"] == 4.0
    assert result["wholeRun"]["idleReplicaSeconds"] == 60


# ---------------------------------------------------------------------------
# Accelerators per replica
# ---------------------------------------------------------------------------


def _deployment(name, *limits, **pod):
    containers = [{"resources": {"limits": limit}} for limit in limits]
    spec = {"template": {"spec": {"containers": containers, **pod}}}
    return {"metadata": {"name": name}, "spec": spec}


def test_accelerators_are_what_the_pods_request():
    items = [
        _deployment("decode", {"nvidia.com/gpu": "2", "cpu": "8"}, {"cpu": "1"}),
        _deployment("two-engines", {"amd.com/gpu": "1"}, {"amd.com/gpu": "1"}),
        _deployment("cpu", {"cpu": "8"}),
        _deployment("dra", {"nvidia.com/gpu": "1"}, resourceClaims=[{"name": "gpu"}]),
    ]
    assert eff.deployment_accelerators(items) == {"decode": 2, "two-engines": 2}


def test_without_an_accelerator_count_idle_stays_in_replica_seconds(tmp_path):
    _write(tmp_path, [(0, 60, 1, 60)], [_pool([(0, 2)])])
    whole = _measure(tmp_path, accelerators=None)["wholeRun"]
    assert whole["idleReplicaSeconds"] == 60
    assert whole["idleAcceleratorMinutes"] is None
    assert "accelerator-min" not in _explained(tmp_path, accelerators=None)


# ---------------------------------------------------------------------------
# The command and step 09a
# ---------------------------------------------------------------------------


def test_cli_measures_every_treatment(tmp_path, capsys):
    decode = _pool([(0, 2)])
    prefill = _pool([(0, 2)], label="prefill-engine", name="m-prefill")
    _write(tmp_path, [(0, 60, 1, 60)], [decode, prefill], exp="fixed")
    _write(tmp_path, [(0, 60, 2, 60)], [decode], exp="keda")
    eff.main(
        [
            str(tmp_path),
            "--serving-capacity=1",
            "--accelerators-per-replica=8",
            "--prefill-accelerators-per-replica=4",
        ]
    )
    fixed, keda = capsys.readouterr().out.split("\nkeda\n")
    assert "Overshoot: 2x (peak desired 2, peak demand 1)" in fixed
    assert "Idle: 60 replica-s (50% of Ready time), 8 accelerator-min at 8" in fixed
    assert "Idle: 60 replica-s (50% of Ready time), 4 accelerator-min at 4" in fixed
    assert "Overshoot: 1x" in keda


@pytest.mark.parametrize("capacity", ["0", "1"])
def test_cli_rejects_a_zero_capacity_and_an_empty_directory(tmp_path, capacity):
    with pytest.raises(SystemExit):
        eff.main(
            [
                str(tmp_path),
                f"--serving-capacity={capacity}",
                "--accelerators-per-replica=1",
            ]
        )


def _run_step_09a(tmp_path, capacity, items=()):
    """Run the step for stack "m"; return its report (or None), infos and warnings."""
    from llmdbenchmark.run.steps.step_09a_capture_cluster_state import (
        CaptureClusterStateStep,
    )

    results = tmp_path / "results"
    for exp, model in (("mine", "m"), ("other", "n")):
        status = {"controllers": [{"model": model}]}
        _write(
            results,
            [(0, 60, 1, 60)],
            [_pool([(0, 2)])],
            exp=exp,
            replica_status=status,
        )
    stack = tmp_path / "stack"
    stack.mkdir()
    config = {
        "wva": {"enabled": True},
        "model_id_label": "m",
        "eppKedaSaturation": {"scaledObject": {"servingCapacity": capacity}},
    }
    (stack / "config.yaml").write_text(yaml.safe_dump(config))
    failed = SimpleNamespace(success=False, stdout="", stderr="")

    def kube(*args, **_):
        if items and args[:2] == ("get", "deployments,statefulsets"):
            return SimpleNamespace(success=True, stdout=json.dumps({"items": items}))
        return failed

    infos, warnings = [], []
    context = SimpleNamespace(
        namespace="bench",
        experiment_ids=["mine", "other"],
        run_results_dir=lambda: results,
        require_cmd=lambda: SimpleNamespace(kube=kube, execute=lambda *a, **k: failed),
        logger=SimpleNamespace(log_info=infos.append, log_warning=warnings.append),
    )
    CaptureClusterStateStep().execute(context, stack)
    path = results / "mine" / "autoscaling-efficiency.json"
    report = json.loads(path.read_text()) if path.exists() else None
    return report, infos, warnings


def test_step_09a_measures_its_own_stack_with_the_clusters_counts(tmp_path):
    items = [_deployment("m-decode", {"nvidia.com/gpu": "2"})]
    report, infos, _ = _run_step_09a(tmp_path, 1.0, items)
    assert [run["experiment"] for run in report["runs"]] == ["mine"]
    assert report["runs"][0]["pools"][0]["wholeRun"]["idleAcceleratorMinutes"] == 2.0
    assert any("Overshoot: 2x" in line for line in infos)


def test_step_09a_measures_replicas_when_deployments_cannot_be_read(tmp_path):
    report, _, _ = _run_step_09a(tmp_path, 1.0)
    pool = report["runs"][0]["pools"][0]
    assert pool["acceleratorsPerReplica"] is None
    assert pool["wholeRun"]["idleReplicaSeconds"] == 60


def test_step_09a_says_when_r_is_not_set(tmp_path):
    report, infos, _ = _run_step_09a(tmp_path, None)
    assert report is None
    assert any("servingCapacity is not set for this run" in line for line in infos)


def test_step_09a_goes_on_when_r_is_not_a_number(tmp_path):
    report, _, warnings = _run_step_09a(tmp_path, "high")
    assert report is None
    assert any("efficiency not measured" in line for line in warnings)

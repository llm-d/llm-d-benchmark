"""Idle accelerator-minutes and pod overshoot of a run, for any scaling strategy.

``autoscaling_sizing`` measures a KEDA ScaledObject against its own triggers, so
two strategies are each compared with a different demand, and a WVA or a
fixed-size pool with none. This module uses one demand for all of them, from the
load the run offered and R, the requests/s one replica serves within its SLO
(docs/serving-capacity.md):

  demand(t) = ceil(arrivals(t) / R)

It is not clamped to minReplicas or maxReplicas. Those are part of the strategy:
a floor would hide what scaling to zero saves.

  idle accelerator-minutes  accelerators on Ready replicas the load did not need,
                            integrated over time
  overshoot ratio           peak desired replicas / peak demand
  short replica-seconds     Ready replicas missing below demand. A pool that never
                            scales up has nothing idle, so read idle next to it.

Each role is a pool of its own. R of a prefill/decode stack is measured with one
replica of each, so either pool needs arrivals / R. The role that is not the
bottleneck needs less than that, and its idle time is a lower bound.

Arrivals are the scheduled rate of a ``poisson`` or ``constant`` stage. The sends
measured in 30 s bins would add noise to it, and the noisiest bin would set the
peak. Other load types have no scheduled rate and use the measured sends. A load
generator that reaches its concurrency limit sends later than scheduled, so the
pool gets less than this demand. Such stages are named in the output.

Replicas catching up are not idle. Arrivals above capacity (ready x R) queue, and
until that backlog is served every Ready replica counts as busy, also after the
arrivals stop. inference-perf ends a stage once its requests are done, so the
backlog is cleared at each stage end. R is below the saturation rate, so the
modelled backlog drains slower than the real one: idle time is a lower bound.

Everything is read from the run's v0.2 stage reports, so this needs no
Prometheus and works on a finished run:

  python -m llmdbenchmark.run.autoscaling_efficiency <results_dir> \\
      --serving-capacity <R> --accelerators-per-replica <n>
"""

from __future__ import annotations

import argparse
import json
import math
import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path

import yaml

from llmdbenchmark.parser.cluster_resource_resolver import ClusterResourceResolver

SCHEDULED_LOAD_TYPES = ("poisson", "constant")
# Component names written by llmd_benchmark_report (load_series, metrics_processor).
LOAD_COMPONENT_ID = "inference-perf"
DRY_RUN_SUFFIX = "(autoscaling dry-run)"
PREFILL_POOL = "prefill-engine"
OUTPUT_STEM = "autoscaling-efficiency"
# A stage is late once its p99 send delay passes this fraction of its duration.
LATE_FRACTION = 0.1


class NotMeasurable(ValueError):
    """The run's reports do not hold what the KPIs need."""


class Steps:
    """A step function: each sample holds until the next, the first also before it."""

    def __init__(self, samples: dict[float, float]):
        self.times = sorted(samples)
        self.values = [samples[t] for t in self.times]

    def at(self, t: float) -> float:
        if not self.times:
            return 0.0
        return self.values[max(0, bisect_right(self.times, t) - 1)]


@dataclass
class Controller:
    """Replicas of one Deployment or StatefulSet, as {epoch seconds: count}."""

    desired: dict[float, float] = field(default_factory=dict)
    ready: dict[float, float] = field(default_factory=dict)


@dataclass
class Run:
    """One treatment: its stages, arrivals and replicas, in epoch seconds."""

    stages: dict[int, tuple[float, float]] = field(default_factory=dict)
    # (start, end, requests/s). Segments of parallel harness pods overlap and add up.
    arrivals: list[tuple[float, float, float]] = field(default_factory=list)
    # pool (the component label of a role) -> controller name -> replicas
    pools: dict[str, dict[str, Controller]] = field(default_factory=dict)
    models: set[str] = field(default_factory=set)
    measured_arrivals: bool = False  # some stage had no scheduled rate
    closed_loop: bool = False
    # stage -> p99 seconds its sends were behind schedule, late stages only
    late: dict[int, float] = field(default_factory=dict)


@dataclass
class Interval:
    """A stretch of a run in which arrivals and replicas do not change."""

    start: float
    seconds: float
    rate: float
    demand: int
    desired: int
    ready: int
    idle_seconds: float  # the part in which replicas above demand had no backlog


# accelerators(pool, controllers) -> accelerators one replica holds, None if unknown.
Accelerators = Callable[[str, list[str]], int | None]


def _ts(value: str) -> float:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def _points(series: dict | None) -> list[tuple[float, float]]:
    return [(_ts(p["ts"]), float(p["value"])) for p in (series or {}).get("series", [])]


def _scheduled_rate(report: dict, stage: int) -> tuple[float, float] | None:
    """(requests/s, seconds) the load generator was told to send in *stage*."""
    native = ((report.get("scenario") or {}).get("load") or {}).get("native") or {}
    load = (native.get("config") or {}).get("load") or {}
    stages = load.get("stages") or []
    # A sweep generates its own stages at run time.
    load_type = load.get("type") or "constant"  # inference-perf's default
    if load_type not in SCHEDULED_LOAD_TYPES or load.get("sweep"):
        return None
    if stage >= len(stages):
        return None
    rate, duration = stages[stage].get("rate"), stages[stage].get("duration")
    if rate is None or duration is None:
        return None
    return float(rate), float(duration)


def _send_delay(load_generator: dict, stage: int) -> float:
    """p99 seconds between a request's scheduled and actual send, 0 if unknown."""
    delays = load_generator.get("schedule_delay_seconds") or {}
    return float((delays.get(str(stage)) or {}).get("p99") or 0)


def _measured_rates(
    components: list[dict], stage: int, end: float
) -> list[tuple[float, float, float]]:
    """(start, end, requests/s) for each bin of the load generator's sends."""
    sent: list[tuple[float, float]] = []
    for component in components:
        if component.get("replica_id") == LOAD_COMPONENT_ID:
            sent = _points(component["time_series"].get("requests_sent"))
    if not sent:
        raise NotMeasurable(f"stage {stage} has no scheduled rate and no offered load")
    edges = [ts for ts, _ in sent] + [end]
    counts = [count for _, count in sent]
    # The last bin is cut off by the stage end. A few requests in a second or two
    # would read as a burst, so it joins the bin before it.
    if len(counts) > 1 and edges[-1] - edges[-2] < edges[1] - edges[0]:
        counts[-2:] = [counts[-2] + counts[-1]]
        del edges[-2]
    return [
        (a, b, count / (b - a))
        for (a, b), count in zip(pairwise(edges), counts)
        if b > a
    ]


def _add_replicas(run: Run, components: list[dict]) -> None:
    for component in components:
        series = component.get("time_series") or {}
        pool = component.get("component_label") or ""
        # The dry-run shadow holds no accelerators.
        if "ready_replicas" not in series or pool.endswith(DRY_RUN_SUFFIX):
            continue
        controllers = run.pools.setdefault(pool, {})
        controller = controllers.setdefault(component["replica_id"], Controller())
        controller.desired.update(_points(series.get("desired_replicas")))
        controller.ready.update(_points(series["ready_replicas"]))


def _add_stage(run: Run, stage: int, report: dict) -> None:
    obs = (report.get("results") or {}).get("observability") or {}
    interval = obs.get("time_series_interval") or {}
    if not (interval.get("start") and interval.get("end")):
        # Unclipped, every stage report repeats the whole run's series.
        raise NotMeasurable(
            f"stage {stage} has no time series clipped to it (run with --monitoring)"
        )
    start, end = _ts(interval["start"]), _ts(interval["end"])
    known = run.stages.get(stage, (start, end))
    run.stages[stage] = (min(known[0], start), max(known[1], end))

    components = obs.get("components") or []
    load_generator = obs.get("load_generator") or {}
    if scheduled := _scheduled_rate(report, stage):
        rate, duration = scheduled
        run.arrivals.append((start, min(end, start + duration), rate))
        delay = _send_delay(load_generator, stage)
        if delay > LATE_FRACTION * duration:
            run.late[stage] = max(delay, run.late.get(stage, 0.0))
    else:
        run.arrivals += _measured_rates(components, stage, end)
        run.measured_arrivals = True
    _add_replicas(run, components)
    if load_generator.get("loop") == "closed":
        run.closed_loop = True
    for status in (obs.get("replica_status") or {}).get("controllers") or []:
        run.models.add(status.get("model") or "")


def read_run(result_dirs: list[Path]) -> Run:
    """Merge the stage reports of one treatment (one result dir per harness pod)."""
    run = Run()
    for result_dir in result_dirs:
        # A session-replay stage has two reports, by request and by session, with
        # the same series. Reading both would double its load.
        reports: dict[int, Path] = {}
        for path in sorted(result_dir.glob("benchmark_report_v0.2*stage_*.yaml")):
            if match := re.search(r"stage_(\d+)", path.name):
                reports.setdefault(int(match.group(1)), path)
        for stage, path in reports.items():
            report = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            _add_stage(run, stage, report)
    if not run.stages:
        raise NotMeasurable("no v0.2 stage reports")
    if not run.pools:
        raise NotMeasurable("no replica counts in the reports (run with --monitoring)")
    return run


def _intervals(
    run: Run, controllers: list[Controller], capacity: float
) -> Iterator[Interval]:
    """Walk one pool through the run, from one change to the next."""
    desired = [Steps(c.desired) for c in controllers]
    ready = [Steps(c.ready) for c in controllers]
    stage_ends = {end for _, end in run.stages.values()}
    changes = {t for window in run.stages.values() for t in window}
    changes |= {t for start, end, _ in run.arrivals for t in (start, end)}
    changes |= {t for steps in desired + ready for t in steps.times}
    begin = min(start for start, _ in run.stages.values())
    times = sorted(t for t in changes if begin <= t <= max(stage_ends))

    backlog = 0.0  # requests
    for start, end in pairwise(times):
        if start in stage_ends:
            backlog = 0.0
        seconds = end - start
        rate = sum(r for a, b, r in run.arrivals if a <= start < b)
        replicas = sum(steps.at(start) for steps in ready)
        spare = replicas * capacity - rate  # requests/s left for the backlog
        catching_up = min(seconds, backlog / spare) if spare > 0 else seconds
        backlog = max(0.0, backlog - spare * seconds)
        yield Interval(
            start=start,
            seconds=seconds,
            rate=rate,
            # Not 8 replicas for 2.1 / 0.3 = 7.000000000000001.
            demand=math.ceil(rate / capacity - 1e-9),
            desired=int(sum(steps.at(start) for steps in desired)),
            ready=int(replicas),
            idle_seconds=seconds - catching_up,
        )


def _row(name: str, intervals: list[Interval], accelerators: int | None) -> dict:
    """The time-weighted figures of a stage, or of the whole run."""
    seconds = sum(i.seconds for i in intervals)
    ready = sum(i.ready * i.seconds for i in intervals)
    idle = sum(max(0, i.ready - i.demand) * i.idle_seconds for i in intervals)
    short = sum(max(0, i.demand - i.ready) * i.seconds for i in intervals)

    def minutes(replica_seconds: float) -> float | None:
        if accelerators is None:
            return None
        return round(replica_seconds * accelerators / 60, 2)

    return {
        "stage": name,
        "durationSeconds": round(seconds),
        "offeredRate": round(sum(i.rate * i.seconds for i in intervals) / seconds, 3),
        "meanDemand": round(sum(i.demand * i.seconds for i in intervals) / seconds, 2),
        "meanReady": round(ready / seconds, 2),
        "idleReplicaSeconds": round(idle),
        "idleAcceleratorMinutes": minutes(idle),
        "readyAcceleratorMinutes": minutes(ready),
        "idleFraction": round(idle / ready, 3) if ready else None,
        "shortReplicaSeconds": round(short),
    }


def measure_pool(
    run: Run, controllers: list[Controller], capacity: float, accelerators: int | None
) -> dict:
    """The KPIs of one pool: overshoot, the whole run, and one row per stage."""
    intervals = list(_intervals(run, controllers, capacity))
    peak_demand = max(i.demand for i in intervals)
    peak_desired = max(i.desired for i in intervals)
    stages = []
    for stage, (start, end) in sorted(run.stages.items()):
        if inside := [i for i in intervals if start <= i.start < end]:
            stages.append(_row(f"stage {stage}", inside, accelerators))
    return {
        "acceleratorsPerReplica": accelerators,
        "peakDemand": peak_demand,
        "peakDesired": peak_desired,
        "peakReady": max(i.ready for i in intervals),
        "desiredAtStart": intervals[0].desired,
        "overshootRatio": (
            round(peak_desired / peak_demand, 2) if peak_demand else None
        ),
        "wholeRun": _row("whole run", intervals, accelerators),
        "stages": stages,
    }


def measure(run: Run, capacity: float, accelerators: Accelerators) -> list[dict]:
    """The KPIs of each pool of a treatment."""
    return [
        {
            "pool": pool,
            "controllers": sorted(controllers),
            **measure_pool(
                run,
                list(controllers.values()),
                capacity,
                accelerators(pool, sorted(controllers)),
            ),
        }
        for pool, controllers in sorted(run.pools.items())
    ]


def _explain_pool(pool: dict) -> list[str]:
    ratio, whole = pool["overshootRatio"], pool["wholeRun"]
    idle = f"{whole['idleReplicaSeconds']} replica-s"
    if whole["idleFraction"] is not None:
        idle += f" ({whole['idleFraction']:.0%} of Ready time)"
    if pool["acceleratorsPerReplica"]:
        idle += (
            f", {whole['idleAcceleratorMinutes']:g} accelerator-min "
            f"at {pool['acceleratorsPerReplica']} per replica"
        )
    lines = [
        f"  {pool['pool']} ({', '.join(pool['controllers'])})",
        f"    Overshoot: {'n/a' if ratio is None else f'{ratio:g}x'} "
        f"(peak desired {pool['peakDesired']}, peak demand {pool['peakDemand']})",
        f"    Idle: {idle}",
        f"    Short of demand: {whole['shortReplicaSeconds']} replica-s",
    ]
    if pool["peakDemand"] and pool["desiredAtStart"] > pool["peakDemand"]:
        lines.append(
            f"    ! The run started with {pool['desiredAtStart']} replicas, above its "
            "peak demand (a fixed pool, or replicas left from an earlier run), so the "
            "overshoot is not only from scaling up"
        )
    lines += [
        f"      {row['stage']} ({row['durationSeconds']}s, {row['offeredRate']:g} "
        f"req/s): demand {row['meanDemand']:g}, ready {row['meanReady']:g} (means) "
        f"-> idle {row['idleReplicaSeconds']}, short {row['shortReplicaSeconds']} "
        "replica-s"
        for row in pool["stages"]
    ]
    return lines


def explain(report: dict) -> str:
    """Plain-language summary of a write_efficiency() report."""
    lines = [f"R = {report['servingCapacity']:g} req/s per replica"]
    for run in report["runs"]:
        lines += ["", run["experiment"]]
        if "unavailable" in run:
            lines.append(f"  not measured: {run['unavailable']}")
            continue
        if run["closedLoop"]:
            lines.append(
                "  ! Closed-loop load slows down with the pool, so demand is what the "
                "pool let through, not what was asked for"
            )
        if run["lateSendSeconds"]:
            late = ", ".join(
                f"{k} by {v:g}s" for k, v in run["lateSendSeconds"].items()
            )
            lines.append(
                f"  ! The load generator fell behind its schedule ({late}, p99), so "
                "the pool got less load than the demand below. Do not compare this "
                "run; raise load.worker_max_concurrency"
            )
        for pool in run["pools"]:
            lines += _explain_pool(pool)
    lines += [
        "",
        "demand: ceil(offered req/s / R), the same for every scaling strategy and not",
        "  clamped to min/max replicas.",
        "idle: Ready replicas above demand. Replicas serving a backlog are not idle.",
        "short: Ready replicas missing below demand. Read idle and short together: a",
        "  pool that never scales up has nothing idle.",
        "Not included: replicas scheduled but not Ready yet, and the scale-down after",
        "  the last stage. End the load with a low-rate stage to measure that.",
    ]
    return "\n".join(lines) + "\n"


def deployment_accelerators(items: list[dict]) -> dict[str, int]:
    """Controller name -> accelerators one of its pods requests.

    *items* are Deployments and StatefulSets as the cluster returns them, so the
    count is right whichever method deployed them. Pods without a count here are
    left out: CPU pods, and pods that get devices from a ResourceClaim.
    """
    known = ClusterResourceResolver.KNOWN_ACCELERATOR_RESOURCES
    counts = {}
    for item in items:
        pod = item["spec"]["template"]["spec"]
        if pod.get("resourceClaims"):
            continue
        # Extended resources have equal requests and limits; limits are always set.
        limits = [
            (container.get("resources") or {}).get("limits") or {}
            for container in pod.get("containers") or []
        ]
        count = sum(int(limit.get(name, 0)) for limit in limits for name in known)
        if count:
            counts[item["metadata"]["name"]] = count
    return counts


def _result_dirs(results_dir: Path, exp_id: str) -> list[Path]:
    """<exp_id>_<n>, one per harness pod; not those of an id this one is a prefix of."""
    pattern = re.compile(re.escape(exp_id) + r"(_\d+)?")
    return sorted(
        d for d in results_dir.iterdir() if d.is_dir() and pattern.fullmatch(d.name)
    )


def write_efficiency(
    results_dir: Path,
    exp_ids: list[str],
    out_dir: Path,
    capacity: float,
    accelerators: Accelerators,
    model: str | None = None,
) -> list[str]:
    """Write autoscaling-efficiency.{json,txt}; return the file names written.

    With *model* (the ``llm-d.ai/model`` label), treatments of another stack are
    left out: R holds for one stack only.
    """
    if not capacity > 0:
        raise ValueError(f"serving capacity must be positive, got {capacity}")
    runs = []
    for exp_id in dict.fromkeys(exp_ids):
        try:
            run = read_run(_result_dirs(results_dir, exp_id))
        except NotMeasurable as exc:
            runs.append({"experiment": exp_id, "unavailable": str(exc)})
            continue
        if model and run.models and model not in run.models:
            continue
        runs.append(
            {
                "experiment": exp_id,
                "arrivals": "measured" if run.measured_arrivals else "scheduled",
                "closedLoop": run.closed_loop,
                "lateSendSeconds": {
                    f"stage {stage}": round(delay, 1)
                    for stage, delay in sorted(run.late.items())
                },
                "pools": measure(run, capacity, accelerators),
            }
        )
    report = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "servingCapacity": capacity,
        "runs": runs,
    }
    names = [f"{OUTPUT_STEM}.json", f"{OUTPUT_STEM}.txt"]
    (out_dir / names[0]).write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out_dir / names[1]).write_text(explain(report), encoding="utf-8")
    return names


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m llmdbenchmark.run.autoscaling_efficiency",
        description="Idle accelerator-minutes and pod overshoot of finished runs.",
    )
    parser.add_argument(
        "results_dir", type=Path, help="holds the <experiment>_<n> dirs"
    )
    parser.add_argument(
        "--serving-capacity",
        type=float,
        required=True,
        help="R, requests/s per replica (make calibrate-serving-capacity)",
    )
    parser.add_argument("--accelerators-per-replica", type=int, required=True)
    parser.add_argument(
        "--prefill-accelerators-per-replica",
        type=int,
        help="for the prefill pool of a P/D stack, when it differs",
    )
    args = parser.parse_args(argv)
    if not args.serving_capacity > 0:
        parser.error("--serving-capacity must be positive")
    exp_ids = sorted(
        {
            re.sub(r"_\d+$", "", path.parent.name)
            for path in args.results_dir.glob("*/benchmark_report_v0.2*stage_*.yaml")
        }
    )
    if not exp_ids:
        parser.error(f"no v0.2 stage reports under {args.results_dir}")

    def accelerators(pool: str, _controllers: list[str]) -> int:
        prefill = args.prefill_accelerators_per_replica
        if pool == PREFILL_POOL and prefill is not None:
            return prefill
        return args.accelerators_per_replica

    write_efficiency(
        args.results_dir,
        exp_ids,
        args.results_dir,
        args.serving_capacity,
        accelerators,
    )
    print((args.results_dir / f"{OUTPUT_STEM}.txt").read_text(encoding="utf-8"), end="")


if __name__ == "__main__":
    main()

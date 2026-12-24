"""Serving-capacity calibration: search for R and write a calibration report.

R is the SLO-bounded request rate one replica serves (docs/serving-capacity.md).
``llmdbenchmark calibrate serving-capacity`` measures it against a pool held at
a fixed replica count, in up to three phases:

  ladder  one run of fixed-rate stages (the rates of
          ``make calibrate-serving-capacity``) brackets the knee: the last rate
          that meets the TTFT target with zero failures, and the first that
          misses it. A rate that passes above a miss is noise, as in
          ``serving_capacity``.
  bisect  each step offers the midpoint of the bracket for one stage, after the
          pool drained, and keeps the half that holds the knee.
  hold    optional: the chosen rate once more, for longer. A miss falls back to
          the highest lower rate that passed (unconfirmed).

Every measured stage and the result go to calibration-report.yaml.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import yaml

from llmdbenchmark import __version__
from llmdbenchmark.run import pool_drain
from llmdbenchmark.run.autoscaling_sizing import (
    Stage,
    _meets_slo,
    idle_floor,
    stage_windows,
)

REPORT_FILE = "calibration-report.yaml"

# measure(rates, seconds) -> the run's stages in order, one per rate.
Measure = Callable[[list[float], int], list[Stage]]


@dataclass
class Probe:
    phase: str  # "ladder", "bisect" or "hold"
    rate: float  # offered req/s for the whole pool
    seconds: int
    stage: Stage | None  # None: the run reported no stage for this rate
    ok: bool


def _probes(phase, rates, seconds, stages, ttft_target) -> list[Probe]:
    out = []
    for i, rate in enumerate(rates):
        stage = stages[i] if i < len(stages) else None
        ok = stage is not None and _meets_slo(stage, ttft_target)
        out.append(Probe(phase, rate, seconds, stage, ok))
    return out


def search(
    rates: list[float],
    measure: Measure,
    ttft_target: float,
    stage_seconds: int,
    bisect_steps: int = 3,
    hold_seconds: int = 0,
    min_gap: float = 0.05,
) -> tuple[list[Probe], Probe | None]:
    """Run the ladder, bisect the bracket, hold; return every probe and the chosen one.

    Bisection stops after bisect_steps, or once the bracket is narrower than
    min_gap times its lower end. It only runs when a rate passed and a higher
    one missed.
    """
    ladder = sorted(rates)
    probes = _probes(
        "ladder", ladder, stage_seconds, measure(ladder, stage_seconds), ttft_target
    )
    passed: list[Probe] = []
    high = None
    for p in probes:
        if not p.ok:
            high = p.rate
            break
        passed.append(p)
    if not passed:
        return probes, None
    for _ in range(bisect_steps if high is not None else 0):
        low = passed[-1].rate
        if high - low <= min_gap * low:
            break
        mid = round((low + high) / 2, 3)
        (p,) = _probes(
            "bisect", [mid], stage_seconds, measure([mid], stage_seconds), ttft_target
        )
        probes.append(p)
        if p.ok:
            passed.append(p)
        else:
            high = mid
    chosen = passed[-1]
    if hold_seconds:
        (p,) = _probes(
            "hold",
            [chosen.rate],
            hold_seconds,
            measure([chosen.rate], hold_seconds),
            ttft_target,
        )
        probes.append(p)
        if not p.ok:
            chosen = passed[-2] if len(passed) > 1 else None
    return probes, chosen


def report(
    probes: list[Probe],
    chosen: Probe | None,
    replicas: int,
    ttft_target: float,
) -> dict:
    """The calibration-report 0.1 artifact: R, how it was decided, every probe."""
    hold = next((p for p in probes if p.phase == "hold"), None)
    ladder = [p for p in probes if p.phase == "ladder"]
    return {
        "kind": "calibration-report",
        "version": "0.1",
        "run": {"uid": uuid.uuid4().hex},
        "producer": {"name": "llm-d-benchmark", "version": __version__},
        "calibration": "serving-capacity",
        "slo": {"ttft_p90_seconds": ttft_target, "failures": 0},
        "replicas": replicas,
        "serving_capacity": (
            round(chosen.rate / replicas, 3) if chosen and replicas > 0 else None
        ),
        "chosen_rate": chosen.rate if chosen else None,
        # None: no hold ran; False: the hold missed and R fell back a step.
        "confirmed": None if hold is None else bool(chosen and hold.ok),
        "may_be_higher": bool(ladder) and all(p.ok for p in ladder),
        "probes": [
            {
                "phase": p.phase,
                "offered_rate": p.rate,
                "seconds": p.seconds,
                "ttft_p90": p.stage.ttft_p90 if p.stage else None,
                "failures": p.stage.failures if p.stage else None,
                "mean_latency": p.stage.latency_mean if p.stage else None,
                "meets_slo": p.ok,
            }
            for p in probes
        ],
    }


def write_report(doc: dict, workspace: Path) -> Path:
    path = Path(workspace) / REPORT_FILE
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return path


class Pool:
    """The pool and the harness through kubectl and ``llmdbenchmark run``.

    The same commands ``make calibrate-serving-capacity`` runs.
    """

    def __init__(
        self,
        llmdbench: str,
        spec: str,
        namespace: str,
        workspace: Path,
        workload: str | None = None,
        overrides: str | None = None,
        run: Callable = subprocess.run,
    ):
        self.llmdbench, self.spec, self.namespace = llmdbench, spec, namespace
        self.workspace, self.workload, self.overrides = workspace, workload, overrides
        self.run = run

    def _kubectl(self, *args: str) -> str:
        p = self.run(
            ["kubectl", "-n", self.namespace, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        return p.stdout if p.returncode == 0 else ""

    def ready(self) -> int:
        out = self._kubectl(
            "get",
            "pods",
            "-l",
            "llm-d.ai/role in (decode,prefill-decode)",
            "--field-selector=status.phase=Running",
            "-o",
            'jsonpath={range .items[*]}{range .status.conditions[?(@.type=="Ready")]}'
            '{.status}{"\\n"}{end}{end}',
        )
        return sum(line == "True" for line in out.splitlines())

    def pause(self, replicas: int) -> list[str]:
        names = self._kubectl("get", "scaledobject", "-o", "name").split()
        for so in names:
            self._kubectl(
                "annotate",
                so,
                f"autoscaling.keda.sh/paused-replicas={replicas}",
                "--overwrite",
            )
        return names

    def resume(self, names: list[str]) -> None:
        for so in names:
            self._kubectl("annotate", so, "autoscaling.keda.sh/paused-replicas-")

    def drain(self, timeout_s: int) -> bool:
        return pool_drain.check(pool_drain._run, self.namespace, timeout_s) == 0

    def measure(self, rates: list[float], seconds: int) -> list[Stage]:
        stages = ", ".join(f"{{rate: {r:g}, duration: {seconds}}}" for r in rates)
        load = f"load.type=poisson,load.stages=[{stages}]"
        if self.overrides:
            load += "," + self.overrides
        cmd = [self.llmdbench, "--spec", self.spec, "--ws", str(self.workspace)]
        cmd += ["run", "-p", self.namespace, "-l", "inference-perf"]
        cmd += ["-w", self.workload] if self.workload else []
        self.run([*cmd, "-o", load], check=True)
        results = (Path(self.workspace) / "latest" / "results").resolve()
        return [s for s in stage_windows(results, "") if s.name != "whole run"]


class PoolChanged(Exception):
    """The Ready replica count moved during a measurement."""


def serving_capacity(
    pool: Pool,
    rates: list[float],
    replicas: int,
    ttft_target: float,
    stage_seconds: int,
    bisect_steps: int = 3,
    hold_seconds: int = 0,
    drain_timeout_s: int = 600,
    probe: tuple[float, int] | None = (0.1, 30),
    wait_ready_s: int = 1200,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> int:
    """Measure R against the pool, write the report; exit code as the Makefile target."""
    paused = pool.pause(replicas)
    try:
        for _ in range(max(1, wait_ready_s // 10)):
            if pool.ready() == replicas:
                break
            sleep(10)
        before = pool.ready()
        if before != replicas:
            out(
                f"❌ expected {replicas} Ready decode or prefill-decode pod(s), found {before}"
            )
            return 2

        def measure(rs: list[float], seconds: int) -> list[Stage]:
            if not pool.drain(drain_timeout_s):
                raise PoolChanged("the pool did not drain")
            stages = pool.measure(rs, seconds)
            if pool.ready() != before:
                raise PoolChanged("Ready replicas changed during the run")
            return stages

        try:
            if probe:
                floor = idle_floor(measure([probe[0]], probe[1]))
                if floor is not None and floor > ttft_target:
                    out(
                        f"❌ the stack's idle TTFT floor is ~{floor:.2f}s, above "
                        f"the {ttft_target}s target: no rate can meet it"
                    )
                    return 5
            probes, chosen = search(
                rates,
                measure,
                ttft_target,
                stage_seconds,
                bisect_steps=bisect_steps,
                hold_seconds=hold_seconds,
            )
        except PoolChanged as e:
            out(f"❌ {e}; re-run with the pool fixed")
            return 3
        doc = report(probes, chosen, replicas, ttft_target)
        path = write_report(doc, pool.workspace)
        for p in probes:
            ttft = (
                f"{p.stage.ttft_p90:.2f}s"
                if p.stage and p.stage.ttft_p90 is not None
                else "n/a"
            )
            out(
                f"   {p.phase:<6} {p.rate:>8g} req/s {p.seconds:>5}s  p90 TTFT {ttft:>7}  {'yes' if p.ok else 'no'}"
            )
        if chosen is None:
            out(
                f"❌ no rate met p90 TTFT <= {ttft_target}s with zero failures; report {path}"
            )
            return 6
        out(
            f"SERVING_CAPACITY={doc['serving_capacity']:g} ({replicas} replica(s)); report {path}"
        )
        if doc["may_be_higher"]:
            out("! every ladder rate met the SLO, so R may be higher: raise the rates")
        return 0
    finally:
        pool.resume(paused)

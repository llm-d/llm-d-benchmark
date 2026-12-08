"""``--run-budget``: an overall wall-clock bound on ``llmdbenchmark run``.

The core is harness-agnostic and lives in the driver (step 07 and its nok8s
twin): it caps the harness wait at the time left, and when the budget runs out
while harness pods are still running it

1. asks the harness to stop (writes :data:`STOP_SENTINEL` into each pod's results
   dir -- the launcher then does not retry the load generator -- and, if the
   harness has a hook, sends its load generator a signal),
2. gives it ``harness.runBudget.graceSeconds`` to end on its own and write its
   reports,
3. otherwise falls back to the backstop: a final ``collect_metrics.sh``
   snapshot under ``--monitoring``, collection of what is there minus the raw
   dumps in ``harness.runBudget.excludeOnStop``, and the usual pod cleanup,

and the run exits with :data:`RUN_BUDGET_EXIT_CODE`.

A harness opts in to a graceful stop with an entry in :data:`HARNESS_HOOKS`;
one without an entry gets the backstop. See "Run budget" in
``llmdbenchmark/run/README.md``.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any, Callable, NamedTuple

#: Exit status of ``llmdbenchmark run`` when the budget cut the run short, as
#: GNU ``timeout`` (the CLI otherwise exits 0 or 1).
RUN_BUDGET_EXIT_CODE = 124

#: Written into a harness pod's results dir when the driver asks the harness to
#: stop. build/llm-d-benchmark.sh then neither retries the load generator nor
#: waits out its 30 s retry pause, whatever the harness's exit code.
STOP_SENTINEL = ".llmdbench_stop_requested"


class ProfileBound(NamedTuple):
    """What a profile hook did to a rendered workload profile."""

    #: The profile now ends all its traffic within the seconds it was given, so
    #: the driver lets the harness stop on its own before signalling it.
    bounded: bool
    #: Planned traffic was cut (a stage shortened or dropped): the budget
    #: shortened the run even if the harness then finishes in time.
    truncated: bool


@dataclass(frozen=True)
class HarnessHook:
    """How one harness can be stopped gracefully. Every field is optional."""

    #: Extended regex for the load generator's command line, matched against
    #: /proc/<pid>/cmdline inside the harness pod. Every match gets
    #: ``stop_signal``. Bracket one character (``foo[.]bar``) so the pattern
    #: does not match the shell that carries it.
    stop_process: str | None = None
    #: Signal name for ``kill -<name>``. Pick one the load generator turns into
    #: "stop issuing work, write reports, exit".
    stop_signal: str = "INT"
    #: Bounds a parsed workload profile to ``seconds`` of traffic in place.
    #: Applied when the profile is rendered (step 05), so the harness ends by
    #: itself even if the driver is gone.
    bound_profile: Callable[[dict[str, Any], int], ProfileBound] | None = None


def bound_inference_perf_profile(profile: dict[str, Any], seconds: int) -> ProfileBound:
    """Fit an inference-perf profile's ``load.stages`` into ``seconds``.

    * ``constant`` / ``poisson``: stages run for their ``duration`` back to
      back, so the total is known: shorten the stage that crosses the budget and
      drop the ones after it. The harness then completes normally, with complete
      reports for the stages it ran.
    * ``trace_session_replay``: a stage's length is unknown, so cap each one at
      ``seconds`` -- its planned ``duration`` if it has one (reports
      COMPLETED), else its wall-clock cap (reports FAILED, counting the
      sessions it cut). The cap is ``max_stage_duration`` if the stage already
      uses it, else ``timeout``: 0.7.0 knows only ``timeout`` and rejects
      unknown keys, 0.7.1 reads ``timeout`` as a deprecated alias of the same
      cap. Only a single stage is fully bounded this way.
    * ``concurrent``, sweeps and anything else: no time bound to set.
    """
    load = profile.get("load")
    if not isinstance(load, dict) or load.get("sweep"):
        return ProfileBound(False, False)
    stages = load.get("stages")
    if not isinstance(stages, list) or not stages:
        return ProfileBound(False, False)
    load_type = str(load.get("type") or "constant")

    if load_type in ("constant", "poisson"):
        kept: list[Any] = []
        left = seconds
        truncated = False
        for stage in stages:
            duration = stage.get("duration") if isinstance(stage, dict) else None
            if not isinstance(duration, (int, float)):
                return ProfileBound(False, False)
            if left <= 0:
                truncated = True
                continue
            if duration > left:
                stage["duration"] = int(left)
                truncated = True
            kept.append(stage)
            left -= stage["duration"]
        load["stages"] = kept
        return ProfileBound(True, truncated)

    if load_type == "trace_session_replay":
        for stage in stages:
            if not isinstance(stage, dict):
                return ProfileBound(False, False)
            if isinstance(stage.get("duration"), (int, float)):
                # Already < any cap the stage has (inference-perf validates it).
                stage["duration"] = min(stage["duration"], seconds)
                continue
            key = "max_stage_duration" if "max_stage_duration" in stage else "timeout"
            cap = stage.get(key)
            stage[key] = min(cap, seconds) if isinstance(cap, (int, float)) else seconds
        return ProfileBound(len(stages) == 1, False)

    return ProfileBound(False, False)


#: Per-harness graceful-stop hooks, keyed by harness name. A harness opts in by
#: adding an entry; one without an entry is stopped by the backstop alone.
HARNESS_HOOKS: dict[str, HarnessHook] = {
    # inference-perf 0.7.0 and 0.7.1 turn SIGINT into "end the stage, generate
    # and save reports, exit 0"; their workers ignore SIGINT. The harness script
    # then stops and processes collect_metrics.sh and writes run_metadata.yaml,
    # and the launcher runs the analyzer: the same path as a completed run.
    # The harness script starts it as `python -c '... inference_perf.main_cli()'`
    # or, with the API-key patch, `python -m inference_perf_chat_multiturn`.
    "inference-perf": HarnessHook(
        stop_process="inference_perf[.]main_cli|inference_perf_chat_multitur[n]",
        bound_profile=bound_inference_perf_profile,
    ),
}


def hook_for(harness_name: str | None) -> HarnessHook:
    """The harness's hook, or an empty one (backstop only)."""
    return HARNESS_HOOKS.get(harness_name or "", HarnessHook())


def stop_request_script(results_dir: str, hook: HarnessHook) -> str:
    """POSIX sh run inside a harness pod/container to ask the harness to stop.

    Touches :data:`STOP_SENTINEL` in ``results_dir``, then signals every process
    matching ``hook.stop_process`` -- walking /proc rather than calling pkill,
    which the image may not ship. Prints the number of processes signalled.
    """
    script = f"touch {shlex.quote(f'{results_dir}/{STOP_SENTINEL}')} 2>/dev/null; n=0; "
    if hook.stop_process:
        script += (
            "for d in /proc/[0-9]*; do p=${d#/proc/}; "
            '[ "$p" = "$$" ] && continue; '
            f'if grep -qaE {shlex.quote(hook.stop_process)} "$d/cmdline" 2>/dev/null; '
            f'then kill -{hook.stop_signal} "$p" 2>/dev/null && n=$((n+1)); fi; done; '
        )
    return script + 'echo "$n"'


def final_snapshot_script(results_dir: str) -> str:
    """Shell that ends a harness's metrics collection the way its script would.

    Used by the backstop under ``--monitoring``: stop the background collector,
    take one last snapshot of every serving pod, and process the lot, with
    ``collect_metrics.sh``'s own code, into the results dir being collected.
    """
    env = f"LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR={shlex.quote(results_dir)}"
    log = shlex.quote(f"{results_dir}/metrics_collection.log")
    steps = ("stop", "snapshot", "process")
    return "; ".join(
        f"{env} /usr/local/bin/collect_metrics.sh {step} >> {log} 2>&1"
        for step in steps
    )


def budget_spent(context) -> bool:
    """True once a run budget is set and its deadline has passed."""
    remaining = context.run_budget_remaining()
    return remaining is not None and remaining <= 0


def budgeted_timeout(timeout: int, context) -> int:
    """``timeout`` capped at the budget left (whole seconds, at least 1)."""
    remaining = context.run_budget_remaining()
    if remaining is None or remaining >= timeout:
        return timeout
    return max(1, int(remaining + 0.999))


def run_budget_settings(
    plan_config: dict[str, Any] | None,
) -> tuple[int, tuple[str, ...]]:
    """``(graceSeconds, excludeOnStop)`` from the plan's ``harness.runBudget``."""
    cfg = ((plan_config or {}).get("harness") or {}).get("runBudget") or {}
    grace = int(cfg.get("graceSeconds", 300))
    exclude = tuple(str(p) for p in (cfg.get("excludeOnStop") or ()))
    return grace, exclude

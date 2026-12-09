"""Tests for ``llmdbenchmark run --run-budget`` (llmdbenchmark/run/run_budget.py)."""

from __future__ import annotations

import argparse
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from llmdbenchmark import cli
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.interface import run as run_interface
from llmdbenchmark.run import run_budget
from llmdbenchmark.run.run_budget import (
    HARNESS_HOOKS,
    RUN_BUDGET_EXIT_CODE,
    STOP_SENTINEL,
    bound_inference_perf_profile,
    budgeted_timeout,
    stop_request_script,
)
from llmdbenchmark.run.steps import step_07_deploy_harness as deploy_harness
from llmdbenchmark.run.steps import step_07_deploy_harness_local as deploy_local
from llmdbenchmark.run.steps.step_05_render_profiles import RenderProfilesStep
from llmdbenchmark.utilities import kube_helpers

REPO = Path(__file__).resolve().parents[1]
DeployHarnessStep = deploy_harness.DeployHarnessStep


# --------------------------------------------------------------------- CLI ---


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    run_interface.add_subcommands(subparsers, parents=[])
    return parser.parse_args(argv)


def test_run_budget_defaults_to_unset(monkeypatch) -> None:
    monkeypatch.delenv("LLMDBENCH_RUN_BUDGET", raising=False)
    assert _parse(["run"]).run_budget is None


def test_run_budget_flag_and_env(monkeypatch) -> None:
    assert _parse(["run", "--run-budget", "90"]).run_budget == 90
    monkeypatch.setenv("LLMDBENCH_RUN_BUDGET", "120")
    assert _parse(["run"]).run_budget == 120


def test_run_budget_rejects_non_positive() -> None:
    with pytest.raises(SystemExit):
        _parse(["run", "--run-budget", "0"])


class _Logger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def log_info(self, message: str, *_: Any, **__: Any) -> None:
        self.infos.append(message)

    def log_warning(self, message: str, *_: Any, **__: Any) -> None:
        self.warnings.append(message)

    def log_error(self, message: str, *_: Any, **__: Any) -> None:
        self.errors.append(message)

    def log_debug(self, *_: Any, **__: Any) -> None:
        pass

    def line_break(self) -> None:
        pass


def test_budget_unset_has_no_deadline(tmp_path: Path) -> None:
    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path)
    cli._start_run_budget(context, _Logger())
    assert context.run_budget_remaining() is None
    assert budgeted_timeout(3600, context) == 3600


def test_dry_run_never_starts_the_clock(tmp_path: Path) -> None:
    logger = _Logger()
    context = ExecutionContext(
        plan_dir=tmp_path, workspace=tmp_path, dry_run=True, run_budget=1
    )
    cli._start_run_budget(context, logger)
    assert context.run_budget_deadline is None
    assert any("[DRY RUN] --run-budget" in m for m in logger.infos)


def test_budget_caps_the_wait(tmp_path: Path) -> None:
    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, run_budget=60)
    cli._start_run_budget(context, _Logger())
    assert 55 <= budgeted_timeout(3600, context) <= 60
    assert budgeted_timeout(10, context) == 10


def _run_with(monkeypatch, context=None, error=None) -> int:
    def _fake_do_run(*_a, **_k):
        if error:
            raise error
        return context, None

    monkeypatch.setattr(cli, "_do_run", _fake_do_run)
    monkeypatch.setattr(cli, "_store_run_parameters_configmap", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_log_failure_artifacts", lambda *a, **k: None)
    args = argparse.Namespace(endpoint_url=None, run_config=None)
    with pytest.raises(SystemExit) as exc:
        cli._execute_run(args, _Logger(), None)
        raise SystemExit(0)
    return exc.value.code


def test_cli_exits_124_when_budget_expired(tmp_path, monkeypatch) -> None:
    context = ExecutionContext(
        plan_dir=tmp_path, workspace=tmp_path, dry_run=True, run_budget=5
    )
    assert _run_with(monkeypatch, context) == 0
    context.run_budget_expired = True
    assert _run_with(monkeypatch, context) == RUN_BUDGET_EXIT_CODE == 124


def test_cli_exits_124_even_if_the_stopped_run_errored(monkeypatch) -> None:
    error = cli.PhaseError("Run failed")
    assert _run_with(monkeypatch, error=error) == 1
    error.run_budget_expired = True
    assert _run_with(monkeypatch, error=error) == 124


# ------------------------------------------------------------ hook registry ---


def test_registry_is_data_and_backstop_is_the_default() -> None:
    assert run_budget.hook_for("inference-perf") is HARNESS_HOOKS["inference-perf"]
    for name in ("guidellm", "vllm-benchmark", "aiperf", "nop", None):
        hook = run_budget.hook_for(name)
        assert hook.stop_process is None and hook.bound_profile is None


def test_constant_stages_are_cut_to_the_budget() -> None:
    profile = {
        "load": {
            "type": "constant",
            "stages": [{"rate": 1, "duration": 30}, {"rate": 2, "duration": 60}],
        }
    }
    result = bound_inference_perf_profile(profile, 50)
    assert result == (True, True)
    assert profile["load"]["stages"] == [
        {"rate": 1, "duration": 30},
        {"rate": 2, "duration": 20},
    ]
    profile["load"]["stages"].append({"rate": 3, "duration": 10})
    assert bound_inference_perf_profile(profile, 30) == (True, True)
    assert profile["load"]["stages"] == [{"rate": 1, "duration": 30}]


def test_constant_stages_that_fit_are_untouched() -> None:
    profile = {"load": {"type": "poisson", "stages": [{"rate": 1, "duration": 30}]}}
    assert bound_inference_perf_profile(profile, 300) == (True, False)
    assert profile["load"]["stages"] == [{"rate": 1, "duration": 30}]


def test_session_replay_gets_a_stage_cap() -> None:
    profile = {
        "load": {"type": "trace_session_replay", "stages": [{"concurrent_sessions": 4}]}
    }
    assert bound_inference_perf_profile(profile, 120) == (True, False)
    # 0.7.0 only knows `timeout`; 0.7.1 reads it as an alias of max_stage_duration.
    assert profile["load"]["stages"][0]["timeout"] == 120

    profile["load"]["stages"] = [
        {"concurrent_sessions": 4, "max_stage_duration": 600},
        {"concurrent_sessions": 4, "max_stage_duration": 60, "duration": 50},
        {"concurrent_sessions": 4, "duration": 900},
    ]
    # Several stages of unknown length: each capped, the total is not bounded.
    assert bound_inference_perf_profile(profile, 120) == (False, False)
    stages = profile["load"]["stages"]
    assert stages[0] == {"concurrent_sessions": 4, "max_stage_duration": 120}
    assert stages[1]["duration"] == 50 and stages[1]["max_stage_duration"] == 60
    assert stages[2] == {"concurrent_sessions": 4, "duration": 120}


def test_unboundable_loads_are_left_alone() -> None:
    concurrent = {
        "load": {
            "type": "concurrent",
            "stages": [{"num_requests": 10, "concurrency_level": 2}],
        }
    }
    assert bound_inference_perf_profile(concurrent, 10) == (False, False)
    assert concurrent["load"]["stages"] == [
        {"num_requests": 10, "concurrency_level": 2}
    ]
    assert bound_inference_perf_profile({"load": {"sweep": {}}}, 10) == (False, False)


def test_stop_script_is_valid_sh_and_does_not_match_itself() -> None:
    script = stop_request_script("/requests/x_1", HARNESS_HOOKS["inference-perf"])
    subprocess.run(["sh", "-n", "-c", script], check=True)
    assert f"touch /requests/x_1/{STOP_SENTINEL}" in script
    assert "kill -INT" in script
    # The bracketed pattern never matches the text of the script that carries it.
    import re

    pattern = HARNESS_HOOKS["inference-perf"].stop_process
    assert re.search(pattern, "python -c '...; inference_perf.main_cli()'")
    # How the API-key-patched harness script starts it (NUL-separated argv).
    assert re.search(
        pattern, "python\0-m\0inference_perf_chat_multiturn\0--config_file"
    )
    assert not re.search(
        pattern, "python -c from multiprocessing.forkserver import main"
    )
    assert not re.search(pattern, script)
    backstop_only = stop_request_script("/r", run_budget.hook_for("guidellm"))
    assert "kill" not in backstop_only and STOP_SENTINEL in backstop_only


def test_launcher_honours_the_stop_sentinel() -> None:
    launcher = (REPO / "build" / "llm-d-benchmark.sh").read_text(encoding="utf-8")
    assert f"${{LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR}}/{STOP_SENTINEL}" in launcher


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_stop_script_signals_the_load_generator(tmp_path: Path) -> None:
    loadgen = subprocess.Popen(
        [
            "python3",
            "-c",
            "import signal, sys, time\n"
            "signal.signal(signal.SIGINT, lambda *a: sys.exit(7))\n"
            "time.sleep(30)  # inference_perf.main_cli",
        ]
    )
    time.sleep(0.5)
    script = stop_request_script(str(tmp_path), HARNESS_HOOKS["inference-perf"])
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    assert out.stdout.strip() == "1"
    assert loadgen.wait(timeout=10) == 7
    assert (tmp_path / STOP_SENTINEL).exists()


# ------------------------------------------------------------- step 05 ---


def test_step05_bounds_rendered_profile(tmp_path: Path) -> None:
    dest = tmp_path / "p.yaml"
    dest.write_text(
        yaml.safe_dump(
            {"load": {"type": "constant", "stages": [{"rate": 1, "duration": 120}]}}
        ),
        encoding="utf-8",
    )
    logger = _Logger()
    context = ExecutionContext(
        plan_dir=tmp_path, workspace=tmp_path, run_budget=60, logger=logger
    )
    context.run_budget_deadline = time.monotonic() + 60
    assert RenderProfilesStep._apply_run_budget(dest, "inference-perf", context)
    duration = yaml.safe_load(dest.read_text())["load"]["stages"][0]["duration"]
    assert 55 <= duration <= 60
    # Cutting planned traffic is the budget shortening the run.
    assert context.run_budget_expired

    untouched = dest.read_text()
    context.run_budget_deadline = None
    assert not RenderProfilesStep._apply_run_budget(dest, "inference-perf", context)
    context.run_budget_deadline = time.monotonic() + 60
    assert not RenderProfilesStep._apply_run_budget(dest, "guidellm", context)
    assert dest.read_text() == untouched


# ------------------------------------------------------------- step 07 ---


class _Result:
    def __init__(self, stdout: str = "", success: bool = True) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.success = success
        self.dry_run = False


class _Command:
    def __init__(self) -> None:
        self.execs: list[tuple[str, tuple[str, ...]]] = []

    def kube(self, *args: str, **_: Any) -> _Result:
        assert args[:2] == ("apply", "-f")
        return _Result()

    def kube_exec(self, pod: str, *argv: str, **_: Any) -> _Result:
        self.execs.append((pod, argv))
        return _Result("1")


def _plan_config(harness: str, monitoring: bool) -> dict[str, Any]:
    return {
        "namespace": {"name": "bench"},
        "model": {"name": "test-model"},
        "images": {
            "benchmark": {
                "repository": "example.com/bench",
                "tag": "latest",
                "pullPolicy": "IfNotPresent",
            }
        },
        "harness": {
            "name": harness,
            "namespace": "bench",
            "podLabel": "llmdbench-harness-launcher",
            "resources": {"cpu": "1", "memory": "1Gi"},
            "inferencePerf": {"rayonNumThreads": "1"},
            "resultsDirPrefix": "/requests",
            "stackName": "model",
            "runBudget": {
                "graceSeconds": 42,
                "excludeOnStop": ["per_request_lifecycle_metrics.json"],
            },
        },
        "experiment": {"workspaceDir": "/workspace", "resultsDir": "/requests"},
        "vllmCommon": {"inferencePort": 8000},
        "monitoring": {"metricsScrapeEnabled": monitoring, "metricsPath": "/metrics"},
        "decode": {"vllm": {"port": 8200}},
        "standalone": {
            "enabled": False,
            "launcher": {"enabled": False},
            "vllm": {"loadFormat": "auto"},
        },
        "fma": {"enabled": False},
        "storage": {"workloadPvc": {"name": "workload-pvc"}},
        "huggingface": {"enabled": False},
    }


class _Run:
    """Runs step 07 for one treatment with the cluster stubbed out."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch,
        harness: str = "inference-perf",
        budget: int | None = None,
        deadline_in: float | None = None,
        waits: list[list[str]] | None = None,
        monitoring: bool = False,
        no_pvc: bool = False,
        treatments: list[dict] | None = None,
        expire_during_wait: bool = False,
    ) -> None:
        stack_path = tmp_path / "plan" / "stack"
        stack_path.mkdir(parents=True)
        (stack_path / "config.yaml").write_text(
            yaml.safe_dump(_plan_config(harness, monitoring)), encoding="utf-8"
        )
        self.logger = _Logger()
        self.cmd = _Command()
        self.context = ExecutionContext(
            plan_dir=tmp_path / "plan",
            workspace=tmp_path,
            base_dir=REPO,
            namespace="bench",
            harness_namespace="bench",
            logger=self.logger,
            cmd=self.cmd,
            harness_name=harness,
            run_budget=budget,
            no_pvc=no_pvc,
        )
        self.context.deployed_endpoints["stack"] = "http://endpoint"
        if treatments:
            self.context.experiment_treatments = treatments
        if deadline_in is not None:
            self.context.run_budget_deadline = time.monotonic() + deadline_in
        self.wait_timeouts: list[int] = []
        self.collect_kwargs: list[dict] = []
        self.deleted: list[str] = []
        self.serving_since: list[str | None] = []
        self._waits = list(waits or [[]])

        def _wait(*args, **_k):
            self.wait_timeouts.append(args[4] if no_pvc else args[3])
            if expire_during_wait:
                # The budget runs out while the harness is running.
                self.context.run_budget_deadline = time.monotonic() - 1
            return self._waits.pop(0) if self._waits else []

        def _collect(*_a, **kwargs):
            self.collect_kwargs.append(kwargs)
            return (None, {}, []) if not no_pvc else []

        monkeypatch.setattr(deploy_harness, "wait_for_pods_by_selector", _wait)
        monkeypatch.setattr(deploy_harness, "wait_for_harness_sentinels", _wait)
        monkeypatch.setattr(
            DeployHarnessStep, "_collect_treatment_results_discovery", _collect
        )
        monkeypatch.setattr(
            DeployHarnessStep, "_collect_treatment_results_from_pods", _collect
        )
        monkeypatch.setattr(
            deploy_harness,
            "delete_pods_by_names",
            lambda _c, names, *_a, **_k: self.deleted.extend(names),
        )
        monkeypatch.setattr(
            DeployHarnessStep, "_render_template", staticmethod(lambda *_a: "kind: Pod")
        )
        monkeypatch.setattr(deploy_harness, "capture_pod_logs", lambda *a, **k: None)
        monkeypatch.setattr(
            deploy_harness,
            "capture_infrastructure_logs",
            lambda *a, **k: self.serving_since.append(k.get("serving_since")),
        )
        self.result = DeployHarnessStep().execute(self.context, stack_path)

    def exec_scripts(self) -> list[str]:
        return [argv[-1] for _pod, argv in self.cmd.execs]


def test_budget_unset_is_unchanged(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch, waits=[["Pods did not complete within 3600s"]])
    # The wait-timeout path as before: full timeout, a failed treatment, no stop.
    assert run.wait_timeouts == [3600]
    assert not run.result.success
    assert run.cmd.execs == []
    assert run.collect_kwargs == [{"harness_settled": False}]
    assert not run.context.run_budget_expired


def test_budget_not_reached(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch, budget=600, deadline_in=600)
    assert run.result.success
    assert 595 <= run.wait_timeouts[0] <= 600
    assert run.cmd.execs == []
    assert run.collect_kwargs == [{"harness_settled": True}]
    assert not run.context.run_budget_expired
    assert len(run.context.experiment_ids) == 1


def test_budget_expires_graceful_stop(tmp_path, monkeypatch) -> None:
    run = _Run(
        tmp_path,
        monkeypatch,
        budget=60,
        deadline_in=60,
        expire_during_wait=True,
        waits=[["Pods did not complete within 1s"], []],
    )
    assert run.context.run_budget_expired
    # Asked to stop through the hook, then given the configured grace.
    assert run.wait_timeouts == [60, 42]
    (script,) = run.exec_scripts()
    assert "kill -INT" in script and STOP_SENTINEL in script
    # Stopped by itself: complete results, collected and cleaned up as usual.
    assert run.result.success
    assert run.collect_kwargs == [{"harness_settled": True}]
    assert len(run.deleted) == 1
    assert len(run.context.experiment_ids) == 1


def test_budget_expires_backstop_for_a_harness_without_hook(
    tmp_path, monkeypatch
) -> None:
    run = _Run(
        tmp_path,
        monkeypatch,
        harness="guidellm",
        budget=60,
        deadline_in=60,
        expire_during_wait=True,
        waits=[["Pods did not complete within 1s"]],
        monitoring=True,
    )
    assert run.context.run_budget_expired
    # No hook: sentinel only, no grace wasted, straight to the backstop.
    assert run.wait_timeouts == [60]
    stop, snapshot = run.exec_scripts()
    assert "kill" not in stop and STOP_SENTINEL in stop
    assert "collect_metrics.sh snapshot" in snapshot
    assert "collect_metrics.sh process" in snapshot
    assert run.collect_kwargs == [
        {"harness_settled": False, "exclude": ("per_request_lifecycle_metrics.json",)}
    ]
    assert run.result.success
    assert len(run.deleted) == 1
    # Serving-pod logs scoped to the treatment start.
    assert run.serving_since and run.serving_since[0].endswith("Z")


def test_budget_expires_graceful_stop_times_out_into_backstop(
    tmp_path, monkeypatch
) -> None:
    run = _Run(
        tmp_path,
        monkeypatch,
        budget=60,
        deadline_in=60,
        expire_during_wait=True,
        no_pvc=True,
        waits=[["did not write sentinel"], ["did not write sentinel"]],
    )
    assert run.wait_timeouts == [60, 42]
    assert run.collect_kwargs == [
        {"container": None, "exclude": ("per_request_lifecycle_metrics.json",)}
    ]
    assert run.result.success and run.context.run_budget_expired


def test_profile_bounded_harness_gets_to_stop_by_itself(tmp_path, monkeypatch) -> None:
    def _bounded(self, context, stack_path):
        context.run_budget_profile_bounded = True
        return original(self, context, stack_path)

    original = DeployHarnessStep.execute
    monkeypatch.setattr(DeployHarnessStep, "execute", _bounded)
    run = _Run(
        tmp_path,
        monkeypatch,
        budget=60,
        deadline_in=60,
        expire_during_wait=True,
        waits=[["Pods did not complete within 1s"], []],
    )
    assert run.wait_timeouts == [60, 42]
    assert run.cmd.execs == []  # never signalled
    assert run.collect_kwargs == [{"harness_settled": True}]


def test_spent_budget_starts_no_further_treatments(tmp_path, monkeypatch) -> None:
    run = _Run(
        tmp_path,
        monkeypatch,
        budget=60,
        deadline_in=-1,
        treatments=[{"name": "t0", "overrides": {}}, {"name": "t1", "overrides": {}}],
    )
    assert run.wait_timeouts == []
    assert run.context.run_budget_expired
    assert any("not starting the remaining 2" in w for w in run.logger.warnings)


def test_dry_run_with_budget_waits_on_nothing(tmp_path, monkeypatch) -> None:
    def _dry(self, context, stack_path):
        context.dry_run = True
        return original(self, context, stack_path)

    original = DeployHarnessStep.execute
    monkeypatch.setattr(DeployHarnessStep, "execute", _dry)
    run = _Run(tmp_path, monkeypatch, budget=1)
    assert run.result.success
    assert run.wait_timeouts == [] and run.cmd.execs == []
    assert not run.context.run_budget_expired


def test_copy_excludes_raw_dumps(tmp_path, monkeypatch) -> None:
    seen: list[list[str]] = []

    class _Cmd:
        _kube_bin = "kubectl"

        def _kubeconfig_args(self):
            return []

    def _stream(argv, _local):
        seen.append(argv)
        return deploy_harness.CommandResult(command="", exit_code=0)

    monkeypatch.setattr(DeployHarnessStep, "_fast_collect_stream", _stream)
    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, logger=_Logger())
    DeployHarnessStep._copy_dir_from_pod(
        _Cmd(),
        "pod",
        "ns",
        "/requests/x_1",
        tmp_path,
        context,
        fast_collect=False,
        dir_compressed=False,
        exclude=("per_request_lifecycle_metrics.json",),
    )
    assert "--exclude=per_request_lifecycle_metrics.json" in seen[0][-1]


def test_serving_logs_scoped_with_since_time(tmp_path) -> None:
    calls: list[tuple[str, ...]] = []

    class _Cmd:
        def kube(self, *args, **_k):
            calls.append(args)
            return _Result("")

    kube_helpers.capture_infrastructure_logs(
        _Cmd(),
        "ns",
        tmp_path / "logs",
        "model-label",
        tmp_path,
        ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, logger=_Logger()),
        serving_since="2026-01-01T00:00:00Z",
    )
    serving = [c for c in calls if "llm-d.ai/model=model-label" in c]
    others = [c for c in calls if c[0] == "logs" and c not in serving]
    assert all("--since-time=2026-01-01T00:00:00Z" in c for c in serving)
    assert others and not any(a.startswith("--since-time") for c in others for a in c)


# ------------------------------------------------------- nok8s (local) ---


def test_local_containers_get_the_same_stop(tmp_path, monkeypatch) -> None:
    executed: list[str] = []
    running = {"c1": "true"}

    class _Cmd:
        def execute(self, command, **_k):
            executed.append(command)
            if "inspect" in command:
                return _Result(running["c1"])
            if command.startswith("timeout 42"):
                running["c1"] = "false"
            return _Result("")

    class _Host:
        def runtime_cmd(self, *args):
            return "docker " + " ".join(args)

    context = ExecutionContext(
        plan_dir=tmp_path, workspace=tmp_path, logger=_Logger(), run_budget=5
    )
    deploy_local.DeployHarnessLocalStep._stop_for_run_budget(
        _Cmd(),
        _Host(),
        {"c1": "/requests/x_1"},
        "inference-perf",
        _plan_config("inference-perf", False),
        context,
    )
    assert context.run_budget_expired
    assert any(
        c.startswith("docker exec c1 sh -c") and "kill -INT" in c for c in executed
    )
    assert any(c.startswith("timeout 42 docker wait c1") for c in executed)


def test_waits_end_on_a_wall_clock_deadline(tmp_path, monkeypatch) -> None:
    """The helpers' timeout counts poll sleeps only; --run-budget passes a deadline."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    class _Cmd:
        def kube(self, *args, **_k):
            return _Result(
                "Running" if "jsonpath={.items[*].status.phase}" in args else ""
            )

    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, logger=_Logger())
    errors = kube_helpers.wait_for_pods_by_selector(
        _Cmd(), "app=x", "ns", 3600, context, deadline=time.monotonic() - 1
    )
    assert len(errors) == 1  # returned at once instead of polling for 3600s

    class _ExecCmd:
        calls = 0

        def kube(self, *args, **_k):
            _ExecCmd.calls += 1
            return _Result(
                "Running" if args[0] == "get" else "", success=args[0] == "get"
            )

    errors = kube_helpers.wait_for_harness_sentinels(
        _ExecCmd(), ["p"], "ns", "/r/s", 3600, context, deadline=time.monotonic() - 1
    )
    assert errors and _ExecCmd.calls == 2  # one poll, then the deadline ends it

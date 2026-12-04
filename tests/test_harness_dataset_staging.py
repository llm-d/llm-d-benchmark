"""Tests for copying a local --dataset onto the workload PVC in run step 02."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from llmdbenchmark.executor.command import CommandResult
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.steps.step_02_harness_namespace import HarnessNamespaceStep

POD = "access-to-harness-data-workload-pvc"


class _Logger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []

    def log_info(self, message: str, *_: Any, **__: Any) -> None:
        self.infos.append(message)

    def log_warning(self, *_: Any, **__: Any) -> None:
        pass

    def log_error(self, message: str, *_: Any, **__: Any) -> None:
        self.errors.append(message)

    def log_debug(self, *_: Any, **__: Any) -> None:
        pass


class _Command:
    """Fake CommandExecutor: records kubectl cp / exec calls."""

    def __init__(self, cp_ok: bool = True, present_after_cp: bool = True) -> None:
        self.cp_ok = cp_ok
        self.present_after_cp = present_after_cp
        self.copies: list[tuple[str, ...]] = []
        self.execs: list[tuple[str, ...]] = []

    def kube(self, *args: str, **_: Any) -> CommandResult:
        if args[:2] == ("get", "pod"):
            return CommandResult(command="get pod", exit_code=0, stdout=POD)
        if args and args[0] == "cp":
            self.copies.append(args)
            if not self.cp_ok:
                return CommandResult(command="cp", exit_code=1, stderr="cp failed")
        return CommandResult(command=" ".join(args), exit_code=0)

    def kube_exec(self, pod: str, *argv: str, **_: Any) -> CommandResult:
        self.execs.append((pod, *argv))
        if argv[0] == "test" and not self.present_after_cp:
            return CommandResult(command="test", exit_code=1)
        return CommandResult(command="exec", exit_code=0)

    def wait_for_pvc(self, **_: Any) -> CommandResult:
        return CommandResult(command="wait pvc", exit_code=0)

    def wait_for_pods(self, **_: Any) -> CommandResult:
        return CommandResult(command="wait pods", exit_code=0)


def _context(
    tmp_path: Path, cmd: _Command, dataset_url: str | None, **kwargs: Any
) -> ExecutionContext:
    stack = tmp_path / "plan" / "stack"
    stack.mkdir(parents=True)
    (stack / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "namespace": {"name": "bench"},
                "harness": {"namespace": "bench"},
                "huggingface": {"enabled": False},
                "storage": {"workloadPvc": {"name": "workload-pvc", "size": "20Gi"}},
            }
        ),
        encoding="utf-8",
    )
    for name in (
        "01_pvc_workload-pvc.yaml",
        "06_pod_access_to_harness_data.yaml",
        "07_service_access_to_harness_data.yaml",
    ):
        (stack / name).write_text("kind: Placeholder\n", encoding="utf-8")

    context = ExecutionContext(
        plan_dir=tmp_path / "plan",
        workspace=tmp_path / "ws",
        rendered_stacks=[stack],
        namespace="bench",
        logger=_Logger(),
        dataset_url=dataset_url,
        data_access_lookup_delay=0,
        **kwargs,
    )
    context.cmd = cmd
    return context


def test_local_file_is_copied_and_url_rewritten(tmp_path: Path) -> None:
    trace = tmp_path / "my trace.csv"
    trace.write_text("a,b\n", encoding="utf-8")
    cmd = _Command()
    context = _context(tmp_path, cmd, str(trace))

    result = HarnessNamespaceStep().execute(context)

    assert result.success, result.errors
    assert context.dataset_url == "/requests/datasets/my trace.csv"
    assert len(cmd.copies) == 1
    # Quoted for the shell kube() runs through.
    assert f"'{trace}'" in cmd.copies[0]
    assert f"'{POD}:/requests/datasets/my trace.csv'" in cmd.copies[0]
    assert (POD, "mkdir", "-p", "/requests/datasets") in cmd.execs
    assert (POD, "test", "-f", "/requests/datasets/my trace.csv") in cmd.execs


def test_local_directory_becomes_directory_replay(tmp_path: Path) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "t1.csv").write_text("a\n", encoding="utf-8")
    cmd = _Command()
    context = _context(tmp_path, cmd, str(traces) + "/")

    result = HarnessNamespaceStep().execute(context)

    assert result.success, result.errors
    # Trailing slash: step 05 treats it as a directory replay.
    assert context.dataset_url == "/requests/datasets/traces/"
    assert (POD, "test", "-d", "/requests/datasets/traces") in cmd.execs


def test_s3_and_in_pod_paths_are_left_alone(tmp_path: Path) -> None:
    for url in ("s3://bucket/trace.csv", "/requests/datasets/does-not-exist.csv"):
        cmd = _Command()
        context = _context(tmp_path / url.replace("/", "_"), cmd, url)

        result = HarnessNamespaceStep().execute(context)

        assert result.success, result.errors
        assert context.dataset_url == url
        assert cmd.copies == []


def test_failed_copy_fails_the_step(tmp_path: Path) -> None:
    trace = tmp_path / "trace.csv"
    trace.write_text("a\n", encoding="utf-8")
    cmd = _Command(cp_ok=False)
    context = _context(tmp_path, cmd, str(trace))

    result = HarnessNamespaceStep().execute(context)

    assert not result.success
    assert any("cp failed" in err for err in result.errors)
    assert context.dataset_url == str(trace)


def test_copy_that_leaves_nothing_fails_the_step(tmp_path: Path) -> None:
    trace = tmp_path / "trace.csv"
    trace.write_text("a\n", encoding="utf-8")
    cmd = _Command(present_after_cp=False)
    context = _context(tmp_path, cmd, str(trace))

    result = HarnessNamespaceStep().execute(context)

    assert not result.success
    assert any("not found after copy" in err for err in result.errors)


def test_no_pvc_rejects_local_dataset(tmp_path: Path) -> None:
    trace = tmp_path / "trace.csv"
    trace.write_text("a\n", encoding="utf-8")
    cmd = _Command()
    context = _context(tmp_path, cmd, str(trace), no_pvc=True)

    result = HarnessNamespaceStep().execute(context)

    assert not result.success
    assert any("--no-pvc" in err for err in result.errors)
    assert cmd.copies == []

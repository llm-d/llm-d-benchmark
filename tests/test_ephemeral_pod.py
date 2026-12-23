"""Tests for ``run_ephemeral_pod`` detached execution in utilities/endpoint.py."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from llmdbenchmark.executor.command import CommandResult
from llmdbenchmark.smoketests.base import BaseSmoketest
from llmdbenchmark.standup.steps.step_10_smoketest import SmoketestStep
from llmdbenchmark.standup.steps.step_11_inference_test import InferenceTestStep
from llmdbenchmark.utilities.endpoint import run_ephemeral_pod


def _res(
    stdout: str = "",
    stderr: str = "",
    exit_code: int = 0,
    dry_run: bool = False,
) -> CommandResult:
    return CommandResult(
        command="kubectl ...",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        dry_run=dry_run,
    )


def test_runs_detached_polls_reads_logs_once_and_deletes(monkeypatch):
    monkeypatch.setattr("llmdbenchmark.utilities.endpoint.time.sleep", lambda _: None)
    calls: list[tuple[str, ...]] = []
    phases = iter(["Pending", "Running", "Succeeded"])

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res(stdout="pod/healthcheck-abc created\n")
        if args[:2] == ("get", "pod"):
            return _res(stdout=next(phases))
        if args[0] == "logs":
            return _res(stdout="200")
        if args[0] == "delete":
            return _res()
        raise AssertionError(f"unexpected kubectl call: {args}")

    cmd = MagicMock()
    cmd.kube = _kube

    result = run_ephemeral_pod(
        cmd,
        "bench-ns",
        "healthcheck",
        ["sh", "-c", "'curl -s http://svc/health'"],
        plan_config=None,
    )

    assert result.success is True
    assert result.stdout == "200"

    run_args = calls[0]
    assert run_args[0] == "run"
    assert "--attach" not in run_args
    assert "--rm" not in run_args
    assert "--restart=Never" in run_args
    pod_name = run_args[1]
    assert pod_name.startswith("healthcheck-")

    # Space-free jsonpath so cmd.kube's shell join never word-splits it.
    get_calls = [c for c in calls if c[:2] == ("get", "pod")]
    assert len(get_calls) == 3
    for gc in get_calls:
        jp = next(a for a in gc if a.startswith("jsonpath="))
        assert " " not in jp

    logs_calls = [c for c in calls if c[0] == "logs"]
    assert len(logs_calls) == 1
    assert logs_calls[0][1] == pod_name

    delete_calls = [c for c in calls if c[0] == "delete"]
    assert len(delete_calls) == 1
    assert delete_calls[0][2] == pod_name
    assert "--ignore-not-found" in delete_calls[0]
    assert "--wait=false" in delete_calls[0]


def test_failed_phase_returns_nonzero_with_logs_and_deletes():
    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res()
        if args[:2] == ("get", "pod"):
            return _res(stdout="Failed")
        if args[0] == "logs":
            return _res(stdout="curl: (7) Failed to connect")
        if args[0] == "delete":
            return _res()
        raise AssertionError(f"unexpected kubectl call: {args}")

    cmd = MagicMock()
    cmd.kube = _kube

    result = run_ephemeral_pod(cmd, "ns", "smoketest", ["sh", "-c", "'curl'"])

    assert result.success is False
    assert "Failed to connect" in result.stdout
    assert any(c[0] == "delete" for c in calls)


def test_run_timeout_does_not_retry_as_start_failure_and_deletes(monkeypatch):
    now = [0.0]

    def _monotonic():
        return now[0]

    def _sleep(seconds):
        now[0] += max(seconds, 30.0)

    monkeypatch.setattr("llmdbenchmark.utilities.endpoint.time.monotonic", _monotonic)
    monkeypatch.setattr("llmdbenchmark.utilities.endpoint.time.sleep", _sleep)

    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res()
        if args[:2] == ("get", "pod"):
            return _res(stdout="Running")
        if args[0] == "delete":
            return _res()
        raise AssertionError(f"unexpected kubectl call: {args}")

    cmd = MagicMock()
    cmd.kube = _kube

    result = run_ephemeral_pod(
        cmd, "ns", "inference-test", ["sh", "-c", "'curl'"], run_timeout=20
    )

    assert result.success is False
    assert "to finish after 20s" in result.stderr
    assert sum(1 for c in calls if c[0] == "run") == 1
    assert sum(1 for c in calls if c[0] == "delete") == 1


def test_disappeared_pod_aborts_cleanly_and_deletes():
    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res()
        if args[:2] == ("get", "pod"):
            return _res(exit_code=1, stderr='Error from server (NotFound): pods "x"')
        if args[0] == "delete":
            return _res()
        raise AssertionError(f"unexpected kubectl call: {args}")

    cmd = MagicMock()
    cmd.kube = _kube

    result = run_ephemeral_pod(cmd, "ns", "healthcheck", ["sh", "-c", "'curl'"])

    assert result.success is False
    assert "not found" in result.stderr
    assert any(c[0] == "delete" for c in calls)


def test_logs_failure_propagates_error_and_deletes():
    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res()
        if args[:2] == ("get", "pod"):
            return _res(stdout="Succeeded")
        if args[0] == "logs":
            return _res(exit_code=1, stderr="container log unavailable")
        if args[0] == "delete":
            return _res()
        raise AssertionError(f"unexpected kubectl call: {args}")

    cmd = MagicMock()
    cmd.kube = _kube

    result = run_ephemeral_pod(cmd, "ns", "smoketest", ["sh", "-c", "'curl'"])

    assert result.success is False
    assert "container log unavailable" in result.stderr
    assert any(c[0] == "delete" for c in calls)


def test_dry_run_short_circuits_without_polling_or_delete():
    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        return _res(dry_run=True)

    cmd = MagicMock()
    cmd.kube = _kube

    result = run_ephemeral_pod(cmd, "ns", "smoketest", ["sh", "-c", "'curl'"])

    assert result.dry_run is True
    assert len(calls) == 1
    assert calls[0][0] == "run"


@pytest.mark.parametrize("cls", [BaseSmoketest, SmoketestStep])
def test_check_health_uses_detached_ephemeral_pod(cls):
    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res()
        if args[:2] == ("get", "pod"):
            return _res(stdout="Succeeded")
        if args[0] == "logs":
            return _res(stdout="200")
        return _res()

    cmd = MagicMock()
    cmd.kube = _kube
    ctx = MagicMock()

    err = cls.__new__(cls)._check_health(
        cmd, ctx, "ns", "svc", 80, plan_config=None, timeout=10, poll_interval=0
    )

    assert err is None
    run_calls = [c for c in calls if c[0] == "run"]
    assert len(run_calls) == 1
    assert "--attach" not in run_calls[0]
    assert "--rm" not in run_calls[0]


def test_step11_curl_post_uses_detached_ephemeral_pod():
    calls: list[tuple[str, ...]] = []

    def _kube(*args, check=False):
        calls.append(args)
        if args[0] == "run":
            return _res()
        if args[:2] == ("get", "pod"):
            return _res(stdout="Succeeded")
        if args[0] == "logs":
            return _res(stdout='{"choices": [{"text": "ok"}]}')
        return _res()

    cmd = MagicMock()
    cmd.kube = _kube

    stdout, err = InferenceTestStep()._curl_post(
        cmd, "ns", "http://svc:80/v1/completions", {"model": "m"}, plan_config=None
    )

    assert err is None
    assert stdout == '{"choices": [{"text": "ok"}]}'
    run_calls = [c for c in calls if c[0] == "run"]
    assert len(run_calls) == 1
    assert "--attach" not in run_calls[0]
    assert "--rm" not in run_calls[0]

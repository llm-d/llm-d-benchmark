"""Tests for informative harness pod failure reporting."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from llmdbenchmark.utilities.kube_helpers import wait_for_pods_by_label


class _Logger:
    def log_info(self, *_: Any, **__: Any) -> None:
        pass


class _Result:
    def __init__(
        self, *, success: bool = True, stdout: str = "", stderr: str = ""
    ) -> None:
        self.success = success
        self.stdout = stdout
        self.stderr = stderr


class _Command:
    def __init__(self, pod_list: dict) -> None:
        self.pod_list = pod_list
        self.calls: list[tuple[str, ...]] = []

    def kube(self, *args: str, **_: Any) -> _Result:
        self.calls.append(args)
        if args[:2] == ("get", "pods"):
            if args[-1].startswith("jsonpath="):
                return _Result(stdout="Failed")
            return _Result(stdout=json.dumps(self.pod_list))
        return _Result()


def test_wait_reports_current_and_previous_container_failure() -> None:
    pod_list = {
        "items": [
            {
                "metadata": {"name": "inference-perf-abc"},
                "status": {
                    "containerStatuses": [
                        {
                            "name": "harness",
                            "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                            "lastState": {
                                "terminated": {
                                    "reason": "OOMKilled",
                                    "exitCode": 137,
                                }
                            },
                        }
                    ]
                },
            }
        ]
    }
    cmd = _Command(pod_list)
    context = SimpleNamespace(logger=_Logger())

    errors = wait_for_pods_by_label(
        cmd,
        "llmdbench-harness-launcher",
        "bench",
        3600,
        context,
    )

    assert errors == [
        "Found pods in error state: inference-perf-abc/harness "
        "(CrashLoopBackOff, last terminated: OOMKilled, exit_code=137)"
    ]
    get_call = next(
        call
        for call in cmd.calls
        if call[:2] == ("get", "pods") and not call[-1].startswith("jsonpath=")
    )
    assert get_call[-2:] == ("-o", "json")


class _PhaseReads:
    """Answers the phase polls from ``reads``; None is a failed kubectl call."""

    def __init__(self, reads: list[str | None]) -> None:
        self.reads = reads

    def kube(self, *args: str, **_: Any) -> _Result:
        if not args[-1].startswith("jsonpath="):
            return _Result(stdout='{"items": []}')
        phases = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if phases is None:
            return _Result(success=False, stderr="Unable to connect to the server: EOF")
        return _Result(stdout=phases)


@pytest.mark.parametrize(
    "reads, polls_left, errors",
    [
        # One failed read between two good ones: the pod is waited for.
        (["Running", "Running", None, "Running", "Succeeded"], 1, []),
        # A pod that is gone still counts as finished.
        (["Running", "Running", ""], 1, []),
        # No good read again until the timeout: an error, not a success.
        (
            ["Running", None],
            1,
            ["Pods did not complete within 30s (phases=None)"],
        ),
    ],
)
def test_failed_phase_read_is_not_completion(
    monkeypatch: pytest.MonkeyPatch,
    reads: list[str | None],
    polls_left: int,
    errors: list[str],
) -> None:
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    cmd = _PhaseReads(reads)

    got = wait_for_pods_by_label(
        cmd, "launcher", "bench", 30, SimpleNamespace(logger=_Logger())
    )

    assert got == errors
    assert len(cmd.reads) == polls_left


@pytest.mark.parametrize("tool, expected", [("/usr/bin/timeout", 30), (None, None)])
def test_phase_reads_are_bounded_where_timeout_exists(
    monkeypatch: pytest.MonkeyPatch, tool: str | None, expected: int | None
) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: tool)
    seen: list[int | None] = []

    class _Cmd(_PhaseReads):
        def kube(self, *args: str, **kwargs: Any) -> _Result:
            if args[-1].startswith("jsonpath="):
                seen.append(kwargs.get("timeout"))
            return super().kube(*args, **kwargs)

    context = SimpleNamespace(logger=_Logger())
    got = wait_for_pods_by_label(_Cmd(["Succeeded"]), "launcher", "bench", 30, context)

    assert got == []
    assert seen == [expected, expected]

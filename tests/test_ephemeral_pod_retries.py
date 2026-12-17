"""A failed image pull must not fail the step: retry with a new pod."""

from __future__ import annotations

from unittest.mock import MagicMock

from llmdbenchmark.smoketests.base import BaseSmoketest
from llmdbenchmark.utilities.endpoint import is_pod_start_failure
from llmdbenchmark.utilities.endpoint import reset_caches_pods
from llmdbenchmark.utilities.endpoint import test_model_serving as run_model_serving

WAIT_TIMEOUT = "error: timed out waiting for the condition"
FORBIDDEN = "Error from server (Forbidden): pods is forbidden"


def _kube_result(
    stdout: str = "",
    stderr: str = "",
    success: bool = True,
    *,
    stuck_pending: bool = False,
):
    result = MagicMock()
    result.stdout = stdout
    result.stderr = stderr
    result.success = success
    result.dry_run = False
    result.command = "kubectl run ..."
    result.exit_code = 0 if success else 1
    result._stuck_pending = stuck_pending
    return result


class _FakeKube:
    """cmd.kube stand-in simulating the detached run -> get -> logs -> delete lifecycle."""

    def __init__(self, run_results, get_result=None):
        self.run_results = list(run_results)
        self.run_calls = 0
        self.delete_calls = 0
        self.get_result = get_result or _kube_result()
        self._current = None

    def __call__(self, *args, check=False):
        if args and args[0] == "run":
            self.run_calls += 1
            self._current = self.run_results.pop(0)
            if not self._current.success and not self._current._stuck_pending:
                return self._current
            return _kube_result()
        if args[:2] == ("get", "pod"):
            if self._current and self._current._stuck_pending:
                return _kube_result(stdout="Pending")
            return _kube_result(stdout="Succeeded")
        if args and args[0] == "get":
            return self.get_result
        if args and args[0] == "logs":
            return self._current
        if args and args[0] == "delete":
            self.delete_calls += 1
            return _kube_result()
        return _kube_result()


def _fake_cmd(run_results) -> tuple[MagicMock, _FakeKube]:
    kube = _FakeKube(run_results)
    cmd = MagicMock()
    cmd.kube = kube
    return cmd, kube


def _fast_clock(monkeypatch):
    now = [0.0]

    def _monotonic():
        return now[0]

    def _sleep(seconds):
        now[0] += max(seconds, 60.0)

    monkeypatch.setattr("llmdbenchmark.utilities.endpoint.time.monotonic", _monotonic)
    monkeypatch.setattr("llmdbenchmark.utilities.endpoint.time.sleep", _sleep)


def test_pod_start_failure_detected():
    assert is_pod_start_failure(WAIT_TIMEOUT)
    assert is_pod_start_failure("timed out waiting for pod smoketest-abc to start")


def test_other_failures_not_detected():
    assert not is_pod_start_failure(FORBIDDEN)
    assert not is_pod_start_failure("")


def test_curl_post_retries_pull_failure(monkeypatch):
    _fast_clock(monkeypatch)
    cmd, kube = _fake_cmd(
        [
            _kube_result(stuck_pending=True),
            _kube_result('{"choices":[{"text":"hi"}]}\n200'),
        ]
    )
    body, err = BaseSmoketest._curl_post(
        cmd, "ns", "http://svc/v1/completions", {"x": 1}, plan_config=None
    )
    assert err is None
    assert kube.run_calls == 2
    assert kube.delete_calls == 2


def test_curl_post_gives_up_after_three_pods(monkeypatch):
    _fast_clock(monkeypatch)
    cmd, kube = _fake_cmd([_kube_result(stuck_pending=True)] * 3)
    _, err = BaseSmoketest._curl_post(
        cmd, "ns", "http://svc/v1/completions", {"x": 1}, plan_config=None
    )
    assert err is not None
    assert kube.run_calls == 3
    assert kube.delete_calls == 3


def test_curl_post_does_not_retry_other_failures():
    cmd, kube = _fake_cmd([_kube_result(stderr=FORBIDDEN, success=False)])
    _, err = BaseSmoketest._curl_post(
        cmd, "ns", "http://svc/v1/completions", {"x": 1}, plan_config=None
    )
    assert "Forbidden" in err
    assert kube.run_calls == 1
    assert kube.delete_calls == 0


def test_model_serving_retries_pull_failure(monkeypatch):
    _fast_clock(monkeypatch)
    cmd, kube = _fake_cmd(
        [
            _kube_result(stuck_pending=True),
            _kube_result('{"data": [{"id": "m"}]}'),
        ]
    )
    error = run_model_serving(
        cmd, "ns", "svc", 80, "m", plan_config=None, max_retries=3, retry_interval=0
    )
    assert error is None
    assert kube.run_calls == 2


def test_model_serving_fails_fast_on_persistent_pull_failure(monkeypatch):
    _fast_clock(monkeypatch)
    cmd, kube = _fake_cmd([_kube_result(stuck_pending=True)] * 3)
    error = run_model_serving(
        cmd, "ns", "svc", 80, "m", plan_config=None, max_retries=12, retry_interval=0
    )
    assert error is not None
    assert kube.run_calls == 3


def test_reset_caches_retries_pull_failure(monkeypatch):
    """reset_caches_required makes any warning fatal, so a transient pull
    failure must not produce one."""
    _fast_clock(monkeypatch)
    kube = _FakeKube(
        [
            _kube_result(stuck_pending=True),
            _kube_result(""),
        ],
        get_result=_kube_result("10.0.0.1"),
    )
    cmd = MagicMock()
    cmd.kube = kube
    warnings = reset_caches_pods(cmd, "ns", "m", 8000)
    assert warnings == []
    assert kube.run_calls == 2


def test_reset_caches_warns_after_three_pods(monkeypatch):
    _fast_clock(monkeypatch)
    kube = _FakeKube(
        [_kube_result(stuck_pending=True)] * 3,
        get_result=_kube_result("10.0.0.1"),
    )
    cmd = MagicMock()
    cmd.kube = kube
    warnings = reset_caches_pods(cmd, "ns", "m", 8000)
    assert len(warnings) == 1
    assert "curl pod failed" in warnings[0]
    assert kube.run_calls == 3

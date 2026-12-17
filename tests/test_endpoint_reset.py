"""Tests for ``reset_caches_pods`` in utilities/endpoint.py.

The helper first runs ``get pods`` to discover serving-pod IPs, then one
batched ephemeral curl pod that POSTs each of /reset_prefix_cache,
/reset_mm_cache, and /reset_encoder_cache to every IP. If vLLM reports a
failed prefix-cache reset, the helper retries up to *max_retries* attempts in
total, launching another curl pod for the failed IPs each time. All failures
are non-fatal -- the helper returns a list of warning strings and never raises.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from llmdbenchmark.utilities.endpoint import (
    reset_caches_pods,
    _CACHE_RESET_ENDPOINTS,
)


def _result(stdout: str = "", success: bool = True, dry_run: bool = False):
    r = MagicMock()
    r.success = success
    r.stdout = stdout
    r.stderr = ""
    r.dry_run = dry_run
    return r


def _cmd(side_effect):
    pending = list(side_effect)

    def _dispatch(*args, check=False):
        if args[:2] == ("get", "pods"):
            return pending.pop(0)
        if args and args[0] == "run":
            nxt = pending[0]
            if nxt.dry_run or not nxt.success:
                return pending.pop(0)
            return _result()
        if args[:2] == ("get", "pod"):
            return _result(stdout="Succeeded")
        if args and args[0] == "logs":
            return pending.pop(0)
        return _result()

    cmd = MagicMock()
    cmd.kube = MagicMock(side_effect=_dispatch)
    return cmd


def _run_calls(cmd) -> list[tuple]:
    return [c.args for c in cmd.kube.call_args_list if c.args and c.args[0] == "run"]


def _prefix_reply(ip: str, ok: bool) -> str:
    # What the curl pod prints for one prefix-cache reset against vLLM >= 0.26:
    # the echoed header, the JSON body, then the HTTP status on its own line.
    body = '{"success":true}' if ok else '{"success":false}'
    return f"== {ip}/reset_prefix_cache?reset_external=true ==\n{body}\n200"


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr("llmdbenchmark.utilities.endpoint.time.sleep", lambda _s: None)


def test_posts_all_endpoints_to_every_pod_ip_in_one_batched_pod():
    # get pods -> two IPs; then the curl pod succeeds with all-2xx statuses.
    # kubectl -o jsonpath={.items[*].status.podIP} prints IPs space-separated.
    list_result = _result(stdout="10.0.0.1 10.0.0.2")
    ok = "\n".join(["== x ==\n\n200"] * (2 * len(_CACHE_RESET_ENDPOINTS)))
    curl_result = _result(stdout=ok)
    cmd = _cmd([list_result, curl_result])

    warns = reset_caches_pods(cmd, "bench", "my-model", 8000, plan_config=None)

    assert warns == []
    # One pod-list call and one detached ephemeral curl pod.
    run_calls = _run_calls(cmd)
    assert len(run_calls) == 1
    # The jsonpath handed to `get pods` must be space-free -- cmd.kube joins
    # argv with spaces into a shell string, so a spaced `{range ...}` template
    # would be word-split and mis-read by kubectl as a positional pod name.
    list_args = cmd.kube.call_args_list[0].args
    jsonpath = next(a for a in list_args if str(a).startswith("jsonpath="))
    assert " " not in jsonpath
    curl_args = run_calls[0]
    assert curl_args[0] == "run"
    assert "--attach" not in curl_args
    assert "--rm" not in curl_args
    joined = " ".join(str(a) for a in curl_args)
    # Both IPs and all three cache endpoints appear in the single command.
    assert "10.0.0.1" in joined
    assert "10.0.0.2" in joined
    assert ":8000$ep" in joined
    for ep in _CACHE_RESET_ENDPOINTS:
        assert ep in joined
    assert "/reset_prefix_cache" in joined
    assert "/reset_mm_cache" in joined
    assert "/reset_encoder_cache" in joined


def test_empty_model_label_warns_and_makes_no_calls():
    cmd = _cmd([])  # no kube results should be consumed
    warns = reset_caches_pods(cmd, "bench", "", 8000)
    assert len(warns) == 1
    assert "no model label" in warns[0].lower()
    cmd.kube.assert_not_called()


def test_no_pods_found_warns_and_skips_curl():
    cmd = _cmd([_result(stdout="\n")])  # list returns nothing usable
    warns = reset_caches_pods(cmd, "bench", "my-model", 8000)
    assert len(warns) == 1
    assert "no running vllm pods" in warns[0].lower()
    # Only the list call happened; no curl pod.
    assert cmd.kube.call_count == 1


def test_404_status_is_warned_not_raised():
    list_result = _result(stdout="10.0.0.1\n")
    # One endpoint 404s (dev mode off), others would too -- surface a warning.
    curl_result = _result(stdout="== a ==\n\n404\n== b ==\n\n404\n== c ==\n\n404")
    cmd = _cmd([list_result, curl_result])

    warns = reset_caches_pods(cmd, "bench", "my-model", 8000)

    assert len(warns) == 1
    assert "404" in warns[0]
    assert "VLLM_SERVER_DEV_MODE" in warns[0]


def test_list_failure_is_non_fatal():
    cmd = _cmd([_result(success=False)])
    warns = reset_caches_pods(cmd, "bench", "my-model", 8000)
    assert len(warns) == 1
    assert "failed to list" in warns[0].lower()
    assert cmd.kube.call_count == 1


def test_dry_run_list_short_circuits_clean():
    cmd = _cmd([_result(dry_run=True)])
    warns = reset_caches_pods(cmd, "bench", "my-model", 8000)
    assert warns == []
    assert cmd.kube.call_count == 1


def test_logger_receives_warnings():
    logger = MagicMock()
    cmd = _cmd([_result(stdout="\n")])
    reset_caches_pods(cmd, "bench", "my-model", 8000, logger=logger)
    assert logger.log_warning.called


def test_prefix_reset_requests_external_tiers():
    # Connector-managed tiers (CPU offload) are only cleared when vLLM is
    # asked with reset_external=true. The mm and encoder endpoints take no
    # such parameter.
    list_result = _result(stdout="10.0.0.1")
    curl_result = _result(stdout=_prefix_reply("10.0.0.1", ok=True))
    cmd = _cmd([list_result, curl_result])

    reset_caches_pods(cmd, "bench", "my-model", 8000)

    joined = " ".join(str(a) for a in cmd.kube.call_args_list[1].args)
    assert "/reset_prefix_cache?reset_external=true" in joined
    assert "/reset_mm_cache?" not in joined
    assert "/reset_encoder_cache?" not in joined


def test_prefix_reset_success_body_does_not_retry(no_sleep):
    list_result = _result(stdout="10.0.0.1")
    curl_result = _result(stdout=_prefix_reply("10.0.0.1", ok=True))
    cmd = _cmd([list_result, curl_result])

    warns = reset_caches_pods(
        cmd, "bench", "my-model", 8000, max_retries=3, retry_interval=0
    )

    assert warns == []
    assert len(_run_calls(cmd)) == 1  # one curl pod


def test_prefix_reset_failure_is_retried_then_warned(no_sleep):
    # vLLM >= 0.26 answers a failed prefix reset with HTTP 200 and
    # {"success":false} while blocks are still held, e.g. by in-flight
    # KV offload transfers, so a 200 alone does not mean the cache is cold.
    list_result = _result(stdout="10.0.0.1")
    first = _result(stdout=_prefix_reply("10.0.0.1", ok=False))
    second = _result(stdout=_prefix_reply("10.0.0.1", ok=False))
    third = _result(stdout=_prefix_reply("10.0.0.1", ok=False))
    cmd = _cmd([list_result, first, second, third])
    logger = MagicMock()

    warns = reset_caches_pods(
        cmd, "bench", "my-model", 8000, logger=logger, max_retries=3, retry_interval=0
    )

    assert len(_run_calls(cmd)) == 3  # three curl-pod attempts
    assert len(warns) == 1
    assert "10.0.0.1" in warns[0]
    assert "reset_prefix_cache" in warns[0]
    # Each wait is announced, so a run log explains the pause.
    retry_logs = [
        c.args[0] for c in logger.log_info.call_args_list if "retrying in" in c.args[0]
    ]
    assert len(retry_logs) == 2
    assert "attempt 2/3" in retry_logs[0] and "attempt 3/3" in retry_logs[1]


def test_prefix_reset_failure_recovers_on_retry(no_sleep):
    list_result = _result(stdout="10.0.0.1")
    first = _result(stdout=_prefix_reply("10.0.0.1", ok=False))
    second = _result(stdout=_prefix_reply("10.0.0.1", ok=True))
    cmd = _cmd([list_result, first, second])

    warns = reset_caches_pods(
        cmd, "bench", "my-model", 8000, max_retries=3, retry_interval=0
    )

    assert warns == []
    assert len(_run_calls(cmd)) == 2  # two curl-pod attempts


def test_only_refusing_pods_are_retried(no_sleep):
    list_result = _result(stdout="10.0.0.1 10.0.0.2")
    first = _result(
        stdout=_prefix_reply("10.0.0.1", ok=False)
        + "\n"
        + _prefix_reply("10.0.0.2", ok=True)
    )
    second = _result(stdout=_prefix_reply("10.0.0.1", ok=True))
    cmd = _cmd([list_result, first, second])

    warns = reset_caches_pods(
        cmd, "bench", "my-model", 8000, max_retries=3, retry_interval=0
    )

    assert warns == []
    run_calls = _run_calls(cmd)
    assert len(run_calls) == 2
    retry_cmd = " ".join(str(a) for a in run_calls[1])
    assert "for ip in 10.0.0.1;" in retry_cmd
    assert "10.0.0.2" not in retry_cmd
    assert "/reset_mm_cache" not in retry_cmd
    assert "/reset_encoder_cache" not in retry_cmd

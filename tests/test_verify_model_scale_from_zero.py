"""verify_model wakes a stack that can scale to zero, and lets a successful
wake request stand in for the /v1/models probe."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from llmdbenchmark.run.steps import step_04_verify_model as step
from llmdbenchmark.smoketests.autoscaling import ScaleTarget
from llmdbenchmark.smoketests import base
from llmdbenchmark.smoketests.base import BaseSmoketest

PLAN = {"kustomize": {"guideName": "fast-model-actuation/fast-model-actuation-keda"}}
URL = "http://fast-model-actuation-keda-epp:80"


def _target(replicas, min_replicas=0):
    return ScaleTarget(
        kind="Deployment",
        name="fma-requester",
        autoscaler="keda",
        owner="scaledobject/q",
        min_replicas=min_replicas,
        max_replicas=2,
        current_replicas=replicas,
        pod_labels={"llm-d.ai/guide": "fast-model-actuation-keda"},
    )


def _wake(monkeypatch, replicas, min_replicas=0, response=("", None)):
    """*response*: one curl result, or one per attempt."""
    calls = []
    responses = response if isinstance(response, list) else [response] * 2
    monkeypatch.setattr(
        base,
        "discover_scale_targets",
        lambda *a: {"t": _target(replicas, min_replicas)},
    )
    monkeypatch.setattr(
        BaseSmoketest,
        "_curl_post",
        staticmethod(lambda *a: calls.append(a) or responses[len(calls) - 1]),
    )
    context = MagicMock(deployed_methods=["kustomize"], namespace="ns")
    verified = step.VerifyModelStep._wake_from_zero(
        MagicMock(), context, PLAN, "ns", URL, "m"
    )
    return calls, verified


def _completion(model="m"):
    return json.dumps({"model": model, "choices": [{"text": " hi"}]})


# At 1 replica KEDA may still drop to 0 before the probe.
@pytest.mark.parametrize("replicas", [0, 1])
def test_stack_that_can_scale_to_zero_sends_inference_request(monkeypatch, replicas):
    calls, _ = _wake(monkeypatch, replicas)
    assert len(calls) == 1
    assert calls[0][2] == f"{URL}/v1/completions"


def test_autoscaler_that_cannot_reach_zero_sends_nothing(monkeypatch):
    assert _wake(monkeypatch, 1, min_replicas=1) == ([], False)


def test_completion_naming_the_model_verifies_it(monkeypatch):
    _, verified = _wake(monkeypatch, 1, response=(_completion(), None))
    assert verified is True


@pytest.mark.parametrize(
    "response",
    [
        ("", "Curl POST returned HTTP 503"),  # request failed
        (_completion(model="other"), None),  # another model answered
        ("<html>502</html>", None),  # not JSON
    ],
)
def test_unverified_wake_falls_back_to_probe(monkeypatch, response):
    _, verified = _wake(monkeypatch, 1, response=response)
    assert verified is False


FAILED = ("", "Curl POST returned HTTP 503")


@pytest.mark.parametrize(
    "replicas, calls_made, verified", [(1, 2, True), (0, 1, False)]
)
def test_failed_wake_is_retried_only_when_stack_was_up(
    monkeypatch, replicas, calls_made, verified
):
    calls, ok = _wake(monkeypatch, replicas, response=[FAILED, (_completion(), None)])
    assert (len(calls), ok) == (calls_made, verified)


@pytest.mark.parametrize("verified", [True, False])
def test_probe_runs_only_when_wake_did_not_verify(monkeypatch, verified):
    probes, accounts = [], []
    monkeypatch.setattr(
        step.VerifyModelStep, "_load_stack_config", lambda self, path: PLAN
    )
    monkeypatch.setattr(
        step.VerifyModelStep, "_wake_from_zero", staticmethod(lambda *a: verified)
    )
    monkeypatch.setattr(step, "test_model_serving", lambda *a, **k: probes.append(a))
    monkeypatch.setattr(
        step, "ensure_service_account", lambda *a, **k: accounts.append(k)
    )
    monkeypatch.setattr(step, "cleanup_ephemeral_pods", lambda *a: None)
    context = MagicMock(
        model_name="m",
        deployed_endpoints={"stack": URL},
        endpoint_url=None,
        dry_run=False,
    )
    result = step.VerifyModelStep().execute(context, Path("stack"))
    assert result.success
    assert len(probes) == (0 if verified else 1)
    assert accounts == ([{"with_rbac": True}] if verified else [])

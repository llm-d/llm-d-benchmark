"""inference-perf waits only for a reachable endpoint on a scale-to-zero stack."""

from unittest.mock import MagicMock

import pytest
import yaml

from llmdbenchmark.run.steps.step_05_render_profiles import RenderProfilesStep
from llmdbenchmark.smoketests.base import BaseSmoketest

SERVER = {"type": "vllm", "model_name": "m", "base_url": "http://epp:80"}


def _server(tmp_path, server):
    dest = tmp_path / "p.yaml"
    dest.write_text(yaml.safe_dump({"server": server}), encoding="utf-8")
    RenderProfilesStep._wait_for_reachable(dest, MagicMock())
    return yaml.safe_load(dest.read_text(encoding="utf-8"))["server"]


@pytest.mark.parametrize(
    "server, expected",
    [
        (SERVER, "reachable"),
        ({**SERVER, "wait_for": "ready"}, "ready"),  # kept
        ({"type": "vllm", "base_url": "http://epp:80"}, None),  # no model_name
    ],
)
def test_wait_for(tmp_path, server, expected):
    assert _server(tmp_path, server).get("wait_for") == expected


@pytest.mark.parametrize(
    "harness, methods, targets, expected",
    [
        ("inference-perf", ["kustomize"], ["t"], True),
        ("inference-perf", ["kustomize"], [], False),
        ("guidellm", ["kustomize"], ["t"], False),
        ("inference-perf", ["nok8s"], ["t"], False),
    ],
)
def test_only_inference_perf_on_scale_to_zero_stack(
    monkeypatch, harness, methods, targets, expected
):
    monkeypatch.setattr(BaseSmoketest, "_can_scale_to_zero_targets", lambda *a: targets)
    context = MagicMock(namespace="ns", deployed_methods=methods)
    assert RenderProfilesStep._can_scale_to_zero(context, harness, {}) is expected

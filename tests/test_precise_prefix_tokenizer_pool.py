"""Tests for the tokenizer pool of the precise-prefix-cache-routing scenario.

The router's token-producer sends every prompt to a `vllm launch render` pool.
Without the pool, requests still succeed and only the precise prefix match is
lost, so the scenario and the smoketest are the places that can notice.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
import yaml

# Stub planner so we can import the smoketest modules.
if "planner" not in sys.modules:
    planner_stub = types.ModuleType("planner")
    capacity_stub = types.ModuleType("planner.capacity_planner")
    capacity_stub.__getattr__ = lambda name: lambda *a, **kw: None  # type: ignore[attr-defined]
    planner_stub.__file__ = capacity_stub.__file__ = "<planner stub>"
    sys.modules["planner"] = planner_stub
    sys.modules["planner.capacity_planner"] = capacity_stub

from llmdbenchmark.experiment.bands import find_endpoint_picker_config
from llmdbenchmark.parser.render_plans import RenderPlans
from llmdbenchmark.smoketests.validators import precise_prefix_cache_aware as module

_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def stack(tmp_path_factory) -> Path:
    """The rendered stack directory of the scenario."""
    out = tmp_path_factory.mktemp("plan")
    result = RenderPlans(
        template_dir=_REPO / "config/templates/jinja",
        defaults_file=_REPO / "config/templates/values/defaults.yaml",
        scenarios_file=_REPO
        / "config/scenarios/guides/precise-prefix-cache-routing.yaml",
        output_dir=out,
        logger=MagicMock(),
    ).eval()
    assert not result.has_errors, result.to_dict()
    return out / "precise-prefix-cache-routing"


@pytest.fixture(scope="module")
def config(stack: Path) -> dict:
    return yaml.safe_load((stack / "config.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def pool(stack: Path) -> dict:
    """The scenario's extra objects by kind, as the modelservice chart gets them."""
    values = yaml.safe_load((stack / "13_ms-values.yaml").read_text(encoding="utf-8"))
    return {obj["kind"]: obj for obj in values["extraObjects"]}


def _token_producer(config: dict) -> dict:
    picker = find_endpoint_picker_config(config)
    return next(p for p in picker["plugins"] if p["type"] == "token-producer")


def test_token_producer_url_reaches_the_pool(config, pool):
    url = urlsplit(_token_producer(config)["parameters"]["vllm"]["url"])
    service, deployment = pool["Service"], pool["Deployment"]

    assert url.hostname == service["metadata"]["name"]
    (port,) = service["spec"]["ports"]
    assert url.port == port["port"]

    pod = deployment["spec"]["template"]
    assert service["spec"]["selector"].items() <= pod["metadata"]["labels"].items()
    (container,) = pod["spec"]["containers"]
    named = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert f"--port={named[port['targetPort']]}" in container["args"]


def test_pool_renders_the_model_that_the_router_asks_for(config, pool):
    (container,) = pool["Deployment"]["spec"]["template"]["spec"]["containers"]

    model = _token_producer(config)["parameters"]["modelName"]
    assert f"--served-model-name={model}" in container["args"]
    assert container["image"].endswith(f":{config['images']['vllmOpenai']['tag']}")


def test_pool_pods_get_no_inference_requests(config, pool):
    labels = pool["Deployment"]["spec"]["template"]["metadata"]["labels"]

    selector = config["router"]["modelServers"]["matchLabels"]
    assert selector and not selector.items() <= labels.items()


class TestSmoketestCheck:
    @pytest.fixture
    def check(self, monkeypatch, config):
        """Run the check against canned replies; returns its result and the calls."""
        monkeypatch.setattr(module.time, "sleep", lambda _: None)

        def run(*replies):
            calls, pending = [], list(replies)

            def curl_post(cmd, namespace, url, payload, plan_config, timeout_seconds):
                calls.append((url, payload["model"]))
                return pending.pop(0) if len(pending) > 1 else pending[0]

            validator = module.PrecisePrefixCacheAwareValidator()
            monkeypatch.setattr(validator, "_curl_post", curl_post)
            return validator._check_tokenizer_pool(MagicMock(), "ns", config), calls

        return run

    def test_passes_when_the_pool_returns_token_ids(self, check, config):
        result, calls = check((json.dumps([{"token_ids": [1, 2, 3]}]), None))

        assert result.passed, result.message
        assert "3 tokens" in result.message
        assert calls == [
            (
                "http://precise-prefix-cache-routing-tokenizer:8000/v1/completions/render",
                config["model"]["name"],
            )
        ]

    def test_waits_for_a_pool_that_is_still_starting(self, check):
        result, calls = check(
            ("", "connection refused"), (json.dumps([{"token_ids": [1]}]), None)
        )

        assert result.passed, result.message
        assert len(calls) == 2

    @pytest.mark.parametrize(
        "reply",
        [
            pytest.param(("", "could not resolve host"), id="no_service"),
            pytest.param(("", None), id="empty_body"),
            pytest.param((json.dumps({"object": "list"}), None), id="other_json"),
            pytest.param((json.dumps([{"token_ids": []}]), None), id="no_tokens"),
        ],
    )
    def test_fails_without_token_ids(self, check, reply):
        result, _ = check(reply)

        assert not result.passed
        assert "without token IDs" in result.message

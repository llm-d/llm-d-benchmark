"""Inspect the pod arguments sent to kubectl without starting a cluster."""

from unittest.mock import Mock

import pytest
import yaml

from llmdbenchmark.executor.command import CommandResult
from llmdbenchmark.run.steps.step_04_verify_model import VerifyModelStep
from llmdbenchmark.smoketests.base import BaseSmoketest


@pytest.fixture
def cmd():
    executor = Mock()
    executor.kube.return_value = CommandResult(command="", exit_code=0, dry_run=True)
    return executor


@pytest.mark.parametrize(
    ("plan", "image", "policy"),
    [
        ({}, "quay.io/fedora/fedora:45", "IfNotPresent"),
        (
            {"images": {"curl": {"repository": "mirror.test:5000/curl", "tag": "2"}}},
            "mirror.test:5000/curl:2",
            "IfNotPresent",
        ),
    ],
)
def test_verify_model_pod_image(cmd, plan, image, policy, tmp_path):
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(plan))
    context = Mock(
        model_name="model",
        deployed_endpoints={tmp_path.name: "http://host:80"},
        namespace="ns",
        harness_namespace="ns",
        harness_service_account=None,
        dry_run=True,
    )
    context.require_cmd.return_value = cmd
    assert VerifyModelStep().execute(context, tmp_path).success
    args = cmd.kube.call_args.args
    assert args[0] == "run"
    assert f"--image={image}" in args
    assert f"--image-pull-policy={policy}" in args


def test_smoketest_pod_prefers_digest(cmd):
    digest = "sha256:" + "a" * 64
    plan = {
        "images": {
            "curl": {
                "repository": "mirror.test/curl",
                "tag": "ignored",
                "digest": digest,
                "pullPolicy": "Never",
            }
        }
    }
    BaseSmoketest._curl_post(cmd, "ns", "http://host", {}, plan)
    args = cmd.kube.call_args.args
    assert args[0] == "run"
    assert f"--image=mirror.test/curl@{digest}" in args
    assert "--image-pull-policy=Never" in args

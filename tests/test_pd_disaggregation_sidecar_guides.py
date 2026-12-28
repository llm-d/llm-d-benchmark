"""Tests for pd-disaggregation/sidecar and pd-disaggregation/coord guide helpers."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from llmdbenchmark.kustomize.guides import (
    guide_label_name,
    is_pd_disaggregation_guide,
    resolve_guide_dir,
)
from llmdbenchmark.kustomize.variable_resolver import GuideVariableResolver
from llmdbenchmark.smoketests.base import BaseSmoketest, guide_role_selector
from llmdbenchmark.teardown.steps.step_05_kustomize_teardown import (
    KustomizeTeardownStep,
)
from llmdbenchmark.update.runner import _workload_probe

SCENARIOS = Path(__file__).resolve().parents[1] / "config" / "scenarios" / "guides"

# guideName -> the llm-d.ai/guide label its pods carry.
GUIDE_LABELS = [
    ("pd-disaggregation", "pd-disaggregation"),
    ("pd-disaggregation/sidecar", "pd-disaggregation"),
    ("pd-disaggregation/coord", "pd-disaggregation-coordinator"),
    ("multimodal-serving/e-disaggregation", "e-disaggregation"),
]


def test_guide_label_name_maps_pd_disaggregation_subguides() -> None:
    assert guide_label_name("pd-disaggregation") == "pd-disaggregation"
    assert guide_label_name("pd-disaggregation/sidecar") == "pd-disaggregation"
    assert (
        guide_label_name("pd-disaggregation/coord") == "pd-disaggregation-coordinator"
    )
    assert guide_label_name("multimodal-serving/e-disaggregation") == "e-disaggregation"


def test_is_pd_disaggregation_guide() -> None:
    assert is_pd_disaggregation_guide("pd-disaggregation")
    assert is_pd_disaggregation_guide("pd-disaggregation/sidecar")
    assert is_pd_disaggregation_guide("pd-disaggregation/coord")
    assert is_pd_disaggregation_guide("pd-disaggregation-coordinator")
    assert not is_pd_disaggregation_guide("optimized-baseline")


def test_resolve_guide_dir_handles_pre_and_post_split(tmp_path: Path) -> None:
    # Post-split checkout: guides/pd-disaggregation/ is a landing page (no guide.yaml),
    # while guides/pd-disaggregation/sidecar/ holds the runnable guide.
    post = tmp_path / "post"
    sidecar = post / "guides" / "pd-disaggregation" / "sidecar"
    sidecar.mkdir(parents=True)
    (post / "guides" / "pd-disaggregation" / "README.md").write_text("# Overview\n")
    (sidecar / "README.md").write_text("# Sidecar\n")
    (sidecar / "guide.yaml").write_text("name: pd-disaggregation\n")

    assert resolve_guide_dir(post, "pd-disaggregation") == (
        sidecar,
        "pd-disaggregation/sidecar",
    )
    assert resolve_guide_dir(post, "pd-disaggregation/sidecar") == (
        sidecar,
        "pd-disaggregation/sidecar",
    )

    # Pre-split checkout: guides/pd-disaggregation/ holds guide.yaml + README.md directly.
    pre = tmp_path / "pre"
    root = pre / "guides" / "pd-disaggregation"
    root.mkdir(parents=True)
    (root / "README.md").write_text("# PD\n")
    (root / "guide.yaml").write_text("name: pd-disaggregation\n")

    assert resolve_guide_dir(pre, "pd-disaggregation") == (root, "pd-disaggregation")
    assert resolve_guide_dir(pre, "pd-disaggregation/sidecar") == (
        root,
        "pd-disaggregation",
    )


def test_pre_split_resolver_uses_effective_guide_name(tmp_path: Path) -> None:
    pre = tmp_path / "pre"
    root = pre / "guides" / "pd-disaggregation"
    root.mkdir(parents=True)
    (root / "README.md").write_text("# PD\n")
    (root / "guide.yaml").write_text("name: pd-disaggregation\n")

    _, effective_guide_name = resolve_guide_dir(pre, "pd-disaggregation/sidecar")
    resolver = GuideVariableResolver(
        guide_name=effective_guide_name,
        namespace="test-ns",
        gaie_version="v1.6.1",
        repo_path=str(pre),
    )
    assert resolver.variables["GUIDE_NAME"] == "pd-disaggregation"
    assert (
        resolver.resolve("guides/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml")
        == f"{pre.resolve()}/guides/pd-disaggregation/router/"
        "pd-disaggregation.values.yaml"
    )


def test_fallback_teardown_uses_guide_label_name() -> None:
    step = KustomizeTeardownStep()
    cmd = MagicMock()
    context = MagicMock()

    step._fallback_teardown(cmd, context, "test-ns", "pd-disaggregation/sidecar")
    cmd.helm.assert_called_once_with(
        "uninstall", "pd-disaggregation", "-n", "test-ns", check=False
    )

    cmd.reset_mock()
    step._fallback_teardown(cmd, context, "test-ns", "pd-disaggregation/coord")
    cmd.helm.assert_called_once_with(
        "uninstall", "pd-disaggregation-coordinator", "-n", "test-ns", check=False
    )


@pytest.mark.parametrize(("guide_name", "label"), GUIDE_LABELS)
def test_pod_selectors_use_the_guide_label(guide_name: str, label: str) -> None:
    selector = f"llm-d.ai/guide={label}"

    assert guide_role_selector(guide_name, None) == selector
    assert guide_role_selector(guide_name, "prefill") == (
        f"{selector},llm-d.ai/role=prefill"
    )
    assert guide_role_selector(guide_name, "decode").startswith(f"{selector},")

    context = SimpleNamespace(deployed_methods=["kustomize"])
    config = {"kustomize": {"guideName": guide_name}}
    assert BaseSmoketest._stack_pod_selector(config, context) == selector

    assert _workload_probe({"kustomize"}, {"kustomize_guide": guide_name}) == [
        "pods",
        "-l",
        selector,
    ]


def test_sidecar_scenario_matches_pd_disaggregation() -> None:
    """The two scenarios differ only in guideName, so neither drifts alone."""
    base = yaml.safe_load((SCENARIOS / "pd-disaggregation.yaml").read_text())
    sidecar = yaml.safe_load((SCENARIOS / "pd-disaggregation-sidecar.yaml").read_text())

    assert sidecar["scenario"][0]["kustomize"].pop("guideName") == (
        "pd-disaggregation/sidecar"
    )
    assert base["scenario"][0]["kustomize"].pop("guideName") == "pd-disaggregation"
    assert sidecar == base

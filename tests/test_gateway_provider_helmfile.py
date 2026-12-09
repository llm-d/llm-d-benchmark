"""Tests for the gateway provider helmfile template."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import yaml

from llmdbenchmark.parser.render_plans import RenderPlans


def _render(values: dict[str, Any]) -> str:
    template_path = (
        Path(__file__).resolve().parent.parent
        / "config"
        / "templates"
        / "jinja"
        / "09_helmfile-gateway-provider.yaml.j2"
    )
    renderer = RenderPlans.__new__(RenderPlans)
    renderer.logger = MagicMock()
    renderer._jinja_env = None
    return renderer._render_template(template_path.read_text(encoding="utf-8"), values)


def _istio_values() -> dict[str, Any]:
    return {
        "standalone": {"enabled": False},
        "kustomize": {"enabled": False},
        "gateway": {"className": "istio", "providerNamespace": "istio-system"},
        "helmRepositories": {"istio": {}},
        "chartVersions": {"istioBase": "1.30.6", "istiod": "1.30.6"},
    }


def _agentgateway_values() -> dict[str, Any]:
    return {
        "standalone": {"enabled": False},
        "kustomize": {"enabled": False},
        "gateway": {
            "className": "agentgateway",
            "providerNamespace": "istio-system",
        },
        "gatewayProviders": {
            "agentgateway": {
                "namespace": "agentgateway-system",
                "helmRepository": "oci://cr.agentgateway.dev/charts/",
            }
        },
        "chartVersions": {"agentgateway": "0.9.0"},
    }


def test_istio_renders_empty_because_step_02_uses_istioctl() -> None:
    """Istio is installed by step 02 with ``istioctl``, not through helmfile.

    Istio's Google-hosted chart repo and its gcr.io / *.pkg.dev mirrors answer
    anonymous requests with 403, so the chart-based install cannot work. The
    step consumer treats an empty rendered helmfile as "nothing to install".
    """
    rendered = _render(_istio_values())

    assert yaml.safe_load(rendered) is None
    assert "istio-release.storage.googleapis.com" not in rendered
    assert "repositories:" not in rendered


def test_agentgateway_still_installs_via_helmfile() -> None:
    """The OCI-based agentgateway provider is unaffected by the istio change."""
    document = yaml.safe_load(_render(_agentgateway_values()))
    releases = {release["name"]: release for release in document["releases"]}

    assert set(releases) == {"agentgateway-crds", "agentgateway"}
    assert (
        releases["agentgateway"]["chart"]
        == "oci://cr.agentgateway.dev/charts/agentgateway"
    )
    assert releases["agentgateway-crds"]["version"] == "0.9.0"
    assert releases["agentgateway"]["version"] == "0.9.0"


def test_agentgateway_default_version_is_used_for_both_charts() -> None:
    defaults_path = (
        Path(__file__).resolve().parent.parent
        / "config"
        / "templates"
        / "values"
        / "defaults.yaml"
    )
    defaults = yaml.safe_load(defaults_path.read_text(encoding="utf-8"))
    values = _agentgateway_values()
    values["chartVersions"] = defaults["chartVersions"]

    document = yaml.safe_load(_render(values))
    releases = {release["name"]: release for release in document["releases"]}
    for name in ("agentgateway-crds", "agentgateway"):
        assert releases[name]["version"] == defaults["chartVersions"]["agentgateway"]

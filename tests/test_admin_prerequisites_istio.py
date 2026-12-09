"""Tests for the istioctl-based Istio install in admin prerequisites.

Istio's Google-hosted Helm endpoints (the
``istio-release.storage.googleapis.com`` chart repo and the ``gcr.io`` /
``*.pkg.dev`` mirrors in the ``istio-release`` project) answer anonymous
requests with 403, so step 02 installs Istio from the GitHub release archive
with ``istioctl`` -- the path llm-d/llm-d documents.
"""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

_STEP_PATH = (
    Path(__file__).resolve().parent.parent
    / "llmdbenchmark"
    / "standup"
    / "steps"
    / "step_02_admin_prerequisites.py"
)
_spec = importlib.util.spec_from_file_location(
    "step_02_admin_prerequisites_istio_isolated", _STEP_PATH
)
_module = importlib.util.module_from_spec(_spec)
sys.modules["step_02_admin_prerequisites_istio_isolated"] = _module
_spec.loader.exec_module(_module)
AdminPrerequisitesStep = _module.AdminPrerequisitesStep


@dataclass
class _Result:
    success: bool = True
    stdout: str = ""
    stderr: str = ""


@dataclass
class _Cmd:
    """Command executor double; ``istioctl_on_path`` toggles the download."""

    istioctl_on_path: bool = False
    executed: list[str] = field(default_factory=list)
    logger: MagicMock = field(default_factory=MagicMock)
    kubeconfig: str = "/tmp/ctx.ctx"
    kube_context: str = ""

    def execute(self, cmd: str, **_: Any) -> _Result:
        self.executed.append(cmd)
        if cmd == "command -v istioctl":
            if self.istioctl_on_path:
                return _Result(stdout="/usr/local/bin/istioctl\n")
            return _Result(success=False)
        return _Result()


def _plan_config() -> dict[str, Any]:
    return {
        "gateway": {"className": "istio", "providerNamespace": "istio-system"},
        "gatewayProviders": {
            "istio": {
                "namespace": "istio-system",
                "releaseBaseUrl": ("https://github.com/istio/istio/releases/download"),
            }
        },
        "chartVersions": {"istioBase": "1.30.6", "istiod": "1.30.6"},
    }


def _context(tmp_path: Path) -> MagicMock:
    context = MagicMock()
    context.workspace = tmp_path
    return context


def test_install_uses_istioctl_already_on_path(tmp_path: Path) -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _Cmd(istioctl_on_path=True)
    errors: list[str] = []

    step._install_istio(cmd, _context(tmp_path), _plan_config(), errors)

    assert errors == []
    install = [c for c in cmd.executed if " install " in c]
    assert len(install) == 1
    assert install[0].startswith("/usr/local/bin/istioctl install -y")
    # No chart repo is consulted anywhere in the install.
    assert not any("storage.googleapis.com" in c for c in cmd.executed)
    assert not any("helm" in c for c in cmd.executed)


def test_install_downloads_the_release_archive_when_absent(tmp_path: Path) -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _Cmd(istioctl_on_path=False)
    errors: list[str] = []

    step._install_istio(cmd, _context(tmp_path), _plan_config(), errors)

    assert errors == []
    fetch = [c for c in cmd.executed if "curl" in c]
    assert len(fetch) == 1
    assert (
        "https://github.com/istio/istio/releases/download/1.30.6/"
        "istio-1.30.6-linux-amd64.tar.gz" in fetch[0]
    )
    install = [c for c in cmd.executed if " install " in c]
    assert str(tmp_path / "istio" / "istio-1.30.6" / "bin" / "istioctl") in install[0]


def test_install_carries_over_the_chart_values(tmp_path: Path) -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _Cmd(istioctl_on_path=True)

    step._install_istio(cmd, _context(tmp_path), _plan_config(), [])

    install = next(c for c in cmd.executed if " install " in c)
    for expected in (
        "values.pilot.env.ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true",
        "meshConfig.defaultConfig.proxyMetadata."
        "ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true",
        "values.global.hub=docker.io/istio",
        "values.global.tag=1.30.6",
        "values.global.istioNamespace=istio-system",
        "--kubeconfig /tmp/ctx.ctx",
    ):
        assert expected in install


def test_missing_version_is_an_error(tmp_path: Path) -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _Cmd(istioctl_on_path=True)
    config = _plan_config()
    config["chartVersions"]["istiod"] = ""
    errors: list[str] = []

    step._install_istio(cmd, _context(tmp_path), config, errors)

    assert errors == ["Cannot install Istio: chartVersions.istiod is unset"]
    assert not any(" install " in c for c in cmd.executed)


@dataclass
class _HelmCmd:
    """Records helm invocations so repo add/update can be asserted."""

    fail_repos: tuple[str, ...] = ()
    calls: list[tuple[str, ...]] = field(default_factory=list)
    logger: MagicMock = field(default_factory=MagicMock)

    def helm(self, *args: str, **_: Any) -> _Result:
        self.calls.append(args)
        if len(args) >= 3 and args[0] == "repo" and args[1] == "add":
            if args[2] in self.fail_repos:
                return _Result(success=False, stderr=f"boom: {args[2]}")
        return _Result()


def _repo_config(gateway_class: str = "epponly") -> dict[str, Any]:
    return {
        "gateway": {"className": gateway_class},
        "helmRepositories": {
            "istio": {"url": "https://istio-release.storage.googleapis.com/charts"},
            "llmDModelservice": {
                "url": "https://llm-d-incubation.github.io/llm-d-modelservice/"
            },
            "agentgateway": {
                "name": "agentgateway",
                "url": "oci://cr.agentgateway.dev/charts/",
            },
            "metadataOnly": {"sourceRepo": "https://example.invalid/src"},
        },
    }


def _update_calls(cmd: _HelmCmd) -> list[tuple[str, ...]]:
    return [c for c in cmd.calls if c[:2] == ("repo", "update")]


def test_repo_update_is_scoped_to_the_repos_this_standup_added() -> None:
    """A bare `helm repo update` refreshes every repo in the caller's config.

    One unreachable entry -- such as a stale `istio` repo pointing at the
    Google-hosted charts, which now answers 403 -- then fails the whole
    standup even for scenarios that never use it.
    """
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _HelmCmd()
    errors: list[str] = []

    step._add_helm_repos(cmd, _repo_config(), errors)

    assert errors == []
    assert _update_calls(cmd) == [("repo", "update", "llmDModelservice")]
    # istio is skipped for epponly, agentgateway is OCI, metadataOnly has no url
    added = [c[2] for c in cmd.calls if c[:2] == ("repo", "add")]
    assert added == ["llmDModelservice"]


def test_repo_update_includes_istio_only_when_istio_is_the_gateway() -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _HelmCmd()

    step._add_helm_repos(cmd, _repo_config(gateway_class="istio"), [])

    assert _update_calls(cmd) == [("repo", "update", "istio", "llmDModelservice")]


def test_a_failed_repo_add_is_left_out_of_the_update() -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _HelmCmd(fail_repos=("llmDModelservice",))
    errors: list[str] = []

    step._add_helm_repos(cmd, _repo_config(), errors)

    assert errors == [
        "Failed to add helm repo llmDModelservice: boom: llmDModelservice"
    ]
    assert _update_calls(cmd) == []


def test_no_update_when_every_repo_is_oci_or_metadata_only() -> None:
    step = AdminPrerequisitesStep.__new__(AdminPrerequisitesStep)
    cmd = _HelmCmd()
    config = _repo_config()
    del config["helmRepositories"]["llmDModelservice"]

    step._add_helm_repos(cmd, config, [])

    assert _update_calls(cmd) == []

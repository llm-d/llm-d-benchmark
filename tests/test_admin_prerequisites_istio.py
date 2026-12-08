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

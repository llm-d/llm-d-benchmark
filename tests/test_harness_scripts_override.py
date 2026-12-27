"""The scripts ConfigMap overrides the image's harness scripts, also as non-root.

The pod command and the nok8s entry script copy ``/workspace/harnesses`` over
the image's ``/usr/local/bin``. A user that cannot write there (OpenShift's
random UID) used to get "Permission denied" from ``cp`` and run the image's
scripts. These tests run the real staging commands and the real launcher
against a fake image directory, with the absolute paths swapped for temporary
ones.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from llmdbenchmark.run.steps.step_06_create_profile_configmap import (
    HARNESS_LAUNCHER,
    CreateProfileConfigmapStep,
)
from llmdbenchmark.run.steps.step_07_deploy_harness import (
    HARNESS_SCRIPTS_STAGING,
    DeployHarnessStep,
)

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "config" / "templates" / "jinja" / "20_harness_pod.yaml.j2"
LAUNCHER = REPO / HARNESS_LAUNCHER
HARNESS = "inference-perf-llm-d-benchmark.sh"
ANALYZER = "inference-perf-analyze_results.sh"
STAGING_DIR = "/tmp/llmdbench-harness-scripts"
COMMAND = "HARNESS_COMMAND_PLACEHOLDER"

needs_non_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root can write a read-only directory"
)


def _pod_values() -> dict:
    from test_harness_pod_template_scripts import _template_values

    return {**_template_values(), "harness_command": COMMAND}


def _pod_script() -> str:
    rendered = DeployHarnessStep._render_template(
        TEMPLATE.read_text(encoding="utf-8"), _pod_values()
    )
    container = yaml.safe_load(rendered)["spec"]["containers"][0]
    assert container["command"] == ["sh", "-c"]
    return container["args"][0]


def _entry_script() -> str:
    return f"#!/bin/sh\n{HARNESS_SCRIPTS_STAGING}\n{COMMAND}\n"


def _script(says: str) -> str:
    return f'#!/usr/bin/env bash\necho "{says} from $(dirname "$0")"\n'


class _Pod:
    """A ConfigMap mount, an image /usr/local/bin and a /tmp, under tmp_path."""

    def __init__(self, tmp_path: Path, image_writable: bool) -> None:
        self.tmp = tmp_path
        self.configmap = tmp_path / "workspace-harnesses"
        self.image = tmp_path / "usr-local-bin"
        self.staging = tmp_path / "tmp" / "llmdbench-harness-scripts"
        self.home = tmp_path / "home"
        for d in (self.configmap, self.image, self.staging.parent, self.home):
            d.mkdir(parents=True)

        launcher = LAUNCHER.read_text(encoding="utf-8")
        # The repository launcher, pointed at the fake image directory.
        self._write(
            self.configmap / LAUNCHER.name,
            launcher.replace("/usr/local/bin", str(self.image)),
        )
        self._write(self.configmap / HARNESS, _script("configmap harness"))
        self._write(self.image / LAUNCHER.name, _script("image launcher"))
        self._write(self.image / HARNESS, _script("image harness"))
        # Only the image has this analyzer: the launcher must fall back to it.
        self._write(self.image / ANALYZER, _script("image analyzer"))
        if not image_writable:
            self.image.chmod(0o555)

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def run(self, script: str) -> subprocess.CompletedProcess:
        command = DeployHarnessStep._build_harness_command(
            harness_executable="llm-d-benchmark.sh",
            profile_name="sanity_random.yaml",
            harness_name="inference-perf",
            results_dir=str(self.tmp / "results"),
        )
        script = (
            script.replace(COMMAND, command)
            .replace(STAGING_DIR, str(self.staging))
            .replace("/workspace/harnesses", str(self.configmap))
            .replace("/usr/local/bin", str(self.image))
        )
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.image}:/usr/bin:/bin",
            "LLMDBENCH_RUN_WORKSPACE_DIR": str(self.tmp),
            "LLMDBENCH_RUN_EXPERIMENT_HARNESS_MAX_TRIES": "1",
        }
        try:
            return subprocess.run(
                ["sh", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            self.image.chmod(0o755)


@pytest.fixture(params=["pod", "nok8s"])
def staging_script(request) -> str:
    return _pod_script() if request.param == "pod" else _entry_script()


@needs_non_root
def test_non_root_runs_the_configmap_scripts(
    tmp_path: Path, staging_script: str
) -> None:
    pod = _Pod(tmp_path, image_writable=False)

    result = pod.run(staging_script)

    assert result.returncode == 0, result.stderr
    assert f"configmap harness from {pod.staging}" in result.stdout
    assert "image harness" not in result.stdout
    assert "image launcher" not in result.stdout
    assert f"Running harness: {pod.staging}/{HARNESS}" in result.stdout
    # A script the ConfigMap lacks still comes from the image.
    assert f"image analyzer from {pod.image}" in result.stdout
    assert "WARNING" not in result.stderr
    assert sorted(p.name for p in pod.image.iterdir()) == sorted(
        [LAUNCHER.name, HARNESS, ANALYZER]
    )


def test_root_still_overwrites_the_image_scripts(
    tmp_path: Path, staging_script: str
) -> None:
    pod = _Pod(tmp_path, image_writable=True)

    result = pod.run(staging_script)

    assert result.returncode == 0, result.stderr
    assert f"configmap harness from {pod.image}" in result.stdout
    assert f"Running harness: {pod.image}/{HARNESS}" in result.stdout
    assert f"image analyzer from {pod.image}" in result.stdout
    assert not pod.staging.exists()
    assert "WARNING" not in result.stderr


@needs_non_root
def test_a_failed_copy_is_logged_and_the_image_copy_runs(
    tmp_path: Path, staging_script: str
) -> None:
    pod = _Pod(tmp_path, image_writable=False)
    # Neither /usr/local/bin nor the /tmp fallback can take the scripts.
    pod.staging.parent.rmdir()
    pod.staging.parent.write_text("", encoding="utf-8")

    result = pod.run(staging_script)

    assert result.returncode == 0, result.stderr
    assert re.search(
        rf"WARNING: could not copy {pod.configmap}/{HARNESS} to {pod.staging}",
        result.stderr,
    )
    assert "image launcher" in result.stdout


def test_pod_and_nok8s_stage_the_scripts_the_same_way() -> None:
    def words(script: str) -> list[str]:
        return script.replace("\\\n", " ").replace(";", " ").split()

    pod = words(_pod_script())
    entry = words(_entry_script())
    assert pod == entry[1:]  # the entry script's shebang


def test_harness_scripts_configmap_ships_the_launcher(tmp_path: Path) -> None:
    from test_create_profile_configmap import _Result, _ScriptContext, _StubCmd

    base_dir = tmp_path / "repo"
    (base_dir / "workload" / "harnesses").mkdir(parents=True)
    (base_dir / "workload" / "harnesses" / HARNESS).write_text("#!/bin/sh\n")
    launcher = base_dir / HARNESS_LAUNCHER
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n")
    cmd = _StubCmd(
        [
            _Result(success=True, stdout="apiVersion: v1\nkind: ConfigMap\n"),
            _Result(success=True),
        ]
    )
    context = _ScriptContext(tmp_path / "run", base_dir)
    context.run_dir().mkdir()

    ok, _ = CreateProfileConfigmapStep()._create_harness_scripts_configmap(
        context, cmd, "bench"
    )

    assert ok
    assert f"--from-file=llm-d-benchmark.sh={launcher}" in cmd.kube_calls[0][0]


def test_the_launcher_ships_from_the_repository() -> None:
    assert LAUNCHER.is_file()
    assert "harness_script_path" in LAUNCHER.read_text(encoding="utf-8")


def test_harness_scripts_find_their_helpers_beside_themselves() -> None:
    """A fixed path to a shipped helper would bypass the ConfigMap copy."""
    harnesses = REPO / "workload" / "harnesses"
    shipped = {p.name for p in harnesses.iterdir() if p.is_file()}
    offenders = []
    for script in sorted(harnesses.glob("*.sh")):
        text = script.read_text(encoding="utf-8")
        for name in shipped:
            for prefix in ("/usr/local/bin/", "/workspace/harnesses/"):
                if prefix + name in text:
                    offenders.append(f"{script.name}: {prefix}{name}")
    assert offenders == []

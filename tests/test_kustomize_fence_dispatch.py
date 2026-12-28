from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

if "planner.capacity_planner" not in sys.modules:

    class _PermissiveModule(types.ModuleType):
        def __getattr__(self, name: str):
            return type(name, (), {})

    _planner = _PermissiveModule("planner")
    _planner.__file__ = "<planner stub>"
    _capacity = _PermissiveModule("planner.capacity_planner")
    _capacity.__file__ = "<planner stub>"
    sys.modules.setdefault("planner", _planner)
    sys.modules["planner.capacity_planner"] = _capacity

from llmdbenchmark.executor.command import CommandExecutor, CommandResult
from llmdbenchmark.standup.steps.step_05_kustomize_deploy import KustomizeDeployStep
from llmdbenchmark.teardown.steps.step_05_kustomize_teardown import (
    KustomizeTeardownStep,
)

MODEL_BODY = (
    "## Deploy the Model Server\n"
    "```bash\n"
    "kubectl apply -k ${REPO_ROOT}/guides/optimized-baseline/modelserver/gpu/vllm/base\n"
    "```\n"
)
ORDINARY_BODY = (
    "## Monitoring\n"
    "```promql\n"
    "sum(up)\n"
    "```\n"
    "## Cleanup\n"
    "```bash\n"
    "kubectl delete -f old.yaml\n"
    "```\n"
)
LIST_34_BODY = (
    "## Monitoring\n\n1. Example\n\n   ```bash\n   kubectl get svc\n    ```\n\n"
    "## Cleanup\n\n```bash\nkubectl delete -f old.yaml\n```\n"
)
LIST_44_BODY = LIST_34_BODY.replace("   ```bash", "    ```bash")
MIXED_TAB_CLOSER_BODY = (
    "## Monitoring\n\n1. Example\n\n   ```bash\n   kubectl get svc\n   \t```\n\n"
    "   ````text\n   kubectl delete -f fake.yaml\n   ````\n\n"
    "## Cleanup\n\n```bash\nkubectl delete -f old.yaml\n```\n"
)
NESTED_MARKER_BODY = (
    "## Monitoring\n\n1. - ````text\n     ```bash\n"
    "     kubectl delete -f fake.yaml\n     ```\n     ````\n\n"
    "## Cleanup\n\n```bash\nkubectl delete -f old.yaml\n```\n"
)
SIMPLE_OR_BODY = (
    "## Monitoring\n```bash\nkubectl get svc || true\n```\n"
    "## Cleanup\n```bash\nkubectl delete -f old.yaml\n```\n"
)
AMBIGUOUS_DESTINATION_BODY = (
    "## Monitoring\n```bash\nkubectl get svc\n```\n"
    "## Cleanup\n```bash\n"
    "kustomize build /r | kubectl --context bench delete --context other -f -\n"
    "```\n"
)
SPACED_DESTINATION_BODY = (
    "## Monitoring\n```bash\nkubectl get svc\n```\n"
    "## Cleanup\n```bash\nkustomize build /r | kubectl apply -f -\n```\n"
)
DEFAULT_DELETE_OLD = (
    "kubectl --kubeconfig /selected/bench --context bench delete -f old.yaml"
)
PROMQL_OPENING = "## Monitoring\n\n```promql\nsum(up)\n```\n\n"
GAP_BODY = (
    "## Monitoring\n\n1.    - ```bash\n        kubectl get svc\n        ```\n\n"
    "## Cleanup\n\n```bash\nkubectl delete -f old.yaml\n```\n"
)
COMMENT_CLEANUP_BODY = (
    PROMQL_OPENING + "## Cleanup\n\n```bash\n"
    "kustomize build /r | kubectl delete -f -"
    " # --context bench --kubeconfig /selected/bench\n"
    "```\n"
)
COMMENT_CLEANUP_POSITIVE_BODY = (
    PROMQL_OPENING
    + "## Cleanup\n\n```bash\nkustomize build /r | kubectl delete -f -\n```\n"
)
COMMENT_MONITORING_BODY = (
    "## Monitoring\n```bash\n"
    "kustomize build /r | kubectl delete -f fake.yaml # --context bench\n"
    "```\n"
    "## Cleanup\n```bash\nkubectl delete -f old.yaml\n```\n"
)
OR_SPACING = [
    "kubectl get svc || true",
    "kubectl get svc||true",
    "kubectl get svc ||true",
    "kubectl get svc|| true",
]


class _RecordingCmd:
    def __init__(self):
        self.events: list[str] = []

    def kube(self, *args, **_kwargs):
        self.events.append(" ".join(str(arg) for arg in args))
        return SimpleNamespace(success=True, stdout="", stderr="")

    def execute(self, command, **_kwargs):
        self.events.append(command)
        return SimpleNamespace(success=True, stdout="", stderr="")

    def helm(self, *args, **_kwargs):
        self.events.append("helm " + " ".join(str(arg) for arg in args))
        return SimpleNamespace(success=True, stdout="", stderr="")

    def wait_for_pods(self, **_kwargs):
        self.events.append("wait_for_pods")
        return SimpleNamespace(success=True, stdout="", stderr="")


def _setup(tmp_path: Path, body: str, overrides: dict | None = None) -> Path:
    repo = tmp_path / "repo"
    stack = tmp_path / "stack"
    stack.mkdir()
    guide = repo / "guides" / "optimized-baseline" / "README.md"
    guide.parent.mkdir(parents=True)
    guide.write_text(body, encoding="utf-8")
    config = {
        "enabled": True,
        "guideName": "optimized-baseline",
        "repoPath": str(repo),
        "monitoring": True,
        "guideVariableOverrides": overrides or {},
        "deployTimeout": 10,
    }
    (stack / "config.yaml").write_text(
        yaml.safe_dump({"kustomize": config}), encoding="utf-8"
    )
    return stack


def _run_standup(monkeypatch, stack: Path) -> tuple[object, list[str]]:
    for helper in ("_ensure_hf_token_secret", "_propagate_standup_parameters"):
        monkeypatch.setattr(KustomizeDeployStep, helper, lambda *a, **k: None)
    cmd = _RecordingCmd()
    context = MagicMock(harness_namespace=None, deployed_endpoints={})
    context.require_cmd.return_value = cmd
    context.require_namespace.return_value = "ns"
    result = KustomizeDeployStep().execute(context, stack)
    return result, cmd.events


def _run_teardown(stack: Path) -> tuple[object, list[str]]:
    cmd = _RecordingCmd()
    context = MagicMock(workspace=stack.parent, deployed_endpoints={})
    context.require_cmd.return_value = cmd
    context.require_namespace.return_value = "ns"
    result = KustomizeTeardownStep().execute(context, stack)
    return result, cmd.events


class _BoundaryRecorder(CommandExecutor):
    def __init__(
        self,
        root: Path,
        *,
        kubeconfig: str = "/selected/bench",
        kube_context: str = "bench",
    ):
        super().__init__(
            root,
            False,
            False,
            logger=MagicMock(),
            kubeconfig=kubeconfig,
            kube_context=kube_context,
        )

    def _write_log(self, *args):
        pass

    def wait_for_pods(self, **_kwargs):
        return CommandResult("wait", 0)


def _run_boundary_case(
    tmp_path: Path,
    monkeypatch,
    body: str,
    *,
    kubeconfig: str = "/selected/bench",
    kube_context: str = "bench",
) -> tuple[object, list[str], object, list[str]]:
    stack = _setup(tmp_path, body)
    events: list[str] = []

    def record(command, **_kwargs):
        events.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", record)
    for helper in ("_ensure_hf_token_secret", "_propagate_standup_parameters"):
        monkeypatch.setattr(KustomizeDeployStep, helper, lambda *a, **k: None)

    up_cmd = _BoundaryRecorder(
        tmp_path, kubeconfig=kubeconfig, kube_context=kube_context
    )
    up_context = MagicMock(
        harness_namespace=None, deployed_endpoints={}, workspace=tmp_path
    )
    up_context.require_cmd.return_value = up_cmd
    up_context.require_namespace.return_value = "ns"
    up_result = KustomizeDeployStep().execute(up_context, stack)
    up_events = list(events)

    events.clear()
    down_cmd = _BoundaryRecorder(
        tmp_path, kubeconfig=kubeconfig, kube_context=kube_context
    )
    down_context = MagicMock(workspace=tmp_path, deployed_endpoints={})
    down_context.require_cmd.return_value = down_cmd
    down_context.require_namespace.return_value = "ns"
    down_result = KustomizeTeardownStep().execute(down_context, stack)
    down_events = list(events)
    return up_result, up_events, down_result, down_events


@pytest.mark.parametrize(
    ("body", "expects_get_svc"),
    [
        pytest.param(MODEL_BODY + ORDINARY_BODY, False, id="ordinary"),
        pytest.param(MODEL_BODY + LIST_34_BODY, True, id="list-3-4"),
        pytest.param(MODEL_BODY + LIST_44_BODY, True, id="list-4-4"),
    ],
)
def test_standup_and_teardown_dispatch_fence_commands(
    tmp_path: Path, monkeypatch, body: str, expects_get_svc: bool
) -> None:
    stack = _setup(tmp_path, body)
    up_result, up_events = _run_standup(monkeypatch, stack)
    assert up_result.success, up_result.errors
    assert not any("delete -f old.yaml" in event for event in up_events)
    if expects_get_svc:
        get_index = next(
            index for index, event in enumerate(up_events) if event == "get svc"
        )
        assert get_index < up_events.index("wait_for_pods")
    else:
        assert "get svc" not in up_events
    down_result, down_events = _run_teardown(stack)
    assert down_result.success, down_result.errors
    assert down_events == ["delete -f old.yaml"]


@pytest.mark.parametrize(
    ("body", "expects_get_svc"),
    [
        pytest.param(MIXED_TAB_CLOSER_BODY, True, id="mixed-tab-closer"),
        pytest.param(NESTED_MARKER_BODY, False, id="nested-marker-text-fence"),
    ],
)
def test_standup_never_dispatches_literal_example_delete(
    tmp_path: Path, monkeypatch, body: str, expects_get_svc: bool
) -> None:
    stack = _setup(tmp_path, MODEL_BODY + body)
    up_result, up_events = _run_standup(monkeypatch, stack)
    assert up_result.success, up_result.errors
    assert not any("fake.yaml" in event for event in up_events)
    assert not any("delete -f old.yaml" in event for event in up_events)
    if expects_get_svc:
        assert "get svc" in up_events
    down_result, down_events = _run_teardown(stack)
    assert down_result.success, down_result.errors
    assert down_events == ["delete -f old.yaml"]


@pytest.mark.parametrize(
    ("readme_export", "overrides", "expected"),
    [
        ("export ENV=existing\n", {}, ["delete -f k8s.yaml"]),
        ("export ENV=existing\n", {"ENV": "ocp"}, ["delete -f ocp.yaml"]),
        ("", {}, []),
        ("", {"ENV": "existing"}, ["delete -f k8s.yaml"]),
    ],
)
def test_teardown_skips_commands_with_false_predicates(
    tmp_path: Path,
    readme_export: str,
    overrides: dict,
    expected: list[str],
) -> None:
    body = (
        "## Prerequisites\n"
        "```bash\n"
        f"{readme_export}"
        "```\n"
        "## Cleanup\n"
        "```bash\n"
        "# only when ENV=existing:\n"
        "kubectl delete -f k8s.yaml\n"
        "# only when ENV=ocp:\n"
        "kubectl delete -f ocp.yaml\n"
        "```\n"
    )
    stack = _setup(tmp_path, body, overrides)
    result, events = _run_teardown(stack)
    assert result.success, result.errors
    assert events == expected


@pytest.mark.parametrize(
    ("body", "expects_get_svc"),
    [
        pytest.param(MIXED_TAB_CLOSER_BODY, True, id="mixed-tab-closer"),
        pytest.param(NESTED_MARKER_BODY, False, id="nested-marker-text-fence"),
    ],
)
def test_boundary_standup_and_teardown_never_dispatch_literal_delete(
    tmp_path: Path, monkeypatch, body: str, expects_get_svc: bool
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + body
    )
    assert up_result.success, up_result.errors
    assert not any("fake.yaml" in event for event in up_events)
    assert not any("delete -f old.yaml" in event for event in up_events)
    if expects_get_svc:
        assert any(event.endswith(" get svc") for event in up_events)
    else:
        assert not any(event.endswith(" get svc") for event in up_events)
    assert down_result.success, down_result.errors
    assert down_events == [DEFAULT_DELETE_OLD]


def test_boundary_simple_or_command_dispatches_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + SIMPLE_OR_BODY
    )
    assert up_result.success, up_result.errors
    assert (
        "kubectl --kubeconfig /selected/bench --context bench get svc || true"
        in up_events
    )
    assert down_result.success, down_result.errors
    assert down_events == [DEFAULT_DELETE_OLD]


def test_boundary_ambiguous_destination_is_rejected_before_subprocess(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + AMBIGUOUS_DESTINATION_BODY
    )
    assert up_result.success, up_result.errors
    assert not any("fake.yaml" in event for event in up_events)
    assert not any("--context other" in event for event in up_events)
    assert down_result.success, down_result.errors
    assert down_events == []
    assert "warning(s)" in down_result.message


def test_boundary_spaced_destination_is_quoted_once(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path,
        monkeypatch,
        MODEL_BODY + SPACED_DESTINATION_BODY,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    assert up_result.success, up_result.errors
    expected_down = (
        "kustomize build /r | kubectl --kubeconfig '/selected/file name'"
        " --context 'bench team' apply -f -"
    )
    assert down_result.success, down_result.errors
    assert down_events == [expected_down]


def test_boundary_comment_pipeline_after_promql_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + COMMENT_CLEANUP_BODY
    )
    assert up_result.success, up_result.errors
    assert not any("fake.yaml" in event for event in up_events)
    assert down_result.success, down_result.errors
    assert down_events == []
    assert "warning(s)" in down_result.message


def test_boundary_comment_free_cleanup_after_promql_positive(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + COMMENT_CLEANUP_POSITIVE_BODY
    )
    assert up_result.success, up_result.errors
    assert not any("fake.yaml" in event for event in up_events)
    assert down_result.success, down_result.errors
    assert down_events == [
        "kustomize build /r | kubectl --kubeconfig /selected/bench"
        " --context bench delete -f -"
    ]


def test_boundary_comment_pipeline_in_monitoring_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + COMMENT_MONITORING_BODY
    )
    assert up_result.success, up_result.errors
    assert not any("fake.yaml" in event for event in up_events)
    assert not any("old.yaml" in event for event in up_events)
    assert down_result.success, down_result.errors
    assert down_events == [DEFAULT_DELETE_OLD]


@pytest.mark.parametrize("command", OR_SPACING)
def test_boundary_logical_or_spacing_in_cleanup_after_promql(
    tmp_path: Path, monkeypatch, command: str
) -> None:
    body = PROMQL_OPENING + "## Cleanup\n\n```bash\n" + command + "\n```\n"
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + body
    )
    assert up_result.success, up_result.errors
    assert down_result.success, down_result.errors
    assert down_events == [
        "kubectl --kubeconfig /selected/bench --context bench "
        + command[len("kubectl ") :]
    ]


@pytest.mark.parametrize("command", OR_SPACING)
def test_boundary_logical_or_spacing_in_monitoring(
    tmp_path: Path, monkeypatch, command: str
) -> None:
    body = (
        "## Monitoring\n```bash\n" + command + "\n```\n"
        "## Cleanup\n```bash\nkubectl delete -f old.yaml\n```\n"
    )
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + body
    )
    assert up_result.success, up_result.errors
    assert (
        "kubectl --kubeconfig /selected/bench --context bench "
        + command[len("kubectl ") :]
    ) in up_events
    assert down_result.success, down_result.errors
    assert down_events == [DEFAULT_DELETE_OLD]


def test_boundary_four_column_marker_gap_dispatches_get_svc(
    tmp_path: Path, monkeypatch
) -> None:
    up_result, up_events, down_result, down_events = _run_boundary_case(
        tmp_path, monkeypatch, MODEL_BODY + GAP_BODY
    )
    assert up_result.success, up_result.errors
    assert any(event.endswith(" get svc") for event in up_events)
    assert not any(" delete " in event for event in up_events)
    assert down_result.success, down_result.errors
    assert down_events == [DEFAULT_DELETE_OLD]

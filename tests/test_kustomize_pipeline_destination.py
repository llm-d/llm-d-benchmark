from __future__ import annotations

import shlex
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from llmdbenchmark.executor.command import CommandExecutor
from llmdbenchmark.teardown.steps.step_05_kustomize_teardown import (
    KustomizeTeardownStep,
)


class _RecordingExecutor(CommandExecutor):
    def __init__(
        self,
        root: Path,
        *,
        kubeconfig: str = "/selected/bench",
        kube_context: str = "bench",
    ):
        super().__init__(
            root,
            True,
            False,
            logger=MagicMock(),
            kubeconfig=kubeconfig,
            kube_context=kube_context,
        )
        self.trace: list[str] = []

    def _run_once(self, *args, **kwargs):
        raise AssertionError("execution forbidden")

    def _write_log(self, *args):
        pass

    def execute(self, cmd, **kwargs):
        self.trace.append(cmd)
        return super().execute(cmd, check=False, force=False)


class _DirectRecorder(CommandExecutor):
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
        self.cmds: list[str] = []

    def _write_log(self, *args):
        pass

    def _run_once(self, cmd_str, silent, stdin=""):
        self.cmds.append(cmd_str)
        return 0, "", ""


def test_pipeline_destination_injected_into_final_mutating_stage(
    tmp_path: Path,
) -> None:
    cmd = _RecordingExecutor(tmp_path)
    result = cmd.kube(
        "kustomize",
        "/r/overlays",
        "|",
        "MODEL='Some Model'",
        "envsubst",
        "'$NAMESPACE $MODEL'",
        "|",
        "kubectl",
        "delete",
        "--ignore-not-found=true",
        "-f",
        "-",
    )
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig /selected/bench --context bench kustomize"
        " /r/overlays | MODEL='Some Model' envsubst '$NAMESPACE $MODEL'"
        " | kubectl --kubeconfig /selected/bench --context bench delete"
        " --ignore-not-found=true -f -"
    ]


def test_direct_kube_command_has_single_destination(tmp_path: Path) -> None:
    cmd = _RecordingExecutor(tmp_path)
    result = cmd.kube("apply", "-f", "demo.yaml")
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig /selected/bench --context bench apply -f demo.yaml"
    ]


def test_matching_destination_flags_not_duplicated(tmp_path: Path) -> None:
    cmd = _RecordingExecutor(tmp_path)
    result = cmd.kube(
        "kustomize",
        "/r/overlays",
        "|",
        "kubectl",
        "--kubeconfig",
        "/selected/bench",
        "--context",
        "bench",
        "apply",
        "-f",
        "-",
    )
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig /selected/bench --context bench kustomize"
        " /r/overlays | kubectl --kubeconfig /selected/bench --context bench"
        " apply -f -"
    ]


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(
            (
                "kustomize",
                "/r/overlays",
                "|",
                "kubectl",
                "--context",
                "other",
                "apply",
                "-f",
                "-",
            ),
            id="conflicting-context",
        ),
        pytest.param(
            (
                "kustomize",
                "/r/overlays",
                "|",
                "kubectl",
                "apply",
                "-f",
                "-",
                "&&",
                "kubectl",
                "delete",
                "-f",
                "-",
            ),
            id="shell-operator",
        ),
        pytest.param(
            (
                "kustomize",
                "/r/overlays",
                "|",
                "sh",
                "-c",
                "'kubectl apply -f -'",
            ),
            id="nested-shell",
        ),
    ],
)
def test_unpreservable_pipeline_fails_closed(
    tmp_path: Path, pipeline: tuple[str, ...]
) -> None:
    cmd = _RecordingExecutor(tmp_path)
    result = cmd.kube(*pipeline)
    assert not result.success
    assert cmd.trace == []


def test_teardown_preserves_literal_allowlist_and_spaced_values(
    tmp_path: Path,
) -> None:
    cmd = _RecordingExecutor(tmp_path)
    resolved = (
        "kubectl kustomize /r/overlays"
        " | MODEL='Some Model' envsubst '$NAMESPACE $MODEL'"
        " | kubectl delete --ignore-not-found=true -f -"
    )
    result = KustomizeTeardownStep._run_resolved(cmd, resolved, check=False)
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig /selected/bench --context bench kustomize"
        " /r/overlays | MODEL='Some Model' envsubst '$NAMESPACE $MODEL'"
        " | kubectl --kubeconfig /selected/bench --context bench delete"
        " --ignore-not-found=true -f -"
    ]
    stages = [shlex.split(stage) for stage in cmd.trace[0].split("|")]
    assert stages[1][stages[1].index("envsubst") + 1] == "$NAMESPACE $MODEL"
    assert "MODEL=Some Model" in stages[1]


def test_teardown_preserves_apostrophe_value(tmp_path: Path) -> None:
    cmd = _RecordingExecutor(tmp_path)
    value = "A  B's  C"
    resolved = (
        "kubectl kustomize /r/overlays"
        f" | MODEL={shlex.quote(value)} envsubst '$NAMESPACE $MODEL'"
        " | kubectl delete --ignore-not-found=true -f -"
    )
    result = KustomizeTeardownStep._run_resolved(cmd, resolved, check=False)
    assert result.success
    stages = [shlex.split(stage) for stage in cmd.trace[0].split("|")]
    assert f"MODEL={value}" in stages[1]
    assert stages[1][stages[1].index("envsubst") + 1] == "$NAMESPACE $MODEL"
    assert stages[2][:5] == [
        "kubectl",
        "--kubeconfig",
        "/selected/bench",
        "--context",
        "bench",
    ]


def test_teardown_non_kubectl_pipeline_gets_destination(tmp_path: Path) -> None:
    cmd = _RecordingExecutor(tmp_path)
    resolved = (
        "kustomize build /r/overlays | envsubst '$NAMESPACE' | kubectl apply -f -"
    )
    result = KustomizeTeardownStep._run_resolved(cmd, resolved, check=False)
    assert result.success
    assert cmd.trace == [
        "kustomize build /r/overlays | envsubst '$NAMESPACE'"
        " | kubectl --kubeconfig /selected/bench --context bench apply -f -"
    ]


def test_execute_pipeline_gets_destination_and_fails_closed(tmp_path: Path) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(
        "kustomize build /r/overlays | envsubst '$NAMESPACE' | kubectl apply -f -"
    )
    assert result.success
    assert cmd.cmds == [
        "kustomize build /r/overlays | envsubst '$NAMESPACE'"
        " | kubectl --kubeconfig /selected/bench --context bench apply -f -"
    ]
    failing = _DirectRecorder(tmp_path)
    result = failing.execute(
        "kustomize build /r/overlays | kubectl apply -f - && kubectl delete -f -"
    )
    assert not result.success
    assert failing.cmds == []


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(
            "kustomize build /r | kubectl --context bench delete --context other -f -",
            id="split-split",
        ),
        pytest.param(
            "kustomize build /r | kubectl --context=bench delete --context=other -f -",
            id="equals-equals",
        ),
        pytest.param(
            "kustomize build /r | kubectl --context bench delete --context=other -f -",
            id="split-equals",
        ),
        pytest.param(
            "kustomize build /r | kubectl --context=bench delete --context other -f -",
            id="equals-split",
        ),
        pytest.param(
            "kustomize build /r | kubectl --kubeconfig /selected/bench delete"
            " --kubeconfig /other -f -",
            id="duplicate-kubeconfig",
        ),
    ],
)
def test_pipeline_rejects_duplicate_conflicting_destination_flags(
    tmp_path: Path, pipeline: str
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(pipeline)
    assert not result.success
    assert "conflicting" in result.stderr
    assert cmd.cmds == []


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(
            "kustomize build /r | kubectl apply -f - --context",
            id="missing-context",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - --kubeconfig",
            id="missing-kubeconfig",
        ),
        pytest.param(
            "kustomize build /r | kubectl --context bench apply --context -f -",
            id="agreeing-then-missing",
        ),
        pytest.param(
            "kustomize build /r | kubectl --context= apply -f -",
            id="empty-equals-value",
        ),
    ],
)
def test_pipeline_rejects_missing_destination_flag_values(
    tmp_path: Path, pipeline: str
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(pipeline)
    assert not result.success
    assert cmd.cmds == []


def test_pipeline_accepts_agreeing_duplicate_flags_without_inserting_them(
    tmp_path: Path,
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(
        "kustomize build /r | kubectl --context bench delete --context=bench -f -"
    )
    assert result.success
    assert cmd.cmds == [
        "kustomize build /r | kubectl --kubeconfig /selected/bench"
        " --context bench delete --context=bench -f -"
    ]


def test_pipeline_quotes_spaced_destination_values_and_is_idempotent(
    tmp_path: Path,
) -> None:
    cmd = _DirectRecorder(
        tmp_path,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    command = "kustomize build /r | kubectl apply -f -"
    expected = (
        "kustomize build /r | kubectl --kubeconfig '/selected/file name'"
        " --context 'bench team' apply -f -"
    )
    first, error = cmd.preserve_pipeline_destination(command)
    assert error == ""
    assert first == expected
    second, error = cmd.preserve_pipeline_destination(first)
    assert error == ""
    assert second == first
    result = cmd.execute(command)
    assert result.success
    assert cmd.cmds == [expected]


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(
            "kustomize build /r | kubectl --kubeconfig '/selected/file name'"
            " --context 'bench team' apply -f -",
            id="single-quoted",
        ),
        pytest.param(
            'kustomize build /r | kubectl --kubeconfig "/selected/file name"'
            ' --context "bench team" apply -f -',
            id="double-quoted",
        ),
        pytest.param(
            "kustomize build /r | kubectl --kubeconfig='/selected/file name'"
            " --context='bench team' apply -f -",
            id="equals-quoted",
        ),
        pytest.param(
            "kustomize build /r | kubectl --kubeconfig /selected/file\\ name"
            " --context bench\\ team apply -f -",
            id="escaped-spaces",
        ),
    ],
)
def test_pipeline_accepts_matching_quoted_spaced_destination_flags(
    tmp_path: Path, pipeline: str
) -> None:
    cmd = _DirectRecorder(
        tmp_path,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    result = cmd.execute(pipeline)
    assert result.success
    assert cmd.cmds == [pipeline]


def test_pipeline_rejects_conflicting_quoted_spaced_destination_flag(
    tmp_path: Path,
) -> None:
    cmd = _DirectRecorder(
        tmp_path,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    result = cmd.execute(
        "kustomize build /r | kubectl --kubeconfig '/selected/other name'"
        " --context 'bench team' apply -f -"
    )
    assert not result.success
    assert cmd.cmds == []


def test_kube_pipeline_quotes_spaced_destination_values(tmp_path: Path) -> None:
    cmd = _RecordingExecutor(
        tmp_path,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    result = cmd.kube("kustomize", "/r", "|", "kubectl", "apply", "-f", "-")
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig '/selected/file name' --context 'bench team'"
        " kustomize /r | kubectl --kubeconfig '/selected/file name'"
        " --context 'bench team' apply -f -"
    ]


def test_teardown_kubectl_pipeline_quotes_spaced_destination_values(
    tmp_path: Path,
) -> None:
    cmd = _RecordingExecutor(
        tmp_path,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    result = KustomizeTeardownStep._run_resolved(
        cmd, "kubectl kustomize /r | kubectl delete -f -", check=False
    )
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig '/selected/file name' --context 'bench team'"
        " kustomize /r | kubectl --kubeconfig '/selected/file name'"
        " --context 'bench team' delete -f -"
    ]


def test_kube_pipeline_rejects_conflicting_context_before_prepend(
    tmp_path: Path,
) -> None:
    cmd = _RecordingExecutor(tmp_path)
    result = cmd.kube(
        "--context",
        "other",
        "kustomize",
        "/r",
        "|",
        "kubectl",
        "apply",
        "-f",
        "-",
    )
    assert not result.success
    assert "conflicting --context" in result.stderr
    assert cmd.trace == []


def test_pipeline_validates_all_stages_before_insertion_and_dispatch(
    tmp_path: Path,
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(
        "kustomize build /r | kubectl apply -f - | kubectl --context other delete -f -"
    )
    assert not result.success
    assert "conflicting --context" in result.stderr
    assert cmd.cmds == []


def test_simple_or_commands_keep_prior_dispatch_behavior(tmp_path: Path) -> None:
    direct = _DirectRecorder(tmp_path)
    result = direct.execute("kubectl get svc || true")
    assert result.success
    assert direct.cmds == ["kubectl get svc || true"]

    direct_or = _DirectRecorder(tmp_path)
    result = direct_or.execute(
        "kubectl get namespace ns || kubectl create namespace ns"
    )
    assert result.success
    assert direct_or.cmds == ["kubectl get namespace ns || kubectl create namespace ns"]

    kube = _RecordingExecutor(tmp_path)
    result = kube.kube("get", "svc", "||", "true")
    assert result.success
    assert kube.trace == [
        "kubectl --kubeconfig /selected/bench --context bench get svc || true"
    ]


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(
            "kustomize build /r | kubectl apply -f - || true",
            id="trailing-or-true",
        ),
        pytest.param(
            "kustomize build /r |& kubectl apply -f -",
            id="pipe-stderr",
        ),
        pytest.param(
            "kustomize build /r |",
            id="trailing-pipe",
        ),
        pytest.param(
            "| kubectl apply -f -",
            id="leading-pipe",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - 2>/dev/null",
            id="redirect",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - | | cat",
            id="empty-stage",
        ),
        pytest.param(
            "kubectl get svc||true | cat",
            id="or-first-stage-compact",
        ),
        pytest.param(
            "kustomize build /r | kubectl get svc ||true | cat",
            id="or-middle-stage-compact",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - ||true",
            id="or-final-stage-compact",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - -o 'a#b' || true",
            id="or-after-quoted-hash",
        ),
        pytest.param(
            "kubectl get svc|cat",
            id="attached-pipe",
        ),
        pytest.param(
            "kubectl get svc|&cat",
            id="attached-pipe-stderr",
        ),
    ],
)
def test_ambiguous_pipelines_fail_closed(tmp_path: Path, pipeline: str) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(pipeline)
    assert not result.success
    assert cmd.cmds == []


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(
            "kustomize build /r | kubectl delete -f - # --context bench",
            id="shorter-comment",
        ),
        pytest.param(
            "kustomize build /r | kubectl delete -f -"
            " # --context bench --kubeconfig /selected/bench",
            id="full-comment",
        ),
        pytest.param(
            "kustomize build /r | envsubst # --context bench | kubectl apply -f -",
            id="comment-before-kube-stage",
        ),
        pytest.param(
            "kubectl delete -f - | cat # --context bench",
            id="comment-after-first-stage",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - | cat # --context bench",
            id="comment-after-middle-stage",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - |# --context bench",
            id="comment-after-pipe",
        ),
    ],
)
def test_pipeline_rejects_unquoted_shell_comments(
    tmp_path: Path, pipeline: str
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(pipeline)
    assert not result.success
    assert "comment" in result.stderr
    assert cmd.cmds == []


def test_pipeline_comment_free_positive_control_dispatches(tmp_path: Path) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute("kustomize build /r | kubectl delete -f -")
    assert result.success
    assert cmd.cmds == [
        "kustomize build /r | kubectl --kubeconfig /selected/bench"
        " --context bench delete -f -"
    ]


@pytest.mark.parametrize(
    ("pipeline", "expected"),
    [
        pytest.param(
            "kustomize build /r | kubectl apply -f - -o 'a # b'",
            "kustomize build /r | kubectl --kubeconfig /selected/bench"
            " --context bench apply -f - -o 'a # b'",
            id="single-quoted-hash",
        ),
        pytest.param(
            'kustomize build /r | kubectl apply -f - -o "a # b"',
            "kustomize build /r | kubectl --kubeconfig /selected/bench"
            ' --context bench apply -f - -o "a # b"',
            id="double-quoted-hash",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - -o a\\#b",
            "kustomize build /r | kubectl --kubeconfig /selected/bench"
            " --context bench apply -f - -o a\\#b",
            id="escaped-hash",
        ),
        pytest.param(
            "kustomize build /r | kubectl apply -f - -o a#b",
            "kustomize build /r | kubectl --kubeconfig /selected/bench"
            " --context bench apply -f - -o a#b",
            id="in-word-hash",
        ),
    ],
)
def test_pipeline_preserves_literal_hashes_and_dispatches(
    tmp_path: Path, pipeline: str, expected: str
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(pipeline)
    assert result.success
    assert cmd.cmds == [expected]


@pytest.mark.parametrize(
    "command",
    [
        "kubectl get svc || true",
        "kubectl get svc||true",
        "kubectl get svc ||true",
        "kubectl get svc|| true",
    ],
)
def test_simple_logical_or_spacing_variants_dispatch_unchanged(
    tmp_path: Path, command: str
) -> None:
    cmd = _DirectRecorder(tmp_path)
    result = cmd.execute(command)
    assert result.success
    assert cmd.cmds == [command]


@pytest.mark.parametrize(
    "args",
    [
        ("get", "svc", "||", "true"),
        ("get", "svc||true"),
        ("get", "svc", "||true"),
        ("get", "svc||", "true"),
    ],
)
def test_kube_logical_or_spacing_variants_dispatch_unchanged(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    cmd = _RecordingExecutor(tmp_path)
    result = cmd.kube(*args)
    assert result.success
    assert cmd.trace == [
        "kubectl --kubeconfig /selected/bench --context bench " + " ".join(args)
    ]


def test_helm_pipeline_quotes_spaced_destination_values(tmp_path: Path) -> None:
    cmd = _DirectRecorder(
        tmp_path,
        kubeconfig="/selected/file name",
        kube_context="bench team",
    )
    result = cmd.helm("template", "r", "c", "|", "kubectl", "apply", "-f", "-")
    assert result.success
    assert len(cmd.cmds) == 1
    stages = [shlex.split(stage) for stage in cmd.cmds[0].split(" | ")]
    for stage in stages:
        assert stage[1:5] == [
            "--kubeconfig",
            "/selected/file name",
            "--context",
            "bench team",
        ]

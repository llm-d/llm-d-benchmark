"""The driver's kubeconfig reaches harness pods through a Secret, not the Pod spec.

In-pod scripts still read ``LLMDBENCH_BASE64_CONTEXT_CONTENTS`` (same name, same
base64 text), but the pod gets it via ``secretKeyRef``, so the credential is in
neither the Pod object nor the rendered pod YAML in the workspace. The Secret is
written over stdin, so it is not in the command logs either.
"""

from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from typing import Any

import yaml

from llmdbenchmark.executor.command import CommandExecutor
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.steps import step_07_deploy_harness as step07
from llmdbenchmark.run.steps.step_07_deploy_harness import (
    CONTEXT_SECRET_KEY,
    DeployHarnessStep,
    _TreatmentSpec,
)

_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATE = _ROOT / "config" / "templates" / "jinja" / "20_harness_pod.yaml.j2"
_MACROS = _ROOT / "config" / "templates" / "jinja" / "_macros.j2"

# A dummy kubeconfig: nothing here is a real endpoint or credential.
_KUBECONFIG = """apiVersion: v1
kind: Config
clusters:
- cluster: {server: "https://dummy.invalid:6443"}
  name: dummy
users:
- name: dummy
  user: {token: dummy-token-not-real}
contexts:
- context: {cluster: dummy, user: dummy}
  name: dummy
current-context: dummy
"""
_ENCODED = base64.b64encode(_KUBECONFIG.encode()).decode()


class _Logger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def __getattr__(self, _name: str) -> Any:
        return lambda msg="", *_a, **_k: self.messages.append(str(msg))


def _write_kubeconfig(tmp_path: Path) -> Path:
    path = tmp_path / "context.ctx"
    path.write_text(_KUBECONFIG, encoding="utf-8")
    return path


def _fake_kubectl(tmp_path: Path, mode: str = "new") -> tuple[Path, Path]:
    """A kubectl stand-in recording each call's argv and stdin under a dir.

    *mode*: ``new`` (create succeeds), ``exists`` (create reports
    AlreadyExists, patch succeeds) or ``forbidden`` (every call is denied).
    """
    calls = tmp_path / "kubectl-calls"
    calls.mkdir()
    script = tmp_path / "fake-kubectl"
    script.write_text(
        "#!/bin/bash\n"
        f'n=$(ls "{calls}" | grep -c argv)\n'
        f'cat > "{calls}/$n.stdin"\n'
        f'echo "$@" > "{calls}/$n.argv"\n'
        f'if [ "{mode}" = forbidden ]; then\n'
        '  echo "Error from server (Forbidden): secrets is forbidden" >&2; exit 1\n'
        "fi\n"
        f'if [ "{mode}" = exists ] && [ "$1" = create ]; then\n'
        '  echo "Error from server (AlreadyExists): secrets exists" >&2; exit 1\n'
        "fi\n"
        'echo "secret/llmdbench-context $1d"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, calls


def _calls(calls: Path) -> list[tuple[list[str], str]]:
    """(argv, stdin) of each fake kubectl call, in order."""
    return [
        (
            (calls / f"{n}.argv").read_text().split(),
            (calls / f"{n}.stdin").read_text(),
        )
        for n in range(len(list(calls.glob("*.argv"))))
    ]


def _executor(tmp_path: Path, dry_run: bool = False) -> CommandExecutor:
    cmd = CommandExecutor(
        work_dir=tmp_path / "ws", dry_run=dry_run, verbose=True, logger=_Logger()
    )
    return cmd


def _context(tmp_path: Path, cmd: Any, kubeconfig: Path | None) -> ExecutionContext:
    context = ExecutionContext(
        plan_dir=tmp_path / "plan",
        workspace=tmp_path / "ws",
        logger=_Logger(),
        cmd=cmd,
    )
    context.kubeconfig = str(kubeconfig) if kubeconfig else None
    return context


def _assert_no_credential_under(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            assert "dummy-token-not-real" not in text, path
            assert _ENCODED not in text, path
            assert base64.b64encode(_ENCODED.encode()).decode() not in text, path


def _pod_values(**extra: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "pod_name": "bench-pod",
        "harness_command": "llm-d-benchmark.sh",
        "experiment_id": "exp-1",
        "results_dir": "/requests/exp-1",
        "model_id_label": "model",
        "namespace": {"name": "bench"},
        "model": {"name": "test-model"},
        "images": {
            "benchmark": {"repository": "r", "tag": "t", "pullPolicy": "Always"}
        },
        "harness": {
            "name": "inference-perf",
            "namespace": "bench",
            "podLabel": "llmdbench-harness-launcher",
            "resources": {"cpu": "1", "memory": "1Gi"},
            "inferencePerf": {"rayonNumThreads": "1"},
        },
        "experiment": {"workspaceDir": "/workspace"},
        "vllmCommon": {"inferencePort": 8000},
        "standalone": {
            "enabled": False,
            "launcher": {"enabled": False},
            "vllm": {"loadFormat": "auto"},
        },
        "fma": {"enabled": False},
        "storage": {"workloadPvc": {"name": "workload-pvc"}},
        "huggingface": {"enabled": False},
        "load_parallelism": 1,
    }
    values.update(extra)
    return values


def _render(values: dict[str, Any]) -> tuple[str, dict]:
    template = _MACROS.read_text() + "\n" + _TEMPLATE.read_text()
    rendered = DeployHarnessStep._render_template(template, values)
    return rendered, yaml.safe_load(rendered)


def _context_env(pod: dict) -> list[dict]:
    return [
        e
        for e in pod["spec"]["containers"][0]["env"]
        if e["name"] == CONTEXT_SECRET_KEY
    ]


def test_pod_reads_kubeconfig_from_secret_key_ref() -> None:
    rendered, pod = _render(
        _pod_values(
            context_secret_ref={"name": "llmdbench-context", "key": CONTEXT_SECRET_KEY}
        )
    )
    [env] = _context_env(pod)
    assert "value" not in env
    assert env["valueFrom"] == {
        "secretKeyRef": {"name": "llmdbench-context", "key": CONTEXT_SECRET_KEY}
    }
    assert _ENCODED not in rendered


def test_pod_without_kubeconfig_has_no_context_env() -> None:
    _, pod = _render(_pod_values())
    assert _context_env(pod) == []


def test_legacy_inline_value_is_never_rendered() -> None:
    """A stale ``base64_context_contents`` value must not leak into the pod."""
    rendered, pod = _render(_pod_values(base64_context_contents=_ENCODED))
    assert _context_env(pod) == []
    assert _ENCODED not in rendered


def test_secret_manifest_yields_the_same_env_value() -> None:
    manifest = DeployHarnessStep._context_secret_manifest(
        "llmdbench-context", "bench", _ENCODED
    )
    assert manifest["kind"] == "Secret"
    assert manifest["metadata"] == {"name": "llmdbench-context", "namespace": "bench"}
    assert list(manifest["data"]) == [CONTEXT_SECRET_KEY]
    # What the kubelet hands the container is the decoded data value: the
    # same base64 text the in-pod scripts already ``base64 -d``.
    env_value = base64.b64decode(manifest["data"][CONTEXT_SECRET_KEY]).decode()
    assert env_value == _ENCODED
    assert base64.b64decode(env_value).decode() == _KUBECONFIG


def _assert_nothing_logged(tmp_path: Path, context: Any, cmd: Any) -> None:
    """Command logs and every logged message are free of the credential."""
    _assert_no_credential_under(tmp_path / "ws")
    for msg in context.logger.messages + cmd.logger.messages:
        assert _ENCODED not in msg and "dummy-token-not-real" not in msg


def test_new_secret_is_created_over_stdin_and_never_logged(tmp_path: Path) -> None:
    kubectl, calls = _fake_kubectl(tmp_path)
    cmd = _executor(tmp_path)
    cmd._kube_bin = str(kubectl)
    context = _context(tmp_path, cmd, _write_kubeconfig(tmp_path))

    name = DeployHarnessStep()._ensure_context_secret(
        context, cmd, {"control": {"contextSecretName": "my-ctx"}}, "bench"
    )

    assert name == "my-ctx"
    [(argv, stdin)] = _calls(calls)
    assert argv == ["create", "--namespace", "bench", "-f", "-"]
    manifest = json.loads(stdin)
    assert manifest["metadata"] == {"name": "my-ctx", "namespace": "bench"}
    assert base64.b64decode(manifest["data"][CONTEXT_SECRET_KEY]).decode() == (_ENCODED)
    _assert_nothing_logged(tmp_path, context, cmd)


def test_existing_secret_gets_only_the_context_key_patched(tmp_path: Path) -> None:
    """Standup's key in the same Secret must survive: merge-patch one key."""
    kubectl, calls = _fake_kubectl(tmp_path, mode="exists")
    cmd = _executor(tmp_path)
    cmd._kube_bin = str(kubectl)
    context = _context(tmp_path, cmd, _write_kubeconfig(tmp_path))

    assert (
        DeployHarnessStep()._ensure_context_secret(context, cmd, {}, "bench")
        == "llmdbench-context"
    )
    (create_argv, _), (patch_argv, patch_stdin) = _calls(calls)
    assert create_argv[0] == "create"
    assert patch_argv == [
        "patch",
        "secret",
        "llmdbench-context",
        "--namespace",
        "bench",
        "--type=merge",
        "--patch-file=/dev/stdin",
    ]
    patch = json.loads(patch_stdin)
    assert list(patch) == ["data"] and list(patch["data"]) == [CONTEXT_SECRET_KEY]
    assert base64.b64decode(patch["data"][CONTEXT_SECRET_KEY]).decode() == _ENCODED
    _assert_nothing_logged(tmp_path, context, cmd)


def test_no_kubeconfig_creates_nothing(tmp_path: Path) -> None:
    kubectl, calls = _fake_kubectl(tmp_path)
    cmd = _executor(tmp_path)
    cmd._kube_bin = str(kubectl)

    for kubeconfig in (None, tmp_path / "missing.ctx"):
        context = _context(tmp_path, cmd, kubeconfig)
        assert DeployHarnessStep()._ensure_context_secret(context, cmd, {}, "b") == ""
    assert _calls(calls) == []


def test_dry_run_creates_nothing_and_logs_no_credential(tmp_path: Path) -> None:
    kubectl, calls = _fake_kubectl(tmp_path)
    cmd = _executor(tmp_path, dry_run=True)
    cmd._kube_bin = str(kubectl)
    context = _context(tmp_path, cmd, _write_kubeconfig(tmp_path))

    name = DeployHarnessStep()._ensure_context_secret(context, cmd, {}, "bench")

    assert name == "llmdbench-context"
    assert _calls(calls) == []
    assert any("[DRY RUN]" in m for m in context.logger.messages)
    _assert_no_credential_under(tmp_path / "ws")


def test_secret_write_failure_drops_the_kubeconfig_loudly(tmp_path: Path) -> None:
    """No permission on secrets: warn, and never fall back to an inline value."""
    kubectl, _ = _fake_kubectl(tmp_path, mode="forbidden")
    cmd = _executor(tmp_path)
    cmd._kube_bin = str(kubectl)
    context = _context(tmp_path, cmd, _write_kubeconfig(tmp_path))

    assert DeployHarnessStep()._ensure_context_secret(context, cmd, {}, "bench") == ""
    assert any("WITHOUT" in m for m in context.logger.messages)
    _assert_nothing_logged(tmp_path, context, cmd)


class _Applied:
    success = True
    stdout = ""
    stderr = ""


class _KubeCmd:
    def __init__(self) -> None:
        self.applied: list[str] = []

    def kube(self, *args: str, **_: Any) -> _Applied:
        if args[0] == "apply":
            self.applied.append(Path(args[2]).read_text())
        return _Applied()


def test_deployed_pod_and_saved_yaml_hold_only_the_reference(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(step07, "wait_for_pods_by_selector", lambda *_a, **_k: [])
    monkeypatch.setattr(step07, "wait_for_harness_sentinels", lambda *_a, **_k: [])
    monkeypatch.setattr(step07, "delete_pods_by_names", lambda *_a, **_k: None)
    monkeypatch.setattr(
        DeployHarnessStep,
        "_collect_treatment_results_discovery",
        staticmethod(lambda *_a, **_k: (None, {}, [])),
    )
    cmd = _KubeCmd()
    values = _pod_values()
    spec = _TreatmentSpec(
        treatment=None,
        index=1,
        total=1,
        group=None,
        cmd=cmd,
        plan_config=values,
        harness_name="inference-perf",
        harness_ns="bench",
        deploy_namespace="bench",
        endpoint_url="http://endpoint",
        model_label="model",
        model_name="test-model",
        stack_type="llm-d",
        profile_name="sanity_random.yaml",
        profile_mounts=[],
        results_dir_prefix="/requests",
        harness_executable="llm-d-benchmark.sh",
        template_content=_MACROS.read_text() + "\n" + _TEMPLATE.read_text(),
        pod_label="llmdbench-harness-launcher",
        parallelism=1,
        timeout=600,
        context_secret="llmdbench-context",  # pragma: allowlist secret
    )
    context = ExecutionContext(
        plan_dir=tmp_path / "plan", workspace=tmp_path / "ws", logger=_Logger()
    )
    context.kubeconfig = str(_write_kubeconfig(tmp_path))
    context.run_dir().mkdir(parents=True, exist_ok=True)

    DeployHarnessStep()._run_treatment(spec, context)

    [applied] = cmd.applied
    [env] = _context_env(yaml.safe_load(applied))
    assert env["valueFrom"]["secretKeyRef"] == {
        "name": "llmdbench-context",
        "key": CONTEXT_SECRET_KEY,
    }
    _assert_no_credential_under(tmp_path / "ws")

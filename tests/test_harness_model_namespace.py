"""Harness pods point model-side tooling at the model namespace.

``LLMDBENCH_VLLM_COMMON_NAMESPACE`` is where collect_metrics.sh looks for the
vLLM and EPP pods, and what run_metadata.yaml records as the stack namespace.
With ``-p <model_ns>,<harness_ns>`` the pod runs in the harness namespace but
must still be told the model namespace, or ``--monitoring`` finds no pods.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.steps import step_07_deploy_harness as step07
from llmdbenchmark.run.steps.step_07_deploy_harness import (
    DeployHarnessStep,
    _TreatmentSpec,
)

_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATE = (_ROOT / "config/templates/jinja/20_harness_pod.yaml.j2").read_text()
_ENV = "LLMDBENCH_VLLM_COMMON_NAMESPACE"


class _Logger:
    def __getattr__(self, _name: str) -> Any:
        return lambda *_a, **_k: None


class _Applied:
    success = True
    stdout = ""
    stderr = ""


class _KubeCmd:
    def __init__(self) -> None:
        self.applied: list[dict] = []

    def kube(self, *args: str, **_: Any) -> _Applied:
        if args[0] == "apply":
            self.applied.append(yaml.safe_load(Path(args[2]).read_text()))
        return _Applied()


def _plan_config(namespace: str) -> dict[str, Any]:
    return {
        "namespace": {"name": namespace},
        "images": {
            "benchmark": {"repository": "r", "tag": "t", "pullPolicy": "Always"}
        },
        "harness": {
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
    }


def _applied_pods(
    monkeypatch, tmp_path: Path, harness_ns: str, deploy_ns: str
) -> list[dict]:
    monkeypatch.setattr(step07, "wait_for_pods_by_selector", lambda *_a, **_k: [])
    monkeypatch.setattr(step07, "wait_for_harness_sentinels", lambda *_a, **_k: [])
    monkeypatch.setattr(step07, "delete_pods_by_names", lambda *_a, **_k: None)
    monkeypatch.setattr(
        DeployHarnessStep,
        "_collect_treatment_results_discovery",
        staticmethod(lambda *_a, **_k: (None, {}, [])),
    )
    cmd = _KubeCmd()
    spec = _TreatmentSpec(
        treatment=None,
        index=1,
        total=1,
        group=None,
        cmd=cmd,
        plan_config=_plan_config(deploy_ns),
        harness_name="inference-perf",
        harness_ns=harness_ns,
        deploy_namespace=deploy_ns,
        endpoint_url="http://endpoint",
        model_label="model",
        model_name="model",
        stack_type="llm-d",
        profile_name="sanity_random.yaml",
        profile_mounts=[],
        results_dir_prefix="/requests",
        harness_executable="llm-d-benchmark.sh",
        template_content=_TEMPLATE,
        pod_label="llmdbench-harness-launcher",
        parallelism=1,
        timeout=600,
    )
    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, logger=_Logger())
    context.run_dir().mkdir(parents=True, exist_ok=True)

    DeployHarnessStep()._run_treatment(spec, context)
    assert cmd.applied
    return cmd.applied


def _env(pod: dict) -> dict[str, Any]:
    return {e["name"]: e.get("value") for e in pod["spec"]["containers"][0]["env"]}


def test_split_namespaces_scrape_the_model_namespace(
    monkeypatch, tmp_path: Path
) -> None:
    pods = _applied_pods(monkeypatch, tmp_path, "harness-ns", "model-ns")
    for pod in pods:
        assert pod["metadata"]["namespace"] == "harness-ns"
        assert _env(pod)[_ENV] == "model-ns"


def test_single_namespace_is_unchanged(monkeypatch, tmp_path: Path) -> None:
    pods = _applied_pods(monkeypatch, tmp_path, "bench", "bench")
    for pod in pods:
        assert pod["metadata"]["namespace"] == "bench"
        assert _env(pod)[_ENV] == "bench"


def test_missing_deploy_namespace_falls_back_to_harness(
    monkeypatch, tmp_path: Path
) -> None:
    pods = _applied_pods(monkeypatch, tmp_path, "bench", "")
    for pod in pods:
        assert pod["metadata"]["namespace"] == "bench"
        assert _env(pod)[_ENV] == "bench"

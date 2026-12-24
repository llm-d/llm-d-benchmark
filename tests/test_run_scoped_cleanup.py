"""Concurrent runs sharing a harness namespace touch only their own objects.

Run A's harness pod must survive run B's step 01 (cleanup previous) and step
11 (cleanup post), and B's step 06 must not replace or delete the ConfigMaps
A's pods mount. A fake namespace plays the cluster: it applies label
selectors the way the API server does, so a step that selects too broadly
deletes the wrong objects here too.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from llmdbenchmark.executor.context import RUN_ID_LABEL, ExecutionContext
from llmdbenchmark.run.steps.step_01_cleanup_previous import RunCleanupPreviousStep
from llmdbenchmark.run.steps.step_06_create_profile_configmap import (
    CreateProfileConfigmapStep,
)
from llmdbenchmark.run.steps.step_07_deploy_harness import DeployHarnessStep
from llmdbenchmark.run.steps.step_11_cleanup_post import RunCleanupPostStep
from llmdbenchmark.utilities.kube_helpers import (
    LEFTOVER_MIN_IDLE_SECONDS,
    split_leftover_pods,
)

_ROOT = Path(__file__).resolve().parent.parent
_TEMPLATE = _ROOT / "config" / "templates" / "jinja" / "20_harness_pod.yaml.j2"
_NS = "bench"
_HARNESS = "inference-perf"


@dataclass
class _Result:
    success: bool = True
    stdout: str = ""
    stderr: str = ""


def _matches(labels: dict[str, str], selector: str) -> bool:
    for term in selector.split(","):
        if "!=" in term:
            key, value = term.split("!=", 1)
            if labels.get(key) == value:
                return False
        elif "=" in term:
            key, value = term.split("=", 1)
            if labels.get(key) != value:
                return False
        elif term not in labels:
            return False
    return True


class _FakeNamespace:
    """Just enough of kubectl over one namespace for steps 01, 06 and 11."""

    def __init__(self) -> None:
        self.pods: dict[str, dict] = {}
        self.configmaps: dict[str, dict] = {}

    def kube(self, *args: str, **_: Any) -> _Result:
        verb, kind = args[0], args[1] if len(args) > 1 else ""
        selector = args[args.index("-l") + 1] if "-l" in args else None
        store = self.pods if kind.startswith("pod") else self.configmaps
        if verb == "create" and kind == "configmap":
            return self._render_configmap(args)
        if verb == "apply":
            doc = yaml.safe_load(Path(args[args.index("-f") + 1]).read_text())
            self.configmaps[doc["metadata"]["name"]] = doc
            return _Result()
        if verb == "get":
            items = [
                o
                for o in store.values()
                if selector is None
                or _matches(o["metadata"].get("labels", {}), selector)
            ]
            return _Result(stdout=json.dumps({"items": items}))
        if verb == "delete":
            if selector is not None:
                for name in [
                    n
                    for n, o in store.items()
                    if _matches(o["metadata"].get("labels", {}), selector)
                ]:
                    del store[name]
            else:
                store.pop(args[2], None)
            return _Result()
        raise AssertionError(f"unexpected kubectl call: {args}")

    @staticmethod
    def _render_configmap(args: tuple[str, ...]) -> _Result:
        data = {}
        for arg in args:
            if arg.startswith("--from-file="):
                key, path = arg[len("--from-file=") :].split("=", 1)
                data[key] = Path(path).read_text(encoding="utf-8")
        doc = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": args[2], "namespace": _NS},
            "data": data,
        }
        return _Result(stdout=yaml.safe_dump(doc))

    def add_pod(self, manifest: dict, phase: str, finished_ago: float | None = None):
        status: dict[str, Any] = {"phase": phase}
        if finished_ago is not None:
            stamp = datetime.fromtimestamp(time.time() - finished_ago, timezone.utc)
            status["containerStatuses"] = [
                {"state": {"terminated": {"finishedAt": stamp.isoformat()}}}
            ]
        self.pods[manifest["metadata"]["name"]] = {**manifest, "status": status}


class _Logger:
    def log_info(self, *_: Any, **__: Any) -> None:
        pass

    log_warning = log_error = log_info


def _context(tmp_path: Path, cluster: _FakeNamespace, name: str) -> ExecutionContext:
    workspace = tmp_path / name
    workspace.mkdir()
    context = ExecutionContext(
        plan_dir=workspace,
        workspace=workspace,
        base_dir=_ROOT,
        harness_namespace=_NS,
        harness_name=_HARNESS,
    )
    context.cmd = cluster
    context.logger = _Logger()
    return context


def _pod_values(context: ExecutionContext, pod_name: str) -> dict[str, Any]:
    return {
        "pod_name": pod_name,
        "harness_command": "llm-d-benchmark.sh",
        "endpoint_url": "http://endpoint",
        "experiment_id": "exp-1",
        "results_dir": "/requests/exp-1",
        "treatment_label_value": "t1",
        "run_id": context.run_id,
        "namespace": {"name": _NS},
        "model": {"name": "m"},
        "images": {"benchmark": {"repository": "img", "tag": "t"}},
        "harness": {
            "name": _HARNESS,
            "namespace": _NS,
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


def _render_pod(context: ExecutionContext, pod_name: str) -> dict:
    return yaml.safe_load(
        DeployHarnessStep._render_template(
            _TEMPLATE.read_text(encoding="utf-8"), _pod_values(context, pod_name)
        )
    )


def _mounted_configmaps(pod: dict) -> list[str]:
    return [v["configMap"]["name"] for v in pod["spec"]["volumes"] if "configMap" in v]


def _step06(context: ExecutionContext, profile_text: str) -> None:
    profiles = context.workload_profiles_dir() / _HARNESS
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "sanity_random.yaml").write_text(profile_text, encoding="utf-8")
    step = CreateProfileConfigmapStep()
    ok, msg = step._create_profiles_configmap(context, context.cmd, _HARNESS, _NS)
    assert ok, msg
    ok, msg = step._create_harness_scripts_configmap(context, context.cmd, _NS)
    assert ok, msg


def test_concurrent_runs_keep_each_others_pods_and_configmaps(tmp_path: Path) -> None:
    cluster = _FakeNamespace()
    run_a = _context(tmp_path, cluster, "a")
    run_b = _context(tmp_path, cluster, "b")
    assert run_a.run_id != run_b.run_id

    # Run A is mid-benchmark: its ConfigMaps exist and its pod is running.
    _step06(run_a, "profile: A\n")
    pod_a = _render_pod(run_a, "inference-perf-aaaa")
    cluster.add_pod(pod_a, "Running")

    # Run B starts in the same namespace, then finishes and cleans up.
    RunCleanupPreviousStep().execute(run_b)
    _step06(run_b, "profile: B\n")
    cluster.add_pod(_render_pod(run_b, "inference-perf-bbbb"), "Succeeded", 5)
    RunCleanupPostStep().execute(run_b)

    assert set(cluster.pods) == {"inference-perf-aaaa"}
    for name in _mounted_configmaps(pod_a):
        assert name in cluster.configmaps, f"{name} (mounted by run A) is gone"
    profiles_a = next(n for n in _mounted_configmaps(pod_a) if "profiles" in n)
    assert cluster.configmaps[profiles_a]["data"] == {
        "sanity_random.yaml": "profile: A\n"
    }

    # A's own cleanup still removes everything A created.
    RunCleanupPostStep().execute(run_a)
    assert not cluster.pods
    assert not cluster.configmaps


def test_pod_and_configmaps_carry_the_run_id(tmp_path: Path) -> None:
    cluster = _FakeNamespace()
    run = _context(tmp_path, cluster, "a")
    _step06(run, "profile: A\n")
    pod = _render_pod(run, "inference-perf-aaaa")

    labels = pod["metadata"]["labels"]
    assert labels[RUN_ID_LABEL] == run.run_id
    # The labels scripts and docs select on are unchanged.
    assert labels["app"] == "llmdbench-harness-launcher"
    assert labels["function"] == "load_generator"
    assert sorted(_mounted_configmaps(pod)) == sorted(cluster.configmaps)
    for cm in cluster.configmaps.values():
        assert cm["metadata"]["labels"][RUN_ID_LABEL] == run.run_id


def test_cleanup_previous_still_removes_genuine_leftovers(tmp_path: Path) -> None:
    cluster = _FakeNamespace()
    run = _context(tmp_path, cluster, "new")
    old = _context(tmp_path, cluster, "old")
    stale = LEFTOVER_MIN_IDLE_SECONDS + 60
    cluster.add_pod(_render_pod(old, "old-succeeded"), "Succeeded", stale)
    cluster.add_pod(_render_pod(old, "old-failed"), "Failed", stale)
    # A pod from before run ids existed is judged the same way.
    legacy = _render_pod(old, "legacy-succeeded")
    del legacy["metadata"]["labels"][RUN_ID_LABEL]
    cluster.add_pod(legacy, "Succeeded", stale)
    # May still be read by its live run (crash check, log capture).
    cluster.add_pod(_render_pod(old, "just-finished"), "Succeeded", 60)
    cluster.add_pod(_render_pod(old, "running"), "Running")
    cluster.add_pod(_render_pod(old, "pending"), "Pending")

    result = RunCleanupPreviousStep().execute(run)

    assert result.success
    assert set(cluster.pods) == {"just-finished", "running", "pending"}


def test_split_leftover_pods_uses_last_finish_time() -> None:
    now = 10_000.0

    def stamp(seconds: float) -> str:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()

    pod = {
        "metadata": {"name": "p"},
        "status": {
            "phase": "Succeeded",
            "containerStatuses": [
                {"state": {"terminated": {"finishedAt": stamp(now - 7200)}}},
                {"state": {"terminated": {"finishedAt": stamp(now - 60)}}},
            ],
        },
    }
    evicted = {
        "metadata": {"name": "e", "creationTimestamp": stamp(now - 7200)},
        "status": {"phase": "Failed"},
    }
    assert split_leftover_pods([pod, evicted], now) == (["e"], [pod])


@pytest.mark.parametrize("step_cls", [RunCleanupPreviousStep, RunCleanupPostStep])
def test_cleanup_steps_never_delete_by_the_shared_label_alone(
    tmp_path: Path, step_cls
) -> None:
    calls: list[tuple[str, ...]] = []
    cluster = _FakeNamespace()

    class _Recorder:
        def kube(self, *args: str, **kwargs: Any) -> _Result:
            calls.append(args)
            return cluster.kube(*args, **kwargs)

    run = _context(tmp_path, cluster, "a")
    run.cmd = _Recorder()
    step_cls().execute(run)

    for args in calls:
        if args[0] == "delete" and "-l" in args:
            assert f"{RUN_ID_LABEL}={run.run_id}" in args[args.index("-l") + 1]

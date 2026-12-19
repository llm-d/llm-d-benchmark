"""Engine-aware metrics (#2335): the llm-d.ai/engine-type label of the model
servers picks the metric names process_metrics.py reads and the server.type
of the rendered inference-perf profile."""

from __future__ import annotations

import importlib.util
import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
COLLECT_METRICS = ROOT / "workload" / "harnesses" / "collect_metrics.sh"

_spec = importlib.util.spec_from_file_location(
    "step_05_render_profiles_engine",
    ROOT / "llmdbenchmark" / "run" / "steps" / "step_05_render_profiles.py",
)
_module = importlib.util.module_from_spec(_spec)
sys.modules["step_05_render_profiles_engine"] = _module
_spec.loader.exec_module(_module)
RenderProfilesStep = _module.RenderProfilesStep

SERVING = [
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:kv_cache_usage_perc",
]


def _process(tmp_path: Path, monkeypatch, engine: str | None, configured: bool):
    raw = tmp_path / "metrics" / "raw"
    raw.mkdir(parents=True)
    (tmp_path / "metrics" / "processed").mkdir()
    if engine is not None:
        (raw / "engine_type").write_text(engine + "\n", encoding="utf-8")
    (raw / "pod-1_1_metrics.log").write_text(
        "# Timestamp: 2026-12-15T00:00:00Z\n"
        "# Pod: pod-1\n"
        "# Namespace: bench\n"
        "sglang:num_running_reqs 7\n"
        "sglang:num_queue_reqs 3\n"
        "sglang:token_usage 0.25\n"
        "vllm:num_requests_running 5\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("METRICS_DIR", str(tmp_path / "metrics"))
    if configured:
        monkeypatch.setenv("LLMDBENCH_TIME_SERIES_METRICS", json.dumps(SERVING))
    else:
        monkeypatch.delenv("LLMDBENCH_TIME_SERIES_METRICS", raising=False)
    module = runpy.run_path(
        str(ROOT / "workload" / "harnesses" / "process_metrics.py"),
        run_name="process_metrics_engine_test",
    )
    return module["aggregate_metrics"]()["_aggregated"]["metrics"]


def test_sglang_run_reads_sglang_names(tmp_path: Path, monkeypatch) -> None:
    metrics = _process(tmp_path, monkeypatch, "sglang", configured=True)
    assert set(metrics) == {
        "sglang:num_running_reqs",
        "sglang:num_queue_reqs",
        "sglang:token_usage",
    }
    assert metrics["sglang:num_running_reqs"]["mean"] == 7
    saved = tmp_path / "metrics" / "processed" / "time_series_metrics.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == [
        "sglang:num_running_reqs",
        "sglang:num_queue_reqs",
        "sglang:token_usage",
    ]

    from llmdbenchmark.analysis.benchmark_report.metrics_processor import (
        add_metrics_to_benchmark_report,
    )

    report = add_metrics_to_benchmark_report({}, str(tmp_path / "metrics"))
    running = report["results"]["observability"]["sglang_num_running_reqs"]
    assert running["components"][0]["statistics"]["mean"] == 7
    # sglang:token_usage is a 0-1 fraction, like vllm:kv_cache_usage_perc.
    usage = report["results"]["observability"]["sglang_token_usage"]
    assert usage["components"][0]["statistics"]["units"] == "fraction"


def test_sglang_run_without_configured_list(tmp_path: Path, monkeypatch) -> None:
    metrics = _process(tmp_path, monkeypatch, "sglang", configured=False)
    assert {"sglang:num_running_reqs", "sglang:num_queue_reqs"} <= set(metrics)
    assert "vllm:num_requests_running" not in metrics


def test_unlabelled_run_keeps_vllm_names(tmp_path: Path, monkeypatch) -> None:
    metrics = _process(tmp_path, monkeypatch, None, configured=True)
    assert set(metrics) == {"vllm:num_requests_running"}


def _fake_kubectl(tmp_path: Path, labels: dict[str, str]) -> Path:
    fake = tmp_path / "kubectl"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"labels = json.loads({json.dumps(json.dumps(labels))})\n"
        "args = sys.argv[1:]\n"
        "jsonpath = args[args.index('-o') + 1]\n"
        "if 'engine-type' in jsonpath:\n"
        "    print(labels.get(args[args.index('pod') + 3], ''), end='')\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _get_engine_type(
    tmp_path: Path, pod: str, kubectl: Path
) -> subprocess.CompletedProcess:
    functions = tmp_path / "collect_metrics_functions.sh"
    functions.write_text(
        COLLECT_METRICS.read_text().split("# Main command dispatcher")[0]
    )
    return subprocess.run(
        ["bash", "-c", f"source {functions}; get_engine_type ns {pod}"],
        env={
            "PATH": "/usr/bin:/bin",
            "KUBECTL_CMD": str(kubectl),
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )


def _engine_of(tmp_path: Path, pod: str, labels: dict[str, str]) -> str:
    result = _get_engine_type(tmp_path, pod, _fake_kubectl(tmp_path, labels))
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_get_engine_type_reads_the_pod_label(tmp_path: Path) -> None:
    assert _engine_of(tmp_path, "decode-0", {"decode-0": "sglang"}) == "sglang"


def test_get_engine_type_defaults_to_vllm(tmp_path: Path) -> None:
    assert _engine_of(tmp_path, "decode-0", {}) == "vllm"


def test_get_engine_type_fails_when_the_pod_cannot_be_read(tmp_path: Path) -> None:
    # A pod deleted between discovery and the label read: no vllm guess, so
    # collect_metrics_snapshot leaves the engine unrecorded and reads it again.
    kubectl = tmp_path / "kubectl"
    kubectl.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    kubectl.chmod(0o755)
    result = _get_engine_type(tmp_path, "decode-0", kubectl)
    assert result.returncode != 0
    assert result.stdout == ""


class _Cmd:
    def __init__(self, stdout: str, exit_code: int = 0) -> None:
        self.stdout, self.exit_code = stdout, exit_code
        self.calls: list[tuple[str, ...]] = []

    def kube(self, *args: str, **_: Any) -> SimpleNamespace:
        self.calls.append(args)
        return SimpleNamespace(success=self.exit_code == 0, stdout=self.stdout)


def _pods(*labels: dict[str, str]) -> str:
    return json.dumps({"items": [{"metadata": {"labels": lab}} for lab in labels]})


def test_detect_engine_type() -> None:
    from llmdbenchmark.utilities.endpoint import detect_engine_type

    cmd = _Cmd(_pods({"llm-d.ai/engine-type": "SGLang"}))
    assert detect_engine_type(cmd, "bench") == "sglang"
    assert "llm-d.ai/engine-type" in cmd.calls[0]
    assert detect_engine_type(_Cmd(_pods()), "bench") is None
    assert detect_engine_type(_Cmd("", exit_code=1), "bench") is None
    assert detect_engine_type(_Cmd("not json"), "bench") is None


class _SelectorCmd:
    """Answers each label selector with its own running pods."""

    def __init__(self, pods: dict[str, list[dict[str, str]]]) -> None:
        self.pods = pods

    def kube(self, *args: str, **_: Any) -> SimpleNamespace:
        selector = args[args.index("-l") + 1]
        return SimpleNamespace(success=True, stdout=_pods(*self.pods.get(selector, [])))


SGLANG_OTHER_STACK = {"llm-d.ai/model": "other", "llm-d.ai/engine-type": "sglang"}


def test_detect_engine_type_reads_only_the_stacks_pods() -> None:
    from llmdbenchmark.utilities.endpoint import detect_engine_type

    unlabelled = _SelectorCmd(
        {
            "llm-d.ai/model=qwen": [{"llm-d.ai/model": "qwen"}],
            "llm-d.ai/engine-type": [SGLANG_OTHER_STACK],
        }
    )
    assert detect_engine_type(unlabelled, "bench", "qwen") is None
    sglang = _SelectorCmd(
        {
            "llm-d.ai/model=qwen": [
                {"llm-d.ai/model": "qwen", "llm-d.ai/engine-type": "sglang"}
            ],
            "llm-d.ai/engine-type": [{"llm-d.ai/engine-type": "vllm"}],
        }
    )
    assert detect_engine_type(sglang, "bench", "qwen") == "sglang"


def test_detect_engine_type_falls_back_to_the_namespace() -> None:
    # Guide overlays do not set the stack's llm-d.ai/model label.
    from llmdbenchmark.utilities.endpoint import detect_engine_type

    cmd = _SelectorCmd({"llm-d.ai/engine-type": [SGLANG_OTHER_STACK]})
    assert detect_engine_type(cmd, "bench", "qwen") == "sglang"


def test_detect_engine_type_ignores_a_namespace_of_mixed_engines() -> None:
    from llmdbenchmark.utilities.endpoint import detect_engine_type

    mixed = _Cmd(
        _pods({"llm-d.ai/engine-type": "sglang"}, {"llm-d.ai/engine-type": "vllm"})
    )
    assert detect_engine_type(mixed, "bench") is None


class _Logger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def log_info(self, msg: str, **_: Any) -> None:
        self.messages.append(msg)

    def log_warning(self, msg: str, **_: Any) -> None:
        self.messages.append(f"WARN: {msg}")


def _render(tmp_path: Path, harness: str, engine: str | None, server_type: str):
    profile = tmp_path / "profile.yaml"
    profile.write_text(
        yaml.safe_dump(
            {
                "load": {"type": "constant"},
                "server": {"type": server_type, "model_name": "m"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    context = SimpleNamespace(logger=_Logger())
    RenderProfilesStep._apply_engine_type(profile, harness, engine, context)
    rendered = yaml.safe_load(profile.read_text(encoding="utf-8"))
    return rendered["server"]["type"], context.logger.messages


def test_profile_names_the_detected_engine(tmp_path: Path) -> None:
    assert _render(tmp_path, "inference-perf", "sglang", "vllm")[0] == "sglang"


def test_profile_keeps_vllm_without_a_label(tmp_path: Path) -> None:
    assert _render(tmp_path, "inference-perf", None, "vllm") == ("vllm", [])


def test_profile_keeps_vllm_for_an_engine_inference_perf_lacks(
    tmp_path: Path,
) -> None:
    server_type, messages = _render(tmp_path, "inference-perf", "trtllm", "vllm")
    assert server_type == "vllm"
    assert messages and messages[0].startswith("WARN:")


def test_profile_keeps_a_type_it_names(tmp_path: Path) -> None:
    assert _render(tmp_path, "inference-perf", "sglang", "tgi")[0] == "tgi"


def test_other_harnesses_are_untouched(tmp_path: Path) -> None:
    assert _render(tmp_path, "guidellm", "sglang", "vllm")[0] == "vllm"

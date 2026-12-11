"""Tests for offline projection from scrubbed StackRecord golden fixtures into BR v0.2."""

from __future__ import annotations

from pathlib import Path

import pytest

from llmd_benchmark_report.artifacts.benchmark_report.v0_2.components import (
    Generic,
    HostType,
    InferenceEngine,
)
from llmd_benchmark_report.artifacts.stack_record import StackRecord
from llmd_benchmark_report.stack_record_to_br0_2 import project_stack_record_to_br0_2

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "stack_record_golden"


def _load_golden(name: str) -> StackRecord:
    path = GOLDEN_DIR / name / "expected_stack_record.json"
    return StackRecord.from_json(path.read_text(encoding="utf-8"))


def test_project_single_node_vllm_resolves_shell_env_and_node_gpu() -> None:
    record = _load_golden("01_single_node_vllm")
    components = project_stack_record_to_br0_2(record)

    engines = [c for c in components if isinstance(c.standardized, InferenceEngine)]
    assert len(engines) == 1
    eng = engines[0].standardized
    assert eng.tool == "vllm"
    assert eng.tool_version == "v0.11.0"
    assert eng.role == HostType.REPLICA
    assert eng.replicas == 1
    assert eng.model.name == "Qwen/Qwen3-32B"
    assert eng.accelerator.model == "nvidia-h100-80gb"
    assert eng.accelerator.parallelism.tp == 8
    assert eng.accelerator.count == 8
    assert engines[0].native.args["kv-cache-dtype"] == "fp8"
    assert engines[0].native.args["block-size"] == "16"


def test_project_llmd_disaggregated_pd_separates_prefill_decode_and_epp() -> None:
    record = _load_golden("02_llmd_disaggregated_pd")
    components = project_stack_record_to_br0_2(record)

    engines = {
        c.standardized.role: c
        for c in components
        if isinstance(c.standardized, InferenceEngine)
    }
    assert set(engines) == {HostType.PREFILL, HostType.DECODE}
    assert engines[HostType.PREFILL].standardized.model.name == "Qwen/Qwen3-32B"
    assert engines[HostType.PREFILL].standardized.accelerator.parallelism.tp == 4
    assert engines[HostType.PREFILL].native.args["gpu-memory-utilization"] == "0.85"
    assert engines[HostType.DECODE].native.args["gpu-memory-utilization"] == "0.92"
    assert engines[HostType.DECODE].native.args["kv-cache-dtype"] == "fp8"

    schedulers = [
        c
        for c in components
        if isinstance(c.standardized, Generic)
        and c.standardized.tool == "llm-d-inference-scheduler"
    ]
    assert len(schedulers) == 1
    assert schedulers[0].standardized.tool_version == "v0.5.0"
    assert schedulers[0].native.config is not None


def test_project_rl_grpo_includes_rollout_engine_and_sandbox_crds() -> None:
    record = _load_golden("04_rl_grpo_namespace")
    components = project_stack_record_to_br0_2(record)

    engines = [c for c in components if isinstance(c.standardized, InferenceEngine)]
    assert len(engines) == 1
    assert engines[0].standardized.model.name == "Qwen/Qwen3-32B"
    assert engines[0].standardized.accelerator.parallelism.tp == 4

    generic_tools = {
        c.standardized.tool
        for c in components
        if isinstance(c.standardized, Generic)
    }
    assert {"sandboxtemplate", "sandboxwarmpool", "jobset", "rayjob"} <= generic_tools


def test_project_docker_vllm_golden() -> None:
    record = _load_golden("05_docker_vllm")
    components = project_stack_record_to_br0_2(record)

    engines = [c for c in components if isinstance(c.standardized, InferenceEngine)]
    assert len(engines) == 1
    eng = engines[0].standardized
    assert eng.tool == "vllm"
    assert eng.tool_version == "v0.11.0"
    assert eng.model.name == "Qwen/Qwen3-32B"
    assert eng.accelerator.parallelism.tp == 8
    assert eng.accelerator.count == 8


@pytest.mark.parametrize(
    "case_name",
    [
        "01_single_node_vllm",
        "02_llmd_disaggregated_pd",
        "03_nvidia_dynamo",
        "04_rl_grpo_namespace",
        "05_docker_vllm",
    ],
)
def test_all_goldens_project_without_error_and_are_deterministic(case_name: str) -> None:
    record = _load_golden(case_name)
    first = project_stack_record_to_br0_2(record)
    second = project_stack_record_to_br0_2(record)
    assert len(first) >= 1
    assert [c.model_dump() for c in first] == [c.model_dump() for c in second]

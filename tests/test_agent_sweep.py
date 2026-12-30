"""Tests for llmdbenchmark.agent sweep generation.

Validates that:
- invalid sweep inputs raise, and unsupported profiles return diagnostics
- every recommendation-map profile can generate rate and token-shape sweeps
- generated overrides land on the real profile fields and survive
  RenderProfilesStep
- output is deterministic, parseable as a run-only experiment, and wired
  into the run command and session workspace
"""

from __future__ import annotations

import copy
import importlib.util
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from llmdbenchmark.agent import (
    AgentRenderedRunCommand,
    ExecutionFacts,
    LoadSweep,
    RecommendationFacts,
    RecommendationOverrides,
    SweepConfig,
    TokenShapeSweep,
    WorkloadIntent,
    WorkspaceVolume,
    generate_sweep,
    recommend,
    render_benchmark_job_manifest,
    render_run_command,
    sweep_experiments_path,
    write_agent_session_workspace,
)
from llmdbenchmark.agent.sweep import require_usable_sweep
from llmdbenchmark.experiment.parser import parse_experiment
from llmdbenchmark.utilities.profile_renderer import apply_overrides

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUN_PY = PROJECT_ROOT / "llmdbenchmark" / "interface" / "run.py"
MAP_PATH = PROJECT_ROOT / "llmdbenchmark" / "agent" / "recommendation_map.yaml"

_STEP_PATH = (
    PROJECT_ROOT / "llmdbenchmark" / "run" / "steps" / "step_05_render_profiles.py"
)
_spec = importlib.util.spec_from_file_location(
    "step_05_render_profiles_sweep", _STEP_PATH
)
_module = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
sys.modules["step_05_render_profiles_sweep"] = _module
_spec.loader.exec_module(_module)
RenderProfilesStep = _module.RenderProfilesStep


class _Logger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def log_info(self, msg: str, **_: Any) -> None:
        self.messages.append(msg)

    def log_warning(self, msg: str, **_: Any) -> None:
        self.messages.append(f"WARN: {msg}")


@dataclass
class _Context:
    workspace: Path
    base_dir: Path
    workload_file_path: str | None = None
    harness_name: str | None = "inference-perf"
    harness_profile: str | None = None
    deployed_endpoints: dict[str, str] = field(default_factory=dict)
    model_name: str | None = None
    dataset_url: str | None = None
    dry_run: bool = False
    harness_debug: bool = False
    experiment_treatments_file: str | None = None
    profile_overrides: str | None = None
    experiment_treatments: list[dict] | None = None
    logger: _Logger = field(default_factory=_Logger)

    def workload_profiles_dir(self) -> Path:
        path = self.workspace / "workload" / "profiles"
        path.mkdir(parents=True, exist_ok=True)
        return path


def _recommendation(
    intent: WorkloadIntent = WorkloadIntent.INTERACTIVE_CHAT,
    *,
    prefix_reuse: bool = False,
    harness: str | None = None,
    profile: str | None = None,
    specification: str | None = None,
):
    return recommend(
        RecommendationFacts(workload_intent=intent, prefix_reuse=prefix_reuse),
        RecommendationOverrides(
            specification=specification, harness=harness, workload_profile=profile
        ),
    )


def _profile_path(harness: str, profile: str) -> Path:
    directory = PROJECT_ROOT / "workload" / "profiles" / harness
    direct = directory / profile
    return direct if direct.exists() else directory / f"{profile}.in"


def _applied(harness: str, profile: str, treatment: dict[str, Any]) -> dict[str, Any]:
    overrides = {key: value for key, value in treatment.items() if key != "name"}
    content, unmatched = apply_overrides(
        _profile_path(harness, profile).read_text(encoding="utf-8"), overrides
    )
    assert unmatched == []
    loaded = yaml.safe_load(content)
    assert isinstance(loaded, dict)
    return loaded


def _execution_facts(**overrides: Any) -> ExecutionFacts:
    base: dict[str, Any] = dict(
        benchmark_session_id="sess-1",
        endpoint_url="http://endpoint",
        model="a-model",
        namespace="ns",
        benchmark_runner_image="img:tag",
        benchmark_workspace_volume=WorkspaceVolume(claim_name="pvc"),
    )
    base.update(overrides)
    return ExecutionFacts(**base)


def _error_codes(sweep) -> list[str]:
    return [item.code for item in sweep.diagnostics if item.severity == "error"]


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "request_rate", "levels": []},
        {"kind": "request_rate", "levels": [1, 1]},
        {"kind": "request_rate", "levels": [2, 2.0]},
        {"kind": "request_rate", "levels": [0]},
        {"kind": "request_rate", "levels": [-1]},
        {"kind": "request_rate", "levels": [float("nan")]},
        {"kind": "request_rate", "levels": [float("inf")]},
        {"kind": "request_rate", "levels": [True]},
        {"kind": "request_rate", "levels": ["5"]},
        {"kind": "concurrency", "levels": [1.5]},
    ],
)
def test_invalid_load_levels(payload):
    with pytest.raises(ValidationError):
        LoadSweep(**payload)


def test_empty_token_shape_and_empty_config():
    with pytest.raises(ValidationError):
        TokenShapeSweep()
    with pytest.raises(ValidationError):
        TokenShapeSweep(input_tokens=[])
    with pytest.raises(ValidationError):
        SweepConfig()
    with pytest.raises(ValidationError):
        SweepConfig(load=None, token_shape=None)


def test_too_many_treatments():
    with pytest.raises(ValidationError):
        SweepConfig(
            load=LoadSweep(kind="request_rate", levels=list(range(1, 10))),
            token_shape=TokenShapeSweep(input_tokens=list(range(1, 9))),
        )


def test_unknown_field_rejected():
    with pytest.raises(ValidationError):
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]), extra=True)


def test_every_mapped_profile_supports_rate_and_token_sweeps():
    rules = yaml.safe_load(MAP_PATH.read_text(encoding="utf-8"))["rules"]
    for rule in rules:
        recommendation = _recommendation(
            WorkloadIntent(rule["workload_intent"]),
            prefix_reuse=rule.get("prefix_reuse", False),
        )
        sweep = generate_sweep(
            recommendation,
            SweepConfig(
                load=LoadSweep(kind="request_rate", levels=[1, 2]),
                token_shape=TokenShapeSweep(input_tokens=[128], output_tokens=[64]),
            ),
        )
        assert sweep.treatments, (rule, sweep.diagnostics)
        assert len(sweep.treatments) == 2

    fallback = _recommendation(
        WorkloadIntent.BATCH_THROUGHPUT,
        harness="guidellm",
        profile="sanity_concurrent.yaml",
    )
    sweep = generate_sweep(
        fallback, SweepConfig(load=LoadSweep(kind="concurrency", levels=[2, 4]))
    )
    assert [item["name"] for item in sweep.treatments] == ["conc2", "conc4"]


def test_inference_perf_rate_keeps_one_stage_and_duration():
    recommendation = _recommendation()
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[3, 6]))
    )
    assert [item["name"] for item in sweep.treatments] == ["rate3", "rate6"]
    for treatment, rate in zip(sweep.treatments, (3, 6), strict=True):
        applied = _applied("inference-perf", "chatbot_synthetic.yaml", treatment)
        assert applied["load"]["stages"] == [{"rate": rate, "duration": 120}]
        assert applied["data"]["input_distribution"]["mean"] == 4096


def test_inference_perf_concurrency_scales_num_requests():
    recommendation = _recommendation(
        harness="inference-perf", profile="random_concurrent.yaml"
    )
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="concurrency", levels=[4]))
    )
    applied = _applied("inference-perf", "random_concurrent.yaml", sweep.treatments[0])
    assert applied["load"]["stages"] == [{"concurrency_level": 4, "num_requests": 128}]


def test_inference_perf_mode_mismatch():
    sweep = generate_sweep(
        _recommendation(),
        SweepConfig(load=LoadSweep(kind="concurrency", levels=[2])),
    )
    assert sweep.treatments == []
    assert _error_codes(sweep) == ["unsupported_load_profile"]


def test_inference_perf_tokens_become_fixed_length():
    sweep = generate_sweep(
        _recommendation(),
        SweepConfig(
            token_shape=TokenShapeSweep(input_tokens=[512], output_tokens=[128])
        ),
    )
    applied = _applied("inference-perf", "chatbot_synthetic.yaml", sweep.treatments[0])
    assert applied["data"]["input_distribution"] == {
        "type": "fixed",
        "min": 512,
        "max": 512,
        "mean": 512,
        "std_dev": 0,
        "total_count": 1000,
    }
    assert applied["data"]["output_distribution"]["mean"] == 128
    assert applied["data"]["output_distribution"]["total_count"] == 1000


def test_shared_prefix_tokens_leave_system_prompt_alone():
    recommendation = _recommendation(prefix_reuse=True)
    sweep = generate_sweep(
        recommendation,
        SweepConfig(token_shape=TokenShapeSweep(input_tokens=[64], output_tokens=[32])),
    )
    applied = _applied(
        "inference-perf", "shared_prefix_synthetic.yaml", sweep.treatments[0]
    )
    assert applied["data"]["shared_prefix"]["question_len"] == 64
    assert applied["data"]["shared_prefix"]["output_len"] == 32
    assert applied["data"]["shared_prefix"]["system_prompt_len"] == 2048


@pytest.mark.parametrize(
    ("profile", "config", "code"),
    [
        (
            "otel_traces.yaml",
            SweepConfig(load=LoadSweep(kind="concurrency", levels=[2])),
            "unsupported_load_profile",
        ),
        (
            "chatbot_sharegpt.yaml",
            SweepConfig(token_shape=TokenShapeSweep(input_tokens=[128])),
            "unsupported_data_profile",
        ),
        (
            "shared_prefix_multi_turn_chat.yaml",
            SweepConfig(token_shape=TokenShapeSweep(input_tokens=[128])),
            "unsupported_data_profile",
        ),
    ],
)
def test_unsupported_inference_perf_profiles(profile, config, code):
    recommendation = _recommendation(harness="inference-perf", profile=profile)
    sweep = generate_sweep(recommendation, config)
    assert sweep.treatments == []
    assert _error_codes(sweep) == [code]


def test_guidellm_rate_and_tokens():
    recommendation = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    sweep = generate_sweep(
        recommendation,
        SweepConfig(
            load=LoadSweep(kind="request_rate", levels=[2]),
            token_shape=TokenShapeSweep(input_tokens=[512]),
        ),
    )
    treatment = sweep.treatments[0]
    assert treatment["spec.profile.rate"] == 2
    assert treatment["spec.data.0.prompt_tokens"] == 512
    assert treatment["spec.data.0.prompt_tokens_min"] == 512
    assert treatment["spec.data.0.prompt_tokens_max"] == 512
    assert treatment["spec.data.0.prompt_tokens_stdev"] is None
    applied = _applied("guidellm", "summarization_synthetic.yaml", treatment)
    assert applied["spec"]["profile"]["rate"] == 2
    assert applied["spec"]["data"][0]["prompt_tokens"] == 512
    assert applied["spec"]["data"][0]["prompt_tokens_stdev"] is None


def test_guidellm_concurrency_and_simple_tokens():
    recommendation = _recommendation(
        WorkloadIntent.BATCH_THROUGHPUT,
        harness="guidellm",
        profile="sanity_concurrent.yaml",
    )
    sweep = generate_sweep(
        recommendation,
        SweepConfig(
            load=LoadSweep(kind="concurrency", levels=[8]),
            token_shape=TokenShapeSweep(output_tokens=[64]),
        ),
    )
    treatment = sweep.treatments[0]
    assert "spec.data.0.output_tokens_min" not in treatment
    applied = _applied("guidellm", "sanity_concurrent.yaml", treatment)
    assert applied["spec"]["profile"]["streams"] == 8
    assert applied["spec"]["data"][0]["output_tokens"] == 64
    assert "output_tokens_min" not in applied["spec"]["data"][0]


def test_guidellm_benchmarks_rejected():
    recommendation = _recommendation(
        WorkloadIntent.BATCH_THROUGHPUT, harness="guidellm", profile="multi-turn.yaml"
    )
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="concurrency", levels=[4]))
    )
    assert sweep.treatments == []
    assert _error_codes(sweep) == ["unsupported_load_profile"]


def test_full_factorial_order_and_load_only_leaves_tokens():
    recommendation = _recommendation()
    sweep = generate_sweep(
        recommendation,
        SweepConfig(
            load=LoadSweep(kind="request_rate", levels=[1, 2]),
            token_shape=TokenShapeSweep(
                input_tokens=[128, 256], output_tokens=[32, 64]
            ),
        ),
    )
    assert len(sweep.treatments) == 8
    assert sweep.treatments[0]["name"] == "rate1-in128-out32"
    assert sweep.treatments[-1]["name"] == "rate2-in256-out64"

    load_only = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    assert set(load_only.treatments[0]) == {"name", "load.stages"}


def test_fractional_rate_name():
    sweep = generate_sweep(
        _recommendation(),
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[0.5])),
    )
    assert sweep.treatments[0]["name"] == "rate0p5"
    assert sweep.treatments[0]["load.stages"][0]["rate"] == 0.5


def test_deterministic_ids_and_values():
    recommendation = _recommendation()
    config = SweepConfig(load=LoadSweep(kind="request_rate", levels=[1, 2]))
    first = generate_sweep(recommendation, config)
    second = generate_sweep(recommendation, config)
    assert first == second
    changed = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1, 4]))
    )
    assert changed.sweep_id != first.sweep_id
    equivalent = generate_sweep(
        recommendation,
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[1.0, 2])),
    )
    assert equivalent.sweep_id == first.sweep_id


def test_unsupported_harness():
    recommendation = _recommendation(
        harness="vllm-benchmark", profile="random_concurrent.yaml"
    )
    assert not any(item.severity == "error" for item in recommendation.diagnostics)
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="concurrency", levels=[2]))
    )
    assert _error_codes(sweep) == ["unsupported_harness"]


def test_invalid_recommendation():
    recommendation = _recommendation(specification="does-not-exist")
    assert any(item.severity == "error" for item in recommendation.diagnostics)
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    assert _error_codes(sweep) == ["invalid_recommendation"]


def _write_profile(base: Path, harness: str, name: str, content: str) -> None:
    directory = base / "workload" / "profiles" / harness
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(content, encoding="utf-8")


def test_malformed_and_missing_profiles(tmp_path):
    recommendation = _recommendation()
    _write_profile(tmp_path, "inference-perf", "chatbot_synthetic.yaml", ":\n  -")
    sweep = generate_sweep(
        recommendation,
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[1])),
        base_dir=tmp_path,
    )
    assert _error_codes(sweep) == ["invalid_workload_profile"]

    _write_profile(
        tmp_path,
        "inference-perf",
        "chatbot_synthetic.yaml",
        "load:\n  type: constant\n  stages:\n  - duration: 10\napi:\n  type: completion\n",
    )
    sweep = generate_sweep(
        recommendation,
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[1])),
        base_dir=tmp_path,
    )
    assert _error_codes(sweep) == ["unsupported_load_profile"]


def test_placeholder_in_copied_stage_is_rejected(tmp_path):
    recommendation = _recommendation()
    _write_profile(
        tmp_path,
        "inference-perf",
        "chatbot_synthetic.yaml",
        "\n".join(
            [
                "load:",
                "  type: constant",
                "  stages:",
                "  - rate: 1",
                "    duration: 10",
                "    note: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL",
                "api:",
                "  type: completion",
                "data:",
                "  type: random",
            ]
        ),
    )
    sweep = generate_sweep(
        recommendation,
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[2])),
        base_dir=tmp_path,
    )
    assert _error_codes(sweep) == ["override_not_applied"]


def test_fixed_worker_capacity_warning():
    recommendation = _recommendation(
        harness="inference-perf", profile="sanity_random.yaml"
    )
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[4]))
    )
    assert sweep.treatments
    warnings = [
        item for item in sweep.diagnostics if item.code == "fixed_worker_capacity"
    ]
    assert warnings
    message = warnings[0].message
    assert "configured worker count" in message
    assert "not a measured harness capacity" in message
    assert "num_workers * " not in message
    assert "worker_max_concurrency" not in message

    unpinned = generate_sweep(
        _recommendation(),
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[4])),
    )
    assert unpinned.treatments
    assert not any(
        item.code == "fixed_worker_capacity" for item in unpinned.diagnostics
    )


def test_long_treatment_names_are_bounded():
    sweep = generate_sweep(
        _recommendation(),
        SweepConfig(
            load=LoadSweep(kind="request_rate", levels=[0.123456789012345]),
            token_shape=TokenShapeSweep(
                input_tokens=[123456789012345678],
                output_tokens=[123456789012345678],
            ),
        ),
    )
    name = sweep.treatments[0]["name"]
    assert len(name) <= 56
    assert re.fullmatch(r"[a-z0-9-]+", name)


def test_run_command_and_manifest_carry_experiments():
    recommendation = _recommendation()
    execution_facts = _execution_facts()
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    run_command = render_run_command(recommendation, execution_facts, sweep=sweep)
    assert run_command.argv[-2:] == [
        "--experiments",
        sweep_experiments_path(execution_facts),
    ]
    assert "--experiments" in set(re.findall(r'"(--[a-z-]+)"', RUN_PY.read_text()))
    manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, run_command
    )
    assert (
        manifest["spec"]["template"]["spec"]["containers"][0]["args"][-2:]
        == (run_command.argv[-2:])
    )

    unchanged = render_run_command(recommendation, execution_facts)
    assert "--experiments" not in unchanged.argv


def test_workspace_writes_parseable_sweep(tmp_path):
    recommendation = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    execution_facts = _execution_facts(
        benchmark_workspace_volume=WorkspaceVolume(
            claim_name="pvc", mount_path=str(tmp_path)
        )
    )
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1, 2]))
    )
    run_command = render_run_command(recommendation, execution_facts, sweep=sweep)
    manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, run_command
    )
    session_root = tmp_path / "agent-sessions"
    first = write_agent_session_workspace(
        session_root,
        execution_facts,
        recommendation,
        run_command,
        manifest,
        sweep=sweep,
    )
    sweep_path = first / "sweep.yaml"
    assert str(sweep_path) == sweep_experiments_path(execution_facts)
    raw = sweep_path.read_text(encoding="utf-8")
    assert "&id" not in raw
    plan = parse_experiment(sweep_path)
    assert plan.run_treatments_count == 2
    assert plan.has_setup_phase is False
    assert plan.harness == "guidellm"
    assert plan.profile == "summarization_synthetic.yaml"

    contents = {path.name: path.read_bytes() for path in first.iterdir()}
    second = write_agent_session_workspace(
        session_root,
        execution_facts,
        recommendation,
        run_command,
        manifest,
        sweep=sweep,
    )
    assert {path.name: path.read_bytes() for path in second.iterdir()} == contents


def test_workspace_rejects_empty_foreign_or_mismatched_sweep(tmp_path):
    recommendation = _recommendation()
    other = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    execution_facts = _execution_facts()
    good = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    failed = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="concurrency", levels=[2]))
    )
    plain = render_run_command(recommendation, execution_facts)
    manifest = render_benchmark_job_manifest(recommendation, execution_facts, plain)

    with pytest.raises(ValueError):
        render_run_command(recommendation, execution_facts, sweep=failed)
    with pytest.raises(ValueError):
        render_run_command(other, execution_facts, sweep=good)
    with pytest.raises(ValueError):
        render_run_command(
            recommendation, execution_facts, experiments_file="/tmp/sweep.yaml"
        )

    swept = render_run_command(recommendation, execution_facts, sweep=good)
    with pytest.raises(ValueError):
        write_agent_session_workspace(
            tmp_path, execution_facts, recommendation, plain, manifest, sweep=good
        )
    with pytest.raises(ValueError):
        write_agent_session_workspace(
            tmp_path, execution_facts, recommendation, swept, manifest
        )
    assert not (tmp_path / execution_facts.benchmark_session_id).exists()


def test_render_profiles_step_applies_generated_sweep(tmp_path):
    recommendation = _recommendation()
    execution_facts = _execution_facts()
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[3]))
    )
    run_command = render_run_command(recommendation, execution_facts, sweep=sweep)
    manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, run_command
    )
    session = write_agent_session_workspace(
        tmp_path / "sessions",
        execution_facts,
        recommendation,
        run_command,
        manifest,
        sweep=sweep,
    )
    stack = tmp_path / "stack"
    stack.mkdir()
    (stack / "config.yaml").write_text(
        yaml.safe_dump(
            {"harness": {"name": "inference-perf"}, "namespace": {"name": "bench"}}
        ),
        encoding="utf-8",
    )
    context = _Context(
        workspace=tmp_path / "workspace",
        base_dir=PROJECT_ROOT,
        harness_name="inference-perf",
        harness_profile="chatbot_synthetic.yaml",
        experiment_treatments_file=str(session / "sweep.yaml"),
        model_name="a-model",
        deployed_endpoints={"stack": "http://endpoint"},
    )
    result = RenderProfilesStep().execute(context, stack)
    assert result.success, result.errors
    rendered = (
        context.workload_profiles_dir()
        / "inference-perf"
        / "chatbot_synthetic-rate3.yaml"
    )
    profile = yaml.safe_load(rendered.read_text(encoding="utf-8"))
    assert profile["load"]["stages"] == [{"rate": 3, "duration": 120}]
    assert not any("Treatment" in message for message in context.logger.messages)


def test_generate_sweep_does_not_mutate_caller_config():
    levels = [1, 2]
    config = SweepConfig(load=LoadSweep(kind="request_rate", levels=levels))
    before = copy.deepcopy(config.model_dump())
    generate_sweep(_recommendation(), config)
    assert config.model_dump() == before
    assert levels == [1, 2]


def test_primary_sweep_cannot_attach_to_fallback_profile(tmp_path):
    primary = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    sweep = generate_sweep(
        primary, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    assert sweep.workload_profile == "summarization_synthetic.yaml"

    guidellm_dir = tmp_path / "workload" / "profiles" / "guidellm"
    guidellm_dir.mkdir(parents=True)
    source = PROJECT_ROOT / "workload" / "profiles" / "guidellm"
    (guidellm_dir / "sanity_concurrent.yaml.in").write_text(
        (source / "sanity_concurrent.yaml.in").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    spec_dir = tmp_path / "config" / "specification" / "guides"
    spec_dir.mkdir(parents=True)
    (spec_dir / "optimized-baseline.yaml.j2").write_text(
        "base_dir: {}\n", encoding="utf-8"
    )
    fallback = recommend(
        RecommendationFacts(workload_intent=WorkloadIntent.BATCH_THROUGHPUT),
        base_dir=tmp_path,
    )
    assert fallback.recommendation_id == primary.recommendation_id
    assert fallback.selected.workload_profile == "sanity_concurrent.yaml"
    assert any(
        item.code == "workload_profile_fallback" for item in fallback.diagnostics
    )

    with pytest.raises(ValueError, match="workload profile"):
        require_usable_sweep(sweep, fallback)
    with pytest.raises(ValueError, match="workload profile"):
        render_run_command(fallback, _execution_facts(), sweep=sweep)

    mismatched_harness = primary.model_copy(
        update={
            "selected": primary.selected.model_copy(
                update={"harness": "inference-perf"}
            )
        }
    )
    with pytest.raises(ValueError, match="harness"):
        require_usable_sweep(sweep, mismatched_harness)

    failed = generate_sweep(
        primary, SweepConfig(load=LoadSweep(kind="concurrency", levels=[2]))
    )
    assert failed.treatments == []
    with pytest.raises(ValueError, match="error diagnostics"):
        require_usable_sweep(failed, primary)


def test_workspace_rejects_mismatched_manifest_and_experiments_path(tmp_path):
    recommendation = _recommendation()
    execution_facts = _execution_facts()
    sweep = generate_sweep(
        recommendation, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    swept = render_run_command(recommendation, execution_facts, sweep=sweep)
    plain = render_run_command(recommendation, execution_facts)
    swept_manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, swept
    )
    plain_manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, plain
    )
    session_root = tmp_path / "sessions"

    with pytest.raises(ValueError, match="arguments"):
        write_agent_session_workspace(
            session_root,
            execution_facts,
            recommendation,
            swept,
            plain_manifest,
            sweep=sweep,
        )
    other_session = list(swept.argv)
    other_session[-1] = "/workspace/agent-sessions/other-session/sweep.yaml"
    with pytest.raises(ValueError, match="does not match"):
        write_agent_session_workspace(
            session_root,
            execution_facts,
            recommendation,
            AgentRenderedRunCommand(
                argv=other_session, rendered=" ".join(other_session)
            ),
            swept_manifest,
            sweep=sweep,
        )
    assert not (session_root / execution_facts.benchmark_session_id).exists()

    custom = render_run_command(
        recommendation,
        execution_facts,
        sweep=sweep,
        experiments_file="/mnt/caller/custom-sweep.yaml",
    )
    custom_manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, custom
    )
    written = write_agent_session_workspace(
        session_root,
        execution_facts,
        recommendation,
        custom,
        custom_manifest,
        sweep=sweep,
    )
    assert (written / "sweep.yaml").is_file()
    assert custom.argv[-1] == "/mnt/caller/custom-sweep.yaml"


def test_non_sweep_workspace_still_requires_matching_manifest(tmp_path):
    recommendation = _recommendation()
    execution_facts = _execution_facts()
    plain = render_run_command(recommendation, execution_facts)
    manifest = render_benchmark_job_manifest(recommendation, execution_facts, plain)
    session = write_agent_session_workspace(
        tmp_path, execution_facts, recommendation, plain, manifest
    )
    assert {path.name for path in session.iterdir()} == {
        "recommendation.yaml",
        "run-command.txt",
        "run-command.json",
        "benchmark-job.yaml",
    }

    broken = copy.deepcopy(manifest)
    broken["spec"]["template"]["spec"]["containers"][0]["args"] = ["run"]
    with pytest.raises(ValueError, match="arguments"):
        write_agent_session_workspace(
            tmp_path / "other",
            execution_facts,
            recommendation,
            plain,
            broken,
        )
    assert not (tmp_path / "other" / execution_facts.benchmark_session_id).exists()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda levels: levels.extend(range(2, 66)),
        lambda levels: levels.append(-1),
        lambda levels: levels.append(0),
        lambda levels: levels.append(float("nan")),
        lambda levels: levels.append(float("inf")),
        lambda levels: levels.append(1),
    ],
)
def test_generate_sweep_revalidates_in_place_mutations(mutate):
    config = SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    mutate(config.load.levels)
    mutated = list(config.load.levels)
    with pytest.raises(ValidationError):
        generate_sweep(_recommendation(), config)
    assert config.load.levels == mutated

    concurrent = SweepConfig(load=LoadSweep(kind="concurrency", levels=[2]))
    concurrent.load.levels.append(1.5)
    with pytest.raises(ValidationError):
        generate_sweep(
            _recommendation(harness="inference-perf", profile="random_concurrent.yaml"),
            concurrent,
        )

    tokens = SweepConfig(token_shape=TokenShapeSweep(input_tokens=[128]))
    tokens.token_shape.input_tokens.append(-8)
    with pytest.raises(ValidationError):
        generate_sweep(_recommendation(), tokens)


def test_high_precision_treatment_names_stay_distinct():
    sweep = generate_sweep(
        _recommendation(),
        SweepConfig(
            load=LoadSweep(
                kind="request_rate", levels=[1.0000001, 1.0000002, 0.0000001]
            )
        ),
    )
    names = [item["name"] for item in sweep.treatments]
    assert len(set(names)) == 3
    assert names[0] != "rate1"
    assert names[1] != "rate1"
    assert names[2] != "rate0"
    assert all(re.fullmatch(r"[a-z0-9-]+", name) for name in names)
    assert sweep.treatments[0]["load.stages"][0]["rate"] == 1.0000001
    assert sweep.treatments[1]["load.stages"][0]["rate"] == 1.0000002
    assert sweep.treatments[2]["load.stages"][0]["rate"] == 0.0000001

    ordinary = generate_sweep(
        _recommendation(),
        SweepConfig(load=LoadSweep(kind="request_rate", levels=[1, 0.5, 0.1, 0.2])),
    )
    assert [item["name"] for item in ordinary.treatments] == [
        "rate1",
        "rate0p5",
        "rate0p1",
        "rate0p2",
    ]
    concurrent = generate_sweep(
        _recommendation(harness="inference-perf", profile="random_concurrent.yaml"),
        SweepConfig(load=LoadSweep(kind="concurrency", levels=[4])),
    )
    assert concurrent.treatments[0]["name"] == "conc4"

    long_sweep = generate_sweep(
        _recommendation(),
        SweepConfig(
            load=LoadSweep(kind="request_rate", levels=[1.0000001000000001]),
            token_shape=TokenShapeSweep(
                input_tokens=[123456789012345678],
                output_tokens=[123456789012345678],
            ),
        ),
    )
    name = long_sweep.treatments[0]["name"]
    assert len(name) <= 56
    assert re.fullmatch(r"[a-z0-9-]+", name)


def test_render_profiles_step_applies_generated_guidellm_sweep(tmp_path):
    recommendation = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    execution_facts = _execution_facts()
    sweep = generate_sweep(
        recommendation,
        SweepConfig(
            load=LoadSweep(kind="request_rate", levels=[2]),
            token_shape=TokenShapeSweep(input_tokens=[512], output_tokens=[64]),
        ),
    )
    run_command = render_run_command(recommendation, execution_facts, sweep=sweep)
    manifest = render_benchmark_job_manifest(
        recommendation, execution_facts, run_command
    )
    session = write_agent_session_workspace(
        tmp_path / "sessions",
        execution_facts,
        recommendation,
        run_command,
        manifest,
        sweep=sweep,
    )
    plan = parse_experiment(session / "sweep.yaml")
    assert plan.run_treatments_count == 1
    assert plan.harness == "guidellm"
    assert plan.profile == "summarization_synthetic.yaml"

    stack = tmp_path / "stack"
    stack.mkdir()
    (stack / "config.yaml").write_text(
        yaml.safe_dump(
            {"harness": {"name": "guidellm"}, "namespace": {"name": "bench"}}
        ),
        encoding="utf-8",
    )
    context = _Context(
        workspace=tmp_path / "workspace",
        base_dir=PROJECT_ROOT,
        harness_name="guidellm",
        harness_profile="summarization_synthetic.yaml",
        experiment_treatments_file=str(session / "sweep.yaml"),
        model_name="a-model",
        deployed_endpoints={"stack": "http://endpoint"},
    )
    result = RenderProfilesStep().execute(context, stack)
    assert result.success, result.errors
    rendered = (
        context.workload_profiles_dir()
        / "guidellm"
        / "summarization_synthetic-rate2-in512-out64.yaml"
    )
    profile = yaml.safe_load(rendered.read_text(encoding="utf-8"))
    assert profile["spec"]["profile"]["rate"] == 2
    assert profile["spec"]["data"][0]["prompt_tokens"] == 512
    assert profile["spec"]["data"][0]["prompt_tokens_min"] == 512
    assert profile["spec"]["data"][0]["prompt_tokens_max"] == 512
    assert profile["spec"]["data"][0]["prompt_tokens_stdev"] is None
    assert profile["spec"]["data"][0]["output_tokens"] == 64
    assert not any("Treatment" in message for message in context.logger.messages)


def test_sweep_ids_include_selected_profile(tmp_path):
    primary = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    config = SweepConfig(token_shape=TokenShapeSweep(input_tokens=[512]))
    first = generate_sweep(primary, config)
    second = generate_sweep(primary, config)
    assert first.sweep_id == second.sweep_id
    changed = generate_sweep(
        primary, SweepConfig(token_shape=TokenShapeSweep(input_tokens=[256]))
    )
    assert changed.sweep_id != first.sweep_id

    guidellm_dir = tmp_path / "workload" / "profiles" / "guidellm"
    guidellm_dir.mkdir(parents=True)
    source = PROJECT_ROOT / "workload" / "profiles" / "guidellm"
    (guidellm_dir / "sanity_concurrent.yaml.in").write_text(
        (source / "sanity_concurrent.yaml.in").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    spec_dir = tmp_path / "config" / "specification" / "guides"
    spec_dir.mkdir(parents=True)
    (spec_dir / "optimized-baseline.yaml.j2").write_text(
        "base_dir: {}\n", encoding="utf-8"
    )
    fallback = recommend(
        RecommendationFacts(workload_intent=WorkloadIntent.BATCH_THROUGHPUT),
        base_dir=tmp_path,
    )
    assert fallback.recommendation_id == primary.recommendation_id
    fallback_sweep = generate_sweep(fallback, config, base_dir=tmp_path)
    assert fallback_sweep.treatments
    assert first.treatments != fallback_sweep.treatments
    assert fallback_sweep.sweep_id != first.sweep_id


def test_workspace_rejects_cross_recommendation_run_commands(tmp_path):
    execution_facts = _execution_facts()
    inference = _recommendation()
    guidellm = _recommendation(WorkloadIntent.BATCH_THROUGHPUT)
    inference_sweep = generate_sweep(
        inference, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    guidellm_sweep = generate_sweep(
        guidellm, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    guidellm_command = render_run_command(
        guidellm, execution_facts, sweep=guidellm_sweep
    )
    guidellm_manifest = render_benchmark_job_manifest(
        guidellm, execution_facts, guidellm_command
    )
    session_root = tmp_path / "sessions"

    with pytest.raises(ValueError, match="run command does not match"):
        write_agent_session_workspace(
            session_root,
            execution_facts,
            inference,
            guidellm_command,
            guidellm_manifest,
            sweep=inference_sweep,
        )

    other_profile = _recommendation(
        harness="inference-perf", profile="sanity_random.yaml"
    )
    other_sweep = generate_sweep(
        other_profile, SweepConfig(load=LoadSweep(kind="request_rate", levels=[1]))
    )
    other_command = render_run_command(
        other_profile, execution_facts, sweep=other_sweep
    )
    other_manifest = render_benchmark_job_manifest(
        other_profile, execution_facts, other_command
    )
    with pytest.raises(ValueError, match="run command does not match"):
        write_agent_session_workspace(
            session_root,
            execution_facts,
            inference,
            other_command,
            other_manifest,
            sweep=inference_sweep,
        )

    inference_command = render_run_command(
        inference, execution_facts, sweep=inference_sweep
    )
    mismatched_text = AgentRenderedRunCommand(
        argv=list(inference_command.argv),
        rendered="llmdbenchmark run",
    )
    inference_manifest = render_benchmark_job_manifest(
        inference, execution_facts, inference_command
    )
    with pytest.raises(ValueError, match="rendered text"):
        write_agent_session_workspace(
            session_root,
            execution_facts,
            inference,
            mismatched_text,
            inference_manifest,
            sweep=inference_sweep,
        )
    assert not (session_root / execution_facts.benchmark_session_id).exists()


def _render_context(tmp_path, **overrides):
    stack = tmp_path / "stack"
    stack.mkdir(parents=True, exist_ok=True)
    (stack / "config.yaml").write_text(
        yaml.safe_dump(
            {"harness": {"name": "inference-perf"}, "namespace": {"name": "bench"}}
        ),
        encoding="utf-8",
    )
    values = dict(
        workspace=tmp_path / "workspace",
        base_dir=PROJECT_ROOT,
        harness_name="inference-perf",
        harness_profile="chatbot_synthetic.yaml",
        model_name="a-model",
        deployed_endpoints={"stack": "http://endpoint"},
    )
    values.update(overrides)
    return stack, _Context(**values)


def test_missing_experiments_file_does_not_run_original_profile(tmp_path):
    missing = tmp_path / "missing" / "sweep.yaml"
    stack, context = _render_context(tmp_path, experiment_treatments_file=str(missing))
    result = RenderProfilesStep().execute(context, stack)
    assert result.success is False
    assert any("Experiments file not found" in error for error in result.errors)
    rendered_dir = context.workload_profiles_dir() / "inference-perf"
    assert not (rendered_dir / "chatbot_synthetic.yaml").exists()
    assert not (rendered_dir / "chatbot_synthetic-rate3.yaml").exists()

    from llmdbenchmark.cli import PhaseError, _require_existing_experiments_file

    with pytest.raises(PhaseError, match="experiments file not found"):
        _require_existing_experiments_file(str(missing))
    _require_existing_experiments_file(None)


def test_render_profiles_keeps_default_and_setup_only_runs(tmp_path):
    stack, context = _render_context(tmp_path)
    result = RenderProfilesStep().execute(context, stack)
    assert result.success, result.errors
    profile = yaml.safe_load(
        (
            context.workload_profiles_dir()
            / "inference-perf"
            / "chatbot_synthetic.yaml"
        ).read_text(encoding="utf-8")
    )
    assert [stage["rate"] for stage in profile["load"]["stages"]] == [1, 2, 4, 8]

    setup_only = tmp_path / "setup-only.yaml"
    setup_only.write_text("setup:\n  treatments:\n    - name: t1\n", encoding="utf-8")
    stack, context = _render_context(
        tmp_path / "setup", experiment_treatments_file=str(setup_only)
    )
    result = RenderProfilesStep().execute(context, stack)
    assert result.success, result.errors
    setup_profile = yaml.safe_load(
        (
            context.workload_profiles_dir()
            / "inference-perf"
            / "chatbot_synthetic.yaml"
        ).read_text(encoding="utf-8")
    )
    assert [stage["rate"] for stage in setup_profile["load"]["stages"]] == [1, 2, 4, 8]

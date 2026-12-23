"""Trace replay from S3 (#2305).

``harness.envFromSecrets`` gives the harness pod Secret-backed variables (object-store
credentials) without putting a value in the pod spec, and ``run --dataset s3://...``
reaches inference-perf's otel_trace_replay as the trace source instead of a local
directory nothing downloads into.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.steps.step_05_render_profiles import (
    RenderProfilesStep,
    point_trace_replay_at_s3,
)
from llmdbenchmark.run.steps.step_07_deploy_harness import (
    DeployHarnessStep,
    harness_env_from_secrets,
)

_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATE = (_ROOT / "config/templates/jinja/20_harness_pod.yaml.j2").read_text()
_SECRET_VALUE = "not-a-real-secret-access-key"  # pragma: allowlist secret
_S3_ENV = [
    {"name": "AWS_ACCESS_KEY_ID", "secretName": "s3-creds"},
    {
        "name": "AWS_SECRET_ACCESS_KEY",
        "secretName": "s3-creds",
        "key": "secret_access_key",
    },
]


def _values(env_from_secrets: list | None = None) -> dict[str, Any]:
    harness: dict[str, Any] = {
        "name": "inference-perf",
        "namespace": "bench",
        "podLabel": "llmdbench-harness-launcher",
        "resources": {"cpu": "1", "memory": "1Gi"},
        "inferencePerf": {"rayonNumThreads": "1"},
        "extraEnvVars": [{"name": "AWS_ENDPOINT_URL_S3", "value": "https://s3.test"}],
    }
    if env_from_secrets is not None:
        harness["envFromSecrets"] = env_from_secrets
    return {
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
        "harness": harness,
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


def _render(values: dict) -> str:
    return DeployHarnessStep._render_template(_TEMPLATE, values)


def _env(rendered: str) -> list[dict]:
    return yaml.safe_load(rendered)["spec"]["containers"][0]["env"]


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def log_warning(self, msg: str, **_: Any) -> None:
        self.warnings.append(msg)

    def __getattr__(self, _name: str) -> Any:
        return lambda *_a, **_k: None


# --- harness.envFromSecrets: pod -----------------------------------------------


@pytest.mark.parametrize("setting", [None, []])
def test_unset_renders_the_same_pod_as_before(setting: list | None) -> None:
    """The shipped default ([]) and an absent setting render byte-identically."""
    rendered = _render(_values(setting))
    assert rendered == _render(_values(None))
    assert "secretKeyRef" not in rendered


def test_entries_render_as_secret_key_refs_only() -> None:
    rendered = _render(_values(_S3_ENV))
    added = [
        e for e in _env(rendered) if e["name"].startswith("AWS_") and "value" not in e
    ]
    assert added == [
        {
            "name": "AWS_ACCESS_KEY_ID",
            "valueFrom": {
                "secretKeyRef": {"name": "s3-creds", "key": "AWS_ACCESS_KEY_ID"}
            },
        },
        {
            "name": "AWS_SECRET_ACCESS_KEY",
            "valueFrom": {
                "secretKeyRef": {"name": "s3-creds", "key": "secret_access_key"}
            },
        },
    ]
    # Everything else is exactly the unset render.
    rest = [e for e in _env(rendered) if e not in added]
    assert rest == _env(_render(_values(None)))


def test_defaults_and_schema_accept_the_setting() -> None:
    from llmdbenchmark.parser.config_schema import HarnessConfig

    defaults = yaml.safe_load(
        (_ROOT / "config/templates/values/defaults.yaml").read_text()
    )
    assert defaults["harness"]["envFromSecrets"] == []
    harness = dict(defaults["harness"], envFromSecrets=_S3_ENV)
    assert [e.name for e in HarnessConfig(**harness).envFromSecrets] == [
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
    ]


def test_helper_defaults_key_to_name() -> None:
    assert harness_env_from_secrets({"harness": {"envFromSecrets": _S3_ENV}}) == [
        {
            "name": "AWS_ACCESS_KEY_ID",
            "secretName": "s3-creds",
            "key": "AWS_ACCESS_KEY_ID",
        },
        {
            "name": "AWS_SECRET_ACCESS_KEY",
            "secretName": "s3-creds",
            "key": "secret_access_key",
        },
    ]
    assert harness_env_from_secrets({}) == []


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ({"name": "LLMDBENCH_S3_KEY", "secretName": "s"}, "LLMDBENCH_"),
        ({"name": "AWS KEY", "secretName": "s"}, "not a valid variable name"),
        ({"name": "AWS_ACCESS_KEY_ID"}, "secretName"),
        ("AWS_ACCESS_KEY_ID", "map"),
    ],
)
def test_helper_rejects_unsafe_entries(entry: Any, match: str) -> None:
    """LLMDBENCH_* names would be printed by the launcher's env dump."""
    with pytest.raises(ValueError, match=match):
        harness_env_from_secrets({"harness": {"envFromSecrets": [entry]}})


def test_launcher_env_dump_only_prints_llmdbench_variables() -> None:
    launcher = (_ROOT / "build/llm-d-benchmark.sh").read_text()
    assert "env | grep ^LLMDBENCH | grep -v BASE64 | sort" in launcher


# --- harness.envFromSecrets: nok8s ----------------------------------------------


class _Result:
    def __init__(self, stdout: str = "") -> None:
        self.success = True
        self.stdout = stdout
        self.stderr = ""
        self.dry_run = False


class _Command:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.stdins: list[str] = []

    def execute(self, command: str, *_: Any, **kwargs: Any) -> _Result:
        self.commands.append(command)
        self.stdins.append(kwargs.get("stdin") or "")
        return _Result("exited 0\n" if " inspect " in command else "")


def test_nok8s_forwards_set_variables_by_name_only(monkeypatch, tmp_path: Path) -> None:
    from llmdbenchmark.run.steps.step_07_deploy_harness_local import (
        DeployHarnessLocalStep,
    )

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _SECRET_VALUE)
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    stack_path = tmp_path / "plan" / "stack"
    stack_path.mkdir(parents=True)
    (stack_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "model": {"name": "test-model"},
                "images": {"benchmark": {"repository": "r", "tag": "t"}},
                "harness": {
                    "name": "inference-perf",
                    "experimentProfile": "sanity_random.yaml",
                    "envFromSecrets": _S3_ENV,
                },
                "nok8s": {"hfTokenEnv": "HUGGING_FACE_HUB_TOKEN"},
            }
        )
    )
    cmd = _Command()
    logger = _Logger()
    context = ExecutionContext(
        plan_dir=tmp_path / "plan",
        workspace=tmp_path,
        base_dir=_ROOT,
        deployed_methods=["nok8s"],
        container_runtime="docker",
        logger=logger,
        cmd=cmd,
        harness_parallelism=1,
    )
    context.deployed_endpoints["stack"] = "http://localhost:8081"
    context.run_results_dir().mkdir(parents=True, exist_ok=True)

    assert DeployHarnessLocalStep().execute(context, stack_path).success

    runs = [c for c in cmd.commands if " run -d --name " in c]
    assert len(runs) == 1
    assert "-e AWS_SECRET_ACCESS_KEY " in runs[0]
    assert "AWS_ACCESS_KEY_ID" not in runs[0]
    assert any("AWS_ACCESS_KEY_ID is not set" in w for w in logger.warnings)
    assert all(_SECRET_VALUE not in c for c in cmd.commands)
    assert all(_SECRET_VALUE not in s for s in cmd.stdins)


# --- --dataset s3:// -------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("s3://bucket/traces/", {"trace_directory": "s3://bucket/traces/"}),
        (
            "s3://bucket/traces/a.jsonl.zst",
            {"trace_files": ["s3://bucket/traces/a.jsonl.zst"]},
        ),
        (
            "s3://bucket/traces/*.jsonl.zst",
            {"trace_files": ["s3://bucket/traces/*.jsonl.zst"]},
        ),
    ],
)
def test_otel_profile_gets_the_s3_uri(url: str, expected: dict) -> None:
    profile = {
        "data": {
            "type": "otel_trace_replay",
            "otel_trace_replay": {
                "trace_directory": "/requests/datasets",
                "hf_dataset_path": "org/name",
                "skip_invalid_files": True,
            },
        }
    }
    assert point_trace_replay_at_s3(profile, url) is True
    assert profile["data"]["otel_trace_replay"] == {
        "skip_invalid_files": True,
        **expected,
    }


@pytest.mark.parametrize("data_type", ["weka_trace_replay", "tracelab_trace_replay"])
def test_local_only_trace_types_are_refused(data_type: str) -> None:
    with pytest.raises(ValueError, match="reads only local files"):
        point_trace_replay_at_s3({"data": {"type": data_type}}, "s3://b/t/")


def test_non_trace_profiles_are_left_alone() -> None:
    profile = {"data": {"type": "random"}}
    assert point_trace_replay_at_s3(profile, "s3://b/t/") is False
    assert profile == {"data": {"type": "random"}}


class _Context:
    def __init__(self, tmp_path: Path, dataset_url: str | None, **kw: Any) -> None:
        self.workspace = tmp_path / "workspace"
        self.base_dir = _ROOT
        self.workload_file_path = None
        self.harness_name = kw.get("harness_name", "inference-perf")
        self.harness_profile = kw.get("profile", "otel_traces.yaml")
        self.deployed_endpoints: dict[str, str] = {}
        self.model_name = "test-model"
        self.dataset_url = dataset_url
        self.dry_run = False
        self.harness_debug = False
        self.experiment_treatments_file = None
        self.profile_overrides = kw.get("overrides")
        self.experiment_treatments = None
        self.logger = _Logger()

    def workload_profiles_dir(self) -> Path:
        path = self.workspace / "workload" / "profiles"
        path.mkdir(parents=True, exist_ok=True)
        return path


def _stack(tmp_path: Path, harness: str = "inference-perf") -> Path:
    stack_path = tmp_path / "stack"
    stack_path.mkdir()
    (stack_path / "config.yaml").write_text(
        yaml.safe_dump({"harness": {"name": harness}, "namespace": {"name": "bench"}})
    )
    return stack_path


def _rendered(context: _Context, name: str, harness: str = "inference-perf") -> dict:
    path = context.workload_profiles_dir() / harness / name
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_step_05_hands_an_s3_prefix_to_otel_trace_replay(tmp_path: Path) -> None:
    """Regression: before #2305 the profile pointed at an empty /requests/datasets."""
    context = _Context(tmp_path, "s3://bucket/traces/")
    assert RenderProfilesStep().execute(context, _stack(tmp_path)).success
    replay = _rendered(context, "otel_traces.yaml")["data"]["otel_trace_replay"]
    assert replay["trace_directory"] == "s3://bucket/traces/"
    assert "trace_files" not in replay


def test_step_05_hands_an_s3_object_to_otel_trace_replay(tmp_path: Path) -> None:
    context = _Context(
        tmp_path,
        "s3://bucket/traces/a.jsonl.zst",
        overrides="load.stages.0.num_sessions=2",
    )
    assert RenderProfilesStep().execute(context, _stack(tmp_path)).success
    profile = _rendered(context, "otel_traces-override.yaml")
    replay = profile["data"]["otel_trace_replay"]
    assert replay["trace_files"] == ["s3://bucket/traces/a.jsonl.zst"]
    assert "trace_directory" not in replay
    assert profile["load"]["stages"][0]["num_sessions"] == 2


def test_step_05_fails_for_weka_with_s3(tmp_path: Path) -> None:
    context = _Context(tmp_path, "s3://bucket/traces/", profile="weka_traces.yaml")
    result = RenderProfilesStep().execute(context, _stack(tmp_path))
    assert not result.success
    assert "reads only local files" in result.errors[0]


def test_step_05_warns_when_the_profile_ignores_the_dataset(tmp_path: Path) -> None:
    context = _Context(tmp_path, "s3://bucket/traces/", profile="sanity_random.yaml")
    assert RenderProfilesStep().execute(context, _stack(tmp_path)).success
    assert any("is not used" in w for w in context.logger.warnings)


def test_step_05_keeps_local_datasets_and_other_harnesses(tmp_path: Path) -> None:
    context = _Context(tmp_path, "/data/traces/")
    assert RenderProfilesStep().execute(context, _stack(tmp_path)).success
    replay = _rendered(context, "otel_traces.yaml")["data"]["otel_trace_replay"]
    assert replay["trace_directory"] == "/data/traces/"

    # aiperf downloads a single s3 object itself into /requests/datasets.
    aiperf_tmp = tmp_path / "aiperf"
    aiperf_tmp.mkdir()
    context = _Context(
        aiperf_tmp,
        "s3://bucket/data/set.jsonl",
        harness_name="aiperf",
        profile="dataset.yaml",
    )
    assert RenderProfilesStep().execute(context, _stack(aiperf_tmp, "aiperf")).success
    profile = _rendered(context, "dataset.yaml", "aiperf")
    assert profile["input-file"] == "/requests/datasets/set.jsonl"


# --- launcher --------------------------------------------------------------------


def _launcher_dataset_block() -> str:
    launcher = (_ROOT / "build/llm-d-benchmark.sh").read_text()
    start = launcher.index("if [[ ! -z $LLMDBENCH_RUN_DATASET_DIR ]]")
    end = launcher.index("env | grep ^LLMDBENCH")
    return launcher[start:end]


@pytest.mark.parametrize(
    ("url", "fetched"),
    [("s3://bucket/traces/", False), ("https://example.test/d.json", True)],
)
def test_launcher_runs_wget_only_for_non_s3_urls(
    tmp_path: Path, url: str, fetched: bool
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "wget.log"
    (bin_dir / "wget").write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    (bin_dir / "wget").chmod(0o755)
    subprocess.run(
        ["bash", "-c", _launcher_dataset_block()],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LLMDBENCH_RUN_DATASET_URL": url,
            "LLMDBENCH_RUN_DATASET_DIR": str(tmp_path / "datasets"),
        },
        check=True,
    )
    assert log.exists() is fetched


@pytest.mark.parametrize(
    "url",
    [
        "s3://bucket/traces/",
        "s3://bucket/day 1/traces.jsonl",
        "https://example.test/traces.jsonl?version=3&format=raw",
    ],
)
def test_dataset_url_reaches_the_harness_environment_whole(url: str) -> None:
    command = DeployHarnessStep._build_harness_command(
        harness_executable="llm-d-benchmark.sh",
        profile_name="otel_traces.yaml",
        harness_name="inference-perf",
        results_dir="/requests/e1_1",
        entrypoint="true",
        dataset_url=url,
    )

    probe = subprocess.run(
        ["sh", "-c", f'{command}; printf %s "$LLMDBENCH_RUN_DATASET_URL"'],
        capture_output=True,
        text=True,
        check=True,
    )

    assert probe.stdout == url

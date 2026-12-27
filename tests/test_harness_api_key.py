"""harness.apiKeySecret: the harness sends an endpoint API key without exposing it.

The key reaches the harness pod only through a ``secretKeyRef`` and reaches
inference-perf only through its in-process ``sys.argv``. Unset, nothing changes.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.steps import step_07_deploy_harness as step07
from llmdbenchmark.run.steps.step_07_deploy_harness import (
    DeployHarnessStep,
    _TreatmentSpec,
)

_ROOT = Path(__file__).resolve().parents[1]
_HARNESSES = _ROOT / "workload" / "harnesses"
_TEMPLATE = (_ROOT / "config/templates/jinja/20_harness_pod.yaml.j2").read_text()
_ENV = "HARNESS_API_KEY"
_KEY = "sk-test-not-a-real-key"  # pragma: allowlist secret


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _HARNESSES / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _values(api_key_secret: dict | None = None) -> dict[str, Any]:
    harness: dict[str, Any] = {
        "name": "inference-perf",
        "namespace": "bench",
        "podLabel": "llmdbench-harness-launcher",
        "resources": {"cpu": "1", "memory": "1Gi"},
        "inferencePerf": {"rayonNumThreads": "1"},
    }
    if api_key_secret is not None:
        harness["apiKeySecret"] = api_key_secret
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


# --- pod rendering -----------------------------------------------------------


@pytest.mark.parametrize("secret", [None, {"name": "", "key": "api-key"}])
def test_unset_renders_the_same_pod_as_before(secret: dict | None) -> None:
    """The shipped default (empty name) and an absent setting render alike."""
    rendered = _render(_values(secret))
    assert rendered == _render(_values(None))
    assert _ENV not in rendered
    assert "secretKeyRef" not in rendered


def test_set_adds_only_a_secret_key_ref() -> None:
    rendered = _render(_values({"name": "litellm-staging", "key": "key"}))
    entries = [e for e in _env(rendered) if e["name"] == _ENV]
    assert entries == [
        {
            "name": _ENV,
            "valueFrom": {"secretKeyRef": {"name": "litellm-staging", "key": "key"}},
        }
    ]
    # The rest of the pod is exactly the unset render plus this entry.
    without = [e for e in _env(rendered) if e["name"] != _ENV]
    assert without == _env(_render(_values(None)))


def test_variable_name_stays_out_of_the_entrypoint_env_dump() -> None:
    """llm-d-benchmark.sh prints every LLMDBENCH_* variable to the pod log."""
    entrypoint = (_ROOT / "build/llm-d-benchmark.sh").read_text()
    assert "env | grep ^LLMDBENCH" in entrypoint
    assert not _ENV.startswith("LLMDBENCH")


def test_step_07_pod_carries_the_secret_key_ref(monkeypatch, tmp_path: Path) -> None:
    """Render through step 07 itself, the path that applies the pod."""
    monkeypatch.setattr(step07, "wait_for_pods_by_selector", lambda *_a, **_k: [])
    monkeypatch.setattr(step07, "wait_for_harness_sentinels", lambda *_a, **_k: [])
    monkeypatch.setattr(step07, "delete_pods_by_names", lambda *_a, **_k: None)
    monkeypatch.setattr(
        DeployHarnessStep,
        "_collect_treatment_results_discovery",
        staticmethod(lambda *_a, **_k: (None, {}, [])),
    )
    applied: list[str] = []

    class _Applied:
        success = True
        stdout = ""
        stderr = ""

    class _KubeCmd:
        def kube(self, *args: str, **_: Any) -> _Applied:
            if args[0] == "apply":
                applied.append(Path(args[2]).read_text())
            return _Applied()

    plan_config = _values({"name": "litellm-staging", "key": "key"})
    spec = _TreatmentSpec(
        treatment=None,
        index=1,
        total=1,
        group=None,
        cmd=_KubeCmd(),
        plan_config=plan_config,
        harness_name="inference-perf",
        harness_ns="bench",
        deploy_namespace="bench",
        endpoint_url="http://endpoint",
        model_label="model",
        model_name="test-model",
        stack_type="llm-d",
        profile_name="sanity_random.yaml",
        profile_mounts=["inference-perf"],
        results_dir_prefix="/requests",
        harness_executable="llm-d-benchmark.sh",
        template_content=_TEMPLATE,
        pod_label="llmdbench-harness-launcher",
        parallelism=1,
        timeout=600,
    )

    class _Logger:
        def __getattr__(self, _name: str) -> Any:
            return lambda *_a, **_k: None

    context = ExecutionContext(plan_dir=tmp_path, workspace=tmp_path, logger=_Logger())
    context.run_dir().mkdir(parents=True, exist_ok=True)

    DeployHarnessStep()._run_treatment(spec, context)

    assert len(applied) == 1
    entries = [e for e in _env(applied[0]) if e["name"] == _ENV]
    assert entries == [
        {
            "name": _ENV,
            "valueFrom": {"secretKeyRef": {"name": "litellm-staging", "key": "key"}},
        }
    ]


def test_schema_accepts_the_setting() -> None:
    from llmdbenchmark.parser.config_schema import HarnessApiKeySecretConfig

    assert HarnessApiKeySecretConfig(name="s", key="k").name == "s"
    defaults = yaml.safe_load(
        (_ROOT / "config/templates/values/defaults.yaml").read_text()
    )
    assert defaults["harness"]["apiKeySecret"] == {"name": "", "key": "api-key"}


# --- argv injection ----------------------------------------------------------


@pytest.fixture
def api_key_module(monkeypatch):
    module = _load("inference_perf_api_key")
    monkeypatch.setattr(module, "_redacts_api_key", lambda: True)
    return module


def test_argv_unchanged_without_the_variable(api_key_module) -> None:
    argv = ["-c", "--config_file", "p.yaml"]
    api_key_module.add_to_argv(argv, {})
    assert argv == ["-c", "--config_file", "p.yaml"]


def test_argv_gets_the_flag_when_the_variable_is_set(api_key_module) -> None:
    argv = ["-c", "--config_file", "p.yaml"]
    api_key_module.add_to_argv(argv, {_ENV: _KEY})
    assert argv == ["-c", "--config_file", "p.yaml", "--server.api_key", _KEY]


def test_empty_key_stops_the_run(api_key_module) -> None:
    argv: list[str] = []
    with pytest.raises(SystemExit, match="empty"):
        api_key_module.add_to_argv(argv, {_ENV: ""})
    assert argv == []


def test_inference_perf_without_redaction_stops_the_run(monkeypatch) -> None:
    """Before 0.7.1 inference-perf logs and saves the key in plain text."""
    module = _load("inference_perf_api_key")
    monkeypatch.setattr(module, "_redacts_api_key", lambda: False)
    argv: list[str] = []
    with pytest.raises(SystemExit, match="0.7.1") as raised:
        module.add_to_argv(argv, {_ENV: _KEY})
    assert argv == []
    assert _KEY not in str(raised.value)


def test_launch_line_never_puts_the_key_on_the_shell_command_line() -> None:
    script = (_HARNESSES / "inference-perf-llm-d-benchmark.sh").read_text()
    launch = next(
        line
        for line in script.splitlines()
        if line.startswith("python -m inference_perf_chat_multiturn")
    )
    assert "api_key" not in launch
    assert f"${_ENV}" not in script and "${" + _ENV not in script


@pytest.mark.parametrize("with_key", [False, True])
def test_adapter_main_passes_the_key_only_when_set(
    monkeypatch, tmp_path: Path, with_key: bool
) -> None:
    """The launch runs the adapter's main(): it must add the key to argv only when set."""
    stubs = tmp_path / "stubs"
    (stubs / "inference_perf" / "config").mkdir(parents=True)
    (stubs / "inference_perf" / "config" / "__init__.py").write_text("")
    (stubs / "inference_perf" / "config" / "redaction.py").write_text("")
    (stubs / "inference_perf" / "__init__.py").write_text(
        "import sys\nseen = []\ndef main_cli():\n    seen.append(list(sys.argv[1:]))\n"
    )
    monkeypatch.syspath_prepend(str(_HARNESSES))
    monkeypatch.syspath_prepend(str(stubs))
    for name in [m for m in sys.modules if m.split(".")[0] == "inference_perf"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(sys.modules, "inference_perf_api_key", raising=False)
    adapter = _load("inference_perf_chat_multiturn")
    monkeypatch.setattr(adapter, "apply_patch", lambda: None)
    monkeypatch.setattr(
        sys, "argv", ["inference_perf_chat_multiturn", "--config_file", "p.yaml"]
    )
    if with_key:
        monkeypatch.setenv(_ENV, _KEY)
    else:
        monkeypatch.delenv(_ENV, raising=False)
    try:
        adapter.main()
        seen = sys.modules["inference_perf"].seen
    finally:
        # Drop the stubs so later tests import the real inference-perf.
        for name in [m for m in sys.modules if m.split(".")[0] == "inference_perf"]:
            sys.modules.pop(name)
        sys.modules.pop("inference_perf_api_key", None)

    expected = ["--config_file", "p.yaml"]
    if with_key:
        expected += ["--server.api_key", _KEY]
    assert seen == [expected]


# --- client-side warm-up -----------------------------------------------------


def test_warmup_uses_the_harness_key(monkeypatch, tmp_path: Path) -> None:
    """The key is on inference-perf's argv, not in the config file warm-up reads."""
    from aiohttp import web

    module = _load("inference_perf_chat_multiturn")
    monkeypatch.setenv("LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR", str(tmp_path))
    config_file = tmp_path / "config.yaml"
    monkeypatch.setenv("LLMDBENCH_INFERENCE_PERF_CONFIG_FILE", str(config_file))
    monkeypatch.setenv(_ENV, _KEY)

    async def run() -> dict:
        received: list[dict] = []

        async def handler(request):
            received.append(dict(request.headers))
            return web.json_response({"choices": []})

        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        config_file.write_text(
            json.dumps({"server": {"base_url": f"http://127.0.0.1:{port}"}, "api": {}})
        )
        try:
            await module._warm_next_turn(
                {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                "session-0",
                1,
            )
        finally:
            await runner.cleanup()
        return received[0]

    headers = asyncio.run(run())
    assert headers["Authorization"] == f"Bearer {_KEY}"


# --- nok8s -------------------------------------------------------------------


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


@pytest.mark.parametrize("with_key", [False, True])
def test_nok8s_forwards_the_key_by_name_only(
    monkeypatch, tmp_path: Path, with_key: bool
) -> None:
    from llmdbenchmark.run.steps.step_07_deploy_harness_local import (
        DeployHarnessLocalStep,
    )

    if with_key:
        monkeypatch.setenv(_ENV, _KEY)
    else:
        monkeypatch.delenv(_ENV, raising=False)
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
                },
                "nok8s": {"hfTokenEnv": "HUGGING_FACE_HUB_TOKEN"},
            }
        )
    )
    cmd = _Command()

    class _Logger:
        def __getattr__(self, _name: str) -> Any:
            return lambda *_a, **_k: None

    context = ExecutionContext(
        plan_dir=tmp_path / "plan",
        workspace=tmp_path,
        base_dir=_ROOT,
        deployed_methods=["nok8s"],
        container_runtime="docker",
        logger=_Logger(),
        cmd=cmd,
        harness_parallelism=1,
    )
    context.deployed_endpoints["stack"] = "http://localhost:8081"
    context.run_results_dir().mkdir(parents=True, exist_ok=True)

    assert DeployHarnessLocalStep().execute(context, stack_path).success

    runs = [c for c in cmd.commands if " run -d --name " in c]
    assert len(runs) == 1
    assert (f"-e {_ENV} " in runs[0]) is with_key
    assert all(_KEY not in c for c in cmd.commands)
    assert all(_KEY not in s for s in cmd.stdins)  # local transport: inherited env

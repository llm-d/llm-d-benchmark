"""harness.apiKeySecret for every harness, not only inference-perf.

The harness pod gets the key as HARNESS_API_KEY. These tests pin how each
harness script passes it on, and that it never reaches a command line:
workload/harnesses/harness_api_key.sh (the shared helpers), aiperf_api_key.py,
guidellm's private scenario copy, and the wiring in each harness script.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from llmdbenchmark.run.steps.step_07_deploy_harness import HARNESSES_SENDING_API_KEY

HARNESSES = Path(__file__).resolve().parent.parent / "workload" / "harnesses"
HELPER = HARNESSES / "harness_api_key.sh"
KEY = "sk-test-key-1234"  # pragma: allowlist secret


def _fake_bin(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _bash(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'. "{HELPER}"\n{script}'],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


# --- harness_api_key.sh ------------------------------------------------------


def test_export_openai_sets_the_key_only_when_there_is_one(tmp_path):
    script = (
        'harness_api_key_export_openai || exit 9; echo "key=${OPENAI_API_KEY-unset}"'
    )
    base = {"PATH": "/usr/bin:/bin"}
    with_key = _bash(script, {**base, "HARNESS_API_KEY": KEY}, tmp_path)
    assert with_key.returncode == 0
    assert with_key.stdout.strip() == f"key={KEY}"
    without = _bash(script, base, tmp_path)
    assert without.returncode == 0
    assert without.stdout.strip() == "key=unset"


def test_an_empty_key_is_refused_before_any_request(tmp_path):
    for function in ("harness_api_key_check", "harness_api_key_export_openai"):
        result = _bash(
            f"{function} && echo ran",
            {"PATH": "/usr/bin:/bin", "HARNESS_API_KEY": ""},
            tmp_path,
        )
        assert result.returncode != 0, function
        assert "ran" not in result.stdout
        assert "HARNESS_API_KEY is empty" in result.stderr


def test_harness_curl_sends_the_key_as_a_header_but_never_on_argv(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # The stand-in curl records its argv and the config file it was handed.
    _fake_bin(
        bin_dir,
        "curl",
        'printf "%s\\n" "$@" > argv\n'
        'while [ $# -gt 0 ]; do [ "$1" = --config ] && cat "$2" > config; shift; done',
    )
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HARNESS_API_KEY": KEY}
    result = _bash("harness_curl -sf http://endpoint/v1/models", env, tmp_path)
    assert result.returncode == 0, result.stderr
    argv = (tmp_path / "argv").read_text()
    assert KEY not in argv
    assert "http://endpoint/v1/models" in argv
    assert (
        tmp_path / "config"
    ).read_text() == f'header = "Authorization: Bearer {KEY}"\n'


def test_harness_curl_without_a_key_is_plain_curl(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_bin(bin_dir, "curl", 'printf "%s\\n" "$@" > argv')
    result = _bash(
        "harness_curl -sf http://endpoint/v1/models",
        {"PATH": f"{bin_dir}:/usr/bin:/bin"},
        tmp_path,
    )
    assert result.returncode == 0
    assert (tmp_path / "argv").read_text().split() == [
        "-sf",
        "http://endpoint/v1/models",
    ]


def test_harness_curl_escapes_quotes_and_backslashes_for_the_curl_config(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_bin(
        bin_dir,
        "curl",
        'while [ $# -gt 0 ]; do [ "$1" = --config ] && cat "$2" > config; shift; done',
    )
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HARNESS_API_KEY": 'a"b\\c'}
    assert _bash("harness_curl http://x", env, tmp_path).returncode == 0
    assert (
        tmp_path / "config"
    ).read_text() == 'header = "Authorization: Bearer a\\"b\\\\c"\n'


# --- aiperf_api_key.py ----------------------------------------------------------


def _aiperf_launcher():
    spec = importlib.util.spec_from_file_location(
        "aiperf_api_key", HARNESSES / "aiperf_api_key.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_aiperf_launcher_appends_the_key_inside_python():
    launcher = _aiperf_launcher()
    argv = ["profile", "--url=http://x", "--model=m"]
    assert launcher.argv_with_key(argv, {"HARNESS_API_KEY": KEY}) == [
        *argv,
        "--api-key",
        KEY,
    ]
    assert launcher.argv_with_key(argv, {}) == argv


def test_aiperf_launcher_refuses_an_empty_key_or_a_second_api_key():
    launcher = _aiperf_launcher()
    with pytest.raises(SystemExit, match="is empty"):
        launcher.argv_with_key(["profile"], {"HARNESS_API_KEY": ""})
    with pytest.raises(SystemExit, match="already set"):
        launcher.argv_with_key(["profile", "--api-key=x"], {"HARNESS_API_KEY": KEY})


def test_aiperf_launcher_runs_aiperfs_entry_point_with_the_key(monkeypatch):
    launcher = _aiperf_launcher()
    seen = {}
    fake_cli = types.ModuleType("aiperf.cli")
    fake_cli.app = lambda: seen.setdefault("argv", list(sys.argv)) and 0
    monkeypatch.setitem(sys.modules, "aiperf", types.ModuleType("aiperf"))
    monkeypatch.setitem(sys.modules, "aiperf.cli", fake_cli)
    monkeypatch.setenv("HARNESS_API_KEY", KEY)
    monkeypatch.setattr(sys, "argv", ["aiperf_api_key.py", "profile", "--model=m"])
    with pytest.raises(SystemExit) as stop:
        launcher.main()
    assert stop.value.code == 0
    assert seen["argv"] == ["aiperf", "profile", "--model=m", "--api-key", KEY]


def test_aiperf_launcher_imports_aiperf_without_the_harness_directory_on_the_path(
    monkeypatch,
):
    launcher = _aiperf_launcher()
    seen = {}
    fake_cli = types.ModuleType("aiperf.cli")
    fake_cli.app = lambda: seen.setdefault("path", list(sys.path)) and 0
    monkeypatch.setitem(sys.modules, "aiperf", types.ModuleType("aiperf"))
    monkeypatch.setitem(sys.modules, "aiperf.cli", fake_cli)
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["aiperf_api_key.py", "profile"])
    monkeypatch.setattr(sys, "path", [str(HARNESSES), *sys.path])
    with pytest.raises(SystemExit):
        launcher.main()
    assert str(HARNESSES) not in seen["path"]


# --- guidellm: the private scenario copy ------------------------------------------


def _guidellm_key_block() -> str:
    content = (HARNESSES / "guidellm-llm-d-benchmark.sh").read_text()
    start = content.index("# Endpoint API key (harness.apiKeySecret) and tokenizer.")
    end = content.index("# Start metrics collection in background if enabled")
    return content[start:end]


# A directory whose yq is the given flavour, or None when it is not installed.
# python-yq is what the main harness image has; mikefarah's yq is what the s390x
# image and GitHub's runners have. The script must work with both.
def _yq_dir(flavour: str, tmp_path: Path) -> Path | None:
    bin_dir = tmp_path / f"yq-{flavour}"
    bin_dir.mkdir()
    if flavour == "python":
        if importlib.util.find_spec("yq") is None or not shutil.which("jq"):
            return None
        _fake_bin(bin_dir, "yq", f'exec "{sys.executable}" -m yq "$@"')
        return bin_dir
    found = os.environ.get("MIKEFARAH_YQ") or shutil.which("yq")
    if not found:
        return None
    probe = subprocess.run(
        [found, "--version"], capture_output=True, text=True, check=False
    )
    if "mikefarah" not in probe.stdout + probe.stderr:
        return None
    _fake_bin(bin_dir, "yq", f'exec "{found}" "$@"')
    return bin_dir


def _run_guidellm_block(tmp_path, yq_dir, args, scenario_text, tail, extra_env=None):
    profiles = tmp_path / "profiles" / "guidellm"
    profiles.mkdir(parents=True)
    scenario = profiles / "sanity.yaml"
    scenario.write_text(scenario_text)
    script = (
        f'export LLMDBENCH_HARNESS_ARGS="{args.format(scenario=scenario)}"\n'
        f'HARNESS_DIR="{HARNESSES}"\n' + _guidellm_key_block() + tail
    )
    env = {
        "PATH": f"{yq_dir}:{os.environ['PATH']}",
        "HARNESS_API_KEY": KEY,
        "LLMDBENCH_RUN_WORKSPACE_DIR": str(tmp_path),
        "LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME": "sanity.yaml",
        "TMPDIR": str(tmp_path),
        **(extra_env or {}),
    }
    env = {name: value for name, value in env.items() if value is not None}
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, scenario


@pytest.mark.parametrize("flavour", ["python", "mikefarah"])
def test_guidellm_gets_a_private_scenario_with_the_key_and_a_models_check(
    tmp_path, flavour
):
    import yaml

    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    tail = (
        'stat -c %a "$scenario_with_key" > mode 2>/dev/null || stat -f %Lp "$scenario_with_key" > mode\n'
        'cp "$scenario_with_key" copy.yaml\necho "$GUIDELLM_ARGS" > args\necho "$scenario_with_key" > path\n'
    )
    result, scenario = _run_guidellm_block(
        tmp_path,
        yq_dir,
        "--scenario {scenario} --output kind=json,path=/r/results.json",
        "spec:\n  backend:\n    kind: openai_http\n    target: http://gw\n",
        tail,
    )
    assert result.returncode == 0, result.stderr
    copy = yaml.safe_load((tmp_path / "copy.yaml").read_text())
    assert copy["spec"]["backend"]["api_key"] == KEY
    assert copy["spec"]["backend"]["api_routes"] == {"/health": "v1/models"}
    assert copy["spec"]["backend"]["target"] == "http://gw"
    assert (tmp_path / "mode").read_text().strip() == "600"
    private = (tmp_path / "path").read_text().strip()
    # guidellm reads a scenario only from a *.yaml or *.json file (live-tested: a
    # random mktemp suffix fails with "Unsupported scenario file format").
    assert private.endswith("/scenario.yaml")
    assert (tmp_path / "args").read_text().strip() == (
        f"--scenario {private} --output kind=json,path=/r/results.json"
    )
    assert not Path(private).parent.exists(), "the copy with the key is deleted at exit"
    assert KEY not in scenario.read_text(), "the rendered profile never gets the key"


@pytest.mark.parametrize("flavour", ["python", "mikefarah"])
def test_guidellm_keeps_a_health_route_the_scenario_sets(tmp_path, flavour):
    import yaml

    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    result, _ = _run_guidellm_block(
        tmp_path,
        yq_dir,
        "--scenario {scenario} --output kind=json",
        'spec:\n  backend:\n    target: http://gw\n    api_routes:\n      "/health": "ping"\n',
        'cp "$scenario_with_key" copy.yaml\n',
    )
    assert result.returncode == 0, result.stderr
    copy = yaml.safe_load((tmp_path / "copy.yaml").read_text())
    assert copy["spec"]["backend"]["api_routes"] == {"/health": "ping"}


@pytest.mark.parametrize("flavour", ["python", "mikefarah"])
def test_guidellm_stops_when_it_cannot_point_at_the_copy(tmp_path, flavour):
    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    result, _ = _run_guidellm_block(
        tmp_path,
        yq_dir,
        "--output kind=json",
        "spec:\n  backend:\n    target: http://gw\n",
        "echo ran\n",
    )
    assert result.returncode == 1
    assert "ran" not in result.stdout
    assert "could not point guidellm" in result.stderr
    assert not list(tmp_path.glob("guidellm-scenario.*")), (
        "nothing with the key is left behind"
    )


def test_guidellm_handles_the_key_before_metrics_collection_and_in_a_yaml_file():
    # These hold whatever yq is installed: a failure in the key block must not leave a
    # metrics collector running, and guidellm needs the .yaml suffix.
    content = (HARNESSES / "guidellm-llm-d-benchmark.sh").read_text()
    block = content.index("harness_api_key_check || exit 1")
    assert block < content.index('"${HARNESS_DIR}/collect_metrics.sh" start')
    assert "scenario_with_key=$scenario_dir/scenario.yaml" in content
    assert "trap 'rm -rf \"$scenario_dir\"' EXIT" in content


# --- wiring in each harness script ----------------------------------------------


SCRIPT_WIRING = {
    "vllm-benchmark": "harness_api_key_export_openai || exit 1",
    "inferencemax": "harness_api_key_export_openai || exit 1",
    "lm-eval": "harness_api_key_export_openai || exit 1",
    "aiperf": "harness_api_key_check || exit 1",
    "guidellm": "harness_api_key_check || exit 1",
}
TOOL_INVOCATION = {
    "vllm-benchmark": "vllm bench serve $LLMDBENCH_HARNESS_ARGS",
    "inferencemax": 'python "${en}" $LLMDBENCH_HARNESS_ARGS',
    "lm-eval": "lm_eval",
    "aiperf": '"${AIPERF_CMD[@]}" profile',
    "guidellm": "guidellm run $GUIDELLM_ARGS",
}


@pytest.mark.parametrize("harness", sorted(SCRIPT_WIRING))
def test_each_harness_sources_the_helper_before_starting_its_tool(harness):
    content = (HARNESSES / f"{harness}-llm-d-benchmark.sh").read_text()
    assert "harness_api_key.sh" in content
    wiring = content.index(SCRIPT_WIRING[harness])
    assert wiring < content.index(TOOL_INVOCATION[harness], wiring), harness


@pytest.mark.parametrize("harness", sorted(SCRIPT_WIRING))
def test_no_harness_script_puts_the_key_on_a_command_line(harness):
    content = (HARNESSES / f"{harness}-llm-d-benchmark.sh").read_text()
    for line in content.splitlines():
        if "HARNESS_API_KEY" not in line or line.lstrip().startswith("#"):
            continue
        # Only tests of whether it is set, and the yq lookup by name, may name it.
        assert re.search(
            r'-n "\$\{HARNESS_API_KEY:-\}"|env_value HARNESS_API_KEY', line
        ), (harness, line)


def test_endpoint_waits_send_the_key():
    for harness in ("vllm-benchmark", "aiperf"):
        content = (HARNESSES / f"{harness}-llm-d-benchmark.sh").read_text()
        assert (
            'harness_curl -sf -o /dev/null --max-time 5 "${ENDPOINT_URL}/v1/models"'
            in content
        ), harness
        assert "if curl -sf" not in content, harness


def test_lm_eval_passes_a_tokenizer_when_one_is_given():
    content = (HARNESSES / "lm-eval-llm-d-benchmark.sh").read_text()
    # LM_EVAL_TOKENIZER, not TOKENIZER: an inherited generic variable changes nothing.
    assert (
        "TOKENIZER=\"${LM_EVAL_TOKENIZER:-$(cfg_get '.evaluation.tokenizer')}\""
        in content
    )
    assert "${TOKENIZER:-$(cfg_get" not in content
    assert 'MODEL_ARGS="${MODEL_ARGS},tokenizer=${TOKENIZER}"' in content


def test_a_key_with_a_line_break_is_refused(tmp_path):
    for key in (KEY + "\n", KEY + "\r\n"):
        result = _bash(
            "harness_api_key_export_openai && echo ran",
            {"PATH": "/usr/bin:/bin", "HARNESS_API_KEY": key},
            tmp_path,
        )
        assert result.returncode != 0
        assert "ran" not in result.stdout
        assert "line break" in result.stderr
        assert KEY not in result.stderr


def _aiperf_interpreter_block() -> str:
    content = (HARNESSES / "aiperf-llm-d-benchmark.sh").read_text()
    start = content.index('AIPERF_CMD=("$AIPERF_BIN")')
    end = content.index('"${AIPERF_CMD[@]}" profile')
    return content[start:end]


# The /bin/sh launchers written when the interpreter path is long: pip leaves the
# path unquoted, or double-quotes it when it has spaces; uv single-quotes it.
PIP_SH_LAUNCHER = (
    "#!/bin/sh\n'''exec' /a/very/long/venv/bin/python3 \"$0\" \"$@\"\n' '''\n"
)
PIP_SH_LAUNCHER_SPACES = (
    "#!/bin/sh\n'''exec' \"/a/long dir/venv/bin/python3\" \"$0\" \"$@\"\n' '''\n"
)
UV_SH_LAUNCHER = (
    "#!/bin/sh\n'''exec' '/a/very/long/venv/bin/python3' \"$0\" \"$@\"\n' '''\n"
)


@pytest.mark.parametrize(
    ("entry_point", "expected"),
    [
        ("#!/usr/local/bin/python3.13\nimport sys\n", ["/usr/local/bin/python3.13"]),
        ("#!/usr/bin/env python3\nimport sys\n", ["/usr/bin/env", "python3"]),
        (PIP_SH_LAUNCHER, ["/a/very/long/venv/bin/python3"]),
        (PIP_SH_LAUNCHER_SPACES, ["/a/long dir/venv/bin/python3"]),
        (UV_SH_LAUNCHER, ["/a/very/long/venv/bin/python3"]),
        ("#!/bin/sh\nexec something\n", ["python3"]),
    ],
)
def test_aiperf_runs_the_launcher_with_aiperfs_own_interpreter(
    tmp_path, entry_point, expected
):
    aiperf = tmp_path / "aiperf"
    aiperf.write_text(entry_point)
    script = (
        f'AIPERF_BIN="{aiperf}"\nHARNESS_DIR=/h\n'
        + _aiperf_interpreter_block()
        + 'printf "%s\\n" "${AIPERF_CMD[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": "/usr/bin:/bin", "HARNESS_API_KEY": KEY},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [*expected, "/h/aiperf_api_key.py"]


def test_aiperf_without_a_key_runs_aiperf_itself():
    script = (
        "AIPERF_BIN=/x/aiperf\nHARNESS_DIR=/h\n"
        + _aiperf_interpreter_block()
        + 'printf "%s\\n" "${AIPERF_CMD[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout == "/x/aiperf\n"


def test_the_warning_list_matches_the_harnesses_that_send_requests():
    shipped = {
        p.name.split("-llm-d-benchmark")[0]
        for p in HARNESSES.glob("*-llm-d-benchmark.*")
    }
    assert HARNESSES_SENDING_API_KEY == shipped - {"nop"}


@pytest.mark.parametrize("flavour", ["python", "mikefarah"])
def test_guidellm_tokenizer_alone_goes_in_the_copy_without_a_key(tmp_path, flavour):
    import yaml

    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    result, _ = _run_guidellm_block(
        tmp_path,
        yq_dir,
        "--scenario {scenario} --output kind=json",
        "spec:\n  backend:\n    target: http://gw\n    model: rits/org/alias\n",
        'cp "$scenario_with_key" copy.yaml\n',
        {"HARNESS_API_KEY": None, "GUIDELLM_TOKENIZER": "org/model"},
    )
    assert result.returncode == 0, result.stderr
    copy = yaml.safe_load((tmp_path / "copy.yaml").read_text())
    assert copy["spec"]["tokenizer"] == {
        "kind": "huggingface_auto",
        "model": "org/model",
    }
    assert "api_key" not in copy["spec"]["backend"]
    assert "api_routes" not in copy["spec"]["backend"]


@pytest.mark.parametrize("flavour", ["python", "mikefarah"])
def test_guidellm_without_key_or_tokenizer_runs_the_original_scenario(
    tmp_path, flavour
):
    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    result, scenario = _run_guidellm_block(
        tmp_path,
        yq_dir,
        "--scenario {scenario} --output kind=json",
        "spec:\n  backend:\n    target: http://gw\n",
        'echo "$GUIDELLM_ARGS" > args\n',
        {"HARNESS_API_KEY": None},
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().strip() == (
        f"--scenario {scenario} --output kind=json"
    )
    assert not list(tmp_path.glob("guidellm-scenario.*"))


@pytest.mark.parametrize("flavour", ["python", "mikefarah"])
def test_a_key_that_reads_as_a_yaml_boolean_stays_a_string(tmp_path, flavour):
    import yaml

    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    result, _ = _run_guidellm_block(
        tmp_path,
        yq_dir,
        "--scenario {scenario} --output kind=json",
        "spec:\n  backend:\n    target: http://gw\n",
        'cp "$scenario_with_key" copy.yaml\n',
        {"HARNESS_API_KEY": "yes"},
    )
    assert result.returncode == 0, result.stderr
    # guidellm loads the scenario with PyYAML (YAML 1.1), where a bare yes is True.
    copy = yaml.safe_load((tmp_path / "copy.yaml").read_text())
    assert copy["spec"]["backend"]["api_key"] == "yes"

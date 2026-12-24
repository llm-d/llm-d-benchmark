"""The aiperf inferencex_agentx_mvp profile, from the file to aiperf's flags.

workload/profiles/aiperf/inferencex_agentx_mvp.yaml.in runs aiperf's
inferencex-agentx-mvp scenario. These pin that its defaults are a
submission-valid run, the flags aiperf gets through ``-o`` and the harness's yq
transform.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from llmdbenchmark.parser.cli_overrides import coerce_value, split_override_pairs
from llmdbenchmark.utilities.profile_renderer import apply_overrides, render_profile

REPO = Path(__file__).resolve().parent.parent
PROFILE = REPO / "workload" / "profiles" / "aiperf" / "inferencex_agentx_mvp.yaml.in"
HARNESS = REPO / "workload" / "harnesses" / "aiperf-llm-d-benchmark.sh"
FLAVOURS = ["python", "mikefarah"]
ENV = {
    "LLMDBENCH_DEPLOY_CURRENT_MODEL": "org/model",
    "LLMDBENCH_HARNESS_STACK_ENDPOINT_URL": "http://endpoint",
    "LLMDBENCH_DEPLOY_CURRENT_TOKENIZER": "org/model",
    "LLMDBENCH_DEPLOY_CURRENT_MAX_MODEL_LEN": "262144",
}


def _fake_bin(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _yq_dir(flavour: str, tmp_path: Path) -> Path | None:
    """A directory whose yq is the given flavour, or None when it is missing."""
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


def _rendered(overrides: str = "", **env: str) -> str:
    """The profile as step 05 renders it, with ``-o overrides`` applied."""
    content = render_profile(PROFILE.read_text(encoding="utf-8"), {**ENV, **env})
    parsed = {}
    for pair in split_override_pairs(overrides):
        key, value = pair.split("=", 1)
        parsed[key] = coerce_value(value)
    if parsed:
        content, unmatched = apply_overrides(content, parsed)
        assert unmatched == []
    return content


def _harness(tmp_path: Path, flavour: str, profile_text: str, start: str, end: str):
    """Run the harness script from ``start`` up to ``end`` on the profile."""
    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    profiles = tmp_path / "profiles" / "aiperf"
    profiles.mkdir(parents=True)
    (profiles / "agentx.yaml").write_text(profile_text, encoding="utf-8")
    (tmp_path / "results").mkdir()
    content = HARNESS.read_text(encoding="utf-8")
    block = content[content.index(start) : content.index(end)]
    return subprocess.run(
        ["bash", "-c", block + 'printf "%s\\n" $LLMDBENCH_HARNESS_ARGS'],
        env={
            "PATH": f"{yq_dir}:{os.environ['PATH']}",
            "LLMDBENCH_RUN_WORKSPACE_DIR": str(tmp_path),
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(tmp_path / "results"),
            "LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME": "agentx.yaml",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _aiperf_args(tmp_path: Path, flavour: str, profile_text: str) -> list[str]:
    result = _harness(
        tmp_path,
        flavour,
        profile_text,
        "# Build CLI args from YAML profile",
        "# Inject output-artifact-dir",
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def test_the_defaults_are_a_submission_valid_run():
    """Nothing aiperf would refuse, or stamp submission_valid false for."""
    profile = yaml.safe_load(_rendered())
    assert profile["scenario"] == "inferencex-agentx-mvp"
    assert profile["public-dataset"] == "semianalysis_cc_traces_weka_062126"
    assert profile["benchmark-duration"] >= 900
    assert isinstance(profile["concurrency"], int)
    assert profile["max-context-length"] == 262144
    for key in ("unsafe-override", "ignore-trace-delays", "synthesis-max-isl"):
        assert key not in profile
    # The scenario sets these itself in a single run.
    for key in (
        "cache-bust",
        "trajectory-start-min-ratio",
        "trajectory-start-max-ratio",
        "system-idle-gap-cap-seconds",
    ):
        assert key not in profile


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_aiperf_gets_the_scenario_flags(tmp_path, flavour):
    args = _aiperf_args(tmp_path, flavour, _rendered())
    for flag in (
        "--model=org/model",
        "--tokenizer=org/model",
        "--scenario=inferencex-agentx-mvp",
        "--public-dataset=semianalysis_cc_traces_weka_062126",
        "--max-context-length=262144",
        "--endpoint-type=chat",
        "--streaming",
        "--extra-inputs=ignore_eos:true",
        "--concurrency=32",
        "--benchmark-duration=1800",
        "--random-seed=42",
        "--use-server-token-count",
        "--tokenizer-trust-remote-code",
        "--no-server-metrics",
    ):
        assert flag in args


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_the_documented_smoke_sweep_reaches_aiperf(tmp_path, flavour):
    """docs/run.md's sweep: a list, bare flags, the locks and one seed for all."""
    rendered = _rendered(
        "concurrency=[1,2],benchmark-duration=120,unsafe-override=none,"
        "cache-bust=first_turn_prefix,trajectory-start-min-ratio=0.0,"
        "trajectory-start-max-ratio=1.0,parameter-sweep-same-seed=none"
    )
    args = _aiperf_args(tmp_path, flavour, rendered)
    for flag in (
        "--concurrency=1,2",
        "--benchmark-duration=120",
        "--unsafe-override",
        "--cache-bust=first_turn_prefix",
        "--parameter-sweep-same-seed",
    ):
        assert flag in args
    # jq 1.6, the image's, prints 0.0 as 0.
    assert {"--trajectory-start-min-ratio=0", "--trajectory-start-min-ratio=0.0"} & set(
        args
    )
    assert {"--trajectory-start-max-ratio=1", "--trajectory-start-max-ratio=1.0"} & set(
        args
    )

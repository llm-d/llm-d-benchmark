"""The aiperf harness turns a profile into ``aiperf profile`` flags.

Each key becomes ``--key=value`` and ``none`` a bare flag. A list becomes
aiperf's comma list, which aiperf runs as a sweep (``--concurrency=1,2``);
before, a list reached aiperf as ``[1, 2]``, which it cannot parse. The image
has python-yq and GitHub's runners Go yq, so every case runs with both.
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

from llmdbenchmark.parser.cli_overrides import coerce_value
from llmdbenchmark.utilities.profile_renderer import apply_overrides, render_profile

REPO = Path(__file__).resolve().parent.parent
HARNESS = REPO / "workload" / "harnesses" / "aiperf-llm-d-benchmark.sh"
SANITY = REPO / "workload" / "profiles" / "aiperf" / "sanity_random.yaml.in"
FLAVOURS = ["python", "mikefarah"]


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


def _aiperf_args(tmp_path: Path, flavour: str, profile_text: str) -> list[str]:
    yq_dir = _yq_dir(flavour, tmp_path)
    if yq_dir is None:
        pytest.skip(f"{flavour} yq is not installed")
    profiles = tmp_path / "profiles" / "aiperf"
    profiles.mkdir(parents=True)
    (profiles / "p.yaml").write_text(profile_text, encoding="utf-8")
    content = HARNESS.read_text(encoding="utf-8")
    block = content[
        content.index("# Build CLI args from YAML profile") : content.index(
            "# Inject output-artifact-dir"
        )
    ]
    result = subprocess.run(
        ["bash", "-c", block + 'printf "%s\\n" $LLMDBENCH_HARNESS_ARGS'],
        env={
            "PATH": f"{yq_dir}:{os.environ['PATH']}",
            "LLMDBENCH_RUN_WORKSPACE_DIR": str(tmp_path),
            "LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME": "p.yaml",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_a_list_becomes_aiperfs_comma_list(tmp_path, flavour):
    args = _aiperf_args(tmp_path, flavour, "concurrency: [1, 2, 4]\nstreaming: none\n")
    assert args == ["--concurrency=1,2,4", "--streaming"]


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_a_list_from_dash_o_becomes_aiperfs_comma_list(tmp_path, flavour):
    """-o concurrency=[1,2,4] is read as a YAML list and lands as one."""
    rendered, unmatched = apply_overrides(
        "concurrency: 2\n", {"concurrency": coerce_value("[1,2,4]")}
    )
    assert unmatched == []
    assert _aiperf_args(tmp_path, flavour, rendered) == ["--concurrency=1,2,4"]


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_a_comma_string_stays_as_it_is(tmp_path, flavour):
    assert _aiperf_args(tmp_path, flavour, "concurrency: 1,2\n") == [
        "--concurrency=1,2"
    ]


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_an_empty_list_is_skipped_like_an_empty_value(tmp_path, flavour):
    args = _aiperf_args(tmp_path, flavour, 'a: []\nb: ""\nc: 3\nd: false\n')
    assert args == ["--c=3", "--d=false"]


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_a_profile_without_lists_gives_the_same_flags_as_before(tmp_path, flavour):
    env = {
        "LLMDBENCH_DEPLOY_CURRENT_MODEL": "org/model",
        "LLMDBENCH_HARNESS_STACK_ENDPOINT_URL": "http://endpoint",
    }
    rendered = render_profile(SANITY.read_text(encoding="utf-8"), env)
    assert _aiperf_args(tmp_path, flavour, rendered) == [
        "--model=org/model",
        "--url=http://endpoint",
        "--endpoint-type=completions",
        "--streaming",
        "--concurrency=2",
        "--request-count=40",
        "--isl=100",
        "--osl=20",
        "--extra-inputs=ignore_eos:true",
        "--use-server-token-count",
        "--tokenizer-trust-remote-code",
        "--no-server-metrics",
    ]

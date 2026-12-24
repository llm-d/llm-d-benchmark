"""vllm-benchmark and inferencemax write their results without a writable image.

Both load generators write their result file into the working directory. The
harness scripts used to run them from the image's source checkouts
(/workspace/vllm, /workspace/bench_serving), which belong to the image's build
user: under OpenShift's random UID the write failed with PermissionError and
the run had no results. The same UID made git refuse the checkouts ("dubious
ownership"), so harness_version came out empty.

These tests run the real harness scripts against a fake workspace whose
checkouts are read-only git repositories, with stub load generators that write
into their working directory like the real ones. GIT_TEST_ASSUME_DIFFERENT_OWNER
makes git treat the checkouts as another user's.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
HARNESSES = REPO / "workload" / "harnesses"
WORKLOAD = "sanity_random.yaml"

# Answers the three yq queries the scripts make on the profile.
_FAKE_YQ = """
import sys, yaml
query = sys.argv[-1]
data = yaml.safe_load(sys.stdin.read()) or {}
if query == ".executable":
    print(data.get("executable", "null"))
elif query == '.["base-url"]':
    print(data.get("base-url", "null"))
elif query.startswith("to_entries"):
    print(" --".join(f"{k}={v}" for k, v in data.items()))
else:
    sys.exit(f"fake yq: unsupported query {query!r}")
"""

# Writes the result into the working directory, as vllm bench serve and
# bench_serving's benchmark_serving.py do without --result-dir.
_LOADGEN = """
import json, sys
args = sys.argv[1:]
if "--save-result" in args:
    name = "openai-infqps-concurrency1-fake.json"
    for arg in args:
        if arg.startswith("--result-filename="):
            name = arg.split("=", 1)[1]
    with open(name, "w", encoding="utf-8") as out:
        json.dump({"args": args}, out)
"""


def _write_exe(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _git_checkout(path: Path) -> str:
    path.mkdir(parents=True)
    env = {**_git_env(), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t"}
    env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], cwd=path, env=env, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return head.stdout.strip()


def _git_env() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }


class _Harness:
    """The pod's view: an image workspace, a profile and a results directory."""

    def __init__(self, tmp_path: Path, harness: str, source: str, profile: dict):
        self.tmp = tmp_path
        self.harness = harness
        self.workspace = tmp_path / "workspace"
        self.source = self.workspace / source
        self.results = tmp_path / "requests" / f"{harness}_run"
        self.head = _git_checkout(self.source)

        profiles = self.workspace / "profiles" / harness
        profiles.mkdir(parents=True)
        (profiles / WORKLOAD).write_text(yaml.safe_dump(profile), encoding="utf-8")

        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (tmp_path / "fake_yq.py").write_text(_FAKE_YQ, encoding="utf-8")
        (tmp_path / "loadgen.py").write_text(_LOADGEN, encoding="utf-8")
        _write_exe(
            self.bin / "yq", f'exec {sys.executable} {tmp_path / "fake_yq.py"} "$@"'
        )
        _write_exe(
            self.bin / "vllm",
            f'shift 2; exec {sys.executable} {tmp_path / "loadgen.py"} "$@"',
        )
        _write_exe(self.bin / "python", f'exec {sys.executable} "$@"')

    def run(self) -> subprocess.CompletedProcess:
        # The image's checkouts are not writable by the pod's user.
        for path in (self.source, self.workspace):
            path.chmod(0o555)
        env = {
            **_git_env(),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
            "LLMDBENCH_RUN_WORKSPACE_DIR": str(self.workspace),
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(self.results),
            "LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME": WORKLOAD,
        }
        try:
            return subprocess.run(
                ["bash", str(HARNESSES / f"{self.harness}-llm-d-benchmark.sh")],
                cwd=self.tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        finally:
            for path in (self.workspace, self.source):
                path.chmod(0o755)

    def metadata(self) -> dict:
        text = (self.results / "run_metadata.yaml").read_text(encoding="utf-8")
        return yaml.safe_load(text)

    def source_files(self) -> list[str]:
        return sorted(p.name for p in self.source.iterdir() if p.name != ".git")


def _assert_results_in_results_dir(
    harness: _Harness,
    result: subprocess.CompletedProcess,
    result_file: str,
    source_files: list[str],
) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    saved = json.loads((harness.results / result_file).read_text(encoding="utf-8"))
    assert "--save-result" in saved["args"]
    # Nothing was written into, or moved out of, the image's checkout.
    assert harness.source_files() == source_files
    metadata = harness.metadata()
    assert metadata["harness_rc"] == "0"
    assert metadata["harness_version"] == harness.head


def test_vllm_benchmark_writes_results_outside_the_image(tmp_path: Path) -> None:
    harness = _Harness(
        tmp_path,
        "vllm-benchmark",
        "vllm",
        {"executable": "benchmark_serving.py", "model": "m", "num-prompts": 2},
    )

    result = harness.run()

    _assert_results_in_results_dir(
        harness, result, "openai-infqps-concurrency1-fake.json", []
    )


def test_inferencemax_writes_results_outside_the_image(tmp_path: Path) -> None:
    harness = _Harness(
        tmp_path,
        "inferencemax",
        "bench_serving",
        {
            "executable": "benchmark_serving.py",
            "model": "m",
            "num-prompts": 2,
            "result-filename": "result.json",
        },
    )
    # The profile names the checkout's script relative to the checkout.
    (harness.source / "benchmark_serving.py").write_text(_LOADGEN, encoding="utf-8")

    result = harness.run()

    _assert_results_in_results_dir(
        harness, result, "result.json", ["benchmark_serving.py"]
    )

"""aiperf-analyze_results.sh gives every aiperf result set its own report.

A single aiperf run writes profile_export_aiperf.json at the top of the results
directory. A sweep (``--concurrency 1,2``) writes one per value, in a directory
named after it (``concurrency_1/``), and its cross-value summaries under other
file names. Before, the analyzer looked at the top level only, so a sweep got
no benchmark report at all and still said the conversion succeeded.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
ANALYZER = REPO / "llmdbenchmark" / "analysis" / "scripts" / "aiperf-analyze_results.sh"
FIXTURE = REPO / "benchmark-report" / "tests" / "fixtures" / "aiperf_results.json"


def _fake_bin(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _result_set(directory: Path, concurrency: int) -> None:
    results = json.loads(FIXTURE.read_text(encoding="utf-8"))
    results["input_config"]["loadgen"]["concurrency"] = concurrency
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "profile_export_aiperf.json", "w", encoding="utf-8") as f:
        json.dump(results, f)


def _analyze(tmp_path: Path, results_dir: Path) -> subprocess.CompletedProcess:
    """Run the analyzer with the real benchmark-report CLI.

    The summary step runs the image's /usr/local/bin/extract_summary.py, which
    is not here: a python3 shim answers for that path only, so the exit code is
    the conversion's.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_bin(
        bin_dir,
        "benchmark-report",
        f'exec "{sys.executable}" -c "from llmd_benchmark_report.cli import main; '
        f'main()" "$@"',
    )
    _fake_bin(
        bin_dir,
        "python3",
        '[ "$1" = /usr/local/bin/extract_summary.py ] && exit 0\n'
        f'exec "{sys.executable}" "$@"',
    )
    return subprocess.run(
        ["bash", str(ANALYZER)],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(results_dir),
            "TMPDIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _concurrency(report: Path) -> int:
    data = yaml.safe_load(report.read_text(encoding="utf-8"))
    return data["scenario"]["load"]["standardized"]["concurrency"]


def test_a_single_run_keeps_its_report_names(tmp_path):
    results_dir = tmp_path / "exp_1"
    _result_set(results_dir, 16)
    result = _analyze(tmp_path, results_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    report = results_dir / "benchmark_report_v0.2,_profile_export_aiperf.json.yaml"
    assert _concurrency(report) == 16
    assert (results_dir / "benchmark_report,_profile_export_aiperf.json.yaml").is_file()


def test_a_sweep_gets_one_report_per_value(tmp_path):
    results_dir = tmp_path / "exp_1"
    _result_set(results_dir / "concurrency_1", 1)
    _result_set(results_dir / "concurrency_2", 2)
    for summary in (
        "sweep_aggregate/profile_export_aiperf_sweep.json",
        "aggregate/concurrency_1/profile_export_aiperf_aggregate.json",
    ):
        (results_dir / summary).parent.mkdir(parents=True, exist_ok=True)
        (results_dir / summary).write_text("{}", encoding="utf-8")

    result = _analyze(tmp_path, results_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    reports = sorted(results_dir.glob("benchmark_report_v0.2,_*.yaml"))
    assert [r.name for r in reports] == [
        "benchmark_report_v0.2,_concurrency_1_profile_export_aiperf.json.yaml",
        "benchmark_report_v0.2,_concurrency_2_profile_export_aiperf.json.yaml",
    ]
    assert [_concurrency(r) for r in reports] == [1, 2]
    assert len(list(results_dir.glob("benchmark_report,_*.yaml"))) == 2


def test_no_result_set_is_said(tmp_path):
    results_dir = tmp_path / "exp_1"
    results_dir.mkdir()
    result = _analyze(tmp_path, results_dir)
    assert "No profile_export_aiperf.json found" in result.stdout
    assert not list(results_dir.glob("benchmark_report*"))


def test_a_failed_conversion_is_the_exit_code(tmp_path):
    results_dir = tmp_path / "exp_1"
    (results_dir / "concurrency_1").mkdir(parents=True)
    (results_dir / "concurrency_1" / "profile_export_aiperf.json").write_text(
        "not json", encoding="utf-8"
    )
    assert _analyze(tmp_path, results_dir).returncode != 0


def test_repeated_trials_get_one_report_each(tmp_path):
    """--num-profile-runs 2 writes profile_runs/run_000<n>/, and its confidence
    summary to aggregate/profile_export_aiperf_aggregate.json."""
    results_dir = tmp_path / "exp_1"
    _result_set(results_dir / "profile_runs" / "run_0001", 4)
    _result_set(results_dir / "profile_runs" / "run_0002", 4)
    (results_dir / "aggregate").mkdir()
    (results_dir / "aggregate" / "profile_export_aiperf_aggregate.json").write_text(
        "{}", encoding="utf-8"
    )

    result = _analyze(tmp_path, results_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [r.name for r in sorted(results_dir.glob("benchmark_report_v0.2,_*"))] == [
        "benchmark_report_v0.2,_profile_runs_run_0001_profile_export_aiperf.json.yaml",
        "benchmark_report_v0.2,_profile_runs_run_0002_profile_export_aiperf.json.yaml",
    ]

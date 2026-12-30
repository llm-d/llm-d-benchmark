"""The Agent Session Workspace: the only I/O in this package.

Follows the mkdir-on-access convention of
``llmdbenchmark.executor.context.ExecutionContext.run_dir()`` without
importing ``ExecutionContext`` or the global ``config`` singleton -- the
Agent Core has no cluster and no run.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import yaml

from llmdbenchmark.agent.facts import (
    AgentRenderedRunCommand,
    ExecutionFacts,
    RecommendationOutput,
    SloGoodput,
    SweepOutput,
)
from llmdbenchmark.agent.render import (
    _require_experiments_path,
    render_run_command,
    sweep_experiments_path,
)
from llmdbenchmark.agent.sweep import require_usable_sweep


def _experiments_path(argv: list[str]) -> str | None:
    if "--experiments" not in argv:
        return None
    if argv.count("--experiments") != 1:
        raise ValueError("run command must contain exactly one --experiments flag")
    index = argv.index("--experiments")
    if index + 1 >= len(argv) or not argv[index + 1] or argv[index + 1].startswith("-"):
        raise ValueError("run command is missing the experiments file path")
    return argv[index + 1]


def _require_manifest_matches_command(
    benchmark_job_manifest: dict, run_command: AgentRenderedRunCommand
) -> None:
    try:
        container = benchmark_job_manifest["spec"]["template"]["spec"]["containers"][0]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(
            "benchmark job manifest is missing the runner container"
        ) from exc
    if container.get("command") != run_command.argv[:1]:
        raise ValueError("benchmark job command does not match the run command")
    if container.get("args") != run_command.argv[1:]:
        raise ValueError("benchmark job arguments do not match the run command")


def _require_matching_run_command(
    recommendation: RecommendationOutput,
    execution_facts: ExecutionFacts,
    run_command: AgentRenderedRunCommand,
    sweep: SweepOutput | None,
    experiments_path: str | None,
) -> None:
    if run_command.rendered != shlex.join(run_command.argv):
        raise ValueError("run command rendered text does not match argv")
    expected = render_run_command(
        recommendation,
        execution_facts,
        sweep=sweep,
        experiments_file=experiments_path if sweep is not None else None,
    )
    if run_command.argv != expected.argv:
        raise ValueError(
            "run command does not match the recommendation, execution facts, and sweep"
        )


def write_agent_session_workspace(
    session_root: Path,
    execution_facts: ExecutionFacts,
    recommendation: RecommendationOutput,
    run_command: AgentRenderedRunCommand,
    benchmark_job_manifest: dict,
    slo_goodput: SloGoodput | None = None,
    *,
    sweep: SweepOutput | None = None,
) -> Path:
    """Write the Agent Session Workspace under
    ``<session_root>/<Benchmark Session ID>/`` and return that directory.

    ``sweep`` is keyword-only so existing positional callers keep writing
    the original artifacts. A run command that already carries
    ``--experiments`` must be paired with the matching sweep, and the
    reverse, so the written file and the command cannot drift apart.
    The run command must match the recommendation, execution facts, and
    sweep, the Job manifest must use the same argv, and validation runs
    before any session file is written.
    """
    experiments_path = _experiments_path(run_command.argv)
    if (sweep is not None) != (experiments_path is not None):
        raise ValueError(
            "run command --experiments and sweep must be supplied together"
        )
    if sweep is not None:
        require_usable_sweep(sweep, recommendation)
        # The in-container path is not checked for existence here. A caller
        # may place the written sweep.yaml anywhere; inside the default
        # ``<mount>/agent-sessions/`` layout the path must name this session.
        _require_experiments_path(experiments_path)
        default_root = (
            execution_facts.benchmark_workspace_volume.mount_path.rstrip("/")
            + "/agent-sessions/"
        )
        if experiments_path.startswith(default_root) and (
            experiments_path != sweep_experiments_path(execution_facts)
        ):
            raise ValueError(
                "experiments path does not match the sweep artifact for this session"
            )
    _require_matching_run_command(
        recommendation,
        execution_facts,
        run_command,
        sweep,
        experiments_path,
    )
    _require_manifest_matches_command(benchmark_job_manifest, run_command)

    session_dir = Path(session_root) / execution_facts.benchmark_session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    (session_dir / "recommendation.yaml").write_text(
        yaml.safe_dump(
            recommendation.model_dump(mode="json"),
            sort_keys=True,
            default_flow_style=False,
        )
    )
    (session_dir / "run-command.txt").write_text(run_command.rendered + "\n")
    (session_dir / "run-command.json").write_text(
        json.dumps(run_command.argv, indent=2, sort_keys=False) + "\n"
    )
    (session_dir / "benchmark-job.yaml").write_text(
        yaml.safe_dump(benchmark_job_manifest, sort_keys=True, default_flow_style=False)
    )
    if slo_goodput is not None:
        (session_dir / "slo-goodput.yaml").write_text(
            yaml.safe_dump(
                slo_goodput.model_dump(mode="json"),
                sort_keys=True,
                default_flow_style=False,
            )
        )
    if sweep is not None:
        document = {
            "experiment": {
                "name": sweep.sweep_id,
                "harness": sweep.harness,
                "profile": sweep.workload_profile,
            },
            "design": {
                "type": "full_factorial",
                "run": {
                    "factors": [
                        factor.model_dump(mode="json") for factor in sweep.factors
                    ],
                    "total_run_treatments": len(sweep.treatments),
                },
            },
            "treatments": sweep.treatments,
        }
        (session_dir / "sweep.yaml").write_text(
            yaml.safe_dump(document, sort_keys=False, default_flow_style=False)
        )

    return session_dir

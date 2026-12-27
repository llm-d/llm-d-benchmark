"""Step 01 -- Clean up leftover harness pods from previous runs."""

import json
import time
from pathlib import Path

from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import ExecutionContext, RUN_ID_LABEL
from llmdbenchmark.utilities.kube_helpers import (
    LEFTOVER_MIN_IDLE_SECONDS,
    delete_pods_by_names,
    split_leftover_pods,
)


class RunCleanupPreviousStep(Step):
    """Delete leftover harness pods from previous runs.

    The harness namespace may be shared by runs in progress (a CI job and a
    person, two CI jobs), so only pods no live run can still need are deleted:
    those finished at least LEFTOVER_MIN_IDLE_SECONDS ago (see
    split_leftover_pods). Running pods of other runs are listed, not deleted;
    this run never selects them, since it waits on, collects and deletes its
    own pods only.
    """

    def __init__(self):
        super().__init__(
            number=1,
            name="run_cleanup_previous",
            description="Clean up leftover harness pods from previous runs",
            phase=Phase.RUN,
            per_stack=False,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        """Skip cleanup in skip-run mode, or for nok8s (no cluster)."""
        if "nok8s" in (context.deployed_methods or []):
            return True
        return context.harness_skip_run

    def execute(
        self, context: ExecutionContext, stack_path: Path | None = None
    ) -> StepResult:
        cmd = context.require_cmd()

        harness_ns = context.harness_namespace or context.namespace
        if not harness_ns:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=True,
                message="No namespace configured -- skipping cleanup",
            )

        plan_config = self._load_plan_config(context)
        pod_label = self._resolve(
            plan_config,
            "harness.podLabel",
            default="llmdbench-harness-launcher",
        )
        selector = f"app={pod_label},function=load_generator"

        context.logger.log_info(
            f"Run id {context.run_id} (label {RUN_ID_LABEL}). "
            f"Cleaning up leftover harness pods (selector={selector}, "
            f"ns={harness_ns}, finished >= {LEFTOVER_MIN_IDLE_SECONDS // 60} min ago)..."
        )

        result = cmd.kube(
            "get",
            "pod",
            "-l",
            selector,
            "--namespace",
            harness_ns,
            "-o",
            "json",
            check=False,
        )
        if not result.success:
            context.logger.log_warning(
                f"Could not list previous harness pods (non-fatal): {result.stderr}"
            )
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=True,
                message=f"Previous harness pods not listed (ns={harness_ns})",
            )
        try:
            pods = json.loads(result.stdout or "{}").get("items", [])
        except json.JSONDecodeError, AttributeError:
            pods = []

        leftovers, others = split_leftover_pods(pods, time.time())
        if leftovers:
            delete_pods_by_names(cmd, leftovers, harness_ns, context)
        if others:
            kube_bin = "oc" if context.is_openshift else "kubectl"
            listed = ", ".join(
                f"{(p.get('metadata') or {}).get('name', '?')} "
                f"({(p.get('status') or {}).get('phase', '?')}, run "
                f"{((p.get('metadata') or {}).get('labels') or {}).get(RUN_ID_LABEL, '?')})"
                for p in others
            )
            context.logger.log_info(
                f"Leaving {len(others)} harness pod(s) that may belong to runs in "
                f"progress: {listed}. If one is orphaned (its driver is gone), "
                f"delete it with: {kube_bin} delete pod -n {harness_ns} <name>"
            )

        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=(
                f"{len(leftovers)} leftover harness pod(s) cleaned up, "
                f"{len(others)} left to their runs (ns={harness_ns})"
            ),
        )

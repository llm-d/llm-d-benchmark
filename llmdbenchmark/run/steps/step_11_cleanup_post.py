"""Step 11 -- Post-run cleanup of this run's harness pods and ConfigMaps."""

from pathlib import Path

from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import ExecutionContext, RUN_ID_LABEL
from llmdbenchmark.utilities.kube_helpers import delete_pods_by_selector


class RunCleanupPostStep(Step):
    """Delete this run's harness pods and ConfigMaps after results are collected.

    Selected by the run id label only: other runs sharing the harness
    namespace keep their pods and the ConfigMaps those pods mount.
    """

    def __init__(self):
        super().__init__(
            number=11,
            name="run_cleanup_post",
            description="Clean up harness pods and ConfigMaps",
            phase=Phase.RUN,
            per_stack=False,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        """Skip cleanup in debug mode, for nok8s, or under --no-cleanup.

        --no-cleanup keeps the ConfigMaps too: the kept pods still project
        them, and the next run recreates/replaces them anyway.
        """
        if "nok8s" in (context.deployed_methods or []):
            return True
        if context.no_cleanup:
            return True
        return context.harness_debug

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
        run_selector = f"{RUN_ID_LABEL}={context.run_id}"

        context.logger.log_info(
            f"Cleaning up this run's harness resources ({run_selector}) "
            f"in ns={harness_ns}..."
        )

        delete_pods_by_selector(
            cmd, f"app={pod_label},{run_selector}", harness_ns, context
        )
        # Profiles (one per harness in debug mode) and harness scripts.
        self._delete_configmaps(cmd, run_selector, harness_ns, context)

        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=f"Post-run cleanup completed (ns={harness_ns})",
        )

    @staticmethod
    def _delete_configmaps(cmd, selector: str, namespace: str, context) -> None:
        """Delete the ConfigMaps matching *selector*, logging success or warning."""
        result = cmd.kube(
            "delete",
            "configmap",
            "-l",
            selector,
            "--namespace",
            namespace,
            "--ignore-not-found",
            check=False,
        )
        if result.success:
            context.logger.log_info(f"ConfigMaps ({selector}) deleted")
        else:
            context.logger.log_warning(
                f"ConfigMap cleanup warning ({selector}): {result.stderr}"
            )

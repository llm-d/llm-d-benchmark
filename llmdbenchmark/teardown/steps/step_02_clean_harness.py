"""Teardown Step 02 -- Remove harness resources (ConfigMaps, pods, secrets)."""

from pathlib import Path

from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import ExecutionContext, RUN_ID_LABEL
from llmdbenchmark.executor.command import CommandExecutor
from llmdbenchmark.utilities.standup_parameters import (
    SECRET_NAME as STANDUP_INVOCATION_SECRET,
)


class CleanHarnessStep(Step):
    """Remove harness resources (ConfigMaps, pods, secrets)."""

    def __init__(self):
        super().__init__(
            number=2,
            name="clean_harness",
            description="Remove harness resources (ConfigMaps, pods, secrets)",
            phase=Phase.TEARDOWN,
            per_stack=False,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        return "nok8s" in (context.deployed_methods or [])

    def execute(
        self, context: ExecutionContext, stack_path: Path | None = None
    ) -> StepResult:
        errors = []  # noqa: F841
        cmd = context.require_cmd()

        # Use the same context secret name that standup created
        plan_config = self._load_plan_config(context)
        if not plan_config:
            raise KeyError(
                "Required plan config not found. Cannot determine context "
                "secret name for harness cleanup."
            )
        context_secret_name = self._require_config(
            plan_config, "control", "contextSecretName"
        )

        harness_namespaces = self._harness_namespaces(context)

        for harness_ns in harness_namespaces:
            context.logger.log_info(
                f'Cleaning harness resources in namespace "{harness_ns}"...'
            )

            self._delete_profile_configmaps(cmd, context, harness_ns)
            # Per-run profiles and harness-scripts ConfigMaps (run step 06)
            # that --no-cleanup or an interrupted run left behind.
            context.logger.log_info("  Deleting run-scoped harness ConfigMaps...")
            cmd.kube(
                "delete",
                "configmap",
                "-l",
                RUN_ID_LABEL,
                "--namespace",
                harness_ns,
                "--ignore-not-found",
            )

            context.logger.log_info("  Deleting load generator pods...")
            list_result = cmd.kube(
                "get",
                "pod",
                "-l",
                "app=llmdbench-harness-launcher,function=load_generator",
                "--namespace",
                harness_ns,
                "-o",
                "name",
                "--ignore-not-found",
            )
            if list_result.success and list_result.stdout.strip():
                pod_names = list_result.stdout.strip().splitlines()
                for pod_name in pod_names:
                    context.logger.log_info(f"    Deleting {pod_name}", emoji="🗑️")
            cmd.kube(
                "delete",
                "pod",
                "-l",
                "app=llmdbench-harness-launcher,function=load_generator",
                "--namespace",
                harness_ns,
                "--ignore-not-found",
            )

            configmaps = ["llm-d-benchmark-standup-parameters"]
            # A kustomize-deployed guide keeps using the preprocesses ConfigMap.
            if "kustomize" not in context.deployed_methods:
                configmaps.insert(0, "llm-d-benchmark-preprocesses")
            for cm_name in configmaps:
                context.logger.log_info(f"    Deleting configmap/{cm_name}", emoji="🗑️")
                cmd.kube(
                    "delete",
                    "configmap",
                    cm_name,
                    "--namespace",
                    harness_ns,
                    "--ignore-not-found",
                )

            for secret_name in [context_secret_name, STANDUP_INVOCATION_SECRET]:
                context.logger.log_info(f"    Deleting secret/{secret_name}", emoji="🗑️")
                cmd.kube(
                    "delete",
                    "secret",
                    secret_name,
                    "--namespace",
                    harness_ns,
                    "--ignore-not-found",
                )

        ns_list = ", ".join(harness_namespaces)
        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=f"Harness resources cleaned (ns={ns_list})",
        )

    def _harness_namespaces(self, context: ExecutionContext) -> list[str]:
        """Collect unique harness namespaces, falling back to context defaults."""
        seen: list[str] = []
        for stack_path in context.rendered_stacks:
            cfg = self._load_stack_config(stack_path)
            if cfg:
                harness_ns = cfg.get("harness", {}).get("namespace")
                if not harness_ns:
                    harness_ns = cfg.get("namespace", {}).get("name")
                if harness_ns and harness_ns not in seen:
                    seen.append(harness_ns)

        fallback = context.harness_namespace or context.require_namespace()
        if not seen:
            seen.append(fallback)
        elif fallback not in seen:
            seen.append(fallback)

        return seen

    def _delete_profile_configmaps(
        self, cmd: CommandExecutor, context: ExecutionContext, namespace: str
    ):
        """Delete workload profile ConfigMaps matching the *-profiles pattern."""
        result = cmd.kube(
            "get",
            "configmap",
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.items[*].metadata.name}",
        )
        if not result.success or not result.stdout.strip():
            return

        for cm_name in result.stdout.strip().split():
            if cm_name.endswith("-profiles"):
                context.logger.log_info(f'Deleting profile ConfigMap "{cm_name}"')
                cmd.kube(
                    "delete",
                    "configmap",
                    cm_name,
                    "--namespace",
                    namespace,
                    "--ignore-not-found",
                )

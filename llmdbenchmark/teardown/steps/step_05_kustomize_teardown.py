"""Step 05 -- Teardown resources deployed via the kustomize method."""

from __future__ import annotations

from pathlib import Path

from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.executor.command import CommandExecutor, CommandResult, shell_words
from llmdbenchmark.kustomize.readme_parser import (
    parse_guide_readme,
)
from llmdbenchmark.kustomize.variable_resolver import GuideVariableResolver


class KustomizeTeardownStep(Step):
    """Remove resources deployed by the kustomize deploy step."""

    def __init__(self):
        super().__init__(
            number=5,
            name="kustomize_teardown",
            description="Teardown llm-d guide deployed via kustomize",
            phase=Phase.TEARDOWN,
            per_stack=True,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        return "kustomize" not in context.deployed_methods

    def execute(
        self, context: ExecutionContext, stack_path: Path | None = None
    ) -> StepResult:
        errors: list[str] = []
        cmd = context.require_cmd()
        namespace = context.require_namespace()

        plan_config = (
            self._load_plan_config(context)
            if stack_path is None
            else self._load_stack_config(stack_path)
        )
        kust_config = plan_config.get("kustomize", {}) if plan_config else {}

        guide_name = kust_config.get("guideName", "")
        repo_path = kust_config.get("repoPath") or context.llmd_repo_path or ""
        if not repo_path:
            auto_cloned = context.workspace / "llm-d"
            if (auto_cloned / "guides").is_dir():
                repo_path = str(auto_cloned)
        gaie_version = kust_config.get("gaieVersion", "")
        # `ROUTER_CHART_VERSION` is referenced by guide READMEs alongside
        # `GAIE_VERSION` after the llm-d-router chart migration. The
        # teardown commands reference the same chart, so we need to
        # resolve the same variable as during deploy.
        router_chart_version = kust_config.get("routerChartVersion", "") or "v0"
        # Fold the connector into the overlay selector so teardown resolves the
        # same modelserver path the deploy step used. Shared derivation — deploy
        # and teardown cannot drift.
        accel_backend = GuideVariableResolver.effective_backend(kust_config)
        monitoring = kust_config.get("monitoring", False)

        if not guide_name or not repo_path:
            context.logger.log_warning(
                "kustomize teardown: guide_name or repo_path missing, "
                "falling back to direct resource deletion"
            )
            return self._fallback_teardown(cmd, context, namespace, guide_name)

        readme_path = Path(repo_path) / "guides" / guide_name / "README.md"

        if readme_path.exists():
            parsed = parse_guide_readme(readme_path, guide_name)

            if not gaie_version:
                gaie_version = parsed.variables.get("GAIE_VERSION", "v1.6.1")

            effective_router_chart_version = (
                router_chart_version
                or parsed.variables.get("ROUTER_CHART_VERSION", "")
                or "v0"
            )

            resolver = GuideVariableResolver(
                guide_name=guide_name,
                namespace=namespace,
                gaie_version=gaie_version,
                router_chart_version=effective_router_chart_version,
                repo_path=repo_path,
                accelerator_backend=accel_backend,
                variable_overrides=kust_config.get("guideVariableOverrides", {}),
                readme_variables=parsed.variables,
            )

            cleanup_cmds = parsed.get_cleanup_commands()

            for gc in cleanup_cmds:
                if not gc.applies(resolver.variables):
                    context.logger.log_info(
                        f"Skipping cleanup (only when {gc.describe_when()}): "
                        f"{gc.raw[:80]}"
                    )
                    continue
                resolved = resolver.resolve(gc.raw)
                context.logger.log_info(f"[teardown] {resolved[:120]}")
                result = self._run_resolved(cmd, resolved, check=False)
                if not result.success:
                    context.logger.log_warning(
                        f"Teardown command failed (continuing): {result.stderr[:200]}"
                    )
                    errors.append(result.stderr[:200])
        else:
            context.logger.log_warning(
                f"Guide README not found at {readme_path}, using fallback teardown"
            )
            return self._fallback_teardown(cmd, context, namespace, guide_name)

        if monitoring:
            mon_path = (
                Path(repo_path)
                / "guides"
                / "recipes"
                / "modelserver"
                / "components"
                / "monitoring"
            )
            if mon_path.exists():
                result = cmd.kube(
                    "delete",
                    "-n",
                    namespace,
                    "-k",
                    str(mon_path),
                    "--ignore-not-found",
                    check=False,
                )
                if not result.success:
                    context.logger.log_warning(
                        f"Monitoring teardown failed (non-fatal): {result.stderr[:200]}"
                    )

        overlay_dir = context.workspace / "setup" / "kustomize-overlay"
        if overlay_dir.exists():
            import shutil

            shutil.rmtree(overlay_dir, ignore_errors=True)

        if errors:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=True,
                message=f"Kustomize teardown completed with {len(errors)} warning(s)",
                stack_name=stack_path.name if stack_path else None,
            )

        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=f"Kustomize teardown of guide '{guide_name}' complete",
            stack_name=stack_path.name if stack_path else None,
        )

    @staticmethod
    def _run_resolved(cmd: CommandExecutor, resolved: str, *, check: bool = True):
        tokens = shell_words(resolved)
        if not tokens:
            return cmd.execute(resolved, check=check)

        binary = tokens[0]
        rest = tokens[1:]

        if binary in ("kubectl", "oc"):
            return cmd.kube(*rest, check=check)
        if binary == "helm":
            return cmd.helm(*rest, check=check)

        preserved, error = cmd.preserve_pipeline_destination(resolved)
        if preserved is None:
            return CommandResult(command=resolved, exit_code=1, stderr=error)
        return cmd.execute(preserved, check=check)

    def _fallback_teardown(
        self, cmd, context, namespace: str, guide_name: str
    ) -> StepResult:
        if guide_name:
            cmd.helm(
                "uninstall",
                guide_name,
                "-n",
                namespace,
                check=False,
            )

        cmd.kube(
            "delete",
            "deployment,service,serviceaccount",
            "--all",
            "--namespace",
            namespace,
            check=False,
        )
        # Keep the preprocesses ConfigMap that standup created for the guide.
        cmd.kube(
            "delete",
            "configmap",
            "--field-selector",
            "metadata.name!=llm-d-benchmark-preprocesses",
            "--namespace",
            namespace,
            check=False,
        )

        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message="Kustomize fallback teardown complete",
        )

"""Step 03 -- Verify the expected model is served at the detected endpoint."""

import json
from pathlib import Path

from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import ExecutionContext, is_fma_only_mode
from llmdbenchmark.smoketests.base import BaseSmoketest
from llmdbenchmark.utilities.endpoint import (
    cleanup_ephemeral_pods,
    ensure_service_account,
    test_model_serving,
)


class VerifyModelStep(Step):
    """Verify the expected model is served at the detected endpoint."""

    def __init__(self):
        super().__init__(
            number=4,
            name="verify_model",
            description="Verify model is served at endpoint",
            phase=Phase.RUN,
            per_stack=True,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        """Skip in skip-run mode, fma, or nok8s.

        nok8s: ``test_model_serving`` probes from an in-cluster curl pod, which
        cannot run without a cluster; standup already verified /v1/models
        locally, so verification here would be a futile kubectl call.
        """
        if "nok8s" in (context.deployed_methods or []):
            return True
        return context.harness_skip_run or is_fma_only_mode(context)

    def execute(
        self, context: ExecutionContext, stack_path: Path | None = None
    ) -> StepResult:
        if stack_path is None:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="No stack path provided for per-stack step",
                errors=["stack_path is required"],
            )

        stack_name = stack_path.name
        cmd = context.require_cmd()

        # Determine model name
        plan_config = self._load_stack_config(stack_path)
        model_name = self._resolve(
            plan_config,
            "model.name",
            context_value=context.model_name,
        )
        if not model_name:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="No model name configured",
                errors=[
                    "Set 'model.name' in your scenario, or pass --model on the CLI."
                ],
                stack_name=stack_name,
            )

        # Get endpoint from previous step
        endpoint_url = context.deployed_endpoints.get(stack_name)
        if not endpoint_url:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="No endpoint URL available",
                errors=["Endpoint detection (step 02) must run first."],
                stack_name=stack_name,
            )

        # Parse host, port, and optional path prefix from endpoint URL.
        # Shared-HTTPRoute scenarios bake the per-stack prefix into the
        # detected endpoint (e.g. http://gw:80/pool-a) so {endpoint_url}/v1/*
        # works end-to-end in the harness. We peel it back off here to
        # pass to test_model_serving, which reassembles it internally.
        host, port, url_path_prefix = self._parse_endpoint(endpoint_url)
        namespace = context.harness_namespace or context.namespace or ""

        context.logger.log_info(f"Verifying model '{model_name}' at {endpoint_url}...")

        if self._wake_from_zero(
            cmd, context, plan_config, namespace, endpoint_url, model_name
        ):
            # In place of the probe's harness SA and Role setup.
            ensure_service_account(
                cmd,
                namespace,
                plan_config,
                context.harness_service_account,
                with_rbac=True,
            )
            error = None
        else:
            error = test_model_serving(
                cmd,
                namespace,
                host,
                port,
                model_name,
                plan_config,
                service_account=context.harness_service_account,
                url_path_prefix=url_path_prefix,
            )

        # Clean up ephemeral smoketest/curl pods
        if not context.dry_run:
            cleanup_ephemeral_pods(cmd, namespace, context.logger)

        if error:
            # An externally-provided endpoint (--endpoint-url) is probed in-cluster
            # without credentials, so an empty/served-model mismatch is expected and
            # non-fatal -- the harness pod's gateway holds the real credentials. The
            # step still ran, so the harness ServiceAccount has been created.
            if context.endpoint_url:
                context.logger.log_info(
                    f"Model verification non-fatal for external endpoint: {error}"
                )
            else:
                return StepResult(
                    step_number=self.number,
                    step_name=self.name,
                    success=False,
                    message=f"Model verification failed: {error}",
                    errors=[error],
                    stack_name=stack_name,
                )

        context.logger.log_info(f"Model '{model_name}' verified at {endpoint_url}")
        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=f"Model '{model_name}' verified at {endpoint_url}",
            stack_name=stack_name,
        )

    @staticmethod
    def _wake_from_zero(
        cmd, context, plan_config, namespace, endpoint_url, model_name
    ) -> bool:
        """If the stack can scale to zero, send one inference request.

        GET /v1/models is not queued by the EPP, so it cannot trigger a
        queue-driven scale-from-zero; an inference request can. Returns True
        when the response names the model: the caller then skips the probe,
        as the stack may scale down before it.
        """
        targets = BaseSmoketest()._can_scale_to_zero_targets(
            cmd, context, context.namespace, plan_config
        )
        if not targets:
            return False
        timeout = BaseSmoketest._resolve_wait_setting(
            plan_config,
            "coldStartTimeout",
            None,
            BaseSmoketest._DEFAULT_COLD_START_TIMEOUT,
        )
        context.logger.log_info(
            f"Can scale to zero: {'; '.join(t.describe() for t in targets)}. "
            f"Sending one inference request (timeout {timeout}s) to scale up..."
        )

        def post():
            return BaseSmoketest._curl_post(
                cmd,
                namespace,
                f"{endpoint_url}/v1/completions",
                {"model": model_name, "prompt": "Hello", "max_tokens": 1},
                plan_config,
                timeout,
            )

        body, err = post()
        # A running stack may have been scaling down; the retry then queues.
        if err and not all(t.scaled_to_zero for t in targets):
            context.logger.log_warning(f"Retrying failed request: {err[:200]}")
            body, err = post()
        if err:
            context.logger.log_warning(f"Scale-from-zero request failed: {err[:200]}")
            return False
        try:
            resp, _ = json.JSONDecoder().raw_decode(body)
        except json.JSONDecodeError:
            return False
        return isinstance(resp, dict) and resp.get("model") == model_name

    @staticmethod
    def _parse_endpoint(url: str) -> tuple[str, str, str]:
        """Extract host, port, and path prefix from an endpoint URL.

        Examples:
            http://10.0.0.1:80           -> ('10.0.0.1', '80', '')
            https://gw.example.com:443   -> ('gw.example.com', '443', '')
            http://10.0.0.1:80/pool-a    -> ('10.0.0.1', '80', '/pool-a')
            http://10.0.0.1/pool-a/v1    -> ('10.0.0.1', '80', '/pool-a/v1')

        The path prefix is whatever remains after ``host:port`` - empty
        string for plain endpoints, and the full routing prefix for
        shared-HTTPRoute multi-model scenarios where step_03 baked it in.
        """
        # Strip protocol
        stripped = url
        is_https = url.startswith("https")
        if "://" in stripped:
            stripped = stripped.split("://", 1)[1]
        # Split authority from path
        if "/" in stripped:
            authority, rest = stripped.split("/", 1)
            path_prefix = "/" + rest.rstrip("/")
            if path_prefix == "/":
                path_prefix = ""
        else:
            authority, path_prefix = stripped, ""
        # Split host:port
        if ":" in authority:
            host, port = authority.rsplit(":", 1)
        else:
            host = authority
            port = "443" if is_https else "80"
        return host, port, path_prefix

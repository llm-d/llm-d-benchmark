"""Validator for the precise-prefix-cache-routing well-lit path."""

import json
import time
from pathlib import Path

from llmdbenchmark.executor.command import CommandExecutor
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.experiment.bands import find_endpoint_picker_config
from llmdbenchmark.smoketests.base import BaseSmoketest, _load_config, _nested_get
from llmdbenchmark.smoketests.report import CheckResult, SmoketestReport


class PrecisePrefixCacheAwareValidator(BaseSmoketest):
    """Validates precise prefix cache aware routing scenario."""

    def run_config_validation(
        self,
        context: ExecutionContext,
        stack_path: Path,
    ) -> SmoketestReport:
        """Verify sha256_cbor hash algo, direct vLLM port (no proxy), and EPP pod presence."""
        report = SmoketestReport()
        cmd = context.require_cmd()
        namespace = context.require_namespace()
        config = _load_config(stack_path)

        if context.dry_run:
            report.add(
                CheckResult(
                    "config_validation",
                    True,
                    message="[DRY RUN] precise-prefix-cache-routing config validation skipped",
                )
            )
            return report

        model_short = (
            config.get("model_id_label", "")
            or _nested_get(config, "model", "shortName")
            or ""
        )

        prefill_pods = self.get_pod_specs(
            cmd,
            namespace,
            f"llm-d.ai/model={model_short},llm-d.ai/role=prefill",
        )
        report.add(
            CheckResult(
                "no_prefill_pods",
                len(prefill_pods) == 0,
                expected="0",
                actual=str(len(prefill_pods)),
                message=f"{'No' if not prefill_pods else len(prefill_pods)} prefill pod(s) -- decode-only scenario",
            )
        )

        decode_pods = self.validate_role_pods(
            cmd,
            namespace,
            config,
            "decode",
            model_short,
            report,
            logger=context.logger,
        )

        if decode_pods:
            pod = decode_pods[0]
            args = self.get_pod_args(pod)

            # Scenario-specific: prefix caching hash algo
            report.add(
                self.assert_arg_contains(
                    args, "--prefix-caching-hash-algo", "sha256_cbor"
                )
            )

            # Scenario-specific: vLLM port should match inference port (no proxy)
            vllm_port_in_args = None
            if "--port" in args:
                parts = args.split()
                for i, p in enumerate(parts):
                    if p == "--port" and i + 1 < len(parts):
                        vllm_port_in_args = parts[i + 1].strip("\\").strip()
                        break

            if vllm_port_in_args:
                expected_port = _nested_get(config, "vllmCommon", "inferencePort")
                if expected_port is not None:
                    report.add(
                        CheckResult(
                            "vllm_port",
                            vllm_port_in_args
                            in (str(expected_port), "$VLLM_INFERENCE_PORT"),
                            expected=str(expected_port),
                            actual=vllm_port_in_args,
                            message=f"vLLM port is {vllm_port_in_args} (expected {expected_port} -- no proxy)",
                        )
                    )

        # The llm-d-router-{standalone,gateway}-dev charts label the EPP
        # Pod with the mode-specific selector
        # (`llm-d-router-standalone=<release>-epp` or
        # `llm-d-router-gateway=<release>-epp`); the legacy
        # `inferencepool=<release>-epp` label is gone. The common
        # `app.kubernetes.io/*` labels only land on the Deployment, not
        # the Pod. We don't know the gateway mode here, so try both --
        # exactly one will match.
        epp_pods: list = []
        for _mode in ("llm-d-router-gateway", "llm-d-router-standalone"):
            epp_pods = self.get_pod_specs(
                cmd,
                namespace,
                f"{_mode}={model_short}-router-epp",
            )
            if epp_pods:
                break
        report.add(
            CheckResult(
                "epp_pod_running",
                len(epp_pods) > 0,
                message=f"EPP pod {'running' if epp_pods else 'not found'}",
            )
        )
        report.add(self._check_tokenizer_pool(cmd, namespace, config))

        if decode_pods:
            # Shared memory volume -- only check if scenario defines it
            configured_volumes = _nested_get(config, "vllmCommon", "volumes") or []
            configured_vol_names = [
                v.get("name", "") for v in configured_volumes if isinstance(v, dict)
            ]
            if "dshm" in configured_vol_names:
                volumes = self.get_pod_volumes(decode_pods[0])
                report.add(
                    CheckResult(
                        "dshm_volume",
                        "dshm" in volumes,
                        message=f"Shared memory volume 'dshm' {'present' if 'dshm' in volumes else 'not found'}",
                    )
                )

        return report

    def _check_tokenizer_pool(
        self, cmd: CommandExecutor, namespace: str, config: dict
    ) -> CheckResult:
        """Tokenize a prompt where the router's token-producer sends it.

        The router only logs a failed tokenization and then routes without
        token IDs. The inference test passes in that case, although no prompt
        ever matches the KV-event index.
        """
        picker = find_endpoint_picker_config(config) or {}
        parameters: dict = next(
            (
                plugin.get("parameters") or {}
                for plugin in picker.get("plugins") or []
                if plugin.get("type") == "token-producer"
            ),
            {},
        )
        url = _nested_get(parameters, "vllm", "url")
        payload = {"model": parameters.get("modelName"), "prompt": "San Francisco is a"}

        # The pool may still be starting when the model servers are ready.
        for attempt in range(1, self._DEFAULT_INFERENCE_MAX_RETRIES + 1):
            body, err = self._curl_post(
                cmd, namespace, f"{url}/v1/completions/render", payload, config, 30
            )
            if not err or attempt == self._DEFAULT_INFERENCE_MAX_RETRIES:
                break
            time.sleep(
                self._compute_backoff(
                    attempt,
                    self._DEFAULT_INFERENCE_RETRY_BASE,
                    self._DEFAULT_INFERENCE_RETRY_MAX,
                )
            )

        token_ids: list = []
        if not err:
            try:
                # kubectl >= 1.36 can print a fast pod's output twice;
                # parse only the first JSON document.
                rendered, _ = json.JSONDecoder().raw_decode(body)
                token_ids = rendered[0]["token_ids"]
            except ValueError, LookupError, TypeError:
                err = f"unexpected reply {body[:200]!r}"
        return CheckResult(
            "tokenizer_pool",
            bool(token_ids),
            message=(
                f"Prompt rendered to {len(token_ids)} tokens at {url}"
                if token_ids
                else f"Prompts are routed without token IDs: {err or 'empty token_ids'}"
            ),
        )

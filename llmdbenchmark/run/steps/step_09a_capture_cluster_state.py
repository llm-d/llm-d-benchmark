"""Step 09a -- Capture WVA/KEDA + FMA cluster state right after results are collected.

Snapshots HPA/ScaledObject/Deployment YAML, events, controller logs, and the
logs of every pod in the deploy and WVA namespaces to ``results/<exp_id>/``
— alongside the harness's benchmark output. Skipped only when none of
``wva.enabled``, ``eppKedaSaturation.enabled``, or the FMA guide path applies.

Runs AFTER step_09_collect_results so the local results dir already exists
and won't trip step_09's "skip if results dir non-empty" gate.
"""

import json
import time
from pathlib import Path
from urllib.parse import quote

from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.executor.step import Phase, Step, StepResult
from llmdbenchmark.run.autoscaling_efficiency import (
    deployment_accelerators,
    write_efficiency,
)
from llmdbenchmark.run.autoscaling_sizing import STEP_SECONDS, write_sizing

# Kubelet/API-server transient errors when the
# pod-log symlink path is being rotated mid-call.
_KUBELET_LOG_SENTINELS = (
    "failed to try resolving symlinks",
    "unable to retrieve container logs",
    "Error from server",
)


def _is_kubelet_log_sentinel(stdout: str) -> bool:
    head = stdout[:200].strip()
    return any(head.startswith(s) for s in _KUBELET_LOG_SENTINELS)


def _kube_logs_with_retry(cmd, *args, attempts: int = 3, backoff: float = 2.0):
    """Run `kubectl logs <args>` with retry on the kubelet symlink-rotation race.
    Retrying a few seconds later almost always succeeds
    since rotation completes in well under a second.
    """
    last = None
    for i in range(attempts):
        last = cmd.kube("logs", *args, check=False)
        if not last.success or not last.stdout:
            return last
        if not _is_kubelet_log_sentinel(last.stdout):
            return last
        if i < attempts - 1:
            time.sleep(backoff)
    return last


def _thanos_range(cmd, host: str, token: str, query: str, start: float, end: float):
    """One series of a Thanos range query as [(ts, value)], or [] on any failure."""
    url = (
        f"https://{host}/api/v1/query_range?query={quote(query, safe='')}"
        f"&start={start:.0f}&end={end:.0f}&step={STEP_SECONDS}"
    )
    # Token via stdin, as for the instant queries below.
    result = cmd.execute(
        f'curl -sS -k -H @- "{url}"',
        check=False,
        stdin=f"Authorization: Bearer {token}",
    )
    if not result.success or _prometheus_api_status(result.stdout)[0] != "success":
        return []
    series = json.loads(result.stdout)["data"]["result"]
    return [(float(t), float(v)) for t, v in series[0]["values"]] if series else []


def _cluster_scaled_object(cmd, namespace: str, name: str) -> dict | None:
    """The ScaledObject *name* as deployed in *namespace*, or None if unreadable."""
    result = cmd.kube(
        "get",
        "scaledobjects.keda.sh",
        name,
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if not result.success:
        return None
    try:
        so = json.loads(result.stdout)
    except json.JSONDecodeError, ValueError:
        return None
    return so if isinstance(so, dict) and so.get("kind") == "ScaledObject" else None


def _prometheus_api_status(stdout: str) -> tuple[str, str]:
    """Return (status, error_detail) from a Prometheus/Thanos API response.

    Status is "" for an absent or unparsable body, so callers fail closed.
    """
    if not stdout or not stdout.strip():
        return "", ""
    try:
        body = json.loads(stdout)
    except json.JSONDecodeError, ValueError:
        return "", ""
    if not isinstance(body, dict):
        return "", ""
    status = str(body.get("status") or "")
    error = str(body.get("error") or "")
    error_type = str(body.get("errorType") or "")
    if error and error_type:
        error = f"{error_type}: {error}"
    return status, error


# Stack names of the FMA guide scenario: the current one and the legacy name
# kept for release branches up to release-0.10.
_FMA_GUIDE_STACK_NAMES = frozenset(
    {"fast-model-actuation", "fast-model-actuation-base"}
)


class CaptureClusterStateStep(Step):
    """Snapshot HPA/ScaledObject/Deployment/events + WVA controller logs to workspace."""

    def __init__(self):
        super().__init__(
            number=9,
            name="capture_cluster_state",
            description="Capture WVA HPA/ScaledObject/Deployment state and controller logs",
            phase=Phase.RUN,
            per_stack=True,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        if "nok8s" in (context.deployed_methods or []):
            return True
        return context.harness_skip_run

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

        plan_config = self._load_stack_config(stack_path)
        # Capture for any KEDA-driven autoscaling path.
        wva_enabled = self._resolve(plan_config, "wva.enabled", default=False)
        epp_keda_enabled = self._resolve(
            plan_config, "eppKedaSaturation.enabled", default=False
        )
        fma_enabled = self._resolve(plan_config, "fma.enabled", default=False)
        fma_capture = fma_enabled or stack_name in _FMA_GUIDE_STACK_NAMES
        if not (wva_enabled or epp_keda_enabled or fma_capture):
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=True,
                message=(
                    "wva.enabled, eppKedaSaturation.enabled, and FMA all "
                    "inactive; skipping cluster-state capture"
                ),
                stack_name=stack_name,
            )

        deploy_ns = context.namespace or self._resolve(plan_config, "namespace.name")
        wva_ns = self._resolve(plan_config, "wva.namespace", default="") or deploy_ns
        if not deploy_ns:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="No namespace available for cluster-state capture",
                errors=["namespace is required"],
                stack_name=stack_name,
            )

        exp_ids = context.experiment_ids or []
        exp_id = exp_ids[0] if exp_ids else stack_name
        out_dir = context.run_results_dir() / exp_id
        out_dir.mkdir(parents=True, exist_ok=True)

        captured: list[str] = []
        warnings: list[str] = []

        # 1. Full YAML of WVA/KEDA-relevant resources in the deploy namespace.

        result = cmd.kube(
            "get",
            "pods,hpa,scaledobjects.keda.sh,triggerauthentications.keda.sh,"
            "deployments,replicasets",
            "--namespace",
            deploy_ns,
            "-o",
            "yaml",
            check=False,
        )
        if result.success:
            (out_dir / "resources.yaml").write_text(result.stdout, encoding="utf-8")
            captured.append("resources.yaml")
        else:
            warnings.append(f"get resources failed: {result.stderr[:200]}")

        # 2. HPA describe — last scaling decision is in the events section.
        result = cmd.kube("describe", "hpa", "--namespace", deploy_ns, check=False)
        if result.success:
            (out_dir / "hpa-describe.txt").write_text(result.stdout, encoding="utf-8")
            captured.append("hpa-describe.txt")
        else:
            warnings.append(f"describe hpa failed: {result.stderr[:200]}")

        # 3. HPA wide table — glanceable TARGETS + REPLICAS columns.
        # Under the modern annotation-based path (no VariantAutoscaling CR),
        # `kubectl get hpa -o wide` shows the same OPTIMIZED/METRICSREADY
        # signals via TARGETS (current/target metric value).
        result = cmd.kube(
            "get", "hpa", "--namespace", deploy_ns, "-o", "wide", check=False
        )
        if result.success:
            (out_dir / "hpa.txt").write_text(result.stdout, encoding="utf-8")
            captured.append("hpa.txt")
        else:
            warnings.append(f"get hpa failed: {result.stderr[:200]}")

        # 3b. ScaledObject (KEDA) state -- READY / ACTIVE / TRIGGERS columns
        result = cmd.kube(
            "get",
            "scaledobjects.keda.sh",
            "--namespace",
            deploy_ns,
            "-o",
            "wide",
            check=False,
        )
        if result.success:
            (out_dir / "scaledobject.txt").write_text(result.stdout, encoding="utf-8")
            captured.append("scaledobject.txt")
        else:
            warnings.append(f"get scaledobject failed: {result.stderr[:200]}")

        result = cmd.kube(
            "describe",
            "scaledobjects.keda.sh",
            "--namespace",
            deploy_ns,
            check=False,
        )
        if result.success:
            (out_dir / "scaledobject-describe.txt").write_text(
                result.stdout, encoding="utf-8"
            )
            captured.append("scaledobject-describe.txt")
        else:
            warnings.append(f"describe scaledobject failed: {result.stderr[:200]}")

        # 4. Events — sorted by time so a HPA scale-up event is easy to spot.
        result = cmd.kube(
            "get",
            "events",
            "--namespace",
            deploy_ns,
            "--sort-by=.lastTimestamp",
            check=False,
        )
        if result.success:
            (out_dir / "events.log").write_text(result.stdout, encoding="utf-8")
            captured.append("events.log")
        else:
            warnings.append(f"get events failed: {result.stderr[:200]}")

        # 4b. Events as JSON — the table above uses relative "LAST SEEN" ages,
        # which can't be parsed for timing. JSON carries absolute timestamps so
        # the display job can measure T_scale_up from each HPA SuccessfulRescale
        # scale-up event to the new replica's Ready.
        result = cmd.kube(
            "get", "events", "--namespace", deploy_ns, "-o", "json", check=False
        )
        if result.success:
            (out_dir / "events.json").write_text(result.stdout, encoding="utf-8")
            captured.append("events.json")
        else:
            warnings.append(f"get events json failed: {result.stderr[:200]}")

        # 5. WVA controller logs — every reconcile loop logs the OPTIMIZED
        # replica count it computed. Capped to keep the upload reasonable;
        # bump --tail if we ever need full forensic depth.
        # WVA paths only -- KEDA-only scenarios never deploy this Deployment,
        # so fetching it there is a guaranteed NotFound on every run.
        if wva_enabled:
            result = _kube_logs_with_retry(
                cmd,
                "deployment/wva-controller-manager",
                "--namespace",
                wva_ns,
                "--tail=50000",
            )
            if (
                result.success
                and result.stdout
                and not _is_kubelet_log_sentinel(result.stdout)
            ):
                (out_dir / "wva-controller.log").write_text(
                    result.stdout, encoding="utf-8"
                )
                captured.append("wva-controller.log")
            elif result.success and result.stdout:
                (out_dir / "wva-controller.kubelet-error").write_text(
                    result.stdout, encoding="utf-8"
                )
                warnings.append(
                    "logs wva-controller-manager: kubelet sentinel after retries"
                )
            else:
                warnings.append(
                    f"logs wva-controller-manager failed: {result.stderr[:200]}"
                )

        # 5b. Dual-pods-controller log — its klog lines anchor each FMA actuation
        # (wake / create_instance / launcher-create), the signal the hit-rate
        # computation parses. A dedicated high-tail capture (vs. the generic
        # per-pod dump in section 9, which is tail=5000) keeps the full run's
        # actuation events. FMA paths only (benchmark fma.enabled or the guide).
        if fma_capture:
            result = _kube_logs_with_retry(
                cmd,
                "-l",
                "app.kubernetes.io/component=dual-pods-controller",
                "--namespace",
                deploy_ns,
                "--tail=50000",
            )
            if (
                result.success
                and result.stdout
                and not _is_kubelet_log_sentinel(result.stdout)
            ):
                (out_dir / "dual-pods-controller.log").write_text(
                    result.stdout, encoding="utf-8"
                )
                captured.append("dual-pods-controller.log")
            elif result.success and result.stdout:
                (out_dir / "dual-pods-controller.kubelet-error").write_text(
                    result.stdout, encoding="utf-8"
                )
                warnings.append(
                    "logs dual-pods-controller: kubelet sentinel after retries"
                )
            else:
                warnings.append(
                    f"logs dual-pods-controller failed or empty: {result.stderr[:200]}"
                )

        # 6. Pod snapshot — replica count + node placement at end-of-run.
        result = cmd.kube(
            "get", "pods", "--namespace", deploy_ns, "-o", "wide", check=False
        )
        if result.success:
            (out_dir / "pods.txt").write_text(result.stdout, encoding="utf-8")
            captured.append("pods.txt")
        else:
            warnings.append(f"get pods failed: {result.stderr[:200]}")

        # 7. Thanos diagnostic queries — proves whether vLLM saturation
        # series in Thanos actually carry the `llm_d_ai_variant` label our
        # PodMonitor relabel is supposed to lift. WVA's saturation engine
        # joins on this label; missing-or-empty means the engine emits
        # "Skipping pod that doesn't match any scale target" even when the
        # pod has the right metadata. Compare baseline-vs-FMA captures of
        # this file to isolate which side of the chain breaks.
        # Via the route, not the apiserver service proxy: that proxy does not
        # forward credentials, so Thanos answers 401. Needs `get
        # prometheuses/api` in openshift-monitoring.
        thanos_host = ""
        route_result = cmd.kube(
            "get",
            "route",
            "thanos-querier",
            "--namespace",
            "openshift-monitoring",
            "-o",
            "jsonpath={.spec.host}",
            check=False,
        )
        if route_result.success:
            thanos_host = route_result.stdout.strip().strip("'\"")
        token = ""
        token_result = cmd.kube("whoami", "-t", check=False)
        if token_result.success:
            token = token_result.stdout.strip()
        thanos_queries = [
            (
                "vllm-cache-with-variant",
                'vllm:gpu_cache_usage_perc{llm_d_ai_variant=~".+"}',
            ),
            ("vllm-cache-no-variant", 'vllm:gpu_cache_usage_perc{llm_d_ai_variant=""}'),
            ("vllm-cache-all", "vllm:gpu_cache_usage_perc"),
            (
                "epp-pool-kv-cache",
                "inference_pool_average_kv_cache_utilization",
            ),
            ("epp-pool-queue-size", "inference_pool_average_queue_size"),
        ]
        if not thanos_host or not token:
            warnings.append(
                "thanos queries skipped: could not resolve "
                f"{'route' if not thanos_host else 'token'}"
            )
        else:
            for label, query in thanos_queries:
                # PromQL carries {}, "", =~ and : -- all of which must be
                # percent-encoded to survive as a single query parameter.
                url = (
                    f"https://{thanos_host}/api/v1/query?query={quote(query, safe='')}"
                )
                # Token via stdin (`@-`), never on the command line: execute()
                # logs the command string and keeps it on CommandResult.
                result = cmd.execute(
                    f'curl -sS -k -H @- "{url}"',
                    check=False,
                    stdin=f"Authorization: Bearer {token}",
                )
                # Gate on the API's status field: errors come back in the body,
                # and curl without -f exits 0 on a 4xx.
                api_status, api_error = _prometheus_api_status(result.stdout)
                if result.success and api_status == "success":
                    (out_dir / f"thanos-{label}.json").write_text(
                        result.stdout, encoding="utf-8"
                    )
                    captured.append(f"thanos-{label}.json")
                else:
                    detail = (
                        api_error or result.stderr or result.stdout or "(no output)"
                    )
                    (out_dir / f"thanos-{label}.error").write_text(
                        result.stdout or result.stderr or "(no output)",
                        encoding="utf-8",
                    )
                    warnings.append(f"thanos query '{label}' failed: {detail[:200]}")

            # 8. Replica sizing for this run's traffic shape (KEDA paths only):
            # demand vs. KEDA decision vs. provisioned, per traffic stage.
            if epp_keda_enabled:
                # Size the ScaledObjects the cluster runs: this run's plan is
                # re-rendered without standup's --set flags, so its copy can
                # be live where the stack was stood up in dry-run.
                def lookup(ns: str, name: str) -> dict | None:
                    so = _cluster_scaled_object(cmd, ns or deploy_ns, name)
                    if so is None:
                        warnings.append(
                            f"sizing: could not read ScaledObject {name} from "
                            "the cluster; using the rendered plan's copy"
                        )
                    return so

                sizing = write_sizing(
                    stack_path,
                    context.run_results_dir(),
                    exp_ids or exp_id,  # every treatment of the run, not the first
                    out_dir,
                    lambda q, s, e: _thanos_range(cmd, thanos_host, token, q, s, e),
                    lookup,
                )
                captured += sizing
                if sizing:
                    summary = (out_dir / "autoscaling-sizing.txt").read_text("utf-8")
                    for line in summary.splitlines():
                        # Headline only; the per-stage table stays in the file.
                        text = line.strip()
                        if line.endswith("]") or text.startswith(
                            ("Max", "!", "Ideal ratio", "Static pools")
                        ):
                            context.logger.log_info(f"sizing: {text}")

        # 8b. Idle accelerator-minutes and overshoot against the offered load. Read
        # from the reports, so it needs no Thanos and covers every strategy.
        capacity = self._resolve(
            plan_config, "eppKedaSaturation.scaledObject.servingCapacity"
        )
        if capacity:
            try:
                captured += self._write_efficiency(
                    context,
                    deploy_ns,
                    exp_ids or [exp_id],
                    out_dir,
                    float(capacity),
                    # The label the harness pod filters controllers by (20_harness_pod).
                    self._resolve(plan_config, "harness.stackName", "model_id_label"),
                )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                # A diagnostic: it must not cost the run its other captures.
                warnings.append(f"autoscaling efficiency not measured: {exc}")
        else:
            context.logger.log_info(
                "efficiency: not measured, servingCapacity is not set for this run "
                "(docs/serving-capacity.md)"
            )

        # 9. Pod logs for controllers and serving pods. Iterate over every pod
        # in deploy_ns (and the WVA ns if it differs) and dump --tail=5000 per container.
        log_namespaces = {deploy_ns}
        if wva_ns and wva_ns != deploy_ns:
            log_namespaces.add(wva_ns)

        pod_log_count = 0
        for ns in log_namespaces:
            # `-o name` outputs `pod/<name>` lines — robust across shells and
            # avoids jsonpath-quoting pitfalls (kubectl jsonpath's `'\n'` was
            # silently producing literal `\n` instead of a newline, leaving
            # this loop with an empty pod list).
            pods_result = cmd.kube(
                "get", "pods", "--namespace", ns, "-o", "name", check=False
            )
            if not pods_result.success:
                warnings.append(f"list pods in {ns} failed: {pods_result.stderr[:200]}")
                continue
            for line in pods_result.stdout.splitlines():
                pod_name = line.strip().removeprefix("pod/")
                if not pod_name:
                    continue
                log_result = _kube_logs_with_retry(
                    cmd,
                    pod_name,
                    "--namespace",
                    ns,
                    "--all-containers=true",
                    "--tail=5000",
                )
                if log_result.success and log_result.stdout:
                    # If retries also returned the kubelet sentinel, park
                    # the capture under `.kubelet-error` rather than `.log`
                    # so the parser doesn't ingest the error string as
                    # fake logs.
                    is_kubelet_error = _is_kubelet_log_sentinel(log_result.stdout)
                    suffix = ".kubelet-error" if is_kubelet_error else ".log"
                    log_path = out_dir / f"{ns}__{pod_name}{suffix}"
                    log_path.write_text(log_result.stdout, encoding="utf-8")
                    if not is_kubelet_error:
                        pod_log_count += 1

        if pod_log_count > 0:
            captured.append(f"{pod_log_count} pod log(s)")

        for w in warnings:
            context.logger.log_warning(f"cluster-state: {w}")

        if not captured:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="No cluster state could be captured",
                errors=warnings,
                stack_name=stack_name,
            )

        context.logger.log_info(
            f"cluster-state: captured {len(captured)} file(s) to {out_dir}"
        )
        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=f"Captured {', '.join(captured)} to cluster-state/{stack_name}/",
            stack_name=stack_name,
        )

    @staticmethod
    def _write_efficiency(
        context: ExecutionContext,
        namespace: str,
        exp_ids: list[str],
        out_dir: Path,
        capacity: float,
        model: str | None,
    ) -> list[str]:
        """Write autoscaling-efficiency.{json,txt} and log its headline."""
        result = context.require_cmd().kube(
            "get",
            "deployments,statefulsets",
            "--namespace",
            namespace,
            "-o",
            "json",
            check=False,
        )
        counts = (
            deployment_accelerators(json.loads(result.stdout)["items"])
            if result.success
            else {}
        )

        def accelerators(_pool: str, controllers: list[str]) -> int | None:
            # R assumes replicas of one size, so a mix has no single answer.
            found = {counts.get(name) for name in controllers}
            return found.pop() if len(found) == 1 else None

        written = write_efficiency(
            context.run_results_dir(),
            exp_ids,
            out_dir,
            capacity,
            accelerators,
            model,
        )
        summary = (out_dir / "autoscaling-efficiency.txt").read_text("utf-8")
        for line in summary.splitlines():
            if line.strip().startswith(
                ("Overshoot", "Idle", "Short", "!", "not measured")
            ):
                context.logger.log_info(f"efficiency: {line.strip()}")
        return written

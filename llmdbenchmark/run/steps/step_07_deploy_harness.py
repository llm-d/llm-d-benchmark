"""Step 06 -- Deploy harness pod(s) for benchmark execution.

Treatments run in groups: for each one, deploy all parallel pods, wait for
completion, collect results, capture logs, and clean up.

A group of one -- the default -- runs sequentially, matching the original bash
behavior so treatments do not compete for cluster resources. A larger group runs
its members concurrently against one stack, each keeping its own pod label,
experiment ID and result set.
"""

import base64
import json
import random
import re
import shlex
import shutil
import string
import subprocess
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment

from llmdbenchmark.executor.command import CommandResult
from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import (
    RUN_ID_LABEL,
    ExecutionContext,
    is_fma_only_mode,
)
from llmdbenchmark.utilities.kube_helpers import (
    DATA_ACCESS_LABEL,
    HARNESS_DONE_SENTINEL,
    LEFTOVER_MIN_IDLE_SECONDS,
    RUN_SUMMARY_SCRIPT,
    TASK_EXIT_MARKER,
    TASK_PID_MARKER,
    find_data_access_pod,
    wait_for_pods_by_selector,
    wait_for_harness_sentinels,
    collect_pod_results,
    sync_analysis_dir,
    delete_pods_by_names,
    capture_pod_logs,
    capture_infrastructure_logs,
)
from llmdbenchmark.utilities.archive import (
    KEEP_PLAIN,
    RemoteReadError,
    RemoteReader,
    read_member,
    read_member_remote,
    read_members,
    read_members_remote,
    remote_compress_script,
    remote_stream_wrap,
)
from llmdbenchmark.utilities.cloud_upload import upload_results_dir
from llmdbenchmark.run.run_budget import (
    budget_spent,
    budgeted_timeout,
    final_snapshot_script,
    hook_for,
    run_budget_settings,
    stop_request_script,
)
from llmdbenchmark.utilities.endpoint import reset_caches_pods

#: Scopes a wait to one treatment's pods. ``app`` stays as-is: cleanup selects
#: on it.
TREATMENT_LABEL = "llmdbench.ai/treatment"

ROLE_LABEL = "llmdbench.ai/role"
RUN_SUMMARY_ROLE = "summary"
EVAL_HARNESS = "eval-containers"
EVAL_ANALYZER = f"{EVAL_HARNESS}-analyze_results.sh"
REPORT_CONTAINER = "report"

#: The driver's kubeconfig reaches the harness pod through this key of the
#: ``control.contextSecretName`` Secret (never as a literal value in the Pod
#: spec). The key and the env var share a name, and the value is the same
#: base64 text the in-pod scripts have always decoded.
CONTEXT_SECRET_KEY = "LLMDBENCH_BASE64_CONTEXT_CONTENTS"
DEFAULT_CONTEXT_SECRET = "llmdbench-context"  # pragma: allowlist secret

#: Harnesses whose scripts pass harness.apiKeySecret's key (HARNESS_API_KEY) to
#: the endpoint; see workload/harnesses/harness_api_key.sh.
HARNESSES_SENDING_API_KEY = frozenset(
    {
        "inference-perf",
        "vllm-benchmark",
        "inferencemax",
        "guidellm",
        "aiperf",
        "lm-eval",
    }
)

#: Script extensions a harness entry script may ship with under
#: ``workload/harnesses/`` (``nop`` is Python, the rest are shell).
HARNESS_SCRIPT_SUFFIXES = (".sh", ".py")

#: Copies the mounted scripts ConfigMap over the image's scripts before the
#: harness runs. A user that cannot write /usr/local/bin (OpenShift's random
#: UID) gets a directory under /tmp, put first on PATH; the launcher found
#: there runs the harness scripts beside it. The nok8s entry script runs this;
#: the harness pod template carries the same commands.
HARNESS_SCRIPTS_STAGING = """\
scripts_dir=/usr/local/bin
if [ ! -w "$scripts_dir" ]; then
  scripts_dir=/tmp/llmdbench-harness-scripts
  mkdir -p "$scripts_dir"
  export PATH="$scripts_dir:$PATH"
fi
for script in /workspace/harnesses/*; do
  [ -f "$script" ] || continue
  cp "$script" "$scripts_dir/" && chmod +x "$scripts_dir/$(basename "$script")" ||
    echo "WARNING: could not copy $script to $scripts_dir; the image's copy runs instead" >&2
done"""


_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def harness_env_from_secrets(plan_config: dict | None) -> list[dict[str, str]]:
    """Return ``harness.envFromSecrets`` as ``{name, secretName, key}`` entries.

    ``key`` defaults to ``name``. Raises ValueError for an entry the pod could
    not carry safely: a missing field, an invalid variable name, or an
    ``LLMDBENCH_*`` name, which the launcher prints to the pod log.
    """
    raw = ((plan_config or {}).get("harness") or {}).get("envFromSecrets") or []
    if not isinstance(raw, list):
        raise ValueError(
            "harness.envFromSecrets must be a list of {name, secretName, key}"
        )
    entries: list[dict[str, str]] = []
    for i, item in enumerate(raw):
        where = f"harness.envFromSecrets[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} must be a {{name, secretName, key}} map")
        name = str(item.get("name") or "")
        secret_name = str(item.get("secretName") or "")
        if not name or not secret_name:
            raise ValueError(f"{where} needs both name and secretName")
        if not _ENV_VAR_NAME.fullmatch(name):
            raise ValueError(f"{where}: '{name}' is not a valid variable name")
        if name.startswith("LLMDBENCH_"):
            raise ValueError(
                f"{where}: '{name}' starts with LLMDBENCH_, and the harness "
                f"launcher prints every LLMDBENCH_* variable to the pod log"
            )
        entries.append(
            {
                "name": name,
                "secretName": secret_name,
                "key": str(item.get("key") or name),
            }
        )
    return entries


def resolve_harness_executable(
    harness_name: str, executable: str, harnesses_dir: Path
) -> str:
    """Return the ``executable`` suffix that names a shipped harness script.

    The pod runs ``{harness_name}-{executable}``. A scenario's
    ``harness.executable`` is written for its own default harness, so a
    ``--harness`` override can pair it with a harness that ships under the
    other extension (``nop`` is ``.py``, ``inference-perf`` is ``.sh``) and
    the pod fails with "No such file or directory". When the configured
    script is missing but the same stem exists with the other extension,
    use that; otherwise keep the configured value.
    """
    if (
        not harnesses_dir.is_dir()
        or (harnesses_dir / f"{harness_name}-{executable}").is_file()
    ):
        return executable
    stem = Path(executable).stem
    for suffix in HARNESS_SCRIPT_SUFFIXES:
        candidate = f"{stem}{suffix}"
        if (harnesses_dir / f"{harness_name}-{candidate}").is_file():
            return candidate
    return executable


@dataclass(frozen=True)
class _TreatmentSpec:
    """Everything one treatment needs to run, resolved once per stack.

    Frozen so concurrent treatments share it without defensive copying.
    """

    treatment: dict | None
    index: int
    total: int
    group: str | None
    cmd: Any
    plan_config: dict | None
    harness_name: str
    harness_ns: str
    deploy_namespace: str
    endpoint_url: str
    model_label: str
    model_name: str
    stack_type: str
    profile_name: str
    profile_mounts: list[str]
    results_dir_prefix: str
    harness_executable: str
    template_content: str
    pod_label: str
    parallelism: int
    timeout: int

    siblings: tuple[str, ...] = ()
    #: Secret holding CONTEXT_SECRET_KEY; empty when no kubeconfig is shared.
    context_secret: str = ""
    stack_name: str = ""

    @property
    def label(self) -> str:
        name = (self.treatment or {}).get("name", "") if self.treatment else ""
        return name or "default"


class _LocalResultReader:
    def __init__(self, base: Path, subdirs: list[str]):
        self.base = base
        self.subdirs = subdirs

    def member(self, subdir: str, name: str) -> bytes | None:
        return read_member(self.base / subdir, name)

    def members(self, subdir: str, pattern: str) -> dict[str, bytes]:
        return read_members(self.base / subdir, pattern)

    def describe(self, subdir: str) -> str:
        return str(self.base / subdir)


class _RemoteResultReader:
    def __init__(self, reader: RemoteReader, prefix: str, subdirs: list[str]):
        self.reader = reader
        self.prefix = prefix
        self.subdirs = subdirs

    def _path(self, subdir: str) -> str:
        return f"{self.prefix}/{subdir}"

    def member(self, subdir: str, name: str) -> bytes | None:
        return read_member_remote(self.reader, self._path(subdir), name)

    def members(self, subdir: str, pattern: str) -> dict[str, bytes]:
        return read_members_remote(self.reader, self._path(subdir), pattern)

    def describe(self, subdir: str) -> str:
        return f"{self.reader.pod}:{self._path(subdir)}"


def _remote_select_script(remote_dir: str, members: tuple[str, ...]) -> str:
    # find selects and tar packs what it is handed: patterns passed to `tar c` are
    # operands to stat, not filters. No match yields a valid empty archive.
    tests = " -o ".join(f"-name {shlex.quote(pattern)}" for pattern in members)
    quoted_dir = shlex.quote(remote_dir)
    return (
        f"cd {quoted_dir} && "
        f"find . -maxdepth 1 -type f \\( {tests} \\) -print "
        f"| tar cf - --no-recursion -T -"
    )


class DeployHarnessStep(Step):
    """Render, deploy, wait, collect, and clean up harness pods per treatment."""

    def __init__(self):
        super().__init__(
            number=7,
            name="deploy_harness",
            description="Deploy harness pod(s) for benchmark execution",
            phase=Phase.RUN,
            per_stack=True,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        """Skip in skip-run mode, or for nok8s (handled by the local step)."""
        if "nok8s" in (context.deployed_methods or []):
            return True
        return context.harness_skip_run

    def execute(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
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

        if context.platform_type == "unrecognized":
            context.logger.log_warning(
                "Cluster platform type could not be identified "
                "(detection in step 00 matched none of OpenShift/GKE/Kind/Minikube); "
                "LLMDBENCH_CLUSTER_TYPE will be set to 'unrecognized' in the harness pod."
            )

        stack_name = stack_path.name
        errors: list[str] = []
        cmd = context.require_cmd()
        plan_config = self._load_stack_config(stack_path)

        # Resolve key configuration
        harness_name = self._resolve(
            plan_config,
            "harness.name",
            context_value=context.harness_name,
            default="inference-perf",
        )
        if (
            self._resolve(plan_config, "harness.apiKeySecret.name", default="")
            and harness_name not in HARNESSES_SENDING_API_KEY
        ):
            context.logger.log_warning(
                f"harness.apiKeySecret: '{harness_name}' sends no API key "
                f"(the harnesses that do: {', '.join(sorted(HARNESSES_SENDING_API_KEY))})"
            )
        try:
            harness_env_from_secrets(plan_config)
        except ValueError as exc:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="Invalid harness.envFromSecrets",
                errors=[str(exc)],
                stack_name=stack_path.name,
            )
        if harness_name == "eval-containers" and context.no_pvc:
            context.logger.log_warning(
                "--no-pvc: each task has its own emptyDir, so no run summary is "
                "written; the per-task reports are."
            )
        harness_ns = self._resolve(
            plan_config,
            "harness.namespace",
            "namespace.name",
            context_value=context.harness_namespace or context.namespace,
        )

        endpoint_url = context.deployed_endpoints.get(stack_name, "")
        model_name = self._resolve(
            plan_config,
            "model.name",
            context_value=context.model_name,
            default="",
        )

        # Determine stack type
        is_standalone = "standalone" in context.deployed_methods or self._resolve(
            plan_config, "standalone.enabled", default=False
        )
        is_fma = is_fma_only_mode(context)
        stack_type = "vllm-prod" if is_standalone or is_fma else "llm-d"

        # Resolve model ID label used as the llm-d.ai/model label value
        # (hashed format matching bash model_attribute) for infrastructure log capture.
        model_label = plan_config.get("model_id_label", "") or self._resolve(
            plan_config, "model.shortName"
        )

        # The namespace where model-serving infrastructure lives
        deploy_namespace = self._resolve(
            plan_config,
            "namespace.name",
            context_value=context.namespace,
        )

        # Load the harness pod template
        base_dir = context.base_dir or Path(__file__).resolve().parents[3]
        template_path = (
            base_dir / "config" / "templates" / "jinja" / "20_harness_pod.yaml.j2"
        )
        if not template_path.exists():
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="Harness pod template not found",
                errors=[f"Expected: {template_path}"],
                stack_name=stack_name,
            )

        # Load macros if present
        macros_path = template_path.parent / "_macros.j2"
        macros_content = ""
        if macros_path.exists():
            macros_content = macros_path.read_text(encoding="utf-8") + "\n"

        template_content = macros_content + template_path.read_text(encoding="utf-8")

        # Resolve harness executable
        harness_executable = self._resolve(
            plan_config,
            "harness.executable",
            default="llm-d-benchmark.sh",
        )
        harness_executable = resolve_harness_executable(
            harness_name,
            harness_executable,
            (context.base_dir or Path(__file__).resolve().parents[3])
            / "workload"
            / "harnesses",
        )

        # Determine experiment profile name
        profile_name = self._resolve(
            plan_config,
            "harness.experimentProfile",
            "harness.profile",
            context_value=context.harness_profile,
            default="sanity_random.yaml",
        )
        # Strip .in suffix if present
        if profile_name.endswith(".in"):
            profile_name = profile_name[:-3]

        results_dir_prefix = self._resolve(
            plan_config,
            "experiment.resultsDir",
            default="/requests",
        )

        # Resolve pod label for label-based kubectl wait
        pod_label = self._resolve(
            plan_config,
            "harness.podLabel",
            default="llmdbench-harness-launcher",
        )

        # Determine treatments and parallelism
        treatments = context.experiment_treatments or [None]
        parallelism = context.harness_parallelism
        timeout = context.harness_wait_timeout

        total_treatments = len(treatments)
        profile_mounts = self._profile_mounts(context, harness_name)
        total_deployed = 0

        context_secret = self._ensure_context_secret(
            context, cmd, plan_config, harness_ns
        )

        specs = [
            _TreatmentSpec(
                treatment=treatment,
                index=idx,
                total=total_treatments,
                group=self._treatment_group_name(treatment),
                cmd=cmd,
                plan_config=plan_config,
                harness_name=harness_name,
                harness_ns=harness_ns,
                deploy_namespace=deploy_namespace,
                endpoint_url=endpoint_url,
                model_label=model_label,
                model_name=model_name,
                stack_type=stack_type,
                profile_name=profile_name,
                profile_mounts=profile_mounts,
                results_dir_prefix=results_dir_prefix,
                harness_executable=harness_executable,
                template_content=template_content,
                pod_label=pod_label,
                parallelism=parallelism,
                timeout=timeout,
                context_secret=context_secret,
                stack_name=stack_name,
            )
            for idx, treatment in enumerate(treatments, 1)
        ]
        # Whole rounds (a b, a b), so that drift over time reaches every
        # treatment alike.
        batches = self._batch_specs(specs, context) * context.repeats

        concurrent = sum(1 for b in batches if len(b) > 1)
        context.logger.log_info(
            f"Running {total_treatments} treatment(s) x {parallelism} "
            f"parallel pod(s) x {context.repeats} repeat(s) for '{harness_name}' "
            f"({len(batches)} group(s), "
            + (
                f"max {context.max_parallel_treatments} concurrent)..."
                if concurrent
                else "sequential)..."
            )
        )

        if context.reset_caches_required and not context.reset_caches:
            # A "required" reset that never runs would let every treatment
            # measure an unknown cache state, so reject the configuration.
            msg = (
                "reset_caches_required is set but reset_caches is not -- no reset "
                "would run, so a cold cache cannot be confirmed; set "
                "reset_caches: true or drop reset_caches_required"
            )
            context.logger.log_error(msg)
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="reset_caches_required without reset_caches",
                errors=[msg],
                stack_name=stack_name,
            )

        for batch_idx, batch in enumerate(batches, 1):
            if budget_spent(context):
                left = sum(len(b) for b in batches[batch_idx - 1 :])
                context.run_budget_expired = True
                context.logger.log_warning(
                    f"--run-budget spent: not starting the remaining {left} "
                    f"treatment(s)"
                )
                break
            names = ", ".join(s.label for s in batch)
            shape = f"{len(batch)} concurrent" if len(batch) > 1 else "sequential"
            label = f"'{batch[0].group}': " if batch[0].group else ""
            context.logger.log_info(
                f"--- Group {batch_idx}/{len(batches)} {label}{names} ({shape}) ---"
            )
            if len(batch) > 1:
                context.logger.log_warning(
                    f"{names} run concurrently against one endpoint; their "
                    f"per-treatment latency reflects the mixed load, not each "
                    f"workload in isolation"
                )

            # Never between concurrent siblings: it would wipe a cache one is
            # still warming.
            reset_warnings = self._reset_caches_for_batch(batch, context)
            if reset_warnings and context.reset_caches_required:
                # Before the group, not after: nothing is running yet, and
                # running it would only produce numbers taken against an
                # unknown cache state.
                msg = (
                    f"reset_caches_required: could not confirm a cold cache "
                    f"before group {batch_idx}/{len(batches)} ({names}) -- "
                    f"aborting run before it starts: {reset_warnings[0]}"
                )
                context.logger.log_error(msg)
                errors.append(msg)
                break

            if len(batch) == 1:
                results = [self._run_treatment(batch[0], context)]
            else:
                results = self._run_batch_parallel(batch, context)

            failed_labels: list[str] = []
            for spec, (succeeded, treatment_errors, deployed) in zip(batch, results):
                total_deployed += deployed
                if not succeeded:
                    failed_labels.append(spec.label)
                    errors.extend(treatment_errors)

            if len(batch) > 1:
                context.logger.log_info(
                    f"--- Group {batch_idx}/{len(batches)} done: "
                    f"{len(batch) - len(failed_labels)} succeeded, "
                    f"{len(failed_labels)} failed ---"
                )

            if failed_labels and context.treatment_stop_on_error:
                # Killing in-flight siblings would orphan pods and
                # half-collect results.
                context.logger.log_error(
                    f"Treatment(s) {', '.join(failed_labels)} failed "
                    f"-- aborting run before the next group"
                )
                break

        if errors:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="Some treatments had errors",
                errors=errors,
                stack_name=stack_name,
            )

        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message=(
                f"Completed {total_treatments} treatment(s), "
                f"{total_deployed} pod(s) total for {stack_name}"
            ),
            stack_name=stack_name,
        )

    def _run_treatment(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self, spec: "_TreatmentSpec", context: ExecutionContext
    ) -> tuple[bool, list[str], int]:
        """Deploy, wait, collect, log and clean up one treatment (all attempts).

        Returns ``(succeeded, errors, pods_deployed)`` rather than mutating shared
        state, so concurrent treatments need no lock beyond ``experiment_ids``.
        """
        treatment_name = ""
        if spec.treatment and isinstance(spec.treatment, dict):
            treatment_name = spec.treatment.get("name", "")
        treatment_label = treatment_name or "default"
        errors: list[str] = []
        total_deployed = 0

        # Per-treatment retry loop: each attempt gets a fresh experiment_id
        # so reset_caches (if enabled) re-fires and the treatment starts
        # cold. max_attempts == 1 means no retry.
        max_attempts = max(1, context.treatment_max_attempts)
        treatment_succeeded = False
        last_attempt_errors: list[str] = []

        plan_config = spec.plan_config or {}
        eval_harness = spec.harness_name == EVAL_HARNESS
        if eval_harness:
            self._eval_image(plan_config)
        task_reports = eval_harness and not context.harness_debug
        helper_resources = (
            self._require_config(plan_config, "harness", "helperResources")
            if task_reports
            else None
        )
        run_summary = self._wants_run_summary(spec.harness_name, context)
        summary_cfg = (
            self._require_config(plan_config, "harness", "runSummary")
            if run_summary
            else {}
        )

        for attempt in range(1, max_attempts + 1):
            treatment_start = time.time()
            # Serving-pod logs are captured from here on (Phase 4).
            treatment_start_utc = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(treatment_start)
            )
            treatment_errors = []

            timestamp = int(time.time())
            rand_suffix = self._rand_suffix(6)
            if treatment_name:
                experiment_id = (
                    f"{spec.harness_name}-{treatment_name}-{timestamp}-{rand_suffix}"
                )
            else:
                experiment_id = f"{spec.harness_name}-{timestamp}-{rand_suffix}"

            treatment_label_value = self._treatment_label_value(
                treatment_name, rand_suffix
            )

            attempt_suffix = (
                f" (attempt {attempt}/{max_attempts})" if max_attempts > 1 else ""
            )
            context.logger.log_info(
                f"[{spec.index}/{spec.total}] Treatment "
                f"'{treatment_label}'{attempt_suffix}: "
                f"deploying {spec.parallelism} pod(s)...",
                emoji="\U0001f680",
            )

            # Phase 1: deploy this treatment's pods
            treatment_pod_names: list[str] = []
            deploy_errors: list[str] = []

            # Resolve the treatment-specific profile once (same for all
            # parallel pods within a treatment).
            pod_profile_name = (
                self._treatment_profile_name(spec.profile_name, spec.treatment)
                if spec.treatment
                else spec.profile_name
            )

            summary_pod: str | None = None
            summary_done = True
            # pod -> its results dir, for --run-budget's in-pod stop requests.
            pod_results_dirs: dict[str, str] = {}
            # --run-budget's backstop ran: the harness did not stop by itself, so
            # what is collected is partial and the raw dumps are left behind.
            budget_backstop = False

            for parallel_idx in range(1, spec.parallelism + 1 + int(run_summary)):
                is_summary = parallel_idx > spec.parallelism
                if is_summary and not treatment_pod_names:
                    break
                pod_suffix = self._rand_suffix(8)
                if context.harness_debug:
                    pod_name = f"llmdbench-harness-debug-{pod_suffix}"
                elif is_summary:
                    pod_name = f"{spec.harness_name}-{RUN_SUMMARY_ROLE}-{pod_suffix}"
                else:
                    pod_name = f"{spec.harness_name}-{pod_suffix}"

                # Per-pod results directory, suffixed with the pod index.
                results_dir = (
                    spec.results_dir_prefix
                    if is_summary
                    else f"{spec.results_dir_prefix}/{experiment_id}_{parallel_idx}"
                )

                # Build harness command per pod (results_dir differs)
                if context.harness_debug:
                    harness_command = "sleep infinity"
                elif is_summary:
                    harness_command = self._run_summary_command(
                        spec.results_dir_prefix,
                        experiment_id,
                        len(treatment_pod_names),
                        self._run_summary_deadline(spec.timeout, summary_cfg),
                    )
                else:
                    harness_cfg = (
                        spec.plan_config.get("harness", {}) if spec.plan_config else {}
                    )
                    entrypoint = harness_cfg.get("entrypoint", "llm-d-benchmark.sh")
                    harness_command = self._build_harness_command(
                        harness_executable=spec.harness_executable,
                        profile_name=pod_profile_name,
                        harness_name=spec.harness_name,
                        results_dir=results_dir,
                        entrypoint=entrypoint,
                        dataset_url=context.dataset_url,
                        treatment_name=treatment_name,
                        treatment_group=spec.group or "",
                        concurrent_with=",".join(spec.siblings),
                    )
                    if eval_harness:
                        harness_command = self._task_exit_command(
                            harness_command, results_dir, keepalive=context.no_pvc
                        )
                    elif context.no_pvc:
                        harness_command = self._no_pvc_keepalive_command(
                            harness_command, spec.results_dir_prefix
                        )

                # Build template values by merging plan_config with runtime values
                template_values = dict(spec.plan_config) if spec.plan_config else {}
                # Determine deploy method for benchmark report population
                deploy_method = "modelservice"
                if context.deployed_methods:
                    deploy_method = ",".join(context.deployed_methods)
                elif spec.plan_config:
                    if spec.plan_config.get("standalone", {}).get("enabled"):
                        deploy_method = "standalone"
                    elif spec.plan_config.get("fma", {}).get("enabled"):
                        deploy_method = "fma"

                template_values.update(
                    {
                        "pod_name": pod_name,
                        "harness_command": harness_command,
                        "endpoint_url": spec.endpoint_url,
                        "experiment_id": experiment_id,
                        "results_dir": results_dir,
                        "stack_type": spec.stack_type,
                        "deploy_method": deploy_method,
                        "cluster_type": context.platform_type,
                        "profile_mounts": spec.profile_mounts,
                        "treatment_label_value": treatment_label_value,
                        "run_id": context.run_id,
                        "no_pvc": context.no_pvc,
                        "load_parallelism": spec.parallelism,
                    }
                )
                if is_summary:
                    template_values["pod_role"] = RUN_SUMMARY_ROLE
                    template_values["pod_resources"] = helper_resources
                elif eval_harness:
                    template_values["report_command"] = (
                        self._task_report_command(
                            results_dir,
                            spec.results_dir_prefix,
                            spec.timeout,
                            no_pvc=context.no_pvc,
                        )
                        if task_reports
                        else ""
                    )

                # kubectl inside the pod (collect_metrics.sh, llm-d-benchmark.sh
                # vLLM scraping) reads the kubeconfig from the context Secret.
                if spec.context_secret:
                    template_values["context_secret_ref"] = {
                        "name": spec.context_secret,
                        "key": CONTEXT_SECRET_KEY,
                    }

                # Ensure required nested keys exist with defaults
                template_values.setdefault("harness", {})
                template_values["harness"]["name"] = spec.harness_name
                template_values["harness"]["namespace"] = spec.harness_ns
                # namespace.name feeds LLMDBENCH_VLLM_COMMON_NAMESPACE, where
                # collect_metrics.sh finds the vLLM/EPP pods: the model's
                # namespace, not the harness's (pod placement is harness.namespace).
                template_values.setdefault("namespace", {})
                template_values["namespace"]["name"] = (
                    spec.deploy_namespace or spec.harness_ns
                )
                template_values.setdefault("model", {})
                if spec.model_name:
                    template_values["model"]["name"] = spec.model_name
                template_values.setdefault("images", {}).setdefault("benchmark", {})

                # Debug pods (-d) exist only for interactive testing/debugging:
                # run them as privileged root so nothing gets in the way.
                if context.harness_debug:
                    template_values["harness"]["privileged"] = True
                    template_values["harness"]["runAsUser"] = 0

                # Service account precedence: CLI override (-q) > scenario's
                # harness.serviceAccount > global serviceAccount.name default.
                if context.harness_service_account:
                    template_values["harness"]["serviceAccount"] = (
                        context.harness_service_account
                    )
                elif spec.plan_config and spec.plan_config.get("harness", {}).get(
                    "serviceAccount"
                ):
                    template_values["harness"]["serviceAccount"] = spec.plan_config[
                        "harness"
                    ]["serviceAccount"]
                elif spec.plan_config and "serviceAccount" in spec.plan_config:
                    template_values["harness"]["serviceAccount"] = spec.plan_config[
                        "serviceAccount"
                    ].get("name", "default")

                # Debug pods (-d) request privileged, but on OpenShift admission
                # only allows that if the pod's ServiceAccount holds the
                # privileged SCC -- standup binds it to restricted only. Grant
                # it here at run time via a namespaced RoleBinding, so standup
                # stays untouched and the grant disappears with the namespace.
                if (
                    context.harness_debug
                    and context.is_openshift
                    and not context.dry_run
                ):
                    self._grant_debug_privileged_scc(
                        context,
                        spec,
                        template_values["harness"].get("serviceAccount") or "default",
                    )

                # Extra env vars to propagate into pod (-g)
                if context.harness_envvars_to_pod:
                    import os

                    extra_env = []
                    for var_name in context.harness_envvars_to_pod.split(","):
                        var_name = var_name.strip()
                        if var_name and var_name in os.environ:
                            extra_env.append(
                                {
                                    "name": var_name,
                                    "value": os.environ[var_name],
                                }
                            )
                    if extra_env:
                        template_values["harness"]["extraEnvVars"] = extra_env

                if context.dry_run:
                    if is_summary:
                        context.logger.log_info(
                            f"[DRY RUN] Would deploy run summary pod '{pod_name}' "
                            f"(experiment={experiment_id})"
                        )
                        summary_pod = pod_name
                        continue
                    context.logger.log_info(
                        f"[DRY RUN] Would deploy pod '{pod_name}' "
                        f"(experiment={experiment_id}, parallel={parallel_idx}/{spec.parallelism})"
                    )
                    treatment_pod_names.append(pod_name)
                    continue

                # Render the template
                try:
                    rendered = self._render_template(
                        spec.template_content, template_values
                    )
                except Exception as exc:
                    if is_summary:
                        context.logger.log_warning(
                            f"Failed to render the run summary pod, so there "
                            f"will be no run summary: {exc}"
                        )
                    else:
                        deploy_errors.append(
                            f"Failed to render harness pod template: {exc}"
                        )
                    continue

                # Write and apply
                pod_yaml_path = context.run_dir() / f"{pod_name}.yaml"
                pod_yaml_path.write_text(rendered, encoding="utf-8")

                result = spec.cmd.kube(
                    "apply",
                    "-f",
                    str(pod_yaml_path),
                    "--namespace",
                    spec.harness_ns,
                    check=False,
                )
                if is_summary:
                    if result.success:
                        summary_pod = pod_name
                        context.logger.log_info(
                            f"Deployed run summary pod '{pod_name}' "
                            f"(experiment={experiment_id})"
                        )
                    else:
                        context.logger.log_warning(
                            f"Failed to deploy run summary pod '{pod_name}', so "
                            f"there will be no run summary: {result.stderr}"
                        )
                elif not result.success:
                    deploy_errors.append(
                        f"Failed to deploy pod '{pod_name}': {result.stderr}"
                    )
                else:
                    treatment_pod_names.append(pod_name)
                    pod_results_dirs[pod_name] = results_dir
                    context.logger.log_info(
                        f"Deployed pod '{pod_name}' "
                        f"(experiment={experiment_id}, "
                        f"parallel={parallel_idx}/{spec.parallelism})"
                    )

            # Accumulate into treatment_errors during the attempt; the outer
            # ``errors`` list is only extended once retries are exhausted, so
            # an attempt that later succeeds on retry doesn't pollute it.
            if deploy_errors:
                treatment_errors.extend(deploy_errors)

            no_pods = not treatment_pod_names
            if no_pods:
                no_pods_error = f"No pods deployed for treatment '{treatment_label}'"
                treatment_errors.append(no_pods_error)
                context.logger.log_error(
                    f"[{spec.index}/{spec.total}] Treatment "
                    f"'{treatment_label}' failed: {no_pods_error}"
                )

            if not no_pods:
                total_deployed += len(treatment_pod_names)

            # Phase 2: wait for this treatment's pods
            if (
                not no_pods
                and not context.dry_run
                and not context.harness_debug
                and spec.timeout != 0
            ):

                def _wait(timeout: int) -> list[str]:
                    # Under --run-budget the wait ends on the wall clock: the
                    # helpers' own timeout counts poll sleeps only.
                    budget = (
                        {"deadline": time.monotonic() + timeout}
                        if context.run_budget is not None
                        else {}
                    )
                    if context.no_pvc:
                        # emptyDir pods sleep after finishing, so pod phase can't
                        # signal completion -- poll for the sentinel instead.
                        return wait_for_harness_sentinels(
                            spec.cmd,
                            treatment_pod_names,
                            spec.harness_ns,
                            f"{spec.results_dir_prefix}/{HARNESS_DONE_SENTINEL}",
                            timeout,
                            context,
                            container=REPORT_CONTAINER if task_reports else None,
                            **budget,
                        )
                    # '!=' also matches pods without the label, so only the
                    # summary pod is left out
                    return wait_for_pods_by_selector(
                        spec.cmd,
                        f"app={spec.pod_label},{TREATMENT_LABEL}={treatment_label_value},"
                        f"{ROLE_LABEL}!={RUN_SUMMARY_ROLE}",
                        spec.harness_ns,
                        timeout,
                        context,
                        helper_containers=(REPORT_CONTAINER,) if task_reports else (),
                        **budget,
                    )

                wait_errors = _wait(budgeted_timeout(spec.timeout, context))
                if wait_errors and budget_spent(context):
                    budget_backstop = not self._stop_for_run_budget(
                        spec, pod_results_dirs, context, _wait
                    )
                    # Partial results are the point of a budget, not a failure.
                    wait_errors = []
                if wait_errors:
                    treatment_errors.extend(wait_errors)
                if summary_pod:
                    summary_done = self._wait_for_run_summary(
                        spec, summary_pod, treatment_label_value, summary_cfg, context
                    )
            elif (
                not no_pods
                and context.no_pvc
                and spec.timeout == 0
                and not context.dry_run
                and not context.harness_debug
            ):
                context.logger.log_warning(
                    "--no-pvc with wait timeout 0: not waiting for the harness. "
                    "Results live only in the pod's emptyDir and are deleted "
                    "with the pod, so collection will likely find nothing."
                )

            # Phase 3: collect this treatment's results
            stop_excludes = run_budget_settings(spec.plan_config)[1]
            pvc_results: tuple[str, str, str, list[str]] | None = None
            if not no_pods and not context.dry_run and not context.harness_debug:
                if context.no_pvc:
                    # No data-access pod exists; copy from the (still
                    # sleeping) harness pods before phase 5 deletes them. Reached
                    # even under skip, where there is no PVC to leave results on.
                    collect_errors = self._collect_treatment_results_from_pods(
                        spec.cmd,
                        experiment_id,
                        spec.harness_ns,
                        spec.results_dir_prefix,
                        treatment_pod_names,
                        context,
                        container=REPORT_CONTAINER if task_reports else None,
                        exclude=stop_excludes if budget_backstop else (),
                    )
                else:
                    collector = (
                        self._prepare_treatment_results_on_pvc
                        if context.collect_skip
                        else self._collect_treatment_results_discovery
                    )
                    collect_kwargs = (
                        {"exclude": stop_excludes}
                        if budget_backstop and not context.collect_skip
                        else {}
                    )
                    data_pod, discovered, collect_errors = collector(
                        spec.cmd,
                        experiment_id,
                        spec.harness_ns,
                        spec.results_dir_prefix,
                        context,
                        harness_settled=(
                            not treatment_errors
                            and summary_done
                            and not budget_backstop
                        ),
                        **collect_kwargs,
                    )
                    if data_pod and discovered:
                        # The names the PVC actually holds: the entrypoint may not
                        # have used the ones step_06 predicted.
                        pvc_results = (
                            data_pod,
                            spec.harness_ns,
                            spec.results_dir_prefix,
                            list(discovered),
                        )
                if collect_errors:
                    treatment_errors.extend(collect_errors)

            # Phase 4: capture pod logs (when monitoring is enabled)
            monitoring = (spec.plan_config or {}).get("monitoring", {})
            metrics_enabled = (
                str(monitoring.get("metricsScrapeEnabled", False)).lower() == "true"
            )
            if not no_pods and not context.dry_run and metrics_enabled:
                infra_ns = spec.deploy_namespace or context.namespace or spec.harness_ns
                local_results_dir = context.run_results_dir()

                # Capture logs into each parallel pod's results directory.
                for i in range(1, spec.parallelism + 1):
                    pod_results_dir = local_results_dir / f"{experiment_id}_{i}"
                    pod_log_dir = pod_results_dir / "logs"
                    pod_log_dir.mkdir(parents=True, exist_ok=True)

                    capture_pod_logs(
                        spec.cmd,
                        treatment_pod_names,
                        spec.harness_ns,
                        pod_log_dir,
                        context,
                        extra_containers=(REPORT_CONTAINER,) if task_reports else (),
                    )
                    capture_infrastructure_logs(
                        spec.cmd,
                        infra_ns,
                        pod_log_dir,
                        spec.model_label,
                        pod_results_dir,
                        context,
                        serving_since=treatment_start_utc,
                    )

            # Phase 5: clean up this treatment's pods
            if summary_pod and not context.dry_run:
                treatment_pod_names.append(summary_pod)
            if (
                treatment_pod_names
                and not context.dry_run
                and not context.harness_debug
            ):
                if context.no_cleanup:
                    # Safe across retries: each attempt's pods carry a unique
                    # treatment label value, so leftovers never match the next
                    # attempt's wait selector. A later run's step 01 removes
                    # them once they have been finished for a while.
                    kube_bin = "oc" if context.is_openshift else "kubectl"
                    context.logger.log_info(
                        f"--no-cleanup: leaving {len(treatment_pod_names)} "
                        f"pod(s) in namespace '{spec.harness_ns}': "
                        f"{', '.join(treatment_pod_names)}. Delete them and "
                        f"this run's ConfigMaps with: {kube_bin} delete "
                        f"pod,configmap -n {spec.harness_ns} "
                        f"-l {RUN_ID_LABEL}={context.run_id} (a later run also "
                        f"removes the pods once they have been finished for "
                        f"{LEFTOVER_MIN_IDLE_SECONDS // 60} min)."
                    )
                else:
                    delete_pods_by_names(
                        spec.cmd,
                        treatment_pod_names,
                        spec.harness_ns,
                        context,
                    )

            # Result validation gate (opt-in): fail the attempt if the
            # harness reported failed sessions, even when every phase above
            # succeeded.
            # A budget-stopped harness ends with sessions cut short on purpose.
            if (
                not treatment_errors
                and context.validate_failures
                and not context.dry_run
                and not context.harness_debug
                and not context.run_budget_expired
            ):
                try:
                    validation_errors = self._validate_failures(
                        context,
                        experiment_id,
                        spec.parallelism,
                        pod_profile_name,
                        pvc=pvc_results,
                    )
                except RemoteReadError as exc:
                    # Not folded in as a missing file: the results may be fine and
                    # merely unreachable.
                    validation_errors = [
                        f"validate_failures: cannot read results on the PVC: {exc}"
                    ]
                if validation_errors:
                    treatment_errors.extend(validation_errors)

            elapsed = time.time() - treatment_start

            if not treatment_errors:
                # Attempt succeeded: record its ID for upload and stop retrying.
                context.record_experiment_id(
                    experiment_id, spec.stack_name, treatment_label
                )
                treatment_succeeded = True
                context.logger.log_info(
                    f"[{spec.index}/{spec.total}] Treatment "
                    f"'{treatment_label}' complete ({int(elapsed)}s)"
                    f"{attempt_suffix}",
                    emoji="\u2705",
                )
                break

            # Attempt failed: remember its errors and, if more attempts
            # remain, delete the faulty results so the next one starts clean.
            last_attempt_errors = treatment_errors
            context.logger.log_error(
                f"[{spec.index}/{spec.total}] Treatment "
                f"'{treatment_label}' failed ({int(elapsed)}s){attempt_suffix}: "
                f"{len(treatment_errors)} error(s)"
            )
            if context.run_budget_expired:
                # No time for another attempt, and its results are all there is.
                break
            if attempt < max_attempts and not context.dry_run:
                self._delete_faulty_results(context, experiment_id, spec.parallelism)

        if not treatment_succeeded:
            errors.extend(last_attempt_errors)
            context.logger.log_error(
                f"Treatment '{treatment_label}' failed after {max_attempts} attempt(s)"
            )

        return treatment_succeeded, errors, total_deployed

    @staticmethod
    def _stop_for_run_budget(
        spec: "_TreatmentSpec",
        pod_results_dirs: dict[str, str],
        context: ExecutionContext,
        wait,
    ) -> bool:
        """Stop a treatment's harness pods once --run-budget is spent.

        ``wait(timeout)`` is the treatment's own completion wait. Returns True
        when the harness ended by itself within ``harness.runBudget.graceSeconds``
        -- its results are complete up to the stop -- and False after running the
        backstop (a final collect_metrics.sh snapshot under --monitoring); the
        caller then collects what is there and deletes the pods as usual.
        """
        context.run_budget_expired = True
        hook = hook_for(spec.harness_name)
        grace, excludes = run_budget_settings(spec.plan_config)
        log = context.logger
        log.log_warning(
            f"--run-budget of {context.run_budget}s spent with treatment "
            f"'{spec.label}' still running on {len(pod_results_dirs)} pod(s)"
        )
        if context.run_budget_profile_bounded:
            log.log_info(
                f"--run-budget: the workload profile was bounded to the budget; "
                f"waiting up to {grace}s for the harness to end on its own..."
            )
            if not wait(grace):
                log.log_info("--run-budget: harness ended on its own bound")
                return True

        for pod, results_dir in pod_results_dirs.items():
            result = spec.cmd.kube_exec(
                pod,
                "sh",
                "-c",
                stop_request_script(results_dir, hook),
                namespace=spec.harness_ns,
                check=False,
                timeout=60,
            )
            log.log_info(
                f"--run-budget: asked pod '{pod}' to stop "
                + (
                    f"(SIG{hook.stop_signal} to "
                    f"{(result.stdout or '').strip() or 0} process(es))"
                    if result.success and hook.stop_process
                    else "(no stop hook for this harness)"
                    if result.success
                    else f"(exec failed: {(result.stderr or '').strip()[:200]})"
                )
            )

        if hook.stop_process:
            log.log_info(
                f"--run-budget: waiting up to {grace}s for '{spec.harness_name}' "
                f"to write its reports and finish..."
            )
            if not wait(grace):
                log.log_info("--run-budget: harness stopped gracefully")
                return True

        log.log_warning(
            "--run-budget: harness did not stop by itself; collecting partial "
            "results"
            + (f" without {', '.join(excludes)}" if excludes else "")
            + " and deleting its pods"
        )
        monitoring = (spec.plan_config or {}).get("monitoring", {}) or {}
        if str(monitoring.get("metricsScrapeEnabled", False)).lower() == "true":
            for pod, results_dir in pod_results_dirs.items():
                result = spec.cmd.kube_exec(
                    pod,
                    "bash",
                    "-c",
                    final_snapshot_script(results_dir),
                    namespace=spec.harness_ns,
                    check=False,
                    timeout=300,
                )
                if result.success:
                    log.log_info(f"--run-budget: final metrics snapshot from '{pod}'")
                else:
                    log.log_warning(
                        f"--run-budget: final metrics snapshot failed in '{pod}': "
                        f"{(result.stderr or '').strip()[:200]}"
                    )
        return False

    @staticmethod
    def _treatment_group_name(treatment: dict | None) -> str | None:
        """Group a treatment belongs to, or None when ungrouped.

        None rather than a fallback name: two ungrouped treatments that happen to
        share a name must not be batched together.
        """
        if not isinstance(treatment, dict):
            return None
        return str(treatment.get("group")) if treatment.get("group") else None

    def _batch_specs(
        self, specs: list["_TreatmentSpec"], context: ExecutionContext
    ) -> list[list["_TreatmentSpec"]]:
        """Order treatments into batches; each batch's members run together.

        Without groups every treatment is its own batch: the sequential path.
        """
        batches: list[list[_TreatmentSpec]] = []
        for spec in specs:
            if (
                batches
                and spec.group is not None
                and batches[-1][0].group == spec.group
            ):
                batches[-1].append(spec)
            else:
                batches.append([spec])

        batches = [
            [
                replace(
                    spec,
                    siblings=tuple(o.label for o in batch if o is not spec),
                )
                for spec in batch
            ]
            for batch in batches
        ]

        cap = max(1, context.max_parallel_treatments)
        for batch in batches:
            if len(batch) > cap:
                context.logger.log_warning(
                    f"Group '{batch[0].group}' has {len(batch)} treatments but "
                    f"max_parallel_treatments is {cap}; only {cap} run at a time, "
                    f"so its members overlap only partially"
                )
        return batches

    def _run_batch_parallel(
        self, batch: list["_TreatmentSpec"], context: ExecutionContext
    ) -> list[tuple[bool, list[str], int]]:
        """Run a group's treatments concurrently, in submission order."""
        workers = min(max(1, context.max_parallel_treatments), len(batch))
        results: list[tuple[bool, list[str], int]] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(self._run_treatment, spec, context) for spec in batch
            ]
            for spec, future in zip(batch, futures):
                try:
                    results.append(future.result())
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    context.logger.log_error(
                        f"Treatment '{spec.label}' raised exception: {exc}"
                    )
                    results.append(
                        (False, [f"Treatment '{spec.label}' raised: {exc}"], 0)
                    )
        return results

    @staticmethod
    def _reset_caches_for_batch(
        batch: list["_TreatmentSpec"], context: ExecutionContext
    ) -> list[str]:
        """Reset the vLLM caches once, before a group's members start.

        Per group rather than per pod: members share the servers, so a reset
        between them would wipe a cache another is warming. Returns the
        reset's warnings (empty when the reset was confirmed or skipped) so
        the caller can honour ``reset_caches_required``.
        """
        if not context.reset_caches or context.dry_run or context.harness_debug:
            return []
        spec = batch[0]
        if len(batch) > 1:
            context.logger.log_warning(
                f"reset_caches: clearing caches once before group "
                f"'{spec.group}'; its {len(batch)} concurrent treatments do not "
                f"each start cold"
            )
        inference_port = (
            (spec.plan_config or {}).get("vllmCommon", {}).get("inferencePort", 8000)
        )
        return reset_caches_pods(
            spec.cmd,
            spec.deploy_namespace or spec.harness_ns,
            spec.model_label,
            inference_port,
            plan_config=spec.plan_config,
            logger=context.logger,
        )

    @staticmethod
    def _treatment_label_value(treatment_name: str, rand_suffix: str) -> str:
        """Build the ``llmdbench.ai/treatment`` value for one attempt.

        Sanitized names collide, hence the attempt's random suffix. That also
        relabels each retry, so a previous attempt's uncollected pods can never
        be caught by this attempt's wait.
        """
        safe = re.sub(r"[^a-z0-9.-]+", "-", (treatment_name or "").lower())
        safe = safe.strip("-.")
        # Truncate the name, not the suffix: the suffix is what makes the label
        # unique per attempt.
        safe = safe[: 63 - len(rand_suffix) - 1].strip("-.")
        return f"{safe}-{rand_suffix}" if safe else rand_suffix

    # Per-treatment retry helpers

    @staticmethod
    def _profile_stem(profile_name: str | None) -> str:
        """Strip path and known suffixes from a workload profile name."""
        stem = (profile_name or "").rsplit("/", 1)[-1]
        for suffix in (".in", ".yaml", ".yml", ".json"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
        return stem

    @staticmethod
    def _profile_load_type(context: ExecutionContext, profile_name: str | None) -> str:
        """``load.type`` of the rendered profile, or "" when it cannot be read."""
        if not profile_name:
            return ""
        name = profile_name.rsplit("/", 1)[-1]
        if name.endswith(".in"):
            name = name[:-3]
        try:
            for path in context.workload_profiles_dir().glob(f"*/{name}"):
                loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                return str(loaded.get("load", {}).get("type") or "")
        except OSError, yaml.YAMLError, AttributeError:
            return ""
        return ""

    def _validate_failures(
        self,
        context: ExecutionContext,
        experiment_id: str,
        parallelism: int,
        profile_name: str | None = None,
        pvc: tuple[str, str, str, list[str]] | None = None,
    ) -> list[str]:
        """Dispatch to a per-workload validator (result formats differ by
        workload); a workload with no validator warns and falls back to pod state.

        ``pvc`` is ``(data_pod, namespace, results_dir_prefix, dir_names)``, which
        switches the read to ``kubectl exec``.
        """
        stem = self._profile_stem(profile_name)
        reader = self._result_reader(context, experiment_id, parallelism, pvc)

        for prefix, validator in self._FAILURE_VALIDATORS.items():
            if stem == prefix or stem.startswith(prefix):
                return validator(self, reader, context)

        if self._profile_load_type(context, profile_name) == "trace_session_replay":
            return self._validate_failures_session_replay(reader, context)

        context.logger.log_warning(
            f"validate_failures: no result-failure check implemented for workload "
            f"'{profile_name}'; falling back to pod state for treatment success. "
            f"(Implemented: {', '.join(self._FAILURE_VALIDATORS) or 'none'}.)"
        )
        return []

    @staticmethod
    def _result_reader(
        context: ExecutionContext,
        experiment_id: str,
        parallelism: int,
        pvc: tuple[str, str, str, list[str]] | None,
    ):
        # Keyed on whether the full tree reached this machine, not on whether a
        # local dir exists: --data-collect results leaves one holding only KEEP_PLAIN.
        if pvc and not context.collect_raw_tree:
            data_pod, namespace, prefix, dir_names = pvc
            return _RemoteResultReader(
                RemoteReader(context.require_cmd(), data_pod, namespace),
                prefix,
                sorted(dir_names),
            )
        return _LocalResultReader(
            context.run_results_dir(),
            [f"{experiment_id}_{i}" for i in range(1, parallelism + 1)],
        )

    def _validate_failures_otel(self, reader, context: ExecutionContext) -> list[str]:
        """otel_traces validator: fail if any per-pod
        summary_lifecycle_metrics.json is missing, unparsable, or reports
        failures.count > 0.
        """
        errs: list[str] = []
        for subdir in reader.subdirs:
            where = reader.describe(subdir)
            # Runs after collection, so the file may already be archived; without
            # read_member every treatment reads as "missing" and the retry loop
            # discards a run that succeeded.
            name = "summary_lifecycle_metrics.json"
            payload = reader.member(subdir, name)
            if payload is None:
                payload = reader.member(subdir, f"analysis/{name}")
            if payload is None:
                errs.append(f"validate_failures: missing {name} under {where}")
                continue
            try:
                count = int(json.loads(payload)["failures"]["count"])
            except ValueError, TypeError, KeyError, json.JSONDecodeError:
                errs.append(
                    f"validate_failures: cannot parse failures.count from "
                    f"{name} under {where}"
                )
                continue
            if count > 0:
                errs.append(
                    f"validate_failures: {count} failed session(s) reported in "
                    f"{name} under {where}"
                )
        return errs

    # An allow-list, so an unrecognised status still fails.
    _USABLE_STAGE_STATUSES = frozenset({"COMPLETED", "TIMED_OUT"})

    def _validate_failures_session_replay(
        self, reader, context: ExecutionContext
    ) -> list[str]:
        """trace_session_replay validator: per-stage status plus session counts.

        A stage that hits its timeout is a shorter measurement, not a broken one.
        """
        errs: list[str] = []
        for subdir in reader.subdirs:
            pod_dir = reader.describe(subdir)
            pattern = "stage_*_session_lifecycle_metrics.json"
            members = reader.members(subdir, pattern) or reader.members(
                subdir, f"analysis/{pattern}"
            )
            if not members:
                errs.append(f"validate_failures: missing {pattern} under {pod_dir}")
                continue
            for name, payload in sorted(members.items()):
                try:
                    meta = json.loads(payload)["stage_metadata"]
                except ValueError, TypeError, KeyError, json.JSONDecodeError:
                    context.logger.log_warning(
                        f"validate_failures: no stage_metadata in {name} under "
                        f"{pod_dir}; judging on session counts alone"
                    )
                    continue
                status = str(meta.get("status") or "")
                if status not in self._USABLE_STAGE_STATUSES:
                    errs.append(
                        f"validate_failures: stage {meta.get('stage_id')} reported "
                        f"status {status!r} in {name} under {pod_dir}"
                    )
                elif status == "TIMED_OUT":
                    context.logger.log_warning(
                        f"validate_failures: stage {meta.get('stage_id')} timed out "
                        f"after {meta.get('actual_duration')}s (cap "
                        f"{meta.get('timeout_configured')}s); in-flight sessions "
                        f"were cancelled"
                    )

            name = "summary_session_lifecycle_metrics.json"
            payload = reader.member(subdir, name)
            if payload is None:
                payload = reader.member(subdir, f"analysis/{name}")
            if payload is None:
                errs.append(f"validate_failures: missing {name} under {pod_dir}")
                continue
            try:
                summary = json.loads(payload)
                failed = int(summary["num_sessions_failed"])
            except ValueError, TypeError, KeyError, json.JSONDecodeError:
                errs.append(
                    f"validate_failures: cannot parse num_sessions_failed from "
                    f"{name} under {pod_dir}"
                )
                continue
            if failed > 0:
                errs.append(
                    f"validate_failures: {failed} failed session(s) reported in "
                    f"{name} under {pod_dir}"
                )
        return errs

    # Result-failure validators keyed by profile-stem prefix. Add an entry to
    # support a new workload; unlisted workloads fall back to pod state.
    _FAILURE_VALIDATORS = {
        "otel_traces": _validate_failures_otel,
    }

    @staticmethod
    def _delete_faulty_results(
        context: ExecutionContext,
        experiment_id: str,
        parallelism: int,
    ) -> None:
        """Delete a failed attempt's per-pod result dirs (and any dir matching
        the experiment_id) so the next attempt starts clean.

        Local copies only, and no PVC counterpart is needed: every attempt mints a
        fresh experiment_id, so a failed attempt's dir cannot match the next
        attempt's discovery filter and stays put as evidence.
        """
        if context.collect_skip:
            return
        base = context.run_results_dir()
        for i in range(1, parallelism + 1):
            pod_dir = base / f"{experiment_id}_{i}"
            if pod_dir.exists():
                shutil.rmtree(pod_dir, ignore_errors=True)
        for extra in base.glob(f"*{experiment_id}*"):
            if extra.is_dir():
                shutil.rmtree(extra, ignore_errors=True)

    # ------------------------------------------------------------------
    # Per-treatment result collection
    # ------------------------------------------------------------------

    @staticmethod
    def _copy_dir_from_pod(
        cmd,
        source_pod: str,
        namespace: str,
        remote_dir: str,
        local_path: Path,
        context: ExecutionContext,
        fast_collect: bool,
        dir_compressed: bool,
        members: tuple[str, ...] | None = None,
        container: str | None = None,
        exclude: tuple[str, ...] = (),
    ) -> CommandResult:
        """Copy one remote results directory from ``source_pod`` to ``local_path``.

        ``fast_collect`` swaps ``kubectl cp`` for a compressed ``exec | tar``
        stream (zstd, or gzip where the pod has no zstd) -- same files, much
        faster for large trees. The stream is retried because dropped apiserver
        exec streams (``tar: Unexpected EOF``) are transient, and extractall
        overwrites so a partial extraction from a failed attempt is harmless.

        ``members`` and ``exclude`` (basename globs left behind, as
        ``tar --exclude``) force the stream path: ``kubectl cp`` copies a whole
        directory or nothing.
        """
        if members and exclude:
            members = tuple(m for m in members if m not in exclude)
        if not fast_collect and not members and not exclude:
            return cmd.kube(
                "cp",
                "--retries=5",
                *(("-c", container) if container else ()),
                f"{source_pod}:{remote_dir}",
                str(local_path),
                namespace=namespace,
                check=False,
            )
        # A selected set is never already-compressed bytes, so it takes the
        # transfer codec like any other plain tree.
        streaming_archive = dir_compressed and not members and not exclude
        # Auto-detected binary + kubeconfig/context/namespace flags.
        kube_argv = [
            cmd._kube_bin,
            *cmd._kubeconfig_args(),
            "--namespace",
            namespace,
            "exec",
            source_pod,
            *(("-c", container) if container else ()),
            "--",
        ]
        # tar must name stdout explicitly: in `tar cf -C dir .` the f flag
        # swallows `-C` as the archive *name* and streams nothing.
        if streaming_archive:
            kube_argv.extend(["tar", "cf", "-", "-C", remote_dir, "."])
        else:
            pipeline = (
                _remote_select_script(remote_dir, members)
                if members
                else "tar cf - "
                + "".join(f"--exclude={shlex.quote(p)} " for p in exclude)
                + f"-C {shlex.quote(remote_dir)} ."
            )
            # bash, not sh: the wrap needs pipefail. The script goes straight
            # to Popen as argv, so no local shell ever re-parses it.
            kube_argv.extend(["bash", "-c", remote_stream_wrap(pipeline)])
        max_attempts = 5
        cp_result = CommandResult(command=" ".join(kube_argv), exit_code=1)
        for cp_attempt in range(1, max_attempts + 1):
            cp_result = DeployHarnessStep._fast_collect_stream(kube_argv, local_path)
            if cp_result.success:
                break
            context.logger.log_warning(
                f"FAST_COLLECT pipeline attempt {cp_attempt}/{max_attempts} "
                f"failed for {remote_dir} (exit={cp_result.exit_code}): "
                f"{(cp_result.stderr or cp_result.stdout)[:300]}"
            )
            if cp_attempt < max_attempts:
                time.sleep(min(5 * cp_attempt, 30))
        return cp_result

    @staticmethod
    def _discover_pvc_results(
        cmd,
        experiment_id: str,
        namespace: str,
        results_dir_prefix: str,
        context: ExecutionContext,
        harness_settled: bool = True,
    ) -> tuple[str | None, dict[str, bool], list[str]]:
        """Find this treatment's result dirs on the PVC and compress them in place.

        Returns ``(data_pod, {dir_name: dir_compressed}, errors)``. Discovered rather
        than reconstructed because the entrypoint may build a path step_06 did not
        predict, which a caller reading over ``exec`` cannot paper over the way a
        copying caller does.
        """
        errors: list[str] = []

        data_pod = find_data_access_pod(
            cmd,
            namespace,
            attempts=context.data_access_lookup_attempts,
            delay=context.data_access_lookup_delay,
            context=context,
        )
        if not data_pod:
            # The results are NOT lost when this fails -- they are on the workload
            # PVC, written by harness pods that have already completed. Say so, and
            # say how to get them, because the next thing that happens is cleanup
            # deleting the pods and the run reporting failure, which reads as
            # "the work is gone" when it is merely uncollected.
            errors.append(
                f"Data access pod not found in namespace '{namespace}' -- "
                f"cannot collect results for {experiment_id}. The results are "
                f"still on the workload PVC; recover them with:\n"
                f"  pod=$(kubectl get pod -n {namespace} "
                f"-l {DATA_ACCESS_LABEL} -o name | head -1)\n"
                f"  kubectl cp -n {namespace} "
                f'"${{pod#pod/}}:/requests/<dir>" ./<dir>   '
                f"# dirs matching {experiment_id}_*"
            )
            return None, {}, errors

        ls_result = cmd.kube(
            "exec",
            data_pod,
            "--",
            "ls",
            "-1",
            results_dir_prefix,
            namespace=namespace,
            check=False,
        )
        if not ls_result.success or not ls_result.stdout.strip():
            errors.append(f"Could not list results on PVC: {ls_result.stderr[:200]}")
            return data_pod, {}, errors

        all_dirs = [
            d.strip() for d in ls_result.stdout.strip().split("\n") if d.strip()
        ]
        matching_dirs = [d for d in all_dirs if experiment_id in d]

        if not matching_dirs:
            message = (
                f"No result directories found for experiment {experiment_id} "
                f"on PVC (found: {all_dirs[:5]})"
            )
            # An error only where nothing local can stand in, or the validators
            # would report the file missing from a path that never had it.
            if context.collect_raw_tree:
                context.logger.log_warning(message)
            else:
                errors.append(message)
            return data_pod, {}, errors

        # Only compress a PVC nothing is still writing to: compression deletes the
        # originals, and a file written after the tar snapshot is in no archive while
        # its parent directory is removed regardless.
        compress_on_pvc = DeployHarnessStep._should_compress_on_pvc(
            cmd, context, data_pod, namespace, harness_settled
        )

        discovered: dict[str, bool] = {}
        for dir_name in matching_dirs:
            # Per dir, not once: a failure here must not make the reader below
            # expect an archive this dir does not have.
            discovered[dir_name] = (
                compress_on_pvc
                and DeployHarnessStep._compress_on_pvc(
                    cmd,
                    data_pod,
                    namespace,
                    f"{results_dir_prefix}/{dir_name}",
                    context,
                )
            )
        return data_pod, discovered, errors

    @staticmethod
    def _prepare_treatment_results_on_pvc(
        cmd,
        experiment_id: str,
        namespace: str,
        results_dir_prefix: str,
        context: ExecutionContext,
        harness_settled: bool = True,
    ) -> tuple[str | None, dict[str, bool], list[str]]:
        # Still compresses, and the validators need real dir names to read.
        data_pod, discovered, errors = DeployHarnessStep._discover_pvc_results(
            cmd, experiment_id, namespace, results_dir_prefix, context, harness_settled
        )
        if discovered:
            kube_bin = "oc" if context.is_openshift else "kubectl"
            context.logger.log_info(
                f"--data-collect skip: leaving {len(discovered)} result dir(s) on "
                f"the PVC under {results_dir_prefix} "
                f"({', '.join(sorted(discovered))}). Copy them later with: "
                f"{kube_bin} cp -n {namespace} {data_pod}:{results_dir_prefix}/"
                f"<dir> ./<dir>"
            )
        return data_pod, discovered, errors

    @staticmethod
    def _collect_treatment_results_discovery(
        cmd,
        experiment_id: str,
        namespace: str,
        results_dir_prefix: str,
        context: ExecutionContext,
        harness_settled: bool = True,
        exclude: tuple[str, ...] = (),
    ) -> tuple[str | None, dict[str, bool], list[str]]:
        # ``fast`` exists because ``oc cp`` costs ~95 min/dir: the ~1.5 GB
        # per_request_lifecycle_metrics.json crosses the exec stream at ~0.3 MB/s.
        data_pod, discovered, errors = DeployHarnessStep._discover_pvc_results(
            cmd, experiment_id, namespace, results_dir_prefix, context, harness_settled
        )
        if not data_pod or not discovered:
            return data_pod, discovered, errors

        local_results_dir = context.run_results_dir()
        local_analysis_dir = context.run_analysis_dir()
        fast_collect = context.collect_fast
        members = KEEP_PLAIN if context.collect_results_only else None

        context.logger.log_info(
            f"Collecting results for {len(discovered)} dir(s): "
            f"{', '.join(sorted(discovered))}"
        )

        for dir_name, dir_compressed in discovered.items():
            local_path = local_results_dir / dir_name
            local_path.mkdir(parents=True, exist_ok=True)

            cp_result = DeployHarnessStep._copy_dir_from_pod(
                cmd,
                data_pod,
                namespace,
                f"{results_dir_prefix}/{dir_name}",
                local_path,
                context,
                fast_collect=fast_collect,
                dir_compressed=dir_compressed,
                members=members,
                exclude=exclude,
            )
            if not cp_result.success:
                errors.append(f"Failed to copy {dir_name}: {cp_result.stderr[:200]}")
                continue

            file_count = sum(1 for f in local_path.rglob("*") if f.is_file())
            context.logger.log_info(f"Collected {file_count} file(s) for {dir_name}")
            if not context.harness_debug and context.harness_wait_timeout != 0:
                sync_analysis_dir(
                    local_path,
                    local_analysis_dir,
                    dir_name,
                )

        return data_pod, discovered, errors

    @staticmethod
    def _collect_treatment_results_from_pods(
        cmd,
        experiment_id: str,
        namespace: str,
        results_dir_prefix: str,
        pod_names: list[str],
        context: ExecutionContext,
        container: str | None = None,
        exclude: tuple[str, ...] = (),
    ) -> list[str]:
        """Collect results directly from each harness pod (--no-pvc mode).

        There is no workload PVC and no data-access pod: each harness pod's
        results live in its own emptyDir, reachable only while the pod is
        alive (it sleeps after writing its completion sentinel). List the
        result directories inside every pod and copy the ones matching this
        experiment before phase 5 deletes the pods -- deletion destroys the
        emptyDir, so a failure here is unrecoverable and must be loud.
        """
        errors: list[str] = []
        local_results_dir = context.run_results_dir()
        local_analysis_dir = context.run_analysis_dir()

        copy_method = (
            "a compressed 'exec | tar' stream (--data-collect fast)"
            if context.collect_fast
            else "'kubectl cp --retries=5'"
        )
        context.logger.log_info(
            f"--no-pvc: collecting results for {experiment_id} from "
            f"{len(pod_names)} harness pod(s) -- copying each pod's emptyDir "
            f"({results_dir_prefix}) to {local_results_dir} via {copy_method} "
            f"before the pods are deleted..."
        )

        for pod_name in pod_names:
            ls_result = cmd.kube(
                "exec",
                pod_name,
                *(("-c", container) if container else ()),
                "--",
                "ls",
                "-1",
                results_dir_prefix,
                namespace=namespace,
                check=False,
            )
            if not ls_result.success:
                errors.append(
                    f"Could not list results in pod '{pod_name}' -- its "
                    f"emptyDir results cannot be recovered after pod "
                    f"deletion: {ls_result.stderr[:200]}"
                )
                continue

            all_dirs = [
                d.strip() for d in ls_result.stdout.strip().split("\n") if d.strip()
            ]
            matching_dirs = [d for d in all_dirs if experiment_id in d]
            if not matching_dirs:
                context.logger.log_warning(
                    f"No result directories found for experiment "
                    f"{experiment_id} in pod '{pod_name}' (found: {all_dirs[:5]})"
                )
                continue

            for dir_name in matching_dirs:
                local_path = local_results_dir / dir_name
                local_path.mkdir(parents=True, exist_ok=True)

                context.logger.log_info(
                    f"Copying {results_dir_prefix}/{dir_name} from pod "
                    f"'{pod_name}' via {copy_method}..."
                )
                cp_result = DeployHarnessStep._copy_dir_from_pod(
                    cmd,
                    pod_name,
                    namespace,
                    f"{results_dir_prefix}/{dir_name}",
                    local_path,
                    context,
                    fast_collect=context.collect_fast,
                    dir_compressed=False,
                    members=KEEP_PLAIN if context.collect_results_only else None,
                    container=container,
                    exclude=exclude,
                )
                if cp_result.success:
                    file_count = sum(1 for f in local_path.rglob("*") if f.is_file())
                    context.logger.log_info(
                        f"Collected {file_count} file(s) for {dir_name} "
                        f"from pod '{pod_name}'"
                    )
                    if not context.harness_debug and context.harness_wait_timeout != 0:
                        sync_analysis_dir(local_path, local_analysis_dir, dir_name)
                else:
                    errors.append(
                        f"Failed to copy {dir_name} from pod '{pod_name}': "
                        f"{cp_result.stderr[:200]}"
                    )
        return errors

    @staticmethod
    def _collect_treatment_results(
        cmd,
        experiment_id: str,
        namespace: str,
        results_dir_prefix: str,
        context: ExecutionContext,
        parallelism: int = 1,
    ) -> list[str]:
        """Collect results for a single treatment from the data-access pod.

        Uses shared helpers for pod discovery, per-pod copy, analysis sync,
        and per-pod upload.
        """
        errors: list[str] = []

        data_pod = find_data_access_pod(
            cmd,
            namespace,
            attempts=context.data_access_lookup_attempts,
            delay=context.data_access_lookup_delay,
            context=context,
        )
        if not data_pod:
            # As above: uncollected is not lost. Point at the PVC copy.
            errors.append(
                f"Data access pod not found in namespace '{namespace}' \u2014 "
                f"cannot collect results for {experiment_id}. The results are "
                f"still on the workload PVC; recover them with:\n"
                f"  pod=$(kubectl get pod -n {namespace} "
                f"-l {DATA_ACCESS_LABEL} -o name | head -1)\n"
                f"  kubectl cp -n {namespace} "
                f'"${{pod#pod/}}:/requests/<dir>" ./<dir>   '
                f"# dirs matching {experiment_id}_*"
            )
            return errors

        local_results_dir = context.run_results_dir()
        local_analysis_dir = context.run_analysis_dir()

        context.logger.log_info(
            f"Collecting results for {parallelism} pod(s): {experiment_id}..."
        )

        for i in range(1, parallelism + 1):
            pod_suffix = f"{experiment_id}_{i}"

            local_path, success, err_msg = collect_pod_results(
                cmd,
                data_pod,
                namespace,
                results_dir_prefix,
                experiment_id,
                i,
                local_results_dir,
                context,
            )

            if success:
                # Sync analysis sub-directory to dedicated analysis dir.
                # Matches bash condition: dir exists AND not debug AND
                # timeout != 0 (functions.sh line 445).
                if not context.harness_debug and context.harness_wait_timeout != 0:
                    sync_analysis_dir(
                        local_path,
                        local_analysis_dir,
                        pod_suffix,
                    )
                # Upload per-pod results to cloud storage immediately
                # after collection (matches bash per-pod upload_results call).
                if context.harness_output != "local":
                    upload_err = upload_results_dir(
                        cmd,
                        local_path,
                        context.harness_output,
                        context,
                    )
                    if upload_err:
                        errors.append(upload_err)
            else:
                errors.append(err_msg)

        return errors

    @staticmethod
    def _should_compress_on_pvc(
        cmd,
        context: ExecutionContext,
        data_pod: str,
        namespace: str,
        harness_settled: bool,
    ) -> bool:
        """True when it is safe to compress this result set in place on the PVC.

        Extracted so the gate on an irreversible delete is testable without a live
        `kubectl exec`. Every reason to decline warns exactly once; the pod probe is
        last so a driver that could not read the archive back never pays for it.
        """
        if not context.compress_output:
            return False

        # Only compress a PVC nothing is still writing to: compression deletes the
        # originals, and a file written after the tar snapshot is in no archive while
        # its parent directory is removed regardless.
        if not DeployHarnessStep._pvc_settled(context, harness_settled):
            context.logger.log_warning(
                "Harness did not complete -- collecting results uncompressed so "
                "nothing still being written is deleted"
            )
            return False

        if not DeployHarnessStep._pvc_has_zstd(cmd, data_pod, namespace):
            context.logger.log_warning(
                "zstd not found in the data-access pod -- collecting results "
                "uncompressed. Rebuild the benchmark image to enable "
                "PVC-side compression."
            )
            return False

        return True

    @staticmethod
    def _pvc_settled(context: ExecutionContext, harness_settled: bool) -> bool:
        """True when nothing can still be writing to the PVC.

        Compression deletes the originals, so both halves matter: on a wait timeout
        the harness pod is still Running, and wait_timeout 0 skips the wait entirely
        so nothing ever observed the harness finish.
        """
        return harness_settled and context.harness_wait_timeout != 0

    @staticmethod
    def _pvc_has_zstd(cmd, data_pod: str, namespace: str) -> bool:
        """True when the data-access pod ships a ``zstd`` binary.

        Probed, not assumed: older images predate zstd being baked in, and a
        restricted SCC rules out installing it at runtime.

        ``zstd --version`` rather than ``command -v zstd``: the latter needs a
        shell, and one argv element per word is what ``sh -c`` expects as its
        script -- ``sh -c command -v zstd`` instead runs the bare ``command``
        builtin with ``-v`` as ``$0``, which exits 0 with no output whether or not
        zstd exists.
        """
        probe = cmd.kube_exec(
            data_pod,
            "zstd",
            "--version",
            namespace=namespace,
            check=False,
        )
        return probe.success

    @staticmethod
    def _compress_on_pvc(
        cmd,
        data_pod: str,
        namespace: str,
        remote_dir: str,
        context: ExecutionContext,
    ) -> bool:
        """Compress one PVC results dir in place. False leaves it untouched."""
        # bash, not sh: the benchmark image is debian-slim, where /bin/sh is dash
        # and `set -o pipefail` is an "Illegal option" that kills the script on its
        # first statement -- so every run would degrade to uncompressed collection.
        # The script needs pipefail to keep a broken `zstd -dc` from being read as
        # an empty member list.
        result = cmd.kube_exec(
            data_pod,
            "bash",
            "-c",
            remote_compress_script(remote_dir, level=context.compress_level),
            namespace=namespace,
            check=False,
        )
        if not result.success:
            context.logger.log_warning(
                f"PVC-side compression failed for {remote_dir} "
                f"(exit={result.exit_code}), collecting uncompressed: "
                f"{(result.stderr or result.stdout)[:300]}"
            )
            return False
        return True

    @staticmethod
    def _fast_collect_stream(kube_argv: list[str], local_path: Path) -> CommandResult:
        """Stream ``<kube> exec ... -- tar c*`` stdout into local ``tarfile``.

        Pure-Python replacement for a ``kube exec ... | tar x -C`` shell pipe:
        no shell, no local ``tar`` binary, no quoting. Returns a CommandResult
        so the caller keeps its uniform success/stderr handling. The pod picks
        the codec, so the stream is read with ``r|*``, which detects it.
        """
        cmd_str = " ".join(kube_argv)
        try:
            # stderr goes to a file: a pipe nobody reads while stdout drains
            # fills up, and then the child and the reader wait for each other.
            with (
                tempfile.TemporaryFile() as err,
                subprocess.Popen(kube_argv, stdout=subprocess.PIPE, stderr=err) as proc,
            ):
                # ``r|*`` = streaming read; tarfile consumes bytes as they land
                # on stdout without seeking, so it works on a live pipe.
                try:
                    with tarfile.open(fileobj=proc.stdout, mode="r|*") as tar:
                        # ``filter="data"`` rejects absolute paths, ``..`` and
                        # device entries (default in Py 3.14+, safe elsewhere).
                        tar.extractall(path=local_path, filter="data")
                    exit_code = proc.wait()
                    error = None
                except Exception as exc:  # noqa: BLE001 -- must not leak the child
                    proc.kill()
                    proc.wait()
                    exit_code = proc.returncode or 1
                    error = exc
                err.seek(0)
                stderr = err.read().decode("utf-8", errors="replace")
        except OSError as exc:
            return CommandResult(command=cmd_str, exit_code=1, stderr=str(exc))
        if error is not None:
            stderr = f"{error}\n{stderr}"
        return CommandResult(command=cmd_str, exit_code=exit_code, stderr=stderr)

    # ------------------------------------------------------------------
    # Template rendering and helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _rand_suffix(length: int = 8) -> str:
        """Generate a random lowercase alphanumeric suffix.

        The first character is always a letter. The suffix is used on its own as
        the ``llmdbench.ai/treatment`` label value when there is no named
        treatment, and a value such as ``123456``, ``12e345`` or ``0x1abc``
        is read by the YAML decoder as a number, which kubectl then rejects
        with "cannot unmarshal number into ... metadata.labels".
        """
        first = random.choice(string.ascii_lowercase)
        rest = random.choices(
            string.ascii_lowercase + string.digits, k=max(length - 1, 0)
        )
        return first + "".join(rest)

    @staticmethod
    def _profile_mounts(context: ExecutionContext, harness_name: str) -> list[str]:
        """Return profile ConfigMaps to mount into the harness pod."""
        if not context.harness_debug:
            return [harness_name]

        profiles_root = context.workload_profiles_dir()
        if not profiles_root.is_dir():
            return [harness_name]

        mounts = [
            path.name
            for path in sorted(profiles_root.iterdir())
            if path.is_dir() and any(child.is_file() for child in path.iterdir())
        ]
        return mounts or [harness_name]

    def _grant_debug_privileged_scc(self, context, spec, service_account: str) -> None:
        """Bind the harness ServiceAccount to the privileged SCC (OpenShift).

        Applied once per (namespace, serviceaccount) pair per run. A failed
        grant is logged but does not abort the deploy: the pod itself will be
        rejected by SCC admission and that error is surfaced normally.
        """
        applied = getattr(self, "_debug_scc_granted", None)
        if applied is None:
            applied = set()
            self._debug_scc_granted = applied
        key = (spec.harness_ns, service_account)
        if key in applied:
            return

        manifest = (
            "apiVersion: rbac.authorization.k8s.io/v1\n"
            "kind: RoleBinding\n"
            "metadata:\n"
            "  name: llmdbench-harness-debug-privileged-scc\n"
            f"  namespace: {spec.harness_ns}\n"
            "  labels:\n"
            "    llmdbench.ai/purpose: harness-debug\n"
            "subjects:\n"
            "- kind: ServiceAccount\n"
            f"  name: {service_account}\n"
            f"  namespace: {spec.harness_ns}\n"
            "roleRef:\n"
            "  kind: ClusterRole\n"
            "  name: system:openshift:scc:privileged\n"
            "  apiGroup: rbac.authorization.k8s.io\n"
        )
        binding_path = (
            context.run_dir() / f"harness-debug-privileged-scc-{spec.harness_ns}.yaml"
        )
        binding_path.write_text(manifest, encoding="utf-8")

        result = spec.cmd.kube("apply", "-f", str(binding_path), check=False)
        if result.success:
            applied.add(key)
            context.logger.log_info(
                f"Granted privileged SCC to ServiceAccount/{service_account} "
                f"in ns/{spec.harness_ns} for harness debug pod"
            )
        else:
            context.logger.log_warning(
                f"Could not grant privileged SCC to "
                f"ServiceAccount/{service_account} in ns/{spec.harness_ns} "
                f"(needs cluster-admin); the debug pod may be rejected by "
                f"SCC admission: {result.stderr}"
            )

    @staticmethod
    def _render_template(template_content: str, values: dict) -> str:
        """Render a Jinja2 template with the harness pod values."""
        env = Environment(
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=False,
        )

        # Register custom filters matching RenderPlans
        env.filters["toyaml"] = DeployHarnessStep._toyaml_filter
        env.filters["is_empty"] = DeployHarnessStep._is_empty_filter
        env.filters["default_if_empty"] = DeployHarnessStep._default_if_empty_filter
        env.filters["b64encode"] = DeployHarnessStep._b64encode_filter
        env.filters["tojson"] = lambda value: json.dumps(value, separators=(",", ":"))

        template = env.from_string(template_content)
        return template.render(**values)

    @staticmethod
    def _toyaml_filter(
        value: Any, indent: int = 0, default_flow_style: bool = False
    ) -> str:
        """Convert Python object to YAML string."""
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (dict, list)) and len(value) == 0:
            return ""
        result = yaml.dump(
            value, default_flow_style=default_flow_style, allow_unicode=True
        ).rstrip()
        if indent > 0:
            lines = result.split("\n")
            return "\n".join(
                " " * indent + line if line.strip() else line for line in lines
            )
        return result

    @staticmethod
    def _is_empty_filter(value: Any) -> bool:
        """Check if value is empty."""
        if value is None:
            return True
        if isinstance(value, str) and not value.strip():
            return True
        if isinstance(value, (dict, list)) and len(value) == 0:
            return True
        return False

    @staticmethod
    def _default_if_empty_filter(value: Any, default_value: Any) -> Any:
        """Return default value if value is empty."""
        if DeployHarnessStep._is_empty_filter(value):
            return default_value
        return value

    @staticmethod
    def _context_secret_manifest(name: str, namespace: str, encoded: str) -> dict:
        """Secret carrying *encoded* (base64 kubeconfig) under CONTEXT_SECRET_KEY.

        ``data`` values are base64 on the wire, so the env var a
        ``secretKeyRef`` yields is *encoded* itself.
        """
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name, "namespace": namespace},
            "data": {
                CONTEXT_SECRET_KEY: base64.b64encode(encoded.encode("utf-8")).decode(
                    "utf-8"
                )
            },
        }

    def _ensure_context_secret(
        self,
        context: ExecutionContext,
        cmd: Any,
        plan_config: dict | None,
        harness_ns: str,
    ) -> str:
        """Store the driver's kubeconfig in a Secret for the harness pods.

        Returns the Secret name the pods should reference, or ``""`` when no
        kubeconfig is shared (none configured, or the Secret could not be
        written -- the pod then runs without it and in-pod kubectl falls back
        to the pod's ServiceAccount).

        The value goes to kubectl on stdin, which the executor never logs, and
        is never written to the workspace. Create, or merge-patch only
        CONTEXT_SECRET_KEY when the Secret exists: standup's key in the same
        Secret (mounted by model pods) is left as it is. Not ``apply``: a
        server-side apply takes over and drops standup's client-side-applied
        key, and a client-side apply shares one last-applied annotation with
        standup, whose next apply would drop this key. The Secret is shared
        with standup and with concurrent stacks, so run cleanup leaves it;
        teardown deletes it.
        """
        kubeconfig_path = context.kubeconfig
        if not kubeconfig_path or not Path(kubeconfig_path).is_file():
            return ""
        encoded = self._b64encode_filter(
            Path(kubeconfig_path).read_text(encoding="utf-8")
        )
        if not encoded:
            return ""

        secret_name = self._resolve(
            plan_config,
            "control.contextSecretName",
            default=DEFAULT_CONTEXT_SECRET,
        )
        manifest = self._context_secret_manifest(secret_name, harness_ns, encoded)
        result = cmd.execute(
            cmd.kube_argv("create", "--namespace", harness_ns, "-f", "-"),
            check=False,
            stdin=json.dumps(manifest),
        )
        if not result.success and "AlreadyExists" in result.stderr:
            result = cmd.execute(
                cmd.kube_argv(
                    "patch",
                    "secret",
                    secret_name,
                    "--namespace",
                    harness_ns,
                    "--type=merge",
                    "--patch-file=/dev/stdin",
                ),
                check=False,
                stdin=json.dumps({"data": manifest["data"]}),
            )
        if result.dry_run:
            context.logger.log_info(
                f"[DRY RUN] Would store the kubeconfig in secret/{secret_name} "
                f"(key {CONTEXT_SECRET_KEY}) in ns/{harness_ns}"
            )
            return secret_name
        if not result.success:
            context.logger.log_warning(
                f"Could not write secret/{secret_name} in ns/{harness_ns} "
                f"({result.stderr.strip()[:300]}). Harness pods will run WITHOUT "
                f"the driver kubeconfig: kubectl inside them (metrics scraping, "
                f"collect_metrics.sh) uses the pod's ServiceAccount, which may "
                f"lack the access it needs. Grant create/patch on secrets in "
                f"ns/{harness_ns} to restore it."
            )
            return ""
        context.logger.log_info(
            f"Kubeconfig for in-pod kubectl stored in secret/{secret_name} "
            f"(ns/{harness_ns})"
        )
        return secret_name

    @staticmethod
    def _b64encode_filter(value: str) -> str:
        """Base64-encode a plain-text string."""
        if not value or not isinstance(value, str):
            return value
        return base64.b64encode(value.encode("utf-8")).decode("utf-8")

    @staticmethod
    def _no_pvc_keepalive_command(harness_command: str, results_dir_prefix: str) -> str:
        """Wrap the harness command so the pod outlives the benchmark.

        With --no-pvc the results live in the pod's emptyDir, which is only
        reachable while the pod runs. Record the harness exit code in a
        sentinel file (polled by wait_for_harness_sentinels) and sleep so
        phase 3 can copy the results out before phase 5 deletes the pod.
        """
        sentinel = f"{results_dir_prefix}/{HARNESS_DONE_SENTINEL}"
        return f"({harness_command}); echo $? > {sentinel}; sleep infinity"

    @staticmethod
    def _wants_run_summary(harness_name: str, context: ExecutionContext) -> bool:
        return (
            harness_name == EVAL_HARNESS
            and not context.no_pvc
            and not context.harness_debug
        )

    @staticmethod
    def _eval_image(plan_config: dict) -> dict:
        image = DeployHarnessStep._require_config(plan_config, "harness", "evalImage")
        if not image:
            raise KeyError(
                f"{EVAL_HARNESS} needs harness.evalImage: the image its tasks run in"
            )
        return image

    @staticmethod
    def _task_exit_command(
        harness_command: str, results_dir: str, keepalive: bool = False
    ) -> str:
        end = "sleep infinity" if keepalive else "exit $rc"
        return (
            # not $$: the kubelet turns it into $
            f"mkdir -p {results_dir}; read -r pid _ < /proc/self/stat; "
            f"echo $pid > {results_dir}/{TASK_PID_MARKER}; "
            f"({harness_command}); rc=$?; "
            f"echo $rc > {results_dir}/{TASK_EXIT_MARKER}; {end}"
        )

    @staticmethod
    def _task_report_command(
        results_dir: str,
        results_dir_prefix: str,
        timeout: int,
        no_pvc: bool = False,
        analyzer: str = f"/workspace/harnesses/{EVAL_ANALYZER}",
        watch_pid: bool = True,
        poll: int = 5,
    ) -> str:
        task_exit = f"{results_dir}/{TASK_EXIT_MARKER}"
        pid_file = f"{results_dir}/{TASK_PID_MARKER}"
        done = (
            f"{results_dir_prefix if no_pvc else results_dir}/{HARNESS_DONE_SENTINEL}"
        )
        task_gone = (
            f" || {{ [ -f {pid_file} ] && [ ! -d /proc/$(cat {pid_file}) ]; }}"
            if watch_pid
            else ""
        )
        # without a PVC the pod must stay up, or its emptyDir can not be read
        give_up = "sleep infinity" if no_pvc else "exit 0"
        parts = [
            f"export LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR={results_dir}",
            "waited=0",
            (
                f"until [ -f {task_exit} ]{task_gone}; do "
                f"if [ {timeout} -gt 0 ] && [ $waited -ge {timeout} ]; then {give_up}; fi; "
                f"sleep {poll}; waited=$((waited + {poll})); done"
            ),
            f"{analyzer} || true",
            f"cat {task_exit} > {done} 2>/dev/null || echo 137 > {done}",
        ]
        if no_pvc:
            parts.append("sleep infinity")
        return "; ".join(parts)

    @staticmethod
    def _run_summary_deadline(timeout: int, summary_cfg: dict) -> int:
        return timeout + summary_cfg["waitTimeout"] if timeout else 0

    @staticmethod
    def _run_summary_command(
        results_dir_prefix: str,
        experiment_id: str,
        tasks: int,
        deadline: int,
        # copying to /usr/local/bin fails for a random UID
        script: str = f"/workspace/harnesses/{RUN_SUMMARY_SCRIPT.name}",
    ) -> str:
        return (
            f"python3 {script} --expect {tasks} --deadline {deadline} "
            f"{shlex.quote(results_dir_prefix)} {shlex.quote(experiment_id)} || true"
        )

    def _wait_for_run_summary(
        self,
        spec: _TreatmentSpec,
        pod_name: str,
        treatment_label_value: str,
        summary_cfg: dict,
        context: ExecutionContext,
    ) -> bool:
        errors = wait_for_pods_by_selector(
            spec.cmd,
            f"app={spec.pod_label},{TREATMENT_LABEL}={treatment_label_value},"
            f"{ROLE_LABEL}={RUN_SUMMARY_ROLE}",
            spec.harness_ns,
            summary_cfg["waitTimeout"],
            context,
        )
        if not errors:
            return True
        logs = spec.cmd.kube(
            "logs", pod_name, "--tail", "20", namespace=spec.harness_ns, check=False
        )
        tail = (logs.stdout or "").strip() if logs.success else ""
        for error in errors:
            context.logger.log_warning(f"Run summary not written: {error}")
        if tail:
            context.logger.log_warning(f"Run summary pod log:\n{tail}")
        return False

    @staticmethod
    def _build_harness_command(
        harness_executable: str,
        profile_name: str,
        harness_name: str,
        results_dir: str,
        entrypoint: str = "llm-d-benchmark.sh",
        dataset_url: str | None = None,
        treatment_name: str = "",
        treatment_group: str = "",
        concurrent_with: str = "",
    ) -> str:
        """Build the shell command that runs inside the harness pod.

        Pre-computes all paths (harness script, analyzer, results dir)
        and exports them before calling the entrypoint.  This matches
        the old ``run.sh`` approach where the workstation is the source
        of truth -- the entrypoint's auto-discovery block (line 56) is
        skipped because ``LLMDBENCH_RUN_EXPERIMENT_HARNESS_NAME_AUTO``
        stays at its default value of ``1``.

        The entrypoint still handles: kubeconfig setup, pre/post vLLM
        metrics scraping, harness execution with retries, and
        in-container analysis.

        The entrypoint is configurable via ``harness.entrypoint`` in
        the scenario YAML (default: ``llm-d-benchmark.sh``).
        """
        # Derive the harness script and analyzer names the same way
        # llm-d-benchmark.sh would (matching its find/grep logic)
        harness_script = f"{harness_name}-{harness_executable}"
        analyzer_script = f"{harness_name}-analyze_results.sh"
        if harness_name == "nop":
            analyzer_script = "nop-analyze_results.py"

        parts: list[str] = []

        # Pre-compute all vars -- entrypoint uses them directly
        parts.append(f"export LLMDBENCH_RUN_EXPERIMENT_HARNESS={harness_script}")
        parts.append(f"export LLMDBENCH_RUN_EXPERIMENT_ANALYZER={analyzer_script}")
        parts.append(f"export LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR={results_dir}")
        parts.append(f"export LLMDBENCH_CONTROL_WORK_DIR={results_dir}")
        parts.append(
            f"export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME={profile_name}"
        )

        # Capture harness timing and version for benchmark report population
        parts.append("export LLMDBENCH_HARNESS_START=$(date -u +%Y-%m-%dT%H:%M:%SZ)")
        parts.append(f"export LLMDBENCH_HARNESS_ARGS='--workload {profile_name}'")

        # Extract harness version from repos.txt at runtime (set inside container)
        parts.append(
            f"export LLMDBENCH_HARNESS_VERSION=$(grep '^{harness_name}:' "
            f"/workspace/repos.txt 2>/dev/null | cut -d' ' -f3 || echo 'unknown')"
        )

        # Propagate dataset URL so harness scripts can download from S3/etc.
        if dataset_url:
            parts.append(f"export LLMDBENCH_RUN_DATASET_URL={dataset_url}")

        # Quoted: these come from user-authored YAML and are spliced into a
        # shell command.
        if treatment_name:
            parts.append(
                f"export LLMDBENCH_TREATMENT_NAME={shlex.quote(treatment_name)}"
            )
        if treatment_group:
            parts.append(
                f"export LLMDBENCH_TREATMENT_GROUP={shlex.quote(treatment_group)}"
            )
        if concurrent_with:
            parts.append(
                f"export LLMDBENCH_TREATMENT_CONCURRENT_WITH="
                f"{shlex.quote(concurrent_with)}"
            )

        # Call the entrypoint without --harness flag so NAME_AUTO stays 1
        # and the auto-discovery block is skipped (our exports are used as-is)
        parts.append(entrypoint)

        return "; ".join(parts)

    @staticmethod
    def _treatment_profile_name(base_name: str, treatment: dict | None) -> str:
        """Generate a treatment-specific profile filename."""
        if not treatment or not isinstance(treatment, dict):
            return base_name
        treatment_name = treatment.get("name", "")
        if not treatment_name:
            return base_name
        source_name = treatment.get("profile") or base_name
        if source_name.endswith(".in"):
            source_name = source_name[:-3]
        stem = Path(source_name).stem
        suffix = Path(source_name).suffix
        return f"{stem}-{treatment_name}{suffix}"

    def _load_plan_config(self, context: ExecutionContext) -> dict | None:
        """Load plan config from the first rendered stack."""
        rendered_paths = getattr(context, "rendered_stacks", [])
        for stack_path in rendered_paths or []:
            config_file = stack_path / "config.yaml"
            if config_file.exists():
                with open(config_file, encoding="utf-8") as f:
                    return yaml.safe_load(f)
        return None

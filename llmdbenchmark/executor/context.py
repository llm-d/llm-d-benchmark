"""Shared execution context carried through all pipeline phases."""

from __future__ import annotations

import random
import string
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from llmdbenchmark.executor.protocols import LoggerProtocol
from llmdbenchmark.utilities.archive import DEFAULT_LEVEL as DEFAULT_COMPRESS_LEVEL

if TYPE_CHECKING:
    from llmdbenchmark.executor.command import CommandExecutor

#: Label carrying ``ExecutionContext.run_id`` on everything a run creates in the
#: harness namespace (harness pods, profile and script ConfigMaps), so that
#: concurrent runs sharing the namespace only ever select their own objects.
RUN_ID_LABEL = "llmdbench.ai/run-id"


def new_run_id() -> str:
    """A fresh id for one invocation: ``<UTC yyyymmdd-hhmmss>-<6 random chars>``.

    Valid as a label value and as a ConfigMap name suffix. The timestamp keeps
    ids sortable and readable; the random part keeps two runs started in the
    same second (two CI jobs) apart.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    rand = random.choice(string.ascii_lowercase) + "".join(
        random.choices(string.ascii_lowercase + string.digits, k=5)
    )
    return f"{stamp}-{rand}"


@dataclass
class ExecutionContext:  # pylint: disable=too-many-instance-attributes
    """Shared state passed through all steps and phases, populated incrementally."""

    # Core paths
    plan_dir: Path
    workspace: Path
    base_dir: Path | None = None  # project root (for templates, scenarios, etc.)
    specification_file: str | None = None  # resolved --spec path
    rendered_stacks: list[Path] = field(default_factory=list)
    # Optional CLI filter: if set, per-stack steps only execute for stacks
    # whose name appears here. Useful in multi-stack scenarios to run
    # (or re-run) just one pool - e.g. `--stack pool-a` when benchmarking
    # a single model in the multi-model-optimized-baseline scenario. Global
    # steps are unaffected. Empty / None means "all stacks" (existing
    # behavior).
    stack_filter: list[str] | None = None

    # Execution flags
    dry_run: bool = False
    verbose: bool = False
    non_admin: bool = False
    current_phase: Any = None  # Phase enum, set at runtime to avoid circular import
    deep_clean: bool = False  # teardown: wipe all resources in namespaces
    remove_prism: bool = False  # teardown: also remove the persistent llm-d-prism
    release: str = "llmdbench"  # Helm release name prefix
    # Stored in the cluster for `update` to reuse. Runtime only, never a
    # config knob.
    invocation_params: dict[str, str] = field(default_factory=dict)

    # Kubernetes connection info (resolved at runtime by step 00)
    cluster_url: str | None = None
    cluster_token: str | None = None
    kubeconfig: str | None = None

    # Platform detection flags (set by step 00)
    is_openshift: bool = False
    is_gke: bool = False
    is_kind: bool = False
    is_minikube: bool = False
    # Resolved cluster metadata
    cluster_name: str | None = None  # hostname from API server URL
    cluster_server: str | None = None  # full API server URL
    context_name: str | None = None  # kube context name
    username: str | None = None  # current user for labeling

    # Namespace info (populated from plan config / CLI overrides)
    namespace: str | None = None
    harness_namespace: str | None = None
    wva_namespace: str | None = None

    # OpenShift UID range -- (first_uid + 1) from openshift.io/sa.scc.uid-range
    proxy_uid: int | None = None

    # Model info (populated from plan config)
    model_name: str | None = None  # e.g. "meta-llama/Llama-3.1-8B"

    # Deployed state (populated during standup, consumed by run)
    deployed_endpoints: dict[str, str] = field(default_factory=dict)
    # stack -> URL reachable from outside the cluster (standup step 09).
    external_endpoints: dict[str, str] = field(default_factory=dict)
    # Stacks whose OpenShift Route could not be created (standup step 09);
    # later steps skip their route checks.
    route_failed_stacks: set[str] = field(default_factory=set)
    deployed_methods: list[str] = field(default_factory=list)

    # Node resource discovery (populated during step 03)
    accelerator_resource: str | None = None  # e.g. "nvidia.com/gpu"
    network_resource: str | None = None  # e.g. "rdma/rdma_shared_device_a"

    # Experiment state (populated during run)
    experiment_treatments: list[dict] | None = None
    results_dir: Path | None = None

    # Harness pods deployed in this run (step_06 writes, step_07/08/10 reads)
    deployed_pod_names: list[str] = field(default_factory=list)

    # Identifies this invocation's objects in a shared harness namespace
    # (labelled RUN_ID_LABEL); see new_run_id().
    run_id: str = field(default_factory=new_run_id)

    # Experiment IDs generated in this run (step_06 writes, step_08 reads)
    experiment_ids: list[str] = field(default_factory=list)
    # (stack, treatment) -> experiment IDs of its successful runs, in run order
    treatment_runs: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    _experiment_ids_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    # Run-phase configuration (set by _execute_run)
    harness_name: str | None = None
    harness_profile: str | None = None
    workload_file_path: str | None = None
    experiment_treatments_file: str | None = None
    profile_overrides: str | None = None
    # --per-band-traffic: discover the EPP flow-control bands plus the
    # InferenceObjectives that target them and run one workload treatment
    # per band, all concurrent (see llmdbenchmark.experiment.bands).
    per_band_traffic: bool = False
    per_band_overrides_file: str | None = None
    # Whether the operator pinned max_parallel_treatments by hand (CLI flag
    # or experiments YAML); band mode may raise the cap to the instance
    # count, but must never override an explicit choice.
    max_parallel_treatments_explicit: bool = False
    harness_output: str = "local"
    harness_parallelism: int = 1
    harness_wait_timeout: int = 3600
    # Retry budget for locating the data-access pod, which gates result
    # collection: a single failed API call there discards a completed run whose
    # output is still on the PVC. Tunable because how flaky the apiserver is is a
    # property of the cluster, not of the code.
    data_access_lookup_attempts: int = 5
    data_access_lookup_delay: float = 3.0
    harness_debug: bool = False
    harness_skip_run: bool = False
    # How much result data crosses the exec tunnel: "default" (``oc cp``), "fast"
    # (a compressed ``oc exec | tar`` stream -- same files, quicker, retried), "results"
    # (KEEP_PLAIN only) or "skip" (nothing; it stays on the PVC). See step_07.
    harness_data_collect: str = "default"
    # Compress each result set on the PVC before collecting, so the archive crosses
    # the tunnel. Nothing is compressed on the driver; reports and metadata stay
    # plain so results_store can still index the collected tree.
    compress_output: bool = True
    compress_level: int = DEFAULT_COMPRESS_LEVEL
    # When True, reset the vLLM prefix, multimodal, and encoder caches
    # (POST /reset_prefix_cache?reset_external=true, /reset_mm_cache,
    # /reset_encoder_cache) on every serving pod before each treatment's run,
    # so every treatment starts against cold caches; reset_external asks vLLM
    # to clear connector-managed tiers too. Set via the top-level
    # ``reset_caches`` key in the --experiments YAML. Requires the server to run with
    # VLLM_SERVER_DEV_MODE=1 (the repo default); resets are non-fatal.
    reset_caches: bool = False
    # When True, any reset_caches warning (no pods, 404 with dev mode off,
    # success=false after the retries) aborts the run before that treatment
    # group starts instead of running it warm. Rejected without ``reset_caches``; cannot
    # see through LMCache. Top-level ``reset_caches_required`` key in the YAML.
    reset_caches_required: bool = False
    # Retry a failed treatment up to this many times, each attempt deleting
    # its pods and faulty results and re-running with a fresh experiment_id
    # (so reset_caches re-fires). 1 = no retry.
    treatment_max_attempts: int = 1
    # Abort the treatment loop once a treatment exhausts its attempts, instead
    # of recording it failed and continuing to the remaining treatments.
    treatment_stop_on_error: bool = False
    # Run the whole list of run treatments this many times; step_12 then writes
    # the mean and spread of each metric.
    repeats: int = 1
    # Gate treatment success on the harness-reported failure count, not just
    # pod state. Schema is workload-specific (see _FAILURE_VALIDATORS and the
    # load.type fallback in step_07); an unrecognized workload warns and
    # falls back to pod state.
    validate_failures: bool = False
    # Empty = one group per treatment. A runtime concern like dry_run, so it
    # never reaches config.yaml.
    treatment_groups: list[Any] = field(default_factory=list)
    max_parallel_treatments: int = 1
    harness_service_account: str | None = None
    harness_envvars_to_pod: str | None = None
    harness_data_access_timeout: int = 120

    # Path to local llm-d repository clone (for kustomize method)
    llmd_repo_path: str | None = None

    # When True and kustomize is the only deploy method, skip the
    # heavyweight infra steps (2-5) that are not part of the guide
    # README.  The README handles its own prerequisites (CRDs,
    # namespace creation).  Override with --full-infra on the CLI.
    kustomize_skip_infra: bool = True

    # Total pod deletions allowed across a phase when a pod lands in a failure
    # state a restart may clear (CrashLoopBackOff, Error, OOMKilled). Some pods
    # come up broken and only recover once deleted, so this trades a bounded
    # amount of churn for a standup that survives it. Deliberately a single
    # phase-wide total rather than per-pod: the cap is on how much churn the
    # phase is allowed, not on how stubborn any one pod may be.
    # 0 (default) disables the mechanism -- a crashing pod fails the wait
    # immediately, as it always has.
    pod_restart_budget: int = 0
    # Seconds added to the wait deadline per restart, covering the replacement
    # pod's image pull and model load.
    pod_restart_grace: int = 300

    # Standup pod deployment timeouts
    kustomize_deploy_timeout: int = 900
    standalone_deploy_timeout: int = 900
    nok8s_deploy_timeout: int = 900
    gateway_deploy_timeout: int = 120
    modelservice_deploy_timeout: int = 1500

    # No-Kubernetes (nok8s) deployment: run the stack + harness as local
    # containers on the host, with no cluster at all.  When container_only is
    # True, cluster resolution is skipped and steps talk to docker/podman.
    container_only: bool = False
    container_runtime: str = "docker"
    # Where that runtime runs: "localhost" (default) or ssh://[user@]host[:port]
    # [/socket] for a remote node. Steps read the per-stack value from the
    # rendered launch spec; this is the scenario-wide fallback.
    container_connection: str = "localhost"

    pvc_bind_timeout: int = 240

    # --no-pvc: run the harness without the workload PVC / data-access pod
    # (for clusters where users cannot provision PVCs). Results live in each
    # harness pod's emptyDir and are copied from the pod itself -- kept alive
    # by a post-run sentinel + sleep -- before the pod is deleted.
    no_pvc: bool = False
    compile_cache_no_pvc_warned: bool = field(default=False, repr=False)

    # --no-cleanup: leave harness pods and their ConfigMaps in place after
    # the run (skip step 06's phase-5 pod deletion and step 11), so users
    # can inspect logs, exec in, or re-copy results. The next run's step 01
    # removes leftovers by label.
    no_cleanup: bool = False

    # --run-budget (llmdbenchmark/run/run_budget.py): wall-clock seconds the run
    # phase may take. None = no budget, today's behaviour. The deadline is a
    # time.monotonic() value set when the run phase starts (never under
    # --dry-run). run_budget_expired records that the budget cut the run short,
    # so the CLI exits RUN_BUDGET_EXIT_CODE. run_budget_profile_bounded is set by
    # step 05: True when every rendered profile ends its own traffic in time.
    run_budget: int | None = None
    run_budget_deadline: float | None = None
    run_budget_expired: bool = False
    run_budget_profile_bounded: bool = False

    # Teardown timeouts
    fma_teardown_timeout: int = 120

    # Run-only mode (existing-stack)
    endpoint_url: str | None = None
    run_config_file: str | None = None
    generate_config_only: bool = False
    dataset_url: str | None = None

    logger: LoggerProtocol | None = field(default=None, repr=False)

    # Built once on first use and shared by every CommandExecutor rebuild, so
    # the count survives the executor being recreated mid-phase.
    _restart_budget: Any = field(default=None, repr=False)

    # Call rebuild_cmd() after changing kubeconfig or is_openshift.
    cmd: CommandExecutor | None = field(default=None, repr=False)

    _cluster_resolved: bool = field(default=False, repr=False)

    # Command paths (auto-detected)
    kubectl_cmd: str = "kubectl"
    helm_cmd: str = "helm"
    helmfile_cmd: str = "helmfile"
    python_cmd: str = "python3"

    @property
    def restart_budget(self):
        """The phase-wide pod restart budget, created on first access."""
        if self._restart_budget is None:
            from llmdbenchmark.utilities.podstate import RestartBudget

            self._restart_budget = RestartBudget(self.pod_restart_budget)
        return self._restart_budget

    def run_budget_remaining(self) -> float | None:
        """Seconds left in the run budget (<= 0 once spent), or None without one."""
        if self.run_budget_deadline is None:
            return None
        return self.run_budget_deadline - time.monotonic()

    def record_experiment_id(
        self, experiment_id: str, stack: str = "", treatment: str = ""
    ) -> None:
        """Append a successful treatment's experiment ID under the lock."""
        with self._experiment_ids_lock:
            self.experiment_ids.append(experiment_id)
            runs = self.treatment_runs.setdefault((stack, treatment), [])
            runs.append(experiment_id)

    def rebuild_cmd(self) -> CommandExecutor:
        """Create or recreate the shared CommandExecutor from current context fields."""
        from llmdbenchmark.executor.command import CommandExecutor as _CE

        self.cmd = _CE(
            work_dir=self.workspace,
            dry_run=self.dry_run,
            verbose=self.verbose,
            logger=self.logger,
            kubeconfig=self.kubeconfig,
            kube_context=self.context_name,
            openshift=self.is_openshift,
            pod_restart_budget=self.restart_budget,
            pod_restart_grace=float(self.pod_restart_grace),
        )
        return self.cmd

    def resolve_cluster(self) -> None:
        """Resolve cluster connectivity and metadata (idempotent)."""
        if self._cluster_resolved:
            return
        # No-Kubernetes deployment: there is no cluster to resolve.  Still
        # build a CommandExecutor so steps can invoke docker/podman.
        if self.container_only:
            self.rebuild_cmd()
            self._cluster_resolved = True
            return
        from llmdbenchmark.utilities.cluster import resolve_cluster as _resolve

        _resolve(self)
        self._cluster_resolved = True

    def require_cmd(self) -> CommandExecutor:
        """Return the shared CommandExecutor, raising if not yet initialized."""
        if self.cmd is None:
            raise RuntimeError(
                "CommandExecutor not initialised. "
                "Call context.rebuild_cmd() or run step 00 first."
            )
        return self.cmd

    def require_namespace(self) -> str:
        """Return the namespace, raising if not configured."""
        if not self.namespace:
            raise RuntimeError(
                "No namespace configured. Set 'namespace.name' in your "
                "scenario YAML, defaults.yaml, or pass via the CLI."
            )
        return self.namespace

    @property
    def platform_type(self) -> str:
        """Human-readable platform label (e.g. 'OpenShift', 'Kind').

        Returns 'unrecognized' when none of the detection signals matched.
        """
        if self.is_openshift:
            return "OpenShift"
        if self.is_gke:
            return "GKE"
        if self.is_kind:
            return "Kind"
        if self.is_minikube:
            return "Minikube"
        return "unrecognized"

    def setup_commands_dir(self) -> Path:
        """Path to workspace/setup/commands, created on access."""
        commands_dir = self.workspace / "setup" / "commands"
        commands_dir.mkdir(parents=True, exist_ok=True)
        return commands_dir

    def setup_yamls_dir(self) -> Path:
        """Path to workspace/setup/yamls, created on access."""
        yamls_dir = self.workspace / "setup" / "yamls"
        yamls_dir.mkdir(parents=True, exist_ok=True)
        return yamls_dir

    def setup_logs_dir(self) -> Path:
        """Path to workspace/setup/logs, created on access."""
        logs_dir = self.workspace / "setup" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        return logs_dir

    def setup_helm_dir(self) -> Path:
        """Path to workspace/setup/helm, created on access."""
        helm_dir = self.workspace / "setup" / "helm"
        helm_dir.mkdir(parents=True, exist_ok=True)
        return helm_dir

    def environment_dir(self) -> Path:
        """Path to workspace/environment, created on access."""
        env_dir = self.workspace / "environment"
        env_dir.mkdir(parents=True, exist_ok=True)
        return env_dir

    def run_dir(self) -> Path:
        """Path to workspace/run, created on access."""
        d = self.workspace / "run"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def run_results_dir(self) -> Path:
        """Path to workspace/results, created on access."""
        d = self.workspace / "results"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def run_analysis_dir(self) -> Path:
        """Path to workspace/analysis, created on access."""
        d = self.workspace / "analysis"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def workload_profiles_dir(self) -> Path:
        """Path to workspace/workload/profiles, created on access."""
        d = self.workspace / "workload" / "profiles"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def is_run_only_mode(self) -> bool:
        """True when running against an existing stack (run-only mode)."""
        return bool(self.endpoint_url or self.run_config_file)

    @property
    def collect_fast(self) -> bool:
        return self.harness_data_collect == "fast"

    @property
    def collect_results_only(self) -> bool:
        return self.harness_data_collect == "results"

    @property
    def collect_skip(self) -> bool:
        return self.harness_data_collect == "skip"

    @property
    def collect_raw_tree(self) -> bool:
        # What the failure validators key off: under "results" a local tree exists
        # but holds only KEEP_PLAIN, which is not where their JSON lives.
        return self.harness_data_collect in ("default", "fast")

    def preprocess_dir(self) -> Path | None:
        """Locate the preprocess scripts directory (package-relative, then base_dir fallback)."""
        pkg_dir = Path(__file__).resolve().parent.parent  # llmdbenchmark/
        d = pkg_dir / "standup" / "preprocess"
        if d.is_dir():
            return d
        if self.base_dir:
            d = self.base_dir / "llmdbenchmark" / "standup" / "preprocess"
            if d.is_dir():
                return d
        return None


def is_fma_only_mode(context: ExecutionContext) -> bool:
    """True when fma is the sole deploy method (no modelservice/standalone/kustomize).

    Run-phase steps use this to distinguish FMA-only scenarios (where the harness
    talks directly to the requester pod and inference verification is skipped)
    from FMA-on-top-of-modelservice (where routing goes through the gateway and
    standard inference verification applies).
    """
    if "fma" not in context.deployed_methods:
        return False
    other_primaries = ("modelservice", "standalone", "kustomize")
    return not any(m in context.deployed_methods for m in other_primaries)

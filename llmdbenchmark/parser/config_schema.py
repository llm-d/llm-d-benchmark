"""Pydantic v2 config validation for the LLM-D benchmark rendering pipeline.

Validates the merged config dict (defaults + scenario) after resolvers run,
before Jinja template rendering.  Validation is non-blocking: errors are
collected and returned as warning strings, never raised as exceptions.

Phase 1 covers the most commonly overridden and error-prone sections:
model, decode, prefill, vllmCommon, harness, and top-level parallelism.

The root model uses ``extra="allow"`` so that unmodeled top-level keys
pass through without error.  Nested section models use ``extra="forbid"``
to catch typos within modeled sections.

Fields do not carry default values -- ``defaults.yaml`` is the single source
of truth for defaults.  The schema only defines types and constraints.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# ---------------------------------------------------------------------------
# Shared ConfigDict presets
# ---------------------------------------------------------------------------

STRICT_CONFIG = ConfigDict(
    extra="forbid",
    validate_assignment=True,
    str_strip_whitespace=True,
)

LENIENT_CONFIG = ConfigDict(
    extra="allow",
    validate_assignment=True,
    str_strip_whitespace=True,
)

# ---------------------------------------------------------------------------
# Shared / reusable sub-models
# ---------------------------------------------------------------------------


class DescriptionConfig(BaseModel):
    """Submitter-provided run label, surfaced as run.description/keywords."""

    model_config = STRICT_CONFIG

    text: str = ""
    keywords: list[str] = Field(default_factory=list)


class ParallelismConfig(BaseModel):
    """Parallelism settings (used by decode, prefill, standalone, and top-level)."""

    model_config = STRICT_CONFIG

    data: int = Field(ge=0)
    dataLocal: int = Field(ge=0)
    tensor: int = Field(ge=0)
    workers: int = Field(ge=0)


class ResourceQuantities(BaseModel):
    """Container resource limits/requests.

    Uses ``extra="allow"`` because arbitrary accelerator keys
    (``nvidia.com/gpu``, ``ibm.com/spyre_vf``, etc.) are valid here.
    """

    model_config = LENIENT_CONFIG

    memory: str | int
    cpu: str | int


class ResourcesConfig(BaseModel):
    """Resource configuration (limits + requests)."""

    model_config = STRICT_CONFIG

    limits: ResourceQuantities
    requests: ResourceQuantities


class ProbeConfig(BaseModel):
    """Health probe (startup / liveness / readiness)."""

    model_config = STRICT_CONFIG

    path: str | None = None
    # Optional explicit port (defaults to the role's effective vLLM port at
    # render time). Set per-probe in the scenario when the probe needs to
    # hit a non-default port (e.g. uds-tokenizer health on 8082).
    port: int | str | None = None
    failureThreshold: int = Field(ge=1)
    initialDelaySeconds: int | None = Field(default=None, ge=0)
    periodSeconds: int = Field(ge=1)
    timeoutSeconds: int | None = Field(default=None, ge=1)


class ProbesConfig(BaseModel):
    """Container probe configuration."""

    model_config = STRICT_CONFIG

    startup: ProbeConfig
    liveness: ProbeConfig
    readiness: ProbeConfig


class AcceleratorTypeConfig(BaseModel):
    """Node selector for accelerator type (GPU label matching)."""

    model_config = STRICT_CONFIG

    # The cluster resolver deliberately removes both fields when a device
    # resource is available but no portable SKU label exists. In that case
    # Kubernetes schedules from the accelerator resource request alone.
    labelKey: str | None = None
    labelValue: str | None = None
    labelValues: list[str] | None = None


class AcceleratorConfig(BaseModel):
    """Scenario-level accelerator override (count / resourceName).

    Distinct from ``AcceleratorTypeConfig`` which is for node selection.
    Scenarios use this for resource quantity overrides.
    """

    model_config = LENIENT_CONFIG

    count: int | str | None = None
    resourceName: str | None = None
    memory: str | None = None
    #: Display label for benchmark reports. Not used for scheduling. Set this
    #: for CPU-only or other hardware whose model cannot be inferred from a
    #: node label (e.g. "CPU" or "Intel(R) Xeon(R) 6767P").
    model: str | None = None


class PodMonitorConfig(BaseModel):
    """PodMonitor configuration for Prometheus scraping."""

    model_config = STRICT_CONFIG

    enabled: bool
    portName: str
    path: str
    interval: str
    scrapeTimeout: str | None = None
    labels: dict[str, str]
    annotations: dict[str, str]
    relabelings: list[Any]
    metricRelabelings: list[Any]


class DeploymentMonitoringConfig(BaseModel):
    """Monitoring block for decode/prefill deployments."""

    model_config = STRICT_CONFIG

    podmonitor: PodMonitorConfig


class AutoscalingConfig(BaseModel):
    """Horizontal pod autoscaler configuration."""

    model_config = STRICT_CONFIG

    enabled: bool
    minReplicas: int | None = None
    maxReplicas: int | None = None


# ---------------------------------------------------------------------------
# vLLM serve config (inside decode/prefill)
# ---------------------------------------------------------------------------


class VllmServeConfig(BaseModel):
    """vLLM configuration inside decode/prefill sections."""

    model_config = STRICT_CONFIG

    port: int | None = None
    servicePort: int | None = None
    workerMultiprocMethod: str
    loggingLevel: str
    imagePullPolicy: str | None = None
    customCommand: str | None = None
    customPreprocessCommand: str | None = None
    additionalFlags: list[str]
    modelCommand: str | None = None
    cacheRoot: str | None = None


# ---------------------------------------------------------------------------
# Deployment base (shared by decode/prefill)
# ---------------------------------------------------------------------------


class DeploymentBaseConfig(BaseModel):
    """Shared structure for decode and prefill deployment sections."""

    model_config = STRICT_CONFIG

    enabled: bool
    replicas: int = Field(ge=0)

    autoscaling: AutoscalingConfig
    nodeSelector: dict[str, str]
    schedulerName: str | None = None
    priorityClassName: str | None = None
    ephemeralStorage: str | None = None
    networkResource: str | None = None
    networkNr: str | None = None

    acceleratorType: AcceleratorTypeConfig
    accelerator: AcceleratorConfig | None = None

    parallelism: ParallelismConfig
    resources: ResourcesConfig
    # Pod-level securityContext (e.g. supplementalGroups for /dev/dri access on
    # Intel XPU nodes). Distinct from the container-level securityContext under
    # ``extraContainerConfig`` -- supplementalGroups is a Pod field.
    podSecurityContext: dict[str, Any] | None = None
    shm: dict[str, str] | None = None
    probes: ProbesConfig
    vllm: VllmServeConfig

    mountModelVolume: bool
    additionalVolumeMounts: list[Any]
    additionalVolumes: list[Any]
    extraEnvVars: list[dict[str, Any]]
    extraContainerConfig: dict[str, Any]
    extraPodConfig: dict[str, Any]
    initContainers: list[Any]
    # Container-level ports (e.g. [{containerPort: 8200, name: vllm}]) when
    # the scenario needs to expose a port the chart wouldn't add by default.
    ports: list[dict[str, Any]] | None = None
    monitoring: DeploymentMonitoringConfig

    contextLengthRanges: list[str] = Field(default_factory=list)
    vllmVariants: list[dict[str, Any]] = Field(default_factory=list)

    annotations: dict[str, str] | None = None
    tolerations: list[dict[str, Any]] | None = None

    hostIPC: bool | None = None
    hostPID: bool | None = None
    enableServiceLinks: bool | None = None
    terminationGracePeriodSeconds: int | None = None
    subGroupPolicy: dict[str, Any] | None = None
    subGroupExclusiveTopology: bool | None = None


class DecodeConfig(DeploymentBaseConfig):
    """Decode-specific configuration."""

    model_config = STRICT_CONFIG


class PrefillConfig(DeploymentBaseConfig):
    """Prefill-specific configuration."""

    model_config = STRICT_CONFIG


# ---------------------------------------------------------------------------
# vllmCommon
# ---------------------------------------------------------------------------


# --kv-transfer-config keys the template derives from connector, role and
# extraConfig; extraTopLevel must not emit them a second time.
_KV_TRANSFER_RESERVED_KEYS = frozenset(
    {"kv_connector", "kv_role", "kv_connector_extra_config"}
)


class KvTransferConfig(BaseModel):
    """KV cache transfer configuration (NIXL connector)."""

    model_config = STRICT_CONFIG

    enabled: bool
    connector: str
    role: str
    extraConfig: dict | None = None
    extraTopLevel: dict | None = None
    """Extra top-level ``--kv-transfer-config`` fields (e.g.
    ``kv_load_failure_policy``), emitted next to ``kv_connector``/``kv_role``."""

    @field_validator("extraTopLevel")
    @classmethod
    def _extra_top_level_not_reserved(cls, value: dict | None) -> dict | None:
        reserved = sorted(_KV_TRANSFER_RESERVED_KEYS & set(value or {}))
        if reserved:
            raise ValueError(
                f"{', '.join(reserved)} cannot be set here: use connector, "
                f"role or extraConfig instead"
            )
        return value


class KvEventsConfig(BaseModel):
    """KV events configuration (for precise prefix cache aware routing)."""

    model_config = STRICT_CONFIG

    enabled: bool
    publisher: str
    port: int
    topicPrefix: str
    serviceName: str | None = None


class VllmFlagsConfig(BaseModel):
    """vLLM serve flags.

    Uses ``extra="allow"`` because new flags are frequently added to vLLM
    and scenarios may reference them before the schema is updated.
    """

    model_config = LENIENT_CONFIG

    enforceEager: bool | None = None
    disableLogRequests: bool | None = None
    disableUvicornAccessLog: bool | None = None
    allowLongMaxModelLen: str | None = None
    serverDevMode: str | None = None
    enableChunkedPrefill: bool | None = None
    maxNumBatchedTokens: int | None = None
    noPrefixCaching: bool | None = None
    enablePrefixCaching: bool | None = None
    enableAutoToolChoice: bool | None = None
    toolCallParser: str | None = None
    chatTemplate: str | None = None
    chatTemplateContentFormat: str | None = None


class VllmCommonConfig(BaseModel):
    """Shared vLLM configuration applied to all deployment modes."""

    model_config = STRICT_CONFIG

    inferencePort: int
    host: str
    preprocessScript: str
    kvTransfer: KvTransferConfig
    kvEvents: KvEventsConfig
    priorityClassName: str
    pullSecret: str
    containerHome: str
    hfHome: str
    cacheMountPath: str
    ephemeralStorageResource: str
    ephemeralStorage: str
    networkResource: str
    networkNr: str
    shell: str
    nixlSideChannelPort: str
    ucxTls: str
    ucxSockaddrTlsPriority: str
    ucxNetDevices: str
    flags: VllmFlagsConfig
    volumes: list[dict[str, Any]]
    volumeMounts: list[dict[str, Any]]

    shmMemory: str | None = None
    podScheduler: str | None = None


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


class ModelConfig(BaseModel):
    """Model configuration."""

    model_config = STRICT_CONFIG

    name: str
    shortName: str
    path: str
    huggingfaceId: str
    size: str
    maxModelLen: int | str
    blockSize: int
    gpuMemoryUtilization: float = Field(ge=0, le=1)
    cacheBase: str

    maxNumSeq: int | None = None
    maxNumBatchedTokens: int | None = None

    revision: str | None = None
    """HuggingFace revision (commit SHA, tag or branch) the step 04 download
    fetches; unset downloads the repo's default branch."""

    # Computed at render time by RenderPlans._resolve_model_id_label and
    # injected for ${model.idLabel} template use -- not user-set.
    idLabel: str | None = None


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class HarnessResourcesConfig(BaseModel):
    """Harness pod resource configuration."""

    model_config = STRICT_CONFIG

    cpu: int | str
    cpuLimit: int | str | None = None
    """CPU limit; falls back to ``cpu`` when unset."""
    memory: str
    memoryLimit: str | None = None
    """Memory limit; falls back to ``memory`` when unset."""


class InferencePerfConfig(BaseModel):
    """Inference-perf harness configuration."""

    model_config = STRICT_CONFIG

    rayonNumThreads: int


class HarnessImageConfig(BaseModel):
    """Image the eval tasks run in."""

    model_config = STRICT_CONFIG

    repository: str
    tag: str
    pullPolicy: str | None = None


class HarnessRunBudgetConfig(BaseModel):
    """What ``run --run-budget`` does once the budget runs out."""

    model_config = STRICT_CONFIG

    graceSeconds: int = Field(ge=0)
    excludeOnStop: list[str] = Field(default_factory=list)


class HarnessRunSummaryConfig(BaseModel):
    """How long the driver waits for the eval-containers helpers."""

    model_config = STRICT_CONFIG

    waitTimeout: int = Field(ge=1)


class HarnessApiKeySecretConfig(BaseModel):
    """Secret holding the API key the harness sends to the endpoint.

    An empty ``name`` turns it off.
    """

    model_config = STRICT_CONFIG

    name: str
    key: str


class HarnessEnvFromSecretConfig(BaseModel):
    """One harness pod environment variable read from a Secret key.

    ``key`` defaults to ``name``.
    """

    model_config = STRICT_CONFIG

    name: str
    secretName: str
    key: str | None = None


class HarnessConfig(BaseModel):
    """Benchmark harness configuration."""

    model_config = STRICT_CONFIG

    name: str
    profile: str | None = None
    experimentProfile: str | None = None
    executable: str
    # Optional pod-entrypoint override. step_07 reads harness.entrypoint
    # (default: the llm-d-benchmark.sh launcher); harnesses whose image has no
    # launcher in /usr/local/bin (e.g. eval-containers, which runs a standalone
    # eval image) point this at their script in the mounted scripts ConfigMap.
    entrypoint: str | None = None
    condaEnvName: str
    waitTimeout: int = Field(ge=0)
    loadParallelism: int = Field(ge=1)
    podLabel: str
    debug: bool
    resources: HarnessResourcesConfig
    nodeSelector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[dict[str, Any]] = Field(default_factory=list)
    output: str
    inferencePerf: InferencePerfConfig
    runSummary: HarnessRunSummaryConfig
    runBudget: HarnessRunBudgetConfig | None = None
    helperResources: HarnessResourcesConfig
    evalImage: HarnessImageConfig | None = None
    apiKeySecret: HarnessApiKeySecretConfig | None = None
    envFromSecrets: list[HarnessEnvFromSecretConfig] = Field(default_factory=list)
    namespace: str | None = None
    pvcSize: str | None = None
    # Cluster-specific overrides supplied via --cluster-config (deep-merged onto
    # the scenario). They render the harness pod's securityContext.runAsUser and
    # serviceAccountName (see 20_harness_pod.yaml.j2). Modeled here so a valid
    # cluster-config does not trip the extra="forbid" "Extra inputs" warning.
    # Type-only, no default: defaults.yaml remains the source of truth.
    runAsUser: int | None = None
    # Renders securityContext.privileged on the harness container. Independent
    # of runAsUser: privileged workloads usually also want runAsUser: 0, but
    # neither implies the other.
    privileged: bool | None = None
    serviceAccount: str | None = None


# ---------------------------------------------------------------------------
# Root model
# ---------------------------------------------------------------------------


class BenchmarkConfig(BaseModel):
    """Root validation model for the merged config dict.

    Uses ``extra="allow"`` at the root level so that sections not yet
    modeled are accepted without error.  This enables incremental adoption --
    only the explicitly modeled sections below are validated with
    ``extra="forbid"``.
    """

    model_config = ConfigDict(extra="allow")

    model: ModelConfig
    decode: DecodeConfig
    prefill: PrefillConfig
    vllmCommon: VllmCommonConfig
    harness: HarnessConfig
    parallelism: ParallelismConfig | None = None
    description: DescriptionConfig | None = None

    # Scenario-level workspace directory (equivalent to LLMDBENCH_CONTROL_WORK_DIR).
    # Used as workspace fallback when --workspace is not specified on the CLI.
    workDir: str | None = None


# ---------------------------------------------------------------------------
# Validation entry point
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


def validate_config(
    merged_values: dict[str, Any],
    render_logger: Any | None = None,
) -> list[str]:
    """Validate a merged config dict against the benchmark schema.

    This function is intentionally **non-blocking**: it never raises
    exceptions.  All validation issues are collected and returned as a
    list of human-readable warning strings.

    Parameters
    ----------
    merged_values:
        The fully-merged config dict (defaults + scenario, after resolvers).
    render_logger:
        Optional logger instance (with ``log_warning`` method) from the
        rendering pipeline.  Falls back to the module-level stdlib logger.

    Returns
    -------
    list[str]
        Validation warning messages.  Empty list means the config is valid
        (within the scope of modeled sections).
    """
    warnings: list[str] = []

    try:
        BenchmarkConfig.model_validate(merged_values)
    except ValidationError as exc:
        for error in exc.errors():
            field_path = ".".join(str(loc) for loc in error["loc"])
            msg = f"Config validation: {field_path} -- {error['msg']}"
            warnings.append(msg)
            if render_logger and hasattr(render_logger, "log_warning"):
                render_logger.log_warning(msg)
            else:
                logger.warning(msg)
    except Exception as exc:
        msg = f"Config validation unexpected error: {exc}"
        warnings.append(msg)
        if render_logger and hasattr(render_logger, "log_warning"):
            render_logger.log_warning(msg)
        else:
            logger.warning(msg)

    return warnings

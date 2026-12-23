"""Shared endpoint detection and model verification utilities.

Extracted from standup/steps/step_10_smoketest.py so that both the
smoketest step and the run phase can reuse the same logic.
"""

import json
import random
import string
import time

from llmdbenchmark.executor.command import CommandExecutor, CommandResult


def _rand_suffix(length: int = 8) -> str:
    """Generate a random lowercase alphanumeric suffix for pod names."""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


EPHEMERAL_POD_LABEL = "llm-d-benchmark/ephemeral=true"
"""Label applied to all ephemeral curl/smoketest pods for cleanup."""

CURL_IMAGE = "quay.io/fedora/fedora:45"
"""Image for every ephemeral curl pod.

Pinned on purpose: the API server only defaults the pull policy to
IfNotPresent when the tag is not ``:latest``. No tag or ``:latest``
asks the registry for every pod, and that lookup fails often enough
to kill runs.
"""

# Ephemeral pod failed to leave Pending before the start timeout elapsed
# (most commonly a transient image pull failure).
POD_START_FAILURE_INDICATORS = (
    "timed out waiting for the condition",
    "timed out waiting for pod",
)


def is_pod_start_failure(text: str) -> bool:
    """Return True if the text says an ephemeral pod never started."""
    if not text:
        return False
    return any(indicator in text for indicator in POD_START_FAILURE_INDICATORS)


def _wait_for_ephemeral_pod(
    cmd: CommandExecutor,
    namespace: str,
    pod_name: str,
    pod_start_timeout: int,
    run_timeout: int,
    poll_interval: float,
) -> tuple[str | None, str | None, bool]:
    """Poll *pod_name* phase until ``Succeeded`` or ``Failed``.

    Returns ``(phase, error, is_start_timeout)``.
    """
    created_at = time.monotonic()
    started_at: float | None = None

    while True:
        res = cmd.kube(
            "get",
            "pod",
            pod_name,
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.status.phase}",
            check=False,
        )
        if res.success:
            phase = res.stdout.strip()
        else:
            if "NotFound" in (res.stderr or ""):
                return (
                    None,
                    f"ephemeral pod {pod_name} not found: {res.stderr[:200]}",
                    False,
                )
            phase = ""

        if phase in ("Succeeded", "Failed"):
            return phase, None, False

        now = time.monotonic()
        if phase == "Running" and started_at is None:
            started_at = now

        if started_at is None:
            if now - created_at >= pod_start_timeout:
                return (
                    None,
                    f"timed out waiting for pod {pod_name} to start "
                    f"(phase={phase or 'Pending'})",
                    True,
                )
        elif now - started_at >= run_timeout:
            return (
                None,
                f"timed out waiting for pod {pod_name} to finish after {run_timeout}s",
                False,
            )

        time.sleep(poll_interval)


def run_ephemeral_pod(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    cmd: CommandExecutor,
    namespace: str,
    pod_prefix: str,
    command_args: list[str],
    plan_config: dict | None = None,
    service_account: str | None = None,
    image: str = CURL_IMAGE,
    pod_start_timeout: int = 60,
    run_timeout: int = 120,
    max_pod_attempts: int = 3,
    retry_delay: int = 15,
    poll_interval: float = 0.5,
    logger=None,
) -> CommandResult:
    """Run a one-shot pod without ``--attach`` and read its logs once.

    ``kubectl run --rm --attach`` in kubectl >= 1.36 prints a fast-exiting
    pod's stdout twice (existing logs before attach, then a full log dump
    when attach fails). Creating the pod detached, polling until it
    terminates, reading ``kubectl logs`` once, and deleting the pod in a
    ``finally`` block avoids that race for every caller.

    Retries up to *max_pod_attempts* times with a fresh pod when a pod never
    leaves ``Pending`` before *pod_start_timeout* (e.g. transient image pull
    failure on one node).
    """
    override_args = _build_overrides(plan_config, service_account=service_account)
    log = logger or getattr(cmd, "logger", None)
    last_result: CommandResult | None = None

    for attempt in range(1, max_pod_attempts + 1):
        pod_name = f"{pod_prefix}-{_rand_suffix()}"
        kubectl_args = (
            [
                "run",
                pod_name,
                "--restart=Never",
                "--namespace",
                namespace,
                f"--image={image}",
            ]
            + _ephemeral_label_args()
            + override_args
            + ["--command", "--"]
            + command_args
        )

        create_res = cmd.kube(*kubectl_args, check=False)
        if create_res.dry_run or not create_res.success:
            return create_res

        try:
            phase, wait_err, is_start_timeout = _wait_for_ephemeral_pod(
                cmd,
                namespace,
                pod_name,
                pod_start_timeout=pod_start_timeout,
                run_timeout=run_timeout,
                poll_interval=poll_interval,
            )
            if wait_err is not None:
                last_result = CommandResult(
                    command=getattr(create_res, "command", ""),
                    exit_code=1,
                    stderr=wait_err,
                )
                if is_start_timeout and attempt < max_pod_attempts:
                    if log:
                        log.log_info(
                            f"Attempt {attempt}/{max_pod_attempts}: curl pod "
                            f"never started, retrying in {retry_delay}s..."
                        )
                    time.sleep(retry_delay)
                    continue
                return last_result

            logs_res = cmd.kube("logs", pod_name, "--namespace", namespace, check=False)
            if not logs_res.success:
                return CommandResult(
                    command=getattr(logs_res, "command", ""),
                    exit_code=getattr(logs_res, "exit_code", 1) or 1,
                    stdout=logs_res.stdout,
                    stderr=logs_res.stderr,
                )

            return CommandResult(
                command=getattr(logs_res, "command", ""),
                exit_code=0 if phase == "Succeeded" else 1,
                stdout=logs_res.stdout,
                stderr=logs_res.stderr,
            )
        finally:
            cmd.kube(
                "delete",
                "pod",
                pod_name,
                "--namespace",
                namespace,
                "--ignore-not-found",
                "--wait=false",
                check=False,
            )

    assert last_result is not None
    return last_result


def resolve_direct_service_namespace(
    plan_config: dict | None, fallback_namespace: str
) -> str:
    """Return the namespace containing the direct ModelService Service."""
    gateway = (plan_config or {}).get("gateway") or {}
    gateway_namespace = gateway.get("namespace")
    if gateway_namespace in (None, "", "auto"):
        return fallback_namespace
    return str(gateway_namespace)


def _normalize_url_prefix(prefix: str | None) -> str:
    """Normalize a URL path prefix for safe concatenation with ``/v1/models``.

    Returns an empty string for None or empty input; otherwise returns
    the prefix with a leading slash and no trailing slash. Lets callers
    write ``f"http://{host}:{port}{prefix}/v1/models"`` without worrying
    about double-slashes or missing leading slashes.
    """
    if not prefix:
        return ""
    p = prefix if prefix.startswith("/") else "/" + prefix
    return p.rstrip("/")


def compute_gateway_path_prefix(
    plan_config: dict,
    stack_name: str,
    is_standalone: bool = False,
) -> str:
    """Return the URL path prefix a caller should prepend to the gateway host.

    Used by smoketest + run-phase steps to route traffic at a specific
    stack in a shared-HTTPRoute scenario. Returns ``""`` for any scenario
    that doesn't use the shared-HTTPRoute pattern (standalone, FMA,
    single-model modelservice) - preserves existing behavior.

    For ``httpRoute.mode: shared``, substitutes the stack name into
    ``httpRoute.pathPrefix`` (e.g. ``/pool-a``). The shared HTTPRoute
    then rewrites that prefix to ``httpRoute.rewriteTo`` before the
    request reaches the upstream InferencePool, so the pod still sees
    the usual ``/v1/*`` paths.
    """
    if is_standalone:
        return ""
    http_route = (plan_config or {}).get("httpRoute") or {}
    if http_route.get("mode") != "shared":
        return ""
    tmpl = http_route.get("pathPrefix") or ""
    if not (stack_name and tmpl):
        return ""
    return _normalize_url_prefix(tmpl.replace("{stack.name}", stack_name))


def _sa_name(
    plan_config: dict | None, service_account: str | None = None
) -> str | None:
    """Resolve the SA ephemeral pods run as. Shared by _build_overrides and
    ensure_service_account so the account the overrides stamp onto the pod is
    always the one the ensure creates."""
    return service_account or (
        plan_config.get("serviceAccount", {}).get("name") if plan_config else None
    )


def _build_overrides(
    plan_config: dict | None, service_account: str | None = None
) -> list[str]:
    """Build --overrides args for ephemeral curl pods (imagePullSecrets, serviceAccount)."""
    overrides: dict = {}
    if plan_config:
        pull_secret = plan_config.get("vllmCommon", {}).get("pullSecret", "")
        if pull_secret:
            overrides.setdefault("spec", {})["imagePullSecrets"] = [
                {"name": pull_secret}
            ]

    sa_name = _sa_name(plan_config, service_account)
    if sa_name:
        overrides.setdefault("spec", {})["serviceAccountName"] = sa_name

    if overrides:
        return ["--overrides", f"'{json.dumps(overrides)}'"]
    return []


def _missing(result: CommandResult) -> bool:
    """True when a ``kubectl get`` says the object is not there."""
    return not result.success or "not found" in (result.stderr + result.stdout).lower()


def ensure_service_account(
    cmd: CommandExecutor,
    namespace: str,
    plan_config: dict | None,
    service_account: str | None = None,
    with_rbac: bool = False,
) -> None:
    """Create the plan's ServiceAccount if it does not exist.

    Ephemeral curl pods run as this SA (``serviceAccount.name``, resolved
    like :func:`_build_overrides`), but on a fresh namespace nothing creates
    it before the smoketest -- and admission only needs the SA to exist.
    Probes therefore pass the default; ``with_rbac=True`` additionally
    provisions the harness Role (get,list on configmaps, pods, pods/log),
    which the run phase's harness pods need. No-op when none is configured
    or it is ``default``.
    """
    sa_name = _sa_name(plan_config, service_account)
    if not sa_name or sa_name == "default":
        return

    if _missing(cmd.kube("get", "sa", sa_name, "--namespace", namespace, check=False)):
        cmd.logger.log_info(
            f"ServiceAccount '{sa_name}' not found, auto-creating it..."
        )
        cmd.kube("create", "sa", sa_name, "--namespace", namespace, check=False)

    if not with_rbac:
        return

    role_name = f"{sa_name}-role"
    if _missing(
        cmd.kube("get", "role", role_name, "--namespace", namespace, check=False)
    ):
        cmd.logger.log_info(
            f"RBAC Role '{role_name}' missing for ServiceAccount '{sa_name}', auto-creating it..."
        )
        cmd.kube(
            "create",
            "role",
            role_name,
            "--verb=get,list",
            "--resource=configmaps,pods,pods/log",
            "--namespace",
            namespace,
            check=False,
        )
        cmd.kube(
            "create",
            "rolebinding",
            f"{sa_name}-binding",
            f"--role={role_name}",
            f"--serviceaccount={namespace}:{sa_name}",
            "--namespace",
            namespace,
            check=False,
        )


def _ephemeral_label_args() -> list[str]:
    """Return kubectl args to label ephemeral pods for cleanup."""
    return [f"--labels={EPHEMERAL_POD_LABEL}"]


def cleanup_ephemeral_pods(
    cmd: CommandExecutor,
    namespace: str,
    logger=None,
) -> None:
    """Delete all completed ephemeral pods created by smoketest/endpoint checks.

    Targets pods with the ``llm-d-benchmark/ephemeral=true`` label that are
    in Succeeded or Failed phase.
    """
    for phase in ("Succeeded", "Failed"):
        result = cmd.kube(
            "delete",
            "pods",
            "-l",
            EPHEMERAL_POD_LABEL,
            f"--field-selector=status.phase={phase}",
            "--namespace",
            namespace,
            check=False,
        )
        if (
            result.success
            and result.stdout.strip()
            and "No resources" not in result.stdout
        ):
            if logger:
                logger.log_info(
                    f"Cleaned up ephemeral pods ({phase}) in ns/{namespace}"
                )


def find_standalone_endpoint(
    cmd: CommandExecutor, namespace: str, inference_port: int | str = 80
) -> tuple[str | None, str | None, str]:
    """Find standalone service IP and port.

    Queries for services labelled ``stood-up-from=llm-d-benchmark``.

    Returns:
        (ip, service_name, port) -- any may be None/default if not found.
    """
    result = cmd.kube(
        "get",
        "service",
        "-l",
        "stood-up-from=llm-d-benchmark",
        "--namespace",
        namespace,
        "-o",
        "jsonpath={.items[0].spec.clusterIP}:{.items[0].metadata.name}:{.items[0].spec.ports[0].port}",
        check=False,
    )
    if result.success and result.stdout.strip():
        parts = result.stdout.strip().split(":")
        ip = parts[0] if parts else None
        name = parts[1] if len(parts) > 1 else None
        svc_port = parts[2] if len(parts) > 2 else "80"
        return ip, name, svc_port
    return None, None, "80"


def find_fma_endpoint(cmd: CommandExecutor, namespace: str) -> str | None:
    """Find FMA requester deployment name.

    Queries for deployments labelled ``stood-up-from=llm-d-benchmark``.

    Returns:
        name -- None if not found.
    """

    for resource in ("deployment", "replicaset"):
        result = cmd.kube(
            "get",
            resource,
            "-l",
            "stood-up-from=llm-d-benchmark",
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.items[*].metadata.name}",
            check=False,
        )
        if result.success and result.stdout.strip():
            return f"{result.stdout.strip()}.{namespace}.cluster.local"

    return None


def find_epponly_endpoint(
    cmd: CommandExecutor,
    namespace: str,
    model_id_label: str,
) -> tuple[str | None, str | None, str]:
    """Find the EPP service for an ``epponly`` modelservice deployment.

    In llm-d's standalone router topology (``gateway.className: epponly``)
    no Kubernetes Gateway is deployed; the EPP pod runs an Envoy sidecar
    that serves HTTP on the same service as the gRPC ExtProc port.
    Clients hit ``{model_id_label}-router-epp:80`` directly.

    Returns:
        (clusterIP, serviceName, port) or (None, expected_name, "80") if
        the service does not exist yet.
    """
    if not model_id_label:
        return None, None, "80"

    svc_name = f"{model_id_label}-router-epp"
    # Fetch the whole service as JSON and pick the HTTP port in Python.
    # Earlier this used a `jsonpath` filter (``?(@.port==80)``) but that
    # syntax is not reliably handled by every kubectl/oc version we ship
    # against - some return the entire ports list or silently drop the
    # filter, leaving service_ip empty and the smoketest unable to find
    # the endpoint. JSON-parsing the response keeps us in plain Python.
    result = cmd.kube(
        "get",
        "service",
        svc_name,
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if not (result.success and result.stdout.strip()):
        return None, svc_name, "80"

    try:
        svc = json.loads(result.stdout)
    except json.JSONDecodeError, TypeError:
        return None, svc_name, "80"

    spec = svc.get("spec", {}) or {}
    ip = spec.get("clusterIP") or None
    ports = spec.get("ports") or []

    # Prefer port 80 (the extraServicePort we add for the standalone
    # chart's Envoy sidecar). Fall back to the named ``http`` port, then
    # to the first port on the service.
    port: str | None = None
    for p in ports:
        if p.get("port") == 80 or str(p.get("port")) == "80":
            port = "80"
            break
    if port is None:
        for p in ports:
            if p.get("name") == "http":
                port = str(p.get("port"))
                break
    if port is None and ports:
        port = str(ports[0].get("port", "80"))
    if port is None:
        port = "80"

    return ip, svc_name, port


def find_direct_modelservice_endpoint(
    cmd: CommandExecutor,
    namespace: str,
    model_id_label: str,
    default_port: str = "8000",
) -> tuple[str | None, str | None, str]:
    """Find the plain Service used by ``gateway.className=none``.

    The Service selects modelservice decode pods and targets vLLM directly;
    no Gateway, EPP, Envoy, or routing proxy is in the request path.
    """
    if not model_id_label:
        return None, None, default_port

    svc_name = f"{model_id_label}-direct"
    result = cmd.kube(
        "get",
        "service",
        svc_name,
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if not (result.success and result.stdout.strip()):
        return None, svc_name, default_port

    try:
        service = json.loads(result.stdout)
    except json.JSONDecodeError, TypeError:
        return None, svc_name, default_port

    spec = service.get("spec", {}) or {}
    service_ip = spec.get("clusterIP") or None
    ports = spec.get("ports") or []
    service_port = default_port
    for port in ports:
        if port.get("name") == "http":
            service_port = str(port.get("port", default_port))
            break
    else:
        if ports:
            service_port = str(ports[0].get("port", default_port))

    return service_ip, svc_name, service_port


def find_gateway_endpoint(
    cmd: CommandExecutor, namespace: str, release: str
) -> tuple[str | None, str | None, str]:
    """Find the gateway IP and detect HTTPS from the Gateway resource.

    Returns:
        (ip_or_hostname, gateway_name, port) -- port is '443' for HTTPS, '80' otherwise.
    """
    gateway_name = f"infra-{release}-inference-gateway"
    _, address, gateway_port = _gateway_address(cmd, namespace, gateway_name)
    if address:
        return address, gateway_name, gateway_port

    # Fallback: try querying the service directly
    result = cmd.kube(
        "get",
        "service",
        gateway_name,
        "--namespace",
        namespace,
        "-o",
        "jsonpath={.spec.clusterIP}",
        check=False,
    )
    if result.success and result.stdout.strip():
        return result.stdout.strip(), gateway_name, gateway_port

    return None, gateway_name, gateway_port


def discover_hf_token_secret(
    cmd: CommandExecutor,
    namespace: str,
) -> str | None:
    """Auto-discover a HuggingFace token secret in the given namespace.

    Matches the original bash run.sh pattern which searches for secrets
    whose name matches ``llm-d-hf.*token.*``.

    Returns:
        The secret name (e.g. ``llm-d-hf-token``) if found, else None.
    """
    result = cmd.kube(
        "get",
        "secrets",
        "--namespace",
        namespace,
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
        check=False,
    )
    if not result.success or not result.stdout.strip():
        return None

    import re

    pattern = re.compile(r"llm-d-hf.*token", re.IGNORECASE)
    for line in result.stdout.strip().splitlines():
        secret_name = line.strip()
        if pattern.search(secret_name):
            return secret_name
    return None


def extract_hf_token_from_secret(
    cmd: CommandExecutor,
    namespace: str,
    secret_name: str,
    key: str = "HF_TOKEN",
) -> str | None:
    """Extract the HuggingFace token value from a Kubernetes secret.

    Tries the specific *key* first; if the secret has a different data key
    it falls back to reading all data values and returning the first one
    that starts with ``hf_``.

    Returns:
        The decoded token string, or None if extraction fails.
    """
    import base64 as _b64

    # Try the explicit key
    result = cmd.kube(
        "get",
        "secret",
        secret_name,
        "--namespace",
        namespace,
        "-o",
        f"jsonpath={{.data.{key}}}",
        check=False,
    )
    if result.success and result.stdout.strip():
        try:
            decoded = _b64.b64decode(result.stdout.strip()).decode("utf-8")
            if decoded.startswith("hf_"):
                return decoded
        except Exception:
            pass

    # Fallback: dump all data values
    result = cmd.kube(
        "get",
        "secret",
        secret_name,
        "--namespace",
        namespace,
        "-o",
        "jsonpath={.data}",
        check=False,
    )
    if result.success and result.stdout.strip():
        try:
            data = json.loads(result.stdout.strip())
            for val in data.values():
                decoded = _b64.b64decode(val).decode("utf-8")
                if decoded.startswith("hf_"):
                    return decoded
        except Exception:
            pass

    return None


# The Gateway name kustomize guides deploy (README and docs/infrastructure/gateway).
KUSTOMIZE_GATEWAY_NAME = "llm-d-inference-gateway"


def _gateway_address(
    cmd: CommandExecutor, namespace: str, gateway_name: str
) -> tuple[bool, str | None, str]:
    """Read a Gateway's address and port.

    Returns ``(exists, address, port)``: ``address`` is the first ``IPAddress``
    or ``Hostname`` in ``status.addresses`` (None while the Gateway has none),
    and ``port`` is '443' when a listener is HTTPS, '80' otherwise.
    """
    gateway_port = "80"
    result = cmd.kube(
        "get",
        "gateway",
        gateway_name,
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if not (result.success and result.stdout.strip()):
        return False, None, gateway_port
    try:
        gw_data = json.loads(result.stdout)
    except json.JSONDecodeError, TypeError:
        return False, None, gateway_port

    for mf in gw_data.get("metadata", {}).get("managedFields", []) or []:
        f_listeners = mf.get("fieldsV1", {}).get("f:status", {}).get("f:listeners", {})
        if any("https" in key.lower() for key in f_listeners):
            gateway_port = "443"
            break

    for addr in gw_data.get("status", {}).get("addresses", []) or []:
        if addr.get("type", "") in ("IPAddress", "Hostname") and addr.get("value", ""):
            return True, addr["value"], gateway_port
    return True, None, gateway_port


def find_kustomize_endpoint(
    cmd: CommandExecutor,
    namespace: str,
    guide_name: str,
) -> tuple[str | None, str | None, str]:
    """Find the endpoint clients of a kustomize-deployed guide use.

    A guide that runs the router in Gateway mode deploys the Gateway
    ``llm-d-inference-gateway``; clients go through it (for coord-disaggregation,
    to the Coordinator), and its EPP Service carries no model traffic. So the
    Gateway's address is the endpoint when the Gateway exists; while it has no
    address yet the endpoint is not ready (None). Without a Gateway (EPP-only
    guides), the endpoint is the ``{guide_name}-epp`` Service and its HTTP port.
    """
    exists, address, gateway_port = _gateway_address(
        cmd, namespace, KUSTOMIZE_GATEWAY_NAME
    )
    if exists:
        return address, KUSTOMIZE_GATEWAY_NAME, gateway_port

    svc_name = f"{guide_name.split('/')[-1]}-epp"
    result = cmd.kube(
        "get",
        f"service/{svc_name}",
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if not result.success:
        return None, None, "80"

    try:
        svc = json.loads(result.stdout)
    except json.JSONDecodeError, TypeError:
        return None, None, "80"

    ports = svc.get("spec", {}).get("ports", [])
    if not ports:
        return svc_name, svc_name, "80"

    for p in ports:
        if p.get("port") == 80:
            return svc_name, svc_name, "80"

    for p in ports:
        if p.get("name") in ("http", "https"):
            return svc_name, svc_name, str(p["port"])

    for p in ports:
        tp = p.get("targetPort")
        if tp == 8081 or str(tp) == "8081":
            return svc_name, svc_name, str(p["port"])

    return svc_name, svc_name, str(ports[0].get("port", "80"))


def find_custom_endpoint(
    cmd: CommandExecutor,
    namespace: str,
    method_pattern: str,
    *,
    preferred_port: int | None = None,
) -> tuple[str | None, str | None, str]:
    """Find a service or pod matching *method_pattern* and return ``(ip, name, port)``."""
    svc_result = cmd.kube(
        "get",
        "service",
        "--namespace",
        namespace,
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
        check=False,
    )
    if svc_result.success and svc_result.stdout.strip():
        for svc_name in svc_result.stdout.strip().splitlines():
            svc_name = svc_name.strip()
            if method_pattern not in svc_name:
                continue

            if preferred_port is not None:
                port_result = cmd.kube(
                    "get",
                    f"service/{svc_name}",
                    "--namespace",
                    namespace,
                    "-o",
                    f"jsonpath={{.spec.ports[?(@.port=={preferred_port})].port}}",
                    check=False,
                )
                port_val = port_result.stdout.strip() if port_result.success else ""
                if port_val and port_val != "null":
                    return svc_name, svc_name, port_val

            for port_name in ("http", "https", "default"):
                port_result = cmd.kube(
                    "get",
                    f"service/{svc_name}",
                    "--namespace",
                    namespace,
                    "-o",
                    f'jsonpath={{.spec.ports[?(@.name=="{port_name}")].port}}',
                    check=False,
                )
                port_val = port_result.stdout.strip() if port_result.success else ""
                if port_val and port_val != "null":
                    return svc_name, svc_name, port_val

            port_result = cmd.kube(
                "get",
                f"service/{svc_name}",
                "--namespace",
                namespace,
                "-o",
                "jsonpath={.spec.ports[0].port}",
                check=False,
            )
            port_val = port_result.stdout.strip() if port_result.success else ""
            if port_val and port_val != "null":
                return svc_name, svc_name, port_val

    pod_result = cmd.kube(
        "get",
        "pod",
        "--namespace",
        namespace,
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
        check=False,
    )
    if pod_result.success and pod_result.stdout.strip():
        for pod_line in pod_result.stdout.strip().splitlines():
            pod_name = pod_line.strip()
            if method_pattern not in pod_name:
                continue
            # Found a pod -- try probes for port
            port_val = None
            for probe in ("livenessProbe", "readinessProbe"):
                probe_result = cmd.kube(
                    "get",
                    f"pod/{pod_name}",
                    "--namespace",
                    namespace,
                    "-o",
                    f"jsonpath={{.spec.containers[0].{probe}.httpGet.port}}",
                    check=False,
                )
                pv = probe_result.stdout.strip() if probe_result.success else ""
                if pv and pv != "null":
                    port_val = pv
                    break

            # Fall back to metrics container port
            if not port_val:
                metrics_result = cmd.kube(
                    "get",
                    f"pod/{pod_name}",
                    "--namespace",
                    namespace,
                    "-o",
                    'jsonpath={.spec.containers[0].ports[?(@.name=="metrics")].containerPort}',
                    check=False,
                )
                pv = metrics_result.stdout.strip() if metrics_result.success else ""
                if pv and pv != "null":
                    port_val = pv

            if not port_val:
                continue

            # Resolve pod IP
            ip_result = cmd.kube(
                "get",
                f"pod/{pod_name}",
                "--namespace",
                namespace,
                "-o",
                "jsonpath={.status.podIP}",
                check=False,
            )
            pod_ip = ip_result.stdout.strip() if ip_result.success else None
            if pod_ip and pod_ip != "null":
                return pod_ip, pod_name, port_val

    return None, None, "80"


# Retryable HTTP status codes / error substrings that indicate the
# model is still loading or the P/D topology isn't ready yet.
_RETRYABLE_INDICATORS = (
    "ServiceUnavailable",
    "not ready",
    "still loading",
    "503",
    "502",
    # FMA cold-start race: bound launcher pod is k8s-Ready
    # but vLLM's serving port isn't accepting yet,
    # and EPP InferencePool is empty until ISC labels propagate.
    "Connection refused",
    "upstream connect error",
    "remote connection failure",
    "no pods available in datastore",
)


def _is_retryable(text: str) -> bool:
    """Return True if the response text indicates a transient failure."""
    if not text:
        return False
    return any(indicator in text for indicator in _RETRYABLE_INDICATORS)


def validate_model_response(
    stdout: str, expected_model: str, host: str, port: str | int
) -> str | None:
    """Check that the /v1/models response contains the expected model.

    Returns None on success, or an error string describing the mismatch.
    """
    try:
        models_response = json.loads(stdout)
        model_ids = [m.get("id", "") for m in models_response.get("data", [])]
        if expected_model not in model_ids:
            return (
                f"Endpoint {host}:{port} did not return expected "
                f"model '{expected_model}'. "
                f"Available models: {model_ids}"
            )
    except json.JSONDecodeError, KeyError, TypeError:
        if expected_model not in stdout:
            return (
                f"Endpoint {host}:{port} did not return expected "
                f"model '{expected_model}'. "
                f"Got: {stdout[:200]}"
            )
    return None


def test_model_serving(
    cmd: CommandExecutor,
    namespace: str,
    host: str,
    port: str | int,
    expected_model: str,
    plan_config: dict | None = None,
    max_retries: int = 12,
    retry_interval: int = 15,
    service_account: str | None = None,
    url_path_prefix: str = "",
) -> str | None:
    """Test an endpoint by querying /v1/models via an ephemeral curl pod.

    ``url_path_prefix`` is inserted before ``/v1/models`` (without a
    trailing slash) to support gateways with path-based routing. For
    the multi-model shared-HTTPRoute setup, each stack's prefix is its
    routing path (e.g. ``/pool-a/v1``); the HTTPRoute URLRewrite strips
    it and the upstream vLLM sees ``/v1/models`` as usual. Default is
    empty - preserves existing behavior for every other scenario.

    Retries up to *max_retries* times (default 12 x 15 s = 3 min) when
    the response indicates the model is still loading or the decode
    node isn't ready (503 / ServiceUnavailable).

    Returns None on success, or an error string describing the failure.
    """
    protocol = "https" if str(port) == "443" else "http"
    prefix = _normalize_url_prefix(url_path_prefix)
    url = f"{protocol}://{host}:{port}{prefix}/v1/models"

    # RBAC included: this also serves the run phase's verify_model, which
    # runs before the harness pods that need the Role.
    ensure_service_account(cmd, namespace, plan_config, service_account, with_rbac=True)

    last_error: str | None = None

    for attempt in range(1, max_retries + 1):
        curl_cmd = (
            f"'curl -sk --retry 3 --retry-delay 3 "
            f"--retry-all-errors --max-time 30 {url} 2>&1'"
        )

        result = run_ephemeral_pod(
            cmd,
            namespace,
            "smoketest",
            ["sh", "-c", curl_cmd],
            plan_config=plan_config,
            service_account=service_account,
            run_timeout=150,
        )

        if result.dry_run:
            return None  # Command logged, skip retries

        if not result.success:
            detail = result.stderr[:200] or result.stdout[:200]
            last_error = f"Curl to {host}:{port} failed: {detail}"
            if _is_retryable(detail) and attempt < max_retries:
                cmd.logger.log_info(
                    f"Attempt {attempt}/{max_retries}: endpoint not "
                    f"ready, retrying in {retry_interval}s..."
                )
                time.sleep(retry_interval)
                continue
            return last_error

        stdout = result.stdout.strip()

        # Check for retryable error responses (e.g. 503 decode not ready)
        if _is_retryable(stdout) and attempt < max_retries:
            cmd.logger.log_info(
                f"Attempt {attempt}/{max_retries}: endpoint returned "
                f"transient error, retrying in {retry_interval}s..."
            )
            time.sleep(retry_interval)
            continue

        # Validate the model is being served
        if expected_model and stdout:
            check_err = validate_model_response(stdout, expected_model, host, port)
            if check_err:
                # If it looks retryable, keep trying
                if _is_retryable(stdout) and attempt < max_retries:
                    time.sleep(retry_interval)
                    continue
                return check_err

        return None  # success

    return last_error


# vLLM cache-reset endpoints hit on each serving pod when ``reset_caches``
# is enabled. All are POST, take no body, and only exist when the server was
# launched with VLLM_SERVER_DEV_MODE=1. ``reset_external=true`` asks the
# prefix-cache reset to also clear connector-managed tiers (vLLM's CPU
# offloading connector honours it; the LMCache connector does not implement
# the reset yet and reports success without clearing). Servers older than
# vLLM 0.13 ignore the parameter, and it is a no-op without a KV connector.
_PREFIX_CACHE_RESET_ENDPOINT = "/reset_prefix_cache?reset_external=true"
_CACHE_RESET_ENDPOINTS = (
    _PREFIX_CACHE_RESET_ENDPOINT,
    "/reset_mm_cache",
    "/reset_encoder_cache",
)


def _parse_reset_output(stdout: str) -> list[tuple[str, str, str, str]]:
    """Split curl-pod output into ``(ip, endpoint, status, body)`` records.

    Each request prints a ``== <ip><endpoint> ==`` header, then the response
    body (empty before vLLM 0.26), then the HTTP status on its own line.
    Lines that are not part of a recognised request are ignored.
    """
    records: list[tuple[str, str, str, str]] = []
    current: tuple[str, str] | None = None
    body_lines: list[str] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if line.startswith("== ") and line.endswith(" ==") and "/" in line:
            ip, _, path = line[3:-3].partition("/")
            current = (ip, "/" + path)
            body_lines = []
        elif current and line.isdigit():
            records.append((current[0], current[1], line, "\n".join(body_lines)))
            current = None
        elif current:
            body_lines.append(line)
    return records


def _prefix_reset_refused(status: str, body: str) -> bool:
    """True when vLLM answered 2xx but reported the prefix reset failed.

    vLLM 0.26+ returns ``{"success": false}`` while blocks are still held,
    e.g. by running requests or in-flight async KV offload transfers. Older
    servers send no body; that is treated as success, as before.
    """
    if not status.startswith("2"):
        return False
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("success") is False


def reset_caches_pods(
    cmd: CommandExecutor,
    namespace: str,
    model_label: str,
    inference_port: str | int,
    plan_config: dict | None = None,
    logger=None,
    timeout_seconds: int = 30,
    max_retries: int = 3,
    retry_interval: int = 5,
) -> list[str]:
    """Reset the prefix, multimodal, and encoder caches on every vLLM pod.

    Discovers running pods labelled ``llm-d.ai/model=<model_label>`` in
    *namespace* (all stack types -- modelservice, standalone, FMA --
    apply this label to their served vLLM pods) and issues a single
    ephemeral curl pod that loops over every pod IP, POSTing each of
    ``/reset_prefix_cache?reset_external=true``, ``/reset_mm_cache``, and
    ``/reset_encoder_cache`` to it on *inference_port*. ``reset_external``
    asks vLLM to also reset connector-managed tiers such as CPU offload.

    vLLM 0.26+ reports a refused prefix-cache reset as HTTP 200 with
    ``{"success": false}``. Pods that refuse are retried, on that endpoint
    only, up to *max_retries* attempts in total and *retry_interval* seconds
    apart. Pods whose reset is still unconfirmed after that produce a single
    warning.

    These reset endpoints only exist when the vLLM server was launched with
    ``VLLM_SERVER_DEV_MODE=1`` (the repo default via
    ``vllmCommon.flags.serverDevMode``); a scenario that turns it off gets
    a 404. All failures here are non-fatal: this returns a list of warning
    strings (also logged if *logger* is given) and never raises, so a
    failed reset never aborts a benchmark run.
    """
    warnings: list[str] = []

    def _warn(msg: str) -> None:
        warnings.append(msg)
        if logger:
            logger.log_warning(msg)

    if not model_label:
        _warn(
            "reset_caches: no model label resolved -- cannot select "
            "vLLM pods, skipping reset."
        )
        return warnings

    # Discover running pod IPs by the serving-pod label. The jsonpath must
    # contain no spaces: cmd.kube() joins argv with spaces and hands the
    # result to a shell, so a `{range .items[*]}...` template would be
    # word-split and its tail mis-read by kubectl as a positional pod name
    # (colliding with `-l`). The space-free `{.items[*].status.podIP}` form
    # prints every IP separated by a single space instead.
    ip_result = cmd.kube(
        "get",
        "pods",
        "-l",
        f"llm-d.ai/model={model_label}",
        "--namespace",
        namespace,
        "--field-selector=status.phase=Running",
        "-o",
        "jsonpath={.items[*].status.podIP}",
        check=False,
    )
    if ip_result.dry_run:
        return warnings
    if not ip_result.success:
        _warn(
            f"reset_caches: failed to list vLLM pods in ns/{namespace}: "
            f"{(ip_result.stderr or ip_result.stdout)[:200]}"
        )
        return warnings

    pod_ips = [ip for ip in ip_result.stdout.split() if ip and ip != "null"]
    if not pod_ips:
        _warn(
            f"reset_caches: no running vLLM pods found for "
            f"'llm-d.ai/model={model_label}' in ns/{namespace} -- skipping reset."
        )
        return warnings

    # Fresh namespaces have no SA until the run phase creates it.
    ensure_service_account(cmd, namespace, plan_config)

    def _run_curl_pod(ips: list[str], endpoints: tuple[str, ...]) -> CommandResult:
        # Batch every pod IP x endpoint into a single ephemeral curl pod.
        # `-w '\n%{http_code}'` appends each request's status so a total
        # failure is still diagnosable; per-request failures are surfaced
        # inline by curl's own stderr (folded in via 2>&1). Endpoints and the
        # URL are double-quoted because the prefix endpoint carries a `?`,
        # which the shell would otherwise treat as a glob.
        ip_list = " ".join(ips)
        endpoint_list = " ".join(f'"{ep}"' for ep in endpoints)
        reset_url_tmpl = f'"http://$ip:{inference_port}$ep"'
        inner = (
            f"for ip in {ip_list}; do "
            f"for ep in {endpoint_list}; do "
            f'echo "== $ip$ep =="; '
            f"curl -sk --max-time {timeout_seconds} "
            f'-w "\\n%{{http_code}}\\n" -X POST {reset_url_tmpl} 2>&1; '
            f"done; "
            f"done"
        )
        curl_cmd = f"'{inner}'"

        return run_ephemeral_pod(
            cmd,
            namespace,
            "reset-caches",
            ["sh", "-c", curl_cmd],
            plan_config=plan_config,
            run_timeout=max(120, timeout_seconds * len(ips) * len(endpoints) + 30),
            logger=logger,
        )

    result = _run_curl_pod(pod_ips, _CACHE_RESET_ENDPOINTS)

    if result.dry_run:
        return warnings

    if not result.success:
        _warn(
            f"reset_caches: curl pod failed against "
            f"{len(pod_ips)} vLLM pod(s): "
            f"{(result.stderr or result.stdout)[:200]}"
        )
        return warnings

    # Every request prints its own trailing HTTP status line. A non-2xx
    # anywhere is worth a warning -- most commonly VLLM_SERVER_DEV_MODE not
    # being enabled (404), or a cache the server build doesn't support.
    statuses = [
        line.strip() for line in result.stdout.splitlines() if line.strip().isdigit()
    ]
    bad = [s for s in statuses if not s.startswith("2")]
    if bad:
        hint = ""
        if "404" in bad:
            hint = (
                " (endpoint not found -- was the server launched with "
                "VLLM_SERVER_DEV_MODE=1?)"
            )
        _warn(
            f"reset_caches: {len(bad)}/{len(statuses)} reset request(s) "
            f"returned non-2xx (e.g. HTTP {bad[0]}){hint}"
        )

    # A 200 is not proof the prefix cache is cold: vLLM refuses the reset
    # while blocks are still held, typically by KV offload transfers from
    # the previous treatment that are still finishing. Retry only the pods
    # that refused, and only the prefix-cache endpoint.
    failed_ips = [
        ip
        for ip, endpoint, status, body in _parse_reset_output(result.stdout)
        if endpoint.startswith("/reset_prefix_cache")
        and _prefix_reset_refused(status, body)
    ]
    attempts = 1
    while failed_ips and attempts < max_retries:
        attempts += 1
        if logger:
            logger.log_info(
                f"reset_caches: {len(failed_ips)} vLLM pod(s) "
                f"({', '.join(failed_ips)}) have not confirmed the prefix-cache reset, "
                f"retrying in {retry_interval}s (attempt {attempts}/{max_retries})"
            )
        time.sleep(retry_interval)
        retry = _run_curl_pod(failed_ips, (_PREFIX_CACHE_RESET_ENDPOINT,))
        if retry.dry_run:
            return warnings
        if not retry.success:
            _warn(
                f"reset_caches: retry curl pod failed against "
                f"{len(failed_ips)} vLLM pod(s) ({', '.join(failed_ips)}): "
                f"{(retry.stderr or retry.stdout)[:200]}"
            )
            return warnings
        confirmed = {
            ip
            for ip, endpoint, status, body in _parse_reset_output(retry.stdout)
            if endpoint.startswith("/reset_prefix_cache")
            and status.startswith("2")
            and not _prefix_reset_refused(status, body)
        }
        failed_ips = [ip for ip in failed_ips if ip not in confirmed]

    if failed_ips:
        _warn(
            f"reset_caches: could not confirm the /reset_prefix_cache reset on "
            f"{len(failed_ips)} vLLM pod(s) ({', '.join(failed_ips)}) after "
            f"{attempts} attempt(s) -- the next treatment may start against a "
            f"warm prefix cache"
        )
    elif not bad and logger:
        logger.log_info(
            f"Reset prefix/mm/encoder caches on {len(pod_ips)} vLLM pod(s) "
            f"in ns/{namespace}"
        )

    return warnings

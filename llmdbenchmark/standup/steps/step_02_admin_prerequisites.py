"""Step 02 -- Install cluster-level admin prerequisites (CRDs, gateways, LWS, SCCs)."""

from pathlib import Path
from collections.abc import Mapping
import json
import re
import tempfile

import yaml

from llmdbenchmark.executor.step import Step, StepResult, Phase
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.executor.command import CommandExecutor

# Name of the custom OpenShift SCC for the agentgateway data-plane proxy.
# The SCC definition lives in config/templates/jinja/05a_agentgateway_scc.yaml.j2
# and is rendered at plan time.
_AGENTGATEWAY_SCC_NAME = "llmdbench-agentgateway"

GATEWAY_API_GROUPS = ("gateway.networking.k8s.io",)

GATEWAY_API_EXTENSION_CRDS = (
    "inferencepools.inference.networking.k8s.io",
    "inferencepoolimports.inference.networking.x-k8s.io",
)

# CRDs shipped by the agentgateway-crds chart (chartVersions.agentgateway,
# v1.6.0). They carry no version label, so only presence is checked.
AGENTGATEWAY_CRDS = [
    "agentgatewaybackends.agentgateway.dev",
    "agentgatewayparameters.agentgateway.dev",
    "agentgatewaymodels.agentgateway.dev",
    "agentgatewaypolicies.agentgateway.dev",
]

# CRDs shipped by the istio `base` chart (chartVersions.istioBase, 1.30.6).
# trafficextensions.extensions.istio.io is new in 1.30.
ISTIO_CRDS = [
    "authorizationpolicies.security.istio.io",
    "destinationrules.networking.istio.io",
    "envoyfilters.networking.istio.io",
    "gateways.networking.istio.io",
    "peerauthentications.security.istio.io",
    "proxyconfigs.networking.istio.io",
    "requestauthentications.security.istio.io",
    "serviceentries.networking.istio.io",
    "sidecars.networking.istio.io",
    "telemetries.telemetry.istio.io",
    "trafficextensions.extensions.istio.io",
    "virtualservices.networking.istio.io",
    "wasmplugins.extensions.istio.io",
    "workloadentries.networking.istio.io",
    "workloadgroups.networking.istio.io",
]

# CRDs shipped by the lws chart (chartVersions.lws, v1.0.0). They carry no
# version label, so only presence is checked.
LWS_CRDS = [
    "leaderworkersets.leaderworkerset.x-k8s.io",
    "disaggregatedsets.disaggregatedset.x-k8s.io",
    "disaggregatedsetrolescalers.disaggregatedset.x-k8s.io",
]


def _crd_names(existing: Mapping[str, str | None] | list[str]) -> set[str]:
    """Return CRD names from either the version-aware or legacy inventory."""
    if isinstance(existing, Mapping):
        return set(existing)
    return set(existing)


def _crds_in_groups(
    existing: Mapping[str, str | None] | list[str], groups: tuple[str, ...]
) -> list[str]:
    """Return installed CRDs whose resource names belong to API groups."""
    suffixes = tuple(f".{group}" for group in groups)
    return sorted(name for name in _crd_names(existing) if name.endswith(suffixes))


def _normalize_crd_version(version: str | None) -> str | None:
    """Normalize common CRD/chart version spellings for comparison."""
    if not version:
        return None
    normalized = version.strip()
    if normalized.startswith("v"):
        normalized = normalized[1:]
    # Helm chart annotations can look like ``chart-name-1.2.3``.
    match = re.search(r"(\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?)$", normalized)
    return match.group(1) if match else normalized


def _crd_version(metadata: Mapping[str, object]) -> str | None:
    """Extract a release version from standard CRD annotations or labels."""
    for field in ("annotations", "labels"):
        values = metadata.get(field, {})
        if not isinstance(values, Mapping):
            continue
        for key, value in values.items():
            if not isinstance(value, str):
                continue
            if key.endswith("/bundle-version") or key in (
                "app.kubernetes.io/version",
                "helm.sh/chart",
            ):
                return value
    return None


def _crd_names_from_manifest(manifest: str) -> list[str]:
    """Extract CRD names from a rendered YAML manifest or Kubernetes List."""
    names: list[str] = []

    def collect(document: object) -> None:
        if not isinstance(document, Mapping):
            return
        if document.get("kind") == "List":
            items = document.get("items", [])
            if isinstance(items, list):
                for item in items:
                    collect(item)
            return
        if document.get("kind") != "CustomResourceDefinition":
            return
        metadata = document.get("metadata", {})
        if not isinstance(metadata, Mapping):
            return
        name = metadata.get("name")
        if isinstance(name, str) and name:
            names.append(name)

    try:
        for document in yaml.safe_load_all(manifest):
            collect(document)
    except yaml.YAMLError:
        return []
    return list(dict.fromkeys(names))


def _crds_match_version(
    expected: list[str],
    existing: Mapping[str, str | None] | list[str],
    expected_version: str | None = None,
) -> bool:
    """Return whether required CRDs exist and, when known, match a version.

    A legacy list of names is accepted for callers/tests that do not have
    metadata. Missing version metadata remains compatible with the old
    existence-only behavior; an explicitly observed mismatch is not treated
    as installed.
    """
    names = _crd_names(existing)
    if not set(expected).issubset(names):
        return False
    if not expected_version or not isinstance(existing, Mapping):
        return True
    target = _normalize_crd_version(expected_version)
    for name in expected:
        actual = _normalize_crd_version(existing.get(name))
        if actual is not None and target is not None and actual != target:
            return False
    return True


def _any_crds_missing(
    expected: list[str], existing: Mapping[str, str | None] | list[str]
) -> bool:
    """Return True if any of the expected CRDs are absent from the cluster."""
    return not _crds_match_version(expected, existing)


class AdminPrerequisitesStep(Step):
    """Install cluster-level admin prerequisites such as CRDs and gateways."""

    def __init__(self):
        super().__init__(
            number=2,
            name="admin_prerequisites",
            description="Install cluster-level admin prerequisites",
            phase=Phase.STANDUP,
            per_stack=False,
        )

    def should_skip(self, context: ExecutionContext) -> bool:
        if "nok8s" in (context.deployed_methods or []):
            return True
        if context.non_admin:
            return True
        if self._kustomize_only(context):
            return True
        return False

    @staticmethod
    def _kustomize_only(context: ExecutionContext) -> bool:
        methods = context.deployed_methods or []
        return methods == ["kustomize"] and context.kustomize_skip_infra

    def execute(
        self, context: ExecutionContext, stack_path: Path | None = None
    ) -> StepResult:
        errors = []
        cmd = context.require_cmd()

        plan_config = self._load_plan_config(context)
        if plan_config is None:
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="Could not load plan configuration",
                errors=["No rendered stack configuration found"],
            )

        self._add_helm_repos(cmd, plan_config, errors)

        existing_crds = self._get_existing_crds(cmd, context)

        installed_monitoring_crds = False
        deploy_methods = context.deployed_methods or []
        modelservice_active = "modelservice" in deploy_methods
        gateway_class = (plan_config.get("gateway") or {}).get("className", "")
        direct_service_mode = modelservice_active and gateway_class == "none"

        if modelservice_active:
            if direct_service_mode:
                context.logger.log_info(
                    "✅ gateway.className=none -- skipping Gateway API, "
                    "inference extension, and gateway provider prerequisites"
                )
            else:
                self._install_gateway_api_crds(
                    cmd,
                    plan_config,
                    errors,
                    existing_crds,
                )
                self._install_gateway_api_extension_crds(
                    cmd,
                    plan_config,
                    errors,
                    existing_crds,
                )
                self._install_gateway_provider(
                    cmd,
                    context,
                    plan_config,
                    errors,
                    existing_crds,
                )
            installed_monitoring_crds = self._install_prometheus_crds_if_needed(
                cmd,
                plan_config,
                existing_crds,
            )

        if modelservice_active or "kustomize" in deploy_methods:
            self._install_lws_if_needed(
                cmd,
                plan_config,
                errors,
                existing_crds,
            )

        # Also install Prometheus CRDs for standalone (outside modelservice block)
        if not modelservice_active:
            installed_monitoring_crds = self._install_prometheus_crds_if_needed(
                cmd,
                plan_config,
                existing_crds,
            )

        # After any auto-install attempt, validate that monitoring CRDs are
        # present when monitoring is enabled.  Re-fetch the inventory only when
        # something was actually installed above -- `kubectl get crd -o json`
        # ships every CRD's full OpenAPI schema, so an unconditional refetch
        # spends seconds to minutes re-confirming a set we already hold. When
        # nothing installed, `existing_crds` is still authoritative.
        refreshed_crds = (
            self._get_existing_crds(cmd, context)
            if installed_monitoring_crds
            else existing_crds
        )
        self._validate_monitoring_crds(
            cmd, context, plan_config, refreshed_crds, errors
        )

        self._apply_namespace_yaml(cmd, context, errors)
        self._apply_openshift_sccs(cmd, context, plan_config)
        self._ensure_keda_prometheus_service_accounts(cmd, context, errors)

        if errors:
            for err in errors:
                context.logger.log_error(f"    {err}")
            return StepResult(
                step_number=self.number,
                step_name=self.name,
                success=False,
                message="Some admin prerequisites failed",
                errors=errors,
            )

        return StepResult(
            step_number=self.number,
            step_name=self.name,
            success=True,
            message="Admin prerequisites installed",
        )

    def _get_existing_crds(
        self, cmd: CommandExecutor, context: ExecutionContext
    ) -> dict[str, str | None]:
        """Fetch CRD names and release versions currently registered."""
        if context.dry_run:
            return {}

        result = cmd.kube(
            "get",
            "crd",
            "-o",
            "json",
        )
        if not result.success or not result.stdout.strip():
            return {}
        # json.loads, not yaml.safe_load: `-o json` can only emit JSON, and
        # this payload carries every CRD's full OpenAPI v3 schema -- tens of
        # MB on a mature cluster. PyYAML's pure-Python parser takes ~200x
        # longer than json on that input (a minute vs a fraction of a second
        # for ~600 CRDs), which used to dominate this step's runtime.
        try:
            items = json.loads(result.stdout).get("items", [])
        except json.JSONDecodeError, AttributeError:
            return {}
        inventory: dict[str, str | None] = {}
        for item in items:
            if not isinstance(item, Mapping):
                continue
            metadata = item.get("metadata", {})
            if not isinstance(metadata, Mapping):
                continue
            name = metadata.get("name")
            if isinstance(name, str) and name:
                inventory[name] = _crd_version(metadata)
        return inventory

    @staticmethod
    def _discover_expected_crds(
        cmd: CommandExecutor,
        command_args: tuple[str, ...],
        description: str,
    ) -> list[str]:
        """Render an install source and return the CRDs it contains."""
        result = cmd.kube(*command_args, check=False)
        if result.success and result.stdout.strip():
            names = _crd_names_from_manifest(result.stdout)
            if names:
                cmd.logger.log_info(
                    f"Discovered {len(names)} {description} CRD(s) from "
                    "the configured revision"
                )
                return names
        cmd.logger.log_warning(
            f"Could not determine the expected {description} CRDs from the "
            "configured revision"
        )
        return []

    def _add_helm_repos(self, cmd: CommandExecutor, plan_config: dict, errors: list):
        """Add configured Helm repositories."""
        helm_repos = plan_config.get("helmRepositories", {})
        gateway_class = plan_config.get("gateway", {}).get("className")
        added_repos: list[str] = []

        for repo_key, repo_info in helm_repos.items():
            # The Istio repository is only required when Istio is the selected
            # Gateway provider. epponly/agentgateway deployments otherwise gain
            # an unnecessary network dependency during every standup.
            if repo_key == "istio" and gateway_class != "istio":
                cmd.logger.log_info(
                    f"Skipping Istio Helm repo for gateway.className="
                    f"{gateway_class or 'unset'}"
                )
                continue
            repo_name = repo_info.get("name", repo_key)
            repo_url = repo_info.get("url", "").strip()
            if not repo_url:
                continue

            if repo_url.startswith("oci://"):
                cmd.logger.log_info(
                    f"📦 OCI registry detected for {repo_name} -- no repo add required"
                )
                continue

            result = cmd.helm("repo", "add", repo_name, repo_url, "--force-update")
            if not result.success:
                errors.append(f"Failed to add helm repo {repo_name}: {result.stderr}")
            else:
                added_repos.append(repo_name)

        # Update only the repositories this standup added. A bare
        # `helm repo update` refreshes every repo in the caller's helm
        # config and fails the whole standup if any one of them is
        # unreachable -- e.g. a stale `istio` entry pointing at the
        # Google-hosted chart repo, which now answers 403, breaks even an
        # `epponly` scenario that never needed Istio.
        if added_repos:
            cmd.helm("repo", "update", *added_repos)

    def _install_gateway_api_crds(
        self,
        cmd: CommandExecutor,
        plan_config: dict,
        errors: list,
        existing_crds: list[str],
    ):
        """Install Gateway API CRDs if any are missing."""
        if plan_config.get("gateway", {}).get("externallyManaged", False):
            cmd.logger.log_info(
                "✅ Gateway is externally managed — skipping Gateway API CRD install"
            )
            return

        gw_api = plan_config.get("gatewayApiCrd", {})
        gw_revision = gw_api.get("revision", "")
        if not gw_revision:
            return

        crd_url_template = self._require_config(
            plan_config,
            "gatewayApiCrd",
            "crdUrlTemplate",
        )
        crd_url = crd_url_template.format(revision=gw_revision)
        expected_crds = self._discover_expected_crds(
            cmd,
            ("kustomize", crd_url),
            "Gateway API",
        )
        installed_gateway_crds = _crds_in_groups(existing_crds, GATEWAY_API_GROUPS)

        if not expected_crds:
            if installed_gateway_crds:
                cmd.logger.log_warning(
                    "Gateway API CRD discovery was unavailable, but installed "
                    "*.gateway.networking.k8s.io CRDs were found; leaving the "
                    "existing cluster-scoped resources unchanged"
                )
                return
        else:
            missing_crds = sorted(set(expected_crds) - _crd_names(existing_crds))
            if not missing_crds:
                if _crds_match_version(expected_crds, existing_crds, gw_revision):
                    cmd.logger.log_info(
                        "✅ Gateway API CRDs already installed "
                        f"(*.gateway.networking.k8s.io, revision {gw_revision})"
                    )
                else:
                    cmd.logger.log_warning(
                        "Gateway API CRDs are present, but their installed version "
                        f"does not match configured revision {gw_revision}; leaving "
                        "the existing cluster-scoped resources unchanged"
                    )
                return
            if installed_gateway_crds:
                cmd.logger.log_warning(
                    "Gateway API CRDs are already managed on this cluster, but the "
                    f"configured revision {gw_revision} also expects: "
                    f"{', '.join(missing_crds)}. Leaving the existing "
                    "cluster-scoped resources unchanged"
                )
                return

        cmd.logger.log_info(
            f"📦 Installing Gateway API CRDs (revision {gw_revision})..."
        )
        # URL template lives in defaults.yaml so it has a single source of
        # truth (gatewayApiCrd.crdUrlTemplate). Fail loudly if missing -- we
        # don't want a stale hardcoded URL silently substituting in.
        result = cmd.kube("apply", "--server-side", "-k", crd_url)
        if not result.success:
            errors.append(f"Failed to install Gateway API CRDs: {result.stderr}")

    def _install_gateway_api_extension_crds(
        self,
        cmd: CommandExecutor,
        plan_config: dict,
        errors: list,
        existing_crds: list[str],
    ):
        """Install inference extension CRDs if any are missing."""
        if plan_config.get("gateway", {}).get("externallyManaged", False):
            cmd.logger.log_info(
                "✅ Gateway is externally managed "
                "— skipping Gateway API inference extension CRD install"
            )
            return

        gw_api = plan_config.get("gatewayApiCrd", {})
        inf_ext_revision = gw_api.get("inferenceExtensionRevision", "")
        if not inf_ext_revision:
            return

        ext_url_template = self._require_config(
            plan_config,
            "gatewayApiCrd",
            "inferenceExtensionUrlTemplate",
        )
        ext_url = ext_url_template.format(revision=inf_ext_revision)
        expected_crds = self._discover_expected_crds(
            cmd,
            ("apply", "--dry-run=client", "-f", ext_url, "-o", "yaml"),
            "Gateway API inference extension",
        )
        installed_extension_crds = sorted(
            _crd_names(existing_crds) & set(GATEWAY_API_EXTENSION_CRDS)
        )

        if not expected_crds:
            if installed_extension_crds:
                cmd.logger.log_warning(
                    "Gateway API inference extension CRD discovery was unavailable, "
                    "but installed inference.networking CRDs were found; leaving "
                    "the existing cluster-scoped resources unchanged"
                )
                return
        else:
            missing_crds = sorted(set(expected_crds) - _crd_names(existing_crds))
            if not missing_crds:
                if _crds_match_version(expected_crds, existing_crds, inf_ext_revision):
                    cmd.logger.log_info(
                        "✅ Gateway API inference extension CRDs already installed "
                        f"(revision {inf_ext_revision})"
                    )
                else:
                    cmd.logger.log_warning(
                        "Gateway API inference extension CRDs are present, but their "
                        f"installed version does not match configured revision "
                        f"{inf_ext_revision}; leaving the existing cluster-scoped "
                        "resources unchanged"
                    )
                return
            if installed_extension_crds:
                cmd.logger.log_warning(
                    "Gateway API inference extension CRDs are already managed on "
                    f"this cluster, but revision {inf_ext_revision} also expects: "
                    f"{', '.join(missing_crds)}. Leaving the existing "
                    "cluster-scoped resources unchanged"
                )
                return

        cmd.logger.log_info(
            f"📦 Installing inference extension CRDs (revision {inf_ext_revision})..."
        )
        # URL template lives in defaults.yaml so it has a single source of
        # truth (gatewayApiCrd.inferenceExtensionUrlTemplate). Fail loudly if
        # missing -- silent fallback would hide config drift.
        result = cmd.kube("apply", "-f", ext_url)
        if not result.success:
            errors.append(
                f"Failed to install inference extension CRDs: {result.stderr}"
            )

    def _install_gateway_provider(
        self,
        cmd: CommandExecutor,
        context: ExecutionContext,
        plan_config: dict,
        errors: list,
        existing_crds: list[str],
    ):
        """Install the gateway provider only if its CRDs are missing."""

        gateway_config = plan_config.get("gateway", {})  # noqa: F841
        gateway_class = self._require_config(plan_config, "gateway", "className")

        if gateway_config.get("externallyManaged", False):
            cmd.logger.log_info(
                f"✅ Gateway provider '{gateway_class}' is externally managed "
                "— skipping installation"
            )
            return

        if gateway_class == "agentgateway":
            expected_version = plan_config.get("chartVersions", {}).get("agentgateway")
            if _crds_match_version(AGENTGATEWAY_CRDS, existing_crds, expected_version):
                cmd.logger.log_info(
                    "✅ agentgateway already installed (*.agentgateway.dev CRDs found)"
                )
                return
            self._install_agentgateway(cmd, context, errors)

        elif gateway_class == "istio":
            expected_version = plan_config.get("chartVersions", {}).get("istioBase")
            if _crds_match_version(ISTIO_CRDS, existing_crds, expected_version):
                cmd.logger.log_info(
                    "✅ Istio already installed (*.istio.io CRDs found)"
                )
                return
            self._install_istio(cmd, context, plan_config, errors)

        elif gateway_class == "gke":
            cmd.logger.log_info("✅ GKE gateway is managed -- nothing to install")

        elif gateway_class == "epponly":
            cmd.logger.log_info(
                "✅ gateway.className=epponly -- no Kubernetes Gateway / "
                "provider control plane is needed (EPP runs llm-d's "
                "standalone router topology with an Envoy sidecar)"
            )

    def _install_lws_if_needed(
        self,
        cmd: CommandExecutor,
        plan_config: dict,
        errors: list,
        existing_crds: list[str],
    ):
        """Install LWS when lws.enabled or multinode.enabled is set and CRDs are missing.

        The bash implementation only installed LWS when
        LLMDBENCH_VLLM_MODELSERVICE_MULTINODE was true (e.g., wide-ep).
        Single-host guides that deploy a DisaggregatedSet (e.g.,
        pd-disaggregation) opt in with lws.enabled instead.
        """
        multinode = plan_config.get("multinode", {})
        lws_config = plan_config.get("lws", {})
        if not (multinode.get("enabled", False) or lws_config.get("enabled", False)):
            return

        if not lws_config:
            return

        expected_version = plan_config.get("chartVersions", {}).get("lws")
        if _crds_match_version(LWS_CRDS, existing_crds, expected_version):
            cmd.logger.log_info(
                "✅ LeaderWorkerSet (LWS) controller already installed "
                "(leaderworkersets.leaderworkerset.x-k8s.io CRD found)"
            )
            return

        self._install_lws(cmd, lws_config, errors, plan_config=plan_config)

    def _install_prometheus_crds_if_needed(
        self,
        cmd: CommandExecutor,
        plan_config: dict,
        existing_crds: list[str],
    ) -> bool:
        """Install Prometheus Operator CRDs (PodMonitor, ServiceMonitor) if requested.

        Only installs when monitoring.installPrometheusCrds is true and the
        CRDs don't already exist. Useful for Kind or vanilla K8s clusters
        that don't have the Prometheus Operator installed.

        Returns True only when CRDs were actually applied, so the caller knows
        whether its cached CRD inventory is now stale.
        """
        monitoring = plan_config.get("monitoring", {})
        if not monitoring.get("installPrometheusCrds", False):
            return False

        prometheus_crds = [
            "podmonitors.monitoring.coreos.com",
            "servicemonitors.monitoring.coreos.com",
        ]

        if not _any_crds_missing(prometheus_crds, existing_crds):
            cmd.logger.log_info(
                "✅ Prometheus Operator CRDs already installed "
                "(podmonitors.monitoring.coreos.com found)"
            )
            return False

        cmd.logger.log_info(
            "Installing Prometheus Operator CRDs (PodMonitor, ServiceMonitor)..."
        )
        urls = monitoring.get("prometheusCrdUrls", [])
        if not urls:
            cmd.logger.log_warning(
                "monitoring.prometheusCrdUrls is empty -- cannot install CRDs"
            )
            return False
        for url in urls:
            result = cmd.kube("apply", "-f", url, check=False)
            if not result.success:
                cmd.logger.log_warning(
                    f"Failed to install Prometheus CRD from {url}: {result.stderr}"
                )
                return False

        cmd.logger.log_info(
            "✅ Prometheus Operator CRDs installed (PodMonitor, ServiceMonitor)"
        )
        return True

    def _validate_monitoring_crds(
        self,
        cmd: CommandExecutor,
        context: ExecutionContext,
        plan_config: dict,
        existing_crds: list[str],
        errors: list,
    ):
        """Fail early when rendered monitoring resources need missing CRDs.

        Direct harness scraping does not create Prometheus Operator resources,
        so ``metricsScrapeEnabled`` alone does not require either CRD.
        PodMonitor rendering requires the PodMonitor CRD. Modelservice router
        monitoring requires the ServiceMonitor CRD only when Prometheus
        monitoring is enabled and its resolved provider is
        ``prometheusoperator``.
        """
        if context.dry_run:
            cmd.logger.log_info("Skipping monitoring CRD validation (dry-run)")
            return

        monitoring = plan_config.get("monitoring") or {}
        podmonitor = monitoring.get("podmonitor") or {}
        podmonitor_enabled = podmonitor.get("enabled", False)

        router = plan_config.get("router") or {}
        router_monitoring = router.get("monitoring") or {}
        router_prometheus = router_monitoring.get("prometheus") or {}
        monitoring_provider = router_monitoring.get("provider") or {}
        provider_name = monitoring_provider.get("name")
        if not isinstance(provider_name, str) or not provider_name.strip():
            gateway_provider = plan_config.get("provider") or {}
            gateway_provider_name = gateway_provider.get("name")
            provider_name = (
                "gmp"
                if isinstance(gateway_provider_name, str)
                and gateway_provider_name.lower() == "gke"
                else "prometheusoperator"
            )

        router_service_monitor_enabled = (
            "modelservice" in (context.deployed_methods or [])
            and router_prometheus.get("enabled", False)
            and provider_name.lower() == "prometheusoperator"
        )

        required_crds = []
        if podmonitor_enabled:
            required_crds.append("podmonitors.monitoring.coreos.com")
        if router_service_monitor_enabled:
            required_crds.append("servicemonitors.monitoring.coreos.com")

        missing = [c for c in required_crds if c not in existing_crds]
        if not missing:
            if required_crds:
                cmd.logger.log_info("✅ Monitoring CRDs present on cluster")
            return

        missing_str = ", ".join(missing)
        guidance = self._monitoring_guidance(context)
        msg = (
            f"Monitoring is enabled but the following required CRDs are missing "
            f"from the cluster: {missing_str}.\n{guidance}"
        )
        cmd.logger.log_error(msg)
        errors.append(msg)

    @staticmethod
    def _monitoring_guidance(context: ExecutionContext) -> str:
        """Return platform-specific remediation guidance for missing monitoring CRDs."""
        common_tail = "Alternatively, pass '--no-monitoring' to disable monitoring."

        if context.is_gke:
            return (
                "Google Managed Service for Prometheus uses "
                "monitoring.googleapis.com/v1 PodMonitoring resources, not "
                "Prometheus Operator PodMonitor or ServiceMonitor resources.\n"
                "Install the Prometheus Operator CRDs required by this plan, or "
                "disable those Operator resources and configure Google "
                "PodMonitoring separately. Direct harness scraping can remain "
                "enabled.\n"
                "See: https://cloud.google.com/stackdriver/docs/managed-prometheus/setup-managed\n"
                f"{common_tail}"
            )

        if context.is_kind or context.is_minikube:
            return (
                f"On {context.platform_type}, install the kube-prometheus-stack Helm chart:\n"
                "  helm repo add prometheus-community "
                "https://prometheus-community.github.io/helm-charts\n"
                "  helm install prometheus prometheus-community/kube-prometheus-stack \\\n"
                "    --namespace monitoring --create-namespace\n"
                f"{common_tail}"
            )

        if context.is_openshift:
            return (
                "On OpenShift, ensure user workload monitoring is enabled:\n"
                "  oc apply -f - <<EOF\n"
                "  apiVersion: v1\n"
                "  kind: ConfigMap\n"
                "  metadata:\n"
                "    name: cluster-monitoring-config\n"
                "    namespace: openshift-monitoring\n"
                "  data:\n"
                "    config.yaml: |\n"
                "      enableUserWorkload: true\n"
                "  EOF\n"
                f"{common_tail}"
            )

        # Generic Kubernetes
        return (
            "Install the Prometheus Operator (or its CRDs) on the cluster.\n"
            "For example, using the kube-prometheus-stack Helm chart:\n"
            "  helm repo add prometheus-community "
            "https://prometheus-community.github.io/helm-charts\n"
            "  helm install prometheus prometheus-community/kube-prometheus-stack \\\n"
            "    --namespace monitoring --create-namespace\n"
            f"{common_tail}"
        )

    def _apply_namespace_yaml(
        self, cmd: CommandExecutor, context: ExecutionContext, errors: list
    ):
        """Create namespaces from rendered YAML."""
        ns_yaml = self._find_rendered_yaml(context, "05_namespace_sa_rbac_secret")
        if ns_yaml:
            result = cmd.kube("apply", "-f", str(ns_yaml))
            if not result.success:
                errors.append(f"Failed to create namespace resources: {result.stderr}")

    def _ensure_keda_prometheus_service_accounts(
        self, cmd: CommandExecutor, context: ExecutionContext, errors: list
    ):
        """Pre-create the ServiceAccount for the generic bearer-secret KEDA path.

        Stacks with ``keda.prometheus.authMode: bearer-secret`` mint a bearer
        token from this ServiceAccount in step_03 (workload_monitoring), but
        cluster-config overlays declare the ServiceAccount itself via
        ``extraObjects`` on the ModelService Helm chart, which only installs
        in step_09 -- six steps later. Creating it here, idempotently, closes
        that gap. The ClusterRoleBinding granting it Thanos Querier access is
        left to the chart's extraObjects -- nothing consumes it before
        step_09.
        """
        if context.dry_run:
            return

        seen: set[tuple[str, str]] = set()
        for stack_path in context.rendered_stacks or []:
            cfg = self._load_stack_config(stack_path)
            keda_cfg = cfg.get("keda", {}) or {}
            if not keda_cfg.get("scaledObjects"):
                continue
            prometheus_cfg = keda_cfg.get("prometheus", {}) or {}
            if prometheus_cfg.get("authMode") != "bearer-secret":
                continue
            namespace = cfg.get("namespace", {}).get("name", "")
            sa_name = prometheus_cfg.get("saName", "keda-prometheus-auth")
            if not namespace or (namespace, sa_name) in seen:
                continue
            seen.add((namespace, sa_name))

            render = cmd.kube(
                "create",
                "serviceaccount",
                sa_name,
                "--dry-run=client",
                "-o",
                "yaml",
                "-n",
                namespace,
                check=False,
            )
            if not render.success or not render.stdout.strip():
                errors.append(
                    f"Failed to render ServiceAccount/{sa_name} for "
                    f"ns/{namespace}: {render.stderr}"
                )
                continue

            tmp_dir = Path(tempfile.mkdtemp())
            sa_yaml = tmp_dir / f"{sa_name}-serviceaccount.yaml"
            sa_yaml.write_text(render.stdout, encoding="utf-8")
            apply_result = cmd.kube(
                "apply", "-f", str(sa_yaml), "-n", namespace, check=False
            )
            if not apply_result.success:
                errors.append(
                    f"Failed to apply ServiceAccount/{sa_name} in "
                    f"ns/{namespace}: {apply_result.stderr}"
                )
            else:
                cmd.logger.log_info(
                    f"✅ ServiceAccount/{sa_name} ready in ns/{namespace} "
                    "(KEDA bearer-secret auth)"
                )

    def _apply_openshift_sccs(
        self, cmd: CommandExecutor, context: ExecutionContext, plan_config: dict
    ):
        """Apply OpenShift SCC assignments if on OpenShift.

        Grants ``anyuid`` and ``privileged`` SCCs to the vLLM workload
        service account.  When the gateway provider is **agentgateway**,
        creates a minimal custom SCC (``llmdbench-agentgateway``) that
        permits only UID 10101 and the ``NET_BIND_SERVICE`` capability,
        then binds it to the gateway proxy service account
        (``infra-{release}-inference-gateway``).
        """
        if context.is_openshift:
            namespace = plan_config.get("namespace", {}).get("name", "")
            if namespace:
                service_account = self._require_config(
                    plan_config, "serviceAccount", "name"
                )
                for scc in ["anyuid", "privileged"]:
                    cmd.kube(
                        "adm",
                        "policy",
                        "add-scc-to-user",
                        scc,
                        "-z",
                        service_account,
                        "-n",
                        namespace,
                    )

                # agentgateway proxy pods run as UID 10101 and add the
                # NET_BIND_SERVICE capability.  Instead of granting the
                # overly broad "privileged" SCC, we create a minimal
                # custom SCC that only permits what the proxy needs and
                # bind it to the gateway service account.
                gateway_class = plan_config.get("gateway", {}).get("className", "")
                if gateway_class == "agentgateway":
                    self._ensure_agentgateway_scc(cmd, context, namespace, plan_config)

    def _ensure_agentgateway_scc(
        self,
        cmd: CommandExecutor,
        context: ExecutionContext,
        namespace: str,
        plan_config: dict,
    ):
        """Apply the custom agentgateway SCC and bind it to the gateway SA.

        The SCC definition is rendered from
        ``config/templates/jinja/05a_agentgateway_scc.yaml.j2`` at plan
        time.  This method applies it (cluster-scoped, idempotent) and
        grants it to the gateway service account in the target namespace.
        """
        release = plan_config.get("release", "llmdbench")
        gw_sa = f"infra-{release}-inference-gateway"

        # Apply the rendered SCC template.
        scc_yaml = self._find_rendered_yaml(context, "05a_agentgateway_scc")
        if not scc_yaml or not self._has_yaml_content(scc_yaml):
            cmd.logger.log_info("    No agentgateway SCC template rendered -- skipping")
            return

        result = cmd.kube("apply", "-f", str(scc_yaml))
        if not result.success:
            cmd.logger.log_warning(
                f"    Failed to apply SCC '{_AGENTGATEWAY_SCC_NAME}': {result.stderr}"
            )
            return

        cmd.logger.log_info(f"    ✅ SCC '{_AGENTGATEWAY_SCC_NAME}' applied")

        # Bind the SCC to the gateway service account.
        cmd.logger.log_info(
            f"    Granting '{_AGENTGATEWAY_SCC_NAME}' SCC to gateway SA "
            f"'{gw_sa}' in namespace '{namespace}'"
        )
        cmd.kube(
            "adm",
            "policy",
            "add-scc-to-user",
            _AGENTGATEWAY_SCC_NAME,
            "-z",
            gw_sa,
            "-n",
            namespace,
        )

    def _install_agentgateway(
        self,
        cmd: CommandExecutor,
        context: ExecutionContext,
        errors: list,
    ):
        """Install agentgateway CRDs + controller via the rendered helmfile.

        The helmfile itself is rendered by
        ``config/templates/jinja/09_helmfile-gateway-provider.yaml.j2``
        during the ``plan`` phase -- we just locate the rendered file
        and hand it to ``helmfile apply``. This is the same pattern
        ``_install_istio`` uses, and it keeps all YAML assembly in the
        templates rather than in Python string-concatenation here.

        The canonical upstream helmfile this mirrors is:
          https://raw.githubusercontent.com/llm-d-incubation/llm-d-infra/refs/heads/main/quickstart/gateway-control-plane-providers/kgateway.helmfile.yaml

        We deliberately pass ``use_kubeconfig=False`` for the same
        reason ``_install_istio`` does: helmfile must resolve release
        namespaces from the helmfile itself (``kgateway-system``), not
        from whatever namespace context the kubeconfig carries, or the
        ``needs:`` wiring between the CRDs release and the controller
        release will not resolve correctly.
        """
        helmfile_yaml = self._find_rendered_yaml(
            context, "09_helmfile-gateway-provider"
        )
        if not helmfile_yaml or not self._has_yaml_content(helmfile_yaml):
            return

        cmd.logger.log_info("📦 Installing agentgateway via helmfile...")

        result = cmd.helmfile(
            "apply",
            "-f",
            str(helmfile_yaml),
            "--skip-diff-on-install",
            use_kubeconfig=False,
        )
        if not result.success:
            errors.append(
                f"Failed to install agentgateway via helmfile: {result.stderr}"
            )

    def _ensure_istioctl(
        self,
        cmd: CommandExecutor,
        context: ExecutionContext,
        istio_cfg: Mapping,
        version: str,
        errors: list,
    ) -> str | None:
        """Return a usable ``istioctl``, extracting the release archive if needed."""
        found = cmd.execute("command -v istioctl", check=False, force=True)
        if found.success and found.stdout.strip():
            return found.stdout.strip()

        base = str(
            istio_cfg.get("releaseBaseUrl")
            or "https://github.com/istio/istio/releases/download"
        ).rstrip("/")
        url = f"{base}/{version}/istio-{version}-linux-amd64.tar.gz"
        dest = Path(context.workspace) / "istio"
        binary = dest / f"istio-{version}" / "bin" / "istioctl"

        cmd.logger.log_info(f"    | Fetching istioctl {version} from {url}")
        result = cmd.execute(
            f"mkdir -p {dest} && curl -sSfL {url} | tar -xz -C {dest}",
            check=False,
        )
        if not result.success:
            errors.append(
                f"Failed to download istioctl {version} from {url}: {result.stderr}"
            )
            return None
        return str(binary)

    def _install_istio(
        self,
        cmd: CommandExecutor,
        context: ExecutionContext,
        plan_config: dict,
        errors: list,
    ):
        """Install Istio with ``istioctl`` from the upstream release archive.

        Istio's Google-hosted Helm endpoints -- the
        ``istio-release.storage.googleapis.com`` chart repo and the
        ``gcr.io`` / ``*.pkg.dev`` mirrors in the same ``istio-release``
        project -- answer anonymous requests with ``403``, which fails every
        standup that selects ``gateway.className=istio``. The GitHub release
        archive is unaffected, so install the way llm-d/llm-d documents it in
        ``docs/infrastructure/gateway/istio.md``: fetch the release, then run
        ``istioctl install``.
        """
        istio_cfg = (plan_config.get("gatewayProviders") or {}).get("istio") or {}
        version = str(
            (plan_config.get("chartVersions") or {}).get("istiod") or ""
        ).strip()
        if not version:
            errors.append("Cannot install Istio: chartVersions.istiod is unset")
            return

        namespace = (
            istio_cfg.get("namespace")
            or plan_config.get("gateway", {}).get("providerNamespace")
            or "istio-system"
        )

        istioctl = self._ensure_istioctl(cmd, context, istio_cfg, version, errors)
        if not istioctl:
            return

        cmd.logger.log_info(f"📦 Installing Istio {version} via istioctl...")
        parts = [istioctl, "install", "-y"]
        if cmd.kubeconfig:
            parts.extend(["--kubeconfig", cmd.kubeconfig])
        if cmd.kube_context:
            parts.extend(["--context", cmd.kube_context])
        # Carry over the values the helmfile release used to set, so the
        # resulting control plane is equivalent to the chart-based install.
        for setting in (
            f"values.global.istioNamespace={namespace}",
            "values.pilot.env.ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true",
            "meshConfig.defaultConfig.proxyMetadata."
            "ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true",
            "values.global.hub=docker.io/istio",
            f"values.global.tag={version}",
        ):
            parts.extend(["--set", setting])

        result = cmd.execute(" ".join(parts), check=False)
        if not result.success:
            errors.append(f"Failed to install Istio via istioctl: {result.stderr}")

    def _install_lws(
        self,
        cmd: CommandExecutor,
        lws_config: dict,
        errors: list,
        plan_config: dict | None = None,
    ):
        version = ""
        if plan_config:
            version = plan_config.get("chartVersions", {}).get("lws", "")
        version = version or lws_config.get("chartVersion", "")
        namespace = self._require_config(lws_config, "namespace")
        helm_repo = lws_config.get("helmRepository", "")

        if not (version and helm_repo):
            return

        def chart_ref() -> str:
            if helm_repo.startswith("oci://"):
                return f"{helm_repo.rstrip('/')}/lws"
            return f"{helm_repo}/lws"

        cmd.logger.log_info(f"📦 Installing LeaderWorkerSet (LWS) {version}...")

        result = cmd.helm(
            "upgrade",
            "--install",
            "lws",
            chart_ref(),
            "--version",
            version,
            "--namespace",
            namespace,
            "--create-namespace",
            # DisaggregatedSet validating webhook and RBAC, as the guides require.
            "--set",
            "enableDisaggregatedSet=true",
            "--wait",
            "--timeout",
            "300s",
        )

        if not result.success:
            errors.append(f"Failed to install LWS: {result.stderr}")

    def _load_plan_config(self, context: ExecutionContext) -> dict | None:
        """Load config from the first rendered stack, falling back to plan_dir."""
        config = super()._load_plan_config(context)
        if config is not None:
            return config
        plan_dir = context.plan_dir
        if plan_dir:
            config_file = plan_dir / "config.yaml"
            if config_file.exists():
                with open(config_file, encoding="utf-8") as f:
                    return yaml.safe_load(f)
        return {}

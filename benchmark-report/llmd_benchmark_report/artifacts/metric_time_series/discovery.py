"""Pure target-endpoint and hardware telemetry discovery over StackRecord objects.

Translates raw Kubernetes objects (from a live ``SnapshotUpdate`` or an unscrubbed
``StackRecord``) into deterministic ``MetricTimeSeries`` scrape targets and
provider-specific hardware telemetry hints without performing any network I/O.

Target IDs are opaque hashes (never containing raw pod, namespace, or node names)
so they can serve as foreign keys in Parquet rows without leaking cluster identity
when ``MetricTimeSeries`` is co-scrubbed alongside ``StackRecord``.
"""

from __future__ import annotations

import datetime
import hashlib
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..stack_record.contract import StackRecord, object_key, object_reference
from .contract import ScrapeTarget

_METRICS_PORT_NAMES = frozenset({"metrics", "http-metrics", "prom", "prometheus"})
_HTTP_PORT_NAMES = frozenset(
    {"http", "https", "api", "serve", "serving", "vllm", "sglang"}
)
_NON_HTTP_PORT_PREFIXES = (
    "grpc",
    "ext-proc",
    "zmq",
    "nixl",
    "nccl",
    "rdma",
    "ray",
    "ssh",
)
_COMMON_SERVING_PORTS = frozenset({8000, 8080, 30000, 9090, 9464})
_DURATION_RE = re.compile(
    r"^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?$"
)
_GCE_PROVIDER_RE = re.compile(r"^gce://([^/]+)/([^/]+)/([^/]+)$")
_PORT_FLAG_RE = re.compile(r"(?:^|\s)--port(?:=|\s+)(\d{1,5})(?:\s|$)")


def _opaque_target_id(prefix: str, identity: str, salt: str | None) -> str:
    """Return an opaque, deterministic, non-identifying foreign key for Parquet rows."""
    material = f"{salt or ''}:{prefix}:{identity}".encode("utf-8")
    digest = hashlib.sha256(material).hexdigest()[:12]
    return f"{prefix}-{digest}"


def _format_host_port(host: str, port: int) -> str:
    cleaned = host.strip()
    if ":" in cleaned and not (cleaned.startswith("[") and cleaned.endswith("]")):
        return f"[{cleaned}]:{port}"
    return f"{cleaned}:{port}"


def _normalize_path(raw: str | None) -> str:
    if not raw or not raw.strip():
        return "/metrics"
    cleaned = raw.strip()
    return cleaned if cleaned.startswith("/") else f"/{cleaned}"


def _parse_duration_seconds(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if val > 0 else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if val > 0 else None
    except ValueError:
        pass
    match = _DURATION_RE.match(text)
    if not match or not any(match.groups()):
        return None
    hours, mins, secs, millis = match.groups()
    total = 0.0
    if hours:
        total += float(hours) * 3600.0
    if mins:
        total += float(mins) * 60.0
    if secs:
        total += float(secs)
    if millis:
        total += float(millis) / 1000.0
    return total if total > 0 else None


def _parse_bool_annotation(raw: Any) -> bool | None:
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return None


def _meta(obj: Mapping[str, Any]) -> dict[str, Any]:
    meta = obj.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _labels(obj: Mapping[str, Any]) -> dict[str, str]:
    raw = _meta(obj).get("labels")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if v is not None}


def _annotations(obj: Mapping[str, Any]) -> dict[str, str]:
    raw = _meta(obj).get("annotations")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if v is not None}


def _selector_matches(selector: Any, labels: Mapping[str, str]) -> bool:
    """Evaluate a Kubernetes LabelSelector (matchLabels + matchExpressions) or flat dict."""
    if not isinstance(selector, dict) or not selector:
        return False
    if "matchLabels" in selector or "matchExpressions" in selector:
        match_labels = selector.get("matchLabels") or {}
        if isinstance(match_labels, dict):
            for k, v in match_labels.items():
                if labels.get(str(k)) != str(v):
                    return False
        exprs = selector.get("matchExpressions") or []
        if isinstance(exprs, list):
            for expr in exprs:
                if not isinstance(expr, dict):
                    continue
                key = str(expr.get("key") or "")
                op = str(expr.get("operator") or "")
                vals = {str(v) for v in (expr.get("values") or [])}
                present = key in labels
                val = labels.get(key, "")
                if op == "In" and (not present or val not in vals):
                    return False
                if op == "NotIn" and present and val in vals:
                    return False
                if op == "Exists" and not present:
                    return False
                if op == "DoesNotExist" and present:
                    return False
        return True
    return all(labels.get(str(k)) == str(v) for k, v in selector.items())


def _namespace_selector_matches(
    ns_selector: Any, owner_ns: str, target_ns: str
) -> bool:
    if not isinstance(ns_selector, dict) or not ns_selector:
        return owner_ns == target_ns
    if ns_selector.get("any") is True:
        return True
    match_names = ns_selector.get("matchNames")
    if isinstance(match_names, list) and match_names:
        return target_ns in {str(n) for n in match_names}
    return owner_ns == target_ns


def _container_ports(pod: Mapping[str, Any]) -> list[tuple[str, int, str]]:
    """Return list of (port_name_lower, container_port, protocol) across Pod containers."""
    spec = pod.get("spec")
    if not isinstance(spec, dict):
        return []
    ports: list[tuple[str, int, str]] = []
    for container in spec.get("containers") or []:
        if not isinstance(container, dict):
            continue
        for p in container.get("ports") or []:
            if not isinstance(p, dict):
                continue
            cport = p.get("containerPort")
            if (
                isinstance(cport, int)
                and not isinstance(cport, bool)
                and 1 <= cport <= 65535
            ):
                pname = str(p.get("name") or "").strip().lower()
                proto = str(p.get("protocol") or "TCP").upper()
                ports.append((pname, cport, proto))
    return ports


def _resolve_port_ref(
    port_ref: Any, pod_ports: Sequence[tuple[str, int, str]]
) -> int | None:
    """Resolve a numeric or named Kubernetes port reference against Pod containerPorts."""
    if isinstance(port_ref, int) and not isinstance(port_ref, bool):
        return port_ref if 1 <= port_ref <= 65535 else None
    if isinstance(port_ref, str):
        cleaned = port_ref.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            return val if 1 <= val <= 65535 else None
        target_name = cleaned.lower()
        for pname, cport, _ in pod_ports:
            if pname and pname == target_name:
                return cport
    return None


def _extract_port_from_container_args(pod: Mapping[str, Any]) -> int | None:
    """Best-effort extraction of `--port <N>` from container command/args."""
    spec = pod.get("spec")
    if not isinstance(spec, dict):
        return None
    for container in spec.get("containers") or []:
        if not isinstance(container, dict):
            continue
        tokens: list[str] = []
        for field_name in ("command", "args"):
            raw = container.get(field_name)
            if isinstance(raw, list):
                tokens.extend(str(item) for item in raw)
        for idx, tok in enumerate(tokens):
            if tok == "--port" and idx + 1 < len(tokens) and tokens[idx + 1].isdigit():
                port = int(tokens[idx + 1])
                if 1 <= port <= 65535:
                    return port
            if tok.startswith("--port="):
                val = tok.split("=", 1)[1]
                if val.isdigit():
                    port = int(val)
                    if 1 <= port <= 65535:
                        return port
            # Handle shell-wrapped invocations like `exec vllm serve ... --port 8000`.
            if "--port" in tok:
                match = _PORT_FLAG_RE.search(tok)
                if match:
                    port = int(match.group(1))
                    if 1 <= port <= 65535:
                        return port
                try:
                    parts = shlex.split(tok)
                except ValueError:
                    parts = []
                for j, part in enumerate(parts):
                    if (
                        part == "--port"
                        and j + 1 < len(parts)
                        and parts[j + 1].isdigit()
                    ):
                        port = int(parts[j + 1])
                        if 1 <= port <= 65535:
                            return port
    return None


def _is_non_http_port_name(name: str) -> bool:
    low = name.strip().lower()
    return any(
        low == p or low.startswith(f"{p}-") or low.startswith(f"{p}_")
        for p in _NON_HTTP_PORT_PREFIXES
    )


def _infer_stale_reason(pod: Mapping[str, Any], *, in_active_graph: bool) -> str:
    meta = _meta(pod)
    if meta.get("deletionTimestamp"):
        return "terminating"
    phase = str((pod.get("status") or {}).get("phase") or "")
    if phase == "Succeeded":
        return "succeeded"
    if phase == "Failed":
        return "failed"
    return "detached" if not in_active_graph else "deleted"


@dataclass(frozen=True)
class ResolvedScrapeTarget:
    """Concrete scrape or query target derived from StackRecord Kubernetes objects."""

    target_id: str
    object_key: str
    object_ref: dict[str, Any]
    collector: str
    source: str = "stack-record"
    endpoint: str | None = None
    scheme: str = "http"
    port: int | None = None
    path: str = "/metrics"
    discovery_method: str = ""
    interval_seconds: float | None = None
    default_labels: dict[str, str] = field(default_factory=dict)

    def to_scrape_target(
        self,
        *,
        active_from: datetime.datetime | None = None,
        default_interval_seconds: float | None = None,
    ) -> ScrapeTarget:
        return ScrapeTarget(
            id=self.target_id,
            source=self.source,
            collector=self.collector,
            object=dict(self.object_ref),
            endpoint=self.endpoint,
            interval_seconds=(
                self.interval_seconds
                if self.interval_seconds is not None
                else default_interval_seconds
            ),
            active_from=active_from,
        )


@dataclass(frozen=True)
class StaleTargetRef:
    """Stale Pod/object signal so live scrapers drain and mark targets stale."""

    object_key: str
    object_ref: dict[str, Any]
    reason: str
    target_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnresolvedPod:
    """Active Pod for which no direct `/metrics` endpoint could be determined."""

    object_key: str
    object_ref: dict[str, Any]
    reason: str


@dataclass(frozen=True)
class HardwareProviderHint:
    """Provider-extensible hardware telemetry hint derived from hosting Nodes/Pods."""

    provider: str
    accelerator_kind: str
    accelerator_models: tuple[str, ...] = ()
    project_id: str | None = None
    location: str | None = None
    nodes: tuple[dict[str, Any], ...] = ()
    pods: tuple[dict[str, Any], ...] = ()
    node_targets: tuple[ResolvedScrapeTarget, ...] = ()


@dataclass(frozen=True)
class DiscoveryPlan:
    """Pure resolution result from a snapshot of Kubernetes objects."""

    direct_targets: tuple[ResolvedScrapeTarget, ...] = ()
    stale_targets: tuple[StaleTargetRef, ...] = ()
    hardware_hints: tuple[HardwareProviderHint, ...] = ()
    unresolved_pods: tuple[UnresolvedPod, ...] = ()


@dataclass(frozen=True)
class _EndpointCandidate:
    port: int
    path: str
    scheme: str
    method: str
    interval_seconds: float | None = None


def _pod_matches_service(
    pod: Mapping[str, Any],
    service: Mapping[str, Any],
    endpointslices: Sequence[Mapping[str, Any]],
) -> bool:
    pod_meta = _meta(pod)
    svc_meta = _meta(service)
    pod_ns = str(pod_meta.get("namespace") or "")
    svc_ns = str(svc_meta.get("namespace") or "")
    if pod_ns != svc_ns:
        return False

    svc_name = str(svc_meta.get("name") or "")
    pod_uid = str(pod_meta.get("uid") or "")
    pod_name = str(pod_meta.get("name") or "")
    pod_ip = str((pod.get("status") or {}).get("podIP") or "")

    for es in endpointslices:
        es_meta = _meta(es)
        if str(es_meta.get("namespace") or "") != svc_ns:
            continue
        es_labels = _labels(es)
        if es_labels.get("kubernetes.io/service-name") != svc_name:
            continue
        for ep in es.get("endpoints") or []:
            if not isinstance(ep, dict):
                continue
            tref = ep.get("targetRef") or {}
            if isinstance(tref, dict) and tref.get("kind") == "Pod":
                if pod_uid and tref.get("uid") == pod_uid:
                    return True
                if pod_name and tref.get("name") == pod_name:
                    return True
            addrs = ep.get("addresses") or []
            if pod_ip and isinstance(addrs, list) and pod_ip in addrs:
                return True

    svc_selector = (service.get("spec") or {}).get("selector")
    return _selector_matches(svc_selector, _labels(pod))


def _resolve_pod_endpoints(
    pod: Mapping[str, Any],
    *,
    pod_monitors: Sequence[Mapping[str, Any]],
    pod_monitorings: Sequence[Mapping[str, Any]],
    service_monitors: Sequence[Mapping[str, Any]],
    services: Sequence[Mapping[str, Any]],
    endpointslices: Sequence[Mapping[str, Any]],
    inference_pools: Sequence[Mapping[str, Any]],
    default_port: int | None = None,
) -> tuple[list[_EndpointCandidate], str | None]:
    """Resolve one or more HTTP `/metrics` endpoint specs for a Pod.

    Returns ``(candidates, skip_reason)``.
    """
    pod_ns = str(_meta(pod).get("namespace") or "")
    pod_labels = _labels(pod)
    pod_annotations = _annotations(pod)
    pod_ports = _container_ports(pod)

    # Tier 1: Explicit prometheus.io/* annotations.
    scrape_flag = _parse_bool_annotation(pod_annotations.get("prometheus.io/scrape"))
    if scrape_flag is False:
        return [], "scrape_disabled_annotation"
    if scrape_flag is True:
        ann_path = _normalize_path(pod_annotations.get("prometheus.io/path"))
        ann_scheme = (
            str(pod_annotations.get("prometheus.io/scheme") or "http").strip().lower()
            or "http"
        )
        ann_port = _resolve_port_ref(
            pod_annotations.get("prometheus.io/port"), pod_ports
        )
        if ann_port is not None:
            return [
                _EndpointCandidate(
                    port=ann_port,
                    path=ann_path,
                    scheme=ann_scheme,
                    method="pod-annotation",
                )
            ], None

    # Tier 2: CoreOS PodMonitor and GMP PodMonitoring matching this Pod.
    monitor_candidates: list[_EndpointCandidate] = []
    for pm in pod_monitors:
        pm_spec = pm.get("spec") or {}
        pm_ns = str(_meta(pm).get("namespace") or "")
        if not _namespace_selector_matches(
            pm_spec.get("namespaceSelector"), pm_ns, pod_ns
        ):
            continue
        if not _selector_matches(pm_spec.get("selector"), pod_labels):
            continue
        for ep in pm_spec.get("podMetricsEndpoints") or []:
            if not isinstance(ep, dict):
                continue
            port = _resolve_port_ref(ep.get("port") or ep.get("targetPort"), pod_ports)
            if port is None:
                continue
            monitor_candidates.append(
                _EndpointCandidate(
                    port=port,
                    path=_normalize_path(ep.get("path")),
                    scheme=str(ep.get("scheme") or "http").strip().lower() or "http",
                    method="pod-monitor",
                    interval_seconds=_parse_duration_seconds(ep.get("interval")),
                )
            )

    for gmp in pod_monitorings:
        gmp_spec = gmp.get("spec") or {}
        gmp_ns = str(_meta(gmp).get("namespace") or "")
        if gmp_ns and gmp_ns != pod_ns:
            continue
        if not _selector_matches(gmp_spec.get("selector"), pod_labels):
            continue
        for ep in gmp_spec.get("endpoints") or []:
            if not isinstance(ep, dict):
                continue
            port = _resolve_port_ref(ep.get("port"), pod_ports)
            if port is None:
                continue
            monitor_candidates.append(
                _EndpointCandidate(
                    port=port,
                    path=_normalize_path(ep.get("path")),
                    scheme=str(ep.get("scheme") or "http").strip().lower() or "http",
                    method="gmp-pod-monitoring",
                    interval_seconds=_parse_duration_seconds(ep.get("interval")),
                )
            )

    if monitor_candidates:
        return _dedup_candidates(monitor_candidates), None

    # Tier 3: ServiceMonitor matching a Service that selects this Pod.
    matching_services = [
        svc for svc in services if _pod_matches_service(pod, svc, endpointslices)
    ]
    sm_candidates: list[_EndpointCandidate] = []
    for sm in service_monitors:
        sm_spec = sm.get("spec") or {}
        sm_ns = str(_meta(sm).get("namespace") or "")
        for svc in matching_services:
            svc_ns = str(_meta(svc).get("namespace") or "")
            if not _namespace_selector_matches(
                sm_spec.get("namespaceSelector"), sm_ns, svc_ns
            ):
                continue
            if not _selector_matches(sm_spec.get("selector"), _labels(svc)):
                continue
            svc_ports = (svc.get("spec") or {}).get("ports") or []
            for ep in sm_spec.get("endpoints") or []:
                if not isinstance(ep, dict):
                    continue
                port = _resolve_service_monitor_port(ep, svc_ports, pod_ports)
                if port is None:
                    continue
                sm_candidates.append(
                    _EndpointCandidate(
                        port=port,
                        path=_normalize_path(ep.get("path")),
                        scheme=str(ep.get("scheme") or "http").strip().lower()
                        or "http",
                        method="service-monitor",
                        interval_seconds=_parse_duration_seconds(ep.get("interval")),
                    )
                )
    if sm_candidates:
        return _dedup_candidates(sm_candidates), None

    # Tier 4: Explicit metrics-named container port on the Pod.
    for pname, cport, proto in pod_ports:
        if proto == "TCP" and pname in _METRICS_PORT_NAMES:
            return [
                _EndpointCandidate(
                    port=cport,
                    path="/metrics",
                    scheme="http",
                    method="named-port",
                )
            ], None

    # Tier 5: Serving Service or InferencePool target port (excluding non-HTTP ports like gRPC).
    svc_metrics_ports: list[int] = []
    svc_http_ports: list[int] = []
    for svc in matching_services:
        for sp in (svc.get("spec") or {}).get("ports") or []:
            if not isinstance(sp, dict):
                continue
            sp_name = str(sp.get("name") or "").strip().lower()
            if _is_non_http_port_name(sp_name):
                continue
            resolved = _resolve_port_ref(
                sp.get("targetPort") or sp.get("port"), pod_ports
            )
            if resolved is None:
                continue
            if sp_name in _METRICS_PORT_NAMES:
                svc_metrics_ports.append(resolved)
            else:
                svc_http_ports.append(resolved)
    if svc_metrics_ports:
        return [
            _EndpointCandidate(
                port=svc_metrics_ports[0],
                path="/metrics",
                scheme="http",
                method="service-target-port",
            )
        ], None
    if svc_http_ports:
        return [
            _EndpointCandidate(
                port=svc_http_ports[0],
                path="/metrics",
                scheme="http",
                method="service-target-port",
            )
        ], None

    for pool in inference_pools:
        pool_ns = str(_meta(pool).get("namespace") or "")
        if pool_ns != pod_ns:
            continue
        pool_spec = pool.get("spec") or {}
        if not _selector_matches(pool_spec.get("selector"), pod_labels):
            continue
        tport = pool_spec.get("targetPortNumber")
        if not isinstance(tport, int):
            target_ports = pool_spec.get("targetPorts") or []
            if (
                isinstance(target_ports, list)
                and target_ports
                and isinstance(target_ports[0], dict)
            ):
                tport = target_ports[0].get("number")
        resolved = _resolve_port_ref(tport, pod_ports)
        if resolved is not None:
            return [
                _EndpointCandidate(
                    port=resolved,
                    path="/metrics",
                    scheme="http",
                    method="inference-pool-port",
                )
            ], None

    # Tier 6: Pod containerPorts fallback (single TCP port or HTTP-named / common serving port).
    tcp_ports = [(pname, cport) for pname, cport, proto in pod_ports if proto == "TCP"]
    http_named = [cport for pname, cport in tcp_ports if pname in _HTTP_PORT_NAMES]
    if http_named:
        return [
            _EndpointCandidate(
                port=http_named[0],
                path="/metrics",
                scheme="http",
                method="container-port",
            )
        ], None
    non_grpc = [
        (pname, cport)
        for pname, cport in tcp_ports
        if not _is_non_http_port_name(pname)
    ]
    if len(non_grpc) == 1:
        return [
            _EndpointCandidate(
                port=non_grpc[0][1],
                path="/metrics",
                scheme="http",
                method="container-port",
            )
        ], None
    common = [cport for _, cport in non_grpc if cport in _COMMON_SERVING_PORTS]
    if common:
        return [
            _EndpointCandidate(
                port=common[0],
                path="/metrics",
                scheme="http",
                method="container-port",
            )
        ], None

    # Tier 7: Container args `--port` or caller-provided default_port.
    arg_port = _extract_port_from_container_args(pod)
    if arg_port is not None:
        return [
            _EndpointCandidate(
                port=arg_port,
                path="/metrics",
                scheme="http",
                method="container-arg-port",
            )
        ], None
    if default_port is not None and 1 <= default_port <= 65535:
        return [
            _EndpointCandidate(
                port=default_port,
                path="/metrics",
                scheme="http",
                method="default-port",
            )
        ], None

    return [], "no_metrics_port"


def _resolve_service_monitor_port(
    ep: Mapping[str, Any],
    svc_ports: Sequence[Any],
    pod_ports: Sequence[tuple[str, int, str]],
) -> int | None:
    if ep.get("targetPort") is not None:
        return _resolve_port_ref(ep.get("targetPort"), pod_ports)
    ep_port = ep.get("port")
    if ep_port is None:
        return None
    for sp in svc_ports:
        if not isinstance(sp, dict):
            continue
        if isinstance(ep_port, str) and str(sp.get("name") or "") == ep_port:
            return _resolve_port_ref(sp.get("targetPort") or sp.get("port"), pod_ports)
        if isinstance(ep_port, int) and sp.get("port") == ep_port:
            return _resolve_port_ref(sp.get("targetPort") or sp.get("port"), pod_ports)
    return _resolve_port_ref(ep_port, pod_ports)


def _dedup_candidates(
    candidates: Sequence[_EndpointCandidate],
) -> list[_EndpointCandidate]:
    seen: set[tuple[int, str, str]] = set()
    out: list[_EndpointCandidate] = []
    for cand in candidates:
        key = (cand.port, cand.path, cand.scheme)
        if key not in seen:
            seen.add(key)
            out.append(cand)
    return out


def _is_gke_node(node: Mapping[str, Any]) -> bool:
    provider_id = str((node.get("spec") or {}).get("providerID") or "")
    if provider_id.startswith("gce://"):
        return True
    kubelet_ver = str(
        ((node.get("status") or {}).get("nodeInfo") or {}).get("kubeletVersion") or ""
    )
    if "-gke." in kubelet_ver:
        return True
    node_labels = _labels(node)
    return any(k.startswith("cloud.google.com/gke-") for k in node_labels)


def _parse_gce_provider_id(node: Mapping[str, Any]) -> tuple[str | None, str | None]:
    provider_id = str((node.get("spec") or {}).get("providerID") or "")
    match = _GCE_PROVIDER_RE.match(provider_id)
    if match:
        return match.group(1), match.group(2)
    zone = _labels(node).get("topology.kubernetes.io/zone")
    return None, zone


def _detect_accelerator_kind_and_model(
    nodes: Sequence[Mapping[str, Any]],
    pods: Sequence[Mapping[str, Any]],
) -> tuple[str, tuple[str, ...]]:
    has_gpu = False
    has_tpu = False
    models: set[str] = set()

    for node in nodes:
        nlabels = _labels(node)
        if nlabels.get("cloud.google.com/gke-tpu-accelerator"):
            has_tpu = True
            models.add(nlabels["cloud.google.com/gke-tpu-accelerator"])
        if nlabels.get("cloud.google.com/gke-tpu-topology"):
            has_tpu = True
        if nlabels.get("cloud.google.com/gke-accelerator"):
            has_gpu = True
            models.add(nlabels["cloud.google.com/gke-accelerator"])
        capacity = (node.get("status") or {}).get("capacity") or {}
        if isinstance(capacity, dict):
            if capacity.get("google.com/tpu") not in (None, "0", 0):
                has_tpu = True
            if capacity.get("nvidia.com/gpu") not in (None, "0", 0):
                has_gpu = True

    for pod in pods:
        for container in (pod.get("spec") or {}).get("containers") or []:
            if not isinstance(container, dict):
                continue
            res = container.get("resources") or {}
            for section in ("limits", "requests"):
                bucket = res.get(section) or {}
                if isinstance(bucket, dict):
                    if bucket.get("google.com/tpu") not in (None, "0", 0):
                        has_tpu = True
                    if bucket.get("nvidia.com/gpu") not in (None, "0", 0):
                        has_gpu = True

    if has_tpu and not has_gpu:
        kind = "tpu"
    elif has_gpu and not has_tpu:
        kind = "gpu"
    elif has_gpu and has_tpu:
        kind = "mixed"
    else:
        kind = "unknown"
    return kind, tuple(sorted(models))


def detect_gke_hardware_hints(
    active_pods: Sequence[dict[str, Any]],
    all_objects: Sequence[dict[str, Any]],
    *,
    salt: str | None = None,
) -> list[HardwareProviderHint]:
    """Detect GKE hosting Nodes for active Pods and emit a GMP hardware hint."""
    hosted_node_names = {
        str((pod.get("spec") or {}).get("nodeName") or "")
        for pod in active_pods
        if (pod.get("spec") or {}).get("nodeName")
    }
    nodes_by_name = {
        str(_meta(obj).get("name") or ""): obj
        for obj in all_objects
        if obj.get("kind") == "Node" and _meta(obj).get("name")
    }
    hosting_nodes = [
        nodes_by_name[name]
        for name in sorted(hosted_node_names)
        if name in nodes_by_name and _is_gke_node(nodes_by_name[name])
    ]
    if not hosting_nodes:
        return []

    project_id: str | None = None
    location: str | None = None
    for node in hosting_nodes:
        pid, loc = _parse_gce_provider_id(node)
        if project_id is None and pid:
            project_id = pid
        if location is None and loc:
            location = loc

    gke_node_names = {str(_meta(n).get("name") or "") for n in hosting_nodes}
    gke_pods = [
        p
        for p in active_pods
        if str((p.get("spec") or {}).get("nodeName") or "") in gke_node_names
    ]
    accel_kind, accel_models = _detect_accelerator_kind_and_model(
        hosting_nodes, gke_pods
    )

    node_targets: list[ResolvedScrapeTarget] = []
    for node in hosting_nodes:
        nkey = object_key(node)
        nref = object_reference(node)
        nname = str(_meta(node).get("name") or "")
        node_targets.append(
            ResolvedScrapeTarget(
                target_id=_opaque_target_id("node", nkey, salt),
                object_key=nkey,
                object_ref=nref,
                collector="google-managed-prometheus",
                source="stack-record",
                endpoint=None,
                discovery_method="gke-gmp",
                default_labels={"node": nname} if nname else {},
            )
        )

    return [
        HardwareProviderHint(
            provider="gke-gmp",
            accelerator_kind=accel_kind,
            accelerator_models=accel_models,
            project_id=project_id,
            location=location,
            nodes=tuple(object_reference(n) for n in hosting_nodes),
            pods=tuple(object_reference(p) for p in gke_pods),
            node_targets=tuple(node_targets),
        )
    ]


def _as_object_list(
    objs: Sequence[dict[str, Any]] | Mapping[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if objs is None:
        return []
    if isinstance(objs, Mapping):
        return [o for o in objs.values() if isinstance(o, dict)]
    return [o for o in objs if isinstance(o, dict)]


def resolve_targets_from_objects(
    active_objects: Sequence[dict[str, Any]] | Mapping[str, dict[str, Any]],
    *,
    selected_objects: Sequence[dict[str, Any]]
    | Mapping[str, dict[str, Any]]
    | None = None,
    stale_objects: Sequence[dict[str, Any]]
    | Mapping[str, dict[str, Any]]
    | None = None,
    salt: str | None = None,
    default_port: int | None = None,
) -> DiscoveryPlan:
    """Resolve direct `/metrics` scrape targets, stale signals, and hardware hints."""
    active_list = _as_object_list(active_objects)
    selected_list = (
        _as_object_list(selected_objects)
        if selected_objects is not None
        else active_list
    )
    stale_list = _as_object_list(stale_objects)

    # Index supporting objects from selected_list + active_list (deduped by object_key).
    combined_by_key: dict[str, dict[str, Any]] = {}
    for obj in selected_list:
        combined_by_key[object_key(obj)] = obj
    for obj in active_list:
        combined_by_key[object_key(obj)] = obj
    all_objs = list(combined_by_key.values())

    pod_monitors = [o for o in all_objs if o.get("kind") == "PodMonitor"]
    pod_monitorings = [o for o in all_objs if o.get("kind") == "PodMonitoring"]
    service_monitors = [o for o in all_objs if o.get("kind") == "ServiceMonitor"]
    services = [o for o in all_objs if o.get("kind") == "Service"]
    endpointslices = [o for o in all_objs if o.get("kind") == "EndpointSlice"]
    inference_pools = [o for o in all_objs if o.get("kind") == "InferencePool"]

    active_pods = sorted(
        [o for o in active_list if o.get("kind") == "Pod"],
        key=lambda o: (
            str(_meta(o).get("namespace") or ""),
            str(_meta(o).get("name") or ""),
            str(_meta(o).get("uid") or ""),
        ),
    )

    direct_targets: list[ResolvedScrapeTarget] = []
    unresolved_pods: list[UnresolvedPod] = []

    for pod in active_pods:
        pkey = object_key(pod)
        pref = object_reference(pod)
        status = pod.get("status") or {}
        phase = str(status.get("phase") or "")
        if _meta(pod).get("deletionTimestamp") or phase in ("Succeeded", "Failed"):
            unresolved_pods.append(
                UnresolvedPod(
                    object_key=pkey, object_ref=pref, reason="pod_not_running"
                )
            )
            continue

        candidates, skip_reason = _resolve_pod_endpoints(
            pod,
            pod_monitors=pod_monitors,
            pod_monitorings=pod_monitorings,
            service_monitors=service_monitors,
            services=services,
            endpointslices=endpointslices,
            inference_pools=inference_pools,
            default_port=default_port,
        )
        if not candidates:
            unresolved_pods.append(
                UnresolvedPod(
                    object_key=pkey,
                    object_ref=pref,
                    reason=skip_reason or "no_metrics_port",
                )
            )
            continue

        pod_ip = str(status.get("podIP") or "").strip()
        if not pod_ip:
            unresolved_pods.append(
                UnresolvedPod(object_key=pkey, object_ref=pref, reason="no_pod_ip")
            )
            continue

        pod_name = str(_meta(pod).get("name") or "")
        pod_ns = str(_meta(pod).get("namespace") or "")
        node_name = str((pod.get("spec") or {}).get("nodeName") or "")

        for cand in candidates:
            host_port = _format_host_port(pod_ip, cand.port)
            endpoint = f"{cand.scheme}://{host_port}{cand.path}"
            tid = _opaque_target_id("pod", f"{pkey}:{cand.port}:{cand.path}", salt)
            default_labels: dict[str, str] = {"instance": host_port}
            if pod_name:
                default_labels["pod"] = pod_name
            if pod_ns:
                default_labels["namespace"] = pod_ns
            if node_name:
                default_labels["node"] = node_name
            direct_targets.append(
                ResolvedScrapeTarget(
                    target_id=tid,
                    object_key=pkey,
                    object_ref=pref,
                    collector="direct-scrape",
                    source="stack-record",
                    endpoint=endpoint,
                    scheme=cand.scheme,
                    port=cand.port,
                    path=cand.path,
                    discovery_method=cand.method,
                    interval_seconds=cand.interval_seconds,
                    default_labels=default_labels,
                )
            )

    stale_refs: list[StaleTargetRef] = []
    for stale_obj in stale_list:
        if stale_obj.get("kind") != "Pod":
            continue
        skey = object_key(stale_obj)
        sref = object_reference(stale_obj)
        cands, _ = _resolve_pod_endpoints(
            stale_obj,
            pod_monitors=pod_monitors,
            pod_monitorings=pod_monitorings,
            service_monitors=service_monitors,
            services=services,
            endpointslices=endpointslices,
            inference_pools=inference_pools,
            default_port=default_port,
        )
        tids = tuple(
            _opaque_target_id("pod", f"{skey}:{c.port}:{c.path}", salt) for c in cands
        )
        stale_refs.append(
            StaleTargetRef(
                object_key=skey,
                object_ref=sref,
                reason=_infer_stale_reason(stale_obj, in_active_graph=False),
                target_ids=tids,
            )
        )

    hw_hints = detect_gke_hardware_hints(active_pods, all_objs, salt=salt)
    return DiscoveryPlan(
        direct_targets=tuple(direct_targets),
        stale_targets=tuple(stale_refs),
        hardware_hints=tuple(hw_hints),
        unresolved_pods=tuple(unresolved_pods),
    )


def resolve_targets_from_snapshot(
    update: Any,
    *,
    salt: str | None = None,
    default_port: int | None = None,
) -> DiscoveryPlan:
    """Resolve targets directly from a ``stack_record.collector.api.SnapshotUpdate``."""
    return resolve_targets_from_objects(
        active_objects=update.active_objects,
        selected_objects=update.selected_objects,
        stale_objects=update.stale_objects,
        salt=salt,
        default_port=default_port,
    )


def resolve_targets_from_stack_record(
    record: StackRecord,
    *,
    salt: str | None = None,
    default_port: int | None = None,
) -> DiscoveryPlan:
    """Resolve targets offline from an unscrubbed ``StackRecord``'s latest observation."""
    objects = record.objects_at()
    return resolve_targets_from_objects(
        active_objects=objects,
        selected_objects=objects,
        salt=salt,
        default_port=default_port,
    )

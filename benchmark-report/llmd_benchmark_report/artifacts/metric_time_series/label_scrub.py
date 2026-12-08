"""Prometheus label and target co-scrubber aligned with StackRecord pseudonym domains.

Every Kubernetes object reference (``pod``, ``namespace``, ``node``, ``service``) is
pseudonymized through the exact same :class:`IdentityMap` and per-run HMAC key that
``StackRecord.anonymize()`` uses, so cross-artifact joins survive scrubbing without
leaking raw cluster names. Under the ``secrets-only`` profile, only credentials and
secret patterns are stripped while pod/namespace/node labels remain readable.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..scrub import (
    IdentityMap,
    PolicyScrubber,
    ScrubPolicy,
    alias_marker,
    pseudonymize,
    withheld_key,
    withheld_token,
)

DEFAULT_LABEL_POLICY_PATH = (
    Path(__file__).parent / "policies" / "default_label_scrub_policy.yaml"
)
_HOST_PORT_RE = re.compile(r"^(?P<host>[^:\[\]]+|\[[^\]]+\]):(?P<port>\d+)$")


@dataclass(frozen=True)
class LabelScrubPolicy:
    """Data-driven policy for scrubbing Prometheus metric labels."""

    policy_version: str
    pod_name_labels: frozenset[str]
    namespace_labels: frozenset[str]
    node_name_labels: frozenset[str]
    service_name_labels: frozenset[str]
    endpoint_labels: frozenset[str]
    allowed_public_labels: frozenset[str]
    withheld_identity_labels: frozenset[str]
    digest: str

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        raw_bytes: bytes | None = None,
    ) -> LabelScrubPolicy:
        known = {
            "policy_version",
            "pod_name_labels",
            "namespace_labels",
            "node_name_labels",
            "service_name_labels",
            "endpoint_labels",
            "allowed_public_labels",
            "withheld_identity_labels",
        }
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"unknown label scrub policy keys: {', '.join(unknown)}")
        digest_src = (
            raw_bytes
            if raw_bytes is not None
            else yaml.safe_dump(raw, sort_keys=True).encode("utf-8")
        )
        return cls(
            policy_version=str(raw.get("policy_version") or "unversioned"),
            pod_name_labels=frozenset(
                str(x) for x in (raw.get("pod_name_labels") or [])
            ),
            namespace_labels=frozenset(
                str(x) for x in (raw.get("namespace_labels") or [])
            ),
            node_name_labels=frozenset(
                str(x) for x in (raw.get("node_name_labels") or [])
            ),
            service_name_labels=frozenset(
                str(x) for x in (raw.get("service_name_labels") or [])
            ),
            endpoint_labels=frozenset(
                str(x) for x in (raw.get("endpoint_labels") or [])
            ),
            allowed_public_labels=frozenset(
                str(x) for x in (raw.get("allowed_public_labels") or [])
            ),
            withheld_identity_labels=frozenset(
                str(x) for x in (raw.get("withheld_identity_labels") or [])
            ),
            digest="sha256:" + hashlib.sha256(digest_src).hexdigest(),
        )

    @classmethod
    def load(cls, path: Path | str | None = None) -> LabelScrubPolicy:
        target = Path(path) if path is not None else DEFAULT_LABEL_POLICY_PATH
        raw_bytes = target.read_bytes()
        return cls.from_dict(yaml.safe_load(raw_bytes) or {}, raw_bytes=raw_bytes)


def scrub_object_reference(
    ref: dict[str, Any] | None,
    identity_map: IdentityMap,
    salt: str,
    *,
    secrets_only: bool = False,
) -> dict[str, Any] | None:
    """Scrub a core/v1 ObjectReference identically to ``StackRecord``."""
    if not isinstance(ref, dict):
        return None
    if secrets_only:
        return dict(ref)
    kind = str(ref.get("kind") or "")
    out: dict[str, Any] = {}
    for key in ("apiVersion", "kind"):
        if ref.get(key):
            out[key] = str(ref[key])
    if ref.get("namespace"):
        out["namespace"] = identity_map.pseudonymize_namespace(str(ref["namespace"]))
    if ref.get("name"):
        out["name"] = identity_map.pseudonymize_resource(kind, str(ref["name"]))
    if ref.get("uid"):
        out["uid"] = pseudonymize("uid", str(ref["uid"]), salt)
    return out


def scrub_endpoint_value(
    value: str,
    *,
    scrubber: PolicyScrubber,
    identity_map: IdentityMap,
    salt: str,
) -> str:
    """Scrub an ``instance`` label like ``10.0.1.5:8000`` or ``node-1:9400``, keeping port."""
    if scrubber.is_secrets_only:
        return scrubber.scrub_string(value)
    m = _HOST_PORT_RE.match(value.strip())
    if m:
        host = m.group("host")
        port = m.group("port")
        scrubbed_host = scrubber.scrub_string(host, identity_map=identity_map)
        if scrubbed_host == host:
            scrubbed_host = pseudonymize("host", host, salt)
        return f"{scrubbed_host}:{port}"
    scrubbed = scrubber.scrub_string(value, identity_map=identity_map)
    if scrubbed == value:
        return alias_marker("<REDACTED_IDENTITY>", value, salt)
    return scrubbed


def scrub_prometheus_labels(
    labels: dict[str, str],
    *,
    scrubber: PolicyScrubber,
    label_policy: LabelScrubPolicy,
    identity_map: IdentityMap,
    salt: str,
) -> dict[str, str]:
    """Scrub a Prometheus label map, aligning K8s object labels with StackRecord aliases."""
    if scrubber.is_secrets_only:
        out_internal: dict[str, str] = {}
        for key, raw_val in labels.items():
            val = str(raw_val)
            if scrubber.is_secret_key(key):
                out_internal[key] = "<REDACTED_SECRET>"
            else:
                out_internal[key] = scrubber.scrub_string(val)
        return out_internal

    out: dict[str, str] = {}
    for key, raw_val in labels.items():
        val = str(raw_val)
        if scrubber.is_secret_key(key):
            out[key] = "<REDACTED_SECRET>"
        elif key in label_policy.pod_name_labels:
            out[key] = identity_map.pseudonymize_resource("Pod", val)
        elif key in label_policy.namespace_labels:
            out[key] = identity_map.pseudonymize_namespace(val)
        elif key in label_policy.node_name_labels:
            out[key] = identity_map.pseudonymize_resource("Node", val)
        elif key in label_policy.service_name_labels:
            out[key] = identity_map.pseudonymize_resource("Service", val)
        elif key in label_policy.endpoint_labels:
            out[key] = scrub_endpoint_value(
                val, scrubber=scrubber, identity_map=identity_map, salt=salt
            )
        elif key in label_policy.withheld_identity_labels:
            out_key = (
                withheld_key(key, salt) if scrubber.scrub_string(key) != key else key
            )
            out[out_key] = withheld_token(val, salt, scope=("prom_label", key))
        elif key in label_policy.allowed_public_labels:
            out[key] = scrubber.scrub_string(val, identity_map=identity_map)
        else:
            out_key = (
                key
                if scrubber._is_public_metadata_key(key)
                else withheld_key(key, salt)
            )
            out[out_key] = withheld_token(val, salt, scope=("prom_label", key))
    return out


def combined_policy_digest(
    scrub_policy: ScrubPolicy,
    label_policy: LabelScrubPolicy,
) -> str:
    """Single content digest covering both StackRecord's scrub policy and the label policy."""
    material = f"{scrub_policy.digest}+{label_policy.digest}".encode("utf-8")
    return "sha256:" + hashlib.sha256(material).hexdigest()

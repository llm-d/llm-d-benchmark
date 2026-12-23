"""Tests for automatic Kubernetes namespace discovery when namespaces=None."""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import patch

from llmd_benchmark_report.artifacts.stack_record.collector.api import (
    capture,
    capture_once,
    resolve_namespaces,
)
from llmd_benchmark_report.artifacts.stack_record.collector.k8s_client import (
    RawClusterSnapshot,
    resource_read,
    status_failure,
    status_success,
)

from .k8s_fixtures import h100_node, llmd_pd_objects


class _EntryPointReader:
    def __init__(
        self,
        entry_points: list[dict[str, Any]],
        entry_reads: list[dict[str, Any]],
        snapshot_factory: Any = None,
    ) -> None:
        self._entry_points = entry_points
        self._entry_reads = entry_reads
        self._snapshot_factory = snapshot_factory
        self.requested_namespaces: list[list[str]] = []

    def list_entry_points(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return list(self._entry_points), list(self._entry_reads)

    def snapshot(
        self, *, namespaces: list[str], label_selector: str | None = None
    ) -> RawClusterSnapshot:
        self.requested_namespaces.append(list(namespaces))
        if self._snapshot_factory is not None:
            return self._snapshot_factory(namespaces)
        return RawClusterSnapshot(
            observed_at=datetime.datetime(
                2026, 12, 10, 17, 0, tzinfo=datetime.timezone.utc
            ),
            cluster_id="cid-auto",
            server_version={
                "major": "1",
                "minor": "32",
                "gitVersion": "v1.32.2-gke.1297000",
            },
            nodes=[h100_node("node-a")],
            objects=llmd_pd_objects(),
        )


def test_resolve_namespaces_from_target_ref() -> None:
    reader = _EntryPointReader([], [])
    ns, reads = resolve_namespaces(
        reader, target_ref="InferencePool/serving-ns/qwen3-pool"
    )
    assert ns == ["serving-ns"]
    assert reads == []


def test_resolve_namespaces_from_k8s_service_dns_url() -> None:
    reader = _EntryPointReader([], [])
    ns, reads = resolve_namespaces(
        reader, target_url="http://vllm-svc.prod-ai.svc.cluster.local:8000/v1"
    )
    assert ns == ["prod-ai"]
    assert reads == []


def test_resolve_namespaces_from_gateway_and_cross_namespace_httproute() -> None:
    entry_objs = [
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "Gateway",
            "metadata": {"name": "inference-gw", "namespace": "gw-ns"},
            "spec": {
                "listeners": [
                    {"name": "https", "hostname": "llm.example.com", "port": 443}
                ]
            },
        },
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "HTTPRoute",
            "metadata": {"name": "qwen-route", "namespace": "gw-ns"},
            "spec": {
                "parentRefs": [{"name": "inference-gw", "namespace": "gw-ns"}],
                "hostnames": ["llm.example.com"],
                "rules": [
                    {
                        "backendRefs": [
                            {
                                "group": "inference.networking.x-k8s.io",
                                "kind": "InferencePool",
                                "name": "qwen3-pool",
                                "namespace": "serving-ns",
                            }
                        ]
                    }
                ],
            },
        },
    ]
    entry_reads = [
        resource_read("list", "services", status=status_success()),
        resource_read(
            "list",
            "gateways",
            group="gateway.networking.k8s.io",
            status=status_success(),
        ),
        resource_read(
            "list",
            "httproutes",
            group="gateway.networking.k8s.io",
            status=status_success(),
        ),
    ]
    reader = _EntryPointReader(entry_objs, entry_reads)
    ns, reads = resolve_namespaces(reader, target_url="https://llm.example.com/v1")
    assert ns == ["gw-ns", "serving-ns"]
    assert len(reads) == 3


def test_resolve_namespaces_falls_back_on_403_and_preserves_reads() -> None:
    forbidden_reads = [
        resource_read("list", "services", status=status_failure("Forbidden")),
        resource_read(
            "list",
            "gateways",
            group="gateway.networking.k8s.io",
            status=status_failure("Forbidden"),
        ),
        resource_read(
            "list",
            "httproutes",
            group="gateway.networking.k8s.io",
            status=status_failure("Forbidden"),
        ),
    ]
    reader = _EntryPointReader([], forbidden_reads)
    with patch(
        "llmd_benchmark_report.artifacts.stack_record.collector.api.default_namespace",
        return_value="tenant-ns",
    ):
        ns, reads = resolve_namespaces(reader, target_url="https://llm.example.com/v1")
    assert ns == ["tenant-ns"]
    assert len(reads) == 3
    assert all(r["status"]["reason"] == "Forbidden" for r in reads)


def test_capture_and_capture_once_accept_namespaces_none() -> None:
    reader = _EntryPointReader([], [])
    rec = capture_once(
        namespaces=None,
        target_ref="InferencePool/llm-d-prod/qwen3-pool",
        reader=reader,
        scrub=True,
    )
    assert reader.requested_namespaces == [["llm-d-prod"]]
    assert rec.kind == "stack-record"

    reader2 = _EntryPointReader([], [])
    with capture(
        namespaces=None,
        target_ref="InferencePool/llm-d-prod/qwen3-pool",
        reader=reader2,
        scrub=True,
    ) as session:
        assert session.namespaces == ["llm-d-prod"]
    assert session.record is not None
    assert reader2.requested_namespaces == [["llm-d-prod"], ["llm-d-prod"]]

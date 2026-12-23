# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Targeted PersistentVolume capture, selection, and public scrubbing tests."""

from __future__ import annotations

import json
from typing import Any

from llmd_benchmark_report.artifacts.scrub import (
    IdentityMap,
    PolicyScrubber,
    ScrubPolicy,
)
from llmd_benchmark_report.artifacts.stack_record import (
    RawClusterSnapshot,
    build_k8s_stack_record,
    discover_anchored_graph,
)
from llmd_benchmark_report.artifacts.stack_record.collector.k8s_client import (
    ApiServerReader,
    KubectlReader,
)

SERVER_VERSION = {
    "major": "1",
    "minor": "32",
    "gitVersion": "v1.32.2-gke.1297000",
    "platform": "linux/amd64",
}


def _pvc(name: str, namespace: str, volume_name: str | None) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "accessModes": ["ReadWriteMany"],
        "storageClassName": "",
        "resources": {"requests": {"storage": "18000Gi"}},
    }
    if volume_name is not None:
        spec["volumeName"] = volume_name
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": name, "namespace": namespace, "uid": f"uid-pvc-{name}"},
        "spec": spec,
    }


def _pv(name: str, claim_name: str, claim_ns: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {
            "name": name,
            "uid": f"uid-pv-{name}",
            "labels": {"team": "secret-team"},
        },
        "spec": {
            "capacity": {"storage": "18000Gi"},
            "accessModes": ["ReadWriteMany"],
            "volumeMode": "Filesystem",
            "persistentVolumeReclaimPolicy": "Retain",
            "storageClassName": "",
            "mountOptions": ["flock"],
            "claimRef": {
                "apiVersion": "v1",
                "kind": "PersistentVolumeClaim",
                "name": claim_name,
                "namespace": claim_ns,
                "uid": f"uid-pvc-{claim_name}",
            },
            "csi": {
                "driver": "lustre.csi.storage.gke.io",
                "fsType": "lustre",
                "volumeHandle": "projects/prod-secret-123/locations/us-central1-a/instances/kv-lustre/fs",
                "nodePublishSecretRef": {"name": "lustre-creds", "namespace": claim_ns},
                "volumeAttributes": {
                    "ip": "10.128.0.50",
                    "filesystem": "private-kv-fs",
                    "fsType": "lustre",
                    "mountOptions": "ro",
                    "storage.kubernetes.io/csiProvisionerIdentity": "999-lustre",
                },
            },
        },
        "status": {"phase": "Bound"},
    }


def _pod_with_pvc(name: str, namespace: str, pvc_name: str, app: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": f"uid-pod-{name}",
            "labels": {"app": app},
        },
        "spec": {
            "containers": [{"name": "srv", "image": "vllm/vllm-openai:v0.10.0"}],
            "volumes": [
                {"name": "kv", "persistentVolumeClaim": {"claimName": pvc_name}}
            ],
        },
    }


def _service(name: str, namespace: str, app: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": namespace, "uid": f"uid-svc-{name}"},
        "spec": {"selector": {"app": app}, "ports": [{"port": 8000}]},
    }


class _StubTransport:
    def __init__(self, responses: dict[str, tuple[int, dict[str, Any]]]) -> None:
        self._responses = responses
        self.paths: list[str] = []

    def get(self, path: str, *, accept: str = "application/json") -> tuple[int, bytes]:
        del accept
        self.paths.append(path)
        base = path.split("?", 1)[0]
        if base in self._responses:
            code, payload = self._responses[base]
            return code, json.dumps(payload).encode("utf-8")
        return 404, json.dumps(
            {
                "kind": "Status",
                "apiVersion": "v1",
                "status": "Failure",
                "reason": "NotFound",
            }
        ).encode("utf-8")

    def close(self) -> None:
        return None


def _api_discovery_doc() -> dict[str, Any]:
    return {
        "kind": "APIGroupDiscoveryList",
        "apiVersion": "apidiscovery.k8s.io/v2",
        "items": [
            {
                "metadata": {"name": ""},
                "versions": [
                    {
                        "version": "v1",
                        "resources": [
                            {
                                "resource": "pods",
                                "scope": "Namespaced",
                                "verbs": ["list", "get"],
                                "responseKind": {"kind": "Pod"},
                            },
                            {
                                "resource": "services",
                                "scope": "Namespaced",
                                "verbs": ["list", "get"],
                                "responseKind": {"kind": "Service"},
                            },
                            {
                                "resource": "persistentvolumeclaims",
                                "scope": "Namespaced",
                                "verbs": ["list", "get"],
                                "responseKind": {"kind": "PersistentVolumeClaim"},
                            },
                            {
                                "resource": "persistentvolumes",
                                "scope": "Cluster",
                                "verbs": ["list", "get"],
                                "responseKind": {"kind": "PersistentVolume"},
                            },
                            {
                                "resource": "nodes",
                                "scope": "Cluster",
                                "verbs": ["list", "get"],
                                "responseKind": {"kind": "Node"},
                            },
                        ],
                    }
                ],
            }
        ],
    }


def test_api_server_reader_fetches_only_referenced_pvs_and_selects_only_in_graph() -> (
    None
):
    ns = "serving"
    svc = _service("vllm", ns, "vllm")
    pod_a = _pod_with_pvc("vllm-0", ns, "pvc-a", "vllm")
    pod_b = _pod_with_pvc("other-0", ns, "pvc-b", "other")
    pvc_a = _pvc("pvc-a", ns, "pv-a")
    pvc_b = _pvc("pvc-b", ns, "pv-b")
    pvc_unbound = _pvc("pvc-pending", ns, None)
    pv_a = _pv("pv-a", "pvc-a", ns)
    pv_b = _pv("pv-b", "pvc-b", ns)

    transport = _StubTransport(
        {
            "/version": (200, SERVER_VERSION),
            "/api": (200, _api_discovery_doc()),
            "/apis": (
                200,
                {
                    "kind": "APIGroupDiscoveryList",
                    "apiVersion": "apidiscovery.k8s.io/v2",
                    "items": [],
                },
            ),
            "/api/v1/namespaces/kube-system": (200, {"metadata": {"uid": "cid-1"}}),
            "/api/v1/nodes": (200, {"items": []}),
            f"/api/v1/namespaces/{ns}/services": (200, {"items": [svc]}),
            f"/api/v1/namespaces/{ns}/pods": (200, {"items": [pod_a, pod_b]}),
            f"/api/v1/namespaces/{ns}/persistentvolumeclaims": (
                200,
                {"items": [pvc_a, pvc_b, pvc_unbound]},
            ),
            "/api/v1/persistentvolumes/pv-a": (200, pv_a),
            "/api/v1/persistentvolumes/pv-b": (200, pv_b),
        }
    )
    reader = ApiServerReader(transport_factory=lambda: transport, collect_events=False)
    snap = reader.snapshot(namespaces=[ns])

    # Targeted GETs only: never a cluster-wide `list` of persistentvolumes.
    assert not any(
        p.split("?", 1)[0] == "/api/v1/persistentvolumes" for p in transport.paths
    )
    assert "/api/v1/persistentvolumes/pv-a" in transport.paths
    assert "/api/v1/persistentvolumes/pv-b" in transport.paths
    assert sorted(o["metadata"]["name"] for o in (snap.persistent_volumes or [])) == [
        "pv-a",
        "pv-b",
    ]

    # Anchored record for `Service/serving/vllm` keeps only `pv-a`, not unrelated `pv-b`.
    rec = build_k8s_stack_record(snap, target_ref=f"Service/{ns}/vllm", scrub=False)
    objs = [ev["object"] for ev in rec.kubernetes.observations[0].events]  # type: ignore[union-attr]
    kept_pvs = [
        o["metadata"]["name"] for o in objs if o.get("kind") == "PersistentVolume"
    ]
    assert kept_pvs == ["pv-a"]
    assert rec.validate() == []


def test_api_server_reader_skips_pv_get_when_no_bound_pvcs_and_records_forbidden() -> (
    None
):
    ns = "empty"
    transport = _StubTransport(
        {
            "/version": (200, SERVER_VERSION),
            "/api": (200, _api_discovery_doc()),
            "/apis": (
                200,
                {
                    "kind": "APIGroupDiscoveryList",
                    "apiVersion": "apidiscovery.k8s.io/v2",
                    "items": [],
                },
            ),
            "/api/v1/namespaces/kube-system": (200, {"metadata": {"uid": "cid-2"}}),
            "/api/v1/nodes": (200, {"items": []}),
            f"/api/v1/namespaces/{ns}/services": (200, {"items": []}),
            f"/api/v1/namespaces/{ns}/pods": (200, {"items": []}),
            f"/api/v1/namespaces/{ns}/persistentvolumeclaims": (200, {"items": []}),
        }
    )
    snap = ApiServerReader(
        transport_factory=lambda: transport, collect_events=False
    ).snapshot(namespaces=[ns])
    assert snap.persistent_volumes == []
    assert not any("persistentvolumes" in p for p in transport.paths)

    # Bound PVC with 403 Forbidden on PV GET records the failure without raising.
    ns_denied = "denied"
    svc = _service("vllm", ns_denied, "vllm")
    pod = _pod_with_pvc("vllm-0", ns_denied, "pvc-x", "vllm")
    pvc = _pvc("pvc-x", ns_denied, "pv-secret-name")
    denied_transport = _StubTransport(
        {
            "/version": (200, SERVER_VERSION),
            "/api": (200, _api_discovery_doc()),
            "/apis": (
                200,
                {
                    "kind": "APIGroupDiscoveryList",
                    "apiVersion": "apidiscovery.k8s.io/v2",
                    "items": [],
                },
            ),
            "/api/v1/namespaces/kube-system": (200, {"metadata": {"uid": "cid-3"}}),
            "/api/v1/nodes": (200, {"items": []}),
            f"/api/v1/namespaces/{ns_denied}/services": (200, {"items": [svc]}),
            f"/api/v1/namespaces/{ns_denied}/pods": (200, {"items": [pod]}),
            f"/api/v1/namespaces/{ns_denied}/persistentvolumeclaims": (
                200,
                {"items": [pvc]},
            ),
            "/api/v1/persistentvolumes/pv-secret-name": (
                403,
                {
                    "kind": "Status",
                    "apiVersion": "v1",
                    "status": "Failure",
                    "reason": "Forbidden",
                    "code": 403,
                },
            ),
        }
    )
    snap_denied = ApiServerReader(
        transport_factory=lambda: denied_transport, collect_events=False
    ).snapshot(namespaces=[ns_denied])
    assert snap_denied.persistent_volumes == []
    rec = build_k8s_stack_record(
        snap_denied, target_ref=f"Service/{ns_denied}/vllm", scrub=True, salt="s"
    )
    pv_reads = [
        r
        for r in rec.kubernetes.observations[0].reads
        if (r.resourceAttributes or {}).get("resource") == "persistentvolumes"
    ]  # type: ignore[union-attr]
    assert len(pv_reads) == 1
    assert pv_reads[0].resourceAttributes["verb"] == "get"  # type: ignore[index]
    assert pv_reads[0].resourceAttributes["name"] != "pv-secret-name"  # type: ignore[index]
    assert pv_reads[0].status["reason"] == "Forbidden"  # type: ignore[index]


def test_kubectl_reader_fetches_only_referenced_pv() -> None:
    ns = "serving"
    svc = _service("vllm", ns, "vllm")
    pod = _pod_with_pvc("vllm-0", ns, "pvc-k", "vllm")
    pvc = _pvc("pvc-k", ns, "pv-k")
    pv = _pv("pv-k", "pvc-k", ns)
    calls: list[list[str]] = []

    class _FakeKubectlReader(KubectlReader):
        def _run(self, args: list[str]) -> tuple[int, str, str]:
            calls.append(list(args))
            if args == ["version", "-o", "json"]:
                return 0, json.dumps({"serverVersion": SERVER_VERSION}), ""
            if args[:1] == ["api-resources"]:
                return (
                    0,
                    "pods po v1 true Pod\npersistentvolumes pv v1 false PersistentVolume\n",
                    "",
                )
            if args == ["get", "namespace", "kube-system", "-o", "json"]:
                return 0, json.dumps({"metadata": {"uid": "cid-k"}}), ""
            if args[:2] == ["get", "services"]:
                return 0, json.dumps({"kind": "ServiceList", "items": [svc]}), ""
            if args[:2] == ["get", "pods"]:
                return 0, json.dumps({"kind": "PodList", "items": [pod]}), ""
            if args[:2] == ["get", "persistentvolumeclaims"]:
                return (
                    0,
                    json.dumps({"kind": "PersistentVolumeClaimList", "items": [pvc]}),
                    "",
                )
            if args == ["get", "persistentvolumes", "pv-k", "-o", "json"]:
                return 0, json.dumps(pv), ""
            return 0, json.dumps({"kind": "List", "items": []}), ""

    reader = _FakeKubectlReader(collect_events=False)
    snap = reader.snapshot(namespaces=[ns])
    assert ["get", "persistentvolumes", "pv-k", "-o", "json"] in calls
    assert ["get", "persistentvolumes", "-o", "json"] not in calls
    assert [o["metadata"]["name"] for o in (snap.persistent_volumes or [])] == ["pv-k"]


def test_discover_anchored_graph_and_public_scrubber_for_persistent_volume() -> None:
    ns = "team-serving"
    svc = _service("vllm", ns, "vllm")
    pod = _pod_with_pvc("vllm-0", ns, "kv-pvc", "vllm")
    pvc = _pvc("kv-pvc", ns, "pv-lustre-1")
    pv = _pv("pv-lustre-1", "kv-pvc", ns)
    pv["spec"]["nfs"] = {
        "server": "fileserver.internal.corp.net",
        "path": "/vol/team-a/weights",
        "readOnly": True,
    }
    pv["spec"]["gcePersistentDisk"] = {
        "pdName": "gke-mycluster-pvc-999",
        "fsType": "ext4",
    }
    pv["spec"]["awsElasticBlockStore"] = {
        "volumeID": "vol-0123456789abcdef0",
        "fsType": "ext4",
    }
    pv["spec"]["iscsi"] = {
        "targetPortal": "10.0.0.9:3260",
        "iqn": "iqn.2026-01.corp:secret-lun",
    }

    graph = discover_anchored_graph(
        [svc, pod, pvc, pv], target_ref=f"Service/{ns}/vllm"
    )
    assert any(o.get("kind") == "PersistentVolume" for o in graph.objects)

    scrubber = PolicyScrubber(ScrubPolicy.for_profile("public"))
    projected = scrubber.project_native_object(
        pv, salt="pv-salt", identity_map=IdentityMap("pv-salt")
    )
    assert projected is not None
    dumped = json.dumps(projected)

    # Storage shape stays readable.
    assert projected["spec"]["capacity"] == {"storage": "18000Gi"}
    assert projected["spec"]["csi"]["driver"] == "lustre.csi.storage.gke.io"
    assert projected["spec"]["csi"]["volumeAttributes"]["fsType"] == "lustre"
    assert projected["spec"]["csi"]["volumeAttributes"]["mountOptions"] == "ro"
    assert projected["spec"]["nfs"]["readOnly"] is True
    assert projected["spec"]["gcePersistentDisk"]["fsType"] == "ext4"

    # Backend identities, custom CSI attributes, NFS host/path, disk names, and unknown volume plugins are withheld.
    for secret in (
        "pv-lustre-1",
        "secret-team",
        "team-serving",
        "kv-pvc",
        "prod-secret-123",
        "kv-lustre",
        "lustre-creds",
        "10.128.0.50",
        "private-kv-fs",
        "999-lustre",
        "fileserver.internal.corp.net",
        "/vol/team-a/weights",
        "gke-mycluster-pvc-999",
        "vol-0123456789abcdef0",
        "secret-lun",
    ):
        assert secret not in dumped, f"leaked {secret!r} in {dumped}"

    # Secrets-only profile keeps operational PV attributes readable while still dropping Secret objects elsewhere.
    internal = PolicyScrubber(
        ScrubPolicy.for_profile("secrets-only")
    ).project_native_object(pv, salt="pv-salt")
    assert internal is not None
    assert internal["spec"]["csi"]["volumeAttributes"]["filesystem"] == "private-kv-fs"


def test_persistent_volume_carried_forward_when_snapshot_leaves_pvs_unread() -> None:
    ns = "serving"
    svc = _service("vllm", ns, "vllm")
    pod = _pod_with_pvc("vllm-0", ns, "pvc-1", "vllm")
    pvc = _pvc("pvc-1", ns, "pv-1")
    pv = _pv("pv-1", "pvc-1", ns)
    s0 = RawClusterSnapshot(
        cluster_id="cid",
        server_version=SERVER_VERSION,
        objects=[svc, pod, pvc],
        persistent_volumes=[pv],
    )
    s1 = RawClusterSnapshot(
        cluster_id="cid",
        server_version=SERVER_VERSION,
        objects=[svc, pod, pvc],
        persistent_volumes=None,
    )
    rec = build_k8s_stack_record([s0, s1], target_ref=f"Service/{ns}/vllm", scrub=False)
    assert rec.kubernetes.observations[1].events == []  # type: ignore[union-attr]

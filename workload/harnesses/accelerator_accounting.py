#!/usr/bin/env python3

# Copyright 2025 The llm-d Authors.
# Licensed under the Apache License, Version 2.0 (the "License");

"""Per-pod accelerator allocation samples for accelerator-hour accounting.

``collect_metrics.sh`` calls this once per collection tick with the serving
pods and the namespace's ResourceClaims. It appends one snapshot to
``accelerator_allocation_timeseries.json`` and annotates ``pod_startup_times.json``
with the scheduling and accelerator facts the benchmark report needs:

* ``scheduled_timestamp`` -- when the scheduler bound the pod to a node. This is
  the moment its accelerators start being billed, which is earlier than Ready while the
  weights load.
* ``accelerators`` / ``accelerator_source`` -- how many accelerators the pod holds and where the
  count came from. Accelerators are requested either as extended resources
  (``nvidia.com/gpu`` and friends) or, on clusters that use Dynamic Resource
  Allocation, through a ResourceClaim whose device count never appears in the
  pod spec. Counting only container requests reports zero accelerator-hours on DRA
  clusters.
* ``cold_start_seconds`` -- scheduled to Ready, i.e. the part of the accelerator-hour
  bill that served no request.

The snapshot keeps ``scheduled_accelerators`` and ``ready_accelerators`` separate so the report
can integrate allocated and ready accelerator-hours over a stage window and expose the
cold-start overhead between them.

Runs on the harness image's Python (3.12+), standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone

# Extended-resource names that reserve an accelerator for the pod. Kept in
# sync with ClusterResourceResolver.KNOWN_ACCELERATOR_RESOURCES.
ACCELERATOR_RESOURCE_KEYS = (
    "nvidia.com/gpu",
    "amd.com/gpu",
    "intel.com/gpu",
    "gpu.intel.com/i915",
    "gpu.intel.com/xe",
    "habana.ai/gaudi",
    "google.com/tpu",
)

# DRA device classes / drivers that are accelerators. A claim may also carry
# network or storage devices, which must not be billed as accelerator-hours.
ACCELERATOR_CLASS_RE = re.compile(
    r"(gpu|nvidia|amd|intel|tpu|habana|gaudi|accelerator)", re.IGNORECASE
)

TERMINAL_PHASES = ("Succeeded", "Failed")


def parse_timestamp(value: object) -> datetime | None:
    """Parse an RFC3339 timestamp into an aware UTC datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request_class_map(claim: dict) -> dict[str, set[str]]:
    """Map request names to the DeviceClasses a request may allocate from.

    ``deviceClassName`` lives under ``spec.devices.requests[]`` -- directly in
    ``resource.k8s.io/v1beta1``, under ``exactly.deviceClassName`` or one of
    the ``firstAvailable[].deviceClassName`` candidates in ``v1beta2``/``v1``
    -- never under ``status.allocation.devices.config``. ``firstAvailable``
    subrequests surface in allocation results as ``<request>/<index>``; both
    spellings (and the bare request name) map to the class names seen there.
    Requests with no class reference (inline ``deviceRequest`` constraints)
    simply stay unmapped; the allocation result's driver classifies those.
    """
    requests = ((claim.get("spec") or {}).get("devices") or {}).get("requests")
    out: dict[str, set[str]] = {}
    for request in requests if isinstance(requests, list) else []:
        if not isinstance(request, dict):
            continue
        name = request.get("name")
        if not name:
            continue
        exactly = request.get("exactly")
        if isinstance(exactly, dict) and exactly.get("deviceClassName"):
            out.setdefault(str(name), set()).add(str(exactly["deviceClassName"]))
        first = request.get("firstAvailable")
        if isinstance(first, list):
            for index, option in enumerate(first):
                if isinstance(option, dict) and option.get("deviceClassName"):
                    class_name = str(option["deviceClassName"])
                    # v1/v1beta2 subrequests carry their own name; allocation
                    # results reference "<request>/<subrequest.name>", not the
                    # index. Shapes without one fall back to the index.
                    subrequest = option.get("name", index)
                    out.setdefault(f"{name}/{subrequest}", set()).add(class_name)
                    out.setdefault(str(name), set()).add(class_name)
        if request.get("deviceClassName"):  # v1beta1 spelling
            out.setdefault(str(name), set()).add(str(request["deviceClassName"]))
    return out


def _result_is_accelerator(result: dict, class_map: dict[str, set[str]]) -> bool:
    """Classify one allocation result; only accelerator devices are billed.

    The requested DeviceClass is authoritative: a claim for a network device
    may still be allocated by a driver whose name contains "gpu". The class is
    resolved from the result's ``request`` name first and its ``driver``
    second -- never from ``pool``, which is the node name on some clusters.
    With neither class nor driver metadata the result is counted as-is: the
    usual single-purpose claim is an accelerator claim, and a zero count would
    hide it.
    """
    request = result.get("request")
    if request:
        request = str(request)
        classes = class_map.get(request) or class_map.get(
            request.rsplit("/", 1)[0], None
        )
        if classes:
            return any(ACCELERATOR_CLASS_RE.search(name) for name in classes)
    driver = result.get("driver")
    if driver:
        return bool(ACCELERATOR_CLASS_RE.search(str(driver)))
    return True


def claim_device_counts(claims: dict) -> dict[str, int]:
    """Map ResourceClaim name -> accelerator count from its allocation.

    Classification is per allocation result, so a claim mixing accelerators
    with network or storage devices only bills the accelerator entries.
    """
    counts: dict[str, int] = {}
    for item in claims.get("items") or []:
        name = (item.get("metadata") or {}).get("name")
        if not name:
            continue
        class_map = _request_class_map(item)
        devices = ((item.get("status") or {}).get("allocation") or {}).get(
            "devices"
        ) or {}
        results = devices.get("results")
        if not isinstance(results, list):
            results = []
        counts[str(name)] = sum(
            1
            for result in results
            if isinstance(result, dict) and _result_is_accelerator(result, class_map)
        )
    return counts


def pod_claim_names(pod: dict) -> list[str]:
    """Claim names the pod holds, deduplicated, in a stable order.

    A claim generated from a template is not written back into
    ``spec.resourceClaims``; the resolved name only appears in
    ``status.resourceClaimStatuses``. Both are checked.
    """
    names: list[str] = []
    status = pod.get("status") or {}
    for entry in status.get("resourceClaimStatuses") or []:
        name = entry.get("resourceClaimName")
        if name:
            names.append(str(name))
    spec = pod.get("spec") or {}
    for claim in spec.get("resourceClaims") or []:
        name = claim.get("resourceClaimName")
        if name:
            names.append(str(name))
    seen: set[str] = set()
    ordered = []
    for name in names:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def _quantity(value: object) -> int:
    """Parse a Kubernetes resource quantity that reserves a whole device."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(int(value), 0)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        try:
            return max(int(float(text)), 0)
        except ValueError:
            return 0
    return 0


def _containers_accelerator_count(containers: object) -> int:
    total = 0
    for container in containers if isinstance(containers, list) else []:
        if not isinstance(container, dict):
            continue
        resources = container.get("resources") or {}
        requests = resources.get("requests") or {}
        limits = resources.get("limits") or {}
        for key in ACCELERATOR_RESOURCE_KEYS:
            total += max(_quantity(requests.get(key)), _quantity(limits.get(key)))
    return total


def container_accelerator_count(pod: dict) -> int:
    """Accelerators requested as extended resources by the pod's containers.

    Extended resources must set limits equal to requests, so the two are maxed
    rather than summed; summing would double-count every ordinary accelerator pod.

    Regular initContainers run sequentially before the app containers start
    and terminate, so their demand does not stack on the app's -- effective
    pod demand is ``max(app + sidecar initContainers, regular initContainers)``
    where sidecar initContainers (``restartPolicy: Always``) keep running
    alongside the app.
    """
    spec = pod.get("spec") or {}
    app = _containers_accelerator_count(spec.get("containers"))
    sidecar_init = 0
    regular_init_peak = 0
    for container in spec.get("initContainers") or []:
        if not isinstance(container, dict):
            continue
        if (container.get("restartPolicy") or "") == "Always":
            sidecar_init += _containers_accelerator_count([container])
        else:
            regular_init_peak = max(
                regular_init_peak, _containers_accelerator_count([container])
            )
    return max(app + sidecar_init, regular_init_peak)


def pod_accelerator_count(
    pod: dict,
    claim_counts: dict[str, int],
    default_accelerators: int = 0,
    claim_names: list[str] | None = None,
) -> tuple[int, str]:
    """Return (accelerators, source) for a pod.

    Extended resources and DRA claims are summed; a pod uses one mechanism or
    the other. ``claim_names`` overrides :func:`pod_claim_names` so a snapshot
    can bill a claim shared by several pods only once. ``default_accelerators``
    is the escape hatch for stacks where neither is visible (for example a
    simulator that models accelerators as pods); it is only offered to serving
    pods -- see :func:`pod_is_serving`.
    """
    containers = container_accelerator_count(pod)
    if claim_names is None:
        claim_names = pod_claim_names(pod)
    dra = sum(claim_counts.get(name, 0) for name in claim_names)
    if containers and dra:
        return containers + dra, "container+dra"
    if dra:
        return dra, "dra"
    if containers:
        return containers, "container"
    if default_accelerators > 0:
        return default_accelerators, "default"
    return 0, "none"


def pod_is_serving(pod: dict) -> bool:
    """True when the pod belongs to a serving stack the harness measures.

    Only serving pods may draw on the ``LLMDBENCH_ACCELERATORS_PER_POD`` fallback
    and be added to ``pod_startup_times.json`` by this pass: applying either to
    every pod in a shared namespace would also bill routers, EPPs, and
    unrelated jobs as accelerator holders. Serving pods are identified the
    same way the rest of the collector discovers them: the
    ``llm-d.ai/inferenceServing=true`` label (modelservice, sim), the
    ``stood-up-via=standalone`` label, or an ``llm-d.ai/model`` label.
    """
    labels = (pod.get("metadata") or {}).get("labels") or {}
    if labels.get("llm-d.ai/inferenceServing") == "true":
        return True
    if labels.get("stood-up-via") == "standalone":
        return True
    return "llm-d.ai/model" in labels


def pod_is_ready(pod: dict) -> bool:
    for condition in (pod.get("status") or {}).get("conditions") or []:
        if condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False


def pod_scheduled_timestamp(pod: dict) -> str | None:
    """Timestamp of the PodScheduled=True transition, if the pod has one."""
    for condition in (pod.get("status") or {}).get("conditions") or []:
        if (
            condition.get("type") == "PodScheduled"
            and condition.get("status") == "True"
        ):
            return condition.get("lastTransitionTime") or None
    return None


def build_snapshot(
    pods: dict,
    claim_counts: dict[str, int],
    timestamp: str,
    default_accelerators: int = 0,
    collection_error: str = "",
    model_filter: str = "",
) -> dict:
    """One point-in-time accelerator allocation sample over the serving pods.

    ``model_filter`` narrows the sample to one model so a namespace that hosts
    several does not bill their accelerator-hours to this run's stage. A
    ResourceClaim referenced by several pods is billed once, to the first
    scheduled pod holding it.
    """
    entries = []
    labelled_models: set[str] = set()
    billed_claims: set[str] = set()
    for pod in pods.get("items") or []:
        metadata = pod.get("metadata") or {}
        name = metadata.get("name")
        if not name:
            continue
        labels = metadata.get("labels") or {}
        model = labels.get("llm-d.ai/model", labels.get("app", ""))
        if labels.get("llm-d.ai/model"):
            labelled_models.add(str(labels["llm-d.ai/model"]))
        status = pod.get("status") or {}
        phase = status.get("phase") or ""
        if phase in TERMINAL_PHASES:
            continue
        spec = pod.get("spec") or {}
        node = spec.get("nodeName") or ""
        # The explicit fallback is only offered to serving pods; a namespace
        # also holds routers, EPPs, and unrelated jobs that model no accelerators.
        fallback = default_accelerators if pod_is_serving(pod) else 0
        claim_names = pod_claim_names(pod)
        if node:
            # A claim shared by several pods reserves its devices once; bill
            # it to the first scheduled pod referencing it in this snapshot.
            claim_names = [c for c in claim_names if c not in billed_claims]
            billed_claims.update(pod_claim_names(pod))
        accelerators, source = pod_accelerator_count(
            pod, claim_counts, fallback, claim_names
        )
        entries.append(
            {
                "name": name,
                "model": model,
                "node": node,
                "phase": phase,
                "scheduled": bool(node),
                "ready": pod_is_ready(pod),
                "terminating": bool(metadata.get("deletionTimestamp")),
                "accelerators": accelerators,
                "accelerator_source": source,
            }
        )

    if model_filter:
        matching = [e for e in entries if e["model"] == model_filter]
        if matching:
            entries = matching
        elif labelled_models:
            # Every labelled pod belongs to another stack: the measured stack
            # is at zero replicas (scale-to-zero). Bill nothing rather than
            # another stack's accelerators.
            entries = []
        # No pod carries a llm-d.ai/model label (a standalone deployment):
        # keep everything; there is nothing to disambiguate.

    scheduled = sum(e["accelerators"] for e in entries if e["scheduled"])
    ready = sum(e["accelerators"] for e in entries if e["scheduled"] and e["ready"])
    snapshot = {
        "timestamp": timestamp,
        "pods": entries,
        "scheduled_accelerators": scheduled,
        "ready_accelerators": ready,
        "default_accelerators_per_pod": default_accelerators,
    }
    if collection_error:
        snapshot["collection_error"] = collection_error
    return snapshot


def _load_json(path: str, default: dict) -> dict:
    try:
        with open(path) as handle:
            loaded = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default
    return loaded if isinstance(loaded, dict) else default


def _save_json(path: str, data: dict) -> None:
    """Write JSON atomically so a SIGTERM mid-write cannot truncate the file."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    handle, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(handle, "w") as tmp_file:
            json.dump(data, tmp_file, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def append_snapshot(path: str, snapshot: dict) -> int:
    """Append to the time series and return the number of snapshots kept."""
    data = _load_json(path, {"snapshots": []})
    if not isinstance(data.get("snapshots"), list):
        data["snapshots"] = []
    data["snapshots"].append(snapshot)
    _save_json(path, data)
    return len(data["snapshots"])


def _startup_entry(pod: dict, snapshot_entry: dict) -> dict:
    metadata = pod.get("metadata") or {}
    labels = metadata.get("labels") or {}
    status = pod.get("status") or {}
    creation = parse_timestamp(metadata.get("creationTimestamp"))
    ready_ts = None
    for condition in status.get("conditions") or []:
        if condition.get("type") == "Ready" and condition.get("status") == "True":
            ready_ts = parse_timestamp(condition.get("lastTransitionTime"))
            break
    startup_seconds = None
    if creation and ready_ts:
        startup_seconds = round((ready_ts - creation).total_seconds(), 1)
    scheduled_ts = pod_scheduled_timestamp(pod)
    cold_start = None
    if scheduled_ts and ready_ts:
        scheduled = parse_timestamp(scheduled_ts)
        if scheduled:
            # Clamped: minor control-plane/kubelet clock skew must not
            # produce a negative value the schema (ge=0) rejects.
            cold_start = round(max((ready_ts - scheduled).total_seconds(), 0.0), 1)
    return {
        "name": metadata.get("name", ""),
        "node": (pod.get("spec") or {}).get("nodeName") or "",
        "model": labels.get("llm-d.ai/model", labels.get("app", "")),
        "role": labels.get("llm-d.ai/role", "unknown"),
        "creation_timestamp": metadata.get("creationTimestamp", ""),
        "ready_timestamp": format_timestamp(ready_ts) if ready_ts else None,
        "startup_seconds": startup_seconds,
        "scheduled_timestamp": scheduled_ts,
        "accelerators": snapshot_entry["accelerators"],
        "accelerator_source": snapshot_entry["accelerator_source"],
        "cold_start_seconds": cold_start,
    }


def enrich_startup_times(path: str, pods: dict, snapshot: dict) -> int:
    """Add scheduling and accelerator facts to pod_startup_times.json.

    The collector's earlier pass owns creation/Ready/startup_seconds; this only
    fills what it does not know. Only serving pods are handled -- routers,
    EPPs, and sidecars in a shared namespace must not skew the startup
    statistics. Entries are added when this pass runs first, or for a serving
    pod the other pass never saw, so the two writers cannot leave a gap. A
    ``node`` left empty while the pod was Pending is backfilled once the pod
    schedules.
    """
    data = _load_json(path, {"collected_at": "", "pods": []})
    if not isinstance(data.get("pods"), list):
        data["pods"] = []
    by_name = {p.get("name"): p for p in data["pods"] if p.get("name")}
    pod_by_name = {
        (pod.get("metadata") or {}).get("name"): pod for pod in pods.get("items") or []
    }
    added = 0
    updated = 0
    for entry in snapshot.get("pods") or []:
        name = entry["name"]
        pod = pod_by_name.get(name)
        if pod is None or not pod_is_serving(pod):
            continue
        target = by_name.get(name)
        if target is None:
            data["pods"].append(_startup_entry(pod, entry))
            added += 1
            continue
        changed = False
        node = (pod.get("spec") or {}).get("nodeName") or ""
        if node and not target.get("node"):
            # First seen while Pending: the node is known once the pod schedules.
            target["node"] = node
            changed = True
        if (
            entry["accelerators"]
            and target.get("accelerators") != entry["accelerators"]
        ):
            target["accelerators"] = entry["accelerators"]
            changed = True
        if target.get("accelerator_source") != entry["accelerator_source"]:
            target["accelerator_source"] = entry["accelerator_source"]
            changed = True
        scheduled = pod_scheduled_timestamp(pod)
        if scheduled and target.get("scheduled_timestamp") != scheduled:
            target["scheduled_timestamp"] = scheduled
            changed = True
        scheduled_dt = parse_timestamp(target.get("scheduled_timestamp"))
        ready_dt = parse_timestamp(target.get("ready_timestamp"))
        if scheduled_dt and ready_dt:
            # Clamped like _startup_entry(): clock skew must not produce a
            # negative value the schema (ge=0) rejects.
            cold_start = round(max((ready_dt - scheduled_dt).total_seconds(), 0.0), 1)
            if target.get("cold_start_seconds") != cold_start:
                target["cold_start_seconds"] = cold_start
                changed = True
        if changed:
            updated += 1
    data["collected_at"] = snapshot["timestamp"]
    _save_json(path, data)
    return added + updated


def _read_json_file(path: str, default: dict) -> dict:
    if not path or not os.path.exists(path):
        return default
    return _load_json(path, default)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="append one accelerator allocation sample")
    snap.add_argument("--pods", required=True, help="file with the pod list JSON")
    snap.add_argument("--claims", help="file with the ResourceClaim list JSON")
    snap.add_argument(
        "--out", required=True, help="accelerator_allocation_timeseries.json"
    )
    snap.add_argument("--startup", help="pod_startup_times.json to annotate")
    snap.add_argument("--timestamp", required=True, help="sample time, RFC3339 UTC")
    snap.add_argument(
        "--default-accelerators",
        type=int,
        default=int(os.environ.get("LLMDBENCH_ACCELERATORS_PER_POD", "0") or 0),
        help="accelerators per pod when the pod exposes none (0 = disabled)",
    )
    snap.add_argument("--collection-error", default="", help="why a lookup failed")
    snap.add_argument(
        "--claims-error",
        default="",
        help="why the ResourceClaim lookup failed (ignored when no pod uses claims)",
    )
    snap.add_argument(
        "--model-filter",
        default=os.environ.get("LLMDBENCH_HARNESS_STACK_NAME", ""),
        help="only sample pods of this llm-d.ai/model",
    )

    args = parser.parse_args(argv)

    pods = _read_json_file(args.pods, {"items": []})
    claims = _read_json_file(args.claims, {"items": []})
    claim_counts = claim_device_counts(claims)
    claims_error = args.claims_error
    if claims_error and not any(
        pod_claim_names(pod) for pod in pods.get("items") or []
    ):
        # No pod references a ResourceClaim: the cluster does not use DRA
        # (the API may not even exist), and pods still count via their
        # container requests. Only a failed lookup that could hide claimed
        # accelerators is a collection error.
        claims_error = ""
    collection_error = args.collection_error or claims_error
    snapshot = build_snapshot(
        pods,
        claim_counts,
        args.timestamp,
        max(args.default_accelerators, 0),
        collection_error,
        args.model_filter,
    )
    kept = append_snapshot(args.out, snapshot)
    annotated = 0
    if args.startup:
        annotated = enrich_startup_times(args.startup, pods, snapshot)

    print(
        "Accelerator allocation: %.0f scheduled, %.0f ready over %d pod(s); %d snapshot(s)%s"
        % (
            snapshot["scheduled_accelerators"],
            snapshot["ready_accelerators"],
            len(snapshot["pods"]),
            kept,
            ", %d startup entr(y/ies) annotated" % annotated if annotated else "",
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

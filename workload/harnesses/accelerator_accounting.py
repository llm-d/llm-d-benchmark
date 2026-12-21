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
from datetime import datetime, timezone

# Extended-resource names that reserve an accelerator for the pod.
ACCELERATOR_RESOURCE_KEYS = (
    "nvidia.com/gpu",
    "amd.com/gpu",
    "intel.com/gpu",
    "google.com/tpu",
)

# DRA device classes / drivers that are accelerators. A claim may also carry
# network or storage devices, which must not be billed as accelerator-hours.
ACCELERATOR_CLASS_RE = re.compile(
    r"(gpu|nvidia|amd|intel|tpu|accelerator)", re.IGNORECASE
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


def _claim_has_accelerator_class(allocation: dict) -> bool:
    """True when the allocation names an accelerator class or driver.

    With no class information at all the claim is counted as-is: the usual
    single-purpose claim is an accelerator claim, and a zero count would hide it.
    """
    devices = allocation.get("devices") or {}
    classes: list[str] = []
    for config in devices.get("config") or []:
        for request in config.get("requests") or []:
            name = request.get("deviceClassName")
            if name:
                classes.append(str(name))
    # The requested class is authoritative: a claim for a network device may
    # still be allocated by a driver whose name contains "gpu".
    if classes:
        return any(ACCELERATOR_CLASS_RE.search(name) for name in classes)
    results = devices.get("results")
    for result in results if isinstance(results, list) else []:
        for key in ("driver", "pool"):
            if result.get(key) and ACCELERATOR_CLASS_RE.search(str(result[key])):
                return True
    # No class information at all: the usual single-purpose claim is an accelerator claim,
    # and a zero count would hide it.
    return True


def claim_device_counts(claims: dict) -> dict[str, int]:
    """Map ResourceClaim name -> accelerator count from its allocation."""
    counts: dict[str, int] = {}
    for item in claims.get("items") or []:
        name = (item.get("metadata") or {}).get("name")
        if not name:
            continue
        allocation = (item.get("status") or {}).get("allocation") or {}
        devices = allocation.get("devices") or {}
        results = devices.get("results")
        if not isinstance(results, list):
            results = []
        counts[name] = len(results) if _claim_has_accelerator_class(allocation) else 0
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


def container_accelerator_count(pod: dict) -> int:
    """Accelerators requested as extended resources by the pod's containers.

    Extended resources must set limits equal to requests, so the two are maxed
    rather than summed; summing would double-count every ordinary accelerator pod.
    """
    total = 0
    spec = pod.get("spec") or {}
    for container in (spec.get("containers") or []) + (
        spec.get("initContainers") or []
    ):
        resources = container.get("resources") or {}
        requests = resources.get("requests") or {}
        limits = resources.get("limits") or {}
        for key in ACCELERATOR_RESOURCE_KEYS:
            total += max(_quantity(requests.get(key)), _quantity(limits.get(key)))
    return total


def pod_accelerator_count(
    pod: dict,
    claim_counts: dict[str, int],
    default_accelerators: int = 0,
) -> tuple[int, str]:
    """Return (accelerators, source) for a pod.

    Extended resources and DRA claims are summed; a pod uses one mechanism or
    the other. ``default_accelerators`` is the escape hatch for stacks where neither is
    visible (for example a simulator that models accelerators as pods); it is only
    offered to serving pods -- see :func:`pod_is_serving`.
    """
    containers = container_accelerator_count(pod)
    dra = sum(claim_counts.get(name, 0) for name in pod_claim_names(pod))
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

    Only serving pods may draw on the ``LLMDBENCH_ACCELERATORS_PER_POD`` fallback:
    applying it to every pod in a shared namespace would also bill routers,
    EPPs, and unrelated jobs as accelerator holders. Serving pods are identified the
    same way the rest of the collector discovers them: the
    ``llm-d.ai/inferenceServing=true`` label (modelservice, standalone, sim)
    or an ``llm-d.ai/model`` label.
    """
    labels = (pod.get("metadata") or {}).get("labels") or {}
    if labels.get("llm-d.ai/inferenceServing") == "true":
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
    several does not bill their accelerator-hours to this run's stage.
    """
    entries = []
    for pod in pods.get("items") or []:
        metadata = pod.get("metadata") or {}
        name = metadata.get("name")
        if not name:
            continue
        labels = metadata.get("labels") or {}
        model = labels.get("llm-d.ai/model", labels.get("app", ""))
        status = pod.get("status") or {}
        phase = status.get("phase") or ""
        if phase in TERMINAL_PHASES:
            continue
        spec = pod.get("spec") or {}
        node = spec.get("nodeName") or ""
        # The explicit fallback is only offered to serving pods; a namespace
        # also holds routers, EPPs, and unrelated jobs that model no accelerators.
        fallback = default_accelerators if pod_is_serving(pod) else 0
        accelerators, source = pod_accelerator_count(pod, claim_counts, fallback)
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
        # The filter is advisory: a stack whose pods carry no model label (for
        # example a standalone deployment) must still be accounted, so it only
        # narrows the sample when it matches at least one pod.
        filtered = [e for e in entries if e["model"] == model_filter]
        if filtered:
            entries = filtered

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
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as handle:
        json.dump(data, handle, indent=2)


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
            cold_start = round((ready_ts - scheduled).total_seconds(), 1)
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
    fills what it does not know. Entries are added when this pass runs first, or
    for a pod the other pass never saw, so the two writers cannot leave a gap.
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
        if pod is None:
            continue
        target = by_name.get(name)
        if target is None:
            data["pods"].append(_startup_entry(pod, entry))
            added += 1
            continue
        changed = False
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
            cold_start = round((ready_dt - scheduled_dt).total_seconds(), 1)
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
        "--model-filter",
        default=os.environ.get("LLMDBENCH_HARNESS_STACK_NAME", ""),
        help="only sample pods of this llm-d.ai/model",
    )

    args = parser.parse_args(argv)

    pods = _read_json_file(args.pods, {"items": []})
    claims = _read_json_file(args.claims, {"items": []})
    claim_counts = claim_device_counts(claims)
    snapshot = build_snapshot(
        pods,
        claim_counts,
        args.timestamp,
        max(args.default_accelerators, 0),
        args.collection_error,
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

#!/usr/bin/env python3

# Copyright 2025 The llm-d Authors.
# Licensed under the Apache License, Version 2.0 (the "License");

"""
Metrics processing script for llm-d-benchmark
Parses and aggregates Prometheus metrics and vLLM logs
"""

import os
import re
import json
import glob
from collections import defaultdict
import statistics

metrics_dir = os.environ.get("METRICS_DIR", "metrics")
raw_dir = os.path.join(metrics_dir, "raw")
processed_dir = os.path.join(metrics_dir, "processed")


def _load_time_series_metrics():
    """Load the configured metric names passed by the harness pod."""
    raw_value = os.environ.get("LLMDBENCH_TIME_SERIES_METRICS")
    if not raw_value:
        return None
    try:
        value = json.loads(raw_value)
    except json.JSONDecodeError:
        print("Warning: LLMDBENCH_TIME_SERIES_METRICS is not valid JSON")
        return None
    if not isinstance(value, list):
        print("Warning: LLMDBENCH_TIME_SERIES_METRICS must be a JSON list")
        return None
    return [name for name in value if isinstance(name, str) and name]


def _load_engine_type():
    """The serving engine collect_metrics.sh read from the scraped pods'
    llm-d.ai/engine-type label; vllm when it recorded none."""
    try:
        with open(os.path.join(raw_dir, "engine_type"), encoding="utf-8") as f:
            return f.read().strip().lower() or "vllm"
    except OSError:
        return "vllm"


ENGINE_TYPE = _load_engine_type()

# The engine's own names for vLLM serving metrics, by llm-d.ai/engine-type. A
# vllm: name in the configured or legacy metric lists is read under the
# engine's name; an engine without a table keeps the vllm: names.
ENGINE_METRIC_NAMES = {
    "sglang": {
        "vllm:num_requests_running": "sglang:num_running_reqs",
        "vllm:num_requests_waiting": "sglang:num_queue_reqs",
        "vllm:kv_cache_usage_perc": "sglang:token_usage",
    },
}


def _engine_names(names):
    """The metric names under the engine's own names, in order."""
    table = ENGINE_METRIC_NAMES.get(ENGINE_TYPE, {})
    return list(dict.fromkeys(table.get(name, name) for name in names))


TIME_SERIES_METRICS = _load_time_series_metrics()
if TIME_SERIES_METRICS is not None:
    TIME_SERIES_METRICS = _engine_names(TIME_SERIES_METRICS)
TIME_SERIES_METRIC_SET = (
    set(TIME_SERIES_METRICS) if TIME_SERIES_METRICS is not None else None
)

# Legacy aggregation defaults used when the script is run without a rendered
# monitoring.timeSeriesMetrics configuration.
LEGACY_AGGREGATE_METRICS = {
    "vllm:kv_cache_usage_perc",
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:num_preemptions_total",
    "vllm:prefix_cache_hit_rate",
    "vllm:external_prefix_cache_hit_rate",
    # EPP pool-level gauges (already aggregated by EPP across endpoints)
    "inference_pool_average_kv_cache_utilization",
    "inference_pool_average_queue_size",
    "inference_pool_average_running_requests",
    "inference_pool_ready_pods",
    # EPP flow-control metrics (KEDA saturation/queue scale triggers)
    "llm_d_epp_flow_control_pool_saturation",
    "llm_d_epp_flow_control_queue_size",
    "llm_d_epp_request_running",
    # EPP in-flight load and request counters (KEDA inflight and token-aware
    # triggers, the arrival rate of pending-aware scaling) and the engine's
    # finished-request counter
    "llm_d_epp_inflight_requests",
    "llm_d_epp_inflight_tokens",
    "llm_d_epp_request_total",
    "llm_d_epp_request_error_total",
    "vllm:request_success_total",
}
AGGREGATE_METRICS = (
    TIME_SERIES_METRIC_SET
    if TIME_SERIES_METRIC_SET is not None
    else set(_engine_names(LEGACY_AGGREGATE_METRICS))
)

# Metrics exported as several series per pod (per endpoint, stage, finish
# reason, ...), folded to one value per scrape the way their scaling queries
# read them. Must match _SERIES_AGGREGATION in the benchmark report's
# metrics_processor.py (this script runs without that package; a test keeps
# the two in sync).
SERIES_AGGREGATION = {
    "vllm:request_success_total": "sum",
    "llm_d_epp_inflight_requests": "sum",
    "llm_d_epp_inflight_tokens": "sum",
    "llm_d_epp_request_running": "sum",
    "llm_d_epp_flow_control_queue_size": "sum",
    "llm_d_epp_flow_control_pool_saturation": "max",
    "llm_d_epp_request_total": "sum",
    "llm_d_epp_request_error_total": "sum",
}

# Ratio metrics: (output_name, numerator_metric, denominator_metric)
RATIO_METRICS = [
    (
        "vllm:prefix_cache_hit_rate",
        "vllm:prefix_cache_hits_total",
        "vllm:prefix_cache_queries_total",
    ),
    (
        "vllm:external_prefix_cache_hit_rate",
        "vllm:external_prefix_cache_hits_total",
        "vllm:external_prefix_cache_queries_total",
    ),
]
RATIO_INPUT_METRICS = {
    metric_name
    for _, numerator_metric, denominator_metric in RATIO_METRICS
    for metric_name in (numerator_metric, denominator_metric)
}

# Metric name -> unit mapping
METRIC_UNITS = {
    # Cache metrics
    "vllm:kv_cache_usage_perc": "%",
    "vllm:gpu_cache_usage_perc": "%",
    "vllm:cpu_cache_usage_perc": "%",
    "vllm:prefix_cache_hits_total": "tokens",
    "vllm:prefix_cache_queries_total": "tokens",
    "vllm:external_prefix_cache_hits_total": "tokens",
    "vllm:external_prefix_cache_queries_total": "tokens",
    # Memory metrics
    "vllm:gpu_memory_usage_bytes": "bytes",
    "DCGM_FI_DEV_FB_USED": "bytes",
    "vllm:cpu_memory_usage_bytes": "bytes",
    "container_memory_usage_bytes": "bytes",
    # Compute metrics
    "DCGM_FI_DEV_GPU_UTIL": "%",
    "container_cpu_usage_seconds_total": "seconds",
    # Performance metrics
    "DCGM_FI_DEV_POWER_USAGE": "watts",
    # NIXL KV transfer metrics
    "vllm:nixl_xfer_time_seconds_sum": "seconds",
    "vllm:nixl_xfer_time_seconds_count": "count",
    "vllm:nixl_bytes_transferred_sum": "bytes",
    "vllm:nixl_bytes_transferred_count": "count",
    # Preemption metrics
    "vllm:num_preemptions_total": "count",
    # Queue metrics
    "vllm:num_requests_running": "count",
    "vllm:num_requests_waiting": "count",
    "vllm:num_requests_swapped": "count",
    "sglang:num_running_reqs": "count",
    "sglang:num_queue_reqs": "count",
    "sglang:token_usage": "fraction",
    # Computed ratio metrics
    "vllm:prefix_cache_hit_rate": "%",
    "vllm:external_prefix_cache_hit_rate": "%",
    # EPP (inference scheduler) Prometheus metrics
    "inference_pool_average_kv_cache_utilization": "%",
    "inference_pool_average_queue_size": "count",
    "inference_pool_average_running_requests": "count",
    "inference_pool_ready_pods": "count",
    "llm_d_epp_flow_control_pool_saturation": "ratio",
    "llm_d_epp_flow_control_queue_size": "count",
    "llm_d_epp_request_running": "count",
    "llm_d_epp_inflight_requests": "count",
    "llm_d_epp_inflight_tokens": "tokens",
    "llm_d_epp_request_total": "count",
    "llm_d_epp_request_error_total": "count",
    "vllm:request_success_total": "count",
    "inference_extension_scheduler_e2e_duration_seconds_bucket": "seconds",
    "inference_extension_scheduler_e2e_duration_seconds_sum": "seconds",
    "inference_extension_scheduler_e2e_duration_seconds_count": "count",
    "inference_extension_plugin_duration_seconds_bucket": "seconds",
    "inference_extension_plugin_duration_seconds_sum": "seconds",
    "inference_extension_plugin_duration_seconds_count": "count",
    "inference_extension_request_duration_seconds_bucket": "seconds",
    "inference_extension_request_duration_seconds_sum": "seconds",
    "inference_extension_request_duration_seconds_count": "count",
    "inference_extension_request_ttft_duration_seconds_bucket": "seconds",
    "inference_extension_request_ttft_duration_seconds_sum": "seconds",
    "inference_extension_request_ttft_duration_seconds_count": "count",
    "inference_extension_input_tokens_bucket": "tokens",
    "inference_extension_output_tokens_bucket": "tokens",
    "inference_extension_normalized_time_per_output_token_bucket": "seconds",
    "inference_extension_prefix_indexer_hit_ratio_bucket": "ratio",
    "inference_extension_prefix_indexer_size": "count",
    "llm_d_inference_scheduler_pd_decision_total": "count",
    "llm_d_inference_scheduler_disagg_decision_total": "count",
}

# Byte-unit conversions applied during parsing
_BYTE_CONVERSIONS = {
    "container_memory_usage_bytes": (1024**3, "_bytes", "_gb"),
    "container_memory_working_set_bytes": (1024**3, "_bytes", "_gb"),
    "container_network_receive_bytes_total": (1024**2, "_bytes_total", "_mb_total"),
    "container_network_transmit_bytes_total": (1024**2, "_bytes_total", "_mb_total"),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_json(filepath):
    """Load a JSON file, returning {} if it doesn't exist."""
    if not os.path.exists(filepath):
        return {}
    with open(filepath, "r") as f:
        return json.load(f)


def _save_json(filepath, data):
    """Save data to a JSON file."""
    with open(filepath, "w") as f:
        json.dump(data, f, indent=2)


def percentile(sorted_values, p):
    """Calculate the p-th percentile from a sorted list using linear interpolation."""
    n = len(sorted_values)
    if n == 0:
        return None
    if n == 1:
        return sorted_values[0]
    k = (n - 1) * p / 100.0
    f = int(k)
    c = min(f + 1, n - 1)
    return sorted_values[f] + (k - f) * (sorted_values[c] - sorted_values[f])


def _compute_stats(values, unit=""):
    """Compute statistics dict from a list of numeric values."""
    sorted_vals = sorted(values)
    return {
        "mean": statistics.mean(values),
        "stddev": statistics.stdev(values) if len(values) > 1 else 0,
        "min": min(values),
        "p25": percentile(sorted_vals, 25),
        "p50": percentile(sorted_vals, 50),
        "p75": percentile(sorted_vals, 75),
        "p90": percentile(sorted_vals, 90),
        "p95": percentile(sorted_vals, 95),
        "p99": percentile(sorted_vals, 99),
        "max": max(values),
        "count": len(values),
        "unit": unit,
    }


def _report_stats(values, units):
    """_compute_stats for the files embedded in the benchmark report, whose
    v0.2 ``Statistics`` model requires ``units`` rather than ``unit``."""
    stats = _compute_stats(values)
    del stats["unit"]
    stats["units"] = units
    return stats


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_prometheus_metrics(file_path):
    """Parse Prometheus metrics from a file."""
    metrics = defaultdict(list)
    timestamp = None
    pod_name = None
    namespace = None

    with open(file_path, "r") as f:
        for line in f:
            line = line.strip()

            # Extract metadata
            if line.startswith("# Timestamp:"):
                timestamp = line.split(":", 1)[1].strip()
            elif line.startswith("# Pod:"):
                pod_name = line.split(":", 1)[1].strip()
            elif line.startswith("# Namespace:"):
                namespace = line.split(":", 1)[1].strip()

            # Skip comments and empty lines
            if line.startswith("#") or not line:
                continue

            match = re.match(
                r"([a-zA-Z_:][a-zA-Z0-9_:]*(?:\{[^}]*\})?) ([\d.eE+-]+)(?:\s+\d+)?",
                line,
            )
            if match:
                base_name = match.group(1).split("{")[0]
                value = float(match.group(2))

                # Apply byte-unit conversions
                if base_name in _BYTE_CONVERSIONS:
                    divisor, old_suffix, new_suffix = _BYTE_CONVERSIONS[base_name]
                    value = value / divisor
                    base_name = base_name.replace(old_suffix, new_suffix)

                metrics[base_name].append(value)

    # One file is one scrape: fold each multi-series metric to the one value
    # its scaling query reads, as the benchmark report does.
    for name, how in SERIES_AGGREGATION.items():
        if len(metrics.get(name, ())) > 1:
            metrics[name] = [max(metrics[name]) if how == "max" else sum(metrics[name])]

    return timestamp, pod_name, namespace, dict(metrics)


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate_metrics():
    """Aggregate metrics from all collected files."""
    pod_metrics = defaultdict(lambda: defaultdict(list))
    pod_metadata = {}

    all_files = glob.glob(os.path.join(raw_dir, "*_metrics.log"))

    if TIME_SERIES_METRICS is not None:
        _save_json(
            os.path.join(processed_dir, "time_series_metrics.json"),
            TIME_SERIES_METRICS,
        )

    if not all_files:
        print("Warning: No raw files found to process")
        print(f"Checked directory: {raw_dir}")
        results = {
            "_info": {
                "status": "no_data",
                "message": "No metrics collected - no raw files found",
                "raw_dir": raw_dir,
                "possible_reasons": [
                    "Metrics collection could not find any pods",
                    "kubectl/oc command may not have access to the cluster",
                    "Label selector may not match any pods",
                    "Namespace may be incorrect",
                ],
            }
        }
        _save_json(os.path.join(processed_dir, "metrics_summary.json"), results)
        print("Empty metrics summary saved")
        return results

    print(f"Processing {len(all_files)} files...")

    for file_path in all_files:
        timestamp, pod_name, namespace, metrics = parse_prometheus_metrics(file_path)

        if pod_name:
            if pod_name not in pod_metadata:
                pod_metadata[pod_name] = {"namespace": namespace, "files": []}
            pod_metadata[pod_name]["files"].append(os.path.basename(file_path))

            for metric_name, values in metrics.items():
                if (
                    TIME_SERIES_METRIC_SET is None
                    or metric_name in TIME_SERIES_METRIC_SET
                    or metric_name in RATIO_INPUT_METRICS
                ):
                    pod_metrics[pod_name][metric_name].extend(values)

    # Compute ratio metrics per-pod before aggregation
    for pod_name, metrics in pod_metrics.items():
        for ratio_name, num_metric, den_metric in RATIO_METRICS:
            if (
                TIME_SERIES_METRIC_SET is not None
                and ratio_name not in TIME_SERIES_METRIC_SET
            ):
                continue
            if num_metric in metrics and den_metric in metrics:
                num_vals = metrics[num_metric]
                den_vals = metrics[den_metric]
                ratio_vals = [
                    (num_vals[i] / den_vals[i] * 100) if den_vals[i] > 0 else 0.0
                    for i in range(min(len(num_vals), len(den_vals)))
                ]
                if ratio_vals:
                    metrics[ratio_name] = ratio_vals

    # Per-pod statistics
    results = {}
    for pod_name, metrics in pod_metrics.items():
        results[pod_name] = {
            "metadata": pod_metadata.get(pod_name, {}),
            "metrics": {
                name: _compute_stats(values, METRIC_UNITS.get(name, ""))
                for name, values in metrics.items()
                if values
                and (TIME_SERIES_METRIC_SET is None or name in TIME_SERIES_METRIC_SET)
            },
        }

    # Cluster-wide aggregated statistics
    aggregated_values = defaultdict(list)
    for metrics in pod_metrics.values():
        for name, values in metrics.items():
            if name in AGGREGATE_METRICS and values:
                aggregated_values[name].extend(values)

    if aggregated_values:
        results["_aggregated"] = {
            "metrics": {
                name: _compute_stats(values, METRIC_UNITS.get(name, ""))
                for name, values in aggregated_values.items()
            }
        }
        print(f"Aggregated {len(aggregated_values)} metrics across all pods")

    output_file = os.path.join(processed_dir, "metrics_summary.json")
    _save_json(output_file, results)
    print(f"Metrics summary saved to: {output_file}")
    print(f"Processed metrics from {len(results)} pods")
    return results


def aggregate_pod_startup_stats():
    """Compute aggregate statistics for pod startup times."""
    startup_file = os.path.join(processed_dir, "pod_startup_times.json")
    data = _load_json(startup_file)

    values = [
        p["startup_seconds"]
        for p in data.get("pods", [])
        if isinstance(p.get("startup_seconds"), (int, float))
    ]
    if not values:
        return

    data["aggregate"] = _report_stats(values, "s")
    _save_json(startup_file, data)
    print(
        f"Pod startup stats: {len(values)} pods, mean={data['aggregate']['mean']:.1f}s"
    )


def aggregate_requester_startup_stats():
    """Aggregate creation->Ready for runtime FMA requester pods.

    FMA requester pod goes Ready only when its bound vLLM is serving, so this is
    FMA's "Avg pod startup" (time to serving)."""
    startup_file = os.path.join(processed_dir, "pod_startup_times.json")
    data = _load_json(startup_file) or {}
    if not data.get("pods"):
        return
    ts_data = _load_json(os.path.join(processed_dir, "replica_status_timeseries.json"))
    snaps = (ts_data or {}).get("snapshots", [])
    run_start = snaps[0].get("timestamp") if snaps else None

    values = []
    for p in data.get("pods", []):
        if p.get("role") != "requester":
            continue
        s = p.get("startup_seconds")
        if not isinstance(s, (int, float)):
            continue
        ready = p.get("ready_timestamp")
        if run_start and ready and ready < run_start:
            continue  # standup requester -- ignore
        values.append(s)
    if not values:
        return

    data["requester_runtime_aggregate"] = _report_stats(values, "s")
    _save_json(startup_file, data)
    print(
        f"Requester run-time startup: {len(values)} pods, "
        f"mean={data['requester_runtime_aggregate']['mean']:.1f}s"
    )


def aggregate_replica_stats():
    """Compute aggregate statistics from replica status time series."""
    ts_data = _load_json(os.path.join(processed_dir, "replica_status_timeseries.json"))
    snapshots = ts_data.get("snapshots", [])
    if not snapshots:
        return

    ready_counts = [
        sum(c.get("ready_replicas", 0) for c in snap.get("controllers", []))
        for snap in snapshots
    ]

    status_file = os.path.join(processed_dir, "replica_status.json")
    status_data = _load_json(status_file)
    if status_data:
        status_data["aggregate_ready_replicas"] = _report_stats(ready_counts, "count")
        _save_json(status_file, status_data)

    print(
        f"Replica stats: {len(snapshots)} snapshots, "
        f"ready replicas min={min(ready_counts)} max={max(ready_counts)} "
        f"mean={statistics.mean(ready_counts):.1f}"
    )


if __name__ == "__main__":
    aggregate_metrics()
    aggregate_pod_startup_stats()
    aggregate_requester_startup_stats()
    aggregate_replica_stats()

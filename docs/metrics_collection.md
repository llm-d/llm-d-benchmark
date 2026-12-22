# Metrics Collection for Benchmarking

This document describes the metrics collection feature, which captures system and application metrics during benchmark runs.

## Overview

The metrics collection system automatically gathers performance and resource utilization metrics from deployed pods during benchmark execution. These metrics are integrated into the benchmark report, where [llm-d-prism](https://github.com/llm-d/llm-d-prism) can visualize them.

## Architecture

```
Harness Pod (in-cluster)
  |
  |-- collect_metrics.sh start     # continuous Prometheus scraping (every 15s)
  |     |-- collect_replica_status()       # one-time: Deployment/StatefulSet replica counts
  |     |-- collect_pod_startup_times()    # one-time: pod creation-to-Ready durations
  |     |-- collect_accelerator_allocation()        # repeated: accelerators held per pod, DRA-aware
  |     \-- collect_metrics_snapshot()     # repeated: curl /metrics from each vLLM pod
  |
  |-- collect_metrics.sh stop      # sends SIGTERM to collector process
  |-- collect_metrics.sh process   # delegates to process_metrics.py for aggregation
  |
  \-- Results directory:
        metrics/
          raw/                     # per-pod, per-snapshot .log files
            pods_for_accelerator_allocation.json   # last pod list used for accelerator accounting
            resourceclaims.json            # last ResourceClaim list (DRA clusters)
          processed/
            metrics_summary.json   # aggregated statistics per pod per metric
            replica_status.json    # desired vs ready vs available replicas
            replica_status_timeseries.json  # every replica snapshot, for the report
            pod_startup_times.json # creation-to-Ready and scheduled-to-Ready per pod
            accelerator_allocation_timeseries.json  # accelerators held per pod, every snapshot
```

### Data Flow

1. **Collection** (`collect_metrics.sh`): Discovers vLLM pods via label selectors, scrapes Prometheus `/metrics` endpoints every 15s via direct HTTP to pod IPs. Also collects one-time infrastructure snapshots (replica counts, startup times) and one accelerator-allocation sample per interval (see [Accelerator-Hour Accounting](#accelerator-hour-accounting-accelerator_allocation_timeseriesjson)).
2. **Processing** (`process_metrics.py`): Parses raw `.log` files, aggregates per-pod statistics (mean, stddev, min, max, p25/p50/p75/p90/p95/p99). Computes ratio metrics (e.g., prefix cache hit rate).
3. **Report Integration** (`metrics_processor.py`): Loads processed summaries and feeds them into the benchmark report under `results.observability`.

## Configuration

Metrics collection can be enabled via CLI (`llmdbenchmark run --monitoring`) or via scenario config. The CLI flag sets `metricsScrapeEnabled: true` at runtime, overriding the scenario default.

The metrics retained for processing and benchmark-report
observability are configured in one place:

```yaml
monitoring:
  timeSeriesMetrics:
    - vllm:kv_cache_usage_perc
    - vllm:num_requests_running
    - vllm:custom_scheduler_metric
```

The rendered list is passed to the harness pod and saved with the processed
metrics, so later analysis uses the same selection. Metrics without built-in
display metadata receive a generated title, filename, and report key.

| Environment Variable | Default | Description |
|---|---|---|
| `LLMDBENCH_VLLM_COMMON_METRICS_SCRAPE_ENABLED` | `false` | Enable/disable metrics collection. Set automatically when `--monitoring` is passed. |
| `METRICS_COLLECTION_INTERVAL` | `15` | Seconds between collection snapshots |
| `LLMDBENCH_VLLM_COMMON_METRICS_PORT` | `8200` | Prometheus metrics port (modelservice) |
| `LLMDBENCH_VLLM_COMMON_INFERENCE_PORT` | `8000` | Fallback port (standalone vLLM) |
| `LLMDBENCH_VLLM_MONITORING_METRICS_PATH` | `/metrics` | Prometheus endpoint path |
| `LLMDBENCH_TIME_SERIES_METRICS` | Rendered from config | JSON representation of `monitoring.timeSeriesMetrics` passed to the harness pod |
| `METRICS_CURL_TIMEOUT` | `30` | Max seconds per curl request |
| `LLMDBENCH_METRICS_POD_PATTERN` | `decode` | Fallback pod name pattern for discovery |
| `LLMDBENCH_METRICS_POD_SELECTOR` | empty | Label selector for the vLLM pods to scrape (`monitoring.podSelector`). Replaces auto-discovery when set |
| `LLMDBENCH_METRICS_EPP_POD_SELECTOR` | empty | Label selector for the EPP pods to scrape (`monitoring.eppPodSelector`). Replaces auto-discovery when set |
| `LLMDBENCH_ACCELERATORS_PER_POD` | `0` | Accelerators per pod when neither container requests nor a ResourceClaim exposes them (simulators that model accelerators as pods). `0` disables the fallback. |

## Pod Discovery

Before each snapshot the harness looks for vLLM pods in the model namespace and takes the first step that finds any:

1. `llm-d.ai/inferenceServing=true` (modelservice deployments)
2. `stood-up-via=standalone` (standalone deployments)
3. `llm-d.ai/role in (decode,prefill)` (llm-d deployments without modelservice). Every pod of a LeaderWorkerSet group is included, as in step 1. Skipped when `LLMDBENCH_METRICS_POD_PATTERN` is set
4. Pod name pattern matching (fallback), leaving out the EPP pods found below

EPP pods are found the same way:

1. `inferencepool` label (Gateway API Inference Extension chart)
2. `llm-d.ai/component=epp` or `llm-d.ai/igw-mode` (llm-d router), together with every pod whose name contains `epp` (fallback)

Only pods with `status.phase=Running` are scraped.

When the defaults find the wrong pods, set a label selector (`kubectl -l` syntax). It replaces the steps above: a selector that matches nothing scrapes nothing rather than falling back to names. For example, for an llm-d deployment whose vLLM pods carry `llm-d.ai/model=GLM-5.3` and whose EPP is deployed by the llm-d router as `glm53-g1-decode-epp`:

```yaml
monitoring:
  metricsScrapeEnabled: true
  podSelector: "llm-d.ai/model=GLM-5.3,llm-d.ai/role in (decode,prefill)"
  eppPodSelector: "llm-d-router-gateway=glm53-g1-decode-epp"
```

Without a scenario change, export `LLMDBENCH_METRICS_POD_SELECTOR` and `LLMDBENCH_METRICS_EPP_POD_SELECTOR` and pass them to the harness pod with `-g LLMDBENCH_METRICS_POD_SELECTOR,LLMDBENCH_METRICS_EPP_POD_SELECTOR`.

The scrape uses `LLMDBENCH_VLLM_COMMON_METRICS_PORT` (`decode.vllm.port`) and retries on `LLMDBENCH_VLLM_COMMON_INFERENCE_PORT`, for every vLLM pod found: pods that serve on another port are recorded as failed scrapes.

## Implementation Status

### Currently Implemented and Working

1. **vLLM Pod Prometheus Metrics** - Cache, queue, memory, preemption, and NIXL KV transfer metrics scraped from vLLM pods
2. **EPP Prometheus Metrics** - Pool-level gauges, scheduler histograms, token distributions, P/D decision counters scraped from EPP pods
3. **DCGM GPU Metrics** - GPU utilization, framebuffer usage, and power consumption (requires DCGM exporter deployed on the cluster)
4. **Container Metrics (cAdvisor)** - Memory, CPU, and network usage from kubelet
5. **Metrics Processing** - Per-pod and cluster-wide aggregation with statistics (mean, stddev, min, max, p25/p50/p75/p90/p95/p99)
6. **Replica Status** - Desired vs ready vs available replica counts per Deployment/StatefulSet, grouped by model and role
7. **Pod Startup Times** - Creation-to-Ready duration per pod, per node, grouped by model and role
8. **EPP Log-Derived Metrics** - Dispatch latency, endpoint scores, request distribution, plugin latencies, saturation config from EPP pod logs
9. **Benchmark Report Integration** - All metrics surfaced in `results.observability` section
10. **Accelerator-Hour Accounting** - Per-interval scheduled and ready accelerators per pod, from container requests, DRA ResourceClaims, or `LLMDBENCH_ACCELERATORS_PER_POD`; windowed `allocated_accelerator_hours`, `ready_accelerator_hours`, cold-start overhead, and coverage in `results.observability.accelerator_hours`
11. **RBAC Setup** - Automatic ServiceAccount creation with required permissions
12. **Metrics Storage** - Raw and processed metrics saved to results directory

### Not Yet Implemented

1. **Real-time Visualization** - Live metric streaming during benchmark execution

2. **Custom Metric Queries** - User-defined Prometheus queries
   - Currently collects predefined set of metrics

## Collected Metrics

The metrics collection system scrapes Prometheus endpoints from vLLM pods and EPP pods, collects Kubernetes infrastructure snapshots, and extracts scheduling metrics from EPP logs. All metrics are aggregated into per-pod statistics (mean, stddev, min, max, p25/p50/p75/p90/p95/p99).

### vLLM Pod Metrics (Prometheus `/metrics` endpoint)

Scraped from each vLLM pod (default port 8200 for modelservice, 8000 for standalone):

#### Cache Metrics
- **`vllm:kv_cache_usage_perc`** - KV cache utilization (%)
- **`vllm:gpu_cache_usage_perc`** - GPU cache utilization (%)
- **`vllm:cpu_cache_usage_perc`** - CPU cache utilization (%)
- **`vllm:prefix_cache_hits_total`** - Prefix cache hits (tokens)
- **`vllm:prefix_cache_queries_total`** - Prefix cache queries (tokens)
- **`vllm:external_prefix_cache_hits_total`** - Cross-instance external cache hits (tokens)
- **`vllm:external_prefix_cache_queries_total`** - Cross-instance external cache queries (tokens)
- **`vllm:prefix_cache_hit_rate`** - Computed: `hits / queries` (%)
- **`vllm:external_prefix_cache_hit_rate`** - Computed: `external_hits / external_queries` (%)

#### Request Queue Metrics
- **`vllm:num_requests_running`** - Requests currently in execution batches (count)
- **`vllm:num_requests_waiting`** - Requests waiting to be processed (count)
- **`vllm:num_requests_swapped`** - Requests swapped to CPU (count)
- **`vllm:num_preemptions_total`** - Cumulative request preemptions (count)

#### Memory Metrics
- **`vllm:gpu_memory_usage_bytes`** - GPU memory usage (bytes)
- **`vllm:cpu_memory_usage_bytes`** - CPU memory usage (bytes)

#### NIXL KV Transfer Metrics
- **`vllm:nixl_xfer_time_seconds_sum`** - Cumulative NIXL transfer time (seconds)
- **`vllm:nixl_xfer_time_seconds_count`** - Number of NIXL transfers (count)
- **`vllm:nixl_bytes_transferred_sum`** - Cumulative bytes transferred via NIXL (bytes)
- **`vllm:nixl_bytes_transferred_count`** - Number of NIXL byte transfers (count)

### GPU/System Metrics (DCGM and cAdvisor)

Scraped from cluster monitoring infrastructure when available (requires DCGM exporter or kubelet cAdvisor):

#### DCGM GPU Metrics
- **`DCGM_FI_DEV_FB_USED`** - GPU framebuffer memory used (bytes)
- **`DCGM_FI_DEV_GPU_UTIL`** - GPU utilization (%)
- **`DCGM_FI_DEV_POWER_USAGE`** - GPU power consumption (watts)

#### Container Metrics (cAdvisor)
- **`container_memory_usage_bytes`** - Container memory usage (converted to GB in output)
- **`container_memory_working_set_bytes`** - Container working set memory (converted to GB)
- **`container_network_receive_bytes_total`** - Network bytes received (converted to MB)
- **`container_network_transmit_bytes_total`** - Network bytes transmitted (converted to MB)
- **`container_cpu_usage_seconds_total`** - Container CPU time (seconds)

### EPP Prometheus Metrics (Inference Extension)

Scraped from EPP pods (default port 9090, bearer token auth):

#### Pool-Level Gauges
- **`inference_pool_average_kv_cache_utilization`** - Pool-wide KV cache utilization (%)
- **`inference_pool_average_queue_size`** - Average request queue depth (count)
- **`inference_pool_average_running_requests`** - Average running requests (count)
- **`inference_pool_ready_pods`** - Ready pod count (count)

#### Scheduler Histograms
- **`inference_extension_scheduler_e2e_duration_seconds`** - End-to-end scheduling latency (bucket/sum/count)
- **`inference_extension_plugin_duration_seconds`** - Per-plugin processing time (bucket/sum/count)
- **`inference_extension_request_duration_seconds`** - Total request duration (bucket/sum/count)
- **`inference_extension_request_ttft_duration_seconds`** - Time to first token (bucket/sum/count)

#### Token and Routing Metrics
- **`inference_extension_input_tokens`** - Input token count distribution (bucket)
- **`inference_extension_output_tokens`** - Output token count distribution (bucket)
- **`inference_extension_normalized_time_per_output_token`** - NTPOT distribution (bucket)
- **`inference_extension_prefix_indexer_hit_ratio`** - Prefix indexer hit ratio (bucket)
- **`inference_extension_prefix_indexer_size`** - Prefix indexer size (count)

#### P/D Decision Metrics
- **`llm_d_inference_scheduler_pd_decision_total`** - P/D routing decisions (count)
- **`llm_d_inference_scheduler_disagg_decision_total`** - Disaggregation decisions (count)

#### Autoscaling Signals
The router metrics the KEDA autoscaling paths scale on. Each is exported as several series (the in-flight gauges one per endpoint, pool saturation one per stage, the others one per model and flow, errors also per error code), so the report folds the series of each scrape into one value with the scaling queries' aggregation: the sum, or for pool saturation the highest stage.
- **`llm_d_epp_inflight_requests`** - In-flight requests, summed over endpoints (count)
- **`llm_d_epp_inflight_tokens`** - In-flight uncached prompt tokens (plus estimated output tokens when the producer sets `addEstimatedOutputTokens`, off by default), summed over endpoints (tokens)
- **`llm_d_epp_request_running`** - Dispatched requests whose response stream has not ended (count)
- **`llm_d_epp_flow_control_queue_size`** - Requests held in the flow-control queue (count; flow control only)
- **`llm_d_epp_flow_control_pool_saturation`** - Pool saturation, highest stage; 1.0 is the router's gating set point and higher values mean oversubscription (ratio; flow control only)
- **`llm_d_epp_request_total`** / **`llm_d_epp_request_error_total`** - Cumulative scheduled requests and request errors over every error code (count). Model-server errors are counted in both; requests rejected before scheduling only as errors. A pending-aware arrivals query that keeps only the shed codes (`ResourceExhausted`, `ServiceUnavailable`) cannot be rebuilt from the summed errors

The engine's **`vllm:request_success_total`** (finished requests, summed over every finish reason; requests the client cancels are not counted, aborts the engine starts itself are) is collected alongside them.

The sums are what a `sum()` trigger reads, including its faults. On llm-d-router `v1.0.0`, removing an endpoint deletes its series, and requests still in flight on it are released later onto a re-created series: `llm_d_epp_inflight_requests` goes negative by the requests in flight at removal and, with the default config, `llm_d_epp_inflight_tokens` by those that had not received their first token. The in-flight sums then read low after a scale-in (fixed on the router's `main`). With P/D disaggregation the router charges each request to both its prefill and its decode endpoint, so the in-flight sums count both stages; a prefill-only trigger reads a subset.

These are embedded in the report as `epp_inflight_requests`, `epp_inflight_tokens`, `epp_request_running`, `epp_flow_control_queue_size`, `epp_flow_control_pool_saturation`, `epp_requests`, `epp_request_errors` and `request_success` under `results.observability.components[].time_series`, so llm-d-prism plots them with the engine metrics. `results.observability.time_series_interval` (scope and datapoint counts) describes the Prometheus scrapes only, not the replica series below.

### Infrastructure Metrics (Kubernetes API)

Polled on every collection interval, alongside the Prometheus scrapes:

#### Replica Status (`replica_status.json`, `replica_status_timeseries.json`)
Per Deployment/StatefulSet whose pod template is labelled `llm-d.ai/inferenceServing=true`, plus the KEDA dry-run shadow (`llm-d.ai/autoscaling-dry-run=true`, role `<role>-dryrun`) and FMA requesters (`llm-d.ai/role=requester`). `replica_status.json` holds the latest snapshot and `replica_status_timeseries.json` every snapshot. The report embeds `desired_replicas` and `ready_replicas` over time as one `results.observability.components[]` entry per controller (`decode-engine`, `prefill-engine`, `FMA requester`, ...), keeping only the samples around each change and not downsampling them, so every step is kept however long the run. The dry-run shadow (`<engine> (autoscaling dry-run)`) carries only `desired_replicas`, what the autoscaler would have asked for; it runs no pods:
- **`desired_replicas`** - `spec.replicas`
- **`ready_replicas`** - `status.readyReplicas`
- **`available_replicas`** - `status.availableReplicas`
- **`updated_replicas`** - `status.updatedReplicas`
- **`model`** - From `llm-d.ai/model` label
- **`role`** - From `llm-d.ai/role` label (decode/prefill/both)

#### Offered Load and SLO Attainment (`per_request_lifecycle_metrics.json`)
For inference-perf runs, the in-pod analyzer reads the load generator's per-request records (streamed, so the file's prompt and response bodies do not have to fit in memory) and embeds one `Load generator (inference-perf)` component per stage report, binned by the time each request was sent (`monitoring.loadBinSeconds`, 30 s by default). Bins with no sends carry 0, so a gap in the load is not drawn over:
- **`requests_sent`** / **`requests_errored`** - requests sent in the bin, and those that failed (count). `requests_sent` is the series llm-d-prism can draw on the same axis as `desired_replicas` / `ready_replicas`; the rates below have their own units
- **`requests_errored_at_end`** - failed requests binned by when they ended (count). A pod removed by a scale-down ends its in-flight requests together, so the burst lines up with the replica decrease, while `requests_errored` and `slo_attainment` show it up to one request latency earlier, when those requests were sent
- **`offered_request_rate`** - requests sent per second (queries/s). For open-loop load (`poisson`, `constant`, `trace_replay`) this is the offered rate; for closed-loop load (`concurrent`, `trace_session_replay`) it is the achieved send rate, which falls when the pool slows down. `results.observability.load_generator.loop` says which, and `schedule_delay_seconds` (per stage, from inference-perf's stage summaries) shows whether open-loop sends kept to the schedule
- **`offered_input_token_rate`** - prompt tokens sent per second (tokens/s). inference-perf records no prompt tokens for a failed request, so failures count at the run's mean prompt length (`failed_requests_with_estimated_input_tokens`)
- **`offered_output_budget_rate`** - output tokens requested (`max_tokens`) per second: work asked for, not generated (tokens/s). Profiles that drop the request body (`per_request_fields.request: false`) have no budget; with `ignore_eos` the generated count is used instead (`output_budget_from_generated_tokens`), otherwise the series is left out
- **`slo_attainment`** - share of the bin's requests that met every constraint in the run's `report.goodput.constraints` and did not fail (fraction). Only when constraints are declared; no point for a bin with no sends

inference-perf timestamps are `perf_counter()` values, so each run is placed in UTC from the stage start and end epochs in `inference-perf.partial.stage_<n>.yaml`. Rate-mode stages schedule from 1 s after their start and end after their last completion; session-replay stages send from their start and stamp their end before the teardown that ends in-flight requests, so their last send bounds the placement instead. `clock_uncertainty_seconds` records how tightly the run was placed (tens of milliseconds when the partial reports' request counts add up); a run that cannot be placed gets no series, `load_generator.unavailable` with the reason, and a warning in the analyzer log.

Not counted: requests that never produced a record (session-replay events cancelled at teardown, `client_side_warmup` requests). The series is embedded with the other time series, so only when metrics collection ran (`--monitoring` / `metricsScrapeEnabled`) and `embedTimeSeries` is on. With `loadParallelism` N, each result set (`_1` to `_N`) carries its own harness pod's share of the load next to the whole pool's replica counts: add them up to get the offered load.

#### Pod Startup Times (`pod_startup_times.json`)
Per Running vLLM pod:
- **`startup_seconds`** - `conditions[Ready].lastTransitionTime - metadata.creationTimestamp`
- **`node`** - `spec.nodeName`
- **`model`** - From `llm-d.ai/model` label
- **`role`** - From `llm-d.ai/role` label
- **`scheduled_timestamp`** - `conditions[PodScheduled=True].lastTransitionTime`
- **`cold_start_seconds`** - `ready_timestamp - scheduled_timestamp`: the part of the pod's life it held accelerators without serving
- **`accelerators`** / **`accelerator_source`** - Accelerator count and where it came from (`container`, `dra`, `container+dra`, `default`, `none`)

### Accelerator-Hour Accounting (`accelerator_allocation_timeseries.json`)

Every collection interval, `collect_accelerator_allocation()` records one sample of how many accelerators each pod holds and whether it is already serving. At report time `metrics_processor.py` integrates the samples over the stage window with a zero-order hold (each sample's counts hold until the next sample) and embeds the result as `results.observability.accelerator_hours`:

| Field | Meaning |
|---|---|
| `allocated_accelerator_hours` | `H_alloc = (1/3600) Σ G_scheduled(t) Δt` - Accelerators on scheduled pods, billed from the moment the scheduler binds the pod, including weight loading and graceful drain |
| `ready_accelerator_hours` | `H_ready = (1/3600) Σ G_ready(t) Δt` - Accelerators on pods already Ready and serving |
| `cold_start_accelerator_hours` | `H_alloc - H_ready` - allocated accelerator time that served no request |
| `overhead_accelerator_fraction` | `cold_start_accelerator_hours / allocated_accelerator_hours` |
| `coverage_fraction` | Share of the stage window the samples actually observe: from the first valid sample to one sampling interval (median gap across all snapshots, failed ones included) past the last, minus one sampling interval per failed snapshot inside the window — so a mid-window outage lowers it too. A lone sample carries no cadence and observes nothing (`0.0`). The integral still holds the last sample's counts to window end — a collector that stopped early cannot make the run look cheap — so read this field to detect that. |
| `peak_*_accelerators` / `mean_*_accelerators` | Peak and time-weighted mean accelerator counts |
| `samples` / `collection_errors` | Snapshots inside the window, and failed lookups inside the window excluded as gaps rather than counted as zero accelerators |
| `units` / `window_start` / `window_end` / `window_seconds` | Scope of the integral |

`H_alloc` is the denominator for goodput per accelerator-hour, so it must not depend on how accelerators are requested. Both mechanisms are read and summed:

- **Extended resources** - `nvidia.com/gpu`, `amd.com/gpu`, `intel.com/gpu`, `gpu.intel.com/i915`, `gpu.intel.com/xe`, `habana.ai/gaudi`, `google.com/tpu` (kept in sync with `ClusterResourceResolver.KNOWN_ACCELERATOR_RESOURCES`) in each container's `resources`. Requests and limits are maxed, not summed (Kubernetes requires them equal for extended resources; summing would double-count), and the value may be an integer or a string quantity. Regular `initContainers` run sequentially before the app containers, so pod demand is `max(app containers + sidecar initContainers, regular initContainers)` rather than their sum.
- **Dynamic Resource Allocation** - on DRA clusters the pod spec requests no `nvidia.com/gpu` (allocatable is often `0`); the accelerators live in a `ResourceClaim`. Claims are resolved from `spec.resourceClaims[].resourceClaimName` and `status.resourceClaimStatuses[].resourceClaimName` (a template-generated claim name is only written to the status), and the count is the number of devices in `status.allocation.devices.results[]` that classify as accelerators. Classification is per result: the requested `deviceClassName` from `spec.devices.requests[]` (`exactly`, `firstAvailable`, or the v1beta1 top-level spelling) is authoritative, the allocating `driver` decides when a request declares no class, and `pool` is never consulted (it is the node name on some clusters). A claim mixing accelerators with network or storage devices only bills its accelerator entries; a `ResourceClaim` shared by several pods is billed once, to the first scheduled pod holding it. If the harness ServiceAccount cannot list `resourceclaims`, the failed lookup is recorded as a `collection_error` on every snapshot where some pod references a claim — it never silently reads as zero on a DRA cluster.
- **Explicit fallback** - `LLMDBENCH_ACCELERATORS_PER_POD` applies only when a serving pod (labelled `llm-d.ai/inferenceServing=true`, `stood-up-via=standalone`, or carrying `llm-d.ai/model`) exposes neither mechanism, for stacks that model accelerators as pods (for example inference simulators). Routers, EPPs, and unrelated jobs in the namespace are never billed by the fallback. `accelerator_source=default` records that the count was assumed, so a report cannot pass an assumption off as a measurement.

Pods are filtered to `LLMDBENCH_HARNESS_STACK_NAME` when that matches at least one pod's `llm-d.ai/model` (or `app`) label, so a shared namespace does not bill another stack's accelerators to this stage. When the measured stack has scaled to zero, pods explicitly labelled with a different `llm-d.ai/model` are never billed; unlabelled pods are kept only when no pod in the namespace carries `llm-d.ai/model` (a standalone stack). Pending pods that are not yet bound hold no accelerators (`scheduled=false`); Succeeded and Failed pods are dropped.

Sampling is only as fine as `METRICS_COLLECTION_INTERVAL` (15 s by default), so a scale-up or scale-down between samples is attributed at the sample boundary. Read `coverage_fraction` alongside the hours: below `1.0` part of the window was not observed, and `collection_errors > 0` means some snapshots were gaps.

### EPP Log-Derived Metrics (`epp_metrics_summary.json`)

Extracted from EPP pod structured JSON logs by `process_epp_logs.py`:
- **Dispatch latency** - End-to-end request routing latency (`assembled_time` to `picker_complete_time`), with mean/stddev/min/max/p50/p95/p99
- **Endpoint scores** - Per-endpoint scoring statistics
- **Request distribution** - Request count per picked endpoint
- **Plugin latencies** - Per filter and scorer plugin processing times (seconds)
- **Saturation config** - `queueDepthThreshold`, `kvCacheUtilThreshold`, `metricsStalenessThreshold` from EPP startup logs
- **Error tracking** - Error message counts by type

## Key Files

| File | Purpose |
|---|---|
| `workload/harnesses/collect_metrics.sh` | Main collection driver (pod discovery, scraping, infrastructure snapshots) |
| `workload/harnesses/accelerator_accounting.py` | Per-interval accelerator allocation samples (container requests + DRA claims) and startup enrichment |
| `workload/harnesses/process_metrics.py` | Raw metric aggregation into `metrics_summary.json` |
| `workload/harnesses/process_epp_logs.py` | EPP log parsing into `epp_metrics_summary.json` |
| `benchmark-report/llmd_benchmark_report/metrics_processor.py` | Benchmark report integration |

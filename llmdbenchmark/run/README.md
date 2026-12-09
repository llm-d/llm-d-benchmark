# llmdbenchmark.run

Run phase of the benchmark lifecycle. Executes benchmark workloads against
deployed model-serving infrastructure, collects results, and optionally runs
local analysis.

## Quick Start

### Run against a stood-up stack

After `standup`, run a benchmark with a specific harness and workload:

```bash
# Sanity check with inference-perf
llmdbenchmark --spec guides/pd-disaggregation run -p <NS> \
  -l inference-perf -w sanity_random.yaml

# Run with monitoring (metrics scraping + pod log capture)
llmdbenchmark --spec guides/pd-disaggregation run -p <NS> \
  -l inference-perf -w sanity_random.yaml --monitoring

# Run with a different harness
llmdbenchmark --spec guides/pd-disaggregation run -p <NS> \
  -l vllm-benchmark -w random_concurrent.yaml
```

### Run-only mode (no standup needed)

Point directly at an existing endpoint -- no `--spec` or prior `standup` required:

```bash
# Against a known service URL
llmdbenchmark run -p <NS> \
  -U http://my-model-service.<NS>.svc.cluster.local:80 \
  -l inference-perf -w sanity_random.yaml -m Qwen/Qwen3-32B

# Against an external URL
llmdbenchmark run -p <NS> \
  -U https://my-model.example.com/v1 \
  -l inference-perf -w chatbot_synthetic.yaml -m Qwen/Qwen3-32B
```

When `-U` is provided, the run skips endpoint auto-detection (step 03) and
model verification (step 04), and goes straight to profile rendering and
harness deployment.

### Finding the service URL from an existing deployment

If a stack is already deployed but you don't know the endpoint URL:

```bash
# Modelservice -- get the gateway service URL
oc get svc -n <NS> -l app.kubernetes.io/name=llm-d-infra -o jsonpath='{.items[0].metadata.name}'
# Typically: http://infra-llmdbench-inference-gateway-istio.<NS>.svc.cluster.local:80

# Standalone -- get the standalone service URL
oc get svc -n <NS> -l app.kubernetes.io/managed-by=llm-d-benchmark -o jsonpath='{.items[0].metadata.name}'
# Typically: http://vllm-standalone-<model-id>.<NS>.svc.cluster.local:8000

# OpenShift route (external access)
oc get route -n <NS> -o jsonpath='{.items[0].spec.host}'
# Use: http://<route-host>

# Verify the endpoint is serving
oc exec -n <NS> $(oc get pod -n <NS> -l role=llm-d-benchmark-data-access -o jsonpath='{.items[0].metadata.name}') \
  -- curl -s http://infra-llmdbench-inference-gateway-istio.<NS>.svc.cluster.local:80/v1/models
```

### Generate a run config for reuse

```bash
# Generate a config YAML from current settings
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml --generate-config

# Use the generated config for subsequent runs
llmdbenchmark run -c /path/to/run-config.yaml
```

### Debug mode

Start the harness pod with `sleep infinity` instead of running the benchmark.
Useful for exec-ing into the pod to debug issues:

```bash
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml -d

# Then exec into the pod:
oc exec -it -n <NS> $(oc get pod -n <NS> -l app=llmdbench-harness-launcher -o name) -- bash
```

### Skip execution, collect existing results

If a previous run left results on the PVC, collect them without re-running:

```bash
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -z
```

## CLI Flags

| Flag | Env Var | Description |
|------|---------|-------------|
| `-l HARNESS` | `LLMDBENCH_HARNESS` | Harness name: `inference-perf`, `guidellm`, `vllm-benchmark`, `inferencemax`, `nop` |
| `-w WORKLOAD` | `LLMDBENCH_WORKLOAD` | Workload profile name (e.g., `sanity_random.yaml`, `chatbot_synthetic.yaml`) |
| `--workload-file-path FILE` | `LLMDBENCH_WORKLOAD_FILE_PATH` | Local workload profile file path |
| `-p NS` | `LLMDBENCH_NAMESPACE` | Namespace(s) -- `deploy_ns,harness_ns` or single namespace for both |
| `-m MODEL` | `LLMDBENCH_MODEL` | Model name override (e.g., `Qwen/Qwen3-32B`) |
| `-t METHODS` | `LLMDBENCH_METHODS` | Deploy method used during standup (`standalone`, `modelservice`) |
| `-U URL` | `LLMDBENCH_ENDPOINT_URL` | Explicit endpoint URL -- enables run-only mode, skips auto-detection |
| `-c FILE` | | Run config YAML file -- enables run-only mode |
| `--generate-config` | | Generate a run config YAML from current settings and exit |
| `--monitoring` | `LLMDBENCH_MONITORING` | Enable vLLM metrics scraping and pod log capture |
| `--prism` / `--no-prism` | `LLMDBENCH_PRISM` | Deploy or skip the persistent llm-d-prism dashboard (default: scenario `prism.enabled`, which is on) |
| `-q SA` | `LLMDBENCH_SERVICE_ACCOUNT` | Service account for harness pods |
| `-g VARS` | `LLMDBENCH_HARNESS_ENVVARS_TO_YAML` | Comma-separated env var names to propagate into harness pod |
| `-e FILE` | `LLMDBENCH_EXPERIMENTS` | Experiment treatments YAML for parameter sweeping |
| `-o OVERRIDES` | `LLMDBENCH_OVERRIDES` | Workload parameter overrides (`param=value,...`) |
| `-j N` | `LLMDBENCH_PARALLELISM` | Number of parallel harness pods (default: 1) |
| `-r DEST` | `LLMDBENCH_OUTPUT` | Results destination: local path, `gs://bucket`, or `s3://bucket` |
| `-x DATASET` | `LLMDBENCH_DATASET` | Dataset for harness replay: an `s3://` URL, a path in the harness pod, or a local file/directory copied to `/requests/datasets/` on the workload PVC |
| `--wait-timeout N` | `LLMDBENCH_WAIT_TIMEOUT` | Seconds to wait for harness completion (default: 3600) |
| `--run-budget SECONDS` | `LLMDBENCH_RUN_BUDGET` | Overall wall-clock budget for the run; when it runs out the harness is stopped (gracefully where it has a hook), results are collected, pods cleaned up, and the run exits 124. See [Bounding a run](#bounding-a-run---run-budget). Default: none |
| `--data-access-lookup-attempts N` | `LLMDBENCH_DATA_ACCESS_LOOKUP_ATTEMPTS` | Tries to locate the data-access pod before abandoning result collection (default: 5) |
| `--data-access-lookup-delay S` | `LLMDBENCH_DATA_ACCESS_LOOKUP_DELAY` | Seconds between those attempts (default: 3.0) |
| `-z` | `LLMDBENCH_SKIP` | Skip execution, only collect existing results from PVC |
| `-d` | `LLMDBENCH_DEBUG` | Debug mode -- start harness with `sleep infinity` |
| `-s STEPS` | | Step filter (e.g., `0,1,6` or `2-8`) |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` | Kubeconfig path |
| `--data-access-timeout N` | `LLMDBENCH_DATA_ACCESS_TIMEOUT` | Seconds to wait for the harness data-access pod to become Ready (default: 120). |
| `--pvc-bind-timeout N` | `LLMDBENCH_PVC_BIND_TIMEOUT` | Seconds to wait for the workload PVC to reach the Bound phase during run step 02 (default: 240). |
| `--data-collect MODE` | `LLMDBENCH_DATA_COLLECT` | How much result data reaches this machine: `default` (`oc cp`), `fast` (a compressed `oc exec \| tar` stream -- same files, far quicker for large trees), `results` (only the benchmark reports, `run_metadata.yaml`, `experiment-summary.yaml` and `per_request_lifecycle_metrics.json`) or `skip` (nothing; everything stays on the PVC). Under `results` and `skip`, `--validate-failures` reads the PVC over `exec`. `skip` refuses `--no-pvc` and `-z`, and warns that `-r` uploads nothing. Replaces the deprecated `--fast-collect` |
| `--no-pvc` | `LLMDBENCH_NO_PVC` | Run without the workload PVC/data-access pod; results are copied straight from the harness pods into the workspace (for clusters where users cannot provision PVCs) |
| `--no-cleanup` | `LLMDBENCH_NO_CLEANUP` | Leave harness pods and ConfigMaps in place after the run for inspection (logs, exec, re-copy); a later run removes the pods an hour after they finish, and `teardown` removes the ConfigMaps. Pairs well with `--no-pvc`, whose kept pods stay asleep with results still in their emptyDir |

## Step Details

Steps are registered in `steps/__init__.py` via `get_run_steps()`:

| Step | Name | Description |
|------|------|-------------|
| 00 | `RunPreflightStep` | Validate cluster connectivity and output destination; note (not fail) if the harness namespace doesn't exist yet -- step 02 creates it |
| 01 | `RunCleanupPreviousStep` | Delete leftover harness pods: those finished at least an hour ago. Pods that may belong to a run in progress (running, pending, or just finished) are listed, not deleted; see [Concurrent runs](#concurrent-runs) |
| 02 | `HarnessNamespaceStep` | Prepare harness namespace: namespace, HF token secret, preprocess ConfigMap; plus workload PVC + data-access pod in PVC mode (standup may have created the PVC already for the vLLM compile caches). Runs in every k8s run (including --no-pvc, which skips only the PVC/data-access portion). |
| 02b | `DeployPrismStep` | Deploy the persistent in-cluster llm-d-prism dashboard over the workload PVC (`--no-prism` skips it; also skipped with `--no-pvc`). Best-effort: failures only warn. Survives teardown except `teardown --prism` or `-d`. |
| 03 | `DetectEndpointStep` | Auto-detect model-serving endpoint (standalone service, gateway, or `-U` override) |
| 04 | `VerifyModelStep` | Verify model is served at endpoint via `/v1/models` |
| 05 | `RenderProfilesStep` | Render workload profile templates with runtime values; handle experiment treatments |
| 06 | `CreateProfileConfigmapStep` | Create this run's ConfigMaps for workload profiles and harness scripts (`<harness>-profiles-<run-id>`, `llmdbench-harness-scripts-<run-id>`) |
| 07 | `DeployHarnessStep` | Deploy harness pod(s), wait for completion, collect results, capture logs |
| 08 | `WaitCompletionStep` | Wait for harness pods (used when step 07 does not inline waiting) |
| 09 | `CollectResultsStep` | Collect results from PVC to local workspace when step 07 left none locally (skipped under `--data-collect skip` and `-d`) |
| 10 | `UploadResultsStep` | Upload results to cloud storage (GCS/S3); skipped under `--data-collect skip`, which leaves nothing local to upload |
| 11 | `RunCleanupPostStep` | Delete this run's harness pods and ConfigMaps (selected by `llmdbench.ai/run-id`) |
| 12 | `AnalyzeResultsStep` | Build any benchmark report the harness pod did not build (always on; skipped under `--data-collect skip`) |

### Concurrent runs

Several `run` invocations can share one harness namespace -- a CI job and a person, or
two CI jobs. Each invocation gets a run id (`<UTC yyyymmdd-hhmmss>-<random>`) and labels
everything it creates in the harness namespace with `llmdbench.ai/run-id=<run id>`, next to
the existing `app=<harness.podLabel>` and `function=load_generator` labels. Its profile and
harness-scripts ConfigMaps carry the run id in their names, so another run can neither
replace nor delete what its pods mount. It waits on, collects and deletes only its own
pods. Step 01 deletes only pods that finished at least an hour ago, so a run never kills
another run's harness. A pod left running by a driver that died is listed by step 01 but
not deleted; delete it yourself:

```bash
kubectl delete pod -n <harness-namespace> -l llmdbench.ai/run-id=<run id>
```

The workload PVC, the data-access pod and the kubeconfig Secret are shared by design.

Steps run in number order, so step 12 (analyze) runs after step 10 (upload): a report the
driver builds is not uploaded. Compression happens inside step 07, on the PVC, before the
results are collected -- nothing is compressed on the driver.

Harnesses analyze their results in the pod: the pod builds its reports and summary before
the results are collected, so they land on the workload PVC and collection is a pure
transfer. Step 12 is only the fallback for a result set the pod did not analyse -- an older
image, or a pod killed after the load finished. It cannot rebuild aiperf or lm-eval reports,
nor, for inference-perf, vllm-benchmark or inferencemax, convert raw results that are only inside a set's archive. A failure
there is a warning, not an error. `--analyze` is still accepted, but it only logs a warning.

`eval-containers` tasks run in their own image (`harness.evalImage`), which cannot build
reports. So each task pod also runs a `report` sidecar on `images.benchmark`: it waits for the
task's exit marker, builds the task's benchmark report, then writes the done marker. Step 07
also starts one small summary pod per treatment. It waits for every done marker, then writes
the run-level report into `<experiment-id>_summary/` on the PVC, which is collected like any
other result set. The task wait leaves the summary pod out (`llmdbench.ai/role!=summary`).
After the tasks, even failed ones, the driver waits for it for
`harness.runSummary.waitTimeout`. A summary that does not finish only warns, and that
treatment is then not compressed. nok8s does the same with more containers; on Kubernetes `--no-pvc` has
per-task reports but no run summary.

## Common Patterns

### Run against different harnesses

The `-l` flag overrides the scenario's default harness. The harness name determines
which scripts run inside the harness pod and which profiles are available:

```bash
# inference-perf (default for most well-lit paths)
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -l inference-perf -w sanity_random.yaml

# vllm-benchmark (built-in vLLM benchmarking)
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -l vllm-benchmark -w random_concurrent.yaml

# guidellm
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -l guidellm -w chatbot_synthetic.yaml

# nop (no-op -- measures model load time only)
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -l nop -w nop.yaml
```

### Run with workload parameter overrides

Override individual workload profile parameters without editing the profile YAML:

```bash
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml \
  -o "concurrency=32,duration=300,max_tokens=512"
```

### Run with experiment treatments

Execute a matrix of parameter combinations automatically:

```bash
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml \
  -e experiments/max-concurrency-sweep.yaml
```

The experiment YAML defines factors and levels:

```yaml
run:
  factors:
    - name: concurrency
      levels: [1, 8, 32, 64]
    - name: max_tokens
      levels: [128, 512]
```

Each combination becomes a treatment. Step 06 runs them sequentially:
deploy pod, wait, collect, clean, then next treatment.

A top-level `groups:` block in the experiment file instead runs a group's
treatments concurrently against the same stack, each with its own workload
profile. Bounded by `--max-parallel-treatments`. See
`llmdbenchmark/experiment/README.md`.

### Run with parallel harness pods

Deploy multiple harness pods per treatment for higher aggregate load:

```bash
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml -j 4
```

Each pod gets a unique experiment ID suffix (`_1`, `_2`, etc.) and writes
results to a separate subdirectory on the PVC.

### Run with monitoring enabled

```bash
llmdbenchmark --spec guides/pd-disaggregation run -p <NS> \
  -l inference-perf -w sanity_random.yaml --monitoring
```

With `--monitoring`, the run:

1. Sets `LLMDBENCH_VLLM_COMMON_METRICS_SCRAPE_ENABLED=true` on the harness pod --
   the harness entrypoint scrapes vLLM `/metrics` before and after each benchmark
2. After each treatment, captures logs from:
   - Harness pods
   - EPP (Endpoint Picker) pods
   - IGW (Inference Gateway) pods
   - Model-serving (decode/prefill) pods
3. Runs `process_epp_logs.py` on EPP logs to extract scheduling metrics

Results appear in the workspace under:

```
results/
  {experiment_id}/
    metrics/raw/          -- raw Prometheus-format metrics per pod
    metrics/processed/    -- aggregated metrics_summary.json
logs/
  epp_pods.log            -- EPP pod logs
  igw_pods.log            -- Gateway pod logs
  modelserving_pods.log   -- Decode/prefill pod logs
  pod_status.txt          -- Pod status snapshot
epp_metrics/              -- EPP analysis output (if available)
```

### How much data comes back (`--data-collect`)

A result set is dominated by native harness JSON -- `per_request_lifecycle_metrics.json`
alone reaches ~1.5 GB -- and it all crosses the apiserver exec tunnel. Pick how much
of it the driver actually takes (env: `LLMDBENCH_DATA_COLLECT`):

| Mode | What crosses the tunnel |
|------|-------------------------|
| `default` | Everything, via `oc cp`. |
| `fast` | Everything, via a compressed `oc exec \| tar` stream (zstd, or gzip where the pod has no zstd). The same files; far quicker on large trees, on the flakier exec stream (retried 5x). |
| `results` | Only the benchmark reports, `run_metadata.yaml`, `experiment-summary.yaml` and `per_request_lifecycle_metrics.json` (large: it can reach GBs) -- the `KEEP_PLAIN` set that on-PVC compression already leaves as real files, so `results_store` can still index the workspace. |
| `skip` | Nothing. Results stay on the PVC. |

On-PVC zstd compression is unchanged in every mode, `skip` included: the set is still
archived in place, so what stays behind is the same `workspace.tar.zst` a collecting
run would have copied.

Under `results` and `skip` the JSON `--validate-failures` reads is not on this
machine, so it is read off the PVC over `exec` instead -- from the directory names
the PVC actually holds, not the ones step 06 predicted. A read that fails for any
reason other than "the file is not there" fails the treatment as a transport error,
rather than being mistaken for a missing file.

`skip` refuses combinations it cannot honour: `--no-pvc` (results would live only in a pod's `emptyDir` and die with it), and `-z`
(which exists to collect from the PVC). With `-r gs://…` it warns that nothing will
be uploaded and proceeds. Steps 09 (collect), 10 (upload) and 12 (analyze) skip.

`--fast-collect` still works as a deprecated alias for `--data-collect fast`.

### Running without a PVC (`--no-pvc`)

On clusters where users cannot provision PersistentVolumeClaims, pass
`--no-pvc` (env: `LLMDBENCH_NO_PVC=1`). It works in both full `run` and
run-only (`--endpoint-url` / `--config`) modes:

- The workload PVC and data-access pod are never created (step 02 still
  prepares the namespace, HF secret, and ConfigMap).
- Harness pods mount an `emptyDir` at `/requests` instead of the PVC.
- Each pod stays alive after the benchmark (it writes its exit code to
  `/requests/.llmdbench_harness_done` and sleeps) so results can be copied
  out of the `emptyDir` with `kubectl cp` (or the `--data-collect fast` tar
  stream) into `workspace/results` before the pod is deleted.

Trade-offs: results are ephemeral until collected -- if collection fails,
they are lost when the pod is deleted (there is no PVC to recover from);
on-PVC zstd pre-compression does not apply; `emptyDir` usage counts
against the node's ephemeral storage instead of a provisioned volume.

For a fully PVC-less flow, stand the stack up with `standup --no-pvc` as well.

### Bounding a run (`--run-budget`)

Use `--run-budget SECONDS` when a run must finish within a fixed time, for
example in CI or on a shared cluster:

```bash
llmdbenchmark --spec guides/optimized-baseline run -p my-ns -l inference-perf \
  -w sanity_random.yaml --run-budget 900
```

The clock starts with the run phase (after plan rendering). Without the flag
nothing changes. With it:

1. **Profile bound (harnesses with a profile hook).** When the workload profile
   is rendered, the harness's hook bounds it to the budget left, so the harness
   ends its own traffic even if the driver goes away. inference-perf:
   `constant`/`poisson` stages are cut to fit (the run then completes normally,
   with complete reports for what it ran); each `trace_session_replay` stage
   gets a wall-clock cap (`timeout`, or `max_stage_duration` when the stage
   already uses it; a planned `duration` is capped instead). `concurrent` loads
   have no time bound.
2. **Deadline.** The harness wait is capped at the budget left. If harness pods
   are still running when it runs out, the driver:
   - lets a fully bounded profile end on its own, for up to
     `harness.runBudget.graceSeconds` (default 300);
   - asks the harness to stop: it writes `.llmdbench_stop_requested` into each
     pod's results dir (the launcher, `build/llm-d-benchmark.sh`, then does not
     retry the load generator and lets the pod finish successfully), and, if the
     harness has a stop hook, signals its load generator, then waits up to
     `graceSeconds` for it to write its reports and finish;
   - otherwise runs the **backstop**: under `--monitoring`, a final
     `collect_metrics.sh stop`/`snapshot`/`process` in each harness pod;
     collection of what the harness wrote so far, minus the raw dumps listed in
     `harness.runBudget.excludeOnStop`; then the usual pod deletion.
3. Results are collected, analyzed and uploaded as for any run, no further
   treatments (or retries) start, `--validate-failures` is skipped, and the run
   exits **124** (as GNU `timeout`). Any other failure still exits 1.

Under `--monitoring`, model-serving pod logs (`logs/modelserving_pods.log`)
are captured from the start of each treatment, with or without a budget.

| Harness | Profile bound | Stop hook | Budget outcome |
| --- | --- | --- | --- |
| inference-perf | `constant`/`poisson` stage durations; `trace_session_replay` stage cap | SIGINT: ends the stage, writes reports, exits 0 | graceful |
| guidellm, vllm-benchmark, inferencemax, aiperf, nop, eval-containers | -- | -- | backstop |

**Adding a harness.** Add an entry to `HARNESS_HOOKS` in
`llmdbenchmark/run/run_budget.py`: `stop_process` (a regex for the load
generator's command line), `stop_signal` (a signal it turns into "stop, write
reports, exit"), and/or `bound_profile` (a function that bounds a parsed
profile to N seconds). Both are optional; a harness without an entry gets the
backstop. Add any large raw output of the harness to
`harness.runBudget.excludeOnStop` in `config/templates/values/defaults.yaml`.

nok8s runs get the same deadline and stop request through `docker`/`podman exec`;
their results are bind-mounted, so there is nothing to exclude.

### Upload results to cloud storage

```bash
# Google Cloud Storage
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml -r gs://my-bucket/results/

# Amazon S3
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml -r s3://my-bucket/results/
```

### Run specific steps only

```bash
# Only deploy and wait (skip cleanup, analysis, upload)
llmdbenchmark --spec guides/optimized-baseline run -p <NS> \
  -l inference-perf -w sanity_random.yaml -s 0-8

# Only collect existing results and analyze
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -s 8,11

# Only clean up leftover pods
llmdbenchmark --spec guides/optimized-baseline run -p <NS> -s 10
```

## Treatment System

The run supports three modes of treatment generation:

1. **Single treatment (default)** -- one harness pod runs the workload profile as-is
2. **Override treatments** -- `-o` modifies profile parameters for a single treatment
3. **Experiment treatments** -- `-e` generates a matrix of treatments from factor/level combinations

Step 04 handles the treatment rendering. Step 06 executes them sequentially:
for each treatment, it deploys harness pod(s), waits for completion, collects
results and logs, then cleans up before the next treatment.

## Result Collection

Results are collected to two locations:

- **Local workspace** -- Step 08 copies results from the harness PVC to the local
  workspace under `results/`. Each treatment gets its own subdirectory named
  `{experiment_id}_{parallel_idx}`.
- **PVC** -- Results persist on the harness PVC (`workload-pvc`) until teardown.

The run summary at the end shows both locations:

```
BENCHMARK RUN SUMMARY
  Local results: /Users/user/data/pd-disaggregation/vezio-20260321-211419-773/results
  PVC results:   oc exec -n ns $(oc get pod -n ns -l role=llm-d-benchmark-data-access ...) -- ls /requests/
```

## Dry-Run Behavior

In dry-run mode (`--dry-run`):

- Steps 00-05 log what they would do without modifying the cluster
- Step 06 logs the harness pod spec without deploying
- Steps 08-11 skip file operations and cloud uploads, logging what would happen
- All logged commands show the exact kubectl/oc command that would execute

## Files

```
run/
├── __init__.py              -- Package marker
└── steps/
    ├── __init__.py           -- Step registry (get_run_steps)
    ├── step_00_preflight.py
    ├── step_01_cleanup_previous.py
    ├── step_02_detect_endpoint.py
    ├── step_03_verify_model.py
    ├── step_04_render_profiles.py
    ├── step_05_create_profile_configmap.py
    ├── step_06_deploy_harness.py
    ├── step_07_wait_completion.py
    ├── step_08_collect_results.py
    ├── step_09_upload_results.py
    ├── step_10_cleanup_post.py
    └── step_11_analyze_results.py
```

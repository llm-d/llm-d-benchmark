# Workload System

This directory contains the benchmark workloads that `llmdbenchmark` deploys and executes against model-serving endpoints. The run phase renders workload profiles, deploys them as Kubernetes ConfigMaps, launches harness pods, waits for completion, and collects results.

## Table of Contents

- [Directory Layout](#directory-layout)
- [How the Run Phase Works](#how-the-run-phase-works)
  - [Step-by-Step Execution Flow](#step-by-step-execution-flow)
  - [Kubernetes Resource Lifecycle](#kubernetes-resource-lifecycle)
- [Harnesses](#harnesses)
  - [What Is a Harness?](#what-is-a-harness)
  - [Available Harnesses](#available-harnesses)
  - [Harness Script Contract](#harness-script-contract)
  - [How Harness Scripts Are Mounted](#how-harness-scripts-are-mounted)
- [Workload Profiles](#workload-profiles)
  - [What Is a Profile?](#what-is-a-profile)
  - [Template Substitution (REPLACE_ENV_*)](#template-substitution-replace_env_)
  - [Available Profiles by Harness](#available-profiles-by-harness)
  - [Profile Configuration Styles](#profile-configuration-styles)
- [Experiments and Treatments](#experiments-and-treatments)
  - [Design of Experiments (DoE) Concepts](#design-of-experiments-doe-concepts)
  - [Default (No Experiments)](#default-no-experiments)
  - [Single Override (--overrides)](#single-override---overrides)
  - [Multi-Treatment Experiments (--experiments)](#multi-treatment-experiments---experiments)
  - [Experiment File Format](#experiment-file-format)
  - [Treatment x Parallelism Matrix](#treatment-x-parallelism-matrix)
- [Available Experiments](#available-experiments)
  - [optimized-baseline](#optimized-baseline)
  - [tiered-prefix-cache](#tiered-prefix-cache)
  - [precise-prefix-cache-routing](#precise-prefix-cache-routing)
  - [pd-disaggregation](#pd-disaggregation)
  - [Writing Custom Experiments](#writing-custom-experiments)
- [Run Modes](#run-modes)
  - [Full Pipeline Run](#full-pipeline-run)
  - [Run-Only Mode](#run-only-mode)
  - [Skip Mode (Result Collection)](#skip-mode-result-collection)
  - [Debug Mode](#debug-mode)
  - [Dry-Run Mode](#dry-run-mode)
- [CLI Reference](#cli-reference)
- [Adding a New Harness](#adding-a-new-harness)
- [Adding a New Profile](#adding-a-new-profile)

---

## Directory Layout

```
experiments/                                # DoE experiment definitions (repo root)
  concurrent-sessions-sweep.yaml
  inflight-autoscaling.yaml
  max-concurrency-sweep.yaml
  mixed-workload-contention.yaml
  optimized-baseline.yaml                   # Scheduling strategy comparison
  otel-session-rate-sweep.yaml
  pd-disaggregation.yaml                    # Prefill-decode disaggregation load curve
  precise-prefix-cache-aware.yaml           # Prefix-cache-aware routing sweep
  tiered-prefix-cache.yaml                  # CPU-offloaded prefix cache sweep
  token-aware-autoscaling.yaml
  turn-priority-fairness.yaml

workload/
  harnesses/                                # Benchmark entry-point scripts
    aiperf-llm-d-benchmark.sh
    aiperf_api_key.py
    collect_metrics.sh
    dpc_log_parser.py
    fma_functions.py
    guidellm-llm-d-benchmark.sh             # guidellm harness wrapper
    harness_api_key.sh
    inference-perf-lifecycle.sh
    inference-perf-llm-d-benchmark.sh       # inference-perf harness wrapper
    inference_perf_api_key.py
    inference_perf_chat_multiturn.py
    inferencemax-llm-d-benchmark.sh         # inferencemax harness wrapper
    lm-eval-llm-d-benchmark.sh              # lm-eval (accuracy) harness wrapper
    nop-llm-d-benchmark.py                  # No-op harness (testing/validation)
    nop_functions.py
    process_epp_logs.py
    process_metrics.py
    vllm-benchmark-llm-d-benchmark.sh       # vllm-benchmark harness wrapper
  profiles/                                 # Workload profile templates
    aiperf/
      agentic_multimodal/
        convert_mmshopbench_to_aiperf.py
      agentic_multimodal.yaml.in
      dataset.yaml.in
      inferencex_agentx_mvp.yaml.in
      sanity_random.yaml.in
      synthetic.yaml.in
    guidellm/                               # Profiles for the guidellm harness
      concurrent-1k-1k.yaml.in
      concurrent-heavy-heterogeneous.yaml.in
      multi-turn.yaml.in
      sanity_concurrent.yaml.in
      sanity_random.yaml.in
      summarization_synthetic.yaml.in
    inference-perf/                         # Profiles for the inference-perf harness
      agentic_multimodal/
        convert_mmshopbench_to_inference_perf.py
      agent_llm_traces_v2.yaml.in
      agentic_code_generation.yaml.in
      agentic_multimodal.yaml.in
      approx_prefix_cache_ladder.yaml.in
      approx_prefix_cache_smoke.yaml.in
      approx_prefix_cache_zero_reuse_control.yaml.in
      chatbot_sharegpt.yaml.in
      chatbot_synthetic.yaml.in
      code_completion_synthetic.yaml.in
      guide_async-multitenant_1.yaml.in
      guide_async-multitenant_2.yaml.in
      guide_kimi-k3-h100_1.yaml.in
      guide_multimodal-serving_1.yaml
      guide_optimized-baseline_1.yaml.in
      guide_optimized-baseline_2.yaml.in
      guide_p2p-kv-cache-sharing_1.yaml.in
      guide_pd-disaggregation_1.yaml.in
      guide_pd-disaggregation_2.yaml.in
      guide_precise-prefix-cache-routing_1.yaml.in
      guide_precise-prefix-cache-routing_2.yaml.in
      guide_predicted-latency-routing_1.yaml
      guide_tiered-prefix-cache_1.yaml.in
      guide_wide-ep_1.yaml.in
      interactive-chat.yaml.in
      otel_traces.yaml.in
      random_concurrent.yaml.in
      random_decode_heavy.yaml.in
      random_prefill_heavy.yaml.in
      random_symmetrical.yaml.in
      sanity_random.yaml.in
      shared_prefix_multi_turn_chat.yaml.in
      shared_prefix_synthetic.yaml.in
      shared_prefix_synthetic_heavy.yaml.in
      shared_prefix_synthetic_short.yaml.in
      speculative_prefill_multi_turn.yaml.in
      summarization_synthetic.yaml.in
      weka_traces.yaml.in
    inferencemax/                           # Profiles for inferencemax
      random_concurrent.yaml.in
      sanity_random.yaml.in
    lm-eval/                                # Profiles for the lm-eval (accuracy) harness
      accuracy_default.yaml.in
      sanity.yaml.in
    nop/                                    # Profiles for the no-op harness
      nop.yaml.in
    vllm-benchmark/                         # Profiles for vllm-benchmark
      fixed_dataset.yaml.in
      guide_wide-ep_1.yaml.in
      random_concurrent.yaml.in
      sanity_random.yaml.in
      sharegpt.yaml.in
      sonnet_concurrent.yaml.in
```

---

## How the Run Phase Works

The run phase is orchestrated by 11 sequential steps, each implemented as a Python `Step` subclass. Steps are grouped into **global** (run once) and **per-stack** (run once per rendered Kubernetes stack).

### Step-by-Step Execution Flow

| Step | Name | Scope | Description |
|------|------|-------|-------------|
| 00 | `run_preflight` | global | Validate cluster connectivity, namespace, output destination |
| 01 | `run_cleanup_previous` | global | Delete leftover harness pods from prior runs |
| 02 | `detect_endpoint` | per-stack | Find the model-serving endpoint URL |
| 03 | `verify_model` | per-stack | Confirm the expected model is served at the endpoint |
| 04 | `render_profiles` | per-stack | Render `.yaml.in` profile templates with runtime values |
| 05 | `create_profile_configmap` | per-stack | Create Kubernetes ConfigMaps for profiles and harness scripts |
| 06 | `deploy_harness` | per-stack | Render and deploy harness pod(s) from Jinja2 template |
| 07 | `wait_completion` | per-stack | Poll pods until Succeeded or Failed |
| 08 | `collect_results` | per-stack | Copy results from PVC to local workspace |
| 09 | `upload_results` | global | Upload results to GCS/S3 if configured |
| 10 | `run_cleanup_post` | global | Delete harness pods and ConfigMaps |

### Kubernetes Resource Lifecycle

During a benchmark run, the following Kubernetes resources are created and managed:

```
                 Step 05 creates                Step 06 creates
                 +--------------------------+   +-------------------------+
                 | ConfigMap:               |   | Pod:                    |
                 |   {harness}-profiles     |   |   {harness}-{random}    |
                 | ConfigMap:               |   |   (one per treatment    |
                 |   llmdbench-harness-     |   |    x parallelism)       |
                 |   scripts                |   |                         |
                 +--------------------------+   +-------------------------+
                        |                              |
                        | mounted at:                  | runs:
                        | /workspace/profiles/         | /workspace/harnesses/
                        | /workspace/harnesses/        |   {harness}-{executable}
                        |                              |
                        +-----------> Harness Pod <----+
                                         |
                                 writes results to
                                         |
                                    PVC: /requests/{experiment-id}/
                                         |
                                 Step 08 copies to
                                         |
                                    Local workspace
```

After results are collected (step 08), step 10 cleans up all created ConfigMaps and pods.

---

## Harnesses

### What Is a Harness?

A **harness** is a benchmark tool wrapper. Each harness consists of:

1. **An entry-point script** in `workload/harnesses/` -- a shell script (or Python script for the nop harness) that sets up the environment, runs the benchmark tool, and captures results.
2. **One or more workload profiles** in `workload/profiles/{harness_name}/` -- YAML configuration files that define what the benchmark measures (request patterns, load levels, data distributions).

The harness script runs inside the **benchmark container image** as a Kubernetes pod. The script and profiles are mounted into the container via ConfigMaps.

### Available Harnesses

| Harness Name | Script | Benchmark Tool | Purpose |
|-------------|--------|----------------|---------|
| `inference-perf` | `inference-perf-llm-d-benchmark.sh` | `inference-perf` | Comprehensive LLM inference benchmarking with detailed metrics |
| `guidellm` | `guidellm-llm-d-benchmark.sh` | `guidellm benchmark` | Load testing with configurable request patterns |
| `vllm-benchmark` | `vllm-benchmark-llm-d-benchmark.sh` | `vllm bench serve` | vLLM-native benchmarking with latency percentiles |
| `inferencemax` | `inferencemax-llm-d-benchmark.sh` | Custom Python script | Benchmarking with warmup and random seed control |
| `lm-eval` | `lm-eval-llm-d-benchmark.sh` | `lm_eval` (lm-evaluation-harness) | Accuracy/quality evaluation against standard tasks (hellaswag, mmlu, piqa, ...) |
| `nop` | `nop-llm-d-benchmark.py` | No-op | Testing and validation without running real benchmarks |
| `aiperf` | `aiperf-llm-d-benchmark.sh` | `aiperf profile` (NVIDIA AIPerf) | Load testing with synthetic or trace datasets (e.g. mooncake) |

> **lm-eval smoke test:** the `accuracy_default` profile runs the full task set. For a quick pipeline check, cap samples per task and propagate the override into the harness pod, e.g. `LIMIT=10 llmdbenchmark ... -l lm-eval -w accuracy_default.yaml -g LIMIT ...`.

### Harness Script Contract

Every harness script follows the same contract. The harness pod sets these environment variables before invoking the script:

| Environment Variable | Set By | Description |
|---------------------|--------|-------------|
| `LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR` | Step 06 (pod command) | Where to write results (e.g. `/requests/{experiment-id}`) |
| `LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME` | Step 06 (pod command) | Profile filename to use (e.g. `sanity_random.yaml`) |
| `LLMDBENCH_RUN_WORKSPACE_DIR` | Pod env (template) | Workspace root inside the container (default: `/workspace`) |
| `LLMDBENCH_DEPLOY_CURRENT_MODEL` | Pod env (template) | Model name being served |
| `LLMDBENCH_HARNESS_STACK_ENDPOINT_URL` | Pod env (template) | Model-serving endpoint URL |
| `LLMDBENCH_RUN_EXPERIMENT_ID` | Pod env (template) | Unique experiment identifier |

Each harness script is expected to:

1. Create the results directory (`mkdir -p $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR`)
2. Read the workload profile from `/workspace/profiles/{harness_name}/`
3. Run the benchmark tool
4. Write results (JSON/YAML + stdout.log + stderr.log) to the results directory
5. Capture timing metadata (start/stop timestamps, elapsed time)
6. Exit with the benchmark tool's return code

The inference-perf wrapper additionally writes `traffic_complete.yaml` and
emits `LLMDBENCH_EVENT_V1 traffic_complete` immediately after its final
explicitly configured stage drains successfully. Campaign orchestrators can
use this stable boundary to release accelerator resources while inference-perf
generates reports and llm-d-benchmark collects results. Sweep-generated stages
do not emit the event because their final stage is not known from the rendered
profile before load generation starts.

For shared-prefix chat multi-turn workloads, the inference-perf wrapper runs
inference-perf through `python -m inference_perf_chat_multiturn`, which patches
inference-perf first. Running the adapter as the main module also patches the
load generator workers, which inference-perf 0.7.1 and later start with
`forkserver`. The adapter keeps multi-turn history as chat messages, which is
required for profiles such as `speculative_prefill_multi_turn.yaml.in` that use
`api.type: chat`; inference-perf itself supports multi-turn shared prefix only
with `api.type: completion`. It also
removes Qwen-style `<think>...</think>` content from assistant history so hidden
reasoning is not fed into the next request.
The `speculative_prefill_multi_turn.yaml.in` profile enables client-side
warm-up: after each completed turn, the adapter asynchronously sends the chat
history, visible assistant answer, and a placeholder user message through the
gateway with `max_tokens: 1`. The next turn starts after the configured delay
from the previous response, without waiting for warm-up to finish. No router
opt-in header is needed. Warm-up status and duration are recorded separately in
`client_side_warmup.jsonl` in the experiment results directory. To run a
baseline without warm-ups, use the `--overrides` profile setting shown below
for a separate run against a fresh serving instance; compare the inference-perf
per-turn TTFT and the warm-up overhead, and include TTFT for other traffic under
representative load. Warm-ups use the rendered profile's `server.base_url` and
`api.headers`, including workload overrides, just like formal requests. Since
warm-ups are asynchronous, a final turn's warm-up may still be in flight when
the benchmark exits and may not appear in the warm-up log.

For example, against an existing Qwen3 gateway/EPP endpoint (see
[Run-Only Mode](#run-only-mode) for endpoint discovery):

```bash
llmdbenchmark --spec gpu run --harness inference-perf \
  --workload speculative_prefill_multi_turn.yaml \
  --endpoint-url http://<GATEWAY_HOST>:<PORT> \
  --model Qwen/Qwen3-8B --namespace <NAMESPACE>

# Run a separate no-warm-up baseline against a fresh serving instance.
llmdbenchmark --spec gpu run --harness inference-perf \
  --workload speculative_prefill_multi_turn.yaml \
  --endpoint-url http://<GATEWAY_HOST>:<PORT> \
  --model Qwen/Qwen3-8B --namespace <NAMESPACE> \
  --overrides "llmdbenchmark.client_side_warmup=false"
```

Both formal and warm-up requests use the same gateway endpoint. This profile
illustrates Qwen-style reasoning history; other clients must build the warm-up
prefix using the same formatting as their own next turn. Compare TTFT alongside
full request latency and warm-up failures, since warm-ups add serving load.

### How Harness Scripts Are Mounted

The scripts in `workload/harnesses/` are packaged into a Kubernetes ConfigMap named `llmdbench-harness-scripts` by step 05. The harness pod template (`20_harness_pod.yaml.j2`) mounts this ConfigMap at `/workspace/harnesses/` with executable permissions (`defaultMode: 0755`).

The pod's command invokes the script directly:
```
/workspace/harnesses/{harness_name}-{executable}
```

For example, with harness `inference-perf` and executable `llm-d-benchmark.sh`:
```
/workspace/harnesses/inference-perf-llm-d-benchmark.sh
```

Before the harness runs, the pod copies every script from `/workspace/harnesses/` over the image's copies in `/usr/local/bin`, so the scripts in your checkout win over the ones baked into the image. A pod that cannot write `/usr/local/bin` (OpenShift's random non-root UID) copies them to `/tmp/llmdbench-harness-scripts` and puts that directory first on `PATH` instead; `llm-d-benchmark.sh` ships in the ConfigMap too, and it runs the harness and analyzer scripts found beside it. A harness script that calls a helper (`collect_metrics.sh`, `inference-perf-lifecycle.sh`, a Python module) should look for it in its own directory, not at a fixed path, so the copy it was shipped with is used.

---

## Workload Profiles

### What Is a Profile?

A **profile** is a YAML configuration file that tells the harness script what workload to run. Profiles define:

- **Load pattern**: Request rate, duration, concurrency, stages
- **Data generation**: Prompt/output token distributions (random, synthetic, dataset-based)
- **Model endpoint**: Which model to target and where (substituted at render time)
- **Metrics**: What to measure and report (TTFT, TPOT, ITL, E2EL, percentiles)

Profiles are stored as `.yaml.in` templates that contain `REPLACE_ENV_*` placeholder tokens. These tokens are substituted with actual runtime values during step 04 (render_profiles).

### Template Substitution (REPLACE_ENV_*)

Profile templates use a simple token-replacement system (NOT Jinja2). Any occurrence of `REPLACE_ENV_{KEY}` is replaced with the corresponding runtime value.

**Supported tokens:**

| Token | Replaced With | Source |
|-------|--------------|--------|
| `REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL` | Model name | `--model` flag or plan config |
| `REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_TOKENIZER` | Model name (same) | `--model` flag or plan config |
| `REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MAX_MODEL_LEN` | Model max context length | `model.maxModelLen` in plan config |
| `REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL` | Endpoint URL | Detected in step 02 or `--endpoint-url` |
| `REPLACE_ENV_LLMDBENCH_RUN_DATASET_DIR` | Dataset directory | `--dataset` flag |

**Example**: Before rendering:
```yaml
server:
  model_name: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
  base_url: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
```

After rendering (with `--model facebook/opt-125m` and endpoint `http://10.0.0.1:80`):
```yaml
server:
  model_name: facebook/opt-125m
  base_url: http://10.0.0.1:80
```

Unknown tokens (not in the substitution map) are left unchanged.

### Available Profiles by Harness

#### inference-perf (37 profiles)

| Profile | Load Pattern | Data Type | Description |
|---------|-------------|-----------|-------------|
| `sanity_random.yaml.in` | Constant 1 req/s, 30s | Random synthetic | Quick sanity check |
| `chatbot_sharegpt.yaml.in` | Variable | ShareGPT dataset | Real conversation workload |
| `chatbot_synthetic.yaml.in` | Variable | Synthetic chat | Synthetic chatbot simulation |
| `code_completion_synthetic.yaml.in` | Variable | Synthetic code | Code completion workload |
| `random_concurrent.yaml.in` | Concurrent | Random synthetic | Concurrent random requests |
| `shared_prefix_multi_turn_chat.yaml.in` | Variable | Shared prefix | Multi-turn with common prefixes |
| `speculative_prefill_multi_turn.yaml.in` | Constant 0.05 req/s, 120s | Shared prefix | Single-session client-side warm-up with 20s inter-turn delay |
| `shared_prefix_synthetic.yaml.in` | Variable | Shared prefix | Shared prefix synthetic data |
| `shared_prefix_synthetic_short.yaml.in` | Variable | Shared prefix | Short shared prefix workload |
| `summarization_synthetic.yaml.in` | Variable | Synthetic | Long-context summarization |
| `agent_llm_traces_v2.yaml.in` | Trace session replay, 64 concurrent sessions | OTel agent traces (Exgentic/agent-llm-traces-v2) |  |
| `agentic_code_generation.yaml.in` | Concurrent ladder 5→40 | Conversation replay (agentic, very long context) |  |
| `approx_prefix_cache_ladder.yaml.in` | Constant ladder 4→96 req/s, 60s/stage | Shared prefix (512 groups, 2K prefix) |  |
| `approx_prefix_cache_smoke.yaml.in` | Constant 2 req/s, 20s | Shared prefix (8 groups, 2K prefix) |  |
| `approx_prefix_cache_zero_reuse_control.yaml.in` | Constant ladder 2→32 req/s, 60s/stage | Random ~2.3K/128 tokens (no prefix reuse) |  |
| `guide_async-multitenant_1.yaml.in` | Concurrent (2), 80 requests | Random 200/128 tokens |  |
| `guide_async-multitenant_2.yaml.in` | Constant 10 req/s, 180s | Random 200/128 tokens |  |
| `guide_kimi-k3-h100_1.yaml.in` | Concurrent ladder 1→20 | Random 4K/1K tokens |  |
| `guide_multimodal-serving_1.yaml` | Constant ladder 5→35 req/s (600s warmup) | Shared prefix + 4×720p images |  |
| `guide_optimized-baseline_1.yaml.in` | Poisson ladder 3→60 req/s | Shared prefix (6K prefix, 1.2K/1K tokens) |  |
| `guide_optimized-baseline_2.yaml.in` | Poisson ladder 1→15 req/s | Shared prefix (2K prefix, 500/500 tokens) |  |
| `guide_p2p-kv-cache-sharing_1.yaml.in` | Concurrent (128), 1152 requests | Conversation replay (48K context, 6 turns) |  |
| `guide_pd-disaggregation_1.yaml.in` | Constant 45 req/s, 120s | Random 5K/250 tokens |  |
| `guide_pd-disaggregation_2.yaml.in` | Constant 1 req/s, 120s | Random 1K/1K tokens |  |
| `guide_precise-prefix-cache-routing_1.yaml.in` | Poisson ladder 3→60 req/s | Shared prefix (6K prefix, 1.2K/1K tokens) |  |
| `guide_precise-prefix-cache-routing_2.yaml.in` | Poisson ladder 3→30 req/s | Shared prefix (2K prefix, 500/500 tokens) |  |
| `guide_predicted-latency-routing_1.yaml` | Concurrent (32), 192 requests | Conversation replay (15K–100K context) |  |
| `guide_tiered-prefix-cache_1.yaml.in` | Poisson ladder 5→40 req/s | Shared prefix (16K prefix, 256/256 tokens) |  |
| `guide_wide-ep_1.yaml.in` | Concurrent (2048), 8192 requests | Random 2K/2K tokens |  |
| `interactive-chat.yaml.in` | Concurrent ladder 10→50 | Conversation replay (multi-turn chat) |  |
| `otel_traces.yaml.in` | Trace session replay, 4 concurrent sessions | OTel traces (`--dataset` dir, or `s3://`, see [Replaying traces from S3](../docs/run.md#replaying-traces-from-s3)) |  |
| `random_decode_heavy.yaml.in` | Poisson 0.52 req/s, 1200s | Random 256/4K tokens |  |
| `random_prefill_heavy.yaml.in` | Poisson 1.93 req/s, 1200s | Random 8K/256 tokens |  |
| `random_symmetrical.yaml.in` | Poisson 1.04 req/s, 1200s | Random 2K/2K tokens |  |
| `shared_prefix_synthetic_heavy.yaml.in` | Constant 0.5→2 req/s | Shared prefix (32 groups, 4K prefix) |  |
| `weka_traces.yaml.in` | Trace session replay, 64 concurrent sessions | Weka agent traces (cc-traces-weka) |  |
| `agentic_multimodal.yaml.in` | Trace session replay, 64 concurrent sessions (576 total) | OTel trace replay (MMShopBench multi-turn VLM) | Multi-turn shopping agent sessions with Round 1 and Round 2+ product photos |

#### guidellm (6 profiles)

| Profile | Load Pattern | Data Type | Description |
|---------|-------------|-----------|-------------|
| `sanity_random.yaml.in` | Constant 1 req/s, 30s | Random | Quick sanity check |
| `sanity_concurrent.yaml.in` | Concurrent | Random | Concurrent sanity check |
| `summarization_synthetic.yaml.in` | Variable | Synthetic | Summarization workload |
| `concurrent-1k-1k.yaml.in` | Concurrent sweep 1→300 streams, 600s each | Synthetic 1K/1K tokens |  |
| `concurrent-heavy-heterogeneous.yaml.in` | Concurrent sweep 1→300 streams, 600s each | Synthetic, wide distribution (~8K/800 tokens) |  |
| `multi-turn.yaml.in` | Concurrent sweep 32→512 streams | Synthetic multi-turn (5 turns, 10K shared prefix) |  |

#### vllm-benchmark (6 profiles)

| Profile | Load Pattern | Data Type | Description |
|---------|-------------|-----------|-------------|
| `sanity_random.yaml.in` | Fixed | Random | Quick sanity check |
| `random_concurrent.yaml.in` | Concurrent (max=1) | Random 10K/1K tokens | Large token random workload |
| `fixed_dataset.yaml.in` | Fixed | Dataset file | Pre-built dataset |
| `sharegpt.yaml.in` | Variable | ShareGPT | Real conversation dataset |
| `guide_wide-ep_1.yaml.in` | Concurrent (max=32), 192 prompts | Random 2K/2K tokens |  |
| `sonnet_concurrent.yaml.in` | 20 req/s, concurrent (max=32) | Sonnet 8K/512 tokens, 6K prefix |  |

#### inferencemax (2 profiles)

| Profile | Load Pattern | Data Type | Description |
|---------|-------------|-----------|-------------|
| `random_concurrent.yaml.in` | Concurrent | Random | Concurrent random workload |
| `sanity_random.yaml.in` | Concurrent (max=1), 4 prompts | Random 128/128 tokens |  |

#### nop (1 profile)

| Profile | Data Type | Description |
|---------|-----------|-------------|
| `nop.yaml.in` | None | No-op for testing the pipeline |

#### aiperf (5 profiles)

| Profile | Load Pattern | Data Type | Description |
|---------|-------------|-----------|-------------|
| `dataset.yaml.in` | Concurrent (16), 500 requests | Dataset file (mooncake trace) |  |
| `sanity_random.yaml.in` | Concurrent (2), 40 requests | Synthetic 100/20 tokens |  |
| `synthetic.yaml.in` | Concurrent (16), 500 requests | Synthetic 1K/200 tokens |  |
| `agentic_multimodal.yaml.in` |  |  |  |
| `inferencex_agentx_mvp.yaml.in` | Concurrent sessions (32), 1800 s, agentic replay | SemiAnalysis Weka coding-agent traces (cc-traces-weka-062126) | InferenceX AgentX MVP (`--scenario inferencex-agentx-mvp` as aiperf v0.13.0, the image's pin, defines it); see [docs/run.md](../docs/run.md#inferencex-agentx-mvp) |

#### lm-eval (2 profiles)

Unlike the load-generation harnesses, `lm-eval` measures **accuracy** rather than throughput/latency. Profiles configure the evaluation tasks instead of a load pattern.

| Profile | Tasks | Sample Cap | Description |
|---------|-------|-----------|-------------|
| `accuracy_default.yaml.in` | hellaswag, mmlu, piqa | none (full run) | Full-accuracy evaluation; override with `LIMIT=<n>` env for a quick smoke test |
| `sanity.yaml.in` | hellaswag | 10 |  |

Profile keys live under an `evaluation:` block (`tasks`, `num_fewshot`, `limit`, `num_concurrent`, `max_gen_toks`). Any key can be overridden at runtime via the matching env var (`TASKS`, `NUM_FEWSHOT`, `LIMIT`, `NUM_CONCURRENT`, `MAX_GEN_TOKS`); `LM_EVAL_BASE_URL` optionally overrides the detected endpoint.

```bash
# Quick pipeline smoke test: cap samples per task
LIMIT=10 llmdbenchmark --spec <your-spec> run \
  -p llmd-bench -l lm-eval -w accuracy_default.yaml -g LIMIT

# Full accuracy run (hellaswag, mmlu, piqa)
llmdbenchmark --spec <your-spec> run \
  -p llmd-bench -l lm-eval -w accuracy_default.yaml

# Override tasks / few-shot at runtime via env vars
TASKS=hellaswag NUM_FEWSHOT=5 llmdbenchmark --spec <your-spec> run \
  -p llmd-bench -l lm-eval -w accuracy_default.yaml
```

The PD disaggregation router is intended for generation and currently cannot
return prompt logprobs required by lm-eval multiple-choice tasks. Run lm-eval
against a ready decode pod while retaining the same PD deployment:

```bash
DECODE_IP=$(kubectl get pod -n llmd-pd-disaggregation \
  -l llm-d.ai/role=decode -o jsonpath='{.items[0].status.podIP}')
llmdbenchmark --spec guides/pd-disaggregation run \
  -p llmd-pd-disaggregation -l lm-eval -w accuracy_default.yaml \
  -U "http://${DECODE_IP}:8000"
```

### Profile Configuration Styles

Each harness uses a different YAML schema for its profiles:

**inference-perf** -- Hierarchical configuration with `load`, `api`, `server`, `tokenizer`, `data`, `report`, and `storage` sections (from `sanity_random.yaml.in`):
```yaml
load:
  type: constant
  stages:
  - rate: 1
    duration: 30
  request_timeout: 30
  num_workers: 1
api:
  type: completion
  streaming: true
server:
  type: vllm
  model_name: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
  base_url: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
  ignore_eos: true
tokenizer:
  pretrained_model_name_or_path: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
data:
  type: random
  input_distribution:
    min: 256            # min length of the synthetic prompts
    max: 512            # max length of the synthetic prompts
    mean: 384           # mean length of the synthetic prompts
    std_dev: 10         # standard deviation of the length of the synthetic prompts
    total_count: 100    # total number of prompts to generate to fit the above mentioned distribution constraints
# ...
```

**guidellm** -- Nested `spec` with `backend`, `profile`, `constraints`, and `data` sections; optional `benchmarks` list sweeps overrides across runs (from `sanity_random.yaml.in`):
```yaml
spec:
  backend:
    kind: openai_http
    target: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
    model: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
    request_format: /v1/completions
  profile:
    kind: constant
    rate: 1
  constraints:
    - kind: max_duration
      seconds: 30
  data:
    - kind: synthetic_text
      prompt_tokens: 50
      prompt_tokens_stdev: 10
      prompt_tokens_min: 10
      prompt_tokens_max: 100
      output_tokens: 50
      output_tokens_stdev: 10
      output_tokens_min: 10
      output_tokens_max: 100
```

**vllm-benchmark** -- Executable-based config mapping to CLI arguments (from `sanity_random.yaml.in`):
```yaml
executable: benchmark_serving.py
model: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
base-url: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
max-concurrency: 1
random-input-len: 128
num-prompts: 20
dataset-name: random
percentile-metrics: "ttft,tpot,itl,e2el"
metric-percentiles: "0.1,1,5,10,25,75,90,95,99,99.9"
```

**inferencemax** -- Same executable-based CLI-argument mapping as vllm-benchmark (from `sanity_random.yaml.in`):
```yaml
executable: benchmark_serving.py
model: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
base-url: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
dataset-name: random
random-input-len: 128
random-output-len: 128
max-concurrency: 1
num-prompts: 4
percentile-metrics: "ttft,tpot,itl,e2el"
metric-percentiles: "0.1,1,5,10,25,75,90,95,99,99.9"
ignore-eos: none
request-rate: inf
backend: vllm
result-filename: result.json
```

**nop** -- Minimal: only the model name and results PVC (from `nop.yaml.in`):
```yaml
model_name: "REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL"
pvc_name: "REPLACE_ENV_LLMDBENCH_HARNESS_PVC_NAME"
```

**aiperf** -- Flat keys mapping to `aiperf` CLI arguments (`none` marks a value-less flag) (from `sanity_random.yaml.in`):
```yaml
model: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
url: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
endpoint-type: completions
streaming: none
concurrency: 2
request-count: 40
isl: 100
osl: 20
extra-inputs: ignore_eos:true
use-server-token-count: none
tokenizer-trust-remote-code: none
no-server-metrics: none
```

**lm-eval** -- `evaluation` block listing tasks and sampling limits (from `sanity.yaml.in`):
```yaml
evaluation:
  tasks:
    - hellaswag
  num_fewshot: 0
  limit: 10       # null = full run; use LIMIT=<n> plus `-g LIMIT` for a smoke test
  num_concurrent: 4
```

---

## Experiments and Treatments

Experiments control **how many times** and **with what parameter variations** a benchmark runs. The experiment system follows **Design of Experiments (DoE)** principles, providing structured, reproducible experiment definitions with clearly documented factors, levels, constants, and treatments.

Pre-built experiment files live in `experiments/`. You can also create custom experiments for ad-hoc sweeps.

### Design of Experiments (DoE) Concepts

Each experiment follows DoE terminology:

| Term | Definition | Example |
|------|-----------|---------|
| **Factor** | An independent variable being varied | `question_len`, `max-concurrency` |
| **Level** | A specific value a factor can take | 100, 300, 1000 tokens |
| **Constant** | A variable held fixed across all treatments | `api.streaming: true` |
| **Treatment** | A specific combination of factor levels | qlen100-olen300 (question_len=100, output_len=300) |
| **Response variable** | What is measured | TTFT, throughput, p99 latency |
| **Design type** | How treatments are selected from the factor space | Full factorial, proportional scaling |

Experiments have two dimensions:

- **Setup treatments** change the *infrastructure* (scheduling plugin, replica count, cache size). Each setup treatment triggers a full standup → run → teardown cycle with different config overrides.
- **Run treatments** change the *workload* (prompt length, concurrency, output length). Multiple run treatments execute against a single stood-up stack.

The `experiment` command automates the full setup × run matrix. For run-only sweeps against an existing stack, use `run --experiments`.

### Default (No Experiments)

When no `--experiments` or `--overrides` flags are provided:

- A single benchmark run is executed
- The profile is rendered as-is (only `REPLACE_ENV_*` substitution)
- One experiment ID is generated: `{harness_name}-{timestamp}-{random}`
- `parallelism` pods are deployed (default: 1)

```bash
llmdbenchmark --spec gpu run
```

**What gets created:**
- 1 rendered profile (e.g. `sanity_random.yaml`)
- 1 experiment ID (e.g. `inference-perf-1710000000-ab1234`)
- 1 harness pod (or N pods if `--parallelism N`)

### Single Override (--overrides)

The `--overrides` flag applies key=value changes to the rendered profile before deployment. This creates a single treatment named "override".

```bash
llmdbenchmark --spec gpu run --overrides "load.stages[0].rate=10,load.stages[0].duration=60"
```

Overrides support dotted key paths for nested YAML values. Values are auto-coerced to the appropriate type (int, float, bool, or string).

**What gets created:**
- 1 rendered profile (e.g. `sanity_random-override.yaml`) with the overrides applied
- 1 experiment ID (e.g. `inference-perf-override-1710000000-ab1234`)
- 1 harness pod (or N pods if `--parallelism N`)

### Multi-Treatment Experiments (--experiments)

The `--experiments` flag points to a YAML file that defines multiple **treatments**. Each treatment gets its own rendered profile, experiment ID, and pod deployment.

```bash
llmdbenchmark --spec optimized-baseline run \
  --harness inference-perf \
  --workload shared_prefix_synthetic.yaml \
  --experiments experiments/optimized-baseline.yaml
```

**What gets created** (for the 9-treatment optimized-baseline experiment):
- 9 rendered profiles: `shared_prefix_synthetic-qlen100-olen100.yaml`, etc.
- 9 experiment IDs: `inference-perf-qlen100-olen100-{ts}-{rand}`, etc.
- 9 harness pods (one per treatment)
- Results collected into 9 separate directories under `workspace/results/`

### Experiment File Format

Experiment files are standalone YAML files in `experiments/`. They contain up to four sections:

1. **DoE metadata** (`experiment`, `design`) -- informational, documents the experimental design
2. **Setup treatments** (`setup`) -- consumed by the `experiment` command orchestrator (optional)
3. **Run treatments** (`treatments`) -- consumed by step_04 render_profiles

The `setup` section is optional. When absent, the file works with `run --experiments` for run-only sweeps. When present, the `experiment` command reads it to drive the standup → run → teardown loop.

**Run-only experiment** (no setup section):

```yaml
experiment:
  name: my-experiment
  harness: inference-perf
  profile: shared_prefix_synthetic.yaml

design:
  type: full_factorial
  run:
    factors:
      - name: question_len
        key: data.shared_prefix.question_len
        levels: [100, 300, 1000]
      - name: output_len
        key: data.shared_prefix.output_len
        levels: [100, 300, 1000]

treatments:
  - name: qlen100-olen100
    data.shared_prefix.question_len: 100
    data.shared_prefix.output_len: 100
  - name: qlen100-olen300
    data.shared_prefix.question_len: 100
    data.shared_prefix.output_len: 300
```

**Full experiment with setup treatments:**

```yaml
experiment:
  name: tiered-prefix-cache
  harness: inference-perf
  profile: shared_prefix_synthetic.yaml

design:
  type: full_factorial
  setup:
    factors:
      - name: numCpuBlocks
        key: vllmCommon.flags.numCpuBlocks
        levels: [500, 1000, 2000, 5000]
    constants:
      - key: model.maxModelLen
        value: 16000
  run:
    factors:
      - name: num_groups
        key: data.shared_prefix.num_groups
        levels: [40, 60]
  total_setup_treatments: 4
  total_run_treatments: 6
  total_matrix: 24

# Setup treatments -- consumed by the experiment orchestrator.
# Each triggers standup → run → teardown with these config overrides.
setup:
  constants:
    model.maxModelLen: 16000
    model.blockSize: 64
  treatments:
    - name: cpu-blocks-500
      vllmCommon.flags.numCpuBlocks: 500
    - name: cpu-blocks-1000
      vllmCommon.flags.numCpuBlocks: 1000

# Run treatments -- consumed by step_04 (same as run-only experiments)
treatments:
  - name: grp40-splen8k
    data.shared_prefix.num_groups: 40
    data.shared_prefix.system_prompt_len: 8000
  - name: grp60-splen1k
    data.shared_prefix.num_groups: 60
    data.shared_prefix.system_prompt_len: 1000
```

**Setup section keys:**
- `setup.constants` -- merged into every setup treatment's overrides (base values)
- `setup.treatments[].name` -- identifier for the treatment
- All other keys in a setup treatment are **config overrides** -- dotted key paths applied to the plan config via deep merge (e.g. `vllmCommon.flags.numCpuBlocks: 500`)

#### Sweeping EPP plugins config (`router.epp.pluginsConfigFile`)

The EPP's optimized-baseline plugin set (prefix-cache routing, predicted-latency
scoring, queue policies, etc.) is selected by `router.epp.pluginsConfigFile`.
It flows straight through to the chart at render time:

```
  router.epp.pluginsConfigFile
       (set by setup.treatment override)
                |
                v
  config/templates/jinja/12_router-values.yaml.j2
       -> router.epp.pluginsConfigFile (pass-through)
                |
                v
  llm-d-router-standalone-dev helm chart
       -> EPP plugins ConfigMap entry selected at startup
```

Each treatment names one of the plugin config files shipped by the chart (or one
you've added via `router.epp.pluginsCustomConfig`):

```yaml
experiment:
  name: epp-plugin-sweep
  harness: inference-perf
  profile: shared_prefix_synthetic.yaml

setup:
  constants:
    decode.replicas: 2
    decode.parallelism.tensor: 2
  treatments:
    - name: default-plugins
      router.epp.pluginsConfigFile: "default-plugins.yaml"
    - name: precise-prefix
      router.epp.pluginsConfigFile: "precise-prefix-cache-config.yaml"
    - name: predicted-latency
      router.epp.pluginsConfigFile: "predicted-latency-slo-plugins.yaml"
    - name: wva
      router.epp.pluginsConfigFile: "wva-plugins.yaml"

treatments:
  - name: light
    load.stages[0].rate: 4
    load.stages[0].duration: 60
  - name: heavy
    load.stages[0].rate: 32
    load.stages[0].duration: 120
```

Yields 4 setup × 2 run = 8 result sets, each cleanly isolated.

**Treatment keys:**
- `name` (required) -- identifier used in the experiment ID and rendered profile filename
- All other keys are **profile overrides** -- dotted key paths applied to the base profile after `REPLACE_ENV_*` substitution

**Treatment naming convention:**
Treatment names are abbreviated factor values joined by hyphens. The abbreviation should be readable without a lookup table — use enough of the factor name that someone scanning `kubectl get pods` or result directories can tell what the treatment is:

| Factor | Abbreviation | Example names |
|--------|-------------|---------------|
| `question_len` | `qlen` | `qlen100`, `qlen1000` |
| `output_len` | `olen` | `olen300` |
| `num_groups` | `grp` | `grp40`, `grp60` |
| `system_prompt_len` | `splen` | `splen8k`, `splen1k` |
| `max-concurrency` | `conc` | `conc1`, `conc256` |

Use `k` suffix for thousands (e.g. `splen8k` = 8000 tokens). Combined examples: `qlen100-olen300`, `grp40-splen8k`, `conc128`.

**Constants key** (optional):
- A top-level `constants` dict of key-value pairs merged into every treatment before treatment-specific overrides are applied
- Useful for DoE control variables that must be uniform across all treatments
- Treatment-specific values can still override a constant if needed

**How treatments flow through the pipeline:**

```
  --experiments file.yaml
            |
  +---------v----------+     +---------v----------+
  | step_04: render    |     | step_06: deploy    |
  |   profiles         |     |   harness          |
  |                    | --> |                    |
  | For each treatment:|     | For each treatment |
  |  1. Merge constants|     |  x parallelism:    |
  |  2. Render base    |     |  1. Generate       |
  |     profile with   |     |     experiment ID  |
  |     REPLACE_ENV_*  |     |  2. Render pod     |
  |  3. Apply overrides|     |     template       |
  |  4. Write to       |     |  3. kubectl apply  |
  |     {profile}-     |     +--------------------+
  |     {treatment}.   |
  |     yaml           |
  +--------------------+
```

### Treatment x Parallelism Matrix

When combined with `--parallelism`, each treatment spawns multiple identical pods. For example, 3 treatments with `--parallelism 2` creates **6 pods** total:

```
treatment: low-rate     x  parallelism: 1  ->  pod: inference-perf-xxxxx
treatment: low-rate     x  parallelism: 2  ->  pod: inference-perf-yyyyy
treatment: medium-rate  x  parallelism: 1  ->  pod: inference-perf-zzzzz
treatment: medium-rate  x  parallelism: 2  ->  pod: inference-perf-aaaaa
treatment: high-rate    x  parallelism: 1  ->  pod: inference-perf-bbbbb
treatment: high-rate    x  parallelism: 2  ->  pod: inference-perf-ccccc
```

All pods within the same treatment share the same experiment ID (they run the same workload in parallel). This is useful for saturating a model-serving endpoint with concurrent load from multiple harness pods.

**Pod count formula:** `total_pods = len(treatments) * parallelism`

---

## Available Experiments

Pre-built experiment files are in `experiments/`. Each file is self-contained with DoE metadata, setup requirements, and executable treatments.

Each experiment can be run in three ways:

- **Full DoE experiment** (`experiment` command) -- for each setup treatment, stands up the stack with config overrides, runs all run treatments, and tears down. Writes `experiment-summary.yaml` at the end.
- **Full pipeline** (`standup run teardown`) -- stands up a single stack, runs, and tears down. Use for a single setup configuration.
- **Run-only** (`run --experiments`) -- targets an already-running endpoint. You must provide `--endpoint-url`, `--model`, `--namespace`, `--harness`, and `--workload` explicitly.

### optimized-baseline

**File:** `experiments/optimized-baseline.yaml`

Evaluates how different prompt and output token lengths affect inference latency and throughput with shared-prefix workloads. Designed for comparing scheduling strategies (no optimization, prefix-aware, KV-aware, queue-based).

| Property | Value |
|----------|-------|
| Harness | `inference-perf` |
| Profile | `shared_prefix_synthetic.yaml` |
| Design type | Full factorial |
| Run treatments | 9 |

**Factors:**

| Factor | Profile key | Levels | Unit |
|--------|------------|--------|------|
| question_len | `data.shared_prefix.question_len` | 100, 300, 1000 | tokens |
| output_len | `data.shared_prefix.output_len` | 100, 300, 1000 | tokens |

**Treatments:** 3 x 3 = 9 (full factorial: `qlen100-olen100`, `qlen100-olen300`, `qlen100-olen1000`, `qlen300-olen100`, `qlen300-olen300`, `qlen300-olen1000`, `qlen1000-olen100`, `qlen1000-olen300`, `qlen1000-olen1000`)

**Setup treatments:** 4 scheduling plugin configurations (`inf-sche-none`, `inf-sche-prefix`, `inf-sche-kv`, `inf-sche-queue`). Total matrix: 4 setup x 9 run = 36 runs.

**Full DoE experiment** (automated setup × run matrix):
```bash
llmdbenchmark --spec optimized-baseline experiment \
  --experiments experiments/optimized-baseline.yaml
```

**Single setup, all run treatments:**
```bash
llmdbenchmark --spec optimized-baseline standup run teardown \
  --experiments experiments/optimized-baseline.yaml
```

**Run-only** (against an existing endpoint):
```bash
llmdbenchmark --spec optimized-baseline run \
  --endpoint-url http://10.131.0.42:80 \
  --model Qwen/Qwen3-32B \
  --namespace my-namespace \
  --harness inference-perf \
  --workload shared_prefix_synthetic.yaml \
  --experiments experiments/optimized-baseline.yaml
```

### tiered-prefix-cache

**File:** `experiments/tiered-prefix-cache.yaml`

Evaluates how prefix group count and system prompt length affect performance under tiered (CPU-offloaded) prefix caching. Measures cache utilization and latency as the working set changes relative to the cache tier size.

| Property | Value |
|----------|-------|
| Harness | `inference-perf` |
| Profile | `shared_prefix_synthetic.yaml` |
| Design type | Full factorial |
| Run treatments | 6 |

**Factors:**

| Factor | Profile key | Levels | Description |
|--------|------------|--------|-------------|
| num_groups | `data.shared_prefix.num_groups` | 40, 60 | Prefix groups competing for cache |
| system_prompt_len | `data.shared_prefix.system_prompt_len` | 8000, 5000, 1000 | Shared prompt length (tokens) |

**Treatments:** 2 x 3 = 6 (full factorial: `grp40-splen8k`, `grp40-splen5k`, `grp40-splen1k`, `grp60-splen8k`, `grp60-splen5k`, `grp60-splen1k`)

**Setup treatments:** 4 CPU block configurations (`numCpuBlocks`: 500, 1000, 2000, 5000). Setup constants: `model.maxModelLen=16000`, `model.blockSize=64`. Total matrix: 4 setup x 6 run = 24 runs.

**Full DoE experiment:**
```bash
llmdbenchmark --spec tiered-prefix-cache experiment \
  --experiments experiments/tiered-prefix-cache.yaml
```

**Run-only:**
```bash
llmdbenchmark --spec tiered-prefix-cache run \
  --endpoint-url http://10.131.0.42:80 \
  --model Qwen/Qwen3-32B \
  --namespace my-namespace \
  --harness inference-perf \
  --workload shared_prefix_synthetic.yaml \
  --experiments experiments/tiered-prefix-cache.yaml
```

### precise-prefix-cache-routing

**File:** `experiments/precise-prefix-cache-aware.yaml`

Evaluates how prefix group count and system prompt length affect performance under different prefix-cache-aware routing strategies. Measures how well each routing plugin steers requests to replicas that already have the relevant prefix cached.

| Property | Value |
|----------|-------|
| Harness | `inference-perf` |
| Profile | `shared_prefix_synthetic.yaml` |
| Design type | Full factorial |
| Run treatments | 6 |

**Factors:** Same as tiered-prefix-cache (`num_groups` x `system_prompt_len`).

**Treatments:** 2 x 3 = 6 (full factorial, same treatment names as tiered-prefix-cache)

**Setup treatments:** 3 routing plugin configurations (`default`, `prefix-cache-estimate-config`, `prefix-cache-tracking-config`). Setup constants: `model.maxModelLen=16000`, `model.blockSize=64`. Total matrix: 3 setup x 6 run = 18 runs.

**Full DoE experiment:**
```bash
llmdbenchmark --spec precise-prefix-cache-routing experiment \
  --experiments experiments/precise-prefix-cache-aware.yaml
```

**Run-only:**
```bash
llmdbenchmark --spec precise-prefix-cache-routing run \
  --endpoint-url http://10.131.0.42:80 \
  --model Qwen/Qwen3-32B \
  --namespace my-namespace \
  --harness inference-perf \
  --workload shared_prefix_synthetic.yaml \
  --experiments experiments/precise-prefix-cache-aware.yaml
```

### pd-disaggregation

**File:** `experiments/pd-disaggregation.yaml`

Measures how a disaggregated prefill-decode architecture handles increasing concurrency. Concurrency and prompt count scale proportionally (1:10 ratio) to keep per-worker load constant while increasing system pressure, producing a load curve from idle through saturation.

| Property | Value |
|----------|-------|
| Harness | `vllm-benchmark` |
| Profile | `random_concurrent.yaml` |
| Design type | Proportional scaling |
| Run treatments | 6 |

**Factors:**

| Factor | Profile key | Levels | Description |
|--------|------------|--------|-------------|
| max-concurrency | `max-concurrency` | 1, 8, 32, 64, 128, 256 | Concurrent in-flight requests |
| num-prompts | `num-prompts` | 10, 80, 320, 640, 1280, 2560 | Total prompts (= concurrency x 10) |

**Factor relationship:** `num-prompts = max-concurrency * 10`. This proportional scaling isolates the effect of concurrency on throughput and tail latency.

**Treatments:** 6 proportional pairs (`conc1`, `conc8`, `conc32`, `conc64`, `conc128`, `conc256`)

**Setup treatments:** 9 stack topologies (6 modelservice + 3 standalone) varying deploy method, decode/prefill replicas, and tensor parallelism. Total matrix: 9 setup x 6 run = 54 runs.

**Full DoE experiment:**
```bash
llmdbenchmark --spec pd-disaggregation experiment \
  --experiments experiments/pd-disaggregation.yaml
```

**Run-only:**
```bash
llmdbenchmark --spec pd-disaggregation run \
  --endpoint-url http://10.131.0.42:80 \
  --model meta-llama/Llama-3.1-8B-Instruct \
  --namespace my-namespace \
  --harness vllm-benchmark \
  --workload random_concurrent.yaml \
  --experiments experiments/pd-disaggregation.yaml
```

### Writing Custom Experiments

To create a custom experiment, follow this structure:

1. **Identify factors** -- which profile parameters will you vary?
2. **Choose levels** -- what values will each factor take?
3. **Decide on design type** -- full factorial (all combinations), fractional, or proportional?
4. **Identify constants** -- what parameters are held fixed?
5. **Generate treatments** -- enumerate the factor-level combinations

```yaml
experiment:
  name: my-rate-sweep
  description: Sweep request rate to find saturation point
  harness: inference-perf
  profile: sanity_random.yaml

design:
  type: single_factor
  factors:
    - name: request_rate
      key: load.stages.0.rate
      levels: [1, 5, 10, 20, 50]
      unit: req/s

treatments:
  - name: rate-1
    load.stages.0.rate: 1
  - name: rate-5
    load.stages.0.rate: 5
  - name: rate-10
    load.stages.0.rate: 10
  - name: rate-20
    load.stages.0.rate: 20
  - name: rate-50
    load.stages.0.rate: 50
```

Save to `experiments/my-rate-sweep.yaml` and run:

```bash
llmdbenchmark --spec gpu run \
  --harness inference-perf \
  --workload sanity_random.yaml \
  --experiments experiments/my-rate-sweep.yaml
```

---

## Run Modes

### Full Pipeline Run

Runs the benchmark as part of the full standup-run-teardown pipeline:

```bash
llmdbenchmark --spec gpu standup run teardown
```

Steps 00-10 execute in sequence. The endpoint is auto-detected from the stood-up stack.

### Run-Only Mode

Targets an already-running model-serving endpoint without requiring a prior standup:

```bash
llmdbenchmark --spec gpu run \
  --endpoint-url http://10.0.0.1:80 \
  --model facebook/opt-125m \
  --harness inference-perf \
  --workload sanity_random.yaml \
  --namespace my-namespace
```

Step 02 (detect_endpoint) uses the provided URL directly instead of querying Kubernetes services.

#### Finding the Endpoint of a Running Stack

If you stood up a stack earlier (or someone else did) and need the endpoint URL for run-only mode, use these kubectl commands:

**Standalone deployment** (vLLM pod with a Service):

```bash
# Find the service created by llmdbenchmark standup
kubectl get service -l stood-up-from=llm-d-benchmark -n <NAMESPACE>

# Get the ClusterIP and port
kubectl get service -l stood-up-from=llm-d-benchmark -n <NAMESPACE> \
  -o jsonpath='http://{.items[0].spec.clusterIP}:{.items[0].spec.ports[0].port}'
```

**ModelService deployment** (Gateway + InferencePool):

```bash
# Find the gateway address
kubectl get gateway infra-llmdbench-inference-gateway -n <NAMESPACE> \
  -o jsonpath='{.status.addresses[0].value}'

# The port is typically 80 (HTTP) or 443 (HTTPS)
# Check for HTTPS by looking at the gateway listeners:
kubectl get gateway infra-llmdbench-inference-gateway -n <NAMESPACE> -o json \
  | jq '.spec.listeners[].name'
# If any listener is named "https", use port 443; otherwise port 80
```

**Quick model check** (verify the endpoint is serving):

```bash
# Replace HOST:PORT with the values from above
curl http://<HOST>:<PORT>/v1/models
```

**OpenShift route** (if deployed on OpenShift):

```bash
kubectl get route llmdbench-inference-gateway-route -n <NAMESPACE> \
  -o jsonpath='https://{.spec.host}'
```

Then use the discovered URL:

```bash
llmdbenchmark --spec gpu run \
  --endpoint-url http://10.131.0.42:80 \
  --model meta-llama/Llama-3.1-8B \
  --namespace my-namespace \
  --harness inference-perf \
  --workload sanity_random.yaml
```

### Skip Mode (Result Collection)

Skips the benchmark execution and only collects results from a previous run:

```bash
llmdbenchmark --spec gpu run --skip
```

Steps 00-07 are skipped. Only steps 08 (collect_results), 09 (upload_results), and 10 (cleanup) execute. This is useful when pods completed overnight or when re-collecting results.

### Debug Mode

Deploys harness pods with `sleep infinity` instead of the benchmark command. Pods stay running indefinitely for manual inspection:

```bash
llmdbenchmark --spec gpu run --debug
```

You can then `kubectl exec` into the pod to run benchmarks manually. Step 10 (cleanup) is skipped in debug mode to keep pods alive.

### Dry-Run Mode

Logs all commands without touching the cluster:

```bash
llmdbenchmark --spec gpu run --dry-run
```

Every step prints what it *would* do without creating any Kubernetes resources.

---

## CLI Reference

### `experiment` subcommand

The `experiment` command automates the full setup × run treatment matrix:

| Flag | Short | Type | Default | Description |
|------|-------|------|---------|-------------|
| `--experiments` | `-e` | string | (required) | Experiment YAML with `setup` and `treatments` sections |
| `--namespace` | `-p` | string | (from plan) | Kubernetes namespace |
| `--methods` | `-t` | string | (from plan) | Deploy method |
| `--models` | `-m` | string | (from plan) | Models to deploy |
| `--kubeconfig` | `-k` | string | (from env) | Kubeconfig path |
| `--parallel` | | int | `4` | Max parallel stacks |
| `--monitoring` | `-f` | flag | false | Enable metrics scraping |
| `--harness` | `-l` | string | (from experiment) | Harness name |
| `--workload` | `-w` | string | (from experiment) | Profile name |
| `--stop-on-error` | | flag | false | Abort on first setup treatment failure |
| `--skip-teardown` | | flag | false | Leave stacks running for debugging |

### `run` subcommand

All flags for the `run` subcommand:

| Flag | Short | Type | Default | Description |
|------|-------|------|---------|-------------|
| `--model` | `-m` | string | (from plan) | Override model name |
| `--harness` | `-l` | string | `inference-perf` | Harness name |
| `--workload` | `-w` | string | `sanity_random.yaml` | Profile template filename |
| `--experiments` | `-e` | string | (none) | Path to experiments YAML file |
| `--overrides` | `-o` | string | (none) | Comma-separated key=value overrides |
| `--output` | `-r` | string | `local` | Output destination (`local`, `gs://...`, `s3://...`) |
| `--parallelism` | `-j` | int | `1` | Number of parallel pods per treatment |
| `--wait-timeout` | | int | `3600` | Max seconds to wait for pod completion |
| `--debug` | `-d` | flag | false | Deploy with `sleep infinity` |
| `--skip` | `-z` | flag | false | Skip execution, only collect results |
| `--endpoint-url` | `-U` | string | (auto-detected) | Direct endpoint URL (run-only mode) |
| `--dataset` | `-x` | string | (none) | Dataset URL/path override |
| `--step` | | string | (all) | Run specific step(s) only (e.g. `--step 4-6`) |
| `--dry-run` | `-n` | flag | false | Log commands without executing |
| `--namespace` | `-p` | string | (from plan) | Kubernetes namespace |
| `--compress` / `--no-compress` | | flag | true | Compress each result set on the PVC before collection (benchmark reports, `run_metadata.yaml` and `experiment-summary.yaml` stay plain) |
| `--compress-level` | | int | `10` | zstd compression level |

---

## Adding a New Harness

Adding a new benchmark tool requires **only file additions** -- no Python code changes. The pipeline auto-discovers harness scripts and profiles from the filesystem.

### Checklist

- [ ] Create entry-point script in `workload/harnesses/`
- [ ] Create profile directory in `workload/profiles/{name}/`
- [ ] Create at least one profile template (`.yaml.in`)
- [ ] Make the script executable (`chmod +x`)
- [ ] (Optional) Update `defaults.yaml` to set as new default harness
- [ ] (Optional) Install the benchmark tool in the container image

### Step 1: Create the Entry-Point Script

Create `workload/harnesses/{name}-llm-d-benchmark.sh`:

```bash
#!/usr/bin/env bash

# Create results directory
echo "Using experiment result dir: $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
mkdir -p "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"

# Read the profile from the ConfigMap mount
PROFILE="${LLMDBENCH_RUN_WORKSPACE_DIR}/profiles/{name}/${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}"

# Run your benchmark tool
start=$(date +%s.%N)
your-benchmark-tool --config "$PROFILE" \
  > >(tee -a "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stdout.log") \
  2> >(tee -a "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stderr.log" >&2)
RC=$?
stop=$(date +%s.%N)

# Capture timing metadata
export LLMDBENCH_HARNESS_START=$(date -d "@${start}" --iso-8601=seconds)
export LLMDBENCH_HARNESS_STOP=$(date -d "@${stop}" --iso-8601=seconds)
export LLMDBENCH_HARNESS_DELTA=PT$(echo "$stop - $start" | bc)S

exit $RC
```

The naming convention is `{harness_name}-{executable}`. The default executable is `llm-d-benchmark.sh`, configured via `harness.executable` in `defaults.yaml`.

### Step 2: Create Profile Templates

Create `workload/profiles/{name}/` and add at least a `sanity_random.yaml.in`:

```yaml
# workload/profiles/my-tool/sanity_random.yaml.in
#
# Use REPLACE_ENV_* tokens for values injected at runtime.
# See PROFILE_TOKENS in llmdbenchmark/utilities/profile_renderer.py
# for the full token registry.

model: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
endpoint: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
# ... your tool-specific configuration
```

The profile format is entirely tool-specific -- whatever YAML your benchmark tool expects. The only requirement is using `REPLACE_ENV_*` tokens for values that change per stack/run.

### Step 3: Make Executable

```bash
chmod +x workload/harnesses/{name}-llm-d-benchmark.sh
```

### Step 4: Test

```bash
# Sanity check with dry-run first
llmdbenchmark --spec gpu run --harness {name} --workload sanity_random.yaml --dry-run

# Real run
llmdbenchmark --spec gpu run --harness {name} --workload sanity_random.yaml
```

### How Auto-Discovery Works

No Python code changes are needed because:

- **Step 05** packages *all* files in `workload/harnesses/` into the `llmdbench-harness-scripts` ConfigMap automatically
- **Step 04** looks for profiles in `workload/profiles/{harness_name}/` based on the `--harness` flag
- **Step 06** constructs the pod command as `/workspace/harnesses/{harness_name}-{executable}` using the harness name and `harness.executable` from config

### (Optional) Set as Default Harness

To make your harness the default instead of `inference-perf`, update `config/templates/values/defaults.yaml`:

```yaml
harness:
  name: my-tool                  # ← your harness name
  profile: sanity_random.yaml    # ← default profile
  executable: llm-d-benchmark.sh # ← script suffix (usually unchanged)
```

Or override per-scenario in a scenario file, or at runtime with `--harness my-tool`.

### (Optional) Adding a New REPLACE_ENV Token

If your harness needs a runtime value that doesn't exist yet:

1. Add the token to `PROFILE_TOKENS` in `llmdbenchmark/utilities/profile_renderer.py`:

   ```python
   PROFILE_TOKENS: dict[str, TokenDef] = {
       # ... existing tokens ...
       "LLMDBENCH_MY_CUSTOM_VALUE": TokenDef(
           config_path="mySection.myKey",  # dotted path into defaults.yaml
           description="Description of what this value is",
       ),
   }
   ```

2. Use `REPLACE_ENV_LLMDBENCH_MY_CUSTOM_VALUE` in your profile templates.

3. If the value has no defaults.yaml counterpart (runtime-only), set `config_path=None` and pass it via `runtime_values` in step_04.

---

## Adding a New Profile

To add a new workload profile for an existing harness:

1. Create a `.yaml.in` file in `workload/profiles/{harness_name}/`:

   ```yaml
   # Example: workload/profiles/inference-perf/my_custom_workload.yaml.in
   load:
     type: constant
     stages:
     - rate: 100
       duration: 300
   api:
     type: completion
     streaming: true
   server:
     type: vllm
     model_name: REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL
     base_url: REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL
   data:
     type: random
     input_distribution:
       min: 100
       max: 1000
       mean: 500
       std_dev: 100
       total_count: 10000
     output_distribution:
       min: 50
       max: 500
       mean: 200
       std_dev: 50
       total_count: 10000
   ```

2. Run with `--workload my_custom_workload.yaml`:

   ```bash
   llmdbenchmark --spec gpu run --workload my_custom_workload.yaml
   ```

   The `.in` suffix is automatically stripped; you reference profiles by their rendered filename.

3. For experiment sweeps, use `--experiments` to vary parameters across treatments without creating separate profile files.

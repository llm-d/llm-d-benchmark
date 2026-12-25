# llm-d-benchmark

[![Release Status](https://img.shields.io/badge/Version-0.6-yellow)](https://github.com/llm-d/llm-d/releases)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![Join Slack](https://img.shields.io/badge/Join_Slack-blue?logo=slack)](https://llm-d.ai/slack)
[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-benchmark.svg?type=shield)](https://app.fossa.com/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-benchmark?ref=badge_shield)

[![.github/workflows/ci-nightly-benchmark-build-image.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-build-image.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-build-image.yaml)

|                            | Google Kubernetes Engine      | Coreweave Kubernetes Services | OpenShift |
|----------------------------|:-----------------------------:|:-----------------------------:|:---------:|
| Standalone                 | [![.github/workflows/ci-nightly-benchmark-gke-standalone.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-gke-standalone.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-gke-standalone.yaml) | [![.github/workflows/ci-nightly-benchmark-cks-standalone.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-cks-standalone.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-cks-standalone.yaml) | [![.github/workflows/ci-nightly-benchmark-ocp-standalone.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-ocp-standalone.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-ocp-standalone.yaml) |
| Modelservice               | [![.github/workflows/ci-nightly-benchmark-gke-modelservice.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-gke-modelservice.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-gke-modelservice.yaml) | [![.github/workflows/ci-nightly-benchmark-cks-modelservice.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-cks-modelservice.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-cks-modelservice.yaml) | [![.github/workflows/ci-nightly-benchmark-ocp-modelservice.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-ocp-modelservice.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-ocp-modelservice.yaml) |
| Fast Model Actuation        | NA                            |                            NA | [![.github/workflows/ci-nightly-benchmark-ocp-fma.yaml](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-ocp-fma.yaml/badge.svg)](https://github.com/llm-d/llm-d-benchmark/actions/workflows/ci-nightly-benchmark-ocp-fma.yaml)|
| Kustomize                  | NA                            |                             NA |        NA |

This repository provides an automated workflow for benchmarking LLM inference using the `llm-d` stack. It includes tools for deployment, experiment execution, data collection, and teardown across multiple environments and deployment styles.

> [!TIP]
> We acknowledge many users are still utilizing our previous (now deprecated) library, and to make the transition easier, we still have that library available. It can be found in our [v0.5.2](https://github.com/llm-d/llm-d-benchmark/tree/v0.5.2) version tag.

### Main Goal

Provide a single source of automation for repeatable and reproducible experiments and performance evaluation on `llm-d`:

- **Declarative lifecycle**: All infrastructure, workloads, and experiments render into reviewable YAML before provisioning.
- **End-to-end automation**: A single `llmdbenchmark` CLI covers standup, benchmarking, result collection, and teardown.
- **Reproducibility**: A deterministic config merge chain (`defaults.yaml` to scenario to CLI overrides) captures the exact configuration in each workspace. Any result traces back to its inputs.
- **Structured experiments**: Built-in Design of Experiments (DoE) support automates parameter sweeps across both infrastructure and workload configurations.
- **Multiple harnesses**: Swap between [inference-perf](https://github.com/kubernetes-sigs/inference-perf), [guidellm](https://github.com/vllm-project/guidellm.git), [vllm-benchmark](https://github.com/vllm-project/vllm.git), and others with a CLI flag (`-l`).
- **Post-deployment validation**" Per-scenario smoketests verify that deployed pod configurations match what the scenario defines -- resources, parallelism, env vars, probes, routing, and vLLM flags.

## Prerequisites

Please refer to the official [llm-d prerequisites](https://github.com/llm-d/llm-d/blob/main/README.md#pre-requisites) for the most up-to-date requirements.
For the client setup, the provided `install.sh` will install the necessary tools.

### Administrative Requirements

Deploying the llm-d stack requires **cluster-level admin** privileges, as you will be configuring cluster-level resources.
However, the scripts can be executed by **namespace-level admin** users, as long as the [Kubernetes infrastructure components](https://github.com/llm-d-incubation/llm-d-infra) are configured and the **target namespace already exists**.

## Getting Started

### Install

The install script supports both [uv](https://docs.astral.sh/uv/) and the standard `python3 -m venv` for virtual environment creation. When run interactively, it will prompt you to choose; in non-interactive mode (e.g. curl pipe), it auto-selects uv if your system Python is missing or older than 3.14. You can also pass `--uv` or `--no-uv` to skip the prompt.

**Quick install (one-liner):**

```bash
curl -sSL https://raw.githubusercontent.com/llm-d/llm-d-benchmark/main/install.sh | bash
cd llm-d-benchmark
source .venv/bin/activate
llmdbenchmark --version
```

**Or clone manually:**

```bash
git clone https://github.com/llm-d/llm-d-benchmark.git
cd llm-d-benchmark
./install.sh              # or: --uv / --no-uv
source .venv/bin/activate
llmdbenchmark --version
```

**Install a specific branch:**

```bash
curl -sSL https://raw.githubusercontent.com/llm-d/llm-d-benchmark/main/install.sh | \
  LLMDBENCH_BRANCH=main bash
```

The install script auto-detects if the repo is present -- if not, it clones it first. It creates a virtualenv, validates system tools (kubectl, helm, Python 3.14+), and installs the `llmdbenchmark` package. See [Installation](#installation) for manual install and flags.

> [!TIP]
> The last line of output from `llmdbenchmark standup` shows the workspace path where all rendered configs, manifests, and results are stored.

### Pick your path: with or without Accelerators

Two supported entry points depending on what you have access to:

**🖥️ No Accelerators  / No Cluster Access - Utilize a Kind Quickstart**

Run the full `standup -> smoketest -> run -> teardown` lifecycle on a local [Kind](https://kind.sigs.k8s.io/) cluster using a simulated inference engine. No accelerators, no cloud account, no cluster operator required. It uses the same `cicd/kind` scenario that CI runs on every PR, so if it works locally it works in CI.

- **Requirements:** Docker (or Podman/Colima) with **4 CPUs / 8 GiB RAM** and Python 3.14+
- **Continue with Quick Start Guide:** [Quickstart on Kind](docs/quickstart.md) (or try the simpler [EPP+KEDA Saturation Autoscaling](docs/workload-variant-autoscaler.md) guide)

**🚀 Access to Compute cluster with Accelerators - full pipeline**

Deploy against a Kubernetes cluster with Accelerators (OpenShift, GKE, EKS, CKS, Intel XPU, etc.). Use one of the built-in specs or a well-lit path guide tuned for your hardware.

- **Requirements:** cluster admin to install infra  (or utilize an namespace admin with infra pre-installed), kubeconfig, compute nodes
- **Continue below** with [Choose a specification](#choose-a-specification) and [Deploy and benchmark](#deploy-and-benchmark-full-pipeline)

### Choose a specification

Every command takes a `--spec` that selects the configuration for your cluster and GPU type. Specs are Jinja2 templates under `config/specification/`:

```bash
--spec gpu                                      # NVIDIA GPU setup (config/specification/examples/gpu.yaml.j2)
--spec guides/optimized-baseline                # optimized baseline guide (formerly inference-scheduling)
--spec guides/workload-autoscaling              # optimized baseline + WVA autoscaling
--spec guides/epp-keda-saturation               # optimized baseline + direct EPP+KEDA autoscaling (no WVA controller)
--spec examples/multi-model-optimized-baseline  # multi-model optimized baseline: N pools, 1 gateway, 1 shared HTTPRoute
--spec pd-disaggregation                       # prefill-decode disaggregation guide
...
--spec /full/path/to/my-spec.yaml.j2            # custom spec
```

If the name is ambiguous or not found, the CLI lists all available specs and exits.

### Deploy and benchmark (full pipeline)

Stand up the `llm-d` stack, run a quick sanity benchmark, and tear down:

```bash
# Preview what would be deployed (no cluster changes)
llmdbenchmark --spec gpu --dry-run standup

# Deploy for real
llmdbenchmark --spec gpu standup

# Run a sanity benchmark against the deployed endpoint
llmdbenchmark --spec gpu run -l inference-perf -w sanity_random.yaml

# Change a knob without a full teardown + standup
llmdbenchmark --spec gpu update -p my-namespace --set decode.replicas=4

# Tear down when done
llmdbenchmark --spec gpu teardown
```

> [!NOTE]
> `--dry-run` renders all manifests and logs every command that *would* execute, without touching the cluster. Use it to review before deploying.

Each command renders Kubernetes manifests from your spec's templates and defaults, then applies them. The workspace directory captures rendered configs, manifests, and results for later inspection.

### Deploy multiple models behind one gateway

The `multi-model-optimized-baseline` scenario is the
[optimized-baseline](config/scenarios/guides/optimized-baseline.yaml) guide
deployed N times: N models under a single gateway, each with its own EPP +
InferencePool + decode Deployment, behind one HTTPRoute with N backendRefs:

```bash
# Standup - renders two stacks (qwen3-06b, llama-31-8b), installs shared
# infra once, deploys a per-model Helm release for each.
llmdbenchmark --spec examples/multi-model-optimized-baseline standup -p my-namespace

# Smoketest - runs stack-by-stack (sequential), hitting each pool at its
# routing prefix (/qwen3-06b/v1/models, /llama-31-8b/v1/models).
llmdbenchmark --spec examples/multi-model-optimized-baseline smoketest -p my-namespace

# Run - iterates every stack, each harness pod targets its own pool's endpoint.
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p my-namespace

# See what's deployed: list detected endpoints + copy-paste run commands.
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p my-namespace --list-endpoints

# Benchmark just one pool (no --endpoint-url needed - auto-resolves):
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p my-namespace \
  --stack qwen3-06b \
  -l inference-perf -w sanity_random.yaml

# Teardown - removes both stacks and the shared infra.
llmdbenchmark --spec examples/multi-model-optimized-baseline teardown -p my-namespace
```

Stack names (`qwen3-06b`, `llama-31-8b`) double as path prefixes on the
shared HTTPRoute (`/qwen3-06b/v1/...`, `/llama-31-8b/v1/...`). Pick short
descriptive names in your own scenario - `--list-endpoints` prints the
rendered URLs so you rarely have to type them manually.

#### Discovering what's deployed (`--list-endpoints`)

After standup, `--list-endpoints` detects each pool's routing URL, prints a
copy-paste-ready table, and exits without launching any harness pods:

```bash
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p my-namespace --list-endpoints
```

```
📋 Detected endpoints:
  STACK        MODEL                      ENDPOINT URL
  -----------  -------------------------  ------------------------------
  qwen3-06b    Qwen/Qwen3-0.6B            http://10.1.2.3:80/qwen3-06b
  llama-31-8b  unsloth/Meta-Llama-3.1-8B  http://10.1.2.3:80/llama-31-8b

💡 Copy-paste to benchmark one pool:

  # qwen3-06b - Qwen/Qwen3-0.6B
  llmdbenchmark --spec examples/multi-model-optimized-baseline run \
    --namespace my-namespace \
    --endpoint-url http://10.1.2.3:80/qwen3-06b \
    --model Qwen/Qwen3-0.6B \
    -l <harness> -w <workload.yaml> -j <parallel-pods>
  ...
```

#### Example Targeting a single pool (`--stack`)

`--stack NAME` restricts any lifecycle command to one pool (or a
comma-separated subset). Endpoint URL auto-resolves for the selected
stack - no need to pass `--endpoint-url` manually:

```bash
# Benchmark qwen3-06b only with guidellm, two parallel harness pods
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p my-namespace \
  --stack qwen3-06b \
  -l guidellm \
  -w sanity_random.yaml \
  -j 2
```

Breakdown of the Example:

- `--stack qwen3-06b` filters per-stack steps to that pool. Endpoint
  detection (step 03) runs only for that stack and auto-resolves to
  `http://<gateway>:80/qwen3-06b` - including the routing prefix - so every
  downstream step targets the qwen3-06b InferencePool.
- `-l guidellm` selects the guidellm harness
  ([workload/harnesses/guidellm-llm-d-benchmark.sh](workload/harnesses/guidellm-llm-d-benchmark.sh)).
- `-j 2` launches two guidellm pods hitting the same endpoint. Both pods
  run the same treatment (`-w`) but write to distinct result
  subdirectories (`{experiment_id}_1`, `{experiment_id}_2`) on the
  workload PVC.

Want to compare pools side-by-side? Launch two invocations in parallel
shells (different `--workspace` each):

```bash
# Terminal 1 - --workspace is a global option, placed before the subcommand
llmdbenchmark --spec examples/multi-model-optimized-baseline --workspace /tmp/run-qwen run -p my-namespace \
  --stack qwen3-06b \
  -l guidellm -w sanity_random.yaml -j 2 &

# Terminal 2 (or same shell, backgrounded)
llmdbenchmark --spec examples/multi-model-optimized-baseline --workspace /tmp/run-llama run -p my-namespace \
  --stack llama-31-8b \
  -l guidellm -w sanity_random.yaml -j 2
```

`--stack` also works on `standup`, `smoketest`, and `teardown`. Same
flag, same semantics - restrict execution to the named subset of stacks
without editing the scenario YAML. Scenario-wide steps (namespace
creation, admin prereqs, shared infra) always run; only the per-stack
steps (06+ for standup) are filtered.

```bash
# Standup only pool qwen3-06b from the multi-model scenario - shared
# infra (istio, Gateway, model PVC) installs normally, but only
# qwen3-06b's ms/gaie resources get created.
llmdbenchmark --spec examples/multi-model-optimized-baseline standup -p my-namespace \
  --stack qwen3-06b

# Standup two named pools out of a larger scenario:
llmdbenchmark --spec examples/multi-model-optimized-baseline standup -p my-namespace \
  --stack qwen3-06b,llama-31-8b

# Tear down just one pool later, leaving the other running:
llmdbenchmark --spec examples/multi-model-optimized-baseline teardown -p my-namespace \
  --stack qwen3-06b
```

Unknown stack names fail loudly with a list of valid ones.

When `--stack NAME` selects exactly one stack, `-m/--models` scopes to
that stack only - sibling stacks keep their scenario-defined models.
Handy for "rerun pool A against a different model" without touching pool
B:

```bash
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p my-namespace \
  --stack qwen3-06b \
  --model meta-llama/Llama-3.2-3B \
  -l inference-perf -w sanity_random.yaml
```

Without `--stack`, `-m` applies to every stack and emits a warning.

Add a third model by copying a stack block in
[`config/scenarios/examples/multi-model-optimized-baseline.yaml`](config/scenarios/examples/multi-model-optimized-baseline.yaml)
and changing `name` + `model`. Scenario-wide config (gateway class, shared
HTTPRoute, EPP plugin config, Envoy and InferencePool tuning) lives in the
top-level `shared:` block and is inherited by every stack. See the
developer guide's
[Multi-Stack Scenarios](docs/developer-guide.md#multi-stack-scenarios-and-the-shared-block)
section for the merge semantics.

### Change a knob on a running stack (`update`)

Changing one vLLM flag or one EPP plugin parameter does not need a `teardown` +
`standup`. `update` re-renders the plan and re-applies only the standup steps
that own the changed config, so a vLLM knob rolls the serving pods without
re-downloading weights or touching PVCs and CRDs:

```bash
# Restart the serving pods with a new replica count
llmdbenchmark --spec gpu update -p my-namespace --set decode.replicas=4

# Restart only the endpoint picker
llmdbenchmark --spec gpu update -p my-namespace --set router.epp.replicas=2

# Preview the re-apply without touching the cluster
llmdbenchmark --spec gpu update -p my-namespace --set decode.replicas=4 --dry-run
```

A change that cannot be applied in place (`model`, `storage`, `namespace`,
`downloadJob`, ...) is refused, naming the key and why; `--force` applies it
anyway. The flags of the original standup are read back from an in-cluster
ConfigMap and reused, so they need not be repeated. See
[llmdbenchmark/update/README.md](llmdbenchmark/update/README.md).

### Benchmark an existing endpoint (run-only mode)

Already have a model-serving endpoint running? Skip deployment entirely:

```bash
llmdbenchmark --spec gpu run \
  --endpoint-url http://10.131.0.42:80 \
  --model meta-llama/Llama-3.1-8B \
  --namespace my-namespace \
  --harness inference-perf \
  --workload sanity_random.yaml
```

This uses the same harness, profile rendering, and result collection pipeline -- just without the standup and teardown phases.

> [!TIP]
> `run` can also be used in debug mode (`-d` / `--debug`) which starts the harness pod with `sleep infinity` so you can exec into it and run commands interactively. See [this example](docs/tutorials/run/run_interactively_example.md).

See [workload/README.md](workload/README.md) for the full experiment file format and all pre-built experiments, as well as advanced functionality. Worked examples for sweeping the EPP plugins config (`router.epp.pluginsConfigFile`) and the Kubernetes pod scheduler (`schedulerName`) -- including the kustomize propagation caveat and a dry-run verification one-liner -- live under [workload/README.md#sweeping-epp-plugins-config-routerepppluginsconfigfile](workload/README.md#sweeping-epp-plugins-config-routerepppluginsconfigfile).

## Next Steps

| Topic | Where to look |
|-------|---------------|
| Configuration system, defaults, scenarios, overrides | [config/README.md](config/README.md) |
| Multi-model scenarios and the `shared:` block | [docs/multi-model.md](docs/multi-model.md), [config/README.md](config/README.md#method-1-scenario-file-recommended-for-deployment-specific-config), [developer-guide](docs/developer-guide.md#multi-stack-scenarios-and-the-shared-block) |
| Workload-variant-autoscaler & EPP+KEDA saturation autoscaling | [docs/workload-variant-autoscaler.md](docs/workload-variant-autoscaler.md) |
| Serving capacity R and pending-aware scaling (`make calibrate-serving-capacity`, `make pending-aware-standup`) | [docs/serving-capacity.md](docs/serving-capacity.md) |
| Workloads, harnesses, profiles, experiments | [workload/README.md](workload/README.md) |
| Standup phase, deployment methods, step details | [llmdbenchmark/standup/README.md](llmdbenchmark/standup/README.md) |
| Smoketests, per-scenario validation, adding validators | [llmdbenchmark/smoketests/README.md](llmdbenchmark/smoketests/README.md) |
| Run phase, benchmark execution, result collection | [llmdbenchmark/run/README.md](llmdbenchmark/run/README.md) |
| Teardown phase and deep clean | [llmdbenchmark/teardown/README.md](llmdbenchmark/teardown/README.md) |
| Design of Experiments (DoE) orchestration | [llmdbenchmark/experiment/README.md](llmdbenchmark/experiment/README.md) |
| Plan-phase rendering pipeline | [llmdbenchmark/parser/README.md](llmdbenchmark/parser/README.md) |
| Execution framework and step contribution guide | [llmdbenchmark/executor/README.md](llmdbenchmark/executor/README.md) |
| CLI reference (all flags, env vars) | [CLI Reference](#cli-reference) below |

---

## Prerequisites

Please refer to the official [llm-d prerequisites](https://github.com/llm-d/llm-d/blob/main/README.md#pre-requisites) for the most up-to-date requirements.

### System Requirements

- **Python 3.14+**
- **kubectl** -- Kubernetes CLI
- **helm** (>= 4.x) -- Helm package manager
- **curl**, **git** -- Standard system tools
- **helmfile** (>= 1.5) -- Required for modelservice deployments. Older
  helmfile is incompatible with Helm 4 (it probes helm with the removed
  `helm version --client` flag and panics). `./install.sh` installs the
  pinned Helm 4 / helmfile combination for you.
- **oc** (optional) -- Required for OpenShift clusters (either `kubectl` or `oc` must be present)
- **podman** (optional) -- Fallback for resolving `:auto` image tags when the
  registry cannot be queried directly

### Administrative Requirements

> [!IMPORTANT]
> Deploying the llm-d stack requires **cluster-level admin** privileges for configuring cluster-level resources. **Namespace-level admin** users can run the tool if [Kubernetes infrastructure components](https://github.com/llm-d-incubation/llm-d-infra) are configured and the target namespace already exists. Use `--non-admin` to skip admin-only steps; it also sets `router.monitoring.prometheus.auth.enabled=false` (that option creates a cluster-scoped ClusterRoleBinding), so no extra `--set` is needed. An explicit `--set` of the same key still takes precedence.

## Installation

### Quick Install (recommended)

```bash
# One-liner -- auto-clones if needed
curl -sSL https://raw.githubusercontent.com/llm-d/llm-d-benchmark/main/install.sh | bash
cd llm-d-benchmark
source .venv/bin/activate
```

Or manually:

```bash
git clone https://github.com/llm-d/llm-d-benchmark.git
cd llm-d-benchmark
./install.sh              # or: --uv / --no-uv
source .venv/bin/activate
```

The install script:

1. Creates a Python virtual environment at `.venv/` (via [uv](https://docs.astral.sh/uv/) or `python3 -m venv` - see [Install](#install))
2. Validates Python 3.14+ and pip
3. Checks for required system tools (curl, git, kubectl or oc, helm, helmfile)
4. Installs the `helm-diff` plugin (required by helmfile)
5. Installs `llmdbenchmark` and `planner` (from [llm-d-planner](https://github.com/llm-d-incubation/llm-d-planner))
6. Verifies all Python packages are importable

### Manual Install w/o Install Script

```bash
git clone https://github.com/llm-d/llm-d-benchmark.git
cd llm-d-benchmark
python3 -m venv .venv && source .venv/bin/activate
pip install -e ./benchmark-report
pip install -e .
pip install "git+https://github.com/llm-d-incubation/llm-d-planner.git@v0.1.0"
```

### Verify Installation

```bash
llmdbenchmark --version
```

## CLI Reference

### Global Options

| Flag | Env Var | Description |
|------|---------|-------------|
| `--spec SPEC` | `LLMDBENCH_SPEC` | Specification name or path (bare name, category/name, or full path) |
| `--workspace DIR` / `--ws` | `LLMDBENCH_WORKSPACE` | Workspace directory for outputs (default: temp dir) |
| `--base-dir DIR` / `--bd` | `LLMDBENCH_BASE_DIR` | Base directory for templates/scenarios (default: `.`) |
| `--non-admin` / `-i` | `LLMDBENCH_NON_ADMIN` | Skip admin-only steps and disable router Prometheus auth (`router.monitoring.prometheus.auth.enabled=false`) |
| `--dry-run` / `-n` | `LLMDBENCH_DRY_RUN` | Generate YAML without applying to cluster |
| `--verbose` / `-v` | `LLMDBENCH_VERBOSE` | Enable debug logging |
| `--quiet-plan` / `--no-quiet-plan` | `LLMDBENCH_QUIET_PLAN` | Suppress the per-file plan-rendering narration on the console -- the `Rendered: <file>` lines, image overrides and per-stack banners -- replacing it with a one-line summary of what was rendered and where. **On by default** for `standup`, `smoketest`, `teardown`, `run` and `experiment`, where the render is an implicit prelude; **off by default** for `plan`, whose output it is. The detail is never lost: it is written to `<workspace>/logs/` at `DEBUG` either way. `--verbose` overrides this and always shows the full narration. See [Quieting the plan-rendering output](#quieting-the-plan-rendering-output). |
| `--run-description TEXT` | `LLMDBENCH_DESCRIPTION_TEXT` | Human-readable label for the run, recorded as `run.description` in the benchmark report. Defaults to `<model> [<experiment id>]`. Also settable as `description.text` under a scenario's `common:` (or top-level `shared:`) block, or per treatment in an experiment. |
| `--run-keywords LIST` | `LLMDBENCH_DESCRIPTION_KEYWORDS` | Comma-separated tags recorded as `run.keywords`. Never auto-populated; omitted entirely when unset. Also settable as `description.keywords` in the same places. |
| `--compress` / `--no-compress` | `LLMDBENCH_COMPRESS` | Compress output (default: on). Each result set is compressed on the PVC before collection, so the archive rather than the raw tree crosses the tunnel; nothing is compressed on the driver. Benchmark reports, run metadata, experiment summaries, per-request data and selected autoscaling metrics stay plain at their original paths; everything else lives in `workspace.tar.zst`. `--no-compress` keeps a fully plain tree. See [Compressed output](#compressed-output). |
| `--compress-level N` | `LLMDBENCH_COMPRESS_LEVEL` | zstd level (default: 10, the speed/size knee). Raise for archival runs: level 16 costs roughly an order of magnitude more wall clock, for a size gain that measured between 6% and 12% on real result data. |
| `--cluster-config FILE` / `--cc` | | YAML of cluster-specific overrides (storage class, service account, ...), deep-merged on top of the scenario. Not committed -- each user keeps their own. See [openshift-setup.md](docs/openshift-setup.md). |
| `--set KEY=VALUE` | `LLMDBENCH_SET` | Scenario override(s) as `[stack:]dotted.key=value`, comma-separated and repeatable. Deep-merged on top of the scenario, so a variant differing in a few fields needs no separate YAML file. Prefix with a stack name or glob to scope it in a multi-stack scenario. Available on every subcommand that renders templates. **Distinct from `run`/`experiment`'s `-o`, which overrides the workload profile — the two can be combined.** See [standup.md](docs/standup.md#overriding-scenario-values-from-the-cli---set). |
| `--version` | | Show version |

### Plan Options

| Flag | Env Var | Description |
|------|---------|-------------|
| `-p NS` | `LLMDBENCH_NAMESPACE` | Namespace(s) to render into the plan |
| `-m MODELS` | `LLMDBENCH_MODELS` | Model to render the plan for |
| `-t METHODS` | `LLMDBENCH_METHODS` | Deployment method (`standalone`, `modelservice`) |
| `--gateway-class CLASS` | `LLMDBENCH_GATEWAY_CLASS` | Override the scenario's `gateway.className`. Accepted on the modelservice path: `none`, `epponly` (alias `standalone`), `istio`, `agentgateway`, `gke`, `data-science-gateway-class`. `none` exposes decode vLLM directly through a plain Service with no Gateway, EPP, Envoy, or routing proxy. Ignored when the active deploy method is `kustomize`, `standalone`, or `fma`. |
| `-f` / `--monitoring` | | Enable monitoring in rendered templates (PodMonitor, EPP verbosity) |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path (used for cluster resource auto-detection) |

### Standup Options

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s STEPS` | | Step filter (e.g., `0,1,5` or `1-7`) |
| `-c FILE` | `LLMDBENCH_SCENARIO` | Scenario file |
| `-m MODELS` | `LLMDBENCH_MODELS` | Models to deploy |
| `-p NS` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t METHODS` | `LLMDBENCH_METHODS` | Deployment methods (`standalone`, `modelservice`) |
| `--gateway-class CLASS` | `LLMDBENCH_GATEWAY_CLASS` | Override the scenario's `gateway.className`. See [Plan Options](#plan-options) for accepted values and method-aware behavior. |
| `-r NAME` | `LLMDBENCH_RELEASE` | Helm release name |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `--parallel N` | `LLMDBENCH_PARALLEL` | Max parallel stacks (default: 4) |
| `--stack NAME[,NAME...]` | `LLMDBENCH_STACK` | Restrict per-stack execution to the named subset. Useful in multi-stack scenarios (e.g. `examples/multi-model-optimized-baseline`) to re-deploy a single pool without touching siblings. Unknown names fail loudly. |
| `--monitoring` | `LLMDBENCH_MONITORING` | Enable PodMonitor creation and EPP verbosity during standup |
| `--skip-smoketest` | | Skip automatic smoketest after standup completes |
| `--affinity` | `LLMDBENCH_AFFINITY` | Node affinity / tolerations label |
| `--annotations` | `LLMDBENCH_ANNOTATIONS` | Extra annotations for deployed resources |
| `--wva` | `LLMDBENCH_WVA` | Workload Variant Autoscaler config |
| `--epp-keda-saturation` | `LLMDBENCH_EPP_KEDA_SATURATION` | Direct EPP+KEDA saturation autoscaling (controller-free) |
| `--set KEY=VALUE` | `LLMDBENCH_SET` | Scenario override(s) -- see [Global Options](#global-options). E.g. `--set kustomize.acceleratorBackend=gpu/sglang` or `--set 'llama-31-8b:decode.replicas=4'`. |

### Teardown Options

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s STEPS` | | Step filter |
| `-m MODELS` | `LLMDBENCH_MODELS` | Model that was deployed (for resource name resolution) |
| `-t METHODS` | `LLMDBENCH_METHODS` | Methods to tear down (`standalone`, `modelservice`) |
| `--gateway-class CLASS` | `LLMDBENCH_GATEWAY_CLASS` | Override the scenario's `gateway.className` if teardown re-renders. See [Plan Options](#plan-options) for accepted values. |
| `-r NAME` | `LLMDBENCH_RELEASE` | Helm release name (default: `llmdbench`) |
| `-d` / `--deep` | `LLMDBENCH_DEEP_CLEAN` | Deep clean: delete ALL resources in both namespaces |
| `-p NS` | `LLMDBENCH_NAMESPACE` | Comma-separated namespaces (model,harness) |
| `--stack NAME[,NAME...]` | `LLMDBENCH_STACK` | Restrict teardown to the named subset. Useful for removing one pool from a multi-stack scenario while leaving siblings in place. |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |

### Experiment Options

| Flag | Env Var | Description |
|------|---------|-------------|
| `-e FILE` | `LLMDBENCH_EXPERIMENTS` | Experiment YAML with setup and run treatments (required) |
| `-p NS` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t METHODS` | `LLMDBENCH_METHODS` | Deploy method |
| `--gateway-class CLASS` | `LLMDBENCH_GATEWAY_CLASS` | Override the scenario's `gateway.className` during standup. See [Plan Options](#plan-options) for accepted values. |
| `-m MODELS` | `LLMDBENCH_MODELS` | Models to deploy |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `--parallel N` | `LLMDBENCH_PARALLEL` | Max parallel stacks (default: 4) |
| `-f` / `--monitoring` | | Enable monitoring during standup and run phases |
| `-l HARNESS` | `LLMDBENCH_HARNESS` | Harness name |
| `-w PROFILE` | `LLMDBENCH_WORKLOAD` | Workload profile |
| `-o OVERRIDES` | `LLMDBENCH_OVERRIDES` | **Workload profile** parameter overrides (`param=value,...`). For *scenario* overrides use the global `--set`; a `setup.treatments` value beats `--set` on the same key. |
| `-r DEST` | `LLMDBENCH_OUTPUT` | Results destination (local, gs://, s3://) |
| `-j N` | `LLMDBENCH_PARALLELISM` | Parallel harness pods |
| `--wait-timeout N` | `LLMDBENCH_WAIT_TIMEOUT` | Seconds to wait for harness completion |
| `-x DATASET` | `LLMDBENCH_DATASET` | Dataset URL for harness replay (`s3://` for inference-perf trace replay, see [Replaying traces from S3](docs/run.md#replaying-traces-from-s3)) |
| `-d` / `--debug` | `LLMDBENCH_DEBUG` | Debug mode: start harness pods with sleep infinity |
| `--stop-on-error` | | Abort on first setup treatment failure |
| `--skip-teardown` | | Leave stacks running for debugging |

### Run Options

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s STEPS` | | Step filter (e.g., `0,1,5` or `2-6`) |
| `-m MODEL` | `LLMDBENCH_MODEL` | Model name override (e.g. facebook/opt-125m) |
| `-p NS` | `LLMDBENCH_NAMESPACE` | Namespaces (deploy,benchmark) |
| `-t METHODS` | `LLMDBENCH_METHODS` | Deploy method used during standup |
| `--gateway-class CLASS` | `LLMDBENCH_GATEWAY_CLASS` | Override the scenario's `gateway.className` if the run phase re-renders templates for setup overrides. See [Plan Options](#plan-options) for accepted values. |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `-l HARNESS` | `LLMDBENCH_HARNESS` | Harness name (inference-perf, guidellm, vllm-benchmark) |
| `-w PROFILE` | `LLMDBENCH_WORKLOAD` | Workload profile YAML |
| `--workload-file-path FILE` | `LLMDBENCH_WORKLOAD_FILE_PATH` | Local workload profile file path |
| `-e FILE` | `LLMDBENCH_EXPERIMENTS` | Experiment treatments YAML for parameter sweeping |
| `-o OVERRIDES` | `LLMDBENCH_OVERRIDES` | **Workload profile** parameter overrides (`param=value,...`). For *scenario* overrides use the global `--set` -- on `run` the two are separate flags. |
| `-r DEST` | `LLMDBENCH_OUTPUT` | Results destination (local, gs://, s3://) |
| `-j N` | `LLMDBENCH_PARALLELISM` | Parallel harness pods |
| `-U URL` | `LLMDBENCH_ENDPOINT_URL` | Explicit endpoint URL (run-only mode) |
| `-c FILE` | | Run config YAML (run-only mode) |
| `--generate-config` | | Generate config and exit |
| `-x DATASET` | `LLMDBENCH_DATASET` | Dataset URL for harness replay (`s3://` for inference-perf trace replay, see [Replaying traces from S3](docs/run.md#replaying-traces-from-s3)) |
| `--wait-timeout N` | `LLMDBENCH_WAIT_TIMEOUT` | Seconds to wait for harness completion |
| `--run-budget SECONDS` | `LLMDBENCH_RUN_BUDGET` | Overall run budget; stops the harness when it runs out and exits 124 |
| `--monitoring` | | Enable metrics scraping and EPP log capture during benchmark |
| `-q` / `--serviceaccount` | `LLMDBENCH_SERVICE_ACCOUNT` | Service account name for harness pods |
| `-g` / `--envvarspod` | `LLMDBENCH_HARNESS_ENVVARS_TO_YAML` | Comma-separated env var names to propagate into harness pod |
| `-z` / `--skip` | `LLMDBENCH_SKIP` | Skip execution, only collect existing results |
| `-d` / `--debug` | `LLMDBENCH_DEBUG` | Debug mode: start harness pods with sleep infinity |
| `--stack NAME[,NAME...]` | `LLMDBENCH_STACK` | Restrict the benchmark to the named subset of stacks. Endpoint URL auto-resolves for the selected stack - no need for `--endpoint-url`. When `--stack` selects exactly one stack, `-m/--models` scopes to that stack only. |
| `--list-endpoints` | | Detect per-stack endpoint URLs, print a copy-paste table of `llmdbenchmark run` invocations, and exit without launching any harness pods. Useful after `standup` to discover what's deployed. |

### Smoketest Options

Run post-deployment validation independently against an already-deployed stack.

```bash
llmdbenchmark --spec gpu smoketest -p my-namespace
llmdbenchmark --spec gpu smoketest -p my-namespace -s 2   # config validation only
```

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s STEPS` | | Step filter (e.g., `0,1,2` or `0-2`) |
| `-p NS` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t METHODS` | `LLMDBENCH_METHODS` | Deployment methods (standalone, modelservice, fma) |
| `--gateway-class CLASS` | `LLMDBENCH_GATEWAY_CLASS` | Override the scenario's `gateway.className` if the smoketest re-renders templates. See [Plan Options](#plan-options) for accepted values. |
| `-k FILE` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `--parallel N` | `LLMDBENCH_PARALLEL` | Max parallel stacks (default: 4). Smoketest pins this to 1 regardless - parallel probes across stacks are confusing. |
| `--stack NAME[,NAME...]` | `LLMDBENCH_STACK` | Restrict smoketest to the named subset of stacks. |

Smoketests also run automatically after `standup` unless `--skip-smoketest` is passed. See [llmdbenchmark/smoketests/README.md](llmdbenchmark/smoketests/README.md) for details on what each step validates.

### Environment Variables

Every CLI flag can be set via a `LLMDBENCH_*` environment variable (see tables above). The priority chain is:

1. **CLI flag** (highest) -- explicitly passed on the command line
2. **Environment variable** -- exported in the user's shell
3. **Rendered config** (lowest) -- defaults.yaml + scenario YAML

This is useful for CI/CD pipelines, `.bashrc` configuration, or migrating from the original bash-based workflow.

```bash
# Example: set common defaults via env vars, override per-run via CLI
export LLMDBENCH_SPEC=guides/optimized-baseline
export LLMDBENCH_NAMESPACE=my-team-ns
export LLMDBENCH_KUBECONFIG=~/.kube/my-cluster

# These use the env vars above; --dry-run overrides nothing, just adds a flag
llmdbenchmark standup --dry-run
llmdbenchmark standup                          # live deploy to my-team-ns
llmdbenchmark standup -p override-ns           # CLI wins over env var
```

Boolean env vars accept `1`, `true`, or `yes` (case-insensitive). Active `LLMDBENCH_*` overrides are logged at startup for debugging.

### Quieting the plan-rendering output

`standup`, `smoketest`, `teardown`, `run` and `experiment` all render the plan
before they do anything else. That render narrates itself in detail -- one line
per template, plus image overrides and per-stack banners -- which for a typical
scenario is 40+ lines *per stack*, enough to push the phase output you are
actually watching off the screen.

By default those commands now print a two-line summary instead:

```text
✅ Plan rendered: 40 manifest(s) across 1 stack(s) -> /.../workspace/plan
📝 Per-file render detail suppressed (--no-quiet-plan or -v to show; always recorded in /.../workspace/logs)
```

`plan` is the exception -- the render narration *is* that command's output, so
it stays verbose by default.

Nothing is thrown away. The suppressed lines are demoted to `DEBUG`, not
dropped, so they are still written to `<workspace>/logs/llmdbenchmark-stdout.log`.
Warnings and errors from the render are never quieted.

```bash
# full narration on a lifecycle command (one-off)
llmdbenchmark standup --spec gpu --no-quiet-plan

# ... or for a whole shell / CI job
export LLMDBENCH_QUIET_PLAN=false

# just the summary from `plan`, when you only want the files on disk
llmdbenchmark plan --spec gpu --quiet-plan

# --verbose always wins and shows everything
llmdbenchmark -v standup --spec gpu
```

Precedence: `--quiet-plan` / `--no-quiet-plan` > `LLMDBENCH_QUIET_PLAN` >
per-command default, with `--verbose` overriding all three.

### Compressed output

Output is compressed by default (`--no-compress` opts out). A result set is dominated by
native harness JSON -- `per_request_lifecycle_metrics.json` alone reaches ~1.5 GB per run --
and the pipeline is **generate, compress, copy**:

* the harness pod produces every per-result-set artifact (reports, summaries,
  stage-clipped metrics) *before* anything is compressed;
* each result set is then compressed in place **on the PVC**, so the archive rather than the
  raw tree crosses the apiserver exec tunnel. This is a transfer speedup as much as a storage
  one, and it composes with `--data-collect fast`. It also still runs under
  `--data-collect skip`, which copies nothing down: the archive is what a later
  `kubectl cp` -- or `--validate-failures` reading the PVC over `exec` -- picks up;
* the archive is copied down as-is. Nothing is compressed, expanded, or re-analysed on the
  driver.

The one exception is `--data-collect fast` for a set that was *not* compressed on the PVC
(`--no-compress`, `--no-pvc`, or no zstd in the pod): the stream then uses zstd (gzip without
it) only to cross the tunnel, and the driver decodes it on arrival. The collected tree is plain.

A small keep-plain set is left as real files so the collected tree stays usable without
touching the archive:

```
<workspace>/
├── latest -> <user>-<timestamp>/
└── <user>-<timestamp>/
    ├── plan/<scenario>/                       # teardown reads it live
    └── results/<experiment_id>/
        ├── benchmark_report_v0.2,_*.yaml      # plain
        ├── run_metadata.yaml                  # plain
        ├── per_request_lifecycle_metrics.json # plain
        ├── metrics/processed/                 # plain
        │   ├── autoscaler_timeseries.json
        │   └── replica_status*.json
        └── workspace.tar.zst                  # everything else
```

The benchmark reports and `run_metadata.yaml` are
what `results_store` globs off the live filesystem to resolve a run's uid/model/hardware, and
`experiment-summary.yaml` is a DoE run's only index. `per_request_lifecycle_metrics.json` is the
raw per-request data that load-versus-supply analysis needs, and it stays plain so
`--data-collect results` can fetch it without the rest of the set. The autoscaler time series
and replica status files also stay plain so they can be compared with the request data locally.

Everything else -- the other JSON, logs including the raw Prometheus snapshots, metric
summaries, CSV, HTML, traces -- lives in `workspace.tar.zst`, and every component that reads
one of those goes through the archive rather than requiring a plain copy: summary extraction,
the failure validator, and the FMA comparison table. The `eval-containers` reports and run
summary are built next to the tasks: in the cluster before compression, or on the
nok8s host, which does not compress. CI's log-dump steps read through `util/dump_result_file.sh`.

Inspect an archive without expanding it:

```bash
tar -I zstd -tf workspace.tar.zst                        # list contents
tar -I zstd -xOf workspace.tar.zst ./logs/stdout.log     # one member to stdout
tar -I zstd -xf workspace.tar.zst                        # expand in place
```

Grep one member through `-xOf` as above. Piping the whole archive does not work: the tar
padding reads as binary, so plain `grep` prints nothing and `grep -a` prints the
surrounding tar block rather than the matching line. Level 10 is the default because it
is the speed/size knee; `--compress-level` raises it for archival runs.

`zstd` must be present in the benchmark image. Images predating it are detected by a probe
and fall back to plain collection with a warning, never a failure. Compression is also
skipped when the harness did not finish (a wait timeout, or `--wait-timeout 0`), since
deleting files the harness may still be writing is not recoverable.

`llmdbenchmark results add <path>` and UID lookups behave identically on a compressed and an
uncompressed workspace: the plain files stay at `results/<experiment_id>/`, and `plan/`, which
the store reads the scenario name from, is never touched.

## Architecture

The tool operates in three phases, each composed of numbered steps executed by a shared [`StepExecutor`](llmdbenchmark/executor/README.md) framework.

### [Config Override Chain](config/README.md#config-override-chain)

Values flow through a merge pipeline during the plan phase:

![Config Override Chain](docs/images/config-override-chain.svg)

Steps read from the rendered `config.yaml` and never define their own fallback defaults. If a required key is missing from the rendered config, the step raises a clear error. This ensures `defaults.yaml` is the single source of truth for all default values. Environment variables (`LLMDBENCH_*`) sit between scenario overrides and CLI flags in the priority chain.

See [config/README.md](config/README.md) for the full configuration reference, including [how to override values](config/README.md#how-to-override-values).

### [Deployment Methods](llmdbenchmark/standup/README.md#deployment-methods)

The standup phase supports two deployment paths:

- **standalone** -- Direct Kubernetes Deployments and Services for each model (step 06)
- **modelservice** -- Helm-based deployment with gateway infrastructure, GAIE, and LWS support (steps 07-09)

Both paths share steps 00-05 (infrastructure, namespaces, secrets) and step 10 (smoketest).

### [Standup Steps](llmdbenchmark/standup/README.md)

| Step | Name | Scope | Description |
|------|------|-------|-------------|
| 00 | ensure_infra | Global | Validate dependencies, cluster connectivity, kubeconfig |
| 02 | admin_prerequisites | Global | Admin prerequisites (CRDs, gateway, LWS, namespaces) |
| 03 | workload_monitoring | Global | Workload monitoring, node resource discovery |
| 04 | model_namespace | Per-stack | Model namespace (PVCs, secrets, download job) |
| 05 | harness_namespace | Per-stack | Harness namespace (PVC, data access pod, preprocess) |
| 06 | standalone_deploy | Per-stack | Standalone vLLM deployment (Deployment + Service) |
| 07 | deploy_setup | Per-stack | Helm repos and gateway infrastructure (helmfile) |
| 08 | deploy_router | Per-stack | llm-d router (EPP + provider resources) deployment |
| 09 | deploy_modelservice | Per-stack | Modelservice deployment (helmfile + LWS) |
| 10 | smoketest | Per-stack | Health check, inference test, per-scenario config validation |
| 11 | inference_test | Per-stack | Sample inference request with demo curl command |

### [Run Steps](llmdbenchmark/run/README.md)

| Step | Name | Scope | Description |
|------|------|-------|-------------|
| 00 | preflight | Global | Validate cluster connectivity and run-phase prerequisites |
| 01 | cleanup_previous | Global | Remove leftover harness pods from previous runs |
| 02 | harness_namespace | Global | Prepare the harness namespace, and the workload PVC and data access pod unless `--no-pvc` |
| 03 | detect_endpoint | Per-stack | Discover or accept the model-serving endpoint |
| 04 | verify_model | Per-stack | Verify the expected model is served at the endpoint |
| 05 | render_profiles | Per-stack | Render workload profile templates with runtime values |
| 06 | create_profile_configmap | Per-stack | Create profile and harness-scripts ConfigMaps |
| 07 | deploy_harness | Per-stack | Deploy harness pod(s) and execute the full treatment cycle |
| 08 | wait_completion | Per-stack | Wait for harness pod(s) to complete |
| 09 | collect_results | Per-stack | Collect results from PVC to local workspace |
| 10 | upload_results | Global | Upload results to cloud storage (safety-net bulk upload) |
| 11 | cleanup_post | Global | Clean up harness pods and ConfigMaps |
| 12 | analyze_results | Global | Build any benchmark report the harness pod did not build |

### [Teardown Steps](llmdbenchmark/teardown/README.md)

| Step | Name | Description | Condition |
|------|------|-------------|-----------|
| 00 | preflight | Validate cluster connectivity, load config | Always |
| 01 | uninstall_helm | Uninstall Helm releases, delete routes and jobs | Modelservice only |
| 02 | clean_harness | Clean harness ConfigMaps, pods, secrets | Always |
| 03 | delete_resources | Delete namespaced resources (normal or deep) | Always |
| 04 | clean_cluster_roles | Clean cluster-scoped ClusterRoles/Bindings | Admin + modelservice only |

## Project Structure

```text
config/                       Declarative configuration (all plan-phase inputs)
    templates/
        jinja/                Jinja2 templates for Kubernetes manifests
        values/defaults.yaml  Base configuration with all anchored defaults
    scenarios/                Deployment overrides (guides/, examples/, cicd/)
    specification/            Specification templates (guides/, examples/, cicd/)

llmdbenchmark/                Python package
    cli.py                    Entry point, workspace setup, command dispatch
    config.py                 Plan-phase workspace configuration singleton

    interface/                CLI subcommand definitions (argparse)
        commands.py           Command enum (plan, standup, update, smoketest, run, teardown, experiment, results)
        env.py                Environment variable helpers for CLI defaults
        plan.py               Plan subcommand
        standup.py            Standup subcommand
        update.py             Update subcommand
        smoketest.py          Smoketest subcommand
        teardown.py           Teardown subcommand
        run.py                Run subcommand
        experiment.py         Experiment subcommand (DoE orchestration)
        results.py            Results subcommand

    parser/                   Plan-phase template rendering (see parser/README.md)
        render_specification.py   Specification file parsing and validation
        render_plans.py           Jinja2 template rendering engine
        render_result.py          Structured error tracking for renders
        config_schema.py          Pydantic config validation (typo/type detection)
        version_resolver.py       Auto-resolve image tags and chart versions
        cluster_resource_resolver.py  Auto-detect accelerator/network values

    experiment/               DoE experiment orchestration (see experiment/README.md)
        parser.py             Parse experiment YAML (setup + run treatments)
        summary.py            Per-treatment result tracking and summary output

    executor/                 Execution framework (see executor/README.md)
        step.py               Step ABC, Phase enum, result dataclasses
        step_executor.py      Step orchestrator (sequential + parallel)
        command.py            kubectl/helm/helmfile subprocess wrapper
        context.py            Shared state (ExecutionContext dataclass)
        protocols.py          Structural typing (LoggerProtocol)
        deps.py               System dependency checker

    smoketests/               Post-deployment validation (see smoketests/README.md)
        base.py               Health checks, inference tests, pod inspection helpers
        report.py             CheckResult / SmoketestReport tracking
        steps/                Smoketest step implementations (00-02)
        validators/           Per-scenario config validators

    standup/                  Standup phase (see standup/README.md)
        preprocess/           Scripts mounted as ConfigMaps in vLLM pods
        steps/                Step implementations (00-11)

    teardown/                 Teardown phase (see teardown/README.md)
        steps/                Step implementations (00-05)

    run/                      Run phase (see run/README.md)
        steps/                Step implementations (00-11)

    logging/                  Structured logger with emoji support, plus the QuietLogger console-quieting proxy (see logging/README.md)
    exceptions/               Error hierarchy (Template, Configuration, Execution)
    utilities/                Shared helpers (see utilities/README.md)
        cluster.py            Kubernetes connection, platform detection
        capacity_validator.py GPU capacity validation
        huggingface.py        HuggingFace model access checks
        endpoint.py           Endpoint discovery and model verification
        profile_renderer.py   Workload profile template rendering
        kube_helpers.py       Shared kubectl patterns (wait, collect, cleanup)
        cloud_upload.py       Unified cloud storage upload (GCS, S3)
        os/
            filesystem.py     Workspace and directory management
            platform.py       Host OS detection
```

See module-level READMEs for detailed documentation:

- [executor/README.md](llmdbenchmark/executor/README.md) -- Execution framework and step contribution guide
- [smoketests/README.md](llmdbenchmark/smoketests/README.md) -- Post-deployment validation and per-scenario config checking
- [standup/README.md](llmdbenchmark/standup/README.md) -- Standup phase details
- [run/README.md](llmdbenchmark/run/README.md) -- Run phase, benchmark execution, result collection
- [teardown/README.md](llmdbenchmark/teardown/README.md) -- Teardown phase details
- [experiment/README.md](llmdbenchmark/experiment/README.md) -- DoE experiment orchestration
- [parser/README.md](llmdbenchmark/parser/README.md) -- Plan-phase rendering pipeline
- [logging/README.md](llmdbenchmark/logging/README.md) -- Logger, stream separation, file logging
- [utilities/README.md](llmdbenchmark/utilities/README.md) -- Shared utilities, workspace architecture

## Well-Lit Path Guides

`llm-d-benchmark` supports all available [Well-Lit Path Guides](https://github.com/llm-d/llm-d/blob/main/guides/README.md). Each guide has a corresponding specification:

```bash
llmdbenchmark --spec guides/optimized-baseline standup  # Optimized baseline (formerly inference-scheduling)
llmdbenchmark --spec pd-disaggregation standup          # Prefill-decode disaggregation
llmdbenchmark --spec tiered-prefix-cache standup        # Tiered prefix cache
llmdbenchmark --spec precise-prefix-cache-routing standup # Precise prefix cache-aware routing
llmdbenchmark --spec wide-ep standup                    # Wide expert-parallel (DisaggregatedSet)
```

> [!WARNING]
> `wide-ep` requires RDMA/RoCE networking and LeaderWorkerSet (LWS) controller. Verify your cluster has working RDMA HCAs before deploying.

## Main Concepts

### Model ID Label

Kubernetes resource names derived from model IDs use a hashed `model_id_label` format: `{first8}-{sha256_8}-{last8}`. This keeps resource names within DNS length limits while remaining identifiable. The label is computed automatically during the plan phase and used in template rendering for deployment names, service names, and route names. See [config/README.md](config/README.md) for details.

### [Scenarios](docs/standup.md#scenarios)

Cluster-specific configuration: GPU model, LLM, and `llm-d` parameters. Scenarios are YAML files under `config/scenarios/` that override `defaults.yaml` for a particular deployment context.

### [Harnesses](docs/run.md#harnesses)

Load generators that drive benchmark traffic. Supported: [inference-perf](https://github.com/kubernetes-sigs/inference-perf), [guidellm](https://github.com/vllm-project/guidellm.git), [vllm benchmarks](https://github.com/vllm-project/vllm.git), [inferencemax](https://github.com/InferenceMAX/InferenceMAX.git), and nop (for model load time benchmarking).

### (Workload) [Profiles](docs/run.md#profiles)

Benchmark load specifications including LLM use case, traffic pattern, input/output distribution, and dataset. Found under [`workload/profiles`](./workload/profiles).

> [!IMPORTANT]
> The triplet `<scenario>`, `<harness>`, `<(workload) profile>`, combined with the standup/teardown capabilities, provides enough information to reproduce any single experiment.

### [Experiments](docs/doe.md)

Design of Experiments (DOE) files describing parameter sweeps across standup and run configurations. The `experiment` command automates the full setup x run treatment matrix -- standing up a different infrastructure configuration for each setup treatment, running all workload variations, tearing down, and producing a summary. See [llmdbenchmark/experiment/README.md](llmdbenchmark/experiment/README.md) for the full experiment lifecycle documentation.

### [Benchmark Report](benchmark-report/README.md)

Results are saved in the native format of each harness, as well as a universal Benchmark Report format (v0.1 and v0.2). The benchmark report is a standard data format describing the cluster configuration, workload, and results of a benchmark run. It acts as a common API for comparing results across different harnesses and configurations. See [benchmark-report/README.md](benchmark-report/README.md) for the full schema documentation and Python API.

### [Analysis](docs/analysis.md)

The analysis pipeline builds the benchmark reports inside the harness pod and embeds the Prometheus metrics into them, so the reports land on the workload PVC. For eval-containers, whose task image cannot build reports, a sidecar in each task pod builds them, and a summary pod writes one run-level report per treatment. The driver only rebuilds reports a pod did not build. To visualize results, use [llm-d-prism](https://github.com/llm-d/llm-d-prism), which `llmdbenchmark run` deploys in-cluster (`--no-prism` to opt out).

## Dependencies

- [llm-d-infra](https://github.com/llm-d-incubation/llm-d-infra.git)
- [llm-d-modelservice v0.4.14](https://github.com/llm-d/llm-d-model-service.git)
- [inference-perf](https://github.com/kubernetes-sigs/inference-perf)
- [guidellm](https://github.com/vllm-project/guidellm.git)
- [vllm](https://github.com/vllm-project/vllm.git)
- [inferencemax](https://github.com/InferenceMAX/InferenceMAX.git)

## News

- KubeCon/CloudNativeCon 2025 North America Talk "A Cross-Industry Benchmarking Tutorial for Distributed LLM Inference on Kubernetes", with the [accompanying tutorial](docs/tutorials/kubecon/README.md)
- `llm-d-benchmark` supports all available [Well-Lit Path Guides](https://github.com/llm-d/llm-d/blob/main/guides/README.md)
- Data from benchmarking experiments is made available on the [main project's Google Drive](https://drive.google.com/drive/folders/1sqnibn_mFlciV3-qZIFgZYmk-p9zemzH)

## Topics

<!-- TO BE UPDATED -->

- [Analysis Pipeline](docs/analysis.md)
- [Metrics Collection](docs/metrics_collection.md)
- [Benchmark Report](docs/benchmark_report.md)
- [Design of Experiments (DoE)](docs/doe.md)
- [Lifecycle](docs/lifecycle.md)
- [Run](docs/run.md)
- [Agentic evaluation (eval-containers)](docs/agentic_eval.md)
- [Benchmarking Agent (Agent Core)](docs/benchmarking-agent.md)
- [Running eval-containers on OpenShift](docs/openshift-setup.md)
- [Standup](docs/standup.md)
- [Kustomize deploy method](docs/kustomize.md)
- [Benchmarking SGLang](docs/sglang.md)
- [No-Kubernetes (nok8s) deploy method](docs/nok8s.md)
- [Reproducibility](docs/reproducibility.md)
- [Observability](docs/observability.md)
- [Quickstart](docs/quickstart.md)
- [Resource Requirements](docs/resource_requirements.md)
- [Autoscaling: WVA & EPP+KEDA Saturation](docs/workload-variant-autoscaler.md)
- [Serving Capacity (R)](docs/serving-capacity.md)
- [Upstream Versions](docs/upstream-versions.md)
- [FAQ](docs/faq.md)

## Testing

Unit tests live under `tests/` and run with `pytest`:

```bash
pytest tests/ -v
```

For integration testing against a live cluster, `util/test-scenarios.sh` runs standup/teardown cycles across scenarios:

```bash
util/test-scenarios.sh --stable     # Run known-stable scenarios
util/test-scenarios.sh --trouble    # Run scenarios that have had issues
util/test-scenarios.sh --all        # Run all scenarios
util/test-scenarios.sh --ms-only    # Modelservice scenarios only
util/test-scenarios.sh --sa-only    # Standalone scenarios only
```

See [tests/README.md](tests/README.md) for unit test details.

## Developing

- [Developer Guide](docs/developer-guide.md) -- How to add new steps, analysis modules, harnesses, scenarios, and experiments
- [Package Architecture](llmdbenchmark/README.md) -- Overview of the `llmdbenchmark` package structure and submodules

## Contribute

- [How to contribute](CONTRIBUTING.md), including development process and governance.
- See [Developer Guide](docs/developer-guide.md) for how to add new steps, harnesses, scenarios, and analysis modules.
- Join [Slack](https://llm-d.ai/slack) (`sig-benchmarking` channel) for cross-org development discussion.
- Bi-weekly contributor standup: Tuesdays 13:00 EST. [Calendar](https://calendar.google.com/calendar/u/0?cid=NzA4ZWNlZDY0NDBjYjBkYzA3NjdlZTNhZTk2NWQ2ZTc1Y2U5NTZlMzA5MzhmYTAyZmQ3ZmU1MDJjMDBhNTRiNEBncm91cC5jYWxlbmRhci5nb29nbGUuY29t) | [Meeting notes](https://docs.google.com/document/d/1njjeyBJF6o69FlyadVbuXHxQRBGDLcIuT7JHJU3T_og/edit?usp=sharing) | [Google group](https://groups.google.com/g/llm-d-contributors)

## License

Licensed under Apache License 2.0. See [LICENSE](LICENSE) for details.


[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-benchmark.svg?type=large)](https://app.fossa.com/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-benchmark?ref=badge_large)
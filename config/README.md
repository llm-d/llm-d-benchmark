# Configuration

All declarative configuration for `llmdbenchmark` lives in this directory. The three subdirectories correspond to the inputs consumed by the plan phase rendering pipeline.

## Table of Contents

- [Directory Layout](#directory-layout)
- [How the Pieces Fit Together](#how-the-pieces-fit-together)
- [Config Override Chain](#config-override-chain)
  - [Method 1: Scenario File](#method-1-scenario-file-recommended-for-deployment-specific-config)
  - [Method 2: Environment Variables](#method-2-environment-variables-for-shellci-defaults)
  - [Method 3: CLI Arguments](#method-3-cli-arguments-highest-priority-runtime-overrides)
    - [Overriding arbitrary scenario keys (`--set`)](#overriding-arbitrary-scenario-keys---set)
  - [Method 4: Experiment Treatments](#method-4-experiment-treatments-for-parameter-sweeps)
- [Templates](#templates)
  - [Jinja2 Templates](#templatesjinja)
  - [defaults.yaml](#templatesvaluesdefaultsyaml)
- [KV Transfer Configuration](#kv-transfer-configuration)
- [Resource Configuration](#resource-configuration)
  - [Ephemeral Storage](#ephemeral-storage)
  - [Network Resources (RDMA/InfiniBand)](#network-resources-rdmainfiniband)
  - [Accelerator Resources](#accelerator-resources)
- [Affinity Configuration](#affinity-configuration)
- [Scenario Organization](#scenario-organization)
- [vLLM Command Generation](#vllm-command-generation)
- [Context-Length-Aware Routing](#context-length-aware-routing)
- [Init Containers](#init-containers)
- [Harness Entrypoint Configuration](#harness-entrypoint-configuration)
- [Flow Control Configuration](#flow-control-configuration)
- [Monitoring and Metrics](#monitoring-and-metrics)
- [KEDA Autoscaling](#keda-autoscaling)
  - [Generic KEDA ScaledObjects (`keda`)](#generic-keda-scaledobjects-keda)
  - [Autoscaling Dry-Run (`eppKedaSaturation.dryRun`)](#autoscaling-dry-run-eppkedasaturationdryrun)
- [Container Images](#container-images)
  - [Image Config Paths](#image-config-paths)
  - [Which Template Uses Which Image](#which-template-uses-which-image)
  - [Fallback Chains](#fallback-chains)
  - [Overriding Images](#overriding-images)
- [Scenarios](#scenarios)
  - [Guide Scenarios](#scenariosguides)
  - [Example Scenarios](#scenariosexamples)
  - [CI/CD Scenarios](#scenarioscicd)
  - [Creating a New Scenario](#creating-a-new-scenario)
- [Specifications](#specifications)
  - [Required Fields](#required-fields)
  - [Optional Fields](#optional-fields)
  - [Specification Auto-Discovery](#specification-auto-discovery)
  - [The base_dir Variable](#the-base_dir-variable)
  - [Creating a New Specification](#creating-a-new-specification)
  - [Naming and Collisions](#naming-and-collisions)
  - [Experiments](#experiments)
  - [Available Specifications](#available-specifications)
- [Usage](#usage)

---

## Directory Layout

```text
config/
    templates/
        jinja/                  Jinja2 templates that produce Kubernetes manifests
            _macros.j2          Shared macros (vLLM command generation, etc.)
            01_pvc_workload-pvc.yaml.j2    ... through 23_wva-namespace.yaml.j2
        values/
            defaults.yaml       Base configuration with all anchored defaults

    scenarios/                  Deployment overrides (merged on top of defaults)
        guides/                 Well-lit-path guide scenarios
        examples/               Minimal working examples (cpu, gpu, spyre)
        cicd/                   CI/CD pipeline environments

    specification/              Plan specifications (entry points for the CLI)
        guides/                 Well-lit-path guide specifications
        examples/               Minimal working specifications
        cicd/                   CI/CD pipeline specifications
```

## How the Pieces Fit Together

![Rendering Pipeline](../docs/images/rendering-pipeline.svg)

## Config Override Chain

Values are merged in a strict priority order during the plan phase. Later sources override earlier ones:

![Config Override Chain](../docs/images/config-override-chain.svg)

The merged result is written as `config.yaml` inside each rendered stack directory. This is the **single source of truth** for all step execution. Steps never define their own fallback defaults -- they read from `config.yaml` using `_require_config()` and raise a clear error if a required key is missing.

### How to Override Values

#### Method 1: Scenario File (recommended for deployment-specific config)

Create a scenario YAML under `config/scenarios/` that overrides only the values you need:

```yaml
scenario:
  - name: "my-deployment"
    common:
      model:
        name: Qwen/Qwen3-32B
      namespace:
        name: my-namespace
    modelservice:
      enabled: true
      decode:
        replicas: 4
    standalone:
      enabled: false
    fma:
      enabled: false
```

Only the keys you specify are overridden. Everything else comes from `defaults.yaml`.
The `common` section is inherited by every standup method. Method-specific
settings belong under `standalone`, `modelservice`, or `fma`. Legacy flat
scenario keys remain supported for backward compatibility.

`modelservice.common` is distinct from the stack-level `common` section: it
is passed through as the modelservice Helm chart's `common` values block.

**Multi-stack scenarios - the `shared:` block.** The scenario file also
accepts an optional top-level `shared:` key that's merged into every stack
before the per-stack overrides. Use it to lift scenario-wide config out of
duplicated per-stack blocks. Per-stack still wins, so any stack can override
a shared value:

```yaml
shared:
  modelservice:
    enabled: true
    gateway: { className: istio }
  httpRoute:
    mode: shared
    name: multi-model-route
    pathPrefix: /{stack.name}
    rewriteTo: /
  router:
    epp: { pluginsConfigFile: "optimized-baseline-plugins.yaml", ... }

scenario:
  - name: pool-a
    model: { name: Qwen/Qwen3-0.6B, ... }
    decode: { replicas: 1 }
  - name: pool-b
    model: { name: unsloth/Meta-Llama-3.1-8B, ... }
    decode: { replicas: 1 }
```

Render-time conveniences that activate only when `len(scenario) >= 2`:

- `downloadJob.name` and `router.monitoring.secretName` are auto-suffixed
  with each stack's `model_id_label` so parallel download Jobs and
  sibling router Helm releases don't collide. Explicit overrides
  (in `defaults.yaml`, `shared:`, or per-stack) are preserved.
- `storage.modelPvc.name` is **not** suffixed - every stack writes weights
  to a distinct `model.path` subdirectory on one shared PVC. This matches
  how NVMe / local-directory storage classes are typically deployed and
  lets cached weights be reused across runs without per-model duplication.
- When `httpRoute.mode: shared`, [08_httproute.yaml.j2](templates/jinja/08_httproute.yaml.j2)
  renders a single HTTPRoute in the first stack with one backendRef per
  sibling stack; other stacks render an empty file.
- Step 04 iterates `context.rendered_stacks` so every stack with
  `modelservice.uriProtocol: pvc` (or standalone) runs a download Job
  against the shared PVC. Downloads run in parallel - total wall time
  ~ slowest model, not sum.

See [examples/multi-model-optimized-baseline.yaml](scenarios/examples/multi-model-optimized-baseline.yaml)
for a complete example and the developer guide's [Multi-Stack Scenarios](../docs/developer-guide.md#multi-stack-scenarios-and-the-shared-block)
section for the merge semantics.

**Example: GPU scenario with a custom vLLM image**

The GPU example uses standalone deployment, so the container image is set under `standalone.image` (not `images.vllm`, which is the fallback for modelservice deployments). See [Container Images](#container-images) for the full image config reference.

```yaml
scenario:
  - name: "gpu-custom-vllm"
    standalone:
      enabled: true
      image:
        repository: docker.io/vllm/vllm-openai
        tag: v0.8.5
      replicas: 1
      parallelism:
        tensor: 1
    namespace:
      name: my-gpu-ns
```

```bash
llmdbenchmark --spec gpu standup -c config/scenarios/my-gpu-custom.yaml
```

For modelservice deployments (e.g. `optimized-baseline`), override `images.vllm` instead:

```yaml
scenario:
  - name: "ms-custom-vllm"
    images:
      vllm:
        repository: ghcr.io/llm-d/llm-d-cuda
        tag: v0.5.0
```

The deployed image is recorded in the `llm-d-benchmark-standup-parameters` ConfigMap for audit.

#### Method 2: Environment Variables (for shell/CI defaults)

Export `LLMDBENCH_*` environment variables to set defaults without passing CLI flags every time. Env vars override scenario/defaults values but are themselves overridden by explicit CLI flags.

```bash
# Set common defaults in .bashrc or CI pipeline
export LLMDBENCH_SPEC=optimized-baseline
export LLMDBENCH_NAMESPACE=my-team-ns
export LLMDBENCH_KUBECONFIG=~/.kube/my-cluster
export LLMDBENCH_DRY_RUN=true

# Now run without repeating flags
llmdbenchmark standup
llmdbenchmark standup -p override-ns   # CLI -p wins over LLMDBENCH_NAMESPACE
```

Boolean env vars accept `1`, `true`, or `yes` (case-insensitive). See the [CLI Reference](../README.md#cli-reference) for the full mapping of flags to env var names. Active overrides are logged at startup.

#### Method 3: CLI Arguments (highest priority, runtime overrides)

CLI arguments override both defaults, scenario values, and environment variables:

```bash
# Override namespace
llmdbenchmark --spec my-spec.yaml.j2 standup -p my-namespace

# Override deployment method (standalone, modelservice, fma, kustomize, nok8s)
llmdbenchmark --spec my-spec.yaml.j2 standup -t standalone

# Override model
llmdbenchmark --spec my-spec.yaml.j2 standup -m "meta-llama/Llama-3.1-8B"

# Override Helm release name
llmdbenchmark --spec my-spec.yaml.j2 standup -r my-release

# Combine multiple overrides
llmdbenchmark --spec my-spec.yaml.j2 standup -p my-ns -t modelservice -r my-release
```

##### Overriding arbitrary scenario keys (`--set`)

The flags above cover the values that have a dedicated flag. **Any** key in
the merged config can be overridden with `--set`, using the same dotted
paths a scenario file uses. This is what makes a
near-duplicate scenario file unnecessary:

```bash
# One key -- the SGLang flavour of a guide, no second scenario file
llmdbenchmark --spec guides/optimized-baseline standup \
  -t kustomize -o kustomize.acceleratorBackend=gpu/sglang

# Several keys: comma-separated, or repeat the flag
llmdbenchmark --spec guides/pd-disaggregation standup \
  --set 'decode.replicas=2,prefill.replicas=4' \
  --set 'storage.modelPvc.size=2Ti'
```

Values are parsed as YAML, so `4`, `true`, `[a, b]` and `{x: 1}` mean what
they would in the scenario file. Commas inside `[]`, `{}` or quotes belong to
the value, not the separator. Because it is real YAML, `012` is octal 10 and
`1:30` is 90 -- quote the value (`"foo='012'"`) to keep it a string; a
warning is emitted whenever a value is read as something other than it looks.

Multi-line values are folded onto one line: real newlines in a plain scalar
collapse into spaces, which silently changes the meaning of a shell command.
Wrap the value in double quotes so `\n` is an escape --
`--set 'decode.vllm.customCommand="export FOO=1\nvllm serve /model-cache/x"'`
-- or, for a full multi-line `customCommand`, set it in the scenario file
instead; `--set` is best suited to single-line values.

Lists are assigned whole, never indexed: `vllmCommon.volumeMounts.0.name=x`
is rejected (it would silently replace the entire list) -- pass the full
list instead, `'vllmCommon.volumeMounts=[{name: x, mountPath: /x}]'`.

In a multi-stack scenario, prefix a key with a stack name (or an fnmatch
glob) to scope it; unprefixed applies to every stack:

```bash
# Different value per pool, both still deployed
llmdbenchmark --spec examples/multi-model-optimized-baseline standup \
  --set 'qwen3-06b:decode.replicas=4,llama-31-8b:decode.replicas=1'

# A common floor with one exception (exact name beats the global)
llmdbenchmark --spec examples/multi-model-optimized-baseline standup \
  --set 'decode.resources.limits.memory=64Gi' \
  --set 'llama-31-8b:decode.resources.limits.memory=32Gi'
```

A selector matching no stack is a hard error, not a silent no-op. Every
applied override is logged with its previous value
(`[llama-31-8b] Scenario override: decode.replicas: 1 -> 4`).

`--set` is available on every subcommand that renders templates
(`plan`, `standup`, `update`, `smoketest`, `run`, `teardown`, `experiment`) -- pass it
to each phase of a lifecycle, since they all re-render. `update` reuses the
standup's `--set` from the cluster, so it needs only what changes. Full reference:
[docs/standup.md](../docs/standup.md#overriding-scenario-values-from-the-cli---set).

> [!IMPORTANT]
> `--set` always means the **scenario**. On `run` and `experiment`,
> `-o/--overrides` is a **different** flag that overrides the workload
> profile; the two can be combined. `standup` has no workload profile, so
> it accepts `--set` only.

There is also `--cluster-config FILE`, which takes the same overrides as a
YAML mapping for values that are constant per cluster (storage class,
service account). `--set` wins over that file on a contested key. See
[docs/openshift-setup.md](../docs/openshift-setup.md).

#### Method 4: Experiment Treatments (for parameter sweeps)

Specification files can define experiments with setup and run treatments that generate multiple stacks with different parameter values:

```yaml
experiments:
  - name: "replica-sweep"
    attributes:
      - name: "setup"
        factors:
          - name: decode.replicas
            levels: [1, 2, 4]
        treatments:
          - decode.replicas: 1
          - decode.replicas: 2
          - decode.replicas: 4
```

Each treatment produces a separate rendered stack, enabling parallel deployment and comparison.

---

## Templates

### `templates/jinja/`

Jinja2 templates that produce Kubernetes resource definitions. Each template corresponds to a specific infrastructure component:

| Template | Output |
|----------|--------|
| `01_pvc_workload-pvc.yaml.j2` | Workload PVC for harness data |
| `02_pvc_model-pvc.yaml.j2` | Model storage PVC |
| `03_cluster-monitoring-config.yaml.j2` | OpenShift workload monitoring config |
| `04_download_job.yaml.j2` | Model download Job |
| `05_namespace_sa_rbac_secret.yaml.j2` | Namespace, ServiceAccount, RBAC, secrets |
| `06_pod_access_to_harness_data.yaml.j2` | Harness data access pod |
| `07_service_access_to_harness_data.yaml.j2` | Harness data access service |
| `08_httproute.yaml.j2` | HTTPRoute for inference gateway |
| `09_helmfile-gateway-provider.yaml.j2` | Helmfile for gateway provider (Istio/agentgateway) |
| `10_helmfile-main.yaml.j2` | Main helmfile (llm-d-infra, modelservice) |
| `11_infra.yaml.j2` | Infrastructure chart values |
| `12_router-values.yaml.j2` | llm-d router (EPP + InferencePool) Helm values |
| `13_ms-values.yaml.j2` | Modelservice Helm values |
| `14_standalone-deployment_yaml.j2` | Standalone vLLM Deployment |
| `15_standalone-service_yaml.j2` | Standalone vLLM Service |
| `16_pvc_extra-pvc.yaml.j2` | Extra PVCs (e.g., scratch space) |
| `17_standalone-podmonitor.yaml.j2` | Standalone PodMonitor for metrics |
| `18_podmonitor.yaml.j2` | Modelservice PodMonitor for metrics |
| `19_wva-kustomize.yaml.j2` | Workload Variant Autoscaler kustomize wrapper |
| `20_harness_pod.yaml.j2` | Benchmark harness pod |
| `21_prometheus-adapter-values.yaml.j2` | Prometheus adapter values |
| `22_prometheus-rbac.yaml.j2` | Prometheus RBAC resources |
| `23_wva-namespace.yaml.j2` | WVA namespace resources |
| `31_nok8s-epp-config.yaml.j2` | No-Kubernetes EPP (file-discovery) config |
| `32_nok8s-epp-endpoints.yaml.j2` | No-Kubernetes EPP endpoints (worker list) |
| `33_nok8s-envoy.yaml.j2` | No-Kubernetes Envoy bootstrap |
| `34_nok8s-containers.yaml.j2` | No-Kubernetes container launch spec (see [nok8s](../docs/nok8s.md)) |
| `_macros.j2` | Shared Jinja2 macros (vLLM command gen, etc.) |

Templates use Jinja2 conditionals to skip rendering when their feature is disabled. For example, standalone templates only render when `standalone.enabled` is `true` (and the `nok8s` templates only when `nok8s.enabled` is `true`). Steps check for empty rendered files via `_has_yaml_content()` and skip applying them.

### `templates/values/defaults.yaml`

The base configuration file containing every configurable parameter with sensible defaults. Uses YAML anchors extensively for DRY references across sections.

**Key sections:**

| Section | Purpose |
|---------|---------|
| `_anchors` | Reusable YAML anchors for ports, resources, probes, parallelism |
| `model` | Model identifiers, paths, cache settings |
| `namespace` | Deploy and harness namespace names |
| `release` | Helm release name prefix |
| `gateway` | Gateway class and provider configuration |
| `serviceAccount` | Service account name and configuration |
| `huggingface` | HuggingFace token, secret name, and enabled flag |
| `storage` | PVC sizes, storage class, download settings |
| `decode` | Decode pod configuration (replicas, resources, vLLM settings) |
| `prefill` | Prefill pod configuration (disabled by default) |
| `standalone` | Standalone deployment settings (disabled by default) |
| `modelservice` | Modelservice deployment settings (enabled by default) |
| `nok8s` | No-Kubernetes deployment settings (disabled by default) -- see [nok8s](../docs/nok8s.md) |
| `images` | Container image repositories, tags, and pull policies |
| `vllmCommon` | Shared vLLM settings (ports, KV transfer, flags, volumes, compile cache) |
| `harness` | Benchmark harness configuration (`harness.apiKeySecret`: Secret with the endpoint API key, see [run.md](../docs/run.md#endpoints-that-need-an-api-key); `harness.envFromSecrets`: pod variables read from Secrets, such as S3 credentials, see [run.md](../docs/run.md#replaying-traces-from-s3)) |
| `wva` | Workload Variant Autoscaler settings |
| `keda` | Generic KEDA ScaledObjects with configurable Prometheus auth (any cluster) |
| `control` | Context secret name |
| `lws` | LeaderWorkerSet configuration |
| `agentgateway` | agentgateway provider configuration |
| `openshiftMonitoring` | OpenShift-specific monitoring settings |
| `router` | llm-d-router chart values (EPP, tokenizer, inferencePool, monitoring) |

**YAML anchors:** The file uses anchors (`&name`) and aliases (`*name`) to ensure consistency. For example, `&vllm_service_port` is defined once as `8000` and referenced by `decode.vllm.servicePort`, `prefill.vllm.servicePort`, and `vllmCommon.inferencePort`.

## HuggingFace Configuration

The `huggingface` section controls authentication for downloading models from HuggingFace Hub.

| Field | Type | Default | Description |
|---|---|---|---|
| `huggingface.enabled` | `bool` | `true` | Enable HuggingFace authentication. Auto-set to `false` at render time when no token is found |
| `huggingface.token` | `str` | `""` | HuggingFace API token (typically set via `HF_TOKEN` or `LLMDBENCH_HF_TOKEN` env var) |
| `huggingface.secretName` | `str` | `hf-token` | Name of the Kubernetes secret storing the token |
| `huggingface.secretKey` | `str` | `HF_TOKEN` | Key within the secret |

When `huggingface.enabled` is `false`, the following are skipped:
- HuggingFace token secret creation in the model namespace
- `secretKeyRef` mount for `HF_TOKEN` on the download job/DaemonSet (`hf download` reads `HF_TOKEN` from the environment directly, no `hf auth login` step is run)
- `secretKeyRef` mounts for `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN` on vLLM and harness pods
- `authSecretName` on the ModelService CR

This allows public models (e.g. `facebook/opt-125m`) to be deployed without a token. Gated models (e.g. `meta-llama/Llama-3.1-8B`) require a valid token and will fail at the model access check if one is not provided.

The `enabled` flag is auto-computed during plan rendering by `_resolve_hf_token()` in `render_plans.py`. It checks `HF_TOKEN`, `LLMDBENCH_HF_TOKEN`, and the scenario YAML in that order.

## Config Variable Substitution

Scenario files support `${dotted.path}` references that are resolved at render time against the merged config. This avoids hard-coding values like model names in multiple places.

### Syntax

Use `${section.key}` to reference any scalar value in the config. The path must contain at least one dot - this distinguishes config variables from shell variables, which are left untouched.

| Pattern | Resolved? | Why |
|---|---|---|
| `${model.name}` | Yes | Dotted path -> config lookup |
| `${model.path}` | Yes | Dotted path -> config lookup |

### Available variables

Any scalar value in the merged config (defaults + scenario) can be referenced. Common examples:

| Variable | Resolves to | Example value |
|---|---|---|
| `${model.name}` | `model.name` | `facebook/opt-125m` |
| `${model.path}` | `model.path` | `models/facebook/opt-125m` |
| `${model.huggingfaceId}` | `model.huggingfaceId` | `facebook/opt-125m` |
| `${model.maxModelLen}` | `model.maxModelLen` | `32768` |
| `${namespace.name}` | `namespace.name` | `my-namespace` |

### Where to use

Config variables work in any string field in the scenario YAML, including fields that are normally passed through as raw text:

- `customCommand` - vLLM serve commands for decode/prefill/standalone
- `extraEnvVars` - environment variable values
- `pluginsCustomConfig` - inline EPP plugin configuration

### Example

```yaml
scenario:
  - name: my-scenario
    model:
      name: meta-llama/Llama-3.1-8B
      path: models/meta-llama/Llama-3.1-8B

    decode:
      vllm:
        customCommand: |
          vllm serve /model-cache/${model.path} \
            --served-model-name ${model.name} \
            --port $VLLM_METRICS_PORT
      extraEnvVars:
        - name: SERVED_MODEL_NAME
          value: "${model.name}"

    router:
      epp:
        pluginsCustomConfig:
          my-config.yaml: |
            plugins:
              - type: token-producer
                parameters:
                  modelName: "${model.name}"
```

Shell variables like `$VLLM_METRICS_PORT` are preserved for runtime resolution. Config variables like `${model.name}` are substituted at render time.

### Behavior

- Substitution runs after all resolvers (model, namespace, version, etc.) so all values are available.
- If a reference cannot be resolved, it is left as-is and a warning is logged.
- Non-string values (integers, booleans) are converted to strings when embedded.
- The original config dict is not mutated - a deep copy is used.

## Model Artifact Protocol (`modelservice.uriProtocol`)

Controls how the modelservice Helm chart locates and loads model weights. Set via `modelservice.uriProtocol` in your scenario or defaults.

| Protocol | `modelArtifacts.uri` Generated | PVC Created | Download Job | Model Loading |
|----------|-------------------------------|-------------|--------------|---------------|
| `pvc` (default) | `pvc://<modelPvc.name>/<model.path>` | Yes | Yes (pre-download to PVC) | Served from PVC mount |
| `hf` | `hf://<model.huggingfaceId>` | No | No | Downloaded at runtime by modelservice |

### How it works

**`pvc://` protocol (default):**

1. Step 04 creates a PersistentVolumeClaim (`storage.modelPvc`)
2. Step 04 launches a download Job (`04_download_job.yaml.j2`) that runs `hf download` to fetch the model from HuggingFace Hub into the PVC
3. Step 04 waits for the download to complete
4. Template 13 generates `modelArtifacts.uri: pvc://<pvc-name>/<model-path>`
5. The modelservice Helm chart mounts the PVC and serves from it

This is the recommended protocol for production - models are pre-cached and startup is fast.

Without `model.revision`, the download fetches the HuggingFace repo's default branch, so a later standup can stage different weights, config or tokenizer files. Set `model.revision` to a commit SHA (or a tag or branch) to pin what the download Job and the hostPath download DaemonSet fetch; it is passed to `hf download --revision`. It covers the step 04 download only: pods that fetch the model from HuggingFace themselves at startup (`uriProtocol: hf`, a standalone `vllm serve <model id>`) are not pinned by it. On hostPath, a node whose copy already has the `.download-complete` marker is not downloaded again, so use a new `model.path` when changing the revision there.

**`hf://` protocol:**

1. Step 04 skips PVC creation and download job entirely
2. Template 13 generates `modelArtifacts.uri: hf://<model.huggingfaceId>`
3. The modelservice Helm chart downloads the model at pod startup time from HuggingFace Hub
4. For gated models, `huggingface.secretName` is passed as `authSecretName` so the chart can authenticate

This is useful for CI/CD (no PVC needed), quick testing, or when storage provisioning is unavailable.

### Scenario example

```yaml
scenario:
  - name: "my-hf-deploy"
    model:
      name: facebook/opt-125m
      huggingfaceId: facebook/opt-125m
    modelservice:
      enabled: true
      uriProtocol: hf     # No PVC, no download job - fetch at runtime
```

### Code path

1. `llmdbenchmark/standup/steps/step_04_model_namespace.py` - `_requires_pvc_download()` returns `False` when `uriProtocol != "pvc"`
2. `config/templates/jinja/13_ms-values.yaml.j2` - conditionally generates `hf://` or `pvc://` URI
3. `config/templates/jinja/04_download_job.yaml.j2` - only rendered/applied when protocol is `pvc`

## Chart Versions

All Helm chart and component versions are centralized in the `chartVersions` section of `defaults.yaml`. This is the single place to bump versions when upgrading components.

| Field | Default | Description |
|---|---|---|
| `chartVersions.istioBase` | `1.29.1` | Istio base chart version |
| `chartVersions.istiod` | `1.29.1` | Istiod chart version (also used as gateway version) |
| `chartVersions.llmDInfra` | `auto` | llm-d-infra Helm chart (auto-resolved via helm) |
| `chartVersions.llmDModelservice` | `v0.4.16` | llm-d-modelservice Helm chart version |
| `chartVersions.inferencePool` | `v1.3.0` | Inference pool chart version |
| `chartVersions.wva` | `auto` | Workload Variant Autoscaler chart (auto-resolved) |
| `chartVersions.agentgateway` | `v2.2.3` | agentgateway chart version |
| `chartVersions.lws` | `v0.11.0` | LeaderWorkerSet chart version |

Versions set to `auto` are resolved at plan time by `VersionResolver` using `helm search repo` or OCI registry queries. Fixed versions are used as-is.

### Overriding versions in a scenario

Add a `chartVersions` section to your scenario YAML. Only include the versions you want to change - the rest inherit from defaults:

```yaml
scenario:
  - name: "my-upgrade-test"
    chartVersions:
      llmDModelservice: "0.5.0"    # pin to specific version
      agentgateway: "v2.3.0"        # upgrade agentgateway
```

### Pinning all versions for reproducibility

To ensure a benchmark run is fully reproducible, pin every `auto` version to a specific value. Run `plan` first to see what `auto` resolves to, then copy those values into your scenario:

```yaml
scenario:
  - name: "reproducible-bench"
    chartVersions:
      llmDInfra: "v1.4.0"          # was auto
      llmDModelservice: "v0.4.9"   # was auto
      wva: "0.5.1"                 # was auto
```

### Upgrading Istio

Istio uses two charts (`istio-base` and `istiod`) that must be the same version. Override both:

```yaml
chartVersions:
  istioBase: "1.30.0"
  istiod: "1.30.0"
```

### How `auto` resolution works

1. For charts with a `helmRepositories` entry: queries the repo via `helm search repo` or OCI registry
2. Falls back to the registry's tag list API for OCI registries
3. Selects the latest semver-compatible tag
4. Resolved versions are logged during `plan`: `📦 Resolved chart llmDInfra to v1.4.0 (via repo URL)`

> **Note:** `auto` versions may change between runs as upstream charts release new versions. Pin versions in your scenario for consistent results across runs.
## KV Transfer Configuration

The `vllmCommon.kvTransfer` section controls the `--kv-transfer-config` argument passed to the `vllm serve` command. This is how vLLM knows which KV cache transfer connector to use and how to configure it.

#### Fields

| Field | Type | Default | Description |
|---|---|---|---|
| `kvTransfer.enabled` | `bool` | `false` | Append `--kv-transfer-config` to the vLLM serve command |
| `kvTransfer.connector` | `str` | `NixlConnector` | KV connector class name (e.g. `NixlConnector`, `OffloadingConnector`, `FileSystemConnector`) |
| `kvTransfer.role` | `str` | `kv_both` | KV role: `kv_both`, `kv_producer`, or `kv_consumer` |
| `kvTransfer.extraConfig` | `dict\|null` | `null` | Arbitrary key-value pairs passed as `kv_connector_extra_config` |
| `kvTransfer.extraTopLevel` | `dict\|null` | `null` | Extra top-level fields of the JSON (siblings of `kv_connector`/`kv_role`), e.g. `kv_load_failure_policy`. Must not repeat `kv_connector`, `kv_role` or `kv_connector_extra_config` |

#### How it works

The `build_kv_transfer_config()` macro in `_macros.j2` assembles the JSON from these fields. When `extraConfig` and `extraTopLevel` are omitted or `null`, the output contains only `kv_connector` and `kv_role`. Each `extraTopLevel` entry is added as a top-level field after `kv_role`. When `extraConfig` is set, it is serialized as `kv_connector_extra_config` inside the same JSON object.

The macro is called automatically when `kvTransfer.enabled: true` --both in the default vLLM serve command and when using `customCommand`.

#### Override examples

**Standard P/D disaggregation (NixlConnector):**

```yaml
# In your scenario file
vllmCommon:
  kvTransfer:
    enabled: true
    connector: NixlConnector
    role: kv_both
```

Produces: `--kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_both"}'`

**Tiered prefix cache (OffloadingConnector with extra config):**

```yaml
vllmCommon:
  kvTransfer:
    enabled: true
    connector: OffloadingConnector
    role: kv_both
    extraConfig:
      num_cpu_blocks: 5000
      cpu_bytes_to_use: 1000000000
```

Produces: `--kv-transfer-config '{"kv_connector":"OffloadingConnector","kv_role":"kv_both","kv_connector_extra_config":{"num_cpu_blocks":5000,"cpu_bytes_to_use":1000000000}}'`

**FileSystem connector:**

```yaml
vllmCommon:
  kvTransfer:
    enabled: true
    connector: FileSystemConnector
    role: kv_both
    extraConfig:
      storage_path: /mnt/kv-cache
```

Produces: `--kv-transfer-config '{"kv_connector":"FileSystemConnector","kv_role":"kv_both","kv_connector_extra_config":{"storage_path":"/mnt/kv-cache"}}'`

**KV load failure policy (top-level field):**

```yaml
vllmCommon:
  kvTransfer:
    enabled: true
    connector: MooncakeStoreConnector
    role: kv_both
    extraTopLevel:
      kv_load_failure_policy: recompute
```

Produces: `--kv-transfer-config '{"kv_connector":"MooncakeStoreConnector","kv_role":"kv_both","kv_load_failure_policy":"recompute"}'`

**Disabling KV transfer (default):**

```yaml
vllmCommon:
  kvTransfer:
    enabled: false
```

No `--kv-transfer-config` flag is added to the vLLM serve command.

#### Relationship to customCommand

Before `extraConfig` was available, scenarios that needed `kv_connector_extra_config` had to use `customCommand` and hardcode the entire `--kv-transfer-config` JSON inline (see `tiered-prefix-cache.yaml` for an example). With `extraConfig`, this workaround is no longer necessary --the macro handles it. Note that when `customCommand` is used, the macro still appends `--kv-transfer-config` if `kvTransfer.enabled: true`, so set `enabled: false` if you are handling it in `customCommand` to avoid duplication.

#### Defaults chain

The global defaults in `defaults.yaml` set:

```yaml
_internal:
  kv_connector: &kv_connector NixlConnector
  kv_role: &kv_role kv_both

vllmCommon:
  kvTransfer:
    enabled: false
    connector: *kv_connector    # NixlConnector
    role: *kv_role              # kv_both
    # extraConfig: null         # not set by default
    # extraTopLevel: null       # not set by default
```

A scenario file overrides any of these fields under `vllmCommon.kvTransfer`. The override is a full merge --you must include `enabled`, `connector`, and `role` in your scenario if you want them to differ from defaults.

---

## Resource Configuration

Pod resource limits and requests are configured per role (decode/prefill) in the scenario YAML. The template reads `memory` and `cpu` from `resources.limits` and `resources.requests`, but some resource types use dedicated fields.

### Ephemeral Storage

Ephemeral storage is configured via a dedicated field, **not** inside the `resources` block:

```yaml
vllmCommon:
  ephemeralStorage: 1Ti    # applied to both decode and prefill
```

Or per role:

```yaml
decode:
  ephemeralStorage: 1Ti
prefill:
  ephemeralStorage: 500Gi
```

The resource name used in the rendered output is controlled by `vllmCommon.ephemeralStorageResource` (default: `ephemeral-storage`). Values placed in `resources.limits.ephemeral-storage` are **not** read by the template and will be silently ignored.

### Compile Caches (`vllmCommon.cacheMountPath`)

Serving pods keep the vLLM, flashinfer and triton compile caches on the workload PVC, under `<cacheMountPath>/.vllm-cache/`, so a restarted pod does not compile again:

```yaml
vllmCommon:
  cacheMountPath: /compile-cache   # default; "" keeps the caches in the container
```

The path must be absolute. It needs a ReadWriteMany workload PVC in the namespace of the serving pods, and is turned off at plan time otherwise (and for fma, nok8s, kustomize and `standup --no-pvc`). See the [developer guide](../docs/developer-guide.md#compile-caches-on-the-workload-pvc-vllmcommoncachemountpath) for sizing, cleanup and the known failure modes.

### Network Resources (RDMA/InfiniBand)

Network resources for high-performance interconnects are configured via:

```yaml
vllmCommon:
  networkResource: "auto"   # auto-detect from cluster nodes
  networkNr: "1"            # number of network devices
```

When `networkResource` is set to `"auto"`, the `ClusterResourceResolver` queries the cluster nodes at render time and discovers available RDMA/IB resources (e.g., `rdma/roce_gdr`, `rdma/ib`). The resolved resource name and count are then rendered into the pod resource limits and requests.

**Requirements:** Auto-detection requires cluster connectivity. Running `plan` without a cluster when `networkResource: "auto"` is set will fail with a clear error. Scenarios that don't need RDMA/IB should not set this field (the default is empty).

### Accelerator Resources

Two separate settings control GPU/accelerator behavior:

- **`accelerator.count`** -- how many accelerator devices (e.g., GPUs) the pod requests in its Kubernetes resource limits
- **`parallelism.tensor`** -- how many parallel workers for tensor operations, passed as `--tensor-parallel-size` to vLLM

These are independent values that are often the same but can differ:

| Scenario | accelerator.count | parallelism.tensor | Why they differ |
|----------|------------------|--------------------|-----------------|
| Standard GPU | 2 (or unset) | 2 | Same -- 2 GPUs, 2 tensor parallel workers |
| CPU-only | 0 | 2 | No GPUs, but TP=2 uses CPU threads |
| Spyre | 1 | 4 | 1 device supports 4 tensor parallel ranks |
| Expert parallel | unset | 1 | GPUs come from DP_local, not TP |

#### How accelerator count is resolved

When `accelerator.count` is **not set**, it defaults to `parallelism.tensor`. This matches the most common case where each tensor parallel rank needs its own GPU.

When `accelerator.count` is **explicitly set to 0**, no accelerator resources are added to the pod limits. This is required for CPU-only scenarios that use tensor parallelism for CPU threads.

The resolution order for standalone deployments is:
1. `standalone.accelerator.count` (if set)
2. Top-level `accelerator.count` (if set)
3. `standalone.parallelism.tensor` (fallback)

For modelservice deployments:
1. `decode.accelerator.count` (if set)
2. `decode.parallelism.tensor` (fallback)

#### Accelerator resource name

The Kubernetes resource name (e.g., `nvidia.com/gpu`, `ibm.com/spyre_vf`) is configured separately:

```yaml
accelerator:
  type: nvidia               # accelerator family
  resource: "nvidia.com/gpu"  # Kubernetes resource name (set to "auto" for cluster detection)
```

Per-role overrides are supported:

```yaml
decode:
  accelerator:
    resource: ibm.com/spyre_vf  # override for non-NVIDIA accelerators
    count: 1                     # explicit device count
```

When `resource` is set to `"auto"`, the cluster resource resolver detects the accelerator resource name from cluster nodes at plan time (requires cluster connectivity).

#### Hardware model for benchmark reports

`accelerator.model` is an optional display label recorded in BR0.2 reports as
`scenario.stack[].standardized.accelerator.model`. It does not affect
scheduling. Set it when the hardware cannot be inferred from an accelerator
node label, especially for CPU-only deployments:

```yaml
common:
  accelerator:
    count: 0
    model: "CPU"
```

Override it with the exact SKU when known:

```bash
--set common.accelerator.model="Intel(R) Xeon(R) 6767P"
```

For GPU deployments the label remains optional: when it is unset, the report
falls back to the accelerator node label.

---

## Model ID Label

Kubernetes resource names are derived from the model ID using a hashed `model_id_label` format:

```
{first8}-{sha256_8}-{last8}
```

For example, `meta-llama/Llama-3.1-8B` produces `meta-lla-a1b2c3d4-a-3-1-8b`. This format keeps resource names within the 63-character DNS label limit while remaining identifiable. The label is computed automatically by `_resolve_model_id_label` during plan rendering -- scenarios do not need to set it manually. The `model_id_label` field replaces the former `model.shortName` in all templates and Python code.

The hashing matches the bash `model_attribute()` function so that CLI tools and rendered manifests produce consistent names.

---

## Affinity Configuration

Node affinity controls which cluster nodes pods are scheduled on. Configured under the top-level `affinity` section in `defaults.yaml` or per scenario.

#### Modes

| Mode | Config | Behavior |
|------|--------|----------|
| **Disabled** (default) | `affinity.enabled: false` or omit entirely | Pods schedule on any available node |
| **Explicit** | `affinity.enabled: true` with `nodeSelector` labels | Pods only schedule on nodes matching the specified labels |
| **Auto** | Pass `--affinity auto` via CLI or set `LLMDBENCH_AFFINITY=auto` | Auto-detects GPU/accelerator labels from cluster nodes at render time |

#### Explicit example

```yaml
affinity:
  enabled: true
  nodeSelector:
    nvidia.com/gpu.product: NVIDIA-H100-80GB-HBM3
```

#### Optional pod affinity/anti-affinity

The `affinity` section also supports `podAffinity` and `podAntiAffinity` rules for co-locating or spreading pods across nodes:

```yaml
affinity:
  enabled: true
  nodeSelector:
    nvidia.com/gpu.product: NVIDIA-H100-80GB-HBM3
  podAntiAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        podAffinityTerm:
          topologyKey: kubernetes.io/hostname
```

---

## Scenario Organization

Each stack is organized into four YAML sections:

- **`common`** -- settings inherited by every deployment method (model,
  namespace, storage, vllmCommon, harness, images, and workDir)
- **`standalone`** -- settings used when `standalone.enabled: true`
- **`modelservice`** -- settings used when `modelservice.enabled: true`,
  including decode, prefill, gateway, router, routing, httpRoute,
  inferenceExtension, and multinode
- **`fma`** -- settings used when `fma.enabled: true`

The renderer expands `common` and method-specific sub-sections to the flat
effective `config.yaml` consumed internally. If a scenario contains both a
legacy flat key and its sectioned spelling, the sectioned spelling wins.
Treatment and CLI overrides are applied afterward and therefore take highest
precedence.

Each scenario must set exactly one of `standalone.enabled: true` or `modelservice.enabled: true`. Only one deployment method can be active at a time. The CLI `-t` flag overrides the scenario value (e.g., `-t standalone` forces standalone even if the scenario says modelservice). If both are passed via CLI, a warning is logged and modelservice is used. Templates use Jinja2 conditionals to skip rendering when the corresponding flag is `false`.

Workload settings such as `workDir` and `harness` belong under `common` because
they apply regardless of the selected standup method.

---

## vLLM Command Generation

Two macros in `_macros.j2` generate the vLLM serve command:

- `build_vllm_command(mode)` -- for modelservice (decode/prefill pods)
- `build_standalone_vllm_command()` -- for standalone deployments

Both follow the same pattern: if `customCommand` is set, use it verbatim; otherwise auto-generate from config fields.

### Auto-generated command (no customCommand)

When no `customCommand` is set, the command is built from:

| Source | Flag generated |
|--------|---------------|
| `model.name` / `model.path` | `vllm serve <path>`, `--served-model-name` |
| `model.maxModelLen` | `--max-model-len` |
| `model.blockSize` | `--block-size` |
| `model.gpuMemoryUtilization` | `--gpu-memory-utilization` (skipped if 0) |
| `model.maxNumSeq` | `--max-num-seq` (if set) |
| `decode/prefill.parallelism.tensor` | `--tensor-parallel-size` (skipped if 0) |
| `vllmCommon.host` | `--host` |
| `vllmCommon.flags.enforceEager` | `--enforce-eager` |
| `vllmCommon.flags.disableLogRequests` | `--no-enable-log-requests` |
| `vllmCommon.flags.disableUvicornAccessLog` | `--disable-uvicorn-access-log` |
| `vllmCommon.flags.noPrefixCaching` | `--no-enable-prefix-caching` |
| `vllmCommon.flags.enablePrefixCaching` | `--enable-prefix-caching` |
| `vllmCommon.kvTransfer.*` | `--kv-transfer-config` (if `enabled: true`) |
| `vllmCommon.kvEvents.*` | `--kv-events-config` (if `enabled: true`) |
| `decode/prefill.vllm.additionalFlags` | Appended as extra CLI args |

### Port selection

Two ports are involved in the vLLM serving configuration:

- **Port 8000** (`decode.vllm.servicePort` / `prefill.vllm.servicePort`) -- the inference/service port. When routing proxy is enabled, the proxy listens on 8000. When routing proxy is disabled, vLLM binds directly to 8000.
- **Port 8200** (`decode.vllm.port`) -- the vLLM backend port. Used in the decode `--port` flag when routing proxy is enabled (proxy on 8000 forwards to vLLM on 8200).

Decode probe ports default to the vLLM bind port: `decode.vllm.port` when routing proxy is enabled, or `decode.vllm.servicePort` when routing proxy is disabled. Prefill pods do not have the routing proxy and continue to probe `prefill.vllm.servicePort`.

Probe ports can be overridden with `decode.probes.startup.port`, `decode.probes.liveness.port`, `decode.probes.readiness.port`, or the corresponding `prefill.probes.*.port` fields.

### Custom command

When `decode.vllm.customCommand` or `prefill.vllm.customCommand` is set, the auto-generated command is replaced entirely. Only `--kv-transfer-config` and `--kv-events-config` from vllmCommon are still appended if enabled. All `vllmCommon.flags.*` are ignored -- the custom command must include its own flags.

### Preprocess script

The preprocess script runs before the vLLM command (separated by `;` or `&&`). Priority: `decode.vllm.customPreprocessCommand` > `vllmCommon.preprocessScript` > default (`/bin/true`).

---

## Context-Length-Aware Routing

This section explains how to configure per-pod context-length-aware routing. This feature allows different decode (or prefill) pods to handle different context length ranges, enabling the [llm-d router](https://github.com/llm-d/llm-d-router) to route requests to the most appropriate pod based on token count.

### How It Works

The setup has three layers:

1. **Scenario YAML** -- you define `contextLengthRanges` and optionally `vllmVariants` per role (decode/prefill)
2. **Template rendering** -- the benchmark tool converts these lists into environment variables injected into pods:
   - `LLMDBENCH_POD_LABELS` for pod self-labeling (format: `label_eq_value,label_eq_value`)
   - `,,`-delimited `VLLM_*` env vars for per-pod vllm parameter overrides
3. **Pod startup** -- the preprocess script (`set_llmdbench_environment.py`) runs inside each pod, extracts the pod's index from its hostname (via LeaderWorkerSet), selects the correct variant values, re-exports the env vars, and self-labels the pod using pykube

The inference scheduler's `context-length-aware` plugin then reads the `llm-d.ai/context-length-range` label from each pod and routes requests accordingly.

### Prerequisites

- **Multinode (LeaderWorkerSet) must be enabled.** The per-pod index is derived from sequential pod names assigned by LWS (e.g., `decode-0`, `decode-1`). Without LWS, pods get random Deployment hash suffixes and the index cannot be determined.
- **Kubeconfig secret must be mounted.** Pods need K8s API access to self-label. This is handled by mounting the `llmdbench-context` secret (created automatically by step 04).
- **Preprocess script must be configured.** The `vllmCommon.preprocessScript` must run `set_llmdbench_environment.py` and source the generated env file.

### Scenario Configuration

Add the following to your scenario YAML under the `decode` (or `prefill`) section:

```yaml
scenario:
  - name: "my-context-aware-deployment"

    # Enable multinode -- REQUIRED for per-pod variants
    multinode:
      enabled: true

    modelservice:
      enabled: true

    decode:
      replicas: 2

      # Per-pod context-length-range labels.
      # List length must match replicas.
      # Each pod gets the label at its index (pod-0 gets first, pod-1 gets second).
      contextLengthRanges:
        - "0-8000"
        - "8000-32768"

      # Per-pod vllm parameter overrides (optional).
      # Supported keys: maxModelLen, maxNumSeq, maxNumBatchedTokens
      # List length must match replicas.
      vllmVariants:
        - maxModelLen: 8000
          maxNumSeq: 64
        - maxModelLen: 32768
          maxNumSeq: 16

      parallelism:
        tensor: 4
        data: 1
        dataLocal: 1
        workers: 1

    # Configure the router EPP with the context-length-aware plugin.
    # `apiVersion: llm-d.ai/v1alpha1` is the canonical API group on the
    # llm-d-router charts; the legacy
    # `inference.networking.x-k8s.io/v1alpha1` is still accepted but
    # deprecated.
    #
    # `router.tokenizer.enabled: true` adds the chart's `vllm-render` sidecar
    # to the EPP pod, serving vLLM's /render endpoints over loopback HTTP on
    # `router.tokenizer.port` (default 8000); `token-producer` points at it.
    # `router.tokenizer.modelName` is filled from `model.name` automatically.
    router:
      tokenizer:
        enabled: true
      epp:
        pluginsConfigFile: "context-length-aware-config.yaml"
        pluginsCustomConfig:
          context-length-aware-config.yaml: |
            apiVersion: llm-d.ai/v1alpha1
            kind: EndpointPickerConfig
            plugins:
              - type: token-producer
                parameters:
                  modelName: "${model.name}"
                  vllm:
                    url: http://localhost:8000
              - type: context-length-aware
                parameters:
                  label: llm-d.ai/context-length-range
                  enableFiltering: true
            schedulingProfiles:
              - name: default
                plugins:
                  - pluginRef: token-producer
                  - pluginRef: context-length-aware

    # Preprocess script and kubeconfig secret volume are required
    vllmCommon:
      preprocessScript: "python3 /setup/preprocess/set_llmdbench_environment.py && source $HOME/llmdbench_env.sh"
      volumes:
        - name: k8s-llmdbench-context
          type: secret
          secret:
            secretName: llmdbench-context
      volumeMounts:
        - name: k8s-llmdbench-context
          mountPath: /etc/kubeconfig
          readOnly: true
```

### What Gets Generated

Given the configuration above, the rendered pod template will contain:

```yaml
env:
  - name: VLLM_MAX_MODEL_LEN
    value: "8000,,32768"
  - name: VLLM_MAX_NUM_SEQ
    value: "64,,16"
  - name: LLMDBENCH_POD_LABELS
    value: "llm-d.ai/context-length-range_eq_0-8000,llm-d.ai/context-length-range_eq_8000-32768"
```

At pod startup, the preprocess script:
- **Pod decode-0**: sets `VLLM_MAX_MODEL_LEN=8000`, `VLLM_MAX_NUM_SEQ=64`, labels itself with `llm-d.ai/context-length-range=0-8000`
- **Pod decode-1**: sets `VLLM_MAX_MODEL_LEN=32768`, `VLLM_MAX_NUM_SEQ=16`, labels itself with `llm-d.ai/context-length-range=8000-32768`

### Standalone Deployments

Context-length-aware routing is **not applicable** to standalone deployments. Standalone mode has no router EPP or routing layer, so there is nothing to route requests based on context length. The `contextLengthRanges`, `vllmVariants`, and `router.epp` fields only apply to the modelservice deployment path.

### Verifying the Setup

After standup, verify the labels are applied:

```bash
kubectl get pods -l llm-d.ai/role=decode -n <namespace> --show-labels
```

You should see each pod with a distinct `llm-d.ai/context-length-range` label.

Check the EPP logs for context-length-aware plugin activation:

```bash
kubectl logs <epp-pod> -c epp -n <namespace> | grep -i "context-length"
```

### Preprocess Script

The preprocess script (`set_llmdbench_environment.py`) is required when using `contextLengthRanges` or `vllmVariants`. It runs inside each pod at startup and performs two tasks:

1. **Splits `,,`-delimited env vars** -- when `vllmVariants` is configured, env vars like `VLLM_MAX_MODEL_LEN="8000,,32768"` are split by the pod's LWS index, so each pod gets its own value.
2. **Self-labels pods** -- applies the `llm-d.ai/context-length-range` label to each pod via the K8s API, so the inference scheduler can route requests based on context length.

The script requires:
- `vllmCommon.preprocessScript` set to run the script and source the env file
- The `preprocesses` ConfigMap volume mounted at `/setup/preprocess`
- The `llmdbench-context` secret volume mounted at `/etc/kubeconfig` (for K8s API access)

See the commented-out sections in the example scenarios for the exact configuration.

### Reference

- [llm-d router: context-length-aware scorer](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/scheduling/scorer/contextlengthaware/README.md)
- [GPU example scenario](scenarios/examples/gpu.yaml) -- contains commented-out `contextLengthRanges`, `vllmVariants`, and `router.epp` configuration
- [Spyre example scenario](scenarios/examples/spyre.yaml) -- contains commented-out `contextLengthRanges`, `vllmVariants`, and `router.epp` configuration with Spyre-specific volumes

---

## Init Containers

Init containers run before the main vLLM container to perform environment setup tasks such as network configuration (RDMA/InfiniBand route tables), hardware detection, and environment variable preparation.

#### How it works

1. The init container runs the benchmark image with `set_llmdbench_environment.py -i` (init container mode)
2. It writes environment configuration to `/shared-config/llmdbench_env.sh` on a shared emptyDir volume
3. The main vLLM container sources this file via `preprocessScript: "source /shared-config/llmdbench_env.sh"`

The `shared-config` emptyDir volume and volumeMount are already configured in `defaults.yaml` under `vllmCommon.volumes` and `vllmCommon.volumeMounts`.

#### Routing-table settle delay

When the init container configures source-based routing for multi-rail networks, it appends new entries to `/etc/iproute2/rt_tables` and waits briefly for the write to settle before populating the tables. The wait defaults to 1 second and can be tuned (or disabled) with the `LLMDBENCH_RT_TABLES_SETTLE_SECONDS` environment variable — the unit tests set it to `0` to skip the delay entirely. Unparsable values fall back to the default.

#### Image resolution

Init container images can be specified three ways, in order of preference:

1. **`imageKey: <entry>`** -- references an entry under `images.*` in `defaults.yaml` (e.g. `imageKey: benchmark`, `imageKey: udsTokenizer`). The resolver expands it to `<repo>:<tag>` and inherits `imagePullPolicy` from the same entry. This is the recommended form -- single source of truth, automatically tracks version bumps in `defaults.yaml`.

2. **`image: <full-string>`** -- any image string. Tags ending in `:auto` are resolved against the registry's tag list at render time (falling back to `podman`). Use for one-off images that don't have an `images.*` entry.

3. **Neither set** -- the template falls back to `images.benchmark`.

Setting both `image` and `imageKey` on the same entry is a config error and aborts plan generation. An unknown `imageKey` (no matching `images.*` entry) does too -- the error message lists the available keys.

The resolved image is visible in the rendered `ms-values.yaml` in the workspace directory.

#### Environment variable propagation

Init containers receive the same environment variables as the main vLLM container. This is handled by the `build_ms_env_vars()` macro in `_macros.j2`, which is called for both the vLLM container and each init container that does not already define its own `env:` section.

The propagated env vars include all core vLLM configuration (ports, model parameters, parallelism), NCCL/UCX transport settings, pod metadata (POD_IP, namespace), and any scenario-specific `extraEnvVars` (NCCL_EXCLUDE_IB_HCA, FLEX_*, etc.). This ensures preprocess scripts have full access to the deployment configuration for RDMA/HCA detection, NCCL tuning, and other runtime setup.

If an init container defines its own `env:` section in the scenario YAML, the automatic injection is skipped -- the scenario's explicit env vars take precedence.

#### Scenario configuration

Init containers are configured per scenario (the default in `defaults.yaml` is `initContainers: []`). Each guide scenario explicitly defines the preprocess init container:

```yaml
decode:
  initContainers:
    - name: preprocess
      imageKey: benchmark  # -> images.benchmark.{repository,tag} from defaults.yaml
      imagePullPolicy: Always
      command: ["set_llmdbench_environment.py", "-e", "/shared-config/llmdbench_env.sh", "-i"]
      securityContext:
        capabilities:
          add:
            - IPC_LOCK
            - SYS_RAWIO
      volumeMounts:
        - name: shared-config
          mountPath: /shared-config
```

The `securityContext` capabilities vary by scenario:
- `IPC_LOCK` and `SYS_RAWIO` are the base capabilities needed for most deployments
- `NET_ADMIN` and `NET_RAW` are additionally required for scenarios that need network configuration (route tables, InfiniBand detection) --e.g., `precise-prefix-cache-routing` and `tiered-prefix-cache`
- Scenarios like `optimized-baseline` and `pd-disaggregation` use only the base capabilities

For scenarios with prefill pods (e.g., `pd-disaggregation`, `wide-ep`), add the same block under the `prefill` section as well.

#### Custom preprocessing

To use a different preprocessing script, change the `command` and/or `image`:

```yaml
decode:
  initContainers:
    - name: preprocess
      image: my-registry/my-init:v1.0  # custom image --used as-is, no auto-resolution
      command: ["my-setup-script.sh", "-o", "/shared-config/llmdbench_env.sh"]
      volumeMounts:
        - name: shared-config
          mountPath: /shared-config
```

The script must write a sourceable shell file to `/shared-config/llmdbench_env.sh` --the main container's `preprocessScript` sources it on startup.

#### Adding additional init containers

```yaml
decode:
  initContainers:
    - name: preprocess
      imageKey: benchmark
      command: ["set_llmdbench_environment.py", "-e", "/shared-config/llmdbench_env.sh", "-i"]
      volumeMounts:
        - name: shared-config
          mountPath: /shared-config
    - name: my-custom-init
      image: my-registry/my-init:latest  # one-off image; no `images.*` entry needed
      command: ["my-setup-script.sh"]
```

#### Disabling init containers

Omit the `initContainers` field or leave it as the default (`[]`).

---

## Harness Entrypoint Configuration

The harness entrypoint is the shell script executed inside the harness pod to orchestrate benchmark execution, metrics collection, and in-container analysis. By default, the entrypoint is `llm-d-benchmark.sh`, but it can be overridden per scenario.

#### Configuration

The entrypoint is read from `harness.entrypoint` in the plan config (which comes from `defaults.yaml` or a scenario override). If not set, it defaults to `llm-d-benchmark.sh`.

```yaml
harness:
  entrypoint: llm-d-benchmark.sh  # default
```

#### Custom entrypoints

To use a different entrypoint script (e.g., for a custom harness or specialized workflow):

```yaml
harness:
  entrypoint: my-custom-entrypoint.sh
```

The custom script must be present in the harness container image. It receives the same environment variables as the default entrypoint (`LLMDBENCH_*` variables, kubeconfig, namespace, results directory, etc.).

#### What the default entrypoint does

The `llm-d-benchmark.sh` entrypoint handles:

1. **Kubeconfig setup** -- Configures cluster access inside the pod using the base64-encoded context from `LLMDBENCH_BASE64_CONTEXT_CONTENTS`, which the pod reads from the `control.contextSecretName` Secret via `secretKeyRef` (see [docs/run.md](../docs/run.md#concept))
2. **Pre-benchmark metrics scrape** -- Collects baseline vLLM metrics before the benchmark starts
3. **Harness execution** -- Runs the selected harness script (e.g., `inference-perf-llm-d-benchmark.sh`) with retry logic
4. **Post-benchmark metrics scrape** -- Collects final vLLM metrics after the benchmark completes
5. **In-container analysis** -- Runs analyzer scripts to produce benchmark reports

#### Which copy of the scripts runs

The harness scripts, their analyzers and `llm-d-benchmark.sh` itself come from your checkout, not the image: step 06 puts them in the run's `llmdbench-harness-scripts-<run-id>` ConfigMap, and before the entrypoint starts the pod copies them over the image's copies in `/usr/local/bin`. When the pod cannot write there (OpenShift runs it under a random non-root UID), it copies them to `/tmp/llmdbench-harness-scripts` and puts that directory first on `PATH`; the launcher found there runs the harness and analyzer scripts beside it, and falls back to `/usr/local/bin` for any script the ConfigMap lacks. A copy that fails is logged as `WARNING: could not copy ...` in the harness log, and the image's copy runs.

---

#### eval-containers

eval-containers tasks run in the eval image, set with `harness.evalImage`. Leave `images.benchmark` as it is: a `report` sidecar in each task pod, the run summary pod, and the other helpers need the llm-d-benchmark image.

```yaml
harness:
  name: eval-containers
  evalImage:
    repository: ghcr.io/exgentic/evals/<benchmark>--<agent>
    tag: latest
  helperResources:     # report sidecars and the run summary pod (defaults shown)
    cpu: 100m
    cpuLimit: 1
    memory: 256Mi
    memoryLimit: 2Gi
  runSummary:
    waitTimeout: 300   # seconds the driver waits for the summary (and, on nok8s, the reports) once the tasks are done
```

## Flow Control Configuration

Flow control is an EPP (inference scheduler) feature that manages request queuing and load distribution. When enabled, the EPP buffers requests based on pool capacity rather than sending them immediately to pods.

#### Enabling flow control

Flow control is configured through the EPP plugin configuration. The specific plugin config file is set in the scenario YAML:

```yaml
router:
  epp:
    pluginsConfigFile: flow-control-config.yaml  # name of the plugin config
```

#### Monitoring flow control

When flow control is active, additional Prometheus metrics are emitted by the EPP pod (see [Monitoring and Metrics](#monitoring-and-metrics) below for the full list). To scrape these metrics, enable EPP monitoring:

```yaml
router:
  monitoring:
    prometheus:
      enabled: true
    interval: "10s"
```

#### Using flow control in experiments

To compare performance with and without flow control, define setup treatments that vary the plugin configuration:

```yaml
setup:
  factors:
    - LLMDBENCH_VLLM_MODELSERVICE_GAIE_PLUGINS_CONFIGFILE
  levels:
    LLMDBENCH_VLLM_MODELSERVICE_GAIE_PLUGINS_CONFIGFILE: "default,flow-control-config"
  treatments:
    - "default"
    - "flow-control-config"
```

---

## Monitoring and Metrics

The benchmark supports Prometheus-based monitoring at three levels: global monitoring configuration, per-deployment PodMonitors, and EPP (inference scheduler) metrics.

#### Global monitoring settings

Configured under the top-level `monitoring` section in `defaults.yaml`:

| Field | Default | Description |
|---|---|---|
| `monitoring.enabled` | `true` | Enable monitoring infrastructure |
| `monitoring.enableUserWorkload` | `true` | Enable OpenShift user workload monitoring |
| `monitoring.podmonitor.enabled` | `true` | Create PodMonitor resources for Prometheus scraping |
| `monitoring.metricsPath` | `/metrics` | Prometheus scrape path |
| `monitoring.scrapeInterval` | `"30s"` | Prometheus scrape interval |
| `monitoring.timeSeriesMetrics` | See `defaults.yaml` | Metrics retained for processing and benchmark-report observability. Custom Prometheus metrics can be added without code changes. |
| `monitoring.podSelector` | `""` | Label selector for the vLLM pods the harness scrapes when `metricsScrapeEnabled` (env `LLMDBENCH_METRICS_POD_SELECTOR`). Empty: auto-discovery, see [Pod Discovery](../docs/metrics_collection.md#pod-discovery) |
| `monitoring.eppPodSelector` | `""` | Label selector for the EPP pods the harness scrapes (env `LLMDBENCH_METRICS_EPP_POD_SELECTOR`). Empty: auto-discovery |
| `monitoring.installPrometheusCrds` | `false` | Install Prometheus CRDs (PodMonitor, ServiceMonitor) during standup. Required for clusters without Prometheus Operator (e.g. Kind). |

When `monitoring.enabled` is `true` and running on OpenShift, the `03_cluster-monitoring-config.yaml.j2` template renders a ConfigMap to enable user workload monitoring.

#### Per-deployment PodMonitors

Decode and prefill sections have their own `monitoring.podmonitor` config that controls PodMonitor creation:

```yaml
decode:
  monitoring:
    podmonitor:
      enabled: true
      portName: "metrics"
      path: "/metrics"
      interval: "30s"
      labels: {}
      annotations: {}
      relabelings: []
      metricRelabelings: []
```

When `podmonitor.enabled: true`, the templates `17_standalone-podmonitor.yaml.j2` (standalone) or `18_podmonitor.yaml.j2` (modelservice) render PodMonitor CRDs that tell Prometheus to scrape vLLM pods.

**Key metrics exposed by vLLM pods** (scraped via PodMonitor):
- `vllm:kv_cache_usage_perc` -- KV cache utilization (%)
- `vllm:gpu_cache_usage_perc` / `vllm:cpu_cache_usage_perc` -- GPU/CPU cache utilization (%)
- `vllm:gpu_memory_usage_bytes` / `vllm:cpu_memory_usage_bytes` -- memory usage
- `vllm:num_requests_running` -- active requests in batch
- `vllm:num_requests_waiting` -- queued requests
- `vllm:num_requests_swapped` -- requests swapped to CPU
- `vllm:num_preemptions_total` -- cumulative preemptions
- `vllm:prefix_cache_hits_total` / `vllm:prefix_cache_queries_total` -- prefix cache hit rate
- `vllm:external_prefix_cache_hits_total` / `vllm:external_prefix_cache_queries_total` -- cross-instance cache
- `vllm:nixl_xfer_time_seconds` / `vllm:nixl_bytes_transferred` -- NIXL KV transfer metrics

See [metrics_collection.md](../docs/metrics_collection.md) for the full list of collected metrics.

#### EPP (Inference Scheduler) monitoring

The router EPP has its own monitoring config under `router.monitoring`:

```yaml
router:
  monitoring:
    secretName: inference-gateway-sa-metrics-reader-secret
    interval: "10s"
    prometheus:
      enabled: true
      auth:
        enabled: true
```

This creates a ServiceMonitor for the EPP pod, enabling Prometheus to scrape inference scheduler metrics:

**Pool-level gauges:**
- `inference_pool_average_kv_cache_utilization` -- pool-wide KV cache utilization (%)
- `inference_pool_average_queue_size` -- average request queue depth
- `inference_pool_average_running_requests` -- average running requests
- `inference_pool_ready_pods` -- ready pod count

**Scheduler and request histograms:**
- `inference_extension_scheduler_e2e_duration_seconds` -- end-to-end scheduling latency
- `inference_extension_plugin_duration_seconds` -- per-plugin processing time
- `inference_extension_request_duration_seconds` -- total request duration
- `inference_extension_request_ttft_duration_seconds` -- time to first token

**Token and routing metrics:**
- `inference_extension_input_tokens` / `inference_extension_output_tokens` -- token distributions
- `inference_extension_normalized_time_per_output_token` -- NTPOT distribution
- `inference_extension_prefix_indexer_hit_ratio` / `inference_extension_prefix_indexer_size` -- prefix indexer

**P/D decision metrics:**
- `llm_d_inference_scheduler_pd_decision_total` -- P/D routing decisions
- `llm_d_inference_scheduler_disagg_decision_total` -- disaggregation decisions

When flow control is enabled (see [KV Transfer Configuration](#kv-transfer-configuration) for EPP config), additional metrics are emitted:
- `inference_extension_flow_control_queue_size` -- flow control queue depth
- `inference_extension_flow_control_pool_saturation` -- pool saturation level
- `llm_d_epp_flow_control_pool_saturation` -- pool saturation (can exceed 1.0); KEDA
  EPP-saturation scale trigger (`saturationThreshold`)
- `llm_d_epp_flow_control_queue_size` -- requests held in the flow-control queue

With or without flow control, the router metrics the other KEDA EPP triggers
read are collected too:
- `llm_d_epp_request_running` -- running requests; KEDA EPP-saturation scale
  trigger (`runningRequestsThreshold`)
- `llm_d_epp_inflight_requests` / `llm_d_epp_inflight_tokens` -- in-flight
  requests and uncached prompt tokens (optionally plus estimated output) per
  endpoint (summed in the report)
- `llm_d_epp_request_total` / `llm_d_epp_request_error_total` -- scheduled
  requests and request errors

#### CLI monitoring flags (`--monitoring` / `--no-monitoring`)

The `--monitoring` and `--no-monitoring` flags control monitoring across both standup and run phases. These are tri-state: when neither is passed, the scenario defaults apply unchanged.

**`--monitoring` (standup):**
- Ensures PodMonitor resources are created for Prometheus scraping of vLLM pods
- Sets EPP verbosity to 4 (richer logs for post-run analysis)

**`--monitoring` (run):**
- Sets `metricsScrapeEnabled: true` — harness pods run `collect_metrics.sh` to scrape `/metrics` from all vLLM pods during the benchmark
- After each treatment, captures model-serving, EPP, and IGW pod logs
- Runs `process_epp_logs.py` on captured EPP logs to extract scheduling metrics

**`--no-monitoring` (standup):**
- Disables PodMonitor creation (`monitoring.podmonitor.enabled: false`)
- Disables router ServiceMonitor creation (`router.monitoring.prometheus.enabled: false`)
- Use this when the cluster lacks Prometheus CRDs (PodMonitor, ServiceMonitor) and you want to avoid CRD-not-found errors during Helm install

**No flag passed:**
- Scenario defaults from `defaults.yaml` apply as-is
- By default, `monitoring.podmonitor.enabled: true` (PodMonitors are created at standup)
- By default, `monitoring.metricsScrapeEnabled: false` (harness does not scrape metrics during run)
- To enable metrics scraping during run, pass `--monitoring` explicitly

**Environment variable:** `LLMDBENCH_MONITORING=true` or `LLMDBENCH_MONITORING=false` can be used as an alternative to the CLI flags. The CLI flag takes precedence when both are set.

#### Enabling monitoring in a scenario

To enable PodMonitor-based metrics collection for a deployment:

```yaml
scenario:
  - name: "my-monitored-deployment"
    monitoring:
      podmonitor:
        enabled: true
    decode:
      monitoring:
        podmonitor:
          enabled: true
```

#### Benchmark report integration

The analysis pipeline converts collected results into v0.2 benchmark reports (`benchmark-report/llmd_benchmark_report/`). Reports include:
- **Performance metrics**: TTFT, TPOT, ITL, request latency, throughput
- **Resource metrics**: KV cache usage, GPU/CPU memory, GPU utilization
- **Time series data**: Per-interval metric snapshots

Reports are generated in both YAML and JSON formats. See `benchmark-report/README.md` for the full schema reference.

#### Prometheus adapter (for autoscaling)

The `21_prometheus-adapter-values.yaml.j2` template configures a Prometheus adapter that bridges WVA (Workload Variant Autoscaler) metrics to the Kubernetes external metrics API. This is only needed when using WVA-based autoscaling.

---

## KEDA Autoscaling

### Generic KEDA ScaledObjects (`keda`)

Renders one or more `ScaledObject` resources from a user-defined list. Works on any Kubernetes cluster. KEDA must already be installed in the cluster.

**Templates rendered:** `27_keda-scaledobjects.yaml.j2`, `27a_keda-triggerauthentication.yaml.j2`

**Standup wiring:**
- `step_03` (workload monitoring) applies the `TriggerAuthentication` once per namespace (bearer-secret mode only), then the `ScaledObjects` template.
- `step_09` (deploy modelservice) re-applies the `ScaledObjects` template per stack (idempotent).
- `step_05` (kustomize deploy) applies them for kustomize stacks, after the guide is deployed and its autoscaling commands have run: `step_03` is skipped for kustomize-only stacks unless `--full-infra`, and `step_05` removes leftover ScaledObjects before deploying.
- None of these steps is gated on `is_openshift`.

#### `keda.prometheus` — shared Prometheus connection

| Field | Default | Description |
|-------|---------|-------------|
| `keda.prometheus.baseUrl` | `http://prometheus` | Base URL of the Prometheus instance (no trailing port) |
| `keda.prometheus.port` | `9090` | Prometheus port; assembled with `baseUrl` as `baseUrl:port` |
| `keda.prometheus.authMode` | `none` | Auth mode: `none` or `bearer-secret` |
| `keda.prometheus.secretName` | `""` | Name of a pre-existing Secret in the **deploy namespace** containing `bearerToken` and `ca.crt` keys (`bearer-secret` only) |
| `keda.prometheus.unsafeSsl` | `false` | Skip TLS verification; also omits the `ca` secretTargetRef entry from the TriggerAuthentication |

**Auth modes:**

| `authMode` | TriggerAuthentication created? | Secret required? |
|------------|-------------------------------|-----------------|
| `none` | No | No |
| `bearer-secret` | Yes (`keda-prometheus-auth`) | Yes — user must pre-create it in the deploy namespace |

> **Note:** KEDA's `secretTargetRef` does not support cross-namespace Secret references. The Secret must be in the same namespace as the ScaledObject.

> **Note:** In `bearer-secret` mode, when a Prometheus CA is found, the bearer token is minted from the ServiceAccount `keda.prometheus.saName` (default `keda-prometheus-auth`), which is created in the deploy namespace if it does not exist (the kustomize path skips the step that creates it on the modelservice path). Its read access to Prometheus is cluster-scoped and is not created: grant it before standup (on OpenShift, for example, a ClusterRoleBinding of `cluster-monitoring-view` to `<namespace>:keda-prometheus-auth`), or KEDA's queries get 403.

#### `keda.scaledObjects` — list of ScaledObjects to create

Each entry in the list produces one `ScaledObject`. The list is empty by default (no ScaledObjects rendered).

| Field | Default | Description |
|-------|---------|-------------|
| `name` | _(required)_ | `metadata.name` of the ScaledObject |
| `scaleTargetRef.kind` | `Deployment` | Kind of the scale target |
| `scaleTargetRef.name` | `model_id_label + "-decode"` | Name of the scale target; defaults to the model's decode Deployment |
| `minReplicas` | `1` | Minimum replica count |
| `maxReplicas` | `10` | Maximum replica count |
| `pollingInterval` | _(omitted)_ | Seconds between KEDA polls; omit to use KEDA's default (15 s) |
| `triggers` | `[]` | List of KEDA trigger objects (see below) |
| `cooldownPeriod` | _(omitted)_ | Seconds after the last active trigger before scaling to `idleReplicaCount`/0; omit to use KEDA's default (300 s) |
| `idleReplicaCount` | _(omitted)_ | Replica count while no trigger is active; must be below `minReplicas` |
| `behavior` | _(omitted)_ | Optional HPA behavior block rendered under `spec.advanced.horizontalPodAutoscalerConfig.behavior` |
| `fallback.failureThreshold` | _(omitted)_ | Consecutive scaler errors before KEDA falls back; required when `fallback` is set |
| `fallback.replicas` | _(omitted)_ | Replica count to hold while in fallback; required when `fallback` is set |
| `fallback.behavior` | _(omitted)_ | `static`, `currentReplicas`, `currentReplicasIfHigher` or `currentReplicasIfLower` (KEDA ≥ 2.15); omit for KEDA's default (`static`) |
| `scalingModifiers.formula` | _(omitted)_ | Expression combining triggers by their `name` into one metric, rendered under `spec.advanced.scalingModifiers` |
| `scalingModifiers.target` | _(omitted)_ | Target for the composite metric (required by KEDA when `formula` is set) |
| `scalingModifiers.activationTarget` | _(omitted)_ | Activation target for the composite metric |
| `scalingModifiers.metricType` | _(omitted)_ | HPA metric type of the composite metric; KEDA defaults to `AverageValue` |

Each optional field is rendered only when the scenario sets it, so an entry without it keeps KEDA's default. `behavior` and `scalingModifiers` share a single `spec.advanced` block.

KEDA only applies `fallback` to triggers with `metricType: AverageValue` (the default here), and rejects a `fallback` whose triggers use `Value`. With `scalingModifiers`, the composite metric's `metricType` must also be `AverageValue`.

Each entry in `triggers` is a raw KEDA trigger. For Prometheus triggers, `serverAddress` is injected automatically from `keda.prometheus`; you do not set it manually.

| Trigger field | Default | Description |
|---------------|---------|-------------|
| `type` | _(required)_ | KEDA trigger type, e.g. `prometheus` |
| `name` | _(omitted)_ | Optional trigger name |
| `metricType` | `AverageValue` | HPA metric type |
| `query` | _(required)_ | PromQL query string |
| `threshold` | `"1"` | Scale-up threshold |
| `activationThreshold` | `"0"` | Activation threshold (KEDA `activationThreshold`) |
| `ignoreNullValues` | _(omitted)_ | `"false"` makes an empty query result a scaler error instead of `0`, so a missing series fails visibly and `fallback` can fire. Omit to keep KEDA's default (`"true"`). A YAML bool is rendered as a lowercase string |

Other keys on a Prometheus trigger are ignored.

#### Example

```yaml
keda:
  prometheus:
    baseUrl: http://prometheus-operated.monitoring.svc.cluster.local
    port: 9090
    authMode: none

  scaledObjects:
    - name: decode-saturation
      scaleTargetRef:
        kind: Deployment
        name: ""              # defaults to model_id_label + "-decode"
      minReplicas: 1
      maxReplicas: 10
      pollingInterval: 15
      triggers:
        - type: prometheus
          name: kv-cache
          metricType: AverageValue
          query: |
            max(inference_pool_average_kv_cache_utilization{namespace="my-ns"})
          threshold: "0.7"
          activationThreshold: "0"
```

To make a missing series a scaler error and hold a fixed replica count while Prometheus can't answer, combining two signals into one:

```yaml
keda:
  scaledObjects:
    - name: decode-saturation
      minReplicas: 1
      maxReplicas: 10
      triggers:
        - type: prometheus
          name: kv
          query: |
            max(inference_pool_average_kv_cache_utilization{namespace="my-ns"})
          threshold: "0.7"
          ignoreNullValues: "false"
        - type: prometheus
          name: queue
          query: |
            sum(inference_pool_average_queue_size{namespace="my-ns"})
          threshold: "4"
          ignoreNullValues: "false"
      fallback:
        failureThreshold: 3
        replicas: 4
        behavior: currentReplicasIfHigher
      scalingModifiers:
        formula: "max(kv / 0.7, queue / 4)"
        target: "1"
        metricType: AverageValue
```

For `bearer-secret` auth, first create a Secret in the deploy namespace:

```bash
kubectl create secret generic prometheus-bearer \
  --from-literal=bearerToken="<token>" \
  --from-file=ca.crt=/path/to/ca.crt \
  -n <deploy-namespace>
```

Then set:

```yaml
keda:
  prometheus:
    authMode: bearer-secret
    secretName: prometheus-bearer
```

### Autoscaling Dry-Run (`eppKedaSaturation.dryRun`)

Runs a KEDA autoscaling strategy against live traffic and records the replica
count it would set, without scaling the model servers. Use it to compare
autoscaling guides, or retune thresholds, before they control any GPUs. KEDA's
own `autoscaling.keda.sh/paused` annotation does not help here: it deletes the
generated HPA, so no decision is computed at all.

It applies to every scenario that autoscales through `eppKedaSaturation`
(`guides/epp-keda-saturation`, `guides/keda-epp-token-aware`,
`guides/keda-epp-token-aware-pd-disaggregation`, `cicd/ocp-keda`), and to each
target of a multi-target (P/D) ScaledObject. It is not available for WVA.

```bash
llmdbenchmark --spec guides/epp-keda-saturation standup -p <ns> --set eppKedaSaturation.dryRun=true
llmdbenchmark --spec guides/epp-keda-saturation run     -p <ns> ...
```

**What changes.** `30_keda-scaledobject.yaml.j2` renders one extra Deployment,
`<scaleTarget>-dryrun`, per ScaledObject, and points the ScaledObject's
`scaleTargetRef` at it. Triggers, thresholds, min/max, behavior and the
ScaledObject/HPA names are unchanged. The shadow's pods carry the scheduling gate
`llm-d.ai/autoscaling-dry-run`, which nothing removes. KEDA and the HPA scale the
shadow, and its pods are created but stay `Pending` (`SchedulingGated`): they get
no node or GPU, and cluster autoscalers ignore them. The model servers keep
`decode.replicas` / `prefill.replicas`, and standup waits for that count as for a
scenario without an autoscaler. With `dryRun: false` (the default) the rendered
output is identical to before.

You can switch modes on a running stack by re-running `standup` (or `update`) with
the other value. Switching to dry-run retargets the ScaledObject to a new shadow.
Switching back retargets it to the model servers and deletes that stack's shadow.
Teardown deletes shadows whatever the configuration at teardown time.

Gated pods still count in the Deployment's `status.replicas`. So the HPA divides
per-replica metrics by the replica count it chose, and applies its 10% tolerance
band, exactly as it would on the real pool. The shadow has its own selector, so
its HPA cannot collide with another HPA on the model servers (`AmbiguousSelector`).
It has no `llm-d.ai/inferenceServing` label, so no InferencePool, PodMonitor or
pod wait selects it.

**Reading the decisions.**

| Where | What |
|---|---|
| `kubectl get deploy -n <ns> -l llm-d.ai/autoscaling-dry-run-of` | `READY 0/N`: `N` is the current decision |
| `kubectl get hpa -n <ns>` | the usual KEDA HPA: targets, desired replicas, `SuccessfulRescale` events |
| run results `metrics/processed/replica_status_timeseries.json` (with `monitoring.metricsScrapeEnabled: true`) | the shadow is recorded with role `<role>-dryrun`: `desired_replicas` is the decision over time, next to the real pool. The harness scripts come from your checkout (see [Which copy of the scripts runs](#which-copy-of-the-scripts-runs)), also on OpenShift |
| run results `cluster-state` capture (step 09a) | HPA describe/events and the shadow Deployment |
| run results `<experiment>/autoscaling-sizing.txt` / `.json` | replicas needed for the traffic shape (below) |

**Sizing a traffic shape.** After each run of an `eppKedaSaturation` stack, step 09a
writes `autoscaling-sizing.txt` (plain language) and `autoscaling-sizing.json` next
to the run's cluster-state files, and logs the headline. For every ScaledObject,
it replays the ScaledObject's own trigger queries from Thanos over each traffic
stage the harness reported (plus the whole run). It then compares three replica
counts:

| Count | Meaning |
|---|---|
| demand | the most replicas any trigger asks for at each moment, `ceil(value / threshold)`, clamped to min/max. Its **peak is the max replicas this traffic shape needs**: the static size that keeps every trigger at or under its threshold |
| KEDA decision | what the HPA chose, paced by `behavior`. It is *short* of demand while scale-up lags, and *over* it while scale-down lags |
| provisioned | the replicas the real Deployment had |

The decision and the provisioned count are both compared with demand in
replica-seconds (1 replica short for 60s is 60 replica-s). That tells you how
over- or under-provisioned a static size, or the strategy itself, would be for this
traffic. An example from a run of `examples/sim` with the default EPP+KEDA triggers:

```text
facebook-47c08956-opt-125m-decode-saturation -> Deployment/facebook-47c08956-opt-125m-decode [dry-run (decisions not actuated)]
  Max replicas for this traffic shape: 3 (in stage 1: running-requests reached 34 against 16 per replica)
  stage 1 (727s, 11.9 req/s): demand peak 3, mean 2.39
    KEDA decision peak 3, mean 2.27 -> short 240 replica-s (28% of the time), over by 150 replica-s
    provisioned   peak 1, mean 1.0 -> short 1020 replica-s (98% of the time)
  stage 2 (424s, 1.0 req/s): demand peak 1, mean 1.0
    KEDA decision peak 3, mean 2.72 -> over by 750 replica-s
```

Here a static pool would need 3 replicas for the busy stage. The strategy's 1 pod
per 180s scale-up leaves it short while ramping, and its 1 pod per 300s scale-down
holds 2 extra replicas well into the quiet stage. Demand is measured against the
pool that was actually running. In a dry-run, or while under-provisioned,
per-replica load and latency are higher than they would be at the demanded size,
so treat demand as an upper bound. Sizing needs OpenShift's Thanos Querier and
platform kube-state-metrics, the same as the rest of this path.

Each ScaledObject is read back from the cluster, not taken from the plan `run`
renders for itself. A stack stood up with `--set eppKedaSaturation.dryRun=true`
is therefore reported as dry-run, with its real target, even when `run` is not
given the same `--set`. If the cluster's copy cannot be read, step 09a logs a
warning and sizes the rendered copy instead.

The peak can be set by a single 15 s sample. Each row in `autoscaling-sizing.json`
also has `demand.p95`: the replica count demand stays at or under for at least 95%
of the samples (nearest rank). A static pool of that size covers the sustained
level, and a spike that lasts no more than 5% of the window does not raise it. With
fewer than 20 samples (about 5 minutes) it equals the peak. To keep every sample,
for example to measure how long spikes last, set
`eppKedaSaturation.sizingDemandSeries: true` (or
`--set eppKedaSaturation.sizingDemandSeries=true`). Each row then also has
`demand.series`, a list of `[time, replicas]` pairs, one per sample, with `time` in
Unix seconds.

When `eppKedaSaturation.scaledObject.peakPrefillThroughput` is set (the token-aware scenarios), the
report also gives the ideal prefill:decode ratio and pool sizes, rate-matched from the measured token
rates. Set `peakDecodeThroughput` to make the decode side exact. See
[Prefill:decode ratio](../docs/token-aware-autoscaling.md#prefilldecode-ratio).

**Limits.** The loop is open: the real pool does not grow, so its per-replica
load does not fall the way it would after a real scale-up. Each decision means
"what KEDA would do for this traffic now". Model load time is not modelled.
Triggers that count pods (`metricType: Value`, `cpu`, `memory`) see the shadow's
gated pods rather than the model servers. The guides' triggers are all
`AverageValue` and do not depend on pods. A namespace `ResourceQuota` on `pods`
counts the gated pods.

---

## Container Images

The tool uses several container images across different components. Which config key controls which image depends on the deployment method (standalone vs. modelservice).

### Image Config Paths

All images are defined in `defaults.yaml`. There are two groups: the shared `images` section and per-component overrides.

**Shared images** (under `images`):

| Key | Default | Used by |
|-----|---------|---------|
| `images.vllm` | `docker.io/vllm/vllm-openai:auto` | Modelservice decode/prefill pods, standalone fallback |
| `images.benchmark` | `ghcr.io/llm-d/llm-d-benchmark:auto` | Download job, harness pod, data access pod, eval-containers report sidecar and run summary pod |
| `images.routerEndpointPicker` | `ghcr.io/llm-d/llm-d-router-endpoint-picker-dev:auto` | llm-d-router EPP |
| `images.routingSidecar` | `ghcr.io/llm-d/llm-d-routing-sidecar:auto` | Modelservice routing sidecar (proxy in front of vLLM) |
| `images.udsTokenizer` | `ghcr.io/llm-d/llm-d-uds-tokenizer:auto` | Legacy UDS tokenizer. **No longer wired to `router.tokenizer`** -- the llm-d-router chart runs its own `vllm-render` sidecar, configured via `router.tokenizer.image`. Retained only for scenarios that reference it as an init container via `imageKey: udsTokenizer`. |
| `images.python` | `python:3.10` | Utility containers |
| `images.vllmOpenai` | `docker.io/vllm/vllm-openai:auto` | Not currently used by any template (reserved) |
| `images.inferenceSim` | `ghcr.io/llm-d/llm-d-inference-sim:<pinned>` | Not used by templates directly; sim scenarios point `images.vllm` at it via `${images.inferenceSim.repository}` / `${images.inferenceSim.tag}` |

**Per-component images** (override the shared defaults):

| Key | Default | Used by |
|-----|---------|---------|
| `standalone.image` | `docker.io/vllm/vllm-openai:auto` | Standalone vLLM container |
| `standalone.launcher.image` | _(falls back to `standalone.image`)_ | Standalone launcher container (repo/tag only) |
| `wva.image` | `ghcr.io/llm-d/llm-d-workload-variant-autoscaler:auto` | Workload Variant Autoscaler |

Each image key has `repository`, `tag`, and `pullPolicy` sub-fields. The one exception is `standalone.launcher` --its pull policy is set via a separate flat key `standalone.launcher.imagePullPolicy` (defaults to `Always`), not nested under `image`.

### Which Template Uses Which Image

| Template | Image Config | Component |
|----------|-------------|-----------|
| `04_download_job.yaml.j2` | `images.benchmark` | Model download job |
| `06_pod_access_to_harness_data.yaml.j2` | `images.benchmark` | Harness data access pod |
| `12_router-values.yaml.j2` | `images.routerEndpointPicker` | llm-d-router EPP |
| `13_ms-values.yaml.j2` (decode) | `images.vllm` | Decode pods in modelservice |
| `13_ms-values.yaml.j2` (prefill) | `images.vllm` | Prefill pods in modelservice |
| `13_ms-values.yaml.j2` (sidecar) | `images.routingSidecar` | Routing sidecar in modelservice |
| `13_ms-values.yaml.j2` (init containers) | `images.<imageKey>` | Per-init-container, via `imageKey:` (defaults to `images.benchmark`) |
| `14_standalone-deployment_yaml.j2` | `standalone.image` | Standalone vLLM container |
| `14_standalone-deployment_yaml.j2` (launcher) | `standalone.launcher.image` | Standalone launcher container |
| `19_wva-kustomize.yaml.j2` | `wva.image` | Workload Variant Autoscaler |
| `20_harness_pod.yaml.j2` | `images.benchmark` | Benchmark harness pod |
| `20_harness_pod.yaml.j2` (eval-containers task) | `harness.evalImage` | The eval task container; its `report` sidecar uses `images.benchmark` |

### Fallback Chains

Templates use Jinja2 `default()` filters to create fallback chains. If a per-component image isn't set, the template falls back to the shared `images` section.

**Standalone main container:**

```
standalone.image.repository  maps to  images.vllm.repository
standalone.image.tag         maps to  images.vllm.tag
standalone.image.pullPolicy  maps to  images.vllm.pullPolicy
```

Since `standalone.image` is explicitly set in `defaults.yaml` (`docker.io/vllm/vllm-openai:auto`), the `images.vllm` fallback only kicks in if you clear `standalone.image` in your scenario. The `auto` tag is resolved at render time by the `VersionResolver`. In practice, to change the standalone image you must override `standalone.image` directly.

**Standalone launcher container** (three-level chain for repo/tag):

```
standalone.launcher.image.repository  maps to  standalone.image.repository  maps to  images.vllm.repository
standalone.launcher.image.tag         maps to  standalone.image.tag         maps to  images.vllm.tag
standalone.launcher.imagePullPolicy   maps to  'Always' (hardcoded default, no fallback chain)
```

Note: the launcher's `imagePullPolicy` is a flat key on `standalone.launcher`, not nested under `standalone.launcher.image`. It does not inherit from `standalone.image.pullPolicy`.

**Modelservice decode/prefill containers:**

```
decode container imagePullPolicy:  decode.vllm.imagePullPolicy  maps to  images.vllm.pullPolicy  maps to  'IfNotPresent'
prefill container imagePullPolicy: prefill.vllm.imagePullPolicy  maps to  images.vllm.pullPolicy  maps to  'IfNotPresent'
```

Setting `images.vllm.pullPolicy: Always` in your scenario applies to both decode and prefill containers. Per-role overrides via `decode.vllm.imagePullPolicy` or `prefill.vllm.imagePullPolicy` take precedence.

**Everything else** (download job, harness, etc.) reads directly from the `images` section with no fallback chain.

### Overriding Images

**Standalone deployment** (gpu, cpu, spyre examples):

Override `standalone.image` in your scenario:

```yaml
scenario:
  - name: "my-standalone"
    standalone:
      enabled: true
      image:
        repository: docker.io/vllm/vllm-openai
        tag: v0.8.5
        pullPolicy: Always
```

**Modelservice deployment** (optimized-baseline, pd-disaggregation, etc.):

Override `images.vllm` in your scenario. The `pullPolicy` applies to both decode and prefill containers:

```yaml
scenario:
  - name: "my-modelservice"
    images:
      vllm:
        repository: quay.io/myorg/vllm-dev
        tag: latest
        pullPolicy: Always
```

To override pull policy for a specific role only:

```yaml
scenario:
  - name: "my-modelservice"
    images:
      vllm:
        repository: quay.io/myorg/vllm-dev
        tag: latest
    decode:
      vllm:
        imagePullPolicy: Always    # decode only
```

**Benchmark harness / download job:**

Override `images.benchmark`:

```yaml
scenario:
  - name: "my-deployment"
    images:
      benchmark:
        repository: my-registry/llm-d-benchmark
        tag: dev-branch
```

**Router EPP:**

Override `images.routerEndpointPicker`:

```yaml
scenario:
  - name: "my-deployment"
    images:
      routerEndpointPicker:
        repository: my-registry/llm-d-router-endpoint-picker
        tag: v1.2.3
```

**Routing sidecar:**

This is read directly from `images.routingSidecar` -- override the same way:

```yaml
scenario:
  - name: "my-deployment"
    images:
      routingSidecar:
        tag: v0.8.0
```

There is no per-block image field on `routing.proxy` -- the `images.*` entry is the single source of truth.

**EPP tokenizer sidecar:**

`router.tokenizer` is the exception: it is passed through to the llm-d-router
chart verbatim, so its image is set on the block itself rather than under
`images.*`. Useful when the chart default (`docker.io/vllm/vllm-openai-cpu`,
amd64-only) does not match your nodes:

```yaml
scenario:
  - name: "my-deployment"
    modelservice:
      router:
        tokenizer:
          enabled: true
          image:
            registry: my-registry
            repository: vllm-openai-cpu
            tag: v0.19.1
```

**Init containers** (`decode.initContainers[*]`, `prefill.initContainers[*]`, `standalone.initContainers[*]`):

Three options, in order of preference:

1. `imageKey: <entry>` -- references `images.<entry>` from `defaults.yaml` (recommended; tracks version bumps automatically). Inherits `imagePullPolicy` from the same entry when not set on the init container.

2. `image: <full-string>` -- direct override; supports `:auto` tag resolution via the registry. Use for one-off images that don't have an `images.*` entry.

3. Neither -- the template falls back to `images.benchmark`.

```yaml
decode:
  initContainers:
    - name: preprocess
      imageKey: benchmark              # tracks images.benchmark
      command: [...]
    - name: my-custom
      image: my-registry/init:v1.0     # one-off override; no images.* entry needed
      command: [...]
```

To change the image used by every `imageKey: benchmark` reference at once, override `images.benchmark` in your scenario (same as any other entry above). Setting both `image:` and `imageKey:` on the same init container is a config error and aborts plan generation; an unknown `imageKey` does too (the error message lists the available keys).

**How to tell which one to use:** Check whether your specification's scenario has `standalone.enabled: true`. If it does, the vLLM serving image comes from `standalone.image`. Otherwise (modelservice path), it comes from `images.vllm`. You can verify by running `plan` and inspecting the rendered YAML in the stack output directory.

**Image override logging:** When a scenario pins an image to a non-auto tag, the renderer logs the override during plan rendering. For example: `Image override: vllm pinned to us.icr.io/...:v1.1.1`. This makes it easy to see which images differ from the auto-resolved defaults.

After standup, the deployed images are recorded in the `llm-d-benchmark-standup-parameters` ConfigMap:

```bash
oc get configmap llm-d-benchmark-standup-parameters -n <namespace> -o yaml
```

---

## Private Registries (`vllmCommon.pullSecret`)

Set `vllmCommon.pullSecret` to the name of an existing pull secret and
`imagePullSecrets` is added to every pod spec the benchmark renders:

```yaml
vllmCommon:
  pullSecret: secret-example  # pragma: allowlist secret
```

Or without editing the scenario:

```bash
llmdbenchmark --spec examples/spyre standup --set 'vllmCommon.pullSecret=secret-example'  # pragma: allowlist secret
```

The secret must already exist in the namespace -- nothing here creates it:

```bash
oc create secret docker-registry secret-example \
  --docker-server=<registry-host> \
  --docker-username=<username> \
  --docker-password="$REGISTRY_PASSWORD" \
  -n <namespace>
```

Covered pod specs: decode and prefill (via the modelservice chart's pod-level
`extraConfig`), standalone, the model download job and daemonset, the harness
pod, the harness data-access pod, and the ephemeral pods used by smoketests.

> [!IMPORTANT]
> This does **not** reach the EPP pod or its `vllm-render` tokenizer sidecar.
> The llm-d-router chart exposes no `imagePullSecrets` field, so a private
> `router.tokenizer.image` (or EPP image) needs a different mechanism -- link
> the secret to the router's service account, or use the cluster-wide pull
> secret:
> ```bash
> oc secrets link <model-id-label> secret-example --for=pull -n <namespace>
> ```

---

## Pod Scheduling

### Priority Class

Set `priorityClassName` to control pod scheduling priority. This maps to the Kubernetes `priorityClassName` field on the pod spec.

**Set for all pods (recommended):**

```yaml
vllmCommon:
  priorityClassName: "high-priority"
```

This applies to decode, prefill, and standalone pods. Matches the bash `LLMDBENCH_VLLM_COMMON_PRIORITY_CLASS_NAME`.

**Override per role:**

```yaml
decode:
  priorityClassName: "high-priority"
prefill:
  priorityClassName: "low-priority"
```

Per-role values override `vllmCommon.priorityClassName`.

**Disable (default):**

Leave empty or set to `"none"`. No `priorityClassName` is rendered and pods use the cluster default priority.

> [!NOTE]
> The PriorityClass must already exist on the cluster. Create it with `kubectl apply` before standup. Example: `kubectl create priorityclass high-priority --value=1000 --global-default=false`

### Scheduler Name

Override the pod scheduler (e.g., for Spyre which requires `spyre-scheduler`):

```yaml
schedulerName: spyre-scheduler
```

This sets `schedulerName` on all modelservice pods. If not set, Kubernetes uses the default scheduler.

---

## Scenarios

Scenario files provide deployment-specific overrides that are merged on top of `defaults.yaml`. They configure things like model name, GPU count, namespace, image tags, and deployment topology.

### `scenarios/guides/`

Map directly to the [llm-d well-lit-path guides](https://github.com/llm-d/llm-d/tree/main/guides). Each scenario reproduces the deployment described in its corresponding guide.

| Scenario | Description |
|----------|-------------|
| `agentic-serving.yaml` | Reasoning and tool-call serving driven by OTel-trace replay |
| `epp-keda-saturation.yaml` | Optimized baseline plus EPP+KEDA saturation autoscaling (no WVA) |
| `fast-model-actuation.yaml` | Fast model actuation, kustomize deploy only |
| `fast-model-actuation-fast-model-actuation-keda.yaml` | Fast model actuation plus scale-from-zero KEDA |
| `fast-model-actuation-base.yaml` | Legacy name of `fast-model-actuation.yaml`, for release branches up to release-0.10 |
| `fast-model-actuation-keda.yaml` | Legacy name of `fast-model-actuation-fast-model-actuation-keda.yaml`, for release branches up to release-0.10 |
| `flow-control.yaml` | Optimized baseline with custom EPP flow-control plugins |
| `multimodal-serving-aggregation.yaml` | Multimodal serving, aggregated prefill and decode |
| `multimodal-serving-e-disaggregation.yaml` | Multimodal serving, encode disaggregated from prefill/decode |
| `nok8s.yaml` | vLLM, EPP and Envoy as local containers, no cluster |
| `optimized-baseline.yaml` | Qwen3-32B with inference scheduling plugins |
| `p2p-kv-cache-sharing.yaml` | Peer-to-peer KV cache sharing between pods |
| `pd-disaggregation.yaml` | Prefill/decode disaggregation |
| `precise-prefix-cache-routing.yaml` | Prefix cache aware routing |
| `predicted-latency-routing.yaml` | Routing on predicted request latency |
| `tiered-prefix-cache.yaml` | Tiered CPU/GPU prefix cache |
| `wide-ep.yaml` | Wide expert parallelism (DisaggregatedSet) |
| `workload-autoscaling.yaml` | Optimized baseline plus the Workload Variant Autoscaler |

#### Kustomize Deployment (`-t kustomize`)

Guide scenarios can be deployed via kustomize instead of the default modelservice/standalone methods. The tool parses the guide's README.md to extract `helm` and `kubectl` commands, resolves variables, and executes them in order.

```bash
llmdbenchmark --spec guides/optimized-baseline standup \
    -t kustomize -p my-namespace \
    --llmd-repo-path /path/to/llm-d
```

##### Kustomize Config Fields

```yaml
kustomize:
  enabled: true
  guideName: "optimized-baseline"    # Guide directory name under guides/
  repoPath: ""                       # Local path to llm-d repo (auto-cloned if empty)
  repoRef: "main"                    # Git ref to checkout
  gaieVersion: ""                    # GAIE CRD bundle version (auto-detected from README if empty)
  routerChartVersion: ""             # llm-d-router chart version (auto-detected from README; defaults to v0)
  acceleratorBackend: "gpu/vllm"     # Modelserver backend path
  monitoring: false                  # Apply the monitoring kustomize overlay and the guide README's monitoring commands
  overlayPath: ""                    # Path to additional kustomize overlay directory
  extraHelmValues: []                # Extra -f args for helm install/upgrade; ${VAR} and guides/... resolve as in the README's commands (e.g. ${REPO_ROOT}/guides/<guide>/router/x.values.yaml)
  extraHelmSets: {}                  # Extra --set args for helm install/upgrade; values resolve the same way
  guideVariableOverrides: {}         # Override/fill the guide README's ${VAR} values
  deployTimeout: 900                 # Seconds to wait for pods
  patches: []                        # Inline strategic merge patches (see below)
```

##### Inline Patches

Use `patches` to apply kustomize strategic merge patches on top of the guide's modelserver base. Each entry is a YAML manifest that gets merged with the matching resource.

Set replica counts (important -- upstream guides may set high defaults):

```yaml
kustomize:
  patches:
    - patch: |
        apiVersion: apps/v1
        kind: Deployment
        metadata:
          name: decode
        spec:
          replicas: 2
    - patch: |
        apiVersion: apps/v1
        kind: Deployment
        metadata:
          name: prefill
        spec:
          replicas: 1
```

Add a volume mount:

```yaml
kustomize:
  patches:
    - patch: |
        apiVersion: apps/v1
        kind: Deployment
        metadata:
          name: decode
        spec:
          template:
            spec:
              volumes:
                - name: triton-cache
                  emptyDir: {}
              containers:
                - name: modelserver
                  volumeMounts:
                    - mountPath: /.triton
                      name: triton-cache
```

Inject an HF_TOKEN env var for gated models (e.g. Llama). Set `HF_TOKEN` in your shell environment before running -- the tool auto-creates a `llm-d-hf-token` Kubernetes secret in the namespace. Then add this patch so the pod reads it:

```yaml
kustomize:
  patches:
    - patch: |
        apiVersion: apps/v1
        kind: Deployment
        metadata:
          name: decode
        spec:
          template:
            spec:
              containers:
                - name: modelserver
                  env:
                    - name: HF_TOKEN
                      valueFrom:
                        secretKeyRef:
                          name: llm-d-hf-token
                          key: HF_TOKEN
```

Env vars from patches are merged with the guide's existing env vars, not replaced. The container is matched by `name: modelserver`.

Set resource requests:

```yaml
kustomize:
  patches:
    - patch: |
        apiVersion: apps/v1
        kind: Deployment
        metadata:
          name: decode
        spec:
          template:
            spec:
              containers:
                - name: modelserver
                  resources:
                    limits:
                      nvidia.com/gpu: "4"
                    requests:
                      nvidia.com/gpu: "4"
```

Multiple patches can be combined in a single list -- they are applied in order.

Add a `target` to make an entry a JSON6902 patch: the `patch` is then a list of
operations applied to the object `target` selects. Use it for custom resources,
which have no strategic-merge schema -- a strategic patch on a `DisaggregatedSet`
replaces its whole `roles` list, while JSON6902 ops address one role by index:

```yaml
kustomize:
  patches:
    - target:
        group: disaggregatedset.x-k8s.io
        version: v1
        kind: DisaggregatedSet
        name: pd-disagg-vllm
      patch: |-
        - op: add
          path: /spec/roles/0/scaling
          value: {mode: External}
```

##### Environment Variables

| Variable | Effect |
|----------|--------|
| `HF_TOKEN` | Auto-creates a `llm-d-hf-token` secret in the namespace |
| `LLMDBENCH_PRIORITY_CLASS` | Injects `priorityClassName` on the decode Deployment (for clusters with pod priority/preemption policies) |

### `scenarios/examples/`

Minimal starting points for common hardware:

| Scenario | Description |
|----------|-------------|
| `cpu.yaml` | CPU-only deployment (no GPU, uses vllm-cpu-release image) |
| `gpu.yaml` | Standard NVIDIA GPU deployment |
| `sim.yaml` | Simulated inference (llm-d-inference-sim, no GPU required; minimal PVC and resources) |
| `spyre.yaml` | IBM Spyre accelerator |

### `scenarios/cicd/`

Used by automated CI/CD pipelines:

| Scenario | Description |
|----------|-------------|
| `kind.yaml` | Kind cluster with `llm-d-inference-sim` (no GPU, CPU-only, public model). Exercises the full modelservice and standalone paths in CI. |
| `gke.yaml` | Google Kubernetes Engine with H100 |
| `cks.yaml` | Cloud Kubernetes Service with H200 |
| `ocp.yaml` | OpenShift Container Platform with Istio |

### Creating a New Scenario

1. Start from an existing scenario or from scratch
2. Only specify the values you want to override -- everything else comes from `defaults.yaml`
3. Place it under `config/scenarios/` in the appropriate subdirectory

Example minimal scenario:

```yaml
scenario:
  - name: "my-deployment"

    model:
      name: meta-llama/Llama-3.1-8B
      path: models/meta-llama/Llama-3.1-8B
      huggingfaceId: meta-llama/Llama-3.1-8B

    # Deployment method -- choose one
    modelservice:
      enabled: true
    standalone:
      enabled: false

    decode:
      replicas: 2
      resources:
        limits:
          memory: 64Gi
          cpu: "16"
        requests:
          memory: 64Gi
          cpu: "16"

    harness:
      name: inference-perf
      experimentProfile: sanity_random.yaml

    workDir: "~/data/my-deployment"
```

---

## Specifications

Specification files are the entry points for the CLI. Each is a Jinja2 template (`.yaml.j2`) that declares paths to the defaults, templates, and scenario files, plus optional experiment definitions.

### Required Fields

Every specification must declare three paths:

```yaml
{% set base_dir = base_dir | default('../') -%}
base_dir: {{ base_dir }}

values_file:
  path: {{ base_dir }}/config/templates/values/defaults.yaml

template_dir:
  path: {{ base_dir }}/config/templates/jinja
```

### Optional Fields

```yaml
scenario_file:
  path: {{ base_dir }}/config/scenarios/guides/optimized-baseline.yaml

experiments:
  - name: "experiment-name"
    attributes:
      - name: "setup"
        factors: [...]
        treatments: [...]
      - name: "run"
        factors: [...]
        treatments: [...]
```

### Specification Auto-Discovery

The `--spec` flag supports three input forms --you don't need to type the full path:

| Form | Example | Resolves to |
|------|---------|-------------|
| **Bare name** | `--spec gpu` | `config/specification/examples/gpu.yaml.j2` |
| **Category/name** | `--spec guides/optimized-baseline` | `config/specification/guides/optimized-baseline.yaml.j2` |
| **Full path** | `--spec config/specification/guides/optimized-baseline.yaml.j2` | Used as-is |

The `.yaml.j2` suffix is added automatically. If a bare name matches files in multiple categories, you'll be prompted to disambiguate with the category prefix.

### The `base_dir` Variable

All paths are relative to `base_dir`, which defaults to `../` (the repository root when running from the repo directory). Override it with `--bd`:

```bash
llmdbenchmark --bd /path/to/repo --spec optimized-baseline plan
```

### Creating a New Specification

1. Create a scenario YAML under `config/scenarios/` with your deployment overrides
2. Create a specification template under `config/specification/` in the appropriate category subdirectory:

```yaml
{% set base_dir = base_dir | default('../') -%}
base_dir: {{ base_dir }}

values_file:
  path: {{ base_dir }}/config/templates/values/defaults.yaml

template_dir:
  path: {{ base_dir }}/config/templates/jinja

scenario_file:
  path: {{ base_dir }}/config/scenarios/my-scenario.yaml
```

3. Run: `llmdbenchmark --spec my-spec plan`

#### Naming and Collisions

Choose a **unique file name** for your specification. Auto-discovery searches across all subdirectories under `config/specification/`, so two files with the same base name in different categories will collide:

```text
config/specification/
    guides/optimized-baseline.yaml.j2     <- exists
    examples/optimized-baseline.yaml.j2   <- collision!
```

Running `--spec optimized-baseline` with both present produces an error:

```text
Ambiguous specification name 'optimized-baseline' matches 2 files:
  - /path/to/config/specification/examples/optimized-baseline.yaml.j2
  - /path/to/config/specification/guides/optimized-baseline.yaml.j2

Use category/name to disambiguate, e.g.
'--spec guides/optimized-baseline' or '--spec examples/optimized-baseline'.
```

To avoid this:

- **Use a distinct name** that reflects your use case (e.g. `my-team-inference.yaml.j2` instead of reusing `optimized-baseline.yaml.j2`)
- **Or always use category/name** when specs share a base name: `--spec guides/optimized-baseline`

### Experiments

To add parameter sweeps, include an `experiments` section. Experiments have two attribute categories:

- **`setup`** -- Parameters that change the deployment (e.g., replicas, scheduler plugin). Each treatment generates a separate rendered stack.
- **`run`** -- Parameters that change the benchmark workload (e.g., concurrency, prompt length). Used during the run phase, not standup.

Each category contains:

| Field | Purpose |
|-------|---------|
| `factors` | Parameters being varied, each with a list of `levels` (possible values) |
| `constants` | Fixed parameters applied to every treatment (optional) |
| `treatments` | Explicit combinations of factor levels to test |

### Available Specifications

**Guides:**

Every guide specification stands up on its own. Sweeps are supplied
separately with `--experiments` (see [Experiments](#experiments)); the
right column names the file under `experiments/` that matches the guide.

| Specification | Matching experiment |
|---------------|---------------------|
| `agentic-serving.yaml.j2` | -- |
| `epp-keda-saturation.yaml.j2` | -- |
| `fast-model-actuation.yaml.j2` | -- |
| `fast-model-actuation-fast-model-actuation-keda.yaml.j2` | -- |
| `fast-model-actuation-base.yaml.j2` | -- |
| `fast-model-actuation-keda.yaml.j2` | -- |
| `flow-control.yaml.j2` | -- |
| `multimodal-serving-aggregation.yaml.j2` | -- |
| `multimodal-serving-e-disaggregation.yaml.j2` | -- |
| `nok8s.yaml.j2` | -- |
| `optimized-baseline.yaml.j2` | `optimized-baseline.yaml` |
| `p2p-kv-cache-sharing.yaml.j2` | -- |
| `pd-disaggregation.yaml.j2` | `pd-disaggregation.yaml` |
| `precise-prefix-cache-routing.yaml.j2` | `precise-prefix-cache-aware.yaml` |
| `predicted-latency-routing.yaml.j2` | -- |
| `tiered-prefix-cache.yaml.j2` | `tiered-prefix-cache.yaml` |
| `wide-ep.yaml.j2` | -- |
| `workload-autoscaling.yaml.j2` | -- |

**Examples:** `cpu.yaml.j2`, `fma.yaml.j2`, `gpu.yaml.j2`, `launcher.yaml.j2`, `multi-model-optimized-baseline.yaml.j2`, `sim.yaml.j2`, `spyre.yaml.j2`, `spyre-s390x.yaml.j2`

**CI/CD:** `cks.yaml.j2`, `gke.yaml.j2`, `kind.yaml.j2`, `ocp.yaml.j2`, `ocp-keda.yaml.j2`, `ocp-keda-fma-hotstart.yaml.j2`, `ocp-keda-fma-warmstart.yaml.j2`

**Experimental:** `eval-containers-aider-polyglot.yaml.j2`, `eval-containers-aider-polyglot-gpu.yaml.j2`, `eval-containers-gaia.yaml.j2`, `eval-containers-gaia-gpu.yaml.j2`, `kimi-k3-h100.yaml.j2`

---

## Usage

```bash
# Plan (render templates into manifests)
llmdbenchmark --spec optimized-baseline plan

# Standup (plan + apply to cluster)
llmdbenchmark --spec optimized-baseline standup

# Dry run
llmdbenchmark --spec optimized-baseline --dry-run standup

# Teardown
llmdbenchmark --spec optimized-baseline teardown

# Override namespace at runtime
llmdbenchmark --spec optimized-baseline standup -p my-ns

# Override deployment method
llmdbenchmark --spec optimized-baseline standup -t standalone

# Use category/name to disambiguate
llmdbenchmark --spec guides/optimized-baseline standup

# Full path still works
llmdbenchmark --spec config/specification/guides/optimized-baseline.yaml.j2 standup
```

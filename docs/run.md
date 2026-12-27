## Concept
Use a specific harness to generate workloads against a stack serving a large language model, according to a specific workload profile. To this end, a new `pod`, `llmdbench-${LLMDBENCH_HARNESS_NAME}-launcher`, is created on the target cluster, with an associated `pvc` (by default `workload-pvc`) to store experimental data. Once the "launcher" `pod` completes its run - which will include data collection **and data analysis** - the experimental data is then extracted from the "workload-pvc" back to the experimenter's workstation.

> [!NOTE]
> The first `run` against a namespace prepares the harness infrastructure: the harness namespace, an HF token secret, and a preprocess ConfigMap, plus (unless `--no-pvc` is set) the workload PVC and data-access pod. On a fresh namespace this first run pays the PVC bind wait (`--pvc-bind-timeout`, default 240s) before the harness pod can start; later runs against the same namespace reuse the existing infrastructure.

> [!NOTE]
> The harness pod runs `kubectl` against the cluster (vLLM metrics scraping, `collect_metrics.sh`) with the kubeconfig you ran `llmdbenchmark` with. Each run stores that kubeconfig (base64) under the key `LLMDBENCH_BASE64_CONTEXT_CONTENTS` of the Secret named by `control.contextSecretName` (default `llmdbench-context`) in the harness namespace, and the pod reads `LLMDBENCH_BASE64_CONTEXT_CONTENTS` from it via `secretKeyRef`, so no credential appears in the Pod spec or in the rendered pod YAML saved in the workspace. The run creates the Secret, or patches only that key when it exists, so standup's key in the same Secret is left untouched. Run cleanup keeps the Secret, because standup and other stacks share it; `teardown` deletes it. If the run cannot write the Secret (no `create`/`patch` on secrets), it logs a warning and starts the pod without the kubeconfig, so in-pod `kubectl` falls back to the pod's ServiceAccount.

## Metrics
For a discussion of candidate relevant metrics, please consult this [document](https://docs.google.com/document/d/1SpSp1E6moa4HSrJnS4x3NpLuj88sMXr2tbofKlzTZpk/edit?resourcekey=0-ob5dR-AJxLQ5SvPlA4rdsg&tab=t.0#heading=h.qmzyorj64um1)

| Category | Metric | Unit |
| ---------| ------- | ----- |
| Throughput | Output tokens / second | tokens / second |
| Throughput | Input tokens / second | tokens / second |
| Throughput | Requests / second | qps |
| Latency    | Time per output token (TPOT) | ms per output token |
| Latency    | Time to first token (TTFT) | ms |
| Latency    | Time per request (TTFT + TPOT * output length) | seconds per request |
| Latency    | Normalized time per output token (TTFT/output length +TPOT) aka NTPOT | ms per output token |
| Latency    | Inter Token Latency (ITL) - Time between decode tokens within a request | ms per output token |
| Correctness | Failure rate | queries |
| Experiment | Benchmark duration | seconds |

## Workloads
For a discussion of relevant workloads, please consult this [document](https://docs.google.com/document/d/1Ia0oRGnkPS8anB4g-_XPGnxfmOTOeqjJNb32Hlo_Tp0/edit?tab=t.0)

| Workload                               | Use Case            | ISL    | ISV   | OSL    | OSV    | OSP    | Latency   |
| -------------------------------------- | ------------------- | ------ | ----- | ------ | ------ | ------ | ----------|
| Interactive Chat                       | Chat agent          | Medium | High  | Medium | Medium | Medium | Per token |
| Classification of text                 | Sentiment analysis  | Medium |       | Short  | Low    | High   | Request   |
| Classification of images               | Nudity filter       | Long   | Low   | Short  | Low    | High   | Request   |
| Summarization / Information Retrieval  | Q&A from docs, RAG  | Long   | High  | Short  | Medium | Medium | Per token |
| Text generation                        |                     | Short  | High  | Long   | Medium | Low    | Per token |
| Translation                            |                     | Medium | High  | Medium | Medium | High   | Per token |
| Code completion                        | Type ahead          | Long   | High  | Short  | Medium | Medium | Request   |
| Code generation                        | Adding a feature    | Long   | High  | Medium | High   | Medium | Request   |

## Profiles
A list of pre-defined profiles, each specific to particular harness, can be found on subdirectories under `workloads/profiles`.

```
📦 workload
 + 📂 profiles
 | + 📂 guidellm
 | | + 📜 sanity_concurrent.yaml.in
 | + 📂 nop
 | | + 📜 nop.yaml.in
 | + 📂 inference-perf
 | | + 📜 sanity_random.yaml.in
 | | + 📜 summarization_synthetic.yaml.in
 | | + 📜 chatbot_sharegpt.yaml.in
 | | + 📜 shared_prefix_synthetic.yaml.in
 | | + 📜 chatbot_synthetic.yaml.in
 | | + 📜 code_completion_synthetic.yaml.in
 | + 📂 vllm-benchmark
 | | + 📜 sanity_random.yaml.in
 | | + 📜 random_concurrent.yaml.in
```
What is shown here are the workload profile **templates** (hence, the `yaml.in`) and for each template, parameters which are specific for a particular standup are automatically replaced to generate a `yaml`. This rendered workload profile is then stored as a `configmap` on the target `Kubernetes` cluster. An illustrative example follows (`inference-perf/sanity_random.yaml.in`) :

```
load:
  type: constant
  stages:
  - rate: 1
    duration: 30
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
    min: 10             # min length of the synthetic prompts
    max: 100            # max length of the synthetic prompts
    mean: 50            # mean length of the synthetic prompts
    std_dev: 10         # standard deviation of the length of the synthetic prompts
    total_count: 100    # total number of prompts to generate to fit the above mentioned distribution constraints
  output_distribution:
    min: 10             # min length of the output to be generated
    max: 100            # max length of the output to be generated
    mean: 50            # mean length of the output to be generated
    std_dev: 10         # standard deviation of the length of the output to be generated
    total_count: 100    # total number of output lengths to generate to fit the above mentioned distribution constraints
report:
  request_lifecycle:
    summary: true
    per_stage: true
    per_request: true
storage:
  local_storage:
    path: /workspace
```

Entries `REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL` and `REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL` will be automatically replaced with the current value of the environment variables `LLMDBENCH_DEPLOY_CURRENT_MODEL` and `LLMDBENCH_HARNESS_STACK_ENDPOINT_URL` respectively.

In addition to that, **any other parameter (on the workload profile) can be ovewritten** by setting a list of `<key>,<value>` as the contents of environment variable `LLMDBENCH_HARNESS_EXPERIMENT_PROFILE_OVERRIDES`.

Finally, new workload profiles can manually crafted and placed under the correct directory. Once crafted, these can then be used by the `run.sh` executable.

## Use
An invocation of `run.sh` without any parameters will result in using all the already defined default values (consult the table below).

If a particular `llm-d` stack was stood up using a highly customized scenario file (e.g., with a different model name, specific `max_model_len`, specific network card), it should be included when invoking `./run.sh`. i.e., `./run.sh -c <scenario>`

The command line parameters allow one to override even individual parameters on a particular workload profile. e.g., `./run.sh -c <scenario> -l inference-perf -w sanity_random -o min=20,total_count=200`

> [!IMPORTANT]
> `run.sh` can, and usually is, used against a stack which was deployed by other means (i.e., outside the `standup.sh` in `llm-d-benchmark).


The following table displays a comprehensive list of environment variables (and corresponding command line parameters) which control the execution of `./run.sh`

> [!NOTE]
> Evidently, `./e2e.sh`, as the executable that **combines** `./setup/standup.sh`, `run.sh` and `setup/teardown.sh` into a singe operation can also consume the (workload) profile.

| Variable                                       | Meaning                                        | Note                                                |
| ---------------------------------------------  | ---------------------------------------------- | --------------------------------------------------- |
| LLMDBENCH_DEPLOY_SCENARIO                      | File containing multiple environment variables which will override defaults | If not specified, defaults to (empty) `none.sh`. Can be overriden with CLI parameter `-c/--scenario` |
| LLMDBENCH_DEPLOY_MODEL_LIST                     | List (comma-separated values) of models to be run against | Default=`meta-llama/Llama-3.2-1B-Instruct`. Can be overriden with CLI parameter `-m/--models` |
| LLMDBENCH_VLLM_COMMON_NAMESPACE                | Namespace where the `llm-d` stack was stood up | Default=`llmdbench`. Can be overriden with CLI parameter `-p/--namespace` |
| LLMDBENCH_HARNESS_NAMESPACE                    | The `namespace` where the `pod` `llmdbench-${LLMDBENCH_HARNESS_NAME}-launcher` will be created | Default=`${LLMDBENCH_VLLM_COMMON_NAMESPACE}`. Can be overriden with CLI parameter `-p/--namespace`.|
| LLMDBENCH_DEPLOY_METHODS                       | List (comma-separated values) of standup methods | Default=`modelservice`. Can be overriden with CLI parameter `-t/--methods` |
| LLMDBENCH_HARNESS_PROFILE_HARNESS_LIST         | Lists all harnesses available to use           | Automatically populated by listing the directories under `workload/profiles` |
| LLMDBENCH_HARNESS_NAME                         | Specifies harness (load generator) to be used  | Default=`inference-perf`. Can be overriden with CLI parameter `-l/--harness`  |
| LLMDBENCH_HARNESS_EXPERIMENT_PROFILE           | Specifies workload to be used (by the harness) | Default=`sanity_random.yaml`. Can be overriden with CLI parameter `-w/--workload` |
| LLMDBENCH_HARNESS_EXPERIMENT_PROFILE_OVERRIDES | A list of key,value pairs overriding entries on the workload file | Default=(empty).Can be overriden with CLI parameter `-o/--overrides`|
| LLMDBENCH_HARNESS_EXECUTABLE                   | Name of the executable inside `llm-d-benchmark` container | default=`llm-d-benchmark.sh`. Can be overriden for debug/experimentation |
| LLMDBENCH_HARNESS_CONDA_ENV_NAME               | Local conda environment name                   | Default=`${LLMDBENCH_HARNESS_NAME}-runner`. |
| LLMDBENCH_HARNESS_WAIT_TIMEOUT                 | How long to wait for `pod` `llmdbench-${LLMDBENCH_HARNESS_NAME}-launcher` to complete its execution | Default=`3600`. Can be overriden with CLI parameter `-s/--wait |
| LLMDBENCH_HARNESS_CPU_NR                       | How many CPUs should be requested for `pod` `llmdbench-${LLMDBENCH_HARNESS_NAME}-launcher` | Default=`16` |
| LLMDBENCH_HARNESS_CPU_MEM                      | How many CPUs should be requested for `pod` `llmdbench-${LLMDBENCH_HARNESS_NAME}-launcher` | Default=`32Gi` |
| LLMDBENCH_HARNESS_PVC_NAME                     | The `pvc` where experimental results will be stored | Default=`workload-pvc`. Can be overriden with CLI parameter `-k/--pvc`      |
| LLMDBENCH_HARNESS_PVC_SIZE                     | The size of the `pvc` where experimental results will be stored | Default=`20Gi` |
| LLMDBENCH_DATA_COLLECT                         | How much result data is copied to this machine: `default` (`oc cp`), `fast` (compressed `oc exec \| tar`), `results` (reports/metadata only) or `skip` (nothing; results stay on the PVC) | Default=`default`. Can be overriden with CLI parameter `--data-collect` |
| LLMDBENCH_NO_PVC                               | Run without the workload PVC/data-access pod (`--no-pvc`); harness pods use an emptyDir and results are copied from the pods into the workspace | Default=(empty). Can be overriden with CLI parameter `--no-pvc` |
| LLMDBENCH_HARNESS_SKIP_RUN                     | Skip the execution of the experiment, and only collect data already on the `pvc` | Default=(empty) |
| LLMDBENCH_HARNESS_LOAD_PARALLELISM             | Controls the number harness pods which will be created to generate load (all pods execute the same workload profile) | Default=`1`, can be overriden with ` -j/--parallelism` |
| LLMDBENCH_HARNESS_ENVVARS_TO_YAML              | List all environment variables to be added to all harness pods | Default=`LLMDBENCH_RUN_EXPERIMENT`, can be overriden with `-g/--envvarspod` |
| LLMDBENCH_HARNESS_DEBUG                        | Execute harness in "debug-mode" (i.e., `sleep infinity`) | Default=`0`.  Can be overriden with CLI parameter `-d/--debug`|
| LLMDBENCH_COMPRESS                             | Compress each result set on the `pvc` before collecting it, so the archive rather than the raw tree crosses the tunnel (benchmark reports, `run_metadata.yaml` and `experiment-summary.yaml` and `per_request_lifecycle_metrics.json` stay plain) | Default=`1`. Can be overriden with CLI parameter `--compress/--no-compress` |
| LLMDBENCH_COMPRESS_LEVEL                       | zstd compression level | Default=`10`. Can be overriden with CLI parameter `--compress-level` |

> [!TIP]
> In case the full path is ommited for the (workload) profile (either by setting `LLMDBENCH_HARNESS_EXPERIMENT_PROFILE` or CLI parameter `-w/--workload`), it is assumed that the file exists inside the `workload/profiles/<harness name>` folder

## Multi-Stack Runs

When a scenario defines more than one stack (e.g.
[`examples/multi-model-optimized-baseline`](../config/scenarios/examples/multi-model-optimized-baseline.yaml)),
every per-stack step in the `run` phase executes once per rendered stack -
endpoint detection, model verification, profile rendering, configmap creation,
harness deploy, wait, and collect. Each stack's results are collected into
its own experiment-ID-keyed subdirectory under the workspace. For
copy-paste recipes covering the whole multi-model lifecycle, see
[multi-model.md](multi-model.md).

**Per-stack endpoints.** For shared-HTTPRoute scenarios (`httpRoute.mode: shared`
in the scenario file), step 03 `detect_endpoint` bakes the stack's path prefix
into the detected URL - e.g. `http://gw:80/qwen3-06b` for stack `qwen3-06b`.
Every downstream step treats the endpoint as an opaque base URL, so:

- `test_model_serving` hits `http://gw:80/qwen3-06b/v1/models`.
- The harness pod env var `LLMDBENCH_HARNESS_STACK_ENDPOINT_URL` becomes
  `http://gw:80/qwen3-06b`; the harness script then calls
  `${endpoint_url}/v1/completions` which resolves to
  `http://gw:80/qwen3-06b/v1/completions`.
- The shared HTTPRoute rewrites `/qwen3-06b/*` -> `/*` so the upstream vLLM
  still sees `/v1/completions` and its friends.

Nothing in the harness scripts changes - the routing prefix is invisible to them.

**Parallelism knobs.** `--parallel N` (default 4) caps how many stacks the
executor runs per-stack steps for at once. Set `--parallel 1` to serialize
for easier debugging, especially when multi-stack harness pods compete for
the same accelerator nodes. (Note: the `smoketest` phase always runs stacks
sequentially regardless of `--parallel`, since interleaved `/health` and
`/v1/models` probes across stacks make failures harder to read.)

### Discovering deployed endpoints

After standup, `--list-endpoints` prints a table of per-stack routing URLs
and a copy-paste block of ready-to-run invocations - no harness pods
launched:

```bash
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p <namespace> --list-endpoints
```

Useful when you've forgotten the stack names, the gateway IP, or just want
a quick sanity-check that both pools resolved correctly. The flag runs
the full render pipeline (so the printed endpoints match exactly what a
real `standup` would produce) and then short-circuits before launching
any harness pods.

### Targeting a single pool (`--stack`)

`--stack NAME` (or comma-separated list) restricts run execution to one
stack. Endpoint URL auto-resolves for the selected stack - no need to
pass `--endpoint-url` manually:

```bash
# Benchmark qwen3-06b only with guidellm, two parallel harness pods
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p <namespace> \
  --stack qwen3-06b \
  -l guidellm -w sanity_random.yaml -j 2
```

`--stack` also works on `standup`, `smoketest`, and `teardown`. Unknown
names fail loudly with a list of valid ones. Available via
`LLMDBENCH_STACK` env var too.

### CLI overrides in multi-stack scenarios

| Flag | Multi-stack behavior |
|------|----------------------|
| `-p / --namespace` | Applies to every stack (namespaces are scenario-wide). |
| `-t / --methods` | Applies to every stack. |
| `--monitoring` | Applies to every stack. |
| `-u / --wva` | Applies to every stack. |
| `-l / --harness`, `-w / --workload`, `-o / --overrides` | Applies to every stack's harness pod - all stacks run the same workload. |
| `-j / --parallelism` | Applies to every stack - each stack launches N parallel harness pods. |
| `--endpoint-url` | Single endpoint for run-only mode; bypasses auto-detect. In multi-stack, only meaningful when combined with `--stack` (otherwise every stack targets the same endpoint, which is rarely desired). |
| `--stack NAME[,NAME...]` | Scopes every per-stack step to the named subset. |
| **`--set KEY=VALUE`** (scenario overrides) | **Applies to every stack unless the key carries a `stack:` or glob prefix** - e.g. `--set 'llama-31-8b:decode.replicas=4'`. Unlike `-m`, an unprefixed `--set` still applies to every stack when `--stack` narrows the deployment: `--stack` picks what is *deployed*, the prefix picks what is *modified*. A selector matching no stack is a hard error. See [standup.md](standup.md#scoping-overrides-in-multi-stack-scenarios). |
| **`-m / --models`** | **Scopes to the filter when `--stack NAME` names exactly one stack** - only that stack's model is overridden; siblings keep their scenario-defined models. Without `--stack` (or with a broader filter), `-m` applies to every stack and emits a warning - that collapses a multi-model scenario into N copies of one model, which is almost never desired. |

So the clean pattern for "rerun pool A against a different model":

```bash
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p <ns> \
  --stack qwen3-06b \
  --model meta-llama/Llama-3.2-3B \
  -l inference-perf -w sanity_random.yaml
```

The filter scopes `-m` to one stack; sibling stacks are left alone.

The rule: anything that's inherently per-stack configuration (model name,
path, shortName) is best edited in the scenario YAML, not overridden via
CLI. CLI flags are designed to override *scenario-wide* knobs (namespace,
harness, workload) uniformly across every stack - or, when combined with
`--stack`, to target a single stack without disturbing the others.

### Benchmarking a single stack from a multi-stack scenario

Preferred - use `--stack`, endpoint auto-resolves:

```bash
# After standup of examples/multi-model-optimized-baseline
llmdbenchmark --spec examples/multi-model-optimized-baseline run -p <namespace> \
  --stack qwen3-06b \
  -l inference-perf -w sanity_random.yaml
```

Equivalent - pin `--endpoint-url` yourself (useful if the scenario file
isn't available locally):

```bash
llmdbenchmark run \
  --endpoint-url http://<gateway>:80/qwen3-06b \
  --model Qwen/Qwen3-0.6B \
  --namespace <namespace> \
  -l inference-perf -w sanity_random.yaml
```

Include the path prefix in the URL exactly as shown - the HTTPRoute
rewrites it away before the request reaches vLLM.

## Per-Band Traffic (Flow Control)

`--per-band-traffic` launches one inference-perf instance per EPP
flow-control priority band, so a single run exercises every traffic class
at the same time. Each instance sends its requests with the
`x-llm-d-inference-objective` header of the InferenceObjective that
selects its band, and the instances run concurrently as one treatment
group (`bands`) -- one harness pod per class, one result set per class.

```bash
llmdbenchmark run --spec <spec> --workspace <ws> -p <prefix> \
  -l inference-perf --workload-file-path <base profile> \
  --per-band-traffic
```

How the instances are discovered:

- **Bands** are read from the rendered stack's EPP plugins config
  (`modelservice.router.epp.pluginsCustomConfig`). Flow control must be
  enabled (`featureGates: [flowControl]` with `flowControl.priorityBands`);
  the run fails with a clear error otherwise.
- **Class names** come from the InferenceObjective CRs in the workload
  namespace (`kubectl get inferenceobjectives.llm-d.ai`). The header only
  targets a band through an objective whose `spec.priority` selects it, so
  objectives are the targetable classes. Apply the llm-d CRDs and define
  one objective per band you want traffic in.
- An objective whose priority matches no band is skipped with a warning,
  and a band with no objective warns that no traffic can target it. The
  default band gets one header-less instance only when it names an
  explicit `priority` that nothing else covers.

Every instance runs the same base workload profile. Use
`--per-band-overrides <yaml>` to shape the classes differently -- most
often to split the offered rate across bands:

```yaml
# bands.yaml
premium:
  load.stages.0.rate: 5
besteffort:
  load.stages.0.rate: 1
```

```bash
llmdbenchmark run ... --per-band-traffic --per-band-overrides bands.yaml
```

`-o/--overrides` still applies, to every band instance. The objective
header is always written last, so it cannot be overridden away.

`--per-band-traffic` cannot be combined with an `--experiments` file that
defines run treatments (`treatments:`/`run:`/`groups:`); setup-only
experiment files are fine. Unless you pinned
`--max-parallel-treatments`, the concurrency cap is raised to the number
of band instances (up to the hard cap of 8). Env vars:
`LLMDBENCH_PER_BAND_TRAFFIC`, `LLMDBENCH_PER_BAND_OVERRIDES`.

The [`guides/keda-epp-queue-policy`](../config/scenarios/guides/keda-epp-queue-policy.yaml)
scenario exercises this end-to-end: a full flow-control policy (priority
bands, per-band holdback ceilings, per-band fairness, request TTL) paired
with a KEDA queue-depth trigger, with the three InferenceObjectives applied
at standup.

## Harnesses

### Endpoints that need an API key

To benchmark an endpoint that rejects requests without a key, such as a LiteLLM
gateway, put the key in a Secret in the harness namespace and point
`harness.apiKeySecret` at it:

```bash
# key.txt holds only the key, with no trailing newline (printf '%s' "$KEY" > key.txt);
# --from-file keeps it out of your shell history
kubectl -n <harness-namespace> create secret generic my-gateway-key --from-file=api-key=key.txt  # pragma: allowlist secret

llmdbenchmark --spec <spec> run -p <harness-namespace> \
  --endpoint-url http://<gateway>:4000 -l inference-perf -w sanity_random.yaml \
  --set harness.apiKeySecret.name=my-gateway-key,harness.apiKeySecret.key=api-key
```

The harness pod gets the key as `HARNESS_API_KEY` through a `secretKeyRef`, and every
harness that sends requests passes it on as `Authorization: Bearer <key>`. The key is
never written to a ConfigMap, the pod spec, the rendered profile, a shell command line
or the results.

| Setting | Default | Meaning |
| ------- | ------- | ------- |
| `harness.apiKeySecret.name` | `""` | Secret holding the key. Empty: no key is sent. |
| `harness.apiKeySecret.key` | `api-key` | Key inside that Secret. |

How each harness gets it:

| Harness | How |
| ------- | --- |
| inference-perf | `--server.api_key`, added to argv inside Python (`inference_perf_api_key.py`). Needs inference-perf 0.7.1 or later, since older versions print and save the key in plain text; with an older one the harness stops before sending any request. |
| vllm-benchmark, inferencemax, lm-eval | exported as `OPENAI_API_KEY`, which `vllm bench serve`, `bench_serving` and lm-eval's `local-completions` send |
| aiperf | `--api-key`, added to argv inside Python (`aiperf_api_key.py`); aiperf's exports redact it |
| guidellm | `spec.backend.api_key` in a private copy of the scenario (mode 600, deleted when the run ends), which guidellm keeps as a secret value. The copy also routes guidellm's startup check, `GET /health`, to `/v1/models`, unless the scenario routes `/health` itself: gateways such as LiteLLM answer `/health` only for admin keys. |
| nop | sends no requests |

The endpoint-readiness waits of vllm-benchmark and aiperf (`GET /v1/models`) send the key
too, through a curl config on a file descriptor. A Secret key that exists but is empty,
or holds a line break, stops the harness before its first request.

When the endpoint serves the model under a name that is not a Hugging Face id (a
gateway alias), give the harness the tokenizer: `-o tokenizer=<id>` for aiperf,
vllm-benchmark and inferencemax, `-o tokenizer.pretrained_model_name_or_path=<id>` for
inference-perf, `GUIDELLM_TOKENIZER=<id>` with `-g GUIDELLM_TOKENIZER` for guidellm,
`-o evaluation.tokenizer=<id>` (or `LM_EVAL_TOKENIZER` with `-g`) for lm-eval.

Limits:

- The harness image must contain these scripts, or the pod must be able to use the
  harness-scripts ConfigMap's copies, which non-root pods can since #2254.
- nok8s: there is no Secret. Export `HARNESS_API_KEY` in the shell that runs
  `llmdbenchmark`. The container gets it with `-e HARNESS_API_KEY`, by name only.

### [inference-perf](https://github.com/kubernetes-sigs/inference-perf)


Gateways often restrict their health route to admin keys. inference-perf 0.7.1 probes the
`vllm` server type's `/health` before the first request and stops at once on a 401 or 403
(`Server refused the readiness probe`). For such a gateway, wait only until it answers at
all:

```bash
  -o server.wait_for=reachable
```

`reachable` accepts any HTTP response from the health route, and skips the `/v1/models`
lookup, which needs the model name that `-m` already sets.

#### Replaying traces from S3

inference-perf's `otel_trace_replay` (the `otel_traces.yaml` profile) reads traces straight
from S3 or an S3-compatible store such as IBM Cloud Object Storage, MinIO or Ceph. Nothing is
staged on a PVC. Put the credentials in a Secret in the harness namespace, give them to the
harness pod with `harness.envFromSecrets`, and pass the location with `--dataset`:

```bash
# s3.env holds one NAME=value line each for AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,
# AWS_ENDPOINT_URL_S3 and AWS_DEFAULT_REGION. A file keeps the values off the command
# line, and keys named like the variables mean no entry below needs a `key`.
kubectl -n <harness-namespace> create secret generic my-s3-creds --from-env-file=s3.env

llmdbenchmark --spec <spec> run -p <harness-namespace> \
  -l inference-perf -w otel_traces.yaml \
  --dataset s3://my-bucket/traces/ \
  --set 'harness.envFromSecrets=[{name: AWS_ACCESS_KEY_ID, secretName: my-s3-creds}, {name: AWS_SECRET_ACCESS_KEY, secretName: my-s3-creds}, {name: AWS_ENDPOINT_URL_S3, secretName: my-s3-creds}, {name: AWS_DEFAULT_REGION, secretName: my-s3-creds}]'
```

`--dataset` decides which traces are replayed:

| `--dataset` | Rendered into the profile | Replays |
| ----------- | ------------------------- | ------- |
| `s3://bucket/traces/` (trailing slash) | `trace_directory` | Every `.json`/`.jsonl` (optionally `.zst`) object directly under the prefix |
| `s3://bucket/traces/a.jsonl.zst` | `trace_files: [...]` | That object |
| `s3://bucket/traces/*.jsonl.zst` | `trace_files: [...]` | Objects matching the glob (`*`, `?`, `[...]`, `**` across prefixes) |

The profile's other trace source (`trace_directory`, `trace_files` or `hf_dataset_path`) is
dropped; `-o` overrides still apply after this. inference-perf lists and downloads the
objects itself, into a bounded cache in the pod's temporary directory
(`data.otel_trace_replay.remote_cache_dir` and `remote_cache_max_gb` change it).

| Setting | Default | Meaning |
| ------- | ------- | ------- |
| `harness.envFromSecrets` | `[]` | Harness pod variables read from Secrets: a list of `{name, secretName, key}`, where `key` defaults to `name`. |

- Each entry becomes a `secretKeyRef`, so no value is written to a ConfigMap, the pod
  spec, the rendered profile or the workspace. Names starting with `LLMDBENCH_` are
  refused, because the launcher prints those variables to the pod log.
- `AWS_ENDPOINT_URL_S3` is needed for any store other than AWS S3. It and
  `AWS_DEFAULT_REGION` are not secret, so they can also be plain values in
  `harness.extraEnvVars`. Credentials follow boto3's usual chain, so `AWS_PROFILE` or a
  workload identity works too.
- `harness.envFromSecrets` works for every harness. aiperf's harness script downloads a
  single `s3://` object into `/requests/datasets` with the same credentials.
- Only `otel_trace_replay` reads `s3://`. With a `weka_trace_replay` or
  `tracelab_trace_replay` profile the run stops at profile rendering. With a profile
  that does not replay traces, `--dataset` is ignored with a warning.
- nok8s: there is no Secret. Each variable named in `harness.envFromSecrets` that is
  set in the shell running `llmdbenchmark` reaches the container as `-e NAME`, by name
  only.

### [aiperf](https://github.com/ai-dynamo/aiperf)

Each key of an aiperf profile becomes `--key=value` on the `aiperf profile` command line.

- `none` makes a bare flag (`streaming: none` is `--streaming`), so the literal value
  `none` cannot be passed: `cache-bust: none` would become a bare `--cache-bust`.
- A list becomes aiperf's comma list, which aiperf runs as a sweep, one value after the
  other: `concurrency: [1, 2, 4]`, or `-o concurrency=[1,2,4]`, is `--concurrency=1,2,4`.
  On the command line give the list in brackets: `-o` splits pairs on the commas outside
  them, so `-o concurrency=1,2,4` is `--concurrency=1`.
- An empty list is left out, like an empty value. Nested lists and maps are not
  supported.

#### InferenceX AgentX MVP

`inferencex_agentx_mvp.yaml` runs aiperf's `inferencex-agentx-mvp` scenario, the
SemiAnalysis InferenceX AgentX MVP benchmark, as aiperf v0.13.0 (the image's pin)
defines it; v0.14.0 changes the scenario. It replays the
`semianalysisai/cc-traces-weka-062126` coding-agent traces at their recorded timing.
aiperf stamps `submission_valid` and its reasons in each `profile_export_aiperf.json`
(`metadata`). The profile's defaults are a submission-valid run: one concurrency (32)
for 1800 s.

What the scenario does with its rules:

- It locks agentic replay, streaming, `ignore_eos`, the first-turn-prefix cache bust, a
  10 s system idle-gap cap and a duration of 900 s or more: it sets each one left unset
  (an unset duration becomes 1800 s), and an explicit conflicting value is a violation
  (an error, or with `unsafe-override` a warning and `submission_valid` false).
- It fills in the trajectory start window (0.0 to 1.0) only when it is left at aiperf's
  default, and never checks it: an explicit window is kept silently.
- That is not every rule; aiperf's scenario validator
  (`aiperf/common/scenario/validator.py`) also forbids `--ignore-trace-delays`,
  `--synthesis-max-isl`, `--trace-idle-gap-cap-seconds` and
  `--inter-turn-delay-cap-seconds`, requires one of its SemiAnalysis Weka loaders, and
  after the run marks it invalid when more than 1% of requests overflow the context
  or the run was cancelled.

```bash
llmdbenchmark --spec <spec> run -p <namespace> -l aiperf -w inferencex_agentx_mvp.yaml \
  -o concurrency=16,max-context-length=262144
```

- `max-context-length` is the context the server accepts. aiperf leaves out every trace
  whose peak context is over it. It defaults to `model.maxModelLen`, which is 16,384
  unless the llm-d-benchmark spec sets `model.maxModelLen`, so pass
  `-o max-context-length=<the server's context>`. The pinned corpus needs at least
  44,048 tokens: below that aiperf stops after downloading the traces, before any
  request, with "No eligible traces ... Smallest trace requires 44048 tokens". The
  corpus is built for long contexts: at 100k, 42 of the 393 traces are eligible, at 256k
  220, and aiperf stamps the run valid either way. For a server of about 256k, aiperf's
  own guide (`docs/tutorials/agentx-mvp.md`) suggests the `_256k` corpus instead,
  `-o public-dataset=semianalysis_cc_traces_weka_062126_256k`, which drops only the
  requests over that limit rather than whole traces, and is one of the scenario's
  allowed loaders.
- Before the first request aiperf downloads the traces from Hugging Face, rebuilds them
  with the tokenizer (about 80 s) and warms up each session.
- A sweep, and a duration under 900 s, need `-o unsafe-override=none`. Do not submit a
  sweep's per-value results: aiperf marks only the sweep's aggregate files
  (`aggregate/concurrency_<n>/`) with `scenario_with_sweep`, and each value's
  `profile_export_aiperf.json` still says `submission_valid: true` when that value's
  run has no violation (900 s or more, with an explicit `cache-bust`). To compare
  concurrencies validly, run one value per run.
- In a sweep, aiperf v0.13.0 changes three things from a single run:
  - It treats each run's cache bust and trajectory start window as given explicitly,
    at aiperf's defaults (`none`, 0.25 to 0.75). The cache bust is then logged as a
    violation and left off, and the window is kept at 0.25 to 0.75 without a word; the
    idle-gap cap is still set.
  - It gives value N the seed `random_seed + N`, and the trajectory starts are drawn
    from it, so each value replays different trajectories (`concurrency_2` gets 43
    when the profile's seed is 42). `parameter-sweep-same-seed` gives every value the
    profile's seed.
  - At the end, its aggregate re-check logs `auto-set --cache-bust=...` and
    `auto-set --trajectory-start-*` although the runs did not use them; trust each
    value's `profile_export_aiperf.json`, not that log line.

  For a smoke sweep whose values all replay the single run's workload (seed 42, the
  same locks), pass all three:

```bash
  -o 'concurrency=[1,2],benchmark-duration=120,unsafe-override=none,cache-bust=first_turn_prefix,trajectory-start-min-ratio=0.0,trajectory-start-max-ratio=1.0,parameter-sweep-same-seed=none'
```

### [guidellm](https://github.com/vllm-project/guidellm.git)

### [vLLM benchmark](https://github.com/vllm-project/vllm/tree/main/benchmarks)

### Nop (No Op)

The `nop` harness, combined with environment variables and when using in `standalone` mode, will parse the vLLM log and create reports with
loading time statistics.

The additional environment variables to set are:

| Environment Variable                         | Example Values  |
| -------------------------------------------- | -------------- |
| LLMDBENCH_VLLM_COMMON_VLLM_LOAD_FORMAT   | `safetensors, tensorizer, runai_streamer, fastsafetensors` |
| LLMDBENCH_VLLM_COMMON_ENABLE_SLEEP_MODE  | `false, true` |
| LLMDBENCH_VLLM_COMMON_VLLM_LOGGING_LEVEL | `DEBUG, INFO, WARNING` etc |
| LLMDBENCH_VLLM_STANDALONE_PREPROCESS         | `source /setup/preprocess/standalone-preprocess.sh ; /setup/preprocess/standalone-preprocess.py` |

The variable `LLMDBENCH_VLLM_COMMON_VLLM_LOGGING_LEVEL` must be set to `DEBUG` so that the `nop` categories report finds all categories.

The variable `LLMDBENCH_VLLM_COMMON_ENABLE_SLEEP_MODE` must be set to `true` in order to run sleep/wake benchmarks.

The variable `LLMDBENCH_VLLM_STANDALONE_PREPROCESS` must be set to the above value for the `nop` harness in order to install load format
dependencies, export additional environment variables and pre-serialize models when using the `tensorizer` load format.

The preprocess scripts will run in the vLLM standalone pod before the vLLM server starts.

An additional container can be added to `standalone` mode that starts the inference launcher from https://github.com/llm-d-incubation/llm-d-fast-model-actuation/blob/main/inference_server/launcher/launcher.py

This launcher is contained in an image that also contains vLLM.

The environment variables to set are:

| Environment Variable                         | Example Values | |
| -------------------------------------------- | -------------- | -------------------------------------------------------------------------------- |
| LLMDBENCH_VLLM_STANDALONE_LAUNCHER           | `true, false`  | default is `false`, it will enable the launcher container |
| LLMDBENCH_VLLM_STANDALONE_LAUNCHER_PORT      |  8001 etc | default is 8001, the launcher will listen on this port |
| LLMDBENCH_VLLM_STANDALONE_LAUNCHER_VLLM_PORT |  8002 etc | default is 8002, the vLLM server started byt the launcher will wait on this port |

When using the launcher, the `nop` harness will create a report with both the standalone vLLM server and the launched vLLM server metrics.
The launcher image with vLLM will be used in both cases as well as all the env. variables to ensure they run under the same scenario. 

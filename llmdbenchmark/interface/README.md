# llmdbenchmark.interface

CLI subcommand definitions and environment variable helpers. Each subcommand module registers its arguments with argparse, using environment variables as defaults where applicable.

## Files

```
interface/
├── __init__.py      -- Empty package marker
├── commands.py      -- Command enum
├── env.py           -- Environment variable helpers
├── plan.py          -- plan subcommand
├── standup.py       -- standup subcommand
├── update.py        -- update subcommand
├── smoketest.py     -- smoketest subcommand
├── run.py           -- run subcommand
├── teardown.py      -- teardown subcommand
└── experiment.py    -- experiment subcommand
```

## Command Enum (`commands.py`)

```python
class Command(Enum):
    PLAN = "plan"
    STANDUP = "standup"
    UPDATE = "update"
    SMOKETEST = "smoketest"
    RUN = "run"
    TEARDOWN = "teardown"
    EXPERIMENT = "experiment"
```

Each subcommand module provides an `add_subcommands(parser)` function that registers the subcommand and its arguments with `argparse._SubParsersAction`. The main `cli.py` iterates over the interface modules, calls `add_subcommands()` for each, and dispatches to the appropriate phase executor based on the selected command.

## Environment Variable Helpers (`env.py`)

```python
def env(name: str, default=None):
    """Return env var value or default. For use as argparse default=."""


def env_bool(name: str, default: bool = False) -> bool:
    """Return env var as boolean. Truthy: '1', 'true', 'yes' (case-insensitive)."""


def env_int(name: str, default: int | None = None) -> int | None:
    """Return env var as int, or default if not set / not parseable."""
```

## Subcommand Definitions

### plan (`plan.py`)

Generates deployment plans (YAML/Helm manifests) without executing anything on the cluster. Accepts rendering-related flags so the output matches what standup would produce.

| Flag | Env Var | Description |
|------|---------|-------------|
| `-p` / `--namespace` | `LLMDBENCH_NAMESPACE` | Namespace(s) for rendering |
| `-m` / `--models` | `LLMDBENCH_MODELS` | Model to render the plan for |
| `-t` / `--methods` | `LLMDBENCH_METHODS` | Deploy method (standalone, modelservice, fma) |
| `-f` / `--monitoring` | -- | Enable monitoring in rendered templates |
| `--hostpath PATH` | `LLMDBENCH_HOSTPATH` | Node directory holding the model weights, mounted directly into the serving pods as a hostPath volume (no model PV/PVC; the download DaemonSet fills it on each node). Sets `storage.hostPath.enabled=true` and `storage.hostPath.path`; `none` disables hostPath. Shortcut for those `--set`s, but wins over `--set` and DoE treatments. Omitted: scenario value (default: none). See [standup.md](../../docs/standup.md#shortcut-flags-for-common---sets) |
| `--network NETWORKS` | `LLMDBENCH_NETWORK` | Value of the `k8s.v1.cni.cncf.io/networks` (Multus) pod annotation on every serving pod: modelservice decode/prefill (`annotations.{decode,prefill}.pod`), standalone (`standalone.podAnnotations`) and the FMA launcher (`fma.launcher.podTemplate.metadata.annotations`). `none` removes it. Shortcut for those `--set`s, but wins over `--set` and DoE treatments. Omitted: scenario value. See [standup.md](../../docs/standup.md#shortcut-flags-for-common---sets) |
| `-k` / `--kubeconfig` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig for cluster resource auto-detection |

### standup (`standup.py`)

Provisions model infrastructure from a specification. Implicitly generates a plan, then executes standup steps.

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s` / `--step` | -- | Step list (e.g. `0,1,5` or `1-7`) |
| `-c` / `--scenario` | `LLMDBENCH_SCENARIO` | Scenario file |
| `-m` / `--models` | `LLMDBENCH_MODELS` | Models to stand up |
| `-p` / `--namespace` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t` / `--methods` | `LLMDBENCH_METHODS` | Deploy method (standalone, modelservice, fma) |
| `-a` / `--affinity` | `LLMDBENCH_AFFINITY` | Node affinity config |
| `-b` / `--annotations` | `LLMDBENCH_ANNOTATIONS` | Pod annotations |
| `-r` / `--release` | `LLMDBENCH_RELEASE` | Helm chart release name |
| `-u` / `--wva` | `LLMDBENCH_WVA` | Enable Workload Variant Autoscaler |
| `--monitoring` | -- | Enable PodMonitor and metrics scraping |
| `--hostpath PATH` | `LLMDBENCH_HOSTPATH` | Node directory holding the model weights, mounted directly into the serving pods as a hostPath volume (no model PV/PVC; the download DaemonSet fills it on each node). Sets `storage.hostPath.enabled=true` and `storage.hostPath.path`; `none` disables hostPath. Shortcut for those `--set`s, but wins over `--set` and DoE treatments. Omitted: scenario value (default: none). See [standup.md](../../docs/standup.md#shortcut-flags-for-common---sets) |
| `--network NETWORKS` | `LLMDBENCH_NETWORK` | Value of the `k8s.v1.cni.cncf.io/networks` (Multus) pod annotation on every serving pod: modelservice decode/prefill (`annotations.{decode,prefill}.pod`), standalone (`standalone.podAnnotations`) and the FMA launcher (`fma.launcher.podTemplate.metadata.annotations`). `none` removes it. Shortcut for those `--set`s, but wins over `--set` and DoE treatments. Omitted: scenario value. See [standup.md](../../docs/standup.md#shortcut-flags-for-common---sets) |
| `--parallel` | `LLMDBENCH_PARALLEL` | Max parallel stacks (default: 4) |
| `-k` / `--kubeconfig` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `--skip-smoketest` | -- | Skip automatic post-standup smoketests |
| `--standalone-deploy-timeout` | `LLMDBENCH_STANDALONE_DEPLOY_TIMEOUT` | Seconds to wait for the vLLM pods to deploy during standup in standalone mode. |
| `--gateway-deploy-timeout` | `LLMDBENCH_GATEWAY_DEPLOY_TIMEOUT` | Seconds to wait for gateway infrastructure pods to deploy during standup with modelservice. |
| `--modelservice-deploy-timeout` | `LLMDBENCH_MODELSERVICE_DEPLOY_TIMEOUT` | Seconds to wait for decode, prefill and inference pool pods to deploy during standup with modelservice (Generic timeout for Step 9). |
| `--pvc-bind-timeout` | `LLMDBENCH_PVC_BIND_TIMEOUT` | Seconds to wait for each PVC (workload, model, extra) to reach the Bound phase during standup. Fails fast on missing default StorageClass instead of masking as a downstream pod/job timeout. Default: 240 (some dynamic provisioners take 1-3 minutes per volume). |
| `--no-pvc` | `LLMDBENCH_NO_PVC` | Stand up without creating any PVCs: model weights fetched at runtime (uriProtocol forced to hf, standalone model mount disabled, with a warning); workload PVC/data-access pod not created. Pair with run --no-pvc. hostPath scenarios fail fast |
| `--data-access-timeout` | `LLMDBENCH_DATA_ACCESS_TIMEOUT` | Seconds to wait for the harness data-access pod to become Ready. On a `WaitForFirstConsumer` StorageClass the unspent `--pvc-bind-timeout` is added to this budget, since the volume is only provisioned once that pod schedules. Default: 120. |

### smoketest (`smoketest.py`)

Validates a deployed model infrastructure with health checks, inference test, and config validation.

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s` / `--step` | -- | Step list |
| `-p` / `--namespace` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t` / `--methods` | `LLMDBENCH_METHODS` | Deploy methods |
| `--parallel` | `LLMDBENCH_PARALLEL` | Max parallel stacks (default: 4) |
| `-k` / `--kubeconfig` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |

### run (`run.py`)

Executes benchmark experiments against deployed infrastructure.

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s` / `--step` | -- | Step list |
| `-p` / `--namespace` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t` / `--methods` | `LLMDBENCH_METHODS` | Deploy method |
| `-k` / `--kubeconfig` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `-m` / `--model` | `LLMDBENCH_MODEL` | Model name override |
| `-l` / `--harness` | `LLMDBENCH_HARNESS` | Harness name |
| `-w` / `--workload` | `LLMDBENCH_WORKLOAD` | Workload profile name |
| `--workload-file-path` | `LLMDBENCH_WORKLOAD_FILE_PATH` | Local workload profile file path |
| `-e` / `--experiments` | `LLMDBENCH_EXPERIMENTS` | Experiment treatments YAML |
| `-o` / `--overrides` | `LLMDBENCH_OVERRIDES` | Profile parameter overrides (param=value,...) |
| `-r` / `--output` | `LLMDBENCH_OUTPUT` | Results destination (local, gs://, s3://) |
| `-j` / `--parallelism` | `LLMDBENCH_PARALLELISM` | Parallel harness pods |
| `--wait-timeout` | `LLMDBENCH_WAIT_TIMEOUT` | Wait timeout in seconds (0 = don't wait) |
| `--run-budget` | `LLMDBENCH_RUN_BUDGET` | Overall run budget in seconds; stops the harness when it runs out and exits 124 (see `llmdbenchmark/run/README.md`) |
| `-x` / `--dataset` | `LLMDBENCH_DATASET` | Dataset URL for replay |
| `--monitoring` | -- | Enable metrics scraping and log capture |
| `-q` / `--serviceaccount` | `LLMDBENCH_SERVICE_ACCOUNT` | Service account for harness pods |
| `-g` / `--envvarspod` | `LLMDBENCH_HARNESS_ENVVARS_TO_YAML` | Env vars to propagate to harness pods |
| `-z` / `--skip` | -- | Skip execution, collect existing results only |
| `-d` / `--debug` | -- | Start harness pods with `sleep infinity` |
| `-U` / `--endpoint-url` | `LLMDBENCH_ENDPOINT_URL` | Explicit endpoint URL (run-only mode) |
| `-c` / `--config` | -- | Run config YAML file (run-only mode) |
| `--generate-config` | -- | Generate run config and exit |
| `--data-access-timeout` | `LLMDBENCH_DATA_ACCESS_TIMEOUT` | Seconds to wait for the harness data-access pod to become Ready. |
| `--data-collect MODE` | `LLMDBENCH_DATA_COLLECT` | How much result data reaches this machine: `default` (`oc cp`), `fast` (a compressed `oc exec \| tar` stream -- same files, far quicker for large trees), `results` (only the benchmark reports, `run_metadata.yaml`, `experiment-summary.yaml` and `per_request_lifecycle_metrics.json`) or `skip` (nothing; everything stays on the PVC). Under `results` and `skip`, `--validate-failures` reads the PVC over `exec`. `skip` refuses `--no-pvc` and `-z`, and warns that `-r` uploads nothing. Replaces the deprecated `--fast-collect` |
| `--no-pvc` | `LLMDBENCH_NO_PVC` | Run without the workload PVC/data-access pod; results are copied straight from the harness pods into the workspace (for clusters where users cannot provision PVCs) |
| `--no-cleanup` | `LLMDBENCH_NO_CLEANUP` | Leave harness pods and ConfigMaps in place after the run for inspection (logs, exec, re-copy); a later run removes the pods an hour after they finish, and `teardown` removes the ConfigMaps. Pairs well with `--no-pvc`, whose kept pods stay asleep with results still in their emptyDir |

### teardown (`teardown.py`)

Removes resources deployed by a previous standup.

| Flag | Env Var | Description |
|------|---------|-------------|
| `-s` / `--step` | -- | Step list |
| `-m` / `--models` | `LLMDBENCH_MODELS` | Model that was deployed |
| `-t` / `--methods` | `LLMDBENCH_METHODS` | Deploy methods to tear down |
| `-r` / `--release` | `LLMDBENCH_RELEASE` | Helm chart release name (default: llmdbench) |
| `-d` / `--deep` | -- | Deep clean: delete ALL resources in namespaces |
| `-p` / `--namespace` | `LLMDBENCH_NAMESPACE` | Namespace(s) to tear down |
| `-k` / `--kubeconfig` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |

### experiment (`experiment.py`)

Orchestrates a full DoE experiment with automatic standup/run/teardown per setup treatment.

| Flag | Env Var | Description |
|------|---------|-------------|
| `-e` / `--experiments` | `LLMDBENCH_EXPERIMENTS` | Experiment YAML file (required) |
| `-p` / `--namespace` | `LLMDBENCH_NAMESPACE` | Namespace(s) |
| `-t` / `--methods` | `LLMDBENCH_METHODS` | Deploy method |
| `-m` / `--models` | `LLMDBENCH_MODELS` | Models to deploy |
| `-k` / `--kubeconfig` | `LLMDBENCH_KUBECONFIG` / `KUBECONFIG` | Kubeconfig path |
| `--parallel` | `LLMDBENCH_PARALLEL` | Max parallel stacks (default: 4) |
| `-f` / `--monitoring` | -- | Enable PodMonitor and metrics scraping |
| `--hostpath PATH` | `LLMDBENCH_HOSTPATH` | Node directory holding the model weights, mounted directly into the serving pods as a hostPath volume (no model PV/PVC; the download DaemonSet fills it on each node). Sets `storage.hostPath.enabled=true` and `storage.hostPath.path`; `none` disables hostPath. Shortcut for those `--set`s, but wins over `--set` and DoE treatments. Omitted: scenario value (default: none). See [standup.md](../../docs/standup.md#shortcut-flags-for-common---sets) |
| `--network NETWORKS` | `LLMDBENCH_NETWORK` | Value of the `k8s.v1.cni.cncf.io/networks` (Multus) pod annotation on every serving pod: modelservice decode/prefill (`annotations.{decode,prefill}.pod`), standalone (`standalone.podAnnotations`) and the FMA launcher (`fma.launcher.podTemplate.metadata.annotations`). `none` removes it. Shortcut for those `--set`s, but wins over `--set` and DoE treatments. Omitted: scenario value. See [standup.md](../../docs/standup.md#shortcut-flags-for-common---sets) |
| `-l` / `--harness` | `LLMDBENCH_HARNESS` | Harness name |
| `-w` / `--workload` | `LLMDBENCH_WORKLOAD` | Workload profile name |
| `-o` / `--overrides` | `LLMDBENCH_OVERRIDES` | Profile overrides |
| `-r` / `--output` | `LLMDBENCH_OUTPUT` | Results destination |
| `-j` / `--parallelism` | `LLMDBENCH_PARALLELISM` | Parallel harness pods per treatment |
| `--wait-timeout` | `LLMDBENCH_WAIT_TIMEOUT` | Wait timeout in seconds |
| `-x` / `--dataset` | `LLMDBENCH_DATASET` | Dataset URL |
| `-d` / `--debug` | -- | Debug mode (sleep infinity) |
| `--stop-on-error` | -- | Abort experiment on first failure |
| `--skip-teardown` | -- | Leave stacks running after each treatment |
| `--data-access-timeout` | `LLMDBENCH_DATA_ACCESS_TIMEOUT` | Seconds to wait for the harness data-access pod to become Ready. |

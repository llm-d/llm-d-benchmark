# Benchmarking Agent (Agent Core)

`llmdbenchmark/agent/` is the first slice of a Benchmarking Agent MVP for
Run-Only Benchmark Sessions, tracked in
[#1058](https://github.com/llm-d/llm-d-benchmark/issues/1058). It is a
library-level Python package: recommendation, rendering, scoring, and
sweep generation, plus one versioned YAML map. There is no CLI subcommand, no FastAPI service, no database, and no
Kubernetes client anywhere in the package. Everything it produces is a
plain Python object, a `dict`, or a file the caller writes -- submitting a
rendered manifest to a real cluster, watching it, and collecting its
results is out of scope for this slice and is left to whatever already
does that today (`llmdbenchmark run`, or a caller's own client).

## Why a separate package

The Agent Core exists to answer three questions offline, without a
cluster: given a Workload Intent, what should be run; given Execution
Facts, what would that run look like as a command and a Job manifest; and
given the benchmark-report v0.2 output of a run, did it clear a set of
SLO Gates. None of that requires touching `llmdbenchmark.cli`,
`llmdbenchmark.standup`, or the global `config` singleton, and importing
those modules pulls in `planner` (installed only by `install.sh`, not a
declared dependency), so the package deliberately imports nothing from
that chain.

## Inputs

### Structured Recommendation Facts

`RecommendationFacts` has exactly two fields: `workload_intent` (one of
`Interactive Chat`, `Long-Context Generation`, `Batch Throughput`, the PRD
values verbatim) and `prefix_reuse` (bool, default `False`). Nothing else
is in scope of mapping -- this is deliberate: `RecommendationOverrides` and
`ExecutionFacts` are separate models so that neither an override nor an
endpoint detail can silently change which Recommendation Map row is
selected.

### Recommendation Overrides

`specification`, `harness`, `workload_profile`, `slo_gate_percentile`
(`p95` default, `p99` available). Any override degrades Recommendation
Confidence by one step, because an overridden field is no longer
attested by the Recommendation Map's own fit.

### Execution Facts

Everything needed to render a run command and a Job manifest:
`benchmark_session_id`, `endpoint_url`, `model`, `namespace`,
`benchmark_runner_image` (required, no default -- no harness image in this
repository is documented to contain the `llmdbenchmark` CLI, so the
caller must confront that explicitly), `benchmark_workspace_volume`
(PVC claim name and mount path), `benchmark_runner_auth` (a service
account name; `None` means the namespace default), `benchmark_secret_references`
(env or file references, never a value), `benchmark_monitoring_override`.

`ExecutionFacts` is never a parameter of `recommend()`. This is enforced
by the function's signature, not by a runtime check.

### Benchmark Secret References

A `BenchmarkSecretReference` is a discriminated union of
`SecretEnvReference` (`secret_name`, `secret_key`, `env_var`) and
`SecretFileReference` (`secret_name`, `mount_path`). Neither variant has a
field that can hold a secret value, so constructing one with a `value` or
`password` key is a `pydantic.ValidationError`, not something a filter has
to catch downstream.

## The four artifacts

Calling `recommend()`, `render_run_command()`,
`render_benchmark_job_manifest()`, and (optionally) `score_slo_goodput()`
in sequence produces everything `write_agent_session_workspace()` writes
to `<session_root>/<Benchmark Session ID>/`:

- `recommendation.yaml` -- the `RecommendationOutput`: selected
  specification/harness/workload profile, Recommendation ID,
  Recommendation Map Version, Recommendation Confidence, rationale,
  expected artifacts, and the Agent Static Validation diagnostics.
- `run-command.txt` / `run-command.json` -- the Agent-Rendered Run
  Command, as a copy-pasteable string and as an argv list.
- `benchmark-job.yaml` -- the `batch/v1` Job manifest.
- `slo-goodput.yaml` -- only written when a `SloGoodput` is supplied.
- `sweep.yaml` -- only written when a usable `SweepOutput` is supplied.
  The run command must match the recommendation, execution facts, and
  sweep, carry `--experiments` with a non-empty path, and agree with the
  Job manifest argv. These checks run before any session file is written.
  The renderer does not check whether that path exists: it may refer to a
  filesystem inside the benchmark container.

`session_root` has no default. The PRD is explicit that it is not the
workspace root, but does not name a path, so the caller supplies one.

## Worked example: Interactive Chat

```python
from pathlib import Path

from llmdbenchmark.agent import (
    ExecutionFacts,
    RecommendationFacts,
    WorkloadIntent,
    WorkspaceVolume,
    recommend,
    render_benchmark_job_manifest,
    render_run_command,
    write_agent_session_workspace,
)

recommendation = recommend(RecommendationFacts(workload_intent=WorkloadIntent.INTERACTIVE_CHAT))

execution_facts = ExecutionFacts(
    benchmark_session_id="chat-001",
    endpoint_url="http://qwen-endpoint.default.svc.cluster.local",
    model="Qwen/Qwen3-0.6B",
    namespace="benchmarks",
    benchmark_runner_image="ghcr.io/example/llmdbenchmark-runner:0.7.0",
    benchmark_workspace_volume=WorkspaceVolume(claim_name="benchmark-workspace"),
)

run_command = render_run_command(recommendation, execution_facts)
manifest = render_benchmark_job_manifest(recommendation, execution_facts, run_command)

write_agent_session_workspace(
    Path("/var/lib/agent-sessions"), execution_facts, recommendation, run_command, manifest
)
```

`recommendation.selected` is
`{specification: "guides/optimized-baseline", harness: "inference-perf",
workload_profile: "chatbot_synthetic.yaml", slo_gate_percentile: "p95"}`.
The rendered command is:

```
llmdbenchmark --spec guides/optimized-baseline --workspace /workspace run \
  --namespace benchmarks --endpoint-url http://qwen-endpoint.default.svc.cluster.local \
  --model Qwen/Qwen3-0.6B --harness inference-perf --workload chatbot_synthetic.yaml
```

`--spec` and `--workspace` come before `run` because both are root-level
flags (`llmdbenchmark/cli.py:1783-1787`), matching the repository's own
example at `llmdbenchmark/cli.py:1076-1080`. No analysis flag is
needed: the in-container analyzer writes the benchmark-report v0.2 files,
and step 12 always fills in any report a pod did not build. `--monitoring`
is added only when `benchmark_monitoring_override` is set; its absence is
already the code default (`interface/run.py:203-207`).

The manifest carries both identities as separate label values --
`llmdbenchmark.llm-d.ai/benchmark-session-id` and
`llmdbenchmark.llm-d.ai/recommendation-id` -- plus a
`llmdbenchmark.llm-d.ai/workload-intent` label (slugified, since
`Interactive Chat` is not a legal label value) and the verbatim string as
an annotation. The container's `args` is `run_command.argv[1:]`, the same
list sliced, so the two artifacts cannot drift apart. There is no
`ttlSecondsAfterFinished` on the Job: that omission is Benchmark Artifact
Retention, so a completed run's results are not garbage collected before
anyone looks at them.

## The `inference-scheduling` rename

The PRD's Recommendation Map default names an `inference-scheduling`
guide. That specification does not exist in this repository; it was
renamed upstream to `optimized-baseline`
(`README.md:104`, `util/test-scenarios.sh:91`). `recommendation_map.yaml`
resolves both the Interactive Chat and Batch Throughput rows to
`guides/optimized-baseline` and records the rename in a comment. If a
maintainer wants the literal name `inference-scheduling` to resolve, the
fix is an alias specification file under `config/specification/`, not a
change to this package.

## Recommendation Confidence

`recommendation_confidence` (`high` / `medium` / `low`) describes how well
a Recommendation Map row fits the Structured Recommendation Facts. It is
not an estimate of the probability that a run passes its SLO Gates --
those are two independent questions, and only `score_slo_goodput()`
answers the second one, and only when the caller supplies gates.

## SLO Gates: no built-in thresholds

`score_slo_goodput()` takes a list of `SloGate` (`metric`, `threshold`,
`units`) supplied by the caller. **No threshold value exists anywhere in
this repository** -- not in the schema, not in a workload profile, not in
a scenario file -- and the PRD names neither a metric set nor a number.
Shipping an invented default was judged the single highest-probability
rejection trigger for this PR, so this slice ships none:
`score_slo_goodput()` scores nothing until a caller supplies gates.

**Open question for maintainers:** what is the default gate set (which
`SloMetric` members, at what threshold, at what percentile) per Workload
Intent? Until that is decided, callers must supply their own.

Scoring reads only `results.request_performance.aggregate` from
benchmark-report v0.2 (via `import_benchmark_report`, never the committed
`br_v0_2_json_schema.json`, which is missing `SessionPerformance` and
several `Units` members and would reject valid reports). Every level of
that path may be absent in a real report, so a missing percentile or a
missing `aggregate.throughput` produces a diagnostic (`missing_percentile`,
`missing_throughput`), never an interpolated or derived number. Reports
declaring `"0.2.1"` (what the converters emit), `"0.2.2"` (the same
reports once they embed an autoscaling time series) or `"0.2"` (reports
converted before `0.2.1`, which validate unchanged under it) are scored
alike. Reports whose `version` field is absent or anything else produce
`missing_report_version` or `unsupported_report_version` respectively.

**This is gate-at-percentile plus the passing reports' throughput, not
per-request SLO attainment.** benchmark-report v0.2 stores aggregates
only; true per-request goodput would need `per_request_lifecycle_metrics.json`,
which is out of scope for this slice. `slo_goodput_output_token_rate` is
the maximum `output_token_rate.mean` among the reports that passed all
gates -- one function's choice of aggregation, not something the PRD
specifies, and flagged here as a second open question.

## Load and Token-Shape Sweeps

`generate_sweep(recommendation, sweep)` turns a harness-agnostic
`SweepConfig` into run-treatment overrides for the profile that
`recommend()` already selected. Load sweeps are optional. Token-shape
sweeps happen only when `token_shape` is set. The function does not
invent levels: the caller supplies every rate, concurrency, and token
count.

```python
from llmdbenchmark.agent import (
    LoadSweep,
    SweepConfig,
    TokenShapeSweep,
    generate_sweep,
    recommend,
    render_run_command,
    RecommendationFacts,
    WorkloadIntent,
)

recommendation = recommend(
    RecommendationFacts(workload_intent=WorkloadIntent.BATCH_THROUGHPUT)
)
sweep = generate_sweep(
    recommendation,
    SweepConfig(
        load=LoadSweep(kind="request_rate", levels=[1, 2]),
        token_shape=TokenShapeSweep(input_tokens=[512]),
    ),
)
# execution_facts is the same ExecutionFacts used in the worked example.
run_command = render_run_command(recommendation, execution_facts, sweep=sweep)
```

The same input always produces the same treatment order and the same
`sweep_id`. The ID includes the selected harness and workload profile, so
a fallback profile does not reuse the primary profile's sweep ID.
Dimensions expand as a full factorial, in the order load,
input tokens, output tokens. A request that would produce more than 64
treatments is rejected when the `SweepConfig` is constructed, and
`generate_sweep()` revalidates the complete configuration so an in-place
edit such as `levels.extend(...)` cannot bypass that limit. The caller's
`SweepConfig` is not modified.

A sweep can be attached only when its recommendation ID, harness, and
workload profile all match the recommendation. The recommendation ID
alone is not enough: Batch Throughput can keep the same ID after falling
back from `summarization_synthetic.yaml` to `sanity_concurrent.yaml`.
Sweeps that carry error diagnostics are rejected.

Supported combinations:

| Harness | Load | Token shape |
| --- | --- | --- |
| `inference-perf` | `request_rate` on `constant`/`poisson` profiles; `concurrency` on `concurrent` profiles | `random`/`synthetic` distributions, or `shared_prefix` `question_len`/`output_len` |
| `guidellm` | `request_rate` via `spec.profile.rate`; `concurrency` via `spec.profile.streams` | one `synthetic_text` entry's `prompt_tokens` / `output_tokens` |

Request rate and concurrency are not interchangeable. A profile that
already uses one load mode is not rewritten into the other. Other
harnesses, including `vllm-benchmark`, return `unsupported_harness`.

Token-shape sweeps use a fixed length. For `shared_prefix`, the input
length is `question_len` and does not include `system_prompt_len`. An
inference-perf concurrency sweep keeps the first stage's
requests-per-concurrency ratio by scaling `num_requests`. A load-only
sweep runs one stage per treatment.

Invalid levels raise `ValidationError`. A valid request that the selected
profile cannot express returns a `SweepOutput` with no treatments and an
error diagnostic: `invalid_recommendation`, `unsupported_harness`,
`invalid_workload_profile`, `unsupported_load_profile`,
`unsupported_data_profile`, `override_key_not_found`, or
`override_not_applied`. Treatment names keep ordinary values such as
`rate1`, `rate0p5`, and `conc4`, and they keep enough floating-point
precision that distinct levels stay distinct, including values such as
`1.0000001` and `0.0000001`. Names stay Kubernetes-safe and at most 56
characters.

A fixed `load.num_workers` or `spec.profile.max_concurrency` can add the
warning `fixed_worker_capacity` without dropping the treatments. That
warning is about a configured setting, not a measured harness capacity.
inference-perf v0.7.1 splits a stage's concurrency across workers in
`_set_worker_concurrency()`, so `num_workers * worker_max_concurrency` is
not a hard cap, and the profile's original request rate is not evidence
of the load the harness can actually reach. The requested sweep level is
the configured workload; whether the harness achieves it is a runtime
question this generator does not answer.

`render_run_command(..., sweep=sweep)` appends `--experiments` with the
in-container path
`<mount_path>/agent-sessions/<session_id>/sweep.yaml`. Pass
`experiments_file` to use a different in-container path. The caller must
place the written `sweep.yaml` at that path. `llmdbenchmark run` and
profile rendering now fail if `--experiments` names a missing file,
instead of running the original workload profile. Setup-only experiment
files remain valid: the file must exist, and a file with no run
treatments still renders the selected profile as a single run. This
package does not upload the file.

The generated file contains `experiment`, informational `design`, and
`treatments` only. It never contains `setup` treatments, so a sweep
changes workload parameters and leaves the serving stack alone.

Known limits: the generator does not check the model's maximum context
length, does not change a profile's load mode, and does not support
trace replay, ShareGPT, multi-turn, or guidellm profiles that carry a
top-level `benchmarks` list.

## Run-Only Benchmark RBAC (documented, not rendered)

This slice does not render a `Role`/`RoleBinding`. The permission set a
Run-Only Benchmark Session actually needs, namespace-scoped:

- `configmaps`: `get`, `list`, `create`, `patch` -- even in run-only mode,
  `_store_run_parameters_configmap` applies the
  `llm-d-benchmark-run-parameters` ConfigMap unless `--dry-run`
  (`llmdbenchmark/cli.py:1171-1273`).
- `pods`, `pods/log`, `pods/exec` -- the harness workload today is a bare
  `Pod` (`config/templates/jinja/20_harness_pod.yaml.j2`); the future Job
  wraps the same container.
- `jobs` -- to submit and watch the `batch/v1` Job this package renders.

**Open question for maintainers:** do you want this rendered as YAML in a
later slice, or is documentation-only sufficient for the MVP?

## What this slice deliberately does not do

- No rendered Run-Treatment RBAC YAML (see above).
- No Kubernetes API calls of any kind. `import llmdbenchmark.agent` never
  puts `kubernetes` in `sys.modules`.
- No CLI subcommand. There is no `Command` enum entry and no
  `llmdbenchmark/interface/agent.py`.
- No numeric SLO thresholds (see above).

## Testing

`tests/test_agent_recommend.py`, `tests/test_agent_render.py`,
`tests/test_agent_score.py`, and `tests/test_agent_sweep.py` are offline,
exercise only the public API, and pass under
`python -m pytest tests/test_agent_*.py -q`. They do not
exercise a live cluster, a GPU, or a model endpoint, and none of that is
claimed. `python -m pytest tests/ -x -q` does not currently complete on
this checkout for reasons unrelated to this package
(`tests/test_kube_helpers_pod_failures.py` hangs after #1630); this PR
does not attempt to fix that.

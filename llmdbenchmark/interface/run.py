"""CLI definition for the ``run`` subcommand."""

import argparse
from llmdbenchmark.interface.commands import Command
from llmdbenchmark.interface.env import env, env_bool, env_float, env_int


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value}")
    return number


def add_subcommands(
    parser: argparse._SubParsersAction, parents: list[argparse.ArgumentParser] = []
):
    """Register the ``run`` subcommand and its arguments."""
    run_parser = parser.add_parser(
        Command.RUN.value,
        parents=parents,
        description=(
            "The `run` command executes benchmark experiments against model infrastructure. "
            "It auto-detects endpoints from stood-up stacks (default) or can target "
            "an existing stack via --endpoint-url or --config."
        ),
        help="Run benchmark experiments against model infrastructure.",
    )

    # Core arguments
    run_parser.add_argument(
        "-s",
        "--step",
        help="Step list (comma-separated values or ranges, e.g. 0,1,3 or 1-4).",
    )
    run_parser.add_argument(
        "-p",
        "--namespace",
        default=env("LLMDBENCH_NAMESPACE"),
        help="Namespaces to use (deploy_namespace,benchmark_namespace).",
    )
    run_parser.add_argument(
        "-t",
        "--methods",
        default=env("LLMDBENCH_METHODS"),
        help="Deploy method used during standup (standalone, modelservice, nok8s, or custom resource name).",
    )
    run_parser.add_argument(
        "--gateway-class",
        default=env("LLMDBENCH_GATEWAY_CLASS"),
        help=(
            "Override the scenario's gateway.className when the run phase "
            "re-renders templates for setup overrides. Supported values: "
            "none, epponly, istio, agentgateway, gke, "
            "data-science-gateway-class."
        ),
    )
    run_parser.add_argument(
        "--kubeconfig",
        "-k",
        default=env("LLMDBENCH_KUBECONFIG") or env("KUBECONFIG"),
        help="Path to kubeconfig file for kubectl commands.",
    )

    run_parser.add_argument(
        "-m",
        "--model",
        default=env("LLMDBENCH_MODEL"),
        help="Model name override (e.g. facebook/opt-125m). Overrides the value from the plan.",
    )

    # Harness configuration
    run_parser.add_argument(
        "-l",
        "--harness",
        default=env("LLMDBENCH_HARNESS"),
        help="Harness name (inference-perf, guidellm, vllm-benchmark, etc.).",
    )
    run_parser.add_argument(
        "-w",
        "--workload",
        default=env("LLMDBENCH_WORKLOAD"),
        help="Workload profile name (e.g., sanity_random.yaml).",
    )
    run_parser.add_argument(
        "--workload-file-path",
        default=env("LLMDBENCH_WORKLOAD_FILE_PATH"),
        help=(
            "Path to a local workload profile file. When set, this file is used "
            "instead of resolving --workload under workload/profiles/<harness>."
        ),
    )
    run_parser.add_argument(
        "-e",
        "--experiments",
        default=env("LLMDBENCH_EXPERIMENTS"),
        help="Path to experiment treatments YAML for parameter sweeping.",
    )
    run_parser.add_argument(
        "-o",
        "--overrides",
        default=env("LLMDBENCH_OVERRIDES"),
        help="Comma-separated list of workload profile parameter overrides "
        "(param=value,...). Values are parsed as YAML, so {a: 1} and [1, 2] "
        "work.",
    )
    run_parser.add_argument(
        "-r",
        "--output",
        default=env("LLMDBENCH_OUTPUT"),
        help="Results destination (local path, gs://bucket, s3://bucket).",
    )
    run_parser.add_argument(
        "-j",
        "--parallelism",
        type=int,
        default=env_int("LLMDBENCH_PARALLELISM"),
        help="Number of parallel harness pods to create.",
    )
    run_parser.add_argument(
        "--stack",
        default=env("LLMDBENCH_STACK"),
        help=(
            "Comma-separated list of stack names to restrict execution to. "
            "Default: unset, meaning 'run against every stack of the scenario'. "
            "Useful in multi-stack scenarios "
            "(e.g. examples/multi-model-optimized-baseline) "
            "to benchmark a single pool without re-deploying. "
            "Endpoint URL auto-resolves for the selected stack - no need to "
            "pass --endpoint-url. Unknown names fail loudly. "
            "Example: --stack qwen3-06b."
        ),
    )
    run_parser.add_argument(
        "--list-endpoints",
        action="store_true",
        default=False,
        help=(
            "Detect and print per-stack endpoint URLs for a deployed "
            "scenario, then exit (no harness pods launched). The output "
            "includes a copy-paste block with ready-to-run `llmdbenchmark` "
            "invocations pre-populated with each stack's --endpoint-url "
            "and --model."
        ),
    )
    run_parser.add_argument(
        "--wait-timeout",
        type=int,
        default=env_int("LLMDBENCH_WAIT_TIMEOUT"),
        help="Seconds to wait for harness completion (0 = do not wait).",
    )
    run_parser.add_argument(
        "--run-budget",
        type=_positive_int,
        default=env_int("LLMDBENCH_RUN_BUDGET"),
        metavar="SECONDS",
        help=(
            "Overall wall-clock budget for the run, counted from the start of the "
            "run phase. When it runs out while harness pods are still running, "
            "the harness is asked to stop and given "
            "harness.runBudget.graceSeconds (default 300) to write its reports; "
            "otherwise what it wrote so far is collected without the raw dumps "
            "in harness.runBudget.excludeOnStop. Results are collected and pods "
            "cleaned up as usual, no further treatments start, and the run exits "
            "124. Harnesses with a hook (inference-perf) also get their "
            "workload profile bounded to the budget (env: LLMDBENCH_RUN_BUDGET). "
            "Default: no budget."
        ),
    )
    run_parser.add_argument(
        "--data-access-lookup-attempts",
        type=int,
        default=env_int("LLMDBENCH_DATA_ACCESS_LOOKUP_ATTEMPTS"),
        help=(
            "How many times to look for the data-access pod before giving up on "
            "collecting results (default: 5). This lookup gates collection, so a "
            "single failed API call would otherwise discard a completed run whose "
            "output is still on the PVC. Raise it on a flaky cluster."
        ),
    )
    run_parser.add_argument(
        "--data-access-lookup-delay",
        type=float,
        default=env_float("LLMDBENCH_DATA_ACCESS_LOOKUP_DELAY"),
        help=(
            "Seconds between data-access pod lookup attempts (default: 3.0). "
            "Total worst-case wait is attempts x delay."
        ),
    )
    run_parser.add_argument(
        "--treatment-max-attempts",
        type=int,
        default=env_int("LLMDBENCH_TREATMENT_MAX_ATTEMPTS"),
        help=(
            "Retry a failed treatment up to N times: delete its pods and faulty "
            "results dir, then re-run with a fresh experiment_id (so reset_caches "
            "fires again for cold caches). 1 = no retry (default). Overrides the "
            "top-level treatment_max_attempts key in --experiments YAML."
        ),
    )
    run_parser.add_argument(
        "--repeats",
        type=int,
        default=env_int("LLMDBENCH_REPEATS"),
        help="Run the whole list of treatments N times and write the mean and spread of each metric to results/repeats.yaml (default: 1). Overrides the top-level repeats key in --experiments YAML.",
    )
    run_parser.add_argument(
        "--treatment-stop-on-error",
        action="store_true",
        default=None,
        help=(
            "Abort the run's treatment loop once a treatment exhausts its "
            "attempts, instead of recording it failed and continuing. Concurrent "
            "treatments finish their group first, since killing in-flight "
            "siblings would orphan pods and half-collect results. Default: "
            "continue remaining treatments. Overrides the top-level "
            "treatment_stop_on_error key in --experiments YAML."
        ),
    )
    run_parser.add_argument(
        "--validate-failures",
        action="store_true",
        default=None,
        help=(
            "Fail (and retry) a treatment when the harness reports failures, even if "
            "the pod exited cleanly. Schema depends on the workload; unrecognized ones "
            "warn and fall back to Kubernetes pod state. Default: pod state only. "
            "Overrides the top-level validate_failures key in --experiments YAML."
        ),
    )
    run_parser.add_argument(
        "--max-parallel-treatments",
        type=int,
        default=env_int("LLMDBENCH_MAX_PARALLEL_TREATMENTS"),
        help=(
            "Cap on treatments running concurrently against one stack (1-8, "
            "default 1 = sequential). Only takes effect for treatments grouped by "
            "the top-level groups key in --experiments YAML. Overrides the "
            "top-level max_parallel_treatments key."
        ),
    )
    run_parser.add_argument(
        "--per-band-traffic",
        action="store_true",
        default=env_bool("LLMDBENCH_PER_BAND_TRAFFIC"),
        help=(
            "Launch one harness instance per EPP flow-control priority band, "
            "discovered from the scenario's EPP plugins config plus the "
            "InferenceObjectives in the workload namespace. Each instance "
            "sends its requests with the matching x-llm-d-inference-objective "
            "header, so its traffic lands in that band. Instances run "
            "concurrently as one treatment group. Requires flow control to be "
            "enabled on the stack and InferenceObjective CRs the headers can "
            "resolve through. Cannot be combined with --experiments run "
            "treatments (env: LLMDBENCH_PER_BAND_TRAFFIC). Default: off."
        ),
    )
    run_parser.add_argument(
        "--per-band-overrides",
        default=env("LLMDBENCH_PER_BAND_OVERRIDES"),
        help=(
            "Optional YAML file mapping a band instance name (an "
            "InferenceObjective name, or 'default' for the default band) to "
            "dotted profile overrides applied only to that band's instance -- "
            "e.g. to split the offered rate across classes. Only used with "
            "--per-band-traffic (env: LLMDBENCH_PER_BAND_OVERRIDES)."
        ),
    )
    run_parser.add_argument(
        "-x",
        "--dataset",
        default=env("LLMDBENCH_DATASET"),
        help=(
            "URL for dataset to be replayed by the harness. An s3:// URL goes "
            "straight to inference-perf's otel_trace_replay (a trailing slash "
            "replays the prefix); give the pod credentials with "
            "harness.envFromSecrets."
        ),
    )
    run_parser.add_argument(
        "--data-access-timeout",
        type=int,
        default=env_int("LLMDBENCH_DATA_ACCESS_TIMEOUT"),
        help="Seconds to wait for the harness data-access pod to become Ready.",
    )
    run_parser.add_argument(
        "--pvc-bind-timeout",
        type=int,
        default=env_int("LLMDBENCH_PVC_BIND_TIMEOUT"),
        help="Seconds to wait for the harness workload PVC to reach the "
        "Bound phase before failing the run. The PVC is the same one "
        "standup binds, so this mirrors the standup flag and accepts the "
        "same env var (LLMDBENCH_PVC_BIND_TIMEOUT). Use a larger value "
        "when the cluster's StorageClass provisions slowly (some shared "
        "storage backends -- weka, ceph, gpfs -- can take several minutes "
        "for the first workload-pvc bind in a fresh namespace). Default: "
        "240. A PVC that never binds fails fast rather than masquerading "
        "as a downstream pod/job timeout.",
    )
    run_parser.add_argument(
        "--no-pvc",
        action="store_true",
        default=env_bool("LLMDBENCH_NO_PVC"),
        help="Run without the workload PVC and data-access pod, for "
        "clusters where users cannot provision PVCs. Harness pods write "
        "results to an ephemeral emptyDir volume, stay alive after the "
        "benchmark finishes, and results are copied directly from each "
        "pod into the local workspace before the pod is deleted. Applies "
        "to both full run and run-only (existing-stack) modes "
        "(env: LLMDBENCH_NO_PVC). Default: off.",
    )
    run_parser.add_argument(
        "--no-cleanup",
        action="store_true",
        default=env_bool("LLMDBENCH_NO_CLEANUP"),
        help="Leave harness pods and their ConfigMaps in place after the "
        "run instead of deleting them, so you can inspect logs, exec into "
        "the pods, or re-copy results. Especially useful with --no-pvc, "
        "where kept pods stay asleep with results still in their emptyDir. "
        "Leftovers are removed automatically by the next run's cleanup "
        "step (env: LLMDBENCH_NO_CLEANUP). Default: off.",
    )

    # Monitoring
    run_parser.add_argument(
        "--monitoring",
        action="store_true",
        default=None,
        help="Enable vLLM /metrics scraping and pod log capture during the run. Without this flag, metrics are not collected.",
    )

    # Dashboard
    run_parser.add_argument(
        "--prism",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Deploy (--prism) or skip (--no-prism) the persistent in-cluster "
        "llm-d-prism dashboard, which plots the reports on the workload PVC. "
        "Omit to use scenario/defaults (deployed by default; env: "
        "LLMDBENCH_PRISM). Skipped with --no-pvc. Survives normal and "
        "--stack teardown; removed by `teardown --prism` or -d/--deep.",
    )

    # Pod configuration
    run_parser.add_argument(
        "-q",
        "--serviceaccount",
        default=env("LLMDBENCH_SERVICE_ACCOUNT"),
        help="Service account for harness pods (env: LLMDBENCH_SERVICE_ACCOUNT).",
    )
    run_parser.add_argument(
        "-g",
        "--envvarspod",
        default=env("LLMDBENCH_HARNESS_ENVVARS_TO_YAML"),
        help="Comma-separated list of env var names to propagate into harness pods (env: LLMDBENCH_HARNESS_ENVVARS_TO_YAML).",
    )

    # Mode flags
    run_parser.add_argument(
        "-z",
        "--skip",
        action="store_true",
        help="Skip execution and only collect data from existing results.",
    )
    run_parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Debug mode: start harness pods with 'sleep infinity' instead of running.",
    )
    run_parser.add_argument(
        "--analyze",
        dest="analyze_deprecated",
        action="store_true",
        default=env("LLMDBENCH_RUN_EXPERIMENT_ANALYZE_LOCALLY") == "1",
        help=argparse.SUPPRESS,
    )
    run_parser.add_argument(
        "--data-collect",
        choices=("default", "fast", "results", "skip"),
        default=None,
        help="How much result data to copy to this machine: 'default' via "
        "'oc cp'; 'fast' via a compressed 'oc exec | tar' stream (same files, much "
        "faster for large trees); 'results' only the small reports and "
        "metadata; 'skip' nothing at all, leaving everything on the PVC. "
        "Under 'results' and 'skip', --validate-failures reads the PVC "
        "directly (env: LLMDBENCH_DATA_COLLECT). Default: default.",
    )
    run_parser.add_argument(
        "--fast-collect",
        dest="fast_collect_deprecated",
        action="store_true",
        default=env_bool("LLMDBENCH_FAST_COLLECT"),
        help=argparse.SUPPRESS,
    )

    # Run-only / existing-stack mode
    run_parser.add_argument(
        "-U",
        "--endpoint-url",
        default=env("LLMDBENCH_ENDPOINT_URL"),
        help="Explicit endpoint URL (skips auto-detection; enables run-only mode).",
    )
    run_parser.add_argument(
        "-c",
        "--config",
        dest="run_config",
        help="Path to run config YAML file (enables run-only mode).",
    )
    run_parser.add_argument(
        "--generate-config",
        action="store_true",
        help="Generate a run config YAML from current settings and exit.",
    )

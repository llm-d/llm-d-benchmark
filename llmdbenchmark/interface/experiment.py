"""CLI definition for the ``experiment`` subcommand."""

import argparse

from llmdbenchmark.interface.commands import Command
from llmdbenchmark.interface.env import env, env_bool, env_int


def add_subcommands(
    parser: argparse._SubParsersAction, parents: list[argparse.ArgumentParser] = []
):
    """Register the ``experiment`` subcommand and its arguments."""
    exp_parser = parser.add_parser(
        Command.EXPERIMENT.value,
        parents=parents,
        description=(
            "The `experiment` command orchestrates a full Design of Experiments (DoE) "
            "lifecycle.  For each setup treatment in the experiment YAML, it renders "
            "plans with config overrides, stands up the stack, runs all run treatments, "
            "and tears down.  Results are collected into an experiment-summary.yaml."
        ),
        help="Run a DoE experiment with automatic standup/run/teardown per setup treatment.",
    )

    exp_parser.add_argument(
        "-e",
        "--experiments",
        required=not env("LLMDBENCH_EXPERIMENTS"),
        default=env("LLMDBENCH_EXPERIMENTS"),
        help="Path to experiment YAML file with setup and run treatments.",
    )

    exp_parser.add_argument(
        "-p",
        "--namespace",
        default=env("LLMDBENCH_NAMESPACE"),
        help="Namespaces to use (deploy_namespace,benchmark_namespace).",
    )
    exp_parser.add_argument(
        "-t",
        "--methods",
        default=env("LLMDBENCH_METHODS"),
        help="Deploy method (standalone, modelservice, fma).",
    )
    exp_parser.add_argument(
        "--gateway-class",
        default=env("LLMDBENCH_GATEWAY_CLASS"),
        help=(
            "Override the scenario's gateway.className. Supported values: "
            "none, epponly (alias: standalone), istio, agentgateway, gke, "
            "data-science-gateway-class. "
            "Only takes effect on the modelservice deploy path."
        ),
    )
    exp_parser.add_argument(
        "-m",
        "--models",
        default=env("LLMDBENCH_MODELS"),
        help="List of models to deploy.",
    )
    exp_parser.add_argument(
        "--kubeconfig",
        "-k",
        default=env("LLMDBENCH_KUBECONFIG") or env("KUBECONFIG"),
        help="Path to kubeconfig file.",
    )
    exp_parser.add_argument(
        "--parallel",
        type=int,
        default=env_int("LLMDBENCH_PARALLEL", 4),
        help="Max number of stacks to deploy in parallel (default: 4).",
    )
    exp_parser.add_argument(
        "--hostpath",
        metavar="PATH",
        default=env("LLMDBENCH_HOSTPATH"),
        help="Directory on the worker nodes that holds the model weights, "
        "mounted directly into the serving pods as a hostPath volume (no "
        "model PV/PVC); the download DaemonSet fills it on every target "
        "node. Sets storage.hostPath.enabled=true and storage.hostPath.path. "
        "'none' sets storage.hostPath.enabled=false. Wins over --set and "
        "DoE treatments for these keys. Omitted: the "
        "scenario's storage.hostPath is used (disabled by default) "
        "(env: LLMDBENCH_HOSTPATH). Default: none.",
    )
    exp_parser.add_argument(
        "--network",
        metavar="NETWORKS",
        default=env("LLMDBENCH_NETWORK"),
        help="Value for the k8s.v1.cni.cncf.io/networks (Multus) pod "
        "annotation on every serving pod: modelservice decode and prefill, "
        "standalone, and the FMA launcher. Shortcut for --set of "
        "annotations.decode.pod, annotations.prefill.pod, "
        "standalone.podAnnotations and "
        "fma.launcher.podTemplate.metadata.annotations. 'none' removes the "
        "annotation. Brace groups expand like bash: quote the value, e.g. "
        "'compute-p{1..4}v0' -> compute-p1v0,...,compute-p4v0 and "
        "'net-{a,b}' -> net-a,net-b. "
        "Wins over --set and DoE treatments for these keys. "
        "Omitted: the scenario's annotations are used "
        "(env: LLMDBENCH_NETWORK). Default: none.",
    )
    exp_parser.add_argument(
        "-f",
        "--monitoring",
        action="store_true",
        default=False,
        help="Enable PodMonitor for Prometheus and vLLM /metrics scraping.",
    )

    exp_parser.add_argument(
        "-l",
        "--harness",
        default=env("LLMDBENCH_HARNESS"),
        help="Harness name (inference-perf, guidellm, vllm-benchmark).",
    )
    exp_parser.add_argument(
        "-w",
        "--workload",
        default=env("LLMDBENCH_WORKLOAD"),
        help="Workload profile name (e.g. sanity_random.yaml).",
    )
    exp_parser.add_argument(
        "-o",
        "--overrides",
        default=env("LLMDBENCH_OVERRIDES"),
        help="Additional profile overrides (param=value,...).",
    )
    exp_parser.add_argument(
        "-r",
        "--output",
        default=env("LLMDBENCH_OUTPUT"),
        help="Results destination (local, gs://bucket, s3://bucket).",
    )
    exp_parser.add_argument(
        "-j",
        "--parallelism",
        type=int,
        default=env_int("LLMDBENCH_PARALLELISM"),
        help="Number of parallel harness pods per treatment.",
    )
    exp_parser.add_argument(
        "--wait-timeout",
        type=int,
        default=env_int("LLMDBENCH_WAIT_TIMEOUT"),
        help="Seconds to wait for harness completion (0 = do not wait).",
    )
    exp_parser.add_argument(
        "--data-access-timeout",
        type=int,
        default=env_int("LLMDBENCH_DATA_ACCESS_TIMEOUT"),
        help="Seconds to wait for the harness data-access pod to become Ready.",
    )
    exp_parser.add_argument(
        "--standalone-deploy-timeout",
        type=int,
        default=env_int("LLMDBENCH_STANDALONE_DEPLOY_TIMEOUT"),
        help="Seconds to wait for the vLLM pods to deploy during standup in standalone mode.",
    )
    exp_parser.add_argument(
        "--nok8s-deploy-timeout",
        type=int,
        default=env_int("LLMDBENCH_NOK8S_DEPLOY_TIMEOUT"),
        help="Seconds to wait for the vLLM/EPP/Envoy containers to become ready in nok8s mode.",
    )
    exp_parser.add_argument(
        "--gateway-deploy-timeout",
        type=int,
        default=env_int("LLMDBENCH_GATEWAY_DEPLOY_TIMEOUT"),
        help="Seconds to wait for gateway infrastructure pods to deploy during standup with modelservice.",
    )
    exp_parser.add_argument(
        "--modelservice-deploy-timeout",
        type=int,
        default=env_int("LLMDBENCH_MODELSERVICE_DEPLOY_TIMEOUT"),
        help="Seconds to wait for decode, prefill and inference pool pods to deploy during standup with modelservice.",
    )
    exp_parser.add_argument(
        "--pvc-bind-timeout",
        type=int,
        default=env_int("LLMDBENCH_PVC_BIND_TIMEOUT"),
        help="Seconds to wait for each PVC (workload, model, extra) to reach the Bound phase during standup.",
    )
    exp_parser.add_argument(
        "--kustomize-deploy-timeout",
        type=int,
        default=env_int("LLMDBENCH_KUSTOMIZE_DEPLOY_TIMEOUT"),
        help="Seconds to wait for kustomize-deployed resources to become ready during standup.",
    )
    exp_parser.add_argument(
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
    exp_parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Debug mode: start harness pods with 'sleep infinity'.",
    )
    exp_parser.add_argument(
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
    exp_parser.add_argument(
        "--fast-collect",
        dest="fast_collect_deprecated",
        action="store_true",
        default=env_bool("LLMDBENCH_FAST_COLLECT"),
        help=argparse.SUPPRESS,
    )

    exp_parser.add_argument(
        "--stop-on-error",
        action="store_true",
        default=False,
        help="Abort the entire experiment on the first setup treatment failure. "
        "Default behavior is to continue to the next setup treatment.",
    )
    exp_parser.add_argument(
        "--skip-teardown",
        action="store_true",
        default=False,
        help="Skip teardown phase (leave stacks running for debugging).",
    )

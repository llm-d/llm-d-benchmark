"""Entry point for the llmdbenchmark CLI.

Parses arguments, sets up the workspace, and dispatches to
plan / standup / teardown / run / experiment subcommands.
"""

import argparse
import logging
import os
import shutil
import sys
import json
import tempfile
import time
from pathlib import Path

import yaml as _yaml

from llmdbenchmark import __version__, __package_name__, __package_home__
from llmdbenchmark.interface.env import env, env_bool, env_bool_optional, env_int
from llmdbenchmark.config import config
from llmdbenchmark.logging.logger import get_logger
from llmdbenchmark.logging.quiet import plan_logger
from llmdbenchmark.utilities.os.filesystem import (
    create_workspace,
    create_sub_dir_workload,
    get_absolute_path,
    resolve_specification_file,
)
from llmdbenchmark.interface.commands import Command
from llmdbenchmark.results_store.store import StoreManager
from llmdbenchmark.telemetry import init_telemetry, get_telemetry
import getpass
from llmdbenchmark.interface import plan, standup, teardown, run
from llmdbenchmark.interface import smoketest as smoketest_interface
from llmdbenchmark.interface import experiment as experiment_interface
from llmdbenchmark.interface import results
from llmdbenchmark.interface import update as update_interface
from llmdbenchmark.parser.cli_overrides import (
    GLOBAL_SELECTOR,
    REDACTED,
    OverrideParseError,
    dotted_leaves,
    is_secret_path,
    parse_cli_overrides,
)
from llmdbenchmark.parser.render_specification import RenderSpecification
from llmdbenchmark.exceptions.exceptions import TemplateError, ConfigurationError
from llmdbenchmark.parser.render_plans import RenderPlans
from llmdbenchmark.parser.version_resolver import VersionResolver
from llmdbenchmark.parser.cluster_resource_resolver import ClusterResourceResolver
from llmdbenchmark.executor.step import Phase
from llmdbenchmark.executor.context import ExecutionContext
from llmdbenchmark.run.run_budget import RUN_BUDGET_EXIT_CODE
from llmdbenchmark.executor.step_executor import StepExecutor
from llmdbenchmark.executor.command import CommandExecutor
from llmdbenchmark.utilities.archive import DEFAULT_LEVEL as DEFAULT_COMPRESS_LEVEL
from llmdbenchmark.utilities.standup_parameters import (
    invocation_params,
    merge_invocation as merge_standup_invocation,
    reuse_invocation,
)


class PhaseError(Exception):
    """Raised when a lifecycle phase (standup/run/teardown) fails."""

    pass


def _compress_enabled(args: argparse.Namespace) -> bool:
    """Whether output compression is on. Defaults to True (opt out with --no-compress)."""
    value = getattr(args, "compress", None)
    return True if value is None else bool(value)


def _compress_level_arg(value: str) -> int:
    """Reject levels zstd would refuse, before a whole run relies on them.

    A negative level renders as ``-{level}``, i.e. a zstd *flag*, which fails per
    directory and leaves the run uncompressed with only a warning.
    """
    try:
        level = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if not 1 <= level <= 19:
        raise argparse.ArgumentTypeError(f"{level} is outside the zstd range 1-19")
    return level


def _compress_level(args: argparse.Namespace) -> int:
    """Requested zstd level, falling back to the measured speed/size knee."""
    return getattr(args, "compress_level", None) or DEFAULT_COMPRESS_LEVEL


def setup_workspace(
    workspace_path: Path,
    plan_dir: Path,
    log_dir: Path,
    verbose: bool = False,
    dry_run: bool = False,
    quiet_plan: bool = False,
) -> None:
    """Set workspace paths and runtime flags on the global config singleton."""
    config.workspace = workspace_path
    config.plan_dir = plan_dir
    config.log_dir = log_dir
    config.verbose = verbose
    config.dry_run = dry_run
    config.quiet_plan = quiet_plan


_DATA_COLLECT_MODES = ("default", "fast", "results", "skip")


def _resolve_data_collect(args: argparse.Namespace, logger) -> str:
    # Once per process: under `experiment`, `_do_run` runs per setup treatment off
    # one shared Namespace, so resolving there would re-warn each time.
    mode = getattr(args, "data_collect", None)
    if mode is None and getattr(args, "fast_collect_deprecated", False):
        logger.log_warning(
            "--fast-collect / LLMDBENCH_FAST_COLLECT is deprecated; use "
            "--data-collect fast (LLMDBENCH_DATA_COLLECT=fast)."
        )
        mode = "fast"
    if mode is None:
        mode = env("LLMDBENCH_DATA_COLLECT") or "default"
    if mode not in _DATA_COLLECT_MODES:
        logger.log_error(
            f"Invalid data collection mode '{mode}'. "
            f"Choose one of: {', '.join(_DATA_COLLECT_MODES)}."
        )
        sys.exit(1)

    args.data_collect = mode
    return mode


def _warn_deprecated_analyze(args: argparse.Namespace, logger) -> None:
    if getattr(args, "analyze_deprecated", False):
        logger.log_warning(
            "--analyze / LLMDBENCH_RUN_EXPERIMENT_ANALYZE_LOCALLY is ignored: "
            "results are always analyzed now."
        )


def _validate_data_collect(args: argparse.Namespace, logger) -> None:
    # Here rather than in run preflight, whose `should_skip` returns True under
    # `-z` -- one of the combinations that has to be caught.
    if getattr(args, "data_collect", "default") != "skip":
        return

    if getattr(args, "no_pvc", False):
        logger.log_error(
            "--data-collect skip cannot be combined with --no-pvc: without a PVC "
            "the results exist only in each harness pod's emptyDir and are "
            "destroyed with the pod, so skipping collection loses them. Use "
            "--data-collect default/fast, or unset --no-pvc / LLMDBENCH_NO_PVC."
        )
        sys.exit(1)

    if getattr(args, "skip", False):
        logger.log_error(
            "-z/--skip collects results already on the PVC, while --data-collect "
            "skip copies nothing -- together they do nothing at all. Drop one."
        )
        sys.exit(1)

    # Not a rejection: LLMDBENCH_OUTPUT makes this reachable without an explicit -r.
    output = getattr(args, "output", None)
    if output and output != "local":
        logger.log_warning(
            f"--data-collect skip leaves results on the PVC, so nothing will be "
            f"uploaded to {output}."
        )


def dispatch_cli(args: argparse.Namespace, logger: logging.Logger) -> None:
    """Render plans and dispatch to the appropriate phase executor."""

    # Only where --data-collect is declared: other subcommands have their own
    # --no-pvc, which the guards below would read as a conflict.
    if args.command in (Command.RUN.value, Command.EXPERIMENT.value):
        _resolve_data_collect(args, logger)
        _validate_data_collect(args, logger)
        _warn_deprecated_analyze(args, logger)

    # Before the render, so a refused update does not first render a plan.
    update_components = None
    if args.command == Command.UPDATE.value:
        from llmdbenchmark.update import runner as update_runner

        update_components = update_runner.resolve_scope(args, logger)

    # Experiment command manages its own rendering per setup treatment
    if args.command == Command.EXPERIMENT.value:
        _execute_experiment(args, logger)
        return

    if args.command in (
        Command.PLAN.value,
        Command.STANDUP.value,
        Command.UPDATE.value,
        Command.SMOKETEST.value,
        Command.TEARDOWN.value,
        Command.RUN.value,
    ):
        # Resolve templates, scenarios, and values into the workspace
        try:
            specification_as_dict = RenderSpecification(
                specification_file=args.specification_file,
                base_dir=args.base_dir,
            ).eval()
        except ConfigurationError as e:
            logger.log_error(f"Invalid specification: {e}")
            sys.exit(1)

        # Everything from here to the end of the Helm pre-render is the
        # plan-rendering prelude. On every command but `plan` it is a means
        # to an end, so it narrates through a logger that demotes INFO to
        # DEBUG -- console stays clean, workspace logs keep the detail.
        render_logger = plan_logger(logger, config.quiet_plan)

        render_logger.log_info(
            "Specification file rendered and validated successfully.",
            emoji="✅",
        )

        render_logger.log_debug(
            "Using specification file to fully render templates into complete system stack plans."
        )

        version_resolver = VersionResolver(logger=render_logger, dry_run=args.dry_run)
        cluster_resource_resolver = ClusterResourceResolver(
            logger=render_logger,
            dry_run=args.dry_run or args.command == Command.TEARDOWN.value,
            kubeconfig=getattr(args, "kubeconfig", None),
        )

        render_plan_errors = RenderPlans(
            logger=render_logger,
            template_dir=specification_as_dict["template_dir"]["path"],
            defaults_file=specification_as_dict["values_file"]["path"],
            scenarios_file=specification_as_dict["scenario_file"]["path"],
            output_dir=config.plan_dir,
            version_resolver=version_resolver,
            cluster_resource_resolver=cluster_resource_resolver,
            cli_namespace=getattr(args, "namespace", None),
            # `--models` (plural) is the standup/experiment flag; `--model`
            # (singular) is the run subcommand's flag. Fall back to the
            # singular so RUN's render also honors the CLI model override --
            # without this, the rendered config.yaml silently keeps the
            # scenario default model and the summary banner shows the wrong
            # name even though the harness ran the right model.
            cli_model=getattr(args, "models", None) or getattr(args, "model", None),
            cli_methods=getattr(args, "methods", None),
            cli_monitoring=getattr(args, "monitoring", None),
            cli_prism=getattr(args, "prism", None),
            cli_wva=getattr(args, "wva", False),
            cli_gateway_class=getattr(args, "gateway_class", None),
            cli_hostpath=getattr(args, "hostpath", None),
            cli_network=getattr(args, "network", None),
            cli_stack_filter=_parse_stack_filter(getattr(args, "stack", None)),
            cli_non_admin=getattr(args, "non_admin", False),
            # --cluster-config is folded into the global bucket of
            # setup_overrides_by_stack (under any --set pairs), so it is
            # deliberately NOT passed as setup_overrides here -- that slot
            # is reserved for DoE treatments, which must win over --set.
            setup_overrides_by_stack=getattr(args, "setup_overrides_by_stack", None),
        ).eval()
        version_resolver.close()

        try:
            if render_plan_errors.has_errors:
                error_dump = json.dumps(render_plan_errors.to_dict(), indent=2)
                raise TemplateError(
                    message="Errors occurred while rendering the specification.",
                    context={"\nrender_plan_errors": error_dump},
                )
        except TemplateError as e:
            logger.log_error(f"Rendering failed: {e}")
            sys.exit(1)

        # Pre-render Helm chart manifests so the plan directory contains
        # all K8s resources (both Jinja2-rendered and Helm-rendered).
        # This enables kustomize overlays and full manifest inspection.
        # Runs even in dry-run mode - helmfile template is purely local
        # and does not touch the cluster.
        _render_helm_manifests(config.plan_dir, render_logger)

        _log_plan_summary(logger, render_plan_errors, config.plan_dir)

    if args.command == Command.STANDUP.value:
        _execute_standup(args, logger, render_plan_errors)

    if args.command == Command.UPDATE.value:
        _execute_update(args, logger, render_plan_errors, update_components)

    if args.command == Command.SMOKETEST.value:
        _execute_smoketest(args, logger, render_plan_errors)

    if args.command == Command.TEARDOWN.value:
        _execute_teardown(args, logger, render_plan_errors)

    if args.command == Command.RUN.value:
        _execute_run(args, logger, render_plan_errors)


def _log_plan_summary(logger, render_result, plan_dir: Path) -> None:
    """Emit the one-line replacement for the suppressed render narration.

    Under ``--quiet-plan`` the forty-odd "Rendered: <file>" lines are gone
    from the console, so the user still needs to be told that a plan was
    produced and where it landed. Skipped when not quieting -- the detailed
    lines already say all of this.
    """
    if not config.quiet_plan:
        return

    stack_dirs = list(getattr(render_result, "rendered_paths", []) or [])
    # config.yaml is the resolved-values dump RenderPlans writes alongside
    # the templates, not a manifest -- counting it would make this line
    # disagree with the "Success: N" tally it stands in for.
    manifests = sum(
        len([f for f in d.glob("*.yaml") if f.name != "config.yaml"])
        for d in stack_dirs
    )
    stacks = len(stack_dirs) or len(getattr(render_result, "stacks", {}) or {})

    logger.log_info(
        f"Plan rendered: {manifests} manifest(s) across {stacks} stack(s) "
        f"-> {plan_dir}",
        emoji="\u2705",
    )
    logger.log_info(
        "Per-file render detail suppressed (--no-quiet-plan or -v to show; "
        f"always recorded in {config.log_dir})",
        emoji="\U0001f4dd",
    )


def _render_helm_manifests(plan_dir: Path, logger) -> None:
    """Pre-render modelservice Helm chart manifests into each stack's plan directory.

    For each rendered stack that deploys via ``modelservice``, runs
    ``helmfile template`` against the modelservice release to produce
    the full K8s manifests the chart would create.  Output is saved as
    ``helm-modelservice.yaml`` in the stack directory alongside the
    Jinja2-rendered templates.

    Stacks that deploy via ``standalone`` are skipped entirely - they
    do not use the modelservice Helm chart, so pre-rendering it would
    produce an empty helmfile and fail with "no top-level config keys".

    This runs during the plan phase so that:
    - Users can inspect exactly what Helm will apply
    - Kustomize overlays can patch Helm-produced resources
    - The plan directory contains 100% of K8s manifests
    """
    if not plan_dir or not plan_dir.exists():
        return

    for stack_dir in sorted(plan_dir.iterdir()):
        if not stack_dir.is_dir():
            continue

        helmfile_src = stack_dir / "10_helmfile-main.yaml"
        ms_values = stack_dir / "13_ms-values.yaml"

        if not helmfile_src.exists() or not ms_values.exists():
            continue

        # Read config once per stack - we need it both to decide
        # whether modelservice rendering applies and to extract the
        # model_id_label used by the helmfile selector.
        config_file = stack_dir / "config.yaml"
        cfg: dict = {}
        if config_file.exists():
            with open(config_file, encoding="utf-8") as f:
                cfg = _yaml.safe_load(f) or {}

        # Skip standalone-only stacks: the modelservice Helm chart is
        # not used, and running `helmfile template` against a helmfile
        # with no matching release yields an empty document that
        # subsequently fails to parse.
        modelservice_enabled = bool(
            (cfg.get("modelservice") or {}).get("enabled", False)
        )
        if not modelservice_enabled:
            logger.log_debug(
                f"Skipping Helm pre-render for {stack_dir.name}: "
                f"modelservice.enabled is false (standalone-only stack)"
            )
            continue

        model_id = cfg.get("model_id_label", "")
        if not model_id:
            logger.log_debug(
                f"Skipping Helm pre-render for {stack_dir.name}: "
                f"model_id_label not found in config.yaml"
            )
            continue

        # Output directory for pre-rendered Helm manifests
        helm_dir = stack_dir / "helm"
        helm_dir.mkdir(parents=True, exist_ok=True)

        # helmfile expects values files with specific names relative to
        # the helmfile location.  Use the helm dir as the working
        # directory and copy the values files with expected names.
        shutil.copy2(helmfile_src, helm_dir / "helmfile.yaml")

        # Only the modelservice values file is needed - the selector
        # targets only the -ms release so infra/gaie values are not read.
        shutil.copy2(ms_values, helm_dir / "ms-values.yaml")

        # Use CommandExecutor for consistent logging and error handling
        cmd = CommandExecutor(
            work_dir=plan_dir,
            dry_run=False,
            verbose=False,
            logger=logger,
        )
        result = cmd.helmfile(
            "--selector",
            f"name={model_id}-ms",
            "template",
            "-f",
            str(helm_dir / "helmfile.yaml"),
            "--skip-schema-validation",
            use_kubeconfig=False,
        )

        if result.success and result.stdout.strip():
            output_path = helm_dir / "modelservice.yaml"
            output_path.write_text(result.stdout, encoding="utf-8")
            line_count = len(result.stdout.splitlines())
            logger.log_info(
                f"📄 Pre-rendered modelservice Helm manifests "
                f"({line_count} lines) \u2192 {stack_dir.name}/helm/modelservice.yaml"
            )
        elif not result.success:
            logger.log_debug(
                f"Could not pre-render modelservice manifests for "
                f"{stack_dir.name}: {result.stderr[:200]}"
            )


def _load_stack_info_from_config(config_file, stack_name=""):
    """Parse a single stack's config.yaml into a plan-info dict."""
    import yaml as _yaml

    try:
        with open(config_file, encoding="utf-8") as f:
            plan_config = _yaml.safe_load(f)
        if plan_config:
            return {
                "stack_name": stack_name,
                "namespace": (plan_config.get("namespace", {}).get("name")),
                "harness_namespace": (plan_config.get("harness", {}).get("namespace")),
                "model_name": (
                    plan_config.get("model", {}).get("huggingfaceId")
                    or plan_config.get("model", {}).get("name")
                ),
                "hf_token": (plan_config.get("huggingface", {}).get("token")),
                "release": plan_config.get("release"),
                "standalone_enabled": (
                    plan_config.get("standalone", {}).get("enabled", False)
                ),
                "fma_enabled": (plan_config.get("fma", {}).get("enabled", False)),
                "modelservice_enabled": (
                    plan_config.get("modelservice", {}).get("enabled", False)
                ),
                "kustomize_enabled": (
                    plan_config.get("kustomize", {}).get("enabled", False)
                ),
                "nok8s_enabled": (plan_config.get("nok8s", {}).get("enabled", False)),
                "nok8s_listen_port": (
                    plan_config.get("nok8s", {})
                    .get("envoy", {})
                    .get("listenPort", 8081)
                ),
                "nok8s_runtime": (
                    plan_config.get("nok8s", {}).get("runtime", "docker")
                ),
                "nok8s_connection": (
                    plan_config.get("nok8s", {}).get("connection", "localhost")
                ),
                "nok8s_client_host": (
                    plan_config.get("nok8s", {}).get("clientHost", "localhost")
                ),
                "harness": plan_config.get("harness", {}),
                "model_id_label": plan_config.get("model_id_label"),
                "kustomize_guide": (plan_config.get("kustomize", {}).get("guideName")),
            }
    except OSError, _yaml.YAMLError:
        pass
    return {}


def _load_all_stacks_info(rendered_paths):
    """Read configuration from every rendered stack's config.yaml.

    Returns a list of per-stack info dicts (one per rendered path that
    has a valid config.yaml).
    """
    stacks_info = []
    for stack_path in rendered_paths or []:
        config_file = stack_path / "config.yaml"
        if config_file.exists():
            info = _load_stack_info_from_config(config_file, stack_name=stack_path.name)
            if info:
                stacks_info.append(info)
    return stacks_info


def _nok8s_endpoint_url(all_stacks_info, stack_filter=None):
    """Default the nok8s run target to that stack's Envoy front door.

    Each nok8s stack has its own Envoy, so there is no scenario-wide
    endpoint: picking one stack's port and benchmarking every stack through
    it files stack A's traffic under stack B's name. Refuse instead, unless
    --stack narrows the run to a single nok8s stack (then use that stack's
    port) or the caller passed --endpoint-url.

    For a remote stack the URL names the node, not localhost: this value is
    what a *client-side* caller would dial, and it is only a fallback -- the
    harness itself runs on the node and uses the in-host endpoint that step 05
    recorded in ``deployed_endpoints``.
    """
    stacks = [s for s in all_stacks_info if s.get("nok8s_enabled")]
    if stack_filter:
        stacks = [s for s in stacks if s.get("stack_name") in stack_filter]
    if len(stacks) > 1:
        raise PhaseError(
            "This scenario has "
            + str(len(stacks))
            + " nok8s stacks, each with its own Envoy port, so there is no "
            "single endpoint to benchmark. Run them one at a time with "
            "'--stack <name>', or pass '--endpoint-url "
            "http://<node>:<that stack's nok8s.envoy.listenPort>'. Stacks: "
            + ", ".join(f"{s['stack_name']} ({s['nok8s_listen_port']})" for s in stacks)
        )
    first = stacks[0] if stacks else {}
    port = first.get("nok8s_listen_port", 8081)
    host = first.get("nok8s_client_host") or "localhost"
    return f"http://{host}:{port}"


def _load_plan_info(rendered_paths):
    """Read key configuration from the first rendered plan config.yaml.

    Returns a dict with namespace, harness_namespace, model_name,
    hf_token, and release -- or an empty dict if no config is found.
    """
    all_info = _load_all_stacks_info(rendered_paths)
    return all_info[0] if all_info else {}


def _parse_namespaces(
    ns_str: str | None, plan_info: dict
) -> tuple[str | None, str | None]:
    """Parse the ``--namespace`` CLI value into (namespace, harness_namespace).

    Supports two formats:
    - ``"ns"`` -- both namespaces use the same value.
    - ``"ns,harness_ns"`` -- first is the infra namespace, second is the
      harness namespace.

    Falls back to ``plan_info`` if *ns_str* is ``None``.

    Returns:
        (namespace, harness_namespace).  Either may be ``None`` if
        no value was provided anywhere.
    """
    cli_namespace = None
    cli_harness_namespace = None
    if ns_str:
        parts = [p.strip() for p in ns_str.split(",")]
        cli_namespace = parts[0]
        cli_harness_namespace = parts[1] if len(parts) > 1 else parts[0]

    namespace = cli_namespace or plan_info.get("namespace")
    harness_ns = (
        cli_harness_namespace or plan_info.get("harness_namespace") or namespace
    )
    return namespace, harness_ns


def _resolve_deploy_methods(args, plan_info, logger, phase="standup"):
    """Determine deployment methods from CLI flag or plan config.

    Priority: CLI --methods > auto-detect from plan config > phase-specific default.
    standalone.enabled defaults to false, so if true the scenario explicitly chose it.
    For teardown, no fallback -- user must specify --methods if config is missing.
    """
    methods_str = getattr(args, "methods", None)
    if methods_str:
        return [m.strip() for m in methods_str.split(",")]

    standalone = plan_info.get("standalone_enabled", False)
    fma = plan_info.get("fma_enabled", False)
    modelservice = plan_info.get("modelservice_enabled", False)
    kustomize = plan_info.get("kustomize_enabled", False)
    nok8s = plan_info.get("nok8s_enabled", False)

    if phase == "run":
        # Run phase returns all enabled methods for endpoint detection
        methods = []
        if standalone:
            methods.append("standalone")
        if fma:
            methods.append("fma")
        if modelservice:
            methods.append("modelservice")
        if kustomize:
            methods.append("kustomize")
        if nok8s:
            methods.append("nok8s")
        if methods:
            logger.log_info(
                f"Auto-detected deploy method(s) from plan: {', '.join(methods)}"
            )
            return methods
    else:
        # Standup/teardown: treat as mutually exclusive
        if nok8s:
            logger.log_info("Auto-detected deploy method from plan: nok8s")
            return ["nok8s"]
        if kustomize:
            logger.log_info("Auto-detected deploy method from plan: kustomize")
            return ["kustomize"]
        if standalone:
            logger.log_info("Auto-detected deploy method from plan: standalone")
            return ["standalone"]
        methods = []
        if modelservice:
            methods.append("modelservice")
        if fma:
            methods.append("fma")
        if methods:
            logger.log_info(
                f"Auto-detected deploy method(s) from plan: {', '.join(methods)}"
            )
            return methods

    if phase == "teardown":
        raise PhaseError(
            "Cannot determine deployment method: no plan config found and "
            "--methods not specified. Use --methods standalone or "
            "--methods modelservice to specify what to tear down."
        )

    return ["modelservice"]


def _build_standup_context(args, logger, render_plan_errors, phase=Phase.STANDUP):
    """Build the ExecutionContext shared by the standup and update phases.

    Returns (context, all_stacks_info).
    """
    rendered_paths = getattr(render_plan_errors, "rendered_paths", [])
    all_stacks_info = _load_all_stacks_info(rendered_paths)
    plan_info = all_stacks_info[0] if all_stacks_info else {}
    deployed_methods = _resolve_deploy_methods(args, plan_info, logger)

    namespace, harness_ns = _parse_namespaces(
        getattr(args, "namespace", None),
        plan_info,
    )

    container_only = "nok8s" in deployed_methods
    if not namespace and not container_only:
        raise PhaseError(
            "No namespace specified. Set 'namespace.name' in your scenario "
            "YAML, defaults.yaml, or pass --namespace on the CLI."
        )

    context = ExecutionContext(
        plan_dir=config.plan_dir,
        workspace=config.workspace,
        specification_file=getattr(args, "specification_file", None),
        rendered_stacks=rendered_paths,
        dry_run=config.dry_run,
        verbose=config.verbose,
        non_admin=getattr(args, "non_admin", False),
        compress_output=_compress_enabled(args),
        compress_level=_compress_level(args),
        current_phase=phase,
        kubeconfig=getattr(args, "kubeconfig", None),
        deployed_methods=deployed_methods,
        namespace=namespace,
        harness_namespace=harness_ns,
        model_name=plan_info.get("model_name"),
        logger=logger,
        container_only=container_only,
        container_runtime=plan_info.get("nok8s_runtime", "docker"),
        container_connection=plan_info.get("nok8s_connection", "localhost"),
        nok8s_deploy_timeout=int(getattr(args, "nok8s_deploy_timeout", 900) or 900),
        standalone_deploy_timeout=int(
            getattr(args, "standalone_deploy_timeout", 900) or 900
        ),
        gateway_deploy_timeout=int(getattr(args, "gateway_deploy_timeout", 120) or 120),
        modelservice_deploy_timeout=int(
            getattr(args, "modelservice_deploy_timeout", 1500) or 1500
        ),
        pvc_bind_timeout=int(getattr(args, "pvc_bind_timeout", 240) or 240),
        harness_data_access_timeout=int(
            getattr(args, "data_access_timeout", 120) or 120
        ),
        kustomize_deploy_timeout=int(
            getattr(args, "kustomize_deploy_timeout", 900) or 900
        ),
        pod_restart_budget=max(0, int(getattr(args, "pod_restart_budget", 0) or 0)),
        pod_restart_grace=int(getattr(args, "pod_restart_grace", 300) or 300),
        llmd_repo_path=getattr(args, "llmd_repo_path", None),
        kustomize_skip_infra=not getattr(args, "full_infra", False),
        stack_filter=_parse_stack_filter(getattr(args, "stack", None)),
        no_pvc=getattr(args, "no_pvc", False),
        # An update that is not recorded keeps the stored flags as they are.
        invocation_params=(
            invocation_params(args)
            if getattr(args, "record_invocation", True)
            else dict(getattr(args, "stored_invocation", {}))
        ),
    )

    return context, all_stacks_info


def _do_standup(args, logger, render_plan_errors):
    """Core standup logic. Returns (context, result). Raises PhaseError on failure."""
    # Lazy: the steps module pulls in the whole phase graph.
    from llmdbenchmark.standup.steps import get_standup_steps

    context, all_stacks_info = _build_standup_context(args, logger, render_plan_errors)

    # Announce PVC-less standup up front, mirroring the run phase.
    if context.no_pvc:
        logger.log_info(
            "Running standup in PVC-less mode (--no-pvc): no model PVC, "
            "workload PVC, or data-access pod will be created. Model "
            "weights are fetched at runtime by the serving pods. Pair "
            "with 'run --no-pvc' -- a plain 'run' would create the "
            "workload PVC on demand. An explicit --set of "
            "vllmCommon.cacheMountPath still creates the workload PVC.",
            emoji="\U0001f4e6",
        )

    _check_model_access(context, all_stacks_info, logger)

    executor = StepExecutor(
        steps=get_standup_steps(),
        context=context,
        logger=logger,
        max_parallel_stacks=getattr(args, "parallel", 4),
    )

    step_spec = getattr(args, "step", None)
    result = executor.execute(step_spec=step_spec)

    # Reported before the failure check so a standup that died *after*
    # spending restarts still says what it spent them on.
    _report_pod_restarts(context, logger)

    if result.has_errors:
        raise PhaseError(f"Standup failed:\n{result.summary()}")

    return context, result


def _report_pod_restarts(context, logger):
    """Log which pods were restarted, if any.

    A standup that only converged after deleting pods must not read the same
    as one that came up clean -- especially in CI, where nobody watched it.
    """
    from llmdbenchmark.utilities.podstate import evidence_dir, render_restart_summary

    budget = context.restart_budget
    lines = render_restart_summary(budget)
    if not lines:
        return

    logger.log_warning("")
    for line in lines:
        logger.log_warning(line)
    logger.log_warning(
        f"  Diagnostics for each restarted pod: {evidence_dir(context.workspace)}"
    )


def _log_failure_artifacts(logger):
    """Point at the workspace after a phase failed.

    The workspace path is otherwise only printed by the per-phase success
    summaries and by a startup line that a long render pushes off screen --
    so the one run whose logs somebody needs is the one that never says
    where they are. Read from the ``config`` singleton rather than a
    context, because the failure can be the context construction itself.
    """
    workspace = config.workspace
    if not workspace:
        return
    logger.log_error(f"Workspace: {workspace}")
    logs_dir = Path(workspace) / "setup" / "logs"
    if logs_dir.is_dir():
        logger.log_error(f"Step logs and captured container logs: {logs_dir}")


def _execute_standup(args, logger, render_plan_errors):
    """Build execution context and run standup steps."""
    try:
        context, result = _do_standup(args, logger, render_plan_errors)
    except PhaseError as e:
        logger.log_error(str(e))
        _log_failure_artifacts(logger)
        sys.exit(1)

    _print_standup_summary(context, result, logger)
    _chain_smoketest(args, logger, render_plan_errors, context)


def _chain_smoketest(args, logger, render_plan_errors, context):
    """Run the smoketest after a deploy, unless --skip-smoketest."""
    # nok8s stays opt-out here: its deploy step already curls /v1/models for
    # readiness, so the chained run would only add the inference probe. Run
    # `llmdbenchmark ... smoketest` (or `experiment`, which chains it) to get
    # that probe; it no longer needs a cluster.
    skip_smoketest = getattr(args, "skip_smoketest", False) or (
        "nok8s" in (context.deployed_methods or [])
    )
    if skip_smoketest:
        return
    logger.log_info("")
    logger.log_info("Running smoketests...", emoji="🔍")
    try:
        # The caller's -s numbers its own steps, not the smoketest's.
        _do_smoketest(args, logger, render_plan_errors, step_spec=None)
    except PhaseError as e:
        logger.log_error(str(e))
        _log_failure_artifacts(logger)
        sys.exit(1)


def _do_update(args, logger, render_plan_errors, components):
    """Core update logic. Returns (context, result). Raises PhaseError on failure."""
    from llmdbenchmark.standup.steps import get_standup_steps
    from llmdbenchmark.update import runner as update_runner

    context, all_stacks_info = _build_standup_context(
        args, logger, render_plan_errors, phase=Phase.UPDATE
    )

    step_spec = update_runner.step_spec(args, context, components, logger)
    if not step_spec:
        logger.log_info(
            "Nothing to re-apply: the change(s) given do not map to any "
            "deployed component.",
            emoji="\u2705",
        )
        _record_update(args, context, logger)
        return context, None

    try:
        missing = update_runner.missing_stacks(context, all_stacks_info, logger)
    except RuntimeError as e:
        raise PhaseError(f"Could not check the deployed stacks: {e}") from e
    if missing:
        raise PhaseError(
            "No deployed release found for stack(s): "
            + ", ".join(missing)
            + ". Run `standup` first, or pass --stack to update only the stacks "
            "that are up."
        )
    update_runner.warn_sibling_stacks(args, context, logger)

    logger.log_info(
        update_runner.scope_summary(args, context, components, step_spec),
        emoji="\U0001f504",
    )

    executor = StepExecutor(
        steps=get_standup_steps(),
        context=context,
        logger=logger,
        max_parallel_stacks=getattr(args, "parallel", 4),
    )
    result = executor.execute(step_spec=step_spec)

    _report_pod_restarts(context, logger)

    if result.has_errors:
        raise PhaseError(f"Update failed:\n{result.summary()}")

    _record_update(args, context, logger)
    return context, result


def _record_update(args, context, logger):
    """Store this update's flags, or the next update reverts them.

    Done here and not by a step: the steps that write the ConfigMap may not
    be in scope.
    """
    if context.dry_run or context.container_only:
        return
    if not getattr(args, "record_invocation", True):
        return
    if not merge_standup_invocation(context.require_cmd(), context, args):
        logger.log_warning(
            "Could not record this update's flags -- the next `update` "
            "would revert them. Pass them again, or re-run `standup`."
        )


def _execute_update(args, logger, render_plan_errors, components):
    """Run the scoped re-apply, then chain the smoketest."""
    try:
        context, result = _do_update(args, logger, render_plan_errors, components)
    except PhaseError as e:
        logger.log_error(str(e))
        _log_failure_artifacts(logger)
        sys.exit(1)

    if result is None:
        return

    _print_standup_summary(context, result, logger)
    _chain_smoketest(args, logger, render_plan_errors, context)


def _do_smoketest(args, logger, render_plan_errors, step_spec=None):
    """Core smoketest logic. Returns (context, result). Raises PhaseError on failure."""
    from llmdbenchmark.smoketests.steps import get_smoketest_steps

    rendered_paths = getattr(render_plan_errors, "rendered_paths", [])
    all_stacks_info = _load_all_stacks_info(rendered_paths)
    plan_info = all_stacks_info[0] if all_stacks_info else {}
    deployed_methods = _resolve_deploy_methods(
        args, plan_info, logger, phase="smoketest"
    )

    namespace, harness_ns = _parse_namespaces(
        getattr(args, "namespace", None),
        plan_info,
    )

    container_only = "nok8s" in deployed_methods
    if not namespace and not container_only:
        raise PhaseError(
            "No namespace specified. Set 'namespace.name' in your scenario "
            "YAML, defaults.yaml, or pass --namespace on the CLI."
        )

    context = ExecutionContext(
        plan_dir=config.plan_dir,
        workspace=config.workspace,
        specification_file=getattr(args, "specification_file", None),
        rendered_stacks=rendered_paths,
        dry_run=config.dry_run,
        verbose=config.verbose,
        non_admin=getattr(args, "non_admin", False),
        compress_output=_compress_enabled(args),
        compress_level=_compress_level(args),
        current_phase=Phase.SMOKETEST,
        kubeconfig=getattr(args, "kubeconfig", None),
        deployed_methods=deployed_methods,
        namespace=namespace,
        harness_namespace=harness_ns,
        model_name=plan_info.get("model_name"),
        logger=logger,
        container_only=container_only,
        container_runtime=plan_info.get("nok8s_runtime", "docker"),
        container_connection=plan_info.get("nok8s_connection", "localhost"),
        stack_filter=_parse_stack_filter(getattr(args, "stack", None)),
    )

    # Smoketest runs per-stack checks sequentially (max_parallel_stacks=1):
    # parallel runs would interleave /health + /v1/models probe logs across
    # stacks, hammer the shared gateway with concurrent curls, and make
    # multi-stack failures harder to debug. Standup/run stay at the
    # user-configured default via --parallel; smoketest overrides.
    executor = StepExecutor(
        steps=get_smoketest_steps(),
        context=context,
        logger=logger,
        max_parallel_stacks=1,
    )

    result = executor.execute(step_spec=step_spec)

    if result.has_errors:
        raise PhaseError(f"Smoketest failed:\n{result.summary()}")

    logger.log_info("All smoketest steps complete.", emoji="✅")
    return context, result


def _execute_smoketest(args, logger, render_plan_errors):
    """Build execution context and run smoketest steps."""
    try:
        _do_smoketest(
            args, logger, render_plan_errors, step_spec=getattr(args, "step", None)
        )
    except PhaseError as e:
        logger.log_error(str(e))
        _log_failure_artifacts(logger)
        sys.exit(1)


def _check_model_access(context, all_stacks_info, logger):
    """Verify HuggingFace access for every unique model across stacks.

    Exits immediately if any gated model is inaccessible. Skipped in dry-run.
    """
    if context.dry_run:
        return

    from llmdbenchmark.utilities.huggingface import (
        check_model_access,
        GatedStatus,
    )

    checked: set[str] = set()
    for stack_info in all_stacks_info:
        model_id = stack_info.get("model_name")
        if not model_id or model_id in checked:
            continue
        checked.add(model_id)

        hf_token = stack_info.get("hf_token")
        stack_name = stack_info.get("stack_name", "")
        prefix = f"[{stack_name}] " if stack_name and len(all_stacks_info) > 1 else ""

        logger.log_info(
            f'{prefix}Checking HuggingFace access for "{model_id}"...',
            emoji="🔑",
        )

        result = check_model_access(model_id, hf_token)

        if result.ok:
            if result.gated == GatedStatus.NOT_GATED:
                logger.log_info(
                    f'{prefix}Model "{model_id}" is not gated -- '
                    f"access is authorized by default",
                    emoji="✅",
                )
            elif result.gated == GatedStatus.GATED:
                logger.log_info(
                    f'{prefix}Verified access to gated model "{model_id}" '
                    f"is authorized",
                    emoji="✅",
                )
            else:
                logger.log_warning(f"{prefix}{result.detail}")
        else:
            raise PhaseError(f"{prefix}{result.detail}")


def _print_standup_summary(context, result, logger):
    """Print the standup completion banner with namespace, method, and endpoint info."""
    logger.line_break()

    ns = context.namespace or "unknown"
    harness_ns = context.harness_namespace or ns
    username = context.username or "unknown"
    platform = context.platform_type
    methods = (
        ", ".join(context.deployed_methods) if context.deployed_methods else "default"
    )
    stacks = len(context.rendered_stacks)
    mode = "dry-run" if context.dry_run else "live"
    endpoints = context.deployed_endpoints or {}

    # Aggregate per-stack models for the multi-stack case. context.model_name
    # holds only a single value (first stack / CLI override) and would
    # misrepresent the deployment otherwise. Honors --stack filter.
    stack_models = _collect_stack_models(context)

    W = 62
    logger.log_info("=" * W)
    logger.log_info("  STANDUP COMPLETE")
    logger.log_info("=" * W)
    logger.log_info(f"  User:       {username}")
    if not context.container_only:
        logger.log_info(f"  Platform:   {platform}")
    logger.log_info(f"  Mode:       {mode}")
    if len(stack_models) > 1:
        logger.log_info(f"  Models:     {len(stack_models)} (one per stack)")
        for stack_name, model in stack_models:
            logger.log_info(f"    - {stack_name.ljust(20)} {model}")
    else:
        single_model = (
            stack_models[0][1] if stack_models else (context.model_name or "unknown")
        )
        logger.log_info(f"  Model:      {single_model}")
    # Namespace / Harness NS / Gateway are Kubernetes concepts; omit them for
    # the no-Kubernetes (container_only) path.
    if not context.container_only:
        logger.log_info(f"  Namespace:  {ns}")
        if harness_ns != ns:
            logger.log_info(f"  Harness NS: {harness_ns}")
    logger.log_info(f"  Methods:    {methods}")
    if not context.container_only:
        # Gateway class only takes effect on the modelservice path; for the
        # other deploy methods the label says "n/a (...)" so the operator
        # isn't misled by the scenario's default value.
        from llmdbenchmark.utilities.cluster import resolve_phase_gateway_label

        gateway_label = resolve_phase_gateway_label(context)
        if gateway_label:
            logger.log_info(f"  Gateway:    {gateway_label}")
    logger.log_info(f"  Stacks:     {stacks}")

    total_steps = len(result.global_results)
    for sr in result.stack_results:
        total_steps += len(sr.step_results)
    passed = sum(1 for r in result.global_results if r.success)
    for sr in result.stack_results:
        passed += sum(1 for r in sr.step_results if r.success)
    skipped = sum(1 for r in result.global_results if r.message == "Skipped")
    for sr in result.stack_results:
        skipped += sum(1 for r in sr.step_results if r.message == "Skipped")

    steps_summary = f"{passed}/{total_steps} passed"
    if skipped:
        steps_summary += f", {skipped} skipped"
    logger.log_info(f"  Steps:      {steps_summary}")

    if endpoints:
        logger.log_info("-" * W)
        logger.log_info("  Deployed Endpoints:")
        for name, url in endpoints.items():
            logger.log_info(f"    {name}: {url}")

    external = context.external_endpoints or {}
    if external:
        logger.log_info("-" * W)
        logger.log_info("  External Endpoints:")
        for name, url in external.items():
            logger.log_info(f"    {name}: {url}")

    logger.log_info("=" * W)
    logger.line_break()
    logger.log_info(f"Workspace: {context.workspace}")
    logger.log_info("All standup steps complete.", emoji="✅")


def _do_teardown(args, logger, render_plan_errors):
    """Core teardown logic. Returns (context, result). Raises PhaseError on failure."""
    from llmdbenchmark.teardown.steps import get_teardown_steps

    rendered_paths = getattr(render_plan_errors, "rendered_paths", [])
    plan_info = _load_plan_info(rendered_paths)
    deployed_methods = _resolve_deploy_methods(
        args, plan_info, logger, phase="teardown"
    )

    namespace, harness_ns = _parse_namespaces(
        getattr(args, "namespace", None),
        plan_info,
    )

    container_only = "nok8s" in deployed_methods
    if not namespace and not container_only:
        raise PhaseError(
            "No namespace specified. Set 'namespace.name' in your scenario "
            "YAML, defaults.yaml, or pass --namespace on the CLI."
        )

    context = ExecutionContext(
        plan_dir=config.plan_dir,
        workspace=config.workspace,
        specification_file=getattr(args, "specification_file", None),
        rendered_stacks=rendered_paths,
        dry_run=config.dry_run,
        verbose=config.verbose,
        non_admin=getattr(args, "non_admin", False),
        compress_output=_compress_enabled(args),
        compress_level=_compress_level(args),
        current_phase=Phase.TEARDOWN,
        kubeconfig=getattr(args, "kubeconfig", None),
        deployed_methods=deployed_methods,
        container_only=container_only,
        container_runtime=plan_info.get("nok8s_runtime", "docker"),
        container_connection=plan_info.get("nok8s_connection", "localhost"),
        deep_clean=getattr(args, "deep", False),
        remove_prism=getattr(args, "remove_prism", False),
        release=getattr(args, "release", "llmdbench"),
        namespace=namespace,
        harness_namespace=harness_ns,
        model_name=plan_info.get("model_name"),
        logger=logger,
        fma_teardown_timeout=int(getattr(args, "fma_teardown_timeout", 120) or 120),
        llmd_repo_path=getattr(args, "llmd_repo_path", None),
        stack_filter=_parse_stack_filter(getattr(args, "stack", None)),
    )

    executor = StepExecutor(
        steps=get_teardown_steps(),
        context=context,
        logger=logger,
    )

    step_spec = getattr(args, "step", None)
    result = executor.execute(step_spec=step_spec)

    if result.has_errors:
        raise PhaseError(f"Teardown failed:\n{result.summary()}")

    return context, result


def _execute_teardown(args, logger, render_plan_errors):
    """Build execution context and run teardown steps."""
    try:
        context, result = _do_teardown(args, logger, render_plan_errors)
    except PhaseError as e:
        logger.log_error(str(e))
        _log_failure_artifacts(logger)
        sys.exit(1)

    ns = context.namespace or "unknown"
    harness_ns = context.harness_namespace or ns
    mode = "deep clean" if context.deep_clean else "normal"
    logger.line_break()
    logger.log_info(
        f"Teardown complete ({mode}). "
        f'Namespaces: "{ns}", "{harness_ns}". '
        f"Methods: {', '.join(context.deployed_methods)}. "
        f"Release: {context.release}.",
        emoji="✅",
    )


def _require_existing_experiments_file(experiments_file: str | None) -> None:
    """Fail closed when ``--experiments`` names a missing file.

    The run step used to skip a missing file and execute the original
    workload profile. A missing path is now an error. Omitting
    ``--experiments`` is unchanged.
    """
    if experiments_file and not Path(experiments_file).is_file():
        raise PhaseError(
            f"--experiments file not found: {experiments_file}. "
            "Refusing to fall back to a single benchmark run."
        )


def _do_run(args, logger, render_plan_errors, experiment_file_override=None):
    """Core run logic. Returns (context, result). Raises PhaseError on failure."""
    from llmdbenchmark.run.steps import get_run_steps

    rendered_paths = getattr(render_plan_errors, "rendered_paths", [])
    all_stacks_info = _load_all_stacks_info(rendered_paths)
    plan_info = all_stacks_info[0] if all_stacks_info else {}

    deployed_methods = _resolve_deploy_methods(args, plan_info, logger, phase="run")

    namespace, harness_ns = _parse_namespaces(
        getattr(args, "namespace", None),
        plan_info,
    )

    endpoint_url = getattr(args, "endpoint_url", None)
    run_config_file = getattr(args, "run_config", None)
    container_only = "nok8s" in deployed_methods
    # No-Kubernetes: default the benchmark target to the local Envoy front door
    # so the run is fully cluster-free (flips is_run_only_mode, skipping k8s
    # endpoint discovery and namespace validation).
    if container_only and not endpoint_url:
        endpoint_url = _nok8s_endpoint_url(
            all_stacks_info, _parse_stack_filter(getattr(args, "stack", None))
        )
    is_run_only = bool(endpoint_url or run_config_file)

    if not namespace and not is_run_only:
        raise PhaseError(
            "No namespace specified. Set 'namespace.name' in your scenario "
            "YAML, defaults.yaml, or pass --namespace on the CLI."
        )

    experiments_file = experiment_file_override or getattr(args, "experiments", None)
    _require_existing_experiments_file(experiments_file)

    # Honor the top-level ``reset_caches`` key in the experiment YAML. When
    # set, step_07 POSTs the vLLM cache-reset endpoints (prefix/mm/encoder)
    # to every serving pod before each treatment's run. Covers both the
    # `run` and `experiment` subcommands, which both flow their file through
    # ``experiments_file``.
    from llmdbenchmark.experiment.parser import (
        MAX_PARALLEL_TREATMENTS_CAP,
        RUN_CONTROL_DEFAULTS,
        parse_experiment,
        read_reset_caches,
        read_run_controls,
        read_treatment_groups,
    )

    reset_caches = read_reset_caches(experiments_file)

    # Per-treatment retry / result-gating controls: YAML value, overridden by
    # the matching CLI flag when set, else the default.
    _run_controls = read_run_controls(experiments_file)
    _cli_max_attempts = getattr(args, "treatment_max_attempts", None)
    treatment_max_attempts = (
        max(1, int(_cli_max_attempts))
        if _cli_max_attempts is not None
        else _run_controls["treatment_max_attempts"]
    )
    _cli_stop_on_error = getattr(args, "treatment_stop_on_error", None)
    treatment_stop_on_error = (
        bool(_cli_stop_on_error)
        if _cli_stop_on_error is not None
        else _run_controls["treatment_stop_on_error"]
    )
    reset_caches_required = _run_controls["reset_caches_required"]
    _cli_validate_failures = getattr(args, "validate_failures", None)
    validate_failures = (
        bool(_cli_validate_failures)
        if _cli_validate_failures is not None
        else _run_controls["validate_failures"]
    )
    _cli_max_parallel = getattr(args, "max_parallel_treatments", None)
    max_parallel_treatments = (
        max(1, min(MAX_PARALLEL_TREATMENTS_CAP, int(_cli_max_parallel)))
        if _cli_max_parallel is not None
        else _run_controls["max_parallel_treatments"]
    )
    try:
        _groups = read_treatment_groups(experiments_file)
    except ValueError as exc:
        raise PhaseError(f"Invalid 'groups' in experiment file: {exc}") from exc
    _largest = max((len(g.treatments) for g in _groups), default=1)
    if (
        _largest > max_parallel_treatments
        and _cli_max_parallel is None
        and max_parallel_treatments == RUN_CONTROL_DEFAULTS["max_parallel_treatments"]
    ):
        max_parallel_treatments = min(MAX_PARALLEL_TREATMENTS_CAP, _largest)
        logger.log_info(
            f"max_parallel_treatments inferred as {max_parallel_treatments} "
            f"from the largest group"
        )

    # --per-band-traffic generates its own run treatments from the EPP
    # flow-control bands, so an experiments file that also defines run
    # treatments (flat treatments:/run: lists or groups) would race it for
    # the same step-05 branch. Setup-only experiment files are fine: their
    # setup treatments stand up stacks, and the bands supply the run side.
    per_band_traffic = bool(getattr(args, "per_band_traffic", False))
    if per_band_traffic and experiments_file:
        try:
            _run_count = parse_experiment(Path(experiments_file)).run_treatments_count
        except (OSError, ValueError, _yaml.YAMLError) as exc:
            raise PhaseError(f"Invalid experiment file: {exc}") from exc
        if _run_count > 0:
            raise PhaseError(
                "--per-band-traffic generates its own treatments; it cannot "
                "be combined with an --experiments file that defines run "
                "treatments (treatments:/run:/groups)."
            )

    context = ExecutionContext(
        plan_dir=config.plan_dir,
        workspace=config.workspace,
        specification_file=getattr(args, "specification_file", None),
        rendered_stacks=rendered_paths,
        dry_run=config.dry_run,
        verbose=config.verbose,
        non_admin=getattr(args, "non_admin", False),
        compress_output=_compress_enabled(args),
        compress_level=_compress_level(args),
        current_phase=Phase.RUN,
        kubeconfig=getattr(args, "kubeconfig", None),
        deployed_methods=deployed_methods,
        namespace=namespace,
        harness_namespace=harness_ns,
        model_name=getattr(args, "model", None) or plan_info.get("model_name"),
        logger=logger,
        harness_name=(
            getattr(args, "harness", None)
            or (plan_info.get("harness", {}) or {}).get("name")
        ),
        harness_profile=getattr(args, "workload", None),
        workload_file_path=getattr(args, "workload_file_path", None),
        experiment_treatments_file=experiments_file,
        profile_overrides=getattr(args, "overrides", None),
        harness_output=getattr(args, "output", "local") or "local",
        harness_parallelism=int(getattr(args, "parallelism", 1) or 1),
        harness_wait_timeout=int(
            getattr(args, "wait_timeout", None)
            if getattr(args, "wait_timeout", None) is not None
            else (plan_info.get("harness", {}) or {}).get("waitTimeout") or 3600
        ),
        data_access_lookup_attempts=int(
            getattr(args, "data_access_lookup_attempts", None) or 5
        ),
        data_access_lookup_delay=float(
            getattr(args, "data_access_lookup_delay", None) or 3.0
        ),
        harness_debug=getattr(args, "debug", False),
        harness_skip_run=getattr(args, "skip", False),
        harness_data_collect=getattr(args, "data_collect", None) or "default",
        reset_caches=reset_caches,
        reset_caches_required=reset_caches_required,
        treatment_max_attempts=treatment_max_attempts,
        treatment_stop_on_error=treatment_stop_on_error,
        validate_failures=validate_failures,
        treatment_groups=_groups,
        max_parallel_treatments=max_parallel_treatments,
        per_band_traffic=per_band_traffic,
        per_band_overrides_file=getattr(args, "per_band_overrides", None),
        max_parallel_treatments_explicit=(
            _cli_max_parallel is not None
            or _run_controls["max_parallel_treatments"]
            != RUN_CONTROL_DEFAULTS["max_parallel_treatments"]
        ),
        harness_service_account=getattr(args, "serviceaccount", None),
        harness_envvars_to_pod=getattr(args, "envvarspod", None),
        endpoint_url=endpoint_url,
        run_config_file=run_config_file,
        container_only=container_only,
        container_runtime=plan_info.get("nok8s_runtime", "docker"),
        container_connection=plan_info.get("nok8s_connection", "localhost"),
        generate_config_only=getattr(args, "generate_config", False),
        dataset_url=getattr(args, "dataset", None),
        harness_data_access_timeout=int(
            getattr(args, "data_access_timeout", 120) or 120
        ),
        pvc_bind_timeout=int(getattr(args, "pvc_bind_timeout", 240) or 240),
        no_pvc=getattr(args, "no_pvc", False),
        no_cleanup=getattr(args, "no_cleanup", False),
        stack_filter=_parse_stack_filter(getattr(args, "stack", None)),
        run_budget=getattr(args, "run_budget", None),
    )
    _start_run_budget(context, logger)

    # Announce PVC-less mode up front so nobody hunts for a missing
    # workload PVC / data-access pod that was deliberately never created.
    if context.no_pvc:
        logger.log_info(
            "Running in PVC-less mode (--no-pvc): no workload PVC or "
            "data-access pod will be created. Harness pods write results "
            "to an ephemeral emptyDir, and results are copied directly "
            "from the pods into the workspace before pod deletion.",
            emoji="📦",
        )

    if context.collect_skip:
        logger.log_info(
            "Running with --data-collect skip: results are left on the PVC and "
            "nothing is copied to this machine. --validate-failures reads them "
            "there over 'exec'.",
            emoji="\U0001f4e6",
        )
    elif context.collect_results_only:
        logger.log_info(
            "Running with --data-collect results: only benchmark reports and run "
            "metadata are copied down; the raw harness output stays on the PVC.",
            emoji="\U0001f4e6",
        )

    # --list-endpoints: detect endpoints (step 03 only), print a copy-paste
    # table with per-stack routing URLs, and exit without deploying any
    # harness pods. Useful for discovering what's live in a multi-stack
    # scenario before picking an endpoint for a targeted `run`.
    if getattr(args, "list_endpoints", False):
        executor = StepExecutor(
            steps=get_run_steps(),
            context=context,
            logger=logger,
            max_parallel_stacks=1,
        )
        result = executor.execute(step_spec="3")
        _print_endpoints_table(context, logger, args)
        return context, result

    executor = StepExecutor(
        steps=get_run_steps(),
        context=context,
        logger=logger,
        max_parallel_stacks=1,
    )

    step_spec = getattr(args, "step", None)
    result = executor.execute(step_spec=step_spec)

    if result.has_errors:
        error = PhaseError(f"Run failed:\n{result.summary()}")
        error.run_budget_expired = context.run_budget_expired
        raise error

    return context, result


def _start_run_budget(context, logger) -> None:
    """Start the --run-budget clock (never under --dry-run, which waits on nothing)."""
    if context.run_budget is None:
        return
    if context.dry_run:
        logger.log_info(
            f"[DRY RUN] --run-budget {context.run_budget}s would bound the harness "
            f"wait and the inference-perf workload profile"
        )
        return
    context.run_budget_deadline = time.monotonic() + context.run_budget
    logger.log_info(
        f"Run budget: {context.run_budget}s from now; when it runs out the harness "
        f"is stopped and the run exits {RUN_BUDGET_EXIT_CODE}",
        emoji="⏱️",
    )


def _collect_stack_models(context) -> list[tuple[str, str]]:
    """Return ``[(stack_name, model_name), ...]`` from rendered configs.

    Honors the ``--stack`` filter so the benchmark summary reflects only
    the stacks that actually ran. Returns an empty list when there are
    no rendered stacks (run-only / endpoint-url mode), in which case the
    summary falls back to ``context.model_name``.
    """
    rendered = getattr(context, "rendered_stacks", []) or []
    if not rendered:
        return []
    stack_filter = getattr(context, "stack_filter", None) or []
    rows: list[tuple[str, str]] = []
    for stack_path in rendered:
        stack_name = stack_path.name
        if stack_filter and stack_name not in stack_filter:
            continue
        cfg_file = stack_path / "config.yaml"
        model_name = "?"
        if cfg_file.exists():
            try:
                with open(cfg_file, encoding="utf-8") as fh:
                    cfg = _yaml.safe_load(fh) or {}
                model_name = (cfg.get("model") or {}).get("name", "?") or "?"
            except OSError, _yaml.YAMLError:
                pass
        rows.append((stack_name, model_name))
    return rows


def _resolve_summary_workload(context) -> str:
    """Return the workload profile the run used, for the summary banner.

    Mirrors the resolution in the render/deploy steps: ``--workload`` wins,
    then each rendered stack's ``harness.experimentProfile`` /
    ``harness.profile``, then ``sanity_random.yaml``. Stacks that resolve to
    different profiles are listed comma-separated.
    """
    default = "sanity_random.yaml"
    if context.harness_profile:
        profiles = [context.harness_profile]
    else:
        profiles = []
        stack_filter = getattr(context, "stack_filter", None) or []
        for stack_path in getattr(context, "rendered_stacks", []) or []:
            if stack_filter and stack_path.name not in stack_filter:
                continue
            harness_cfg = {}
            try:
                with open(stack_path / "config.yaml", encoding="utf-8") as fh:
                    harness_cfg = (_yaml.safe_load(fh) or {}).get("harness") or {}
            except OSError, _yaml.YAMLError:
                pass
            profile = (
                harness_cfg.get("experimentProfile")
                or harness_cfg.get("profile")
                or default
            )
            if profile not in profiles:
                profiles.append(profile)
        profiles = profiles or [default]
    return ", ".join(p[:-3] if p.endswith(".in") else p for p in profiles)


def _parse_stack_filter(raw: str | None) -> list[str] | None:
    """Parse --stack / LLMDBENCH_STACK into a list of stack names, or None."""
    if not raw:
        return None
    names = [n.strip() for n in str(raw).split(",") if n.strip()]
    return names or None


def _print_endpoints_table(context, logger, args) -> None:
    """Print a table of per-stack endpoints + copy-paste `run` commands.

    Called by --list-endpoints after step 03 has populated
    context.deployed_endpoints. Output is human-readable AND machine-
    friendly: the copy-paste block can be pasted as-is to benchmark a
    specific pool.
    """
    endpoints = context.deployed_endpoints or {}
    if not endpoints:
        logger.log_warning(
            "No endpoints detected. Have you run standup first? "
            "(`llmdbenchmark standup -p <namespace>` on this spec)"
        )
        return

    rows: list[tuple[str, str, str]] = []
    for stack_path in context.rendered_stacks or []:
        stack_name = stack_path.name
        cfg_file = stack_path / "config.yaml"
        model_name = "?"
        if cfg_file.exists():
            try:
                with open(cfg_file, encoding="utf-8") as fh:
                    cfg = _yaml.safe_load(fh) or {}
                model_name = (cfg.get("model") or {}).get("name", "?") or "?"
            except OSError, _yaml.YAMLError:
                pass
        url = endpoints.get(stack_name, "<not detected>")
        rows.append((stack_name, model_name, url))

    # Pretty table
    col_stack = max(len("STACK"), max(len(r[0]) for r in rows))
    col_model = max(len("MODEL"), max(len(r[1]) for r in rows))
    col_url = max(len("ENDPOINT URL"), max(len(r[2]) for r in rows))

    logger.line_break()
    logger.log_info("📋 Detected endpoints:")
    logger.log_info(
        f"  {'STACK'.ljust(col_stack)}  "
        f"{'MODEL'.ljust(col_model)}  {'ENDPOINT URL'.ljust(col_url)}"
    )
    logger.log_info(f"  {'-' * col_stack}  {'-' * col_model}  {'-' * col_url}")
    for stack_name, model_name, url in rows:
        logger.log_info(
            f"  {stack_name.ljust(col_stack)}  "
            f"{model_name.ljust(col_model)}  {url.ljust(col_url)}"
        )
    logger.line_break()

    # Copy-paste block - one ready-to-run invocation per stack, with the
    # flags the user most likely wants to customize (harness, workload,
    # parallelism) left as placeholders.
    spec_raw = getattr(args, "specification_file", None)
    spec = str(spec_raw) if spec_raw else "<spec>"
    if "/" in spec or spec.endswith(".yaml.j2"):
        # Full path (e.g. /abs/path/config/specification/examples/
        # multi-model-optimized-baseline.yaml.j2) - trim to the friendly
        # `category/name` form the CLI understands.
        parent = os.path.basename(os.path.dirname(spec)) if "/" in spec else ""
        stem = os.path.basename(spec)
        if stem.endswith(".yaml.j2"):
            stem = stem[: -len(".yaml.j2")]
        spec = f"{parent}/{stem}" if parent else stem
    namespace = context.namespace or "<namespace>"
    logger.log_info("💡 Copy-paste to benchmark one pool:")
    logger.line_break()
    # log_plain writes to every logger handler (terminal + attached log
    # files) without the timestamp / level prefix, so the block both
    # copy-pastes cleanly from the terminal AND lands verbatim in the
    # log file for later auditing.
    for stack_name, model_name, url in rows:
        logger.log_plain(f"  # {stack_name} - {model_name}")
        logger.log_plain(f"  llmdbenchmark --spec {spec} run \\")
        logger.log_plain(f"    --namespace {namespace} \\")
        logger.log_plain(f"    --endpoint-url {url} \\")
        logger.log_plain(f"    --model {model_name} \\")
        logger.log_plain("    -l <harness> -w <workload.yaml> -j <parallel-pods>")
        logger.log_plain("")


def _execute_run(args, logger, render_plan_errors):
    """Build execution context and run experiment steps."""
    try:
        context, result = _do_run(args, logger, render_plan_errors)
    except PhaseError as e:
        logger.log_error(str(e))
        _log_failure_artifacts(logger)
        if getattr(e, "run_budget_expired", False):
            logger.log_error(
                f"--run-budget expired; exiting {RUN_BUDGET_EXIT_CODE}",
            )
            sys.exit(RUN_BUDGET_EXIT_CODE)
        sys.exit(1)

    # --list-endpoints short-circuits the run - no harness pods launched,
    # no results collected, no ConfigMap stored. Skip the benchmark
    # summary banner entirely; the endpoints table was the whole output.
    if getattr(args, "list_endpoints", False):
        return

    endpoint_url = getattr(args, "endpoint_url", None)
    run_config_file = getattr(args, "run_config", None)
    is_run_only = bool(endpoint_url or run_config_file)
    mode = "run-only" if is_run_only else "full"
    if context.no_pvc:
        mode += " (pvc-less)"
    if context.collect_skip:
        mode += " (pvc-resident)"
    elif context.collect_results_only:
        mode += " (reports only)"
    if context.generate_config_only:
        mode = "generate-config"
    harness = context.harness_name or "inference-perf"

    # --- Summary banner ---
    results_dir = context.run_results_dir()
    namespace = context.harness_namespace or context.namespace or "unknown"
    workload = _resolve_summary_workload(context)
    experiment_ids = getattr(context, "experiment_ids", [])
    parallelism = context.harness_parallelism or 1

    # Multi-stack scenarios benchmark more than one model simultaneously;
    # context.model_name holds only a single value (from the first stack
    # or a CLI override). Aggregate per-stack model names from the
    # rendered configs so the banner reflects reality.
    stack_models = _collect_stack_models(context)

    logger.line_break()
    logger.log_info("=" * 60)
    logger.log_info("BENCHMARK RUN SUMMARY")
    logger.log_info("=" * 60)
    logger.log_info(f"  Harness:       {harness}")
    logger.log_info(f"  Workload:      {workload}")
    if len(stack_models) > 1:
        logger.log_info(f"  Models:        {len(stack_models)} (one per stack)")
        for stack_name, model in stack_models:
            logger.log_info(f"    - {stack_name.ljust(20)} {model}")
    else:
        single_model = (
            stack_models[0][1] if stack_models else (context.model_name or "unknown")
        )
        logger.log_info(f"  Model:         {single_model}")
    if not context.container_only:
        logger.log_info(f"  Namespace:     {namespace}")
    logger.log_info(f"  Mode:          {mode}")
    logger.log_info(f"  Parallelism:   {parallelism}")
    if experiment_ids:
        logger.log_info(f"  Treatments:    {len(experiment_ids)}")
        for eid in experiment_ids:
            logger.log_info(f"    - {eid}")
            if context.collect_skip:
                # A zero-file line per treatment would read as "no pods ran".
                logger.log_info(f"      left on the PVC as {eid}_*")
                continue
            # Show per-parallelism result dirs
            for i in range(1, parallelism + 1):
                local_path = results_dir / f"{eid}_{i}"
                if local_path.exists():
                    file_count = sum(1 for f in local_path.rglob("*") if f.is_file())
                    logger.log_info(
                        f"      [{i}/{parallelism}] {local_path.name} ({file_count} files)"
                    )
    logger.log_info(f"  Local results:  {results_dir}")
    if context.no_cleanup and not context.container_only:
        logger.log_info(
            "  Pods:           kept (--no-cleanup); inspect with kubectl, "
            "the next run cleans them up"
        )
    # The PVC/data-access-pod hint is Kubernetes-only; nok8s writes results
    # straight to the local dir shown above.
    # --no-pvc: there is no PVC or data-access pod to point at.
    if not context.container_only and not context.no_pvc:
        kube_bin = "oc" if context.is_openshift else "kubectl"
        logger.log_info(
            f"  PVC results:   {kube_bin} exec -n {namespace} "
            f"$({kube_bin} get pod -n {namespace} -l role=llm-d-benchmark-data-access "
            f"-o jsonpath='{{.items[0].metadata.name}}') -- ls /requests/"
        )
    if not context.dry_run and not context.container_only:
        prism_url = _find_prism_url(context)
        if prism_url:
            label = "Analysis and Performance Data Visualization:"
            # Bold only on a terminal, so piped/CI output stays escape-free.
            if sys.stdout.isatty():
                label = f"\033[1m{label}\033[22m"
            logger.log_info(f"  🔑 {label} {prism_url}")
    logger.log_info("=" * 60)
    logger.log_info(
        f"Run complete (mode={mode}, harness={harness}).",
        emoji="✅",
    )

    # --- Store run parameters as ConfigMap in namespace ---
    # Skipped for nok8s (container_only): the store applies a ConfigMap via
    # kubectl, and there is no cluster. Per-experiment run_metadata is already
    # written into the local results dir by the harness, so the audit trail
    # remains on disk.
    if not context.dry_run and not context.container_only:
        _store_run_parameters_configmap(
            context, harness, workload, experiment_ids, logger
        )

    if context.run_budget_expired:
        logger.log_warning(
            f"--run-budget of {context.run_budget}s expired: results above are "
            f"partial; exiting {RUN_BUDGET_EXIT_CODE}"
        )
        sys.exit(RUN_BUDGET_EXIT_CODE)


def _find_prism_url(context) -> str | None:
    """URL of the llm-d-prism dashboard, or None when it is not deployed.

    Run step 02b deploys prism into the model namespace; the harness namespace
    is checked too, for runs that point at a stack someone else stood up. On
    OpenShift the URL is the Route that step exposes; elsewhere there is no
    ingress, so the port-forward command that reaches it is returned instead.
    Best-effort: any lookup failure just omits the line from the summary.
    """
    try:
        cmd = context.require_cmd()
        namespaces = []
        for ns in (context.namespace, context.harness_namespace):
            if ns and ns not in namespaces:
                namespaces.append(ns)

        for ns in namespaces:
            svc_result = cmd.kube(
                "get",
                "service",
                "-l",
                "app.kubernetes.io/name=llm-d-prism",
                "-o",
                "json",
                namespace=ns,
                check=False,
                timeout=30,
            )
            if not svc_result.success:
                continue
            services = json.loads(svc_result.stdout or "{}").get("items", [])
            if not services:
                continue
            svc = services[0]
            svc_name = svc["metadata"]["name"]

            if context.is_openshift:
                route_result = cmd.kube(
                    "get",
                    "route",
                    "-o",
                    "json",
                    namespace=ns,
                    check=False,
                    timeout=30,
                )
                if route_result.success:
                    for route in json.loads(route_result.stdout or "{}").get(
                        "items", []
                    ):
                        spec = route.get("spec", {})
                        host = spec.get("host")
                        if host and spec.get("to", {}).get("name") == svc_name:
                            scheme = "https" if spec.get("tls") else "http"
                            return f"{scheme}://{host}"

            kube_bin = "oc" if context.is_openshift else "kubectl"
            port = (svc.get("spec", {}).get("ports") or [{}])[0].get("port", 80)
            return (
                f"{kube_bin} port-forward -n {ns} svc/{svc_name} 8080:{port}"
                " then open http://localhost:8080"
            )
    except Exception:
        return None
    return None


def _store_run_parameters_configmap(context, harness, workload, experiment_ids, logger):
    """Store run parameters as a ConfigMap in the namespace for auditability.

    Each run gets its own key in the ConfigMap data (keyed by timestamp),
    so multiple sequential or parallel runs accumulate history in a single
    ConfigMap rather than overwriting each other.
    """
    try:
        cmd = context.require_cmd()
        namespace = context.harness_namespace or context.namespace
        if not namespace:
            return

        import yaml as _yaml
        from datetime import datetime, timezone

        cm_name = "llm-d-benchmark-run-parameters"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        # Build PVC results paths from experiment IDs
        parallelism = context.harness_parallelism or 1
        results_dir_prefix = "/requests"
        pvc_paths = []
        for eid in experiment_ids or []:
            for i in range(1, parallelism + 1):
                pvc_paths.append(f"{results_dir_prefix}/{eid}_{i}")

        import getpass
        import socket

        run_entry = {
            "harness": harness,
            "workload": workload,
            "model": context.model_name or "",
            "namespace": namespace,
            "endpoint_url": context.endpoint_url or "",
            "user": getpass.getuser(),
            "hostname": socket.gethostname(),
            "experiment_ids": experiment_ids or [],
            "pvc_name": "workload-pvc",
            "pvc_results_paths": pvc_paths,
            "pvc_results_prefix": results_dir_prefix,
            "timestamp": timestamp,
            "parallelism": parallelism,
            "output": context.harness_output or "local",
        }

        # Try to read existing ConfigMap to append
        existing_data = {}
        get_result = cmd.kube(
            "get",
            "configmap",
            cm_name,
            "-o",
            "jsonpath={.data}",
            namespace=namespace,
            check=False,
        )
        if get_result.success and get_result.stdout.strip():
            try:
                existing_data = json.loads(get_result.stdout)
            except json.JSONDecodeError, ValueError:
                pass

        # Add this run keyed by timestamp (also update "latest")
        run_key = f"run-{timestamp}"
        existing_data[run_key] = _yaml.dump(run_entry, default_flow_style=False)
        existing_data["latest"] = _yaml.dump(run_entry, default_flow_style=False)

        # Build configmap YAML
        cm = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": cm_name,
                "namespace": namespace,
            },
            "data": existing_data,
        }

        cm_path = context.run_dir() / "run-parameters-configmap.yaml"
        cm_path.parent.mkdir(parents=True, exist_ok=True)
        cm_path.write_text(_yaml.dump(cm, default_flow_style=False), encoding="utf-8")

        cmd.kube(
            "apply",
            "-f",
            str(cm_path),
            namespace=namespace,
            check=False,
        )
        logger.log_info(
            f"Run parameters stored in configmap/{cm_name} (key={run_key}) in ns/{namespace}",
        )
    except Exception as exc:
        logger.log_warning(f"Could not store run parameters ConfigMap: {exc}")


def _render_plans_for_experiment(args, logger, setup_overrides=None):
    """Render plans with optional setup overrides. Raises PhaseError on failure.

    ``setup_overrides`` from a treatment is applied last -- on top of the
    ``--cluster-config`` file and any ``--set`` overrides, both of which ride
    in ``setup_overrides_by_stack`` -- so a treatment value (the deliberate
    sweep factor) always takes precedence.
    """
    specification_as_dict = RenderSpecification(
        specification_file=args.specification_file,
        base_dir=args.base_dir,
    ).eval()

    render_logger = plan_logger(logger, config.quiet_plan)

    version_resolver = VersionResolver(logger=render_logger, dry_run=args.dry_run)
    cluster_resource_resolver = ClusterResourceResolver(
        logger=render_logger,
        dry_run=args.dry_run,
        kubeconfig=getattr(args, "kubeconfig", None),
    )

    render_plan_errors = RenderPlans(
        logger=render_logger,
        template_dir=specification_as_dict["template_dir"]["path"],
        defaults_file=specification_as_dict["values_file"]["path"],
        scenarios_file=specification_as_dict["scenario_file"]["path"],
        output_dir=config.plan_dir,
        version_resolver=version_resolver,
        cluster_resource_resolver=cluster_resource_resolver,
        cli_namespace=getattr(args, "namespace", None),
        # `--models` (plural) is the standup/experiment flag; `--model`
        # (singular) is the run subcommand's flag. Fall back to the
        # singular so the run subcommand's render also honors the CLI
        # model override -- without this, the rendered config.yaml
        # silently keeps the scenario default model and the summary
        # banner shows the wrong name even though the harness ran the
        # right model (which gets its name from context.model_name).
        cli_model=getattr(args, "models", None) or getattr(args, "model", None),
        cli_methods=getattr(args, "methods", None),
        cli_monitoring=getattr(args, "monitoring", None),
        cli_prism=getattr(args, "prism", None),
        cli_wva=getattr(args, "wva", False),
        cli_epp_keda_saturation=getattr(args, "epp_keda_saturation", False),
        cli_gateway_class=getattr(args, "gateway_class", None),
        cli_hostpath=getattr(args, "hostpath", None),
        cli_network=getattr(args, "network", None),
        setup_overrides=setup_overrides,
        setup_overrides_by_stack=getattr(args, "setup_overrides_by_stack", None),
        cli_non_admin=getattr(args, "non_admin", False),
    ).eval()
    version_resolver.close()

    if render_plan_errors.has_errors:
        error_dump = json.dumps(render_plan_errors.to_dict(), indent=2)
        raise PhaseError(f"Rendering failed with setup overrides:\n{error_dump}")

    _log_plan_summary(logger, render_plan_errors, config.plan_dir)

    return render_plan_errors


def _execute_experiment(args, logger):
    """Orchestrate a full DoE experiment: setup x run treatment matrix."""
    from llmdbenchmark.experiment.parser import parse_experiment, SetupTreatment
    from llmdbenchmark.experiment.summary import ExperimentSummary

    experiment_file = Path(args.experiments)
    experiment_plan = parse_experiment(experiment_file)

    # When no setup.treatments are defined, synthesize a single "default"
    # treatment with no overrides so the spec's defaults flow through.
    if not experiment_plan.has_setup_phase:
        experiment_plan.setup_treatments = [SetupTreatment(name="default")]
        experiment_plan.has_setup_phase = True
        logger.log_info(
            f"No setup.treatments in {experiment_file.name} -- "
            f"running a single cycle with spec defaults."
        )

    # Wire experiment-level harness/profile/dataset as fallbacks for CLI args
    if experiment_plan.harness and not getattr(args, "harness", None):
        args.harness = experiment_plan.harness
    if experiment_plan.profile and not getattr(args, "workload", None):
        args.workload = experiment_plan.profile
    if experiment_plan.dataset_url and not getattr(args, "dataset", None):
        args.dataset = experiment_plan.dataset_url

    total_setup = len(experiment_plan.setup_treatments)
    total_run = experiment_plan.run_treatments_count
    stop_on_error = getattr(args, "stop_on_error", False)
    skip_teardown = getattr(args, "skip_teardown", False)

    summary = ExperimentSummary(
        experiment_name=experiment_plan.name,
        total_setup_treatments=total_setup,
        total_run_treatments=total_run,
    )

    W = 62
    logger.log_info("=" * W)
    logger.log_info("  DoE EXPERIMENT")
    logger.log_info("=" * W)
    logger.log_info(f"  Name:             {experiment_plan.name}")
    logger.log_info(f"  Setup treatments: {total_setup}")
    logger.log_info(f"  Run treatments:   {total_run}")
    logger.log_info(f"  Total matrix:     {experiment_plan.total_matrix}")
    if experiment_plan.harness:
        logger.log_info(f"  Harness:          {experiment_plan.harness}")
    if experiment_plan.profile:
        logger.log_info(f"  Profile:          {experiment_plan.profile}")
    logger.log_info(f"  Continue on error: {not stop_on_error}")
    logger.log_info(f"  Skip teardown:    {skip_teardown}")
    logger.log_info("=" * W)
    logger.line_break()

    base_workspace = config.workspace
    base_plan_dir = config.plan_dir

    for i, setup_treatment in enumerate(experiment_plan.setup_treatments, 1):
        treatment_start = time.time()
        treatment_name = setup_treatment.name
        logger.line_break()
        logger.log_info(
            f"[{i}/{total_setup}] Setup treatment: {treatment_name}",
            emoji="🔧",
        )

        treatment_dir = Path(base_workspace) / f"setup-treatment-{treatment_name}"
        treatment_dir.mkdir(parents=True, exist_ok=True)
        treatment_plan_dir = treatment_dir / "plan"
        treatment_plan_dir.mkdir(parents=True, exist_ok=True)

        config.workspace = treatment_dir
        config.plan_dir = treatment_plan_dir

        try:
            render_plan_errors = _render_plans_for_experiment(
                args, logger, setup_overrides=setup_treatment.overrides
            )
            override_note = " with setup overrides" if setup_treatment.overrides else ""
            logger.log_info(
                f"Plans rendered{override_note} for {treatment_name}",
                emoji="✅",
            )
        except (PhaseError, Exception) as e:
            duration = time.time() - treatment_start
            error_msg = str(e)
            logger.log_error(f"Rendering failed for {treatment_name}: {error_msg}")
            summary.record_failure(
                treatment_name,
                "render",
                error_msg,
                run_total=total_run,
                workspace_dir=str(treatment_dir),
                duration=duration,
            )
            if stop_on_error:
                break
            continue

        try:
            standup_context, standup_result = _do_standup(
                args, logger, render_plan_errors
            )
            logger.log_info(f"Standup complete for {treatment_name}", emoji="✅")
        except PhaseError as e:
            error_msg = str(e)
            logger.log_error(f"Standup failed for {treatment_name}: {error_msg}")
            # Attempt teardown to clean up any partially deployed resources
            if not skip_teardown:
                try:
                    _do_teardown(args, logger, render_plan_errors)
                    logger.log_info(
                        f"Cleanup teardown complete for {treatment_name}",
                        emoji="🧹",
                    )
                except PhaseError:
                    logger.log_warning(
                        f"Cleanup teardown also failed for {treatment_name} "
                        f"(resources may need manual cleanup)"
                    )
            duration = time.time() - treatment_start
            summary.record_failure(
                treatment_name,
                "standup",
                error_msg,
                run_total=total_run,
                workspace_dir=str(treatment_dir),
                duration=duration,
            )
            if stop_on_error:
                break
            continue

        # --- Phase 2b: Smoketest ---
        try:
            _do_smoketest(args, logger, render_plan_errors)
            logger.log_info(f"Smoketest complete for {treatment_name}", emoji="✅")
        except PhaseError as e:
            error_msg = str(e)
            logger.log_error(f"Smoketest failed for {treatment_name}: {error_msg}")
            if not skip_teardown:
                try:
                    _do_teardown(args, logger, render_plan_errors)
                except PhaseError:
                    pass
            duration = time.time() - treatment_start
            summary.record_failure(
                treatment_name,
                "smoketest",
                error_msg,
                run_total=total_run,
                workspace_dir=str(treatment_dir),
                duration=duration,
            )
            if stop_on_error:
                break
            continue

        run_succeeded = False
        run_error_msg = None
        try:
            run_context, run_result = _do_run(
                args,
                logger,
                render_plan_errors,
                experiment_file_override=str(experiment_plan.experiment_file),
            )
            run_succeeded = True
            logger.log_info(f"Run complete for {treatment_name}", emoji="✅")
        except PhaseError as e:
            run_error_msg = str(e)
            logger.log_error(f"Run failed for {treatment_name}: {run_error_msg}")

        # --- Phase 4: Teardown (always attempted unless --skip-teardown) ---
        teardown_error = None
        if not skip_teardown:
            try:
                _do_teardown(args, logger, render_plan_errors)
                logger.log_info(f"Teardown complete for {treatment_name}", emoji="✅")
            except PhaseError as e:
                teardown_error = str(e)
                logger.log_warning(
                    f"Teardown failed for {treatment_name}: {teardown_error}"
                )
        else:
            logger.log_info(
                f"Teardown skipped for {treatment_name} (--skip-teardown)",
                emoji="⏭️",
            )

        # --- Record result ---
        duration = time.time() - treatment_start
        if run_succeeded and not teardown_error:
            summary.record_success(
                treatment_name,
                run_completed=total_run,
                run_total=total_run,
                workspace_dir=str(treatment_dir),
                duration=duration,
            )
        elif run_succeeded and teardown_error:
            summary.record_failure(
                treatment_name,
                "teardown",
                teardown_error,
                run_completed=total_run,
                run_total=total_run,
                workspace_dir=str(treatment_dir),
                duration=duration,
            )
        else:
            summary.record_failure(
                treatment_name,
                "run",
                run_error_msg,
                run_completed=0,
                run_total=total_run,
                workspace_dir=str(treatment_dir),
                duration=duration,
            )

        if not run_succeeded and stop_on_error:
            break

    config.workspace = base_workspace
    config.plan_dir = base_plan_dir

    summary_path = Path(base_workspace) / "experiment-summary.yaml"
    summary.write(summary_path)
    logger.log_info(f"Experiment summary written to {summary_path}", emoji="📊")
    logger.line_break()
    summary.print_table(logger)


def _log_env_overrides(logger, args):
    """Log which supported LLMDBENCH_* env vars are set, noting CLI overrides."""
    # Only the vars we actually wire to argparse flags.
    # Anything else in the environment (e.g. internal vars) is not our concern.
    _ENV_TO_CLI = {
        "LLMDBENCH_WORKSPACE": ("workspace", "--workspace"),
        "LLMDBENCH_BASE_DIR": ("base_dir", "--base-dir"),
        "LLMDBENCH_SPEC": ("specification_file", "--spec"),
        "LLMDBENCH_DESCRIPTION_TEXT": ("run_description", "--run-description"),
        "LLMDBENCH_DESCRIPTION_KEYWORDS": ("run_keywords", "--run-keywords"),
        "LLMDBENCH_TELEMETRY_ENABLED": ("telemetry_enabled", "--telemetry-enabled"),
        "LLMDBENCH_TELEMETRY_PROVIDER": ("telemetry_provider", "--telemetry-provider"),
        "LLMDBENCH_TELEMETRY_ENDPOINT": ("telemetry_endpoint", "--telemetry-endpoint"),
        "LLMDBENCH_TELEMETRY_AUTH_PROVIDER": (
            "telemetry_auth_provider",
            "--telemetry-auth-provider",
        ),
        "LLMDBENCH_TELEMETRY_TOKEN": ("telemetry_token", "--telemetry-token"),
        "LLMDBENCH_DRY_RUN": ("dry_run", "--dry-run"),
        "LLMDBENCH_VERBOSE": ("verbose", "--verbose"),
        "LLMDBENCH_NON_ADMIN": ("non_admin", "--non-admin"),
        "LLMDBENCH_NAMESPACE": ("namespace", "--namespace"),
        "LLMDBENCH_MODELS": ("models", "--models"),
        "LLMDBENCH_METHODS": ("methods", "--methods"),
        "LLMDBENCH_GATEWAY_CLASS": ("gateway_class", "--gateway-class"),
        "LLMDBENCH_RELEASE": ("release", "--release"),
        "LLMDBENCH_KUBECONFIG": ("kubeconfig", "--kubeconfig"),
        "LLMDBENCH_PARALLEL": ("parallel", "--parallel"),
        "LLMDBENCH_MONITORING": ("monitoring", "--monitoring"),
        "LLMDBENCH_PRISM": ("prism", "--prism"),
        "LLMDBENCH_SCENARIO": ("scenario", "--scenario"),
        "LLMDBENCH_DEEP_CLEAN": ("deep", "--deep"),
        "LLMDBENCH_MODEL": ("model", "--model"),
        "LLMDBENCH_HARNESS": ("harness", "--harness"),
        "LLMDBENCH_WORKLOAD": ("workload", "--workload"),
        "LLMDBENCH_WORKLOAD_FILE_PATH": (
            "workload_file_path",
            "--workload-file-path",
        ),
        "LLMDBENCH_EXPERIMENTS": ("experiments", "--experiments"),
        "LLMDBENCH_OVERRIDES": ("overrides", "--overrides"),
        "LLMDBENCH_PER_BAND_TRAFFIC": ("per_band_traffic", "--per-band-traffic"),
        "LLMDBENCH_PER_BAND_OVERRIDES": (
            "per_band_overrides",
            "--per-band-overrides",
        ),
        "LLMDBENCH_SET": ("set_overrides", "--set"),
        "LLMDBENCH_OUTPUT": ("output", "--output"),
        "LLMDBENCH_PARALLELISM": ("parallelism", "--parallelism"),
        "LLMDBENCH_WAIT_TIMEOUT": ("wait_timeout", "--wait-timeout"),
        "LLMDBENCH_RUN_BUDGET": ("run_budget", "--run-budget"),
        "LLMDBENCH_DATA_ACCESS_LOOKUP_ATTEMPTS": (
            "data_access_lookup_attempts",
            "--data-access-lookup-attempts",
        ),
        "LLMDBENCH_DATA_ACCESS_LOOKUP_DELAY": (
            "data_access_lookup_delay",
            "--data-access-lookup-delay",
        ),
        "LLMDBENCH_DATASET": ("dataset", "--dataset"),
        "LLMDBENCH_ENDPOINT_URL": ("endpoint_url", "--endpoint-url"),
        "LLMDBENCH_SKIP": ("skip", "--skip"),
        "LLMDBENCH_DEBUG": ("debug", "--debug"),
        "LLMDBENCH_DATA_COLLECT": ("data_collect", "--data-collect"),
        "LLMDBENCH_FAST_COLLECT": ("fast_collect_deprecated", "--fast-collect"),
        "LLMDBENCH_COMPRESS": ("compress", "--compress"),
        "LLMDBENCH_COMPRESS_LEVEL": ("compress_level", "--compress-level"),
        "LLMDBENCH_AFFINITY": ("affinity", "--affinity"),
        "LLMDBENCH_ANNOTATIONS": ("annotations", "--annotations"),
        "LLMDBENCH_WVA": ("wva", "--wva"),
        "LLMDBENCH_SERVICE_ACCOUNT": ("serviceaccount", "--serviceaccount"),
        "LLMDBENCH_HARNESS_ENVVARS_TO_YAML": ("envvarspod", "--envvarspod"),
        "LLMDBENCH_DATA_ACCESS_TIMEOUT": (
            "data_access_timeout",
            "--data-access-timeout",
        ),
        "LLMDBENCH_STANDALONE_DEPLOY_TIMEOUT": (
            "standalone_deploy_timeout",
            "--standalone-deploy-timeout",
        ),
        "LLMDBENCH_GATEWAY_DEPLOY_TIMEOUT": (
            "gateway_deploy_timeout",
            "--gateway-deploy-timeout",
        ),
        "LLMDBENCH_MODELSERVICE_DEPLOY_TIMEOUT": (
            "modelservice_deploy_timeout",
            "--modelservice-deploy-timeout",
        ),
        "LLMDBENCH_PVC_BIND_TIMEOUT": ("pvc_bind_timeout", "--pvc-bind-timeout"),
        "LLMDBENCH_NO_PVC": ("no_pvc", "--no-pvc"),
        "LLMDBENCH_HOSTPATH": ("hostpath", "--hostpath"),
        "LLMDBENCH_NETWORK": ("network", "--network"),
        "LLMDBENCH_NO_CLEANUP": ("no_cleanup", "--no-cleanup"),
        "LLMDBENCH_FMA_TEARDOWN_TIMEOUT": (
            "fma_teardown_timeout",
            "--fma-teardown-timeout",
        ),
        "LLMDBENCH_LLMD_REPO_PATH": ("llmd_repo_path", "--llmd-repo-path"),
        "LLMDBENCH_KUSTOMIZE_DEPLOY_TIMEOUT": (
            "kustomize_deploy_timeout",
            "--kustomize-deploy-timeout",
        ),
        "LLMDBENCH_POD_RESTART_BUDGET": (
            "pod_restart_budget",
            "--pod-restart-budget",
        ),
        "LLMDBENCH_POD_RESTART_GRACE": (
            "pod_restart_grace",
            "--pod-restart-grace",
        ),
    }

    active = {k: v for k, v in os.environ.items() if k in _ENV_TO_CLI}
    if not active:
        return

    # Detect which CLI flags were explicitly passed on the command line
    cli_argv = sys.argv[1:]
    cli_flags_used = set()
    for token in cli_argv:
        if token.startswith("-"):
            cli_flags_used.add(token.split("=")[0])

    logger.log_info(f"Active LLMDBENCH_* environment overrides: {len(active)}")
    for k, v in sorted(active.items()):
        display = v if len(v) < 60 else v[:57] + "..."
        dest, flag = _ENV_TO_CLI[k]
        # Check all flag variants (long and short forms)
        overridden = any(f in cli_flags_used for f in _all_flag_forms(flag))
        if overridden:
            cli_val = getattr(args, dest, None)
            cli_display = str(cli_val) if cli_val is not None else ""
            if len(cli_display) > 50:
                cli_display = cli_display[:47] + "..."
            logger.log_info(
                f"  {k}={display} (overridden by CLI: {flag} {cli_display})"
            )
        else:
            logger.log_info(f"  {k}={display}")


def _all_flag_forms(flag: str) -> list[str]:
    """Return all CLI flag forms to check against sys.argv.

    For '--workspace', also checks '--ws'.
    For '--methods', also checks '-t', etc.
    """
    # Build reverse lookup from the argparse definitions
    _ALIASES = {
        "--workspace": ["--workspace", "--ws"],
        "--base-dir": ["--base-dir", "--bd"],
        "--spec": ["--specification_file", "--spec"],
        "--run-description": ["--run-description"],
        "--run-keywords": ["--run-keywords"],
        "--dry-run": ["--dry-run", "-n"],
        "--verbose": ["--verbose", "-v"],
        "--non-admin": ["--non-admin", "-i"],
        "--namespace": ["--namespace", "-p"],
        "--models": ["--models", "-m"],
        "--methods": ["--methods", "-t"],
        "--gateway-class": ["--gateway-class"],
        "--release": ["--release", "-r"],
        "--kubeconfig": ["--kubeconfig", "-k"],
        "--parallel": ["--parallel"],
        "--monitoring": ["--monitoring", "--no-monitoring"],
        "--prism": ["--prism", "--no-prism"],
        "--scenario": ["--scenario", "-c"],
        "--deep": ["--deep", "-d"],
        "--model": ["--model", "-m"],
        "--harness": ["--harness", "-l"],
        "--workload": ["--workload", "-w"],
        "--workload-file-path": ["--workload-file-path"],
        "--experiments": ["--experiments", "-e"],
        "--overrides": ["--overrides", "-o"],
        "--set": ["--set"],
        "--output": ["--output", "-r"],
        "--parallelism": ["--parallelism", "-j"],
        "--wait-timeout": ["--wait-timeout"],
        "--run-budget": ["--run-budget"],
        "--data-access-lookup-attempts": ["--data-access-lookup-attempts"],
        "--data-access-lookup-delay": ["--data-access-lookup-delay"],
        "--dataset": ["--dataset", "-x"],
        "--endpoint-url": ["--endpoint-url", "-U"],
        "--skip": ["--skip", "-z"],
        "--debug": ["--debug", "-d"],
        "--data-collect": ["--data-collect"],
        "--fast-collect": ["--fast-collect"],
        "--compress": ["--compress", "--no-compress"],
        "--compress-level": ["--compress-level"],
        "--affinity": ["--affinity"],
        "--annotations": ["--annotations"],
        "--wva": ["--wva"],
        "--serviceaccount": ["--serviceaccount", "-q"],
        "--envvarspod": ["--envvarspod", "-g"],
    }
    return _ALIASES.get(flag, [flag])


def _extract_workspace_from_scenario(
    specification_file: Path,
    base_dir: Path,
) -> str | None:
    """Quick-parse the scenario YAML to extract workDir if present.

    This runs *before* the full rendering pipeline so we can use the
    scenario-specified workspace (equivalent to LLMDBENCH_CONTROL_WORK_DIR)
    as a fallback when --workspace is not given on the CLI.
    """
    import yaml as _yaml
    from jinja2 import Environment as _Env

    try:
        env = _Env(autoescape=False, trim_blocks=True, lstrip_blocks=True)
        rendered = env.from_string(specification_file.read_text()).render(
            base_dir=str(base_dir)
        )
        spec = _yaml.safe_load(rendered)
        scenario_path = spec.get("scenario_file", {}).get("path")
        if not scenario_path:
            return None

        scenario_path = Path(scenario_path)
        if not scenario_path.exists():
            return None

        with open(scenario_path, encoding="utf-8") as f:
            scenario_data = _yaml.safe_load(f)

        def _work_dir_of(layer: object) -> str | None:
            """Read `workDir` from a scenario layer, sectioned form first."""
            if not isinstance(layer, dict):
                return None
            common = layer.get("common")
            if isinstance(common, dict) and common.get("workDir") is not None:
                return common["workDir"]
            return layer.get("workDir")

        # Per-stack wins, matching the render-time merge order
        # (defaults -> shared -> stack). A multi-stack scenario normally
        # puts the scenario-wide workDir in `shared:` alone, so falling
        # back to it here is what makes that spelling take effect.
        scenarios = scenario_data.get("scenario", [])
        if scenarios and isinstance(scenarios, list):
            if (work_dir := _work_dir_of(scenarios[0])) is not None:
                return work_dir
        return _work_dir_of(scenario_data.get("shared"))
    except Exception:  # noqa: BLE001 -- best-effort; fall through to temp dir
        pass
    return None


def _merge_env_on_off_flag(args, dest: str, env_name: str, off_flag: str) -> None:
    """Take an on/off flag from the env when it is not given.

    On update None means "not given", so the standup's value is reused.
    """
    if not hasattr(args, dest):
        return
    value = getattr(args, dest)
    from_env = env_bool(env_name)
    # Only update has the off flag: on standup False is just the default.
    if value is False and from_env and args.command == Command.UPDATE.value:
        print(
            f"WARNING: {env_name}=true and {off_flag} contradict each other. "
            "Nothing was done: drop one of them.",
            file=sys.stderr,
        )
        sys.exit(1)
    if not value:
        setattr(args, dest, from_env or value)


def _resolve_quiet_plan(args: argparse.Namespace) -> bool:
    """Decide whether to quiet the plan-rendering narration on the console.

    Precedence: ``--quiet-plan`` / ``--no-quiet-plan`` > ``LLMDBENCH_QUIET_PLAN``
    > per-command default. The default is "quiet everywhere except ``plan``":
    on ``plan`` the render narration is the deliverable, everywhere else it
    buries the phase output the user is actually watching.

    ``--verbose`` always wins and turns quieting off -- it puts the console
    handler at DEBUG, which would print the demoted lines anyway, so wrapping
    would only strip the blank-line separators.
    """
    if getattr(args, "verbose", False):
        return False

    explicit = getattr(args, "quiet_plan", None)
    if explicit is not None:
        return bool(explicit)

    from_env = env_bool_optional("LLMDBENCH_QUIET_PLAN")
    if from_env is not None:
        return from_env

    return getattr(args, "command", None) != Command.PLAN.value


def build_parser() -> argparse.ArgumentParser:
    """The full command-line parser, with every subcommand."""
    parser = argparse.ArgumentParser(
        prog="llmdbenchmark",
        description="Provision and drive experiments for LLM workloads focused on analyzing "
        "the performance of llm-d and vllm inference platform stacks. "
        f"Visit {__package_home__} for more information.",
        epilog=(
            "A command must be supplied. Commands correspond to high-level actions "
            "such as generating plans, provisioning infrastructure, or running experiments "
            "and workloads."
        ),
    )

    parser.add_argument(
        "--version",
        "--ver",
        action="version",
        version=f"{__package_name__}:{__version__}",
        help="Show program's version number and exit.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable debug logging to console."
    )

    parser.add_argument(
        "--specification_file",
        "--spec",
        default=env("LLMDBENCH_SPEC"),
        help="Specification file for the experiment.",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Log all commands without executing against compute cluster.",
    )
    parser.add_argument(
        "--workspace",
        "--ws",
        default=env("LLMDBENCH_WORKSPACE"),
        help="Supply a workspace directory for placing generated items and logs.",
    )
    parser.add_argument(
        "--compress",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Compress output: each result set is compressed on the PVC before "
        "collection, so the archive rather than the raw tree is copied down. "
        "Benchmark reports and run metadata stay plain "
        "(env: LLMDBENCH_COMPRESS). Default: on; use --no-compress to keep "
        "plain text.",
    )
    parser.add_argument(
        "--compress-level",
        type=_compress_level_arg,
        default=env_int("LLMDBENCH_COMPRESS_LEVEL"),
        help=f"zstd compression level 1-19 (env: LLMDBENCH_COMPRESS_LEVEL). "
        f"Default: {DEFAULT_COMPRESS_LEVEL}, the speed/size knee. Higher levels "
        f"cost disproportionately more time for little extra saving.",
    )
    parser.add_argument(
        "--base-dir",
        "--bd",
        default=env("LLMDBENCH_BASE_DIR", "."),
        help="Base directory containing templates and scenarios.",
    )
    parser.add_argument(
        "--non-admin",
        "-i",
        action="store_true",
        help="Run as non-cluster-level admin user (skips admin-only steps and "
        "disables router Prometheus auth, which needs cluster-scoped RBAC).",
    )
    parser.add_argument(
        "--run-description",
        default=env("LLMDBENCH_DESCRIPTION_TEXT"),
        help="Description of this run, recorded as run.description in the "
        "benchmark report. Overrides the generated '<model> [<experiment id>]'.",
    )
    parser.add_argument(
        "--run-keywords",
        default=env("LLMDBENCH_DESCRIPTION_KEYWORDS"),
        help="Comma-separated keywords recorded as run.keywords in the "
        "benchmark report. Left unset unless supplied.",
    )

    benchmark_parser = argparse.ArgumentParser(add_help=False)
    benchmark_parser.add_argument(
        "--workspace",
        "--ws",
        default=argparse.SUPPRESS,
        help="Supply a workspace directory for placing "
        "generated items and logs, otherwise the default action is to create a "
        "temporary directory on your system.",
    )
    benchmark_parser.add_argument(
        "--base-dir",
        "--bd",
        default=argparse.SUPPRESS,
        help="Base directory containing templates and scenarios. "
        'The default base directory is the cwd "." - we highly suggest enforcing a '
        'base_dir explicitly. For example: "BASE_DIR/templates", "BASE_DIR/scenarios".',
    )
    benchmark_parser.add_argument(
        "--run-description",
        default=argparse.SUPPRESS,
        help="Description of this run, recorded as run.description in the "
        "benchmark report. Overrides the generated '<model> [<experiment id>]'.",
    )
    benchmark_parser.add_argument(
        "--run-keywords",
        default=argparse.SUPPRESS,
        help="Comma-separated keywords recorded as run.keywords in the "
        "benchmark report. Left unset unless supplied.",
    )
    benchmark_parser.add_argument(
        "--specification_file",
        "--spec",
        default=argparse.SUPPRESS,
        help="Specification file for the experiment. Accepts a bare name (e.g. 'gpu'), "
        "a category/name (e.g. 'guides/optimized-baseline'), or a full path. "
        "Bare names are searched in config/specification/**/<name>.yaml.j2.",
    )
    benchmark_parser.add_argument(
        "--non-admin",
        "-i",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Run as non-cluster-level admin user (skips admin-only steps and "
        "disables router Prometheus auth, which needs cluster-scoped RBAC).",
    )
    benchmark_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Log all commands without executing against compute cluster, while still "
        "generating YAML and Helm documents.",
    )

    benchmark_parser.add_argument(
        "--quiet-plan",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Suppress the per-file plan-rendering narration on the console "
        "(the 'Rendered: <file>' lines, image overrides and per-stack "
        "banners), replacing it with a one-line summary. The detail is still "
        "written to <workspace>/logs at DEBUG. Default: on for standup, "
        "smoketest, teardown, run and experiment -- where the render is an "
        "implicit prelude -- and off for `plan`, whose output it is. "
        "--no-quiet-plan restores the full narration, and --verbose always "
        "shows it. "
        "Env: LLMDBENCH_QUIET_PLAN.",
    )

    benchmark_parser.add_argument(
        "--compress",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="Compress output: each result set is compressed on the PVC before "
        "collection, so the archive rather than the raw tree is copied down. "
        "Benchmark reports and run metadata stay plain "
        "(env: LLMDBENCH_COMPRESS). Default: on; use --no-compress to keep "
        "plain text.",
    )

    benchmark_parser.add_argument(
        "--compress-level",
        type=_compress_level_arg,
        default=argparse.SUPPRESS,
        help=f"zstd compression level 1-19 (env: LLMDBENCH_COMPRESS_LEVEL). "
        f"Default: {DEFAULT_COMPRESS_LEVEL}, the speed/size knee.",
    )

    benchmark_parser.add_argument(
        "--telemetry-enabled",
        action="store_true",
        help="Enable telemetry reporting.",
    )

    benchmark_parser.add_argument(
        "--telemetry-provider",
        default=env("LLMDBENCH_TELEMETRY_PROVIDER", "http"),
        help="Telemetry provider (e.g., http).",
    )

    benchmark_parser.add_argument(
        "--telemetry-endpoint",
        default=env("LLMDBENCH_TELEMETRY_ENDPOINT"),
        help="Telemetry endpoint URL.",
    )

    benchmark_parser.add_argument(
        "--telemetry-auth-provider",
        default=env("LLMDBENCH_TELEMETRY_AUTH_PROVIDER"),
        help="Telemetry authentication provider (e.g., google).",
    )

    benchmark_parser.add_argument(
        "--telemetry-token",
        default=env("LLMDBENCH_TELEMETRY_TOKEN"),
        help="Manual OIDC token or API key for telemetry auth.",
    )

    benchmark_parser.add_argument(
        "--cluster-config",
        "--cc",
        default=None,
        metavar="FILE",
        help="Path to a YAML file with cluster-specific overrides (e.g. storageClassName, "
        "serviceAccount, runAsUser). Values are deep-merged on top of the scenario, so only "
        "the fields that differ per cluster need to be set. This file is not committed to the "
        "repo -- each user maintains their own. See docs/openshift-setup.md for examples.",
    )

    benchmark_parser.add_argument(
        "--set",
        dest="set_overrides",
        action="append",
        metavar="KEY=VALUE",
        help="Scenario override(s) as [stack:]dotted.key=value, comma-separated "
        "and repeatable (env: LLMDBENCH_SET). Deep-merged on top of the scenario, "
        "so a variant that only differs in a few fields needs no separate YAML "
        "file. Prefix with a stack name or an fnmatch glob to scope the override "
        "in a multi-stack scenario; unprefixed applies to every stack. "
        "Precedence: scenario < --cluster-config < --set < DoE setup.treatments "
        "< dedicated flags (-m/-t/--gateway-class/--monitoring/--wva). "
        "Example: --set 'kustomize.acceleratorBackend=gpu/sglang' "
        "--set 'llama-31-8b:decode.replicas=4'. "
        "NOTE: `--set` always overrides the SCENARIO. On `run`/`experiment`, "
        "-o/--overrides is a separate flag that overrides the workload profile.",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        title="Commands",
        description="Available commands:",
    )

    plan.add_subcommands(subparsers, parents=[benchmark_parser])
    standup.add_subcommands(subparsers, parents=[benchmark_parser])
    update_interface.add_subcommands(subparsers, parents=[benchmark_parser])
    smoketest_interface.add_subcommands(subparsers, parents=[benchmark_parser])
    teardown.add_subcommands(subparsers, parents=[benchmark_parser])
    run.add_subcommands(subparsers, parents=[benchmark_parser])
    experiment_interface.add_subcommands(subparsers, parents=[benchmark_parser])
    results.add_subcommands(subparsers, parents=[])
    return parser


def cli() -> None:
    """Parse arguments, set up workspace and logging, and dispatch the subcommand."""

    parser = build_parser()
    args = parser.parse_args()

    # Merge env vars for boolean flags (store_true can't use default=)
    if hasattr(args, "dry_run") and not args.dry_run:
        args.dry_run = env_bool("LLMDBENCH_DRY_RUN")
    if hasattr(args, "verbose") and not args.verbose:
        args.verbose = env_bool("LLMDBENCH_VERBOSE")
    if hasattr(args, "telemetry_enabled") and not args.telemetry_enabled:
        args.telemetry_enabled = env_bool("LLMDBENCH_TELEMETRY_ENABLED")
    if hasattr(args, "non_admin") and not args.non_admin:
        args.non_admin = env_bool("LLMDBENCH_NON_ADMIN")
    if hasattr(args, "monitoring") and args.monitoring is None:
        args.monitoring = env_bool("LLMDBENCH_MONITORING") or None
    if hasattr(args, "prism") and args.prism is None:
        args.prism = env_bool("LLMDBENCH_PRISM") or None
    if getattr(args, "compress", None) is None:
        args.compress = env_bool("LLMDBENCH_COMPRESS", default=True)
    if not getattr(args, "compress_level", None):
        # env_int bypasses the parser's own range check, so clamp rather than let an
        # out-of-range level silently leave the whole run uncompressed.
        args.compress_level = min(
            19,
            max(1, env_int("LLMDBENCH_COMPRESS_LEVEL", default=DEFAULT_COMPRESS_LEVEL)),
        )
    if hasattr(args, "deep") and not args.deep:
        args.deep = env_bool("LLMDBENCH_DEEP_CLEAN")
    if hasattr(args, "skip") and not args.skip:
        args.skip = env_bool("LLMDBENCH_SKIP")
    if hasattr(args, "debug") and not args.debug:
        args.debug = env_bool("LLMDBENCH_DEBUG")
    _merge_env_on_off_flag(args, "wva", "LLMDBENCH_WVA", "--no-wva")
    _merge_env_on_off_flag(
        args,
        "epp_keda_saturation",
        "LLMDBENCH_EPP_KEDA_SATURATION",
        "--no-epp-keda-saturation",
    )
    args.quiet_plan = _resolve_quiet_plan(args)
    if not args.specification_file:
        parser.error(
            "the following arguments are required: --specification_file/--spec"
        )

    # Results command is handled separately
    if args.command == Command.RESULTS.value:
        temp_dir = Path(tempfile.gettempdir()) / "llmdbenchmark" / "logs"
        temp_dir.mkdir(parents=True, exist_ok=True)
        logger = get_logger(temp_dir, config.verbose, __name__)
        results.execute(args, logger)
        return

    # Convert relative/~ paths to absolute
    args.base_dir = get_absolute_path(args.base_dir)

    # Resolve --spec (bare name / category/name / full path)
    raw_spec = args.specification_file
    try:
        args.specification_file = resolve_specification_file(
            raw_spec,
            base_dir=args.base_dir,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

    # Each invocation gets its own timestamped sub-directory inside the workspace.
    # Priority: --workspace CLI / LLMDBENCH_WORKSPACE env > scenario workDir
    #           > auto-generated temp dir.
    # workDir is the YAML equivalent of LLMDBENCH_CONTROL_WORK_DIR from the
    # old bash scenarios.
    if args.workspace:
        overall_workspace = Path(args.workspace)
    else:
        try:
            # Anchor the search for .result_store to the user's current directory, purely like Git.
            # We explicitly decouple this from args.base_dir which is used for template resolution.
            store_root = StoreManager.find_store_root(".", silent=True)
        except Exception:
            store_root = None

        if store_root:
            overall_workspace = store_root / "workspaces"
        elif scenario_work_dir := _extract_workspace_from_scenario(
            args.specification_file, args.base_dir
        ):
            overall_workspace = Path(scenario_work_dir).expanduser()
        else:
            overall_workspace = Path(tempfile.mkdtemp(prefix="workspace_llmdbench_"))
    overall_workspace = create_workspace(overall_workspace)
    absolute_overall_workspace_path = get_absolute_path(overall_workspace)

    current_workspace = create_sub_dir_workload(absolute_overall_workspace_path)
    absolute_workspace_path = get_absolute_path(current_workspace)

    absolute_workspace_log_dir = create_sub_dir_workload(
        absolute_workspace_path, "logs"
    )

    absolute_workspace_plan_dir = create_sub_dir_workload(
        absolute_workspace_path, "plan"
    )

    setup_workspace(
        workspace_path=absolute_workspace_path,
        plan_dir=absolute_workspace_plan_dir,
        log_dir=absolute_workspace_log_dir,
        verbose=args.verbose,
        dry_run=args.dry_run,
        quiet_plan=args.quiet_plan,
    )

    logger = get_logger(config.log_dir, config.verbose, __name__)

    if str(args.specification_file) != str(raw_spec):
        logger.log_info(
            f"Specification resolved: {raw_spec} to {args.specification_file}"
        )

    logger.log_info(
        f'Using Package: "{__package_name__}:{__version__}" found at {__package_home__}'
    )

    _log_env_overrides(logger, args)

    logger.log_info(
        f'Created Workspace: "{absolute_overall_workspace_path}"',
        emoji="✅",
    )

    logger.log_info(
        f'Created {__package_name__} instance in workspace: "{absolute_workspace_path}"',
        emoji="✅",
    )

    logger.line_break()

    # Telemetry Hook
    config.telemetry_enabled = args.telemetry_enabled
    config.telemetry_provider = args.telemetry_provider
    config.telemetry_endpoint = args.telemetry_endpoint
    config.telemetry_auth_provider = args.telemetry_auth_provider
    config.telemetry_token = args.telemetry_token

    if config.telemetry_enabled:
        init_telemetry(logger=logger)

    if telemetry := get_telemetry():
        telemetry_data = {
            "user": getpass.getuser(),
            "time": int(time.time() * 1000),
            "command": args.command,
            "config": {
                "specification_file": str(args.specification_file),
                "workspace": str(config.workspace),
                "dry_run": config.dry_run,
                "verbose": config.verbose,
            },
            "environment": {
                "LLMDBENCH_BASE_DIR": str(args.base_dir),
            },
        }
        telemetry.push(telemetry_data)

    _prepare_overrides(args, logger)

    dispatch_cli(args, logger)


def _prepare_overrides(args, logger):
    """Resolve --set, the reused standup flags and --cluster-config into args."""
    # The env var stands in for --set, so it is stored and reused like one.
    if not getattr(args, "set_overrides", None) and env("LLMDBENCH_SET"):
        args.set_overrides = [env("LLMDBENCH_SET")]

    # Before the cluster-config file is read: reuse may supply its path.
    if args.command == Command.UPDATE.value:
        if not reuse_invocation(args, _reuse_cmd(args, logger), logger):
            sys.exit(1)

    # Load --cluster-config file into args so dispatch_cli can pass it through
    args.cluster_config_overrides = _load_cluster_config(
        getattr(args, "cluster_config", None), logger
    )

    # Parse --set into per-stack-selector buckets, with the
    # --cluster-config file folded in underneath the global bucket so the
    # whole precedence chain lives in one structure.
    args.setup_overrides_by_stack = _build_setup_overrides_by_stack(args, logger)


def _reuse_cmd(args, logger):
    """CommandExecutor for reading the stored flags, before any context exists."""
    return CommandExecutor(
        work_dir=config.workspace,
        dry_run=False,
        verbose=config.verbose,
        logger=logger,
        kubeconfig=getattr(args, "kubeconfig", None),
    )


def _deep_merge_dicts(base: dict, override: dict) -> dict:
    """Recursively merge two dicts; override values win. Same logic as RenderPlans.deep_merge."""
    from copy import deepcopy

    result = deepcopy(base)
    for key, value in override.items():
        if value is None:
            continue
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge_dicts(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _no_pvc_standup_overrides(args) -> dict:
    """Synthetic global overrides for ``standup``/``update`` ``--no-pvc``.

    Redirects model-weight storage away from PVCs pre-render, so step 04
    and every template do the right thing with no special-casing: the
    modelservice chart fetches weights at runtime (hf://) and the
    standalone deployment omits its model-cache PVC volume (the template
    already gates that volume on standalone.mountModelVolume).

    Deploy-time only: run --no-pvc deploys no serving pods, so redirecting
    model storage there would be pure noise. update re-renders the serving
    pods, so it needs the same redirect -- without it the pods would mount a
    PVC that --no-pvc never created. An explicit user --set of the same path
    wins (merge-order contract at the call site).
    """
    if getattr(args, "command", "") not in (
        Command.STANDUP.value,
        Command.UPDATE.value,
    ):
        return {}
    if not getattr(args, "no_pvc", False):
        return {}
    # hf is currently the only PVC-free modelservice protocol in practice
    # (13_ms-values.yaml.j2 renders anything != 'hf' as pvc://), so forcing
    # it unconditionally is safe. If s3/oci rendering lands later, make
    # this conditional on the resolved protocol instead of clobbering it.
    return {
        "modelservice": {"uriProtocol": "hf"},
        "standalone": {"mountModelVolume": False},
        "vllmCommon": {"cacheMountPath": ""},
    }


def _non_admin_overrides(args) -> dict:
    """Synthetic global overrides for ``--non-admin``.

    Router Prometheus auth needs cluster-scoped RBAC that a namespace-level
    user cannot create, so disable it. Applies to every command that renders
    plans (standup, run, experiment, update). An explicit user --set of the
    same path wins (merge-order contract at the call site).
    """
    if not getattr(args, "non_admin", False):
        return {}
    return {"router": {"monitoring": {"prometheus": {"auth": {"enabled": False}}}}}


def _build_setup_overrides_by_stack(args, logger) -> dict[str, dict]:
    """Combine ``--cluster-config`` and ``--set`` into selector buckets.

    Returns ``{selector: nested_overrides}``.  The ``--cluster-config`` file
    is folded into the global (``*``) bucket *underneath* any global
    ``--set`` pairs, so an explicit CLI value beats the file.  Exits with an
    error on a malformed ``--set`` expression -- silently dropping it would
    deploy a config the user did not ask for.
    """
    raw = getattr(args, "set_overrides", None) or env("LLMDBENCH_SET") or None

    try:
        by_selector, warnings = parse_cli_overrides(raw)
    except OverrideParseError as exc:
        logger.log_error(f"Invalid --set override: {exc}")
        sys.exit(1)

    for warning in warnings:
        logger.log_warning(warning)

    # `update` is scoped by what this invocation changes, not by what the
    # standup set or by the synthetic overrides added below.
    changed = getattr(args, "changed_set_overrides", None)
    if changed is not None:
        args.user_set_overrides_by_stack, _ = parse_cli_overrides(changed or None)

    # Scenario-wide, so global-only; an explicit --set of the same path wins.
    description_overrides = {}
    text = getattr(args, "run_description", None)
    if text:
        description_overrides["text"] = text
    keywords = getattr(args, "run_keywords", None)
    if keywords:
        description_overrides["keywords"] = [
            keyword.strip() for keyword in keywords.split(",") if keyword.strip()
        ]
    if description_overrides:
        by_selector[GLOBAL_SELECTOR] = _deep_merge_dicts(
            {"description": description_overrides},
            by_selector.get(GLOBAL_SELECTOR, {}),
        )

    # standup --no-pvc: model storage must not use a PVC. Synthetic global
    # override, same precedence contract as above (explicit --set wins).
    no_pvc_overrides = _no_pvc_standup_overrides(args)
    if no_pvc_overrides:
        logger.log_warning(
            "--no-pvc: forcing modelservice.uriProtocol=hf, "
            "standalone.mountModelVolume=false and "
            "vllmCommon.cacheMountPath='' -- serving pods fetch model "
            "weights from HuggingFace at startup (slower cold starts; "
            "results are comparable only to other hf-loading runs). An "
            "explicit --set of the same key overrides this."
        )
        by_selector[GLOBAL_SELECTOR] = _deep_merge_dicts(
            no_pvc_overrides,
            by_selector.get(GLOBAL_SELECTOR, {}),
        )

    # --non-admin: router Prometheus auth needs cluster-scoped RBAC.
    # Synthetic global override, same precedence contract (explicit --set wins).
    non_admin_overrides = _non_admin_overrides(args)
    if non_admin_overrides:
        logger.log_info(
            "--non-admin: setting router.monitoring.prometheus.auth.enabled=false. "
            "An explicit --set of the same key overrides this."
        )
        by_selector[GLOBAL_SELECTOR] = _deep_merge_dicts(
            non_admin_overrides,
            by_selector.get(GLOBAL_SELECTOR, {}),
        )

    cluster_overrides = getattr(args, "cluster_config_overrides", None)
    if cluster_overrides:
        by_selector[GLOBAL_SELECTOR] = _deep_merge_dicts(
            cluster_overrides, by_selector.get(GLOBAL_SELECTOR, {})
        )

    if raw:
        # Values, not just paths -- the log has to answer "overridden to
        # what?" on its own. The per-stack `old -> new` lines come later,
        # from RenderPlans, once the scenario has been merged.
        for selector, overrides in by_selector.items():
            scope = "all stacks" if selector == GLOBAL_SELECTOR else f"stack {selector}"
            for path, value in dotted_leaves(overrides):
                shown = REDACTED if is_secret_path(path) else repr(value)
                logger.log_info(
                    f"CLI scenario override ({scope}): {path}={shown}",
                    emoji="🔧",
                )

    return by_selector


def _load_cluster_config(path: str | None, logger) -> dict | None:
    """Load a user-supplied cluster-config YAML and return it as a dict.

    Returns None if no path was given. Exits with an error if the file
    cannot be read or parsed.
    """
    if not path:
        return None
    import yaml as _yaml

    cluster_config_path = Path(path).expanduser()
    if not cluster_config_path.exists():
        logger.log_error(f"--cluster-config file not found: {cluster_config_path}")
        sys.exit(1)
    try:
        with open(cluster_config_path, encoding="utf-8") as f:
            data = _yaml.safe_load(f)
        if not isinstance(data, dict):
            logger.log_error(
                f"--cluster-config file must be a YAML mapping: {cluster_config_path}"
            )
            sys.exit(1)
        logger.log_info(
            f"Loaded cluster config overrides from {cluster_config_path}", emoji="🔧"
        )
        return data
    except Exception as exc:
        logger.log_error(
            f"Failed to load --cluster-config {cluster_config_path}: {exc}"
        )
        sys.exit(1)


if __name__ == "__main__":
    cli()

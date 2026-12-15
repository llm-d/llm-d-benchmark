"""Shared Kubernetes helper functions used across standup- and run-phase steps.

Extracts common kubectl patterns (waiting, collecting, logging, cleanup)
into reusable functions to avoid duplication between steps.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from llmdbenchmark.utilities.podstate import PodState
from llmdbenchmark.utilities.podstate import CRASH_STATES as _CRASH_STATES

if TYPE_CHECKING:
    from llmdbenchmark.executor.context import ExecutionContext

# Container states that indicate a pod will never succeed. Re-exported from
# llmdbenchmark.utilities.podstate, which also splits them into the states a
# restart may clear (DEGRADED_STATES) and those it cannot (TERMINAL_STATES).
CRASH_STATES = _CRASH_STATES

DATA_ACCESS_LABEL = "role=llm-d-benchmark-data-access"

#: Holds the exit code of a finished harness. Under --no-pvc the pod keeps
#: sleeping after it, so its emptyDir stays reachable for collection.
HARNESS_DONE_SENTINEL = ".llmdbench_harness_done"
TASK_EXIT_MARKER = ".llmdbench_task_exit"
TASK_PID_MARKER = ".llmdbench_task_pid"

RUN_SUMMARY_SCRIPT = Path("llmdbenchmark/analysis/aggregate_eval_containers.py")

# Retry budget for locating the data-access pod. Deliberately generous relative
# to what it guards: ~14s of polling against a wave of results that cost hours of
# GPU time and cannot be regenerated once the harness pods are deleted.
DATA_ACCESS_LOOKUP_ATTEMPTS = 5
DATA_ACCESS_LOOKUP_DELAY_SECONDS = 3.0

#: How long a harness pod must have been finished before a run's step 01 treats
#: it as a leftover. A live run still reads its finished pods (crash check, log
#: capture) until it deletes them after collecting its results, which can take
#: many minutes; terminal pods hold no CPU or memory, so waiting is cheap.
LEFTOVER_MIN_IDLE_SECONDS = 3600


def _pod_crash_details(pod: dict) -> list[str]:
    """Return concrete crash details for containers in a pod.

    Thin wrapper over :attr:`PodState.crash_details`; kept as a module-level
    function because callers outside this module (the FMA validator) import it
    by name.
    """
    return PodState.from_api(pod).crash_details


# ---------------------------------------------------------------------------
# Pod discovery
# ---------------------------------------------------------------------------


def find_data_access_pod(
    cmd,
    namespace: str,
    attempts: int = DATA_ACCESS_LOOKUP_ATTEMPTS,
    delay: float = DATA_ACCESS_LOOKUP_DELAY_SECONDS,
    context: ExecutionContext | None = None,
) -> str | None:
    """Find the data-access pod by its well-known label.

    Returns the pod name, or ``None`` if not found after ``attempts`` tries.

    Retries because this lookup gates result collection, and a single failed
    API call here discards a whole run's results. ``check=False`` makes a
    transient failure (API server hiccup, DNS blip, the pod restarting because
    its container definition changed) indistinguishable from a genuinely absent
    pod, and the caller treats either as fatal -- so one unlucky second can
    throw away hours of GPU time whose output is sitting intact on the PVC.

    Observed on a 100-task agentic run (2026-08-12): two separate 30-task waves
    aborted collection this way, and every task directory was still recoverable
    afterwards with a plain ``kubectl cp``. Retrying costs a few seconds;
    not retrying costs the run.
    """
    for attempt in range(1, max(1, attempts) + 1):
        result = cmd.kube(
            "get",
            "pod",
            "-l",
            DATA_ACCESS_LABEL,
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.items[0].metadata.name}",
            check=False,
        )
        name = (result.stdout or "").strip()
        # An empty label match makes kubectl's jsonpath emit a multi-line
        # "array index out of bounds" diagnostic on stdout, so a non-empty
        # stdout is not proof of a pod name. Require a single bare token.
        if result.success and name and "\n" not in name and " " not in name:
            return name
        detail = (result.stderr or "").strip() or name or "no pod matched the label"
        if attempt < attempts:
            if context is not None:
                # Log per attempt rather than only at the end: on a slow apiserver
                # this is the only signal that collection is retrying rather than
                # hung, and the reason often differs between attempts.
                context.logger.log_warning(
                    f"Data-access pod lookup attempt {attempt}/{attempts} failed "
                    f"in {namespace} ({detail}); retrying in {delay}s"
                )
            time.sleep(delay)
        elif context is not None:
            context.logger.log_warning(
                f"Data-access pod lookup failed after {attempts} attempts in "
                f"{namespace} ({detail})"
            )
    # The caller reports the user-facing failure: it knows which treatment was
    # being collected and where the results still live on the PVC.
    return None


# ---------------------------------------------------------------------------
# Pod waiting
# ---------------------------------------------------------------------------


def wait_for_pods_deleted(
    cmd,
    selector: str,
    namespace: str,
    timeout: int,
    context: ExecutionContext,
) -> None:
    """Wait for all pods matching a label selector to be fully deleted.

    Uses ``kubectl wait pod --for=delete --selector=<selector>``.
    Errors are logged as warnings but not raised, so teardown continues
    even if the wait times out.
    """
    context.logger.log_info(
        f"Waiting for pods ({selector}) to be deleted in {namespace} "
        f"(timeout={timeout}s)..."
    )
    result = cmd.kube(
        "wait",
        "pod",
        "--for=delete",
        f"--selector={selector}",
        "--namespace",
        namespace,
        f"--timeout={timeout}s",
        check=False,
    )
    if not result.success and result.stderr.strip():
        context.logger.log_warning(
            f"Wait for pod deletion timed out or failed ({selector}): "
            f"{result.stderr.strip()}"
        )


def force_remove_finalizers_by_selector(
    cmd,
    selector: str,
    namespace: str,
    context: ExecutionContext,
) -> None:
    """Force-remove all finalizers from pods matching a label selector."""
    result = cmd.kube(
        "get",
        "pod",
        f"--selector={selector}",
        "--namespace",
        namespace,
        "-o",
        "name",
        "--ignore-not-found",
        check=False,
    )
    if not result.success or not result.stdout.strip():
        return
    for pod in result.stdout.strip().splitlines():
        context.logger.log_info(
            f"  Force-removing finalizers from stuck pod {pod}",
            emoji="🗑️",
        )
        cmd.kube(
            "patch",
            pod,
            "--namespace",
            namespace,
            "--type=merge",
            "-p",
            '{"metadata":{"finalizers":null}}',
            check=False,
        )
        context.logger.log_info(
            f"  Force-deleting stuck pod {pod}",
            emoji="🗑️",
        )
        cmd.kube(
            "delete",
            pod,
            "--namespace",
            namespace,
            "--grace-period=0",
            "--force",
            "--ignore-not-found=true",
            check=False,
        )


def _past(deadline: float | None) -> bool:
    """True once a ``time.monotonic()`` deadline, if any, has passed."""
    return deadline is not None and time.monotonic() >= deadline


def wait_for_pods_by_label(
    cmd,
    label: str,
    namespace: str,
    timeout: int,
    context: ExecutionContext,
) -> list[str]:
    """Wait for all pods carrying ``app=<label>``. See wait_for_pods_by_selector."""
    return wait_for_pods_by_selector(cmd, f"app={label}", namespace, timeout, context)


def wait_for_pods_by_selector(
    cmd,
    selector: str,
    namespace: str,
    timeout: int,
    context: ExecutionContext,
    helper_containers: tuple[str, ...] = (),
    deadline: float | None = None,
) -> list[str]:
    """Wait for pods matching ``selector`` to start and then complete.

    A failure in one of ``helper_containers`` is only a warning. ``timeout``
    counts poll sleeps only; ``deadline`` (a ``time.monotonic()`` value) also
    ends the wait on the wall clock.

    Uses the same two-phase approach as the original bash:

    1. ``kubectl wait --for=condition=Ready=True`` -- pods are running
    2. ``kubectl wait --for=condition=ready=False`` -- pods have finished

    Takes a full selector rather than a bare label value so concurrent
    treatments each wait on -- and are judged by -- only their own pods.

    Returns a list of error strings (empty on success).
    """
    errors: list[str] = []

    # POLL-based wait (replaces two-phase `kubectl wait`). A short-lived agentic
    # pod can reach Succeeded/Failed before/at `kubectl wait --for=Ready=True`
    # (which then hangs the full timeout: a terminal pod never becomes Ready nor
    # is deleted), and phase B errors NotFound when a finished pod is GC'd
    # between polls. Polling phases is immune: "arrived" = Running or terminal;
    # "done" = all terminal OR gone. --natan (via claude)
    import time as _time

    def _phases():
        r = cmd.kube(
            "get",
            "pods",
            "-l",
            selector,
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.items[*].status.phase}",
            check=False,
        )
        return r.stdout.split() if r.success else []

    context.logger.log_info(
        f"Waiting for pods (selector={selector}) to start (timeout={timeout}s)..."
    )
    ARRIVED = ("Running", "Succeeded", "Failed")
    TERMINAL = ("Succeeded", "Failed")
    waited = 0
    poll = 5
    arrived = False
    while waited < timeout and not _past(deadline):
        ph = _phases()
        if ph and all(p in ARRIVED for p in ph):
            arrived = True
            break
        _time.sleep(poll)
        waited += poll
    if not arrived:
        errors.append(
            f"Pods failed to reach Running/terminal within {timeout}s (phases={_phases()})"
        )
        return errors
    context.logger.log_info("All pods are running")
    context.logger.log_info(
        f"Waiting for pods (selector={selector}) to complete (timeout={timeout}s)..."
    )
    done = False
    while waited < timeout and not _past(deadline):
        ph = _phases()
        if not ph or all(p in TERMINAL for p in ph):
            done = True
            break
        _time.sleep(poll)
        waited += poll
    if not done:
        errors.append(f"Pods did not complete within {timeout}s (phases={_phases()})")
        return errors

    # Check for crash states
    check_result = cmd.kube(
        "get",
        "pods",
        "-l",
        selector,
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if check_result.success and check_result.stdout:
        try:
            pods = json.loads(check_result.stdout).get("items", [])
        except json.JSONDecodeError, AttributeError:
            pods = []
        crash_details = []
        for pod in pods:
            state = PodState.from_api(pod)
            crash_details.extend(state.crash_details_without(helper_containers))
            if helper_containers:
                for detail in state.crash_details:
                    if detail not in crash_details:
                        context.logger.log_warning(f"Helper container failed: {detail}")
        if crash_details:
            errors.append("Found pods in error state: " + "; ".join(crash_details))

    if not errors:
        context.logger.log_info("All pods completed successfully")

    return errors


def wait_for_harness_sentinels(
    cmd,
    pod_names: list[str],
    namespace: str,
    sentinel_path: str,
    timeout: int,
    context: ExecutionContext,
    container: str | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Wait for --no-pvc harness pods to write their completion sentinel.

    ``deadline``: as in :func:`wait_for_pods_by_selector`.

    Under ``--no-pvc`` the harness command ends with
    ``echo $? > <sentinel>; sleep infinity`` so the pod stays Running and
    its emptyDir remains reachable for collection. Pod phase therefore
    cannot signal completion; the sentinel file does. A pod that reaches a
    terminal phase before writing the sentinel crashed -- its emptyDir is
    already gone, so fail it fast instead of burning the whole timeout.

    Returns a list of error strings (empty when every pod's harness
    finished with exit code 0).
    """
    import time as _time

    errors: list[str] = []
    poll = 5
    waited = 0
    # pod -> None (pending) | "<exit code>" | "terminal:<phase>"
    status: dict[str, str | None] = {name: None for name in pod_names}

    context.logger.log_info(
        f"Waiting for {len(pod_names)} pod(s) to write {sentinel_path} "
        f"(timeout={timeout}s)..."
    )
    while any(v is None for v in status.values()):
        for pod in [p for p, v in status.items() if v is None]:
            result = cmd.kube(
                "exec",
                pod,
                *(("-c", container) if container else ()),
                "--",
                "cat",
                sentinel_path,
                namespace=namespace,
                check=False,
            )
            if result.success and result.stdout.strip():
                status[pod] = result.stdout.strip().splitlines()[0]
                continue
            phase_result = cmd.kube(
                "get",
                "pod",
                pod,
                "--namespace",
                namespace,
                "-o",
                "jsonpath={.status.phase}",
                check=False,
            )
            phase = phase_result.stdout.strip() if phase_result.success else ""
            if phase in ("Succeeded", "Failed"):
                status[pod] = f"terminal:{phase}"
        if (
            all(v is not None for v in status.values())
            or waited >= timeout
            or _past(deadline)
        ):
            break
        _time.sleep(poll)
        waited += poll

    for pod, state in status.items():
        if state is None:
            errors.append(
                f"Pod '{pod}' did not write {sentinel_path} within {timeout}s"
            )
        elif state.startswith("terminal:"):
            errors.append(
                f"Pod '{pod}' reached phase {state.split(':', 1)[1]} before "
                f"writing {sentinel_path} -- the harness container exited "
                f"unexpectedly and its emptyDir results are lost"
            )
        elif state != "0":
            errors.append(f"Pod '{pod}' harness exited with code {state}")

    if not errors:
        context.logger.log_info("All pods wrote their completion sentinel")
    return errors


def wait_for_pod(
    cmd,
    pod_name: str,
    namespace: str,
    timeout: int,
    context: ExecutionContext,
    poll_interval: int = 15,
) -> str:
    """Wait for a single pod to reach a terminal phase via polling.

    This is the per-pod polling fallback used by step_07 when pods
    are tracked individually (e.g. when step_06 populated
    ``context.deployed_pod_names``).

    Returns:
        ``'Succeeded'``, ``'Failed'``, or an error description string.
    """
    start = time.time()

    while True:
        elapsed = time.time() - start
        if elapsed > timeout:
            return f"Timed out after {timeout}s"

        result = cmd.kube(
            "get",
            "pod",
            pod_name,
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.status.phase}:{.status.containerStatuses[0].state}",
            check=False,
        )

        if result.dry_run:
            return "Succeeded"  # Command logged, skip polling

        if not result.success:
            # Pod may not exist yet
            time.sleep(poll_interval)
            continue

        output = result.stdout.strip()
        parts = output.split(":", 1)
        phase = parts[0] if parts else ""

        if phase == "Succeeded":
            context.logger.log_info(
                f"Pod '{pod_name}' completed successfully ({int(elapsed)}s)"
            )
            return "Succeeded"

        if phase == "Failed":
            exit_result = cmd.kube(
                "get",
                "pod",
                pod_name,
                "--namespace",
                namespace,
                "-o",
                "jsonpath={.status.containerStatuses[0].state.terminated.exitCode}",
                check=False,
            )
            exit_code = exit_result.stdout.strip() if exit_result.success else "?"
            context.logger.log_error(
                f"Pod '{pod_name}' failed (exit_code={exit_code}, {int(elapsed)}s)"
            )
            return "Failed"

        # Check for crash states via container status
        container_result = cmd.kube(
            "get",
            "pod",
            pod_name,
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.status.containerStatuses[0].state.waiting.reason}",
            check=False,
        )
        if container_result.success and container_result.stdout.strip():
            reason = container_result.stdout.strip()
            if reason in CRASH_STATES:
                context.logger.log_error(
                    f"Pod '{pod_name}' in terminal state: {reason}"
                )
                return f"Terminal state: {reason}"

        remaining = int(timeout - elapsed)
        context.logger.log_info(
            f"Pod '{pod_name}': {phase} ({int(elapsed)}s elapsed, "
            f"{remaining}s remaining)"
        )
        time.sleep(poll_interval)


# ---------------------------------------------------------------------------
# Result collection
# ---------------------------------------------------------------------------


def collect_pod_results(
    cmd,
    data_pod: str,
    namespace: str,
    remote_prefix: str,
    experiment_id: str,
    parallel_idx: int,
    local_results_dir: Path,
    context: ExecutionContext,
) -> tuple[Path, bool, str]:
    """Copy results for a single parallel pod instance from the PVC.

    Each pod stores results in ``<remote_prefix>/<experiment_id>_<idx>``.
    Results are copied to ``<local_results_dir>/<experiment_id>_<idx>``.

    Returns:
        ``(local_path, success, error_msg)`` tuple.
    """
    pod_suffix = f"{experiment_id}_{parallel_idx}"
    remote_path = f"{data_pod}:{remote_prefix}/{pod_suffix}"
    local_path = local_results_dir / pod_suffix
    local_path.mkdir(parents=True, exist_ok=True)

    # oc cp does not support --retries; kubectl cp does (v1.23+). Skip flag for oc.
    cp_args = ["cp"]
    if not cmd.openshift:
        cp_args.append("--retries=5")
    cp_args.extend([remote_path, str(local_path)])

    cp_result = cmd.kube(
        *cp_args,
        namespace=namespace,
        check=False,
    )

    if not cp_result.success:
        return (
            local_path,
            False,
            (f"Failed to copy results for {pod_suffix}: {cp_result.stderr[:200]}"),
        )

    file_count = sum(1 for f in local_path.rglob("*") if f.is_file())
    if file_count > 0:
        context.logger.log_info(f"Collected {file_count} file(s) for {pod_suffix}")
    else:
        context.logger.log_warning(
            f"No files collected for {pod_suffix} (directory may be empty)"
        )

    return local_path, True, ""


def sync_analysis_dir(
    local_path: Path,
    analysis_dir: Path,
    experiment_suffix: str,
) -> None:
    """Sync the ``analysis/`` sub-directory from results to a dedicated dir.

    Removes the ``analysis/`` dir from the results directory after syncing,
    matching the bash ``rsync + rm`` pattern.
    """
    analysis_src = local_path / "analysis"
    if not analysis_src.is_dir():
        return

    pod_analysis_dir = analysis_dir / experiment_suffix
    pod_analysis_dir.mkdir(parents=True, exist_ok=True)
    for item in analysis_src.iterdir():
        dest = pod_analysis_dir / item.name
        if item.is_file():
            shutil.copy2(str(item), str(dest))
        elif item.is_dir():
            shutil.copytree(str(item), str(dest), dirs_exist_ok=True)
    # Remove analysis from results dir (matches bash rsync + rm)
    shutil.rmtree(str(analysis_src), ignore_errors=True)


# ---------------------------------------------------------------------------
# Pod cleanup
# ---------------------------------------------------------------------------


def delete_pods_by_names(
    cmd,
    pod_names: list[str],
    namespace: str,
    context: ExecutionContext,
) -> None:
    """Delete pods by individual name."""
    for pod_name in pod_names:
        result = cmd.kube(
            "delete",
            "pod",
            pod_name,
            "--namespace",
            namespace,
            "--ignore-not-found",
            check=False,
        )
        if result.success:
            context.logger.log_info(f"Deleted pod '{pod_name}'")
        else:
            context.logger.log_warning(
                f"Could not delete pod '{pod_name}': {result.stderr}"
            )


def _timestamp(value: str | None) -> float | None:
    """Epoch seconds of a Kubernetes RFC 3339 timestamp, None if unparsable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def pod_finished_at(pod: dict) -> float | None:
    """When a terminal pod finished: its last container termination.

    Falls back to the latest condition transition (a pod evicted before its
    containers ran has no termination record), then to its creation time.
    """
    status = pod.get("status") or {}
    statuses = (status.get("containerStatuses") or []) + (
        status.get("initContainerStatuses") or []
    )
    for candidates in (
        [
            ((s.get("state") or {}).get("terminated") or {}).get("finishedAt")
            for s in statuses
        ],
        [c.get("lastTransitionTime") for c in status.get("conditions") or []],
        [(pod.get("metadata") or {}).get("creationTimestamp")],
    ):
        stamps = [t for t in map(_timestamp, candidates) if t is not None]
        if stamps:
            return max(stamps)
    return None


def split_leftover_pods(
    pods: list[dict], now: float, min_idle: float = LEFTOVER_MIN_IDLE_SECONDS
) -> tuple[list[str], list[dict]]:
    """Split harness pods into leftovers safe to delete and pods to leave alone.

    A leftover is a pod that finished (Succeeded/Failed) at least *min_idle*
    seconds ago: no live run still reads it. Everything else may belong to a
    run in progress -- another user's, a CI job's -- and is returned untouched,
    including Running pods, which only their own run can tell from an orphan.
    """
    leftovers: list[str] = []
    others: list[dict] = []
    for pod in pods:
        phase = (pod.get("status") or {}).get("phase", "")
        finished = pod_finished_at(pod) if phase in ("Succeeded", "Failed") else None
        if finished is not None and now - finished >= min_idle:
            leftovers.append((pod.get("metadata") or {}).get("name", ""))
        else:
            others.append(pod)
    return [name for name in leftovers if name], others


def delete_pods_by_selector(
    cmd,
    selector: str,
    namespace: str,
    context: ExecutionContext,
) -> None:
    """Delete all pods matching a label selector."""
    result = cmd.kube(
        "delete",
        "pod",
        "-l",
        selector,
        "--namespace",
        namespace,
        "--ignore-not-found",
        check=False,
    )
    if result.success:
        context.logger.log_info("Harness pods deleted")
    else:
        context.logger.log_warning(f"Pod cleanup warning: {result.stderr}")


# ---------------------------------------------------------------------------
# Log capture
# ---------------------------------------------------------------------------


def capture_pod_logs(
    cmd,
    pod_names: list[str],
    namespace: str,
    log_dir: Path,
    context: ExecutionContext,
    extra_containers: tuple[str, ...] = (),
) -> None:
    """Capture logs from individual harness pods."""
    log_dir.mkdir(parents=True, exist_ok=True)
    for pod_name in pod_names:
        result = cmd.kube(
            "logs",
            pod_name,
            "--namespace",
            namespace,
            check=False,
        )
        if result.success and result.stdout:
            log_file = log_dir / f"{pod_name}.log"
            log_file.write_text(result.stdout, encoding="utf-8")
            context.logger.log_info(f"Captured logs for pod '{pod_name}'")
        else:
            context.logger.log_warning(f"Could not capture logs for pod '{pod_name}'")
        for container in extra_containers:
            result = cmd.kube(
                "logs",
                pod_name,
                "-c",
                container,
                "--namespace",
                namespace,
                check=False,
            )
            if result.success and result.stdout:
                (log_dir / f"{pod_name}-{container}.log").write_text(
                    result.stdout, encoding="utf-8"
                )


def capture_label_logs(
    cmd,
    namespace: str,
    label: str,
    dest: Path,
    label_name: str,
    context: ExecutionContext,
    since: str | None = None,
) -> None:
    """Capture aggregated logs for all pods matching *label* in *namespace*.

    ``since`` (RFC 3339) keeps only lines logged from then on.
    """
    result = cmd.kube(
        "logs",
        *((f"--since-time={since}",) if since else ()),
        "--tail=-1",
        "--prefix=true",
        "--all-containers=true",
        "-l",
        label,
        "--namespace",
        namespace,
        check=False,
    )
    if result.success and result.stdout.strip():
        dest.write_text(result.stdout, encoding="utf-8")
        context.logger.log_info(f"Captured {label_name} logs \u2192 {dest.name}")
    else:
        # Write an empty file so the user knows we tried
        dest.write_text("", encoding="utf-8")
        context.logger.log_info(f"No {label_name} pods found (label={label})")


def capture_infrastructure_logs(
    cmd,
    namespace: str,
    log_dir: Path,
    model_label: str | None,
    results_dir: Path,
    context: ExecutionContext,
    serving_since: str | None = None,
) -> None:
    """Capture pod status snapshot and infrastructure logs.

    ``serving_since`` (RFC 3339) scopes the model-serving logs to the run; EPP
    and IGW logs stay whole, since process_epp_logs.py reads their startup lines.

    Captures:
    - Pod status (``kubectl get pods -o wide``) \u2192 ``pod_status.txt``
    - Model-serving logs (``llm-d.ai/model=<label>``) \u2192 ``modelserving_pods.log``
    - EPP logs (``llm-d-router-{standalone,gateway}=<label>-router-epp``,
      whichever matches the deployed mode) \u2192 ``epp_pods.log``
    - IGW logs (``app.kubernetes.io/component=inference-gateway``) \u2192 ``igw_pods.log``
    """
    log_dir.mkdir(parents=True, exist_ok=True)

    # Pod status snapshot
    context.logger.log_info(f"Capturing pod status in namespace '{namespace}'...")
    status_result = cmd.kube(
        "get",
        "pods",
        "-o",
        "wide",
        "--namespace",
        namespace,
        check=False,
    )
    if status_result.success and status_result.stdout:
        status_file = log_dir / "pod_status.txt"
        status_file.write_text(status_result.stdout, encoding="utf-8")
        context.logger.log_info(f"Pod status captured to {status_file.name}")

    # Infrastructure logs (require model label)
    if model_label:
        capture_label_logs(
            cmd,
            namespace,
            f"llm-d.ai/model={model_label}",
            log_dir / "modelserving_pods.log",
            "model-serving",
            context,
            since=serving_since,
        )
        # The llm-d-router chart migration renamed the EPP chart and
        # dropped the legacy `inferencepool=<release>-epp` label. The new
        # llm-d-router-{standalone,gateway}-dev charts apply only the
        # mode-specific selector on the Pod template
        # (`charts/router/templates/_helpers.tpl::selectorLabels`); the
        # common `app.kubernetes.io/*` labels are on the Deployment, not
        # the Pod, so `kubectl logs -l ...` can't use them. We don't have
        # the gateway.className in this code path, so try both -- exactly
        # one will match and the other writes an empty log.
        _epp_log_path = log_dir / "epp_pods.log"
        for _mode in ("llm-d-router-gateway", "llm-d-router-standalone"):
            capture_label_logs(
                cmd,
                namespace,
                f"{_mode}={model_label}-router-epp",
                _epp_log_path,
                "EPP",
                context,
            )
            if _epp_log_path.exists() and _epp_log_path.stat().st_size > 0:
                break

    # IGW logs (no model label needed)
    capture_label_logs(
        cmd,
        namespace,
        "app.kubernetes.io/component=inference-gateway",
        log_dir / "igw_pods.log",
        "IGW",
        context,
    )

    # Process EPP logs if present
    epp_log = log_dir / "epp_pods.log"
    if epp_log.exists() and epp_log.stat().st_size > 0:
        try:
            import subprocess

            script = (
                Path(__file__).resolve().parents[1]
                / ".."
                / "workload"
                / "harnesses"
                / "process_epp_logs.py"
            )
            if not script.exists():
                # Try installed location
                import shutil

                script_str = shutil.which("process_epp_logs.py")
                if script_str:
                    script = Path(script_str)
            if script.exists():
                context.logger.log_info("Processing EPP logs...")
                # The script resolves <dir>/logs/epp_pods.log; results_dir does
                # not always contain logs/, so it would silently exit 0.
                epp_target = log_dir.parent if log_dir.name == "logs" else results_dir
                result = subprocess.run(
                    ["python3", str(script), str(epp_target)],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if result.returncode == 0:
                    context.logger.log_info("EPP log processing complete")
                else:
                    # Summarise from the tail: a traceback's exception is on the
                    # last line, the head is just the frame list.
                    detail = (result.stderr or result.stdout or "").strip()
                    summary = detail.splitlines()[-1] if detail else "(no output)"
                    context.logger.log_warning(
                        f"EPP log processing failed (non-fatal, rc="
                        f"{result.returncode}): {summary[:300]}"
                    )
                    if detail:
                        context.logger.log_debug(
                            f"EPP log processing stderr:\n{detail}"
                        )
        except Exception as e:
            context.logger.log_warning(
                f"EPP log processing failed (non-fatal): {type(e).__name__}: {e}"
            )


# Helm statuses a helmfile apply cannot recover from: the release record
# makes the diff see no changes, so the apply no-ops. ``failed`` is what a
# mid-install error leaves behind; ``uninstalling`` and ``pending-*`` come
# from interrupted operations.
WEDGED_HELM_STATES = frozenset(
    {
        "uninstalling",
        "pending-install",
        "pending-upgrade",
        "pending-rollback",
        "failed",
    }
)


def clear_wedged_release(
    cmd, namespace: str, release_name: str, logger
) -> tuple[bool, str | None]:
    """Drop the newest record of a Helm release stuck in a state a re-apply
    cannot recover from.

    The record makes ``helmfile apply`` see the release as present, so
    the apply no-ops and objects a failed install left out are never
    retried. Removing only the newest record leaves the previous
    revision the latest, so the next apply is a real upgrade from it.
    Returns whether a record was removed, and the record itself so the
    caller can put it back when the apply that follows fails before
    writing a new one. Best-effort: failures are logged and left to the
    apply below to surface.
    """
    status = cmd.helm(
        "status",
        release_name,
        "--namespace",
        namespace,
        "-o",
        "json",
        check=False,
    )
    if not status.success:
        # a missing release is the common, healthy case
        if "not found" not in (status.stderr or "").lower():
            logger.log_warning(
                f'Could not check Helm release "{release_name}" in '
                f"{namespace}: {status.stderr}"
            )
        return False, None

    try:
        info = json.loads(status.stdout)
    except ValueError, AttributeError:
        return False, None
    if not isinstance(info, dict):
        return False, None

    state = (info.get("info", {}) or {}).get("status", "")
    if state not in WEDGED_HELM_STATES:
        return False, None

    revision = info.get("version") or 0
    record = None
    # an interrupted uninstall may have removed any subset of the objects;
    # no record left behind can be trusted
    if state == "uninstalling" or not revision:
        delete_args = (
            "delete",
            "secret",
            "-l",
            f"owner=helm,name={release_name}",
            "--ignore-not-found=true",
        )
        message = "clearing its release record(s) so the install can proceed."
    else:
        record_name = f"sh.helm.release.v1.{release_name}.v{revision}"
        fetched = cmd.kube(
            "get", "secret", record_name, "-o", "yaml", namespace=namespace, check=False
        )
        if fetched.success and fetched.stdout.strip():
            record = fetched.stdout
        delete_args = (
            "delete",
            "secret",
            record_name,
            "--ignore-not-found=true",
        )
        message = "dropping its newest release record so the install can proceed."
    logger.log_warning(
        f'Helm release "{release_name}" is stuck in state "{state}"; {message}'
    )
    cleared = cmd.kube(*delete_args, namespace=namespace, check=False)
    if not cleared.success:
        logger.log_warning(
            f'Could not clear release "{release_name}" in {namespace}: {cleared.stderr}'
        )
        return False, None
    return True, record


def restore_release_record(
    cmd, namespace: str, release_name: str, record: str, logger
) -> None:
    """Recreate a release record removed for a retry whose apply failed.

    Without the record the next standup sees the previous revision as
    deployed and the partly applied upgrade leaves no trace. Uses
    ``create`` so the payload does not land in a last-applied annotation,
    and a record helm already wrote back reads as the desired end state.
    """
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as tmp:
        tmp.write(record)
        record_path = tmp.name
    try:
        restored = cmd.kube(
            "create", "-f", record_path, namespace=namespace, check=False
        )
    finally:
        Path(record_path).unlink(missing_ok=True)
    if restored.success or "already exists" in (restored.stderr or "").lower():
        logger.log_warning(
            f"Apply failed; restored the failed release record of "
            f'"{release_name}" in {namespace} so the next standup can '
            "detect it"
        )
    else:
        logger.log_warning(
            f'Could not restore the release record of "{release_name}" '
            f"in {namespace}: {restored.stderr}"
        )


def list_helm_releases(cmd, namespace: str, statuses: list[str]) -> list[dict] | None:
    """Helm releases in *namespace* with one of *statuses*, or None when unknown.

    Status flags are named one by one because ``--all`` is not in both helm
    v3 and v4.
    """
    result = cmd.helm(
        "list",
        "--namespace",
        namespace,
        *[f"--{status}" for status in statuses],
        "-o",
        "json",
        check=False,
    )
    if not result.success:
        return None
    try:
        releases = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    return releases if isinstance(releases, list) else None


def wait_for_epp(cmd, namespace: str, model_id_label: str, timeout: int):
    """Wait for a stack's EPP pod, whichever router chart label it carries.

    The label depends on ``router.inferencePool.create``, so both are probed.
    Returns the wait result, or None when no EPP pod is expected.
    """
    release_epp = f"{model_id_label}-router-epp"
    chosen_label = f"llm-d-router-gateway={release_epp}"
    for candidate_key in ("llm-d-router-gateway", "llm-d-router-standalone"):
        probe_label = f"{candidate_key}={release_epp}"
        probe = cmd.kube(
            "get",
            "pods",
            "-l",
            probe_label,
            "--namespace",
            namespace,
            "-o",
            "jsonpath={.items[*].metadata.name}",
            check=False,
        )
        if probe.success and probe.stdout.strip():
            chosen_label = probe_label
            break

    result = cmd.wait_for_pods(
        label=chosen_label,
        namespace=namespace,
        timeout=timeout,
        poll_interval=10,
        description="inference pool",
    )
    if not result.success:
        stderr_lower = result.stderr.lower()
        if (
            "no matching resources found" in stderr_lower
            or "no pods found" in stderr_lower
        ):
            return None
    return result

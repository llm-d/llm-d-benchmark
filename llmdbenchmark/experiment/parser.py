"""Parse DoE experiment YAML files into structured data.

Experiment files follow Design of Experiments (DoE) methodology with two
runtime sections:

- ``setup`` -- infrastructure treatments (consumed by the experiment
  orchestrator).  Each setup treatment triggers a
  standup to run to teardown cycle.
- ``treatments`` -- workload treatments (consumed by step_04 render_profiles).
  Multiple run treatments execute against a single stood-up stack.

The ``setup`` section is optional.  When absent, the experiment file
behaves identically to the existing ``--experiments`` run-only flow.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)


@dataclass
class SetupTreatment:
    """A single setup treatment -- infrastructure config overrides for deep_merge."""

    name: str
    overrides: dict[str, Any] = field(default_factory=dict)


@dataclass
class TreatmentGroup:
    """Workload treatments that run concurrently against one stack."""

    name: str
    treatments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_concurrent(self) -> bool:
        return len(self.treatments) > 1


@dataclass
class ExperimentPlan:
    """Parsed experiment definition following DoE structure."""

    name: str
    harness: str | None
    profile: str | None
    dataset_url: str | None
    setup_treatments: list[SetupTreatment]
    run_treatments_count: int
    experiment_file: Path
    has_setup_phase: bool
    repeats: int = 1

    @property
    def total_matrix(self) -> int:
        """Total number of runs: setup treatments × run treatments × repeats."""
        setup_count = max(len(self.setup_treatments), 1)
        return setup_count * max(self.run_treatments_count, 1) * self.repeats


#: Placeholder standing in for a literal ``.`` inside a single key segment,
#: so path splitting does not treat it as a separator. Written by the CLI's
#: quoted-segment handling and unwound by :func:`restore_dots`.
DOT_SENTINEL = "_PROTECTDOT_"


def restore_dots(text: str) -> str:
    """Turn :data:`DOT_SENTINEL` back into literal dots."""
    return text.replace(DOT_SENTINEL, ".")


def dotted_to_nested(flat: dict[str, Any]) -> dict[str, Any]:
    """Convert a flat dict with dotted keys to a nested dict.

    Raises ``ValueError`` if dotted keys conflict (e.g. ``a.b: 1`` and
    ``a.b.c: 2`` where ``a.b`` would need to be both a scalar and a dict).

    A segment may carry a literal dot in its name (Kubernetes annotations
    such as ``k8s.v1.cni.cncf.io/networks``). The CLI protects those by
    swapping the dots for :data:`DOT_SENTINEL` before the path is split;
    every segment is restored here, so a dotted key works in a parent
    position as well as at the leaf.

    Mapping values are copied, so a later dotted key that extends one
    (``a.b: {c: 1}`` then ``a.b.d: 2``) never writes into *flat*'s own data.
    Setup ``constants`` are shared by every treatment and rely on this.

    Example::

        >>> dotted_to_nested({"a.b.c": 1, "a.b.d": 2, "x": 3})
        {"a": {"b": {"c": 1, "d": 2}}, "x": 3}
    """
    nested: dict[str, Any] = {}
    for dotted_key, value in flat.items():
        parts = [restore_dots(part) for part in dotted_key.split(".")]
        target = nested
        for part in parts[:-1]:
            existing = target.get(part)
            if existing is not None and not isinstance(existing, dict):
                raise ValueError(
                    f"Key conflict: '{restore_dots(dotted_key)}' requires "
                    f"'{part}' to be a dict, but it was already set to "
                    f"{existing!r}"
                )
            target = target.setdefault(part, {})
        leaf = parts[-1]
        existing_leaf = target.get(leaf)
        if isinstance(existing_leaf, dict) and not isinstance(value, dict):
            raise ValueError(
                f"Key conflict: '{restore_dots(dotted_key)}' would overwrite "
                f"a nested dict with scalar value {value!r}"
            )
        target[leaf] = copy.deepcopy(value) if isinstance(value, dict) else value
    return nested


def _parse_setup_treatments(setup_data: dict) -> list[SetupTreatment]:
    """Parse the ``setup`` section into a list of SetupTreatment objects.

    Merges ``setup.constants`` into every treatment's overrides before
    treatment-specific values.  Converts dotted keys to nested dicts.
    """
    constants: dict[str, Any] = {}
    raw_constants = setup_data.get("constants")
    if isinstance(raw_constants, dict):
        constants = dict(raw_constants)

    raw_treatments = setup_data.get("treatments", [])
    if not isinstance(raw_treatments, list):
        return []

    treatments: list[SetupTreatment] = []
    for i, item in enumerate(raw_treatments):
        if not isinstance(item, dict):
            logger.warning(
                "setup.treatments[%d] is %s, expected dict -- skipping",
                i,
                type(item).__name__,
            )
            continue

        # Constants first, then treatment-specific overrides
        flat_overrides = dict(constants)
        flat_overrides.update({k: v for k, v in item.items() if k != "name"})

        treatments.append(
            SetupTreatment(
                name=item.get("name", f"setup-{i}"),
                overrides=dotted_to_nested(flat_overrides),
            )
        )

    return treatments


def _count_run_treatments(exp_data: dict) -> int:
    """Count the number of run treatments in the experiment file."""
    # A ``groups`` block takes precedence over ``treatments`` (as in step_05).
    groups = exp_data.get("groups")
    if isinstance(groups, list):
        return sum(
            len(g["treatments"])
            for g in groups
            if isinstance(g, dict) and isinstance(g.get("treatments"), list)
        )
    raw = exp_data.get("treatments")
    if raw is None:
        raw = exp_data.get("run", [])
    if isinstance(raw, list):
        return len(raw)
    return 0


def read_reset_caches(experiments_file: str | Path | None) -> bool:
    """Read the top-level ``reset_caches`` flag from an experiment YAML.

    Returns False when the file is unset, missing, unreadable, not a mapping,
    or lacks the key -- the feature is strictly opt-in and never blocks a run
    on a parse problem here. Consumed by the ``run``/``experiment`` CLI paths
    to populate ``ExecutionContext.reset_caches``.
    """
    if not experiments_file:
        return False
    path = Path(experiments_file)
    if not path.exists():
        return False
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except OSError, yaml.YAMLError:
        return False
    if not isinstance(data, dict):
        return False
    return bool(data.get("reset_caches", False))


# Defaults for the run-loop control knobs (no retry, do-not-abort, no gating).
RUN_CONTROL_DEFAULTS = {
    "treatment_max_attempts": 1,
    "treatment_stop_on_error": False,
    "reset_caches_required": False,
    "validate_failures": False,
    "max_parallel_treatments": 1,
    "repeats": 1,
}

#: Each treatment is several pods, so past a handful the endpoint is saturated
#: by scheduling noise rather than by the load shapes under study.
MAX_PARALLEL_TREATMENTS_CAP = 8


def read_run_controls(experiments_file: str | Path | None) -> dict:
    """Read the top-level run-loop control keys from an experiment YAML.

    Returns a dict keyed as in ``RUN_CONTROL_DEFAULTS``. Fail-open: any
    unreadable/non-mapping file or absent/unparsable key falls back to the
    default, so a parse problem here never blocks a run.
    """
    controls = dict(RUN_CONTROL_DEFAULTS)
    if not experiments_file:
        return controls
    path = Path(experiments_file)
    if not path.exists():
        return controls
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except OSError, yaml.YAMLError:
        return controls
    if not isinstance(data, dict):
        return controls

    for key in ("treatment_max_attempts", "repeats"):
        if key in data:
            try:
                controls[key] = max(1, int(data[key]))
            except TypeError, ValueError:
                pass
    if "treatment_stop_on_error" in data:
        controls["treatment_stop_on_error"] = bool(data["treatment_stop_on_error"])
    if "reset_caches_required" in data:
        controls["reset_caches_required"] = bool(data["reset_caches_required"])
    if "validate_failures" in data:
        controls["validate_failures"] = bool(data["validate_failures"])
    if "max_parallel_treatments" in data:
        try:
            controls["max_parallel_treatments"] = max(
                1,
                min(MAX_PARALLEL_TREATMENTS_CAP, int(data["max_parallel_treatments"])),
            )
        except TypeError, ValueError:
            pass
    return controls


def read_treatment_groups(
    experiments_file: str | Path | None,
) -> list[TreatmentGroup]:
    """Read the top-level ``groups`` block from an experiment YAML.

    Returns ``[]`` when there is no ``groups`` key, so callers fall back to one
    group per treatment.

    Unlike the other readers here, a *present but malformed* block raises:
    silently degrading it to sequential would report a combined run that never
    happened.
    """
    if not experiments_file:
        return []
    path = Path(experiments_file)
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except OSError, yaml.YAMLError:
        return []
    if not isinstance(data, dict) or "groups" not in data:
        return []

    raw_groups = data["groups"]
    if not isinstance(raw_groups, list) or not raw_groups:
        raise ValueError(
            f"{path}: 'groups' must be a non-empty list of "
            f"{{name, treatments}} mappings, got "
            f"{type(raw_groups).__name__}"
        )

    constants: dict[str, Any] = {}
    raw_constants = data.get("constants")
    if isinstance(raw_constants, dict):
        constants = dict(raw_constants)

    groups: list[TreatmentGroup] = []
    seen_treatments: dict[str, str] = {}
    for i, raw_group in enumerate(raw_groups):
        if not isinstance(raw_group, dict):
            raise ValueError(
                f"{path}: groups[{i}] must be a mapping with 'name' and "
                f"'treatments', got {type(raw_group).__name__}"
            )
        group_name = str(raw_group.get("name") or f"group-{i}")
        raw_items = raw_group.get("treatments")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError(
                f"{path}: group '{group_name}' must carry a non-empty 'treatments' list"
            )

        treatments: list[dict[str, Any]] = []
        for j, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise ValueError(
                    f"{path}: group '{group_name}' treatments[{j}] must be a "
                    f"mapping, got {type(item).__name__}"
                )
            name = str(item.get("name") or f"{group_name}-{j}")
            if name in seen_treatments:
                raise ValueError(
                    f"{path}: treatment '{name}' appears in both group "
                    f"'{seen_treatments[name]}' and group '{group_name}'; a "
                    f"treatment renders one profile and one pod label, so it "
                    f"cannot belong to two groups"
                )
            if "harness" in item:
                raise ValueError(
                    f"{path}: treatment '{name}' sets 'harness'; the harness is "
                    f"resolved once per run (use -l/--harness or "
                    f"experiment.harness). Concurrent treatments share one harness."
                )
            seen_treatments[name] = group_name

            flat = dict(constants)
            flat.update({k: v for k, v in item.items() if k != "name"})
            treatment: dict[str, Any] = {
                "name": name,
                "group": group_name,
                "overrides": {k: v for k, v in flat.items() if k != "profile"},
            }
            if flat.get("profile"):
                treatment["profile"] = str(flat["profile"])
            treatments.append(treatment)

        groups.append(TreatmentGroup(name=group_name, treatments=treatments))

    return groups


def groups_from_treatments(treatments: list[dict[str, Any]]) -> list[TreatmentGroup]:
    """Wrap a flat treatment list as one single-member group each."""
    return [
        TreatmentGroup(name=t.get("name", f"treatment-{i}"), treatments=[t])
        for i, t in enumerate(treatments)
    ]


def parse_experiment(path: Path) -> ExperimentPlan:
    """Parse an experiment YAML file into an ExperimentPlan."""
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Experiment file not found: {path}")

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not isinstance(data, dict):
        raise ValueError(
            f"Experiment file must be a YAML mapping, got {type(data).__name__}"
        )

    experiment_meta = data.get("experiment", {})
    if not isinstance(experiment_meta, dict):
        experiment_meta = {}

    name = experiment_meta.get("name", path.stem)
    harness = experiment_meta.get("harness")
    profile = experiment_meta.get("profile")
    dataset_url = experiment_meta.get("datasetUrl")

    setup_data = data.get("setup")
    setup_treatments: list[SetupTreatment] = []
    has_setup = False

    if isinstance(setup_data, dict) and "treatments" in setup_data:
        setup_treatments = _parse_setup_treatments(setup_data)
        has_setup = len(setup_treatments) > 0

    run_count = _count_run_treatments(data)

    return ExperimentPlan(
        name=name,
        harness=harness,
        profile=profile,
        dataset_url=dataset_url,
        setup_treatments=setup_treatments,
        run_treatments_count=run_count,
        experiment_file=path,
        has_setup_phase=has_setup,
        repeats=read_run_controls(path)["repeats"],
    )

"""Harness-agnostic load and token-shape sweep generation.

``generate_sweep()`` maps caller-supplied levels onto the profile selected
by a recommendation and returns run-treatment overrides that
``llmdbenchmark run --experiments`` already understands. It reads local
profile templates only: no Kubernetes client, no CLI, and no mutation of
the source profile.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from llmdbenchmark.agent.facts import (
    MAX_SWEEP_TREATMENTS,
    Diagnostic,
    LoadSweep,
    RecommendationOutput,
    SweepConfig,
    SweepFactor,
    SweepOutput,
)
from llmdbenchmark.utilities.profile_renderer import apply_overrides

# llmdbenchmark/agent/sweep.py -> parents[2] = repository root.
_DEFAULT_BASE_DIR = Path(__file__).resolve().parents[2]

# ``llmdbench.ai/treatment`` keeps the first 56 characters of the treatment
# name (step_07_deploy_harness.py:_treatment_label_value, 6-char suffix).
_MAX_TREATMENT_NAME = 56

_MISSING = object()

_INFERENCE_PERF_API_TYPES = {"completion", "chat"}
_INFERENCE_PERF_RATE_TYPES = {"constant", "poisson"}
_INFERENCE_PERF_DIST_TYPES = {"random", "synthetic"}
_SHARED_PREFIX_KEYS = {
    "num_groups",
    "num_prompts_per_group",
    "system_prompt_len",
    "question_len",
    "output_len",
    "seed",
    "enable_multi_turn_chat",
}
_GUIDELLM_RATE_KINDS = {"constant", "poisson", "async"}
_GUIDELLM_DATA_KEYS = {
    "kind",
    "prompt_tokens",
    "prompt_tokens_stdev",
    "prompt_tokens_min",
    "prompt_tokens_max",
    "output_tokens",
    "output_tokens_stdev",
    "output_tokens_min",
    "output_tokens_max",
}


class _SweepError(Exception):
    """Internal signal that generation must stop and return diagnostics."""

    def __init__(self, code: str, message: str, subject: str):
        self.diagnostic = Diagnostic(
            severity="error", code=code, message=message, subject=subject
        )
        super().__init__(message)


@dataclass(frozen=True)
class _Axis:
    factor: SweepFactor
    prefix: str
    build: Callable[[int | float], dict[str, Any]]


def _sweep_id(recommendation: RecommendationOutput, sweep: SweepConfig) -> str:
    payload = {
        "recommendation_id": recommendation.recommendation_id,
        "harness": recommendation.selected.harness,
        "workload_profile": recommendation.selected.workload_profile,
        "sweep": sweep.model_dump(mode="json"),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"sweep-{digest[:12]}"


def _format_level(value: int | float) -> str:
    """Kubernetes-safe token for one level.

    ``format(value, "f")`` rounds to six decimals, so distinct rates can
    collapse to the same name. ``repr`` is the shortest round-trip form,
    so ordinary rates stay readable and distinct values stay distinct.
    Ordinary values stay unchanged: ``1`` -> ``1``, ``0.5`` -> ``0p5``.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        text = str(value)
    else:
        text = repr(value)
    return text.replace("+", "").replace(".", "p").replace("-", "m")


def _validated_sweep(sweep: SweepConfig) -> SweepConfig:
    """Re-check a sweep after construction.

    ``validate_assignment`` does not see in-place edits such as
    ``levels.extend(...)`` or ``levels.append(-1)``. Rebuild from a dump so
    the caller's object is left unchanged.
    """
    return SweepConfig.model_validate(sweep.model_dump())


def _treatment_name(raw: str) -> str:
    if len(raw) <= _MAX_TREATMENT_NAME and re.fullmatch(r"[a-z0-9-]+", raw):
        return raw
    digest = hashlib.sha256(raw.encode()).hexdigest()[:8]
    keep = _MAX_TREATMENT_NAME - 1 - len(digest)
    trimmed = raw[:keep].strip("-") or "sweep"
    return f"{trimmed}-{digest}"


def _is_positive_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _mapping(value: Any, code: str, message: str, subject: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _SweepError(code, message, subject)
    return value


def _read_profile(
    base_dir: Path, harness: str, profile_name: str
) -> tuple[str, dict[str, Any]]:
    if (
        not profile_name
        or profile_name in {".", ".."}
        or Path(profile_name).name != profile_name
        or "/" in profile_name
        or "\\" in profile_name
    ):
        raise _SweepError(
            "invalid_workload_profile",
            f"Workload profile {profile_name!r} is not a plain file name.",
            profile_name,
        )
    profiles_dir = (base_dir / "workload" / "profiles" / harness).resolve()
    candidates = [profiles_dir / profile_name, profiles_dir / f"{profile_name}.in"]
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        raise _SweepError(
            "invalid_workload_profile",
            f"Workload profile {profile_name!r} was not found under {profiles_dir}.",
            profile_name,
        )
    resolved = path.resolve()
    if profiles_dir not in resolved.parents and resolved != profiles_dir:
        raise _SweepError(
            "invalid_workload_profile",
            f"Workload profile {profile_name!r} resolves outside {profiles_dir}.",
            profile_name,
        )
    try:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except (OSError, yaml.YAMLError) as exc:
        raise _SweepError(
            "invalid_workload_profile",
            f"Workload profile {profile_name!r} could not be read: {exc}",
            profile_name,
        ) from exc
    if not isinstance(data, dict):
        raise _SweepError(
            "invalid_workload_profile",
            f"Workload profile {profile_name!r} is not a YAML mapping.",
            profile_name,
        )
    return text, data


def _lookup(data: Any, dotted: str) -> Any:
    current = data
    for part in dotted.split("."):
        if isinstance(current, dict):
            if part not in current:
                return _MISSING
            current = current[part]
            continue
        if isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return _MISSING
            if index < 0 or index >= len(current):
                return _MISSING
            current = current[index]
            continue
        return _MISSING
    return current


def _contains_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return "REPLACE_ENV_" in value
    if isinstance(value, dict):
        return any(_contains_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_placeholder(item) for item in value)
    return False


def _require_inference_perf(profile: dict[str, Any]) -> None:
    api = profile.get("api")
    api_type = api.get("type") if isinstance(api, dict) else None
    if api_type not in _INFERENCE_PERF_API_TYPES:
        raise _SweepError(
            "unsupported_data_profile",
            f"inference-perf sweeps require api.type completion or chat, got {api_type!r}.",
            "api.type",
        )


def _inference_perf_load(
    profile: dict[str, Any], sweep: LoadSweep, diagnostics: list[Diagnostic]
) -> _Axis:
    _require_inference_perf(profile)
    load = _mapping(
        profile.get("load"),
        "unsupported_load_profile",
        "inference-perf profile is missing a load mapping.",
        "load",
    )
    load_type = load.get("type", "constant")
    stages = load.get("stages")
    if not isinstance(stages, list) or not stages:
        raise _SweepError(
            "unsupported_load_profile",
            "inference-perf load.stages must be a non-empty list.",
            "load.stages",
        )
    if load.get("sweep") is not None:
        raise _SweepError(
            "unsupported_load_profile",
            "Profile already sets load.sweep; refusing to override an automatic sweep.",
            "load.sweep",
        )

    first = stages[0]
    if not isinstance(first, dict):
        raise _SweepError(
            "unsupported_load_profile",
            "inference-perf load.stages[0] must be a mapping.",
            "load.stages",
        )

    if sweep.kind == "request_rate":
        if load_type not in _INFERENCE_PERF_RATE_TYPES:
            raise _SweepError(
                "unsupported_load_profile",
                f"request_rate sweeps require load.type constant or poisson, got {load_type!r}.",
                "load.type",
            )
        rates: list[float] = []
        for index, stage in enumerate(stages):
            if not isinstance(stage, dict):
                raise _SweepError(
                    "unsupported_load_profile",
                    f"load.stages[{index}] must be a mapping.",
                    "load.stages",
                )
            if not _is_positive_number(stage.get("rate")) or not _is_positive_int(
                stage.get("duration")
            ):
                raise _SweepError(
                    "unsupported_load_profile",
                    f"load.stages[{index}] must set a numeric rate and an integer duration.",
                    f"load.stages.{index}",
                )
            rates.append(float(stage["rate"]))

        def build(level: int | float) -> dict[str, Any]:
            stage = copy.deepcopy(first)
            stage["rate"] = level
            return {"load.stages": [stage]}

        factor = SweepFactor(
            name="request_rate",
            key="load.stages",
            unit="requests/s",
            levels=list(sweep.levels),
        )
        prefix = "rate"
    else:
        if load_type != "concurrent":
            raise _SweepError(
                "unsupported_load_profile",
                f"concurrency sweeps require load.type concurrent, got {load_type!r}.",
                "load.type",
            )
        for index, stage in enumerate(stages):
            if not isinstance(stage, dict):
                raise _SweepError(
                    "unsupported_load_profile",
                    f"load.stages[{index}] must be a mapping.",
                    "load.stages",
                )
            if not _is_positive_int(
                stage.get("concurrency_level")
            ) or not _is_positive_int(stage.get("num_requests")):
                raise _SweepError(
                    "unsupported_load_profile",
                    f"load.stages[{index}] must set concurrency_level and num_requests.",
                    f"load.stages.{index}",
                )
        base_concurrency = first["concurrency_level"]
        base_requests = first["num_requests"]

        def build(level: int | float) -> dict[str, Any]:
            stage = copy.deepcopy(first)
            stage["concurrency_level"] = int(level)
            stage["num_requests"] = math.ceil(
                base_requests * int(level) / base_concurrency
            )
            return {"load.stages": [stage]}

        factor = SweepFactor(
            name="concurrency",
            key="load.stages",
            unit="requests",
            levels=list(sweep.levels),
        )
        prefix = "conc"

    num_workers = load.get("num_workers")
    if _is_positive_int(num_workers):
        # inference-perf v0.7.1 splits a stage across workers in
        # LoadGenerator._set_worker_concurrency(). A pinned num_workers is a
        # configured setting, not evidence of the load the harness can reach.
        diagnostics.append(
            Diagnostic(
                severity="warning",
                code="fixed_worker_capacity",
                message=(
                    f"Profile pins load.num_workers={num_workers}. That is a "
                    "configured worker count, not a measured harness capacity; "
                    "the requested load level may not be reached."
                ),
                subject="load.num_workers",
            )
        )

    return _Axis(factor=factor, prefix=prefix, build=build)


def _fixed_distribution(original: Any, value: int) -> dict[str, Any]:
    if not isinstance(original, dict):
        raise _SweepError(
            "unsupported_data_profile",
            "Token-shape sweeps require an existing distribution mapping.",
            "data",
        )
    fixed: dict[str, Any] = {
        "type": "fixed",
        "min": value,
        "max": value,
        "mean": value,
        "std_dev": 0,
    }
    if "total_count" in original:
        fixed["total_count"] = original["total_count"]
    return fixed


def _inference_perf_tokens(
    profile: dict[str, Any], side: Literal["input", "output"], levels: list[int]
) -> _Axis:
    _require_inference_perf(profile)
    data = _mapping(
        profile.get("data"),
        "unsupported_data_profile",
        "inference-perf profile is missing a data mapping.",
        "data",
    )
    data_type = data.get("type")
    name: Literal["input_tokens", "output_tokens"] = (
        "input_tokens" if side == "input" else "output_tokens"
    )
    prefix = "in" if side == "input" else "out"

    if data_type in _INFERENCE_PERF_DIST_TYPES:
        if data.get("trace") is not None or data.get("multimodal") is not None:
            raise _SweepError(
                "unsupported_data_profile",
                "Token-shape sweeps are not supported when data.trace or data.multimodal is set.",
                "data",
            )
        field = "input_distribution" if side == "input" else "output_distribution"
        key = f"data.{field}"
        if not isinstance(data.get(field), dict):
            raise _SweepError(
                "unsupported_data_profile",
                f"{key} must be a mapping for a {data_type} token-shape sweep.",
                key,
            )

        def build(level: int | float) -> dict[str, Any]:
            return {key: _fixed_distribution(data[field], int(level))}

    elif data_type == "shared_prefix":
        shared = data.get("shared_prefix")
        if not isinstance(shared, dict):
            raise _SweepError(
                "unsupported_data_profile",
                "shared_prefix token-shape sweeps require data.shared_prefix.",
                "data.shared_prefix",
            )
        extra = set(shared) - _SHARED_PREFIX_KEYS
        if extra:
            raise _SweepError(
                "unsupported_data_profile",
                "shared_prefix token-shape sweeps only support the base length "
                f"fields; found {sorted(extra)}.",
                "data.shared_prefix",
            )
        if shared.get("enable_multi_turn_chat") is True:
            raise _SweepError(
                "unsupported_data_profile",
                "shared_prefix token-shape sweeps do not support multi-turn chat.",
                "data.shared_prefix.enable_multi_turn_chat",
            )
        field = "question_len" if side == "input" else "output_len"
        key = f"data.shared_prefix.{field}"
        if field not in shared:
            raise _SweepError(
                "override_key_not_found",
                f"{key} is not present in the selected profile.",
                key,
            )

        def build(level: int | float) -> dict[str, Any]:
            return {key: int(level)}

    else:
        raise _SweepError(
            "unsupported_data_profile",
            f"Token-shape sweeps require data.type random, synthetic, or "
            f"shared_prefix, got {data_type!r}.",
            "data.type",
        )

    return _Axis(
        factor=SweepFactor(name=name, key=key, unit="tokens", levels=list(levels)),
        prefix=prefix,
        build=build,
    )


def _guidellm_spec(profile: dict[str, Any]) -> dict[str, Any]:
    if "benchmarks" in profile:
        raise _SweepError(
            "unsupported_load_profile",
            "guidellm profiles with a top-level benchmarks list override spec "
            "per treatment and cannot be swept.",
            "benchmarks",
        )
    return _mapping(
        profile.get("spec"),
        "invalid_workload_profile",
        "guidellm profile is missing a spec mapping.",
        "spec",
    )


def _guidellm_load(
    profile: dict[str, Any], sweep: LoadSweep, diagnostics: list[Diagnostic]
) -> _Axis:
    spec = _guidellm_spec(profile)
    guidellm_profile = _mapping(
        spec.get("profile"),
        "unsupported_load_profile",
        "guidellm spec.profile must be a mapping.",
        "spec.profile",
    )
    kind = guidellm_profile.get("kind")
    if sweep.kind == "request_rate":
        if kind not in _GUIDELLM_RATE_KINDS:
            raise _SweepError(
                "unsupported_load_profile",
                f"request_rate sweeps require spec.profile.kind constant, poisson, "
                f"or async, got {kind!r}.",
                "spec.profile.kind",
            )
        if "rate" not in guidellm_profile:
            raise _SweepError(
                "override_key_not_found",
                "spec.profile.rate is not present in the selected profile.",
                "spec.profile.rate",
            )
        if "max_concurrency" in guidellm_profile:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    code="fixed_worker_capacity",
                    message=(
                        "spec.profile.max_concurrency is set in the profile. "
                        "That configured limit is not a measured harness "
                        "capacity; the requested request rate may not be reached."
                    ),
                    subject="spec.profile.max_concurrency",
                )
            )

        def build(level: int | float) -> dict[str, Any]:
            return {"spec.profile.rate": level}

        return _Axis(
            factor=SweepFactor(
                name="request_rate",
                key="spec.profile.rate",
                unit="requests/s",
                levels=list(sweep.levels),
            ),
            prefix="rate",
            build=build,
        )

    if kind != "concurrent":
        raise _SweepError(
            "unsupported_load_profile",
            f"concurrency sweeps require spec.profile.kind concurrent, got {kind!r}.",
            "spec.profile.kind",
        )
    if "streams" not in guidellm_profile:
        raise _SweepError(
            "override_key_not_found",
            "spec.profile.streams is not present in the selected profile.",
            "spec.profile.streams",
        )

    def build(level: int | float) -> dict[str, Any]:
        return {"spec.profile.streams": int(level)}

    return _Axis(
        factor=SweepFactor(
            name="concurrency",
            key="spec.profile.streams",
            unit="requests",
            levels=list(sweep.levels),
        ),
        prefix="conc",
        build=build,
    )


def _guidellm_tokens(
    profile: dict[str, Any], side: Literal["input", "output"], levels: list[int]
) -> _Axis:
    spec = _guidellm_spec(profile)
    data = spec.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise _SweepError(
            "unsupported_data_profile",
            "guidellm token-shape sweeps require exactly one spec.data entry.",
            "spec.data",
        )
    entry = data[0]
    if entry.get("kind") != "synthetic_text":
        raise _SweepError(
            "unsupported_data_profile",
            f"guidellm token-shape sweeps require synthetic_text, got {entry.get('kind')!r}.",
            "spec.data.0.kind",
        )
    extra = set(entry) - _GUIDELLM_DATA_KEYS
    if extra:
        raise _SweepError(
            "unsupported_data_profile",
            "guidellm token-shape sweeps only support single-turn synthetic_text; "
            f"found {sorted(extra)}.",
            "spec.data.0",
        )
    field = "prompt_tokens" if side == "input" else "output_tokens"
    key = f"spec.data.0.{field}"
    if field not in entry:
        raise _SweepError(
            "override_key_not_found",
            f"{key} is not present in the selected profile.",
            key,
        )

    def build(level: int | float) -> dict[str, Any]:
        value = int(level)
        overrides: dict[str, Any] = {key: value}
        for suffix, replacement in (("_min", value), ("_max", value), ("_stdev", None)):
            sibling = f"spec.data.0.{field}{suffix}"
            if f"{field}{suffix}" in entry:
                overrides[sibling] = replacement
        return overrides

    name: Literal["input_tokens", "output_tokens"] = (
        "input_tokens" if side == "input" else "output_tokens"
    )
    return _Axis(
        factor=SweepFactor(name=name, key=key, unit="tokens", levels=list(levels)),
        prefix="in" if side == "input" else "out",
        build=build,
    )


_MAPPERS: dict[
    str,
    tuple[
        Callable[[dict[str, Any], LoadSweep, list[Diagnostic]], _Axis],
        Callable[[dict[str, Any], Literal["input", "output"], list[int]], _Axis],
    ],
] = {
    "inference-perf": (_inference_perf_load, _inference_perf_tokens),
    "guidellm": (_guidellm_load, _guidellm_tokens),
}


def _expand(axes: list[_Axis]) -> list[dict[str, Any]]:
    treatments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for combo in itertools.product(*(axis.factor.levels for axis in axes)):
        parts: list[str] = []
        overrides: dict[str, Any] = {}
        for axis, value in zip(axes, combo, strict=True):
            parts.append(f"{axis.prefix}{_format_level(value)}")
            overrides.update(copy.deepcopy(axis.build(value)))
        name = _treatment_name("-".join(parts))
        if name in seen:
            raise _SweepError(
                "override_not_applied",
                f"Treatment name {name!r} is not unique after label truncation.",
                name,
            )
        seen.add(name)
        treatments.append({"name": name, **overrides})
    return treatments


def _verify(
    text: str, profile: dict[str, Any], treatments: list[dict[str, Any]]
) -> None:
    for treatment in treatments:
        overrides = {key: value for key, value in treatment.items() if key != "name"}
        for key, value in overrides.items():
            if _lookup(profile, key) is _MISSING:
                raise _SweepError(
                    "override_key_not_found",
                    f"Override {key!r} is not present in the selected profile.",
                    key,
                )
            if _contains_placeholder(value):
                raise _SweepError(
                    "override_not_applied",
                    f"Override {key!r} still contains a REPLACE_ENV_ placeholder.",
                    key,
                )
        rendered, unmatched = apply_overrides(text, overrides)
        if unmatched:
            raise _SweepError(
                "override_not_applied",
                f"Overrides {unmatched} did not apply to the selected profile.",
                unmatched[0],
            )
        try:
            applied = yaml.safe_load(rendered)
        except yaml.YAMLError as exc:
            raise _SweepError(
                "override_not_applied",
                f"Applied profile could not be parsed: {exc}",
                treatment["name"],
            ) from exc
        if not isinstance(applied, dict):
            raise _SweepError(
                "override_not_applied",
                "Applied profile is not a YAML mapping.",
                treatment["name"],
            )
        for key, value in overrides.items():
            if _lookup(applied, key) != value:
                raise _SweepError(
                    "override_not_applied",
                    f"Override {key!r} did not land on the rendered profile.",
                    key,
                )


def require_usable_sweep(
    sweep: SweepOutput, recommendation: RecommendationOutput
) -> None:
    """Raise ``ValueError`` unless ``sweep`` can be attached to ``recommendation``."""
    if any(item.severity == "error" for item in sweep.diagnostics):
        raise ValueError("cannot use a sweep with error diagnostics")
    if not sweep.treatments:
        raise ValueError("cannot use a sweep without treatments")
    if sweep.recommendation_id != recommendation.recommendation_id:
        raise ValueError("sweep was generated for another recommendation")
    # Fallback can keep the same recommendation ID while selecting a
    # different profile, so the ID alone is not enough.
    if sweep.harness != recommendation.selected.harness:
        raise ValueError("sweep harness does not match the recommendation")
    if sweep.workload_profile != recommendation.selected.workload_profile:
        raise ValueError("sweep workload profile does not match the recommendation")


def generate_sweep(
    recommendation: RecommendationOutput,
    sweep: SweepConfig,
    *,
    base_dir: Path | None = None,
) -> SweepOutput:
    """Map a harness-agnostic sweep onto the selected workload profile."""
    sweep = _validated_sweep(sweep)
    selected = recommendation.selected
    sweep_id = _sweep_id(recommendation, sweep)
    diagnostics: list[Diagnostic] = []

    def failed(diagnostic: Diagnostic) -> SweepOutput:
        return SweepOutput(
            sweep_id=sweep_id,
            recommendation_id=recommendation.recommendation_id,
            harness=selected.harness,
            workload_profile=selected.workload_profile,
            factors=[],
            treatments=[],
            diagnostics=[*diagnostics, diagnostic],
        )

    try:
        if any(item.severity == "error" for item in recommendation.diagnostics):
            raise _SweepError(
                "invalid_recommendation",
                "Recommendation has error diagnostics; sweep generation requires a "
                "usable selection.",
                recommendation.recommendation_id,
            )
        mapper = _MAPPERS.get(selected.harness)
        if mapper is None:
            raise _SweepError(
                "unsupported_harness",
                f"Harness {selected.harness!r} does not support sweep generation.",
                selected.harness,
            )
        text, profile = _read_profile(
            base_dir or _DEFAULT_BASE_DIR, selected.harness, selected.workload_profile
        )
        load_fn, tokens_fn = mapper
        axes: list[_Axis] = []
        if sweep.load is not None:
            axes.append(load_fn(profile, sweep.load, diagnostics))
        if sweep.token_shape is not None:
            if sweep.token_shape.input_tokens is not None:
                axes.append(
                    tokens_fn(profile, "input", list(sweep.token_shape.input_tokens))
                )
            if sweep.token_shape.output_tokens is not None:
                axes.append(
                    tokens_fn(profile, "output", list(sweep.token_shape.output_tokens))
                )
        treatment_count = math.prod(len(axis.factor.levels) for axis in axes)
        if treatment_count > MAX_SWEEP_TREATMENTS:
            raise ValueError(
                f"sweep would generate {treatment_count} treatments, above the "
                f"{MAX_SWEEP_TREATMENTS} limit"
            )
        treatments = _expand(axes)
        _verify(text, profile, treatments)
    except _SweepError as exc:
        return failed(exc.diagnostic)

    return SweepOutput(
        sweep_id=sweep_id,
        recommendation_id=recommendation.recommendation_id,
        harness=selected.harness,
        workload_profile=selected.workload_profile,
        factors=[axis.factor for axis in axes],
        treatments=treatments,
        diagnostics=diagnostics,
    )

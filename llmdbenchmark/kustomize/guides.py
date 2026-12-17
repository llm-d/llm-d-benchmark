"""Helpers for identifying llm-d guides by their kustomize ``guideName``."""

from pathlib import Path

FMA_GUIDE_NAME = "fast-model-actuation"

# Sub-guides whose directory basename is a mode name rather than the Kubernetes
# release/label/service prefix (``llm-d.ai/guide`` and ``<name>-epp``).
_GUIDE_LABEL_OVERRIDES: dict[str, str] = {
    "pd-disaggregation/sidecar": "pd-disaggregation",
    "pd-disaggregation/coord": "pd-disaggregation-coordinator",
}


def guide_basename(guide_name: str) -> str:
    """Return the last path segment of a ``guideName``.

    Guides may be nested under ``guides/`` (``multimodal-serving/aggregation``,
    ``fast-model-actuation/fast-model-actuation-keda``). The basename is the
    guide's ``GUIDE_NAME``: its Helm release, ``llm-d.ai/guide`` label and
    ``<name>-epp`` Service.
    """
    return guide_name.rstrip("/").split("/")[-1]


def guide_label_name(guide_name: str) -> str:
    """Return the Kubernetes guide label / Helm release / EPP service prefix.

    Most guides match :func:`guide_basename`, but mode sub-directories such as
    ``pd-disaggregation/sidecar`` keep ``pd-disaggregation`` as their Helm
    release name, ``llm-d.ai/guide`` label, and ``<name>-epp`` Service.
    """
    normalized = (guide_name or "").strip("/")
    return _GUIDE_LABEL_OVERRIDES.get(normalized, guide_basename(normalized))


def is_pd_disaggregation_guide(guide_name: str) -> bool:
    """True for P/D disaggregation guides (top-level, sidecar, or coordinator)."""
    normalized = (guide_name or "").strip("/")
    return normalized in {
        "pd-disaggregation",
        "pd-disaggregation/sidecar",
        "pd-disaggregation/coord",
        "pd-disaggregation-coordinator",
    }


def resolve_guide_dir(repo_path: Path, guide_name: str) -> tuple[Path, str]:
    """Resolve ``guides/<guide_name>`` with sidecar sub-guide compatibility.

    When ``llm-d`` splits ``guides/pd-disaggregation`` into a landing page plus
    ``sidecar/`` and ``coord/`` child guides, callers using either
    ``pd-disaggregation`` or ``pd-disaggregation/sidecar`` should find the
    runnable sidecar guide against both pre-split and post-split checkouts.
    """
    normalized = guide_name.strip("/")
    guides_root = Path(repo_path) / "guides"
    direct = guides_root / normalized

    if normalized == "pd-disaggregation":
        sidecar = guides_root / "pd-disaggregation" / "sidecar"
        if not (direct / "guide.yaml").is_file() and (sidecar / "README.md").is_file():
            return sidecar, "pd-disaggregation/sidecar"
    elif normalized == "pd-disaggregation/sidecar":
        parent = guides_root / "pd-disaggregation"
        if not (direct / "README.md").is_file() and (parent / "README.md").is_file():
            return parent, "pd-disaggregation"

    return direct, normalized


def is_fma_guide(guide_name: str) -> bool:
    """True for every Fast Model Actuation guide variant.

    Matches the base guide (``fast-model-actuation``, or the legacy
    ``fast-model-actuation-base``) and derivatives such as
    ``fast-model-actuation-keda``, whether top-level or nested under
    ``fast-model-actuation/``.
    """
    name = guide_basename(guide_name or "")
    return name == FMA_GUIDE_NAME or name.startswith(FMA_GUIDE_NAME + "-")

"""Mean and spread of each metric over the repeated runs of a treatment."""

from __future__ import annotations

import glob
import re
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

import yaml

#: vLLM's serving benchmark puts the time of the run into its result file name.
_TIMESTAMP = re.compile(r"\d{8}-\d{6}")


def numeric_metrics(node: dict, prefix: str = "") -> dict[str, tuple]:
    """Map the dotted path of every number under *node* to (value, units)."""
    metrics: dict[str, tuple] = {}
    for key, value in node.items():
        if isinstance(value, dict):
            metrics.update(numeric_metrics(value, f"{prefix}{key}."))
        elif isinstance(value, (int, float)):
            metrics[f"{prefix}{key}"] = (value, node.get("units"))
    return metrics


def summarize_runs(results_dir: Path, experiment_ids: list[str]) -> list[dict]:
    """Summarize the benchmark reports of one treatment's runs.

    A run writes one report for each harness pod and load stage. A report is
    compared with those of the same pod and stage in the other runs.
    """
    samples: dict[tuple[str, str], dict[str, list]] = {}
    for experiment_id in experiment_ids:
        pattern = f"{glob.escape(experiment_id)}_*/benchmark_report_v0.2,_*.yaml"
        for path in results_dir.glob(pattern):
            pod = path.parent.name.removeprefix(f"{experiment_id}_")
            report = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            report_key = (pod, _TIMESTAMP.sub("*", path.name))
            series = samples.setdefault(report_key, defaultdict(list))
            for name, sample in numeric_metrics(report.get("results") or {}).items():
                series[name].append(sample)

    reports = []
    for (pod, name), series in sorted(samples.items()):
        metrics = {}
        for metric, found in series.items():
            values = [value for value, _ in found]
            metrics[metric] = {
                "units": found[0][1],
                "runs": len(values),
                "mean": mean(values),
                "stddev": stdev(values) if len(values) > 1 else None,
                "min": min(values),
                "max": max(values),
            }
        reports.append({"pod": pod, "report": name, "metrics": metrics})
    return reports


def write_repeats(
    results_dir: Path, treatment_runs: dict[tuple[str, str], list[str]]
) -> Path:
    """Write the summary of every treatment's runs to ``repeats.yaml``."""
    treatments = [
        {
            "stack": stack,
            "treatment": treatment,
            "experiment_ids": experiment_ids,
            "reports": summarize_runs(results_dir, experiment_ids),
        }
        for (stack, treatment), experiment_ids in treatment_runs.items()
    ]
    path = results_dir / "repeats.yaml"
    path.write_text(
        yaml.safe_dump({"treatments": treatments}, sort_keys=False), encoding="utf-8"
    )
    return path

"""The calibration-report kind (#2329): loading, validate() rules, JSON Schema drift."""

import copy
import importlib.resources
import json
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from llmd_benchmark_report.artifacts import (
    CalibrationReportV01,
    ValidationIssue,
    load_artifact,
)

PACKAGE = importlib.resources.files("llmd_benchmark_report")
SCHEMA_FILE = "calibration_report_v0_1_json_schema.json"


def _example() -> dict[str, Any]:
    return yaml.safe_load(
        (PACKAGE / "calibration_report_v0_1_example.yaml").read_text()
    )


def test_example_loads_by_its_header_and_passes_validate() -> None:
    report = load_artifact(_example())

    assert type(report) is CalibrationReportV01
    assert report.serving_capacity == 6.5
    assert report.validate() == []


def _broken(change) -> dict[str, Any]:
    data = copy.deepcopy(_example())
    change(data)
    return data


def _set(path: str, value: Any):
    def change(data: dict[str, Any]) -> None:
        *parents, last = path.split(".")
        for key in parents:
            data = data[int(key)] if key.isdigit() else data[key]
        data[int(last) if last.isdigit() else last] = value

    return change


@pytest.mark.parametrize(
    "change,rule,path",
    [
        (_set("probes.2.meets_slo", True), "meets-slo", "probes.2.meets_slo"),
        (_set("probes.0.failures", 1), "meets-slo", "probes.0.meets_slo"),
        (_set("serving_capacity", None), "result", "serving_capacity"),
        (_set("serving_capacity", 6.0), "serving-capacity", "serving_capacity"),
        (
            lambda d: d.update(chosen_rate=12.5, serving_capacity=6.25),
            "chosen-rate",
            "chosen_rate",
        ),
        (lambda d: d["probes"].pop(), "confirmed", "confirmed"),
    ],
)
def test_validate_reports_each_broken_rule(change, rule: str, path: str) -> None:
    issues = load_artifact(_broken(change)).validate()

    assert [(i.rule, i.path) for i in issues] == [(f"calibration-report.{rule}", path)]
    assert all(isinstance(i, ValidationIssue) for i in issues)


def test_no_passing_probe_leaves_the_result_null() -> None:
    def change(data: dict[str, Any]) -> None:
        data.update(serving_capacity=None, chosen_rate=None, confirmed=None)
        data["probes"] = [p for p in data["probes"] if not p["meets_slo"]]

    assert load_artifact(_broken(change)).validate() == []


@pytest.mark.parametrize(
    "change",
    [
        _set("probes.0.phase", "warmup"),
        _set("calibration", "peak-prefill"),
        _set("replicas", 0),
        _set("probes", []),
        _set("ttft_p90_seconds", 2.0),
        lambda d: d.pop("run"),
    ],
)
def test_schema_rejects_malformed_documents(change) -> None:
    with pytest.raises(ValidationError):
        load_artifact(_broken(change))


def test_committed_json_schema_matches_model() -> None:
    committed = json.loads((PACKAGE / SCHEMA_FILE).read_text())

    assert CalibrationReportV01.model_json_schema() == committed, (
        f"{SCHEMA_FILE} is stale; regenerate it from "
        "CalibrationReportV01.model_json_schema()"
    )

"""Hardware label selection for standup-parameters."""

from __future__ import annotations

from llmdbenchmark.utilities.standup_parameters import (
    accelerator_model_for_report,
)


def test_root_accelerator_model_is_used_for_standalone() -> None:
    plan = {"accelerator": {"model": "Intel(R) Xeon(R) 6767P"}}
    assert accelerator_model_for_report(plan, "standalone") == "Intel(R) Xeon(R) 6767P"


def test_role_specific_model_wins_over_root() -> None:
    plan = {
        "accelerator": {"model": "CPU"},
        "standalone": {"accelerator": {"model": "AMD EPYC 9654"}},
    }
    assert accelerator_model_for_report(plan, "standalone") == "AMD EPYC 9654"


def test_standalone_does_not_use_its_selector_as_hardware() -> None:
    plan = {
        "standalone": {
            "acceleratorType": {
                "labelKey": "kubernetes.io/os",
                "labelValue": "linux",
            }
        }
    }
    assert accelerator_model_for_report(plan, "standalone") == ""


def test_modelservice_keeps_legacy_decode_selector_fallback() -> None:
    plan = {
        "decode": {
            "acceleratorType": {
                "labelValue": "NVIDIA-H100-80GB-HBM3",
            }
        }
    }
    assert accelerator_model_for_report(plan, "decode") == "NVIDIA-H100-80GB-HBM3"


def test_explicit_model_wins_over_modelservice_selector() -> None:
    plan = {
        "accelerator": {"model": "Intel(R) Xeon(R) 6767P"},
        "decode": {"acceleratorType": {"labelValue": "linux"}},
    }
    assert accelerator_model_for_report(plan, "decode") == "Intel(R) Xeon(R) 6767P"

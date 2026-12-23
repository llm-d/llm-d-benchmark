"""CPU hardware metadata for BR0.2 scenario.stack."""

from __future__ import annotations

from llmd_benchmark_report import native_to_br0_2 as br


def test_explicit_accelerator_model_wins() -> None:
    ev_dict = {
        "vllm_common_accelerator_model": "Intel(R) Xeon(R) 6767P",
        "vllm_common_affinity": "kubernetes.io/os:linux",
    }
    assert br._resolve_accelerator_model(ev_dict) == "Intel(R) Xeon(R) 6767P"


def test_affinity_is_used_when_explicit_model_is_absent() -> None:
    ev_dict = {"vllm_common_affinity": ("nvidia.com/gpu.product:NVIDIA-H100-80GB-HBM3")}
    assert br._resolve_accelerator_model(ev_dict) == "NVIDIA-H100-80GB-HBM3"


def test_node_label_detection_is_the_last_fallback(monkeypatch) -> None:
    monkeypatch.setattr(br, "_detect_accelerator_model", lambda ev_dict: "Detected GPU")
    assert br._resolve_accelerator_model({}) == "Detected GPU"


def test_ev_dict_from_params_maps_accelerator_model() -> None:
    ev_dict = br._ev_dict_from_params(
        {
            "model_name": "facebook/opt-125m",
            "accelerator_model": "CPU",
        }
    )
    assert ev_dict["vllm_common_accelerator_model"] == "CPU"
    # Older standup ConfigMaps are still understood through this alias.
    assert ev_dict["vllm_common_affinity"] == "CPU"


def test_aggregate_stack_records_explicit_model(monkeypatch) -> None:
    monkeypatch.setattr(br, "b64_decode_envar", lambda name: "")
    report = br._populate_aggregate_stack(
        {
            "deploy_current_model": "facebook/opt-125m",
            "vllm_common_accelerator_model": "Intel(R) Xeon(R) 6767P",
        }
    )
    standardized = report["scenario"]["stack"][0]["standardized"]
    assert standardized["accelerator"]["model"] == ("Intel(R) Xeon(R) 6767P")


def test_minimal_stack_records_explicit_model() -> None:
    report = br._populate_minimal_stack(
        {
            "deploy_current_model": "facebook/opt-125m",
            "vllm_common_accelerator_model": "CPU",
        }
    )
    standardized = report["scenario"]["stack"][0]["standardized"]
    assert standardized["accelerator"]["model"] == "CPU"

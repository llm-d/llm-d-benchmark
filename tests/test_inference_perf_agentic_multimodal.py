"""Unit tests for the inference-perf MMShopBench agentic_multimodal profile and converter."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
import sys

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PROFILE_DIR = (
    _REPO_ROOT / "workload" / "profiles" / "inference-perf" / "agentic_multimodal"
)
_CONVERTER_PATH = _PROFILE_DIR / "convert_mmshopbench_to_inference_perf.py"
_TEMPLATE_PATH = (
    _REPO_ROOT
    / "workload"
    / "profiles"
    / "inference-perf"
    / "agentic_multimodal.yaml.in"
)

# Minimal valid JPEG payloads (SOI + APP0 + EOI) for tests that do not require Pillow.
_FAKE_JPEG_1 = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\x01\xff\xd9"
)
_FAKE_JPEG_2 = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\x02\xff\xd9"
)


@pytest.fixture(scope="module")
def converter():
    spec = importlib.util.spec_from_file_location(
        "convert_mmshopbench_to_inference_perf", _CONVERTER_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["convert_mmshopbench_to_inference_perf"] = module
    spec.loader.exec_module(module)
    return module


def test_safe_resolve_under_blocks_traversal(converter, tmp_path: Path) -> None:
    assert converter.safe_resolve_under(tmp_path, "val_pic/a.jpg") == (
        tmp_path.resolve() / "val_pic" / "a.jpg"
    )
    with pytest.raises(ValueError, match="Unsafe relative path"):
        converter.safe_resolve_under(tmp_path, "../escape.jpg")


def test_ensure_true_jpeg_noop_on_native_jpeg(converter, tmp_path: Path) -> None:
    jpg = tmp_path / "val_pic" / "native.jpg"
    jpg.parent.mkdir(parents=True, exist_ok=True)
    jpg.write_bytes(_FAKE_JPEG_1)
    assert converter.ensure_true_jpeg(jpg) is False
    assert jpg.read_bytes() == _FAKE_JPEG_1


def test_ensure_true_jpeg_transcodes_webp_and_preserves_dimensions(
    converter, tmp_path: Path
) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    webp_as_jpg = tmp_path / "val_pic" / "fake.jpg"
    webp_as_jpg.parent.mkdir(parents=True, exist_ok=True)
    pil_image.new("RGB", (120, 80), "red").save(webp_as_jpg, format="WEBP")
    assert converter.ensure_true_jpeg(webp_as_jpg) is True
    assert webp_as_jpg.read_bytes().startswith(b"\xff\xd8\xff")
    with pil_image.open(webp_as_jpg) as im:
        assert im.format == "JPEG"
        assert im.size == (120, 80)

    # Calling a second time on a true JPEG is a no-op.
    assert converter.ensure_true_jpeg(webp_as_jpg) is False


def test_convert_conversations_to_otel_jsonl_multiturn_images(
    converter, tmp_path: Path
) -> None:
    raw_dir = tmp_path / "raw"
    img1 = raw_dir / "val_pic" / "shoe1.jpg"
    img2 = raw_dir / "val_pic" / "shoe2.jpg"
    img1.parent.mkdir(parents=True, exist_ok=True)
    img1.write_bytes(_FAKE_JPEG_1)
    img2.write_bytes(_FAKE_JPEG_2)

    conversations = [
        {
            "conversation_id": "42",
            "round_results": [
                {
                    "model_input": [
                        {"type": "text", "text": "Find running shoes like this"},
                        {"type": "image", "value": "val_pic/shoe1.jpg"},
                    ],
                    "model_output": "x" * 20,  # clamps to min 64 tokens
                },
                {
                    "model_input": [{"type": "text", "text": "Any in size 10?"}],
                    "model_output": "y" * 200,  # 100 tokens
                },
                {
                    "model_input": [
                        {"type": "text", "text": "Compare with this pair"},
                        {"type": "image", "value": "val_pic/shoe2.jpg"},
                    ],
                    "model_output": "z" * 2000,  # clamps to max 512 tokens
                },
            ],
        }
    ]

    out_jsonl = tmp_path / "inference_perf_agentic_multimodal.jsonl"
    written, total_turns, total_image_turns = (
        converter.convert_conversations_to_otel_jsonl(
            conversations, raw_dir, out_jsonl, turn_delay_ms=2000
        )
    )
    assert (written, total_turns, total_image_turns) == (1, 3, 2)

    lines = out_jsonl.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    doc = json.loads(lines[0])
    spans = doc["spans"]
    assert len(spans) == 3

    # Verify target output token clamping [64, 512].
    assert [s["attributes"]["gen_ai.request.max_tokens"] for s in spans] == [
        64,
        100,
        512,
    ]

    # Turn 1 carries the system prompt and img1 inline as an OTel blob part.
    t1_msgs = json.loads(spans[0]["attributes"]["gen_ai.input.messages"])
    assert len(t1_msgs) == 1
    assert converter.SHOPPING_AGENT_SYSTEM_PROMPT in t1_msgs[0]["parts"][0]["content"]
    assert t1_msgs[0]["parts"][1]["type"] == "blob"
    assert t1_msgs[0]["parts"][1]["modality"] == "image"
    assert t1_msgs[0]["parts"][1]["mime_type"] == "image/jpeg"
    assert base64.b64decode(t1_msgs[0]["parts"][1]["content"]) == _FAKE_JPEG_1

    # Turn 3 carries cumulative history (Turn 1 user+assistant, Turn 2 user+assistant, Turn 3 user+img2).
    t3_msgs = json.loads(spans[2]["attributes"]["gen_ai.input.messages"])
    assert [m["role"] for m in t3_msgs] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    assert base64.b64decode(t3_msgs[4]["parts"][1]["content"]) == _FAKE_JPEG_2


def test_profile_template_renders_valid_yaml() -> None:
    text = _TEMPLATE_PATH.read_text(encoding="utf-8")
    rendered = (
        text.replace("REPLACE_ENV_LLMDBENCH_DEPLOY_CURRENT_MODEL", "Qwen/Qwen2.5-VL-7B")
        .replace(
            "REPLACE_ENV_LLMDBENCH_HARNESS_STACK_ENDPOINT_URL", "http://localhost:8000"
        )
        .replace(
            "REPLACE_ENV_LLMDBENCH_RUN_DATASET_DIR", "/requests/agentic_multimodal"
        )
        .replace(
            "REPLACE_ENV_LLMDBENCH_RUN_DATASET_FILE",
            "inference_perf_agentic_multimodal.jsonl",
        )
    )
    assert "REPLACE_ENV_" not in rendered
    parsed = yaml.safe_load(rendered)
    assert parsed["load"]["type"] == "trace_session_replay"
    assert parsed["load"]["stages"][0]["concurrent_sessions"] == 64
    assert parsed["load"]["stages"][0]["num_sessions"] == 576
    assert parsed["data"]["type"] == "otel_trace_replay"
    assert parsed["data"]["otel_trace_replay"]["duplicate_sessions_target"] == 576
    assert parsed["data"]["otel_trace_replay"]["max_wait_ms"] == 2000
    assert parsed["server"]["ignore_eos"] is True

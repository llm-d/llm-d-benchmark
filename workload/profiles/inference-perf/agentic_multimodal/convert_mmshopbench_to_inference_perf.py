#!/usr/bin/env python3
"""Download kellyhao/mmshopbench (~42 MB subset) and convert to inference-perf OTel JSONL.

This script:
1. Downloads `multi_run_hardcase_merged_num292_regen.json` (1.77 MB) from HuggingFace.
2. Downloads all 400 referenced `val_pic/*.jpg` files (~40 MB) concurrently, skipping
   `bm25.pkl` (87.6 MB) and `image_embeddings.npy` (424.1 MB).
3. Transcodes any WebP-encoded `val_pic/*.jpg` files to true RGB JPEG (preserving exact
   width x height pixel dimensions).
4. Converts the 288 multi-turn shopping conversations into one self-contained OTel JSONL
   trace file (`inference_perf_agentic_multimodal.jsonl`) with inline base64 JPEG
   `blob` parts, cumulative conversation history, and configurable inter-turn wait times
   for `inference-perf` (`data.type: otel_trace_replay`).
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
import urllib.parse
import urllib.request

HF_RESOLVE_BASE = "https://huggingface.co/datasets/kellyhao/mmshopbench/resolve/main"
TRACE_FILENAME = "multi_run_hardcase_merged_num292_regen.json"

SHOPPING_AGENT_SYSTEM_PROMPT = (
    "You are an expert multimodal e-commerce shopping assistant. Analyze user product "
    "photos and attributes across turns, ask clarifying questions when specifications "
    'are ambiguous, and emit <Card>{"call_name": "ItemListCard", ...}</Card> '
    "recommendations with matching items and price breakdowns."
)

DEFAULT_USER_PROMPT = (
    "Please identify the product in this image and recommend matching items "
    "currently available for sale."
)

_BASE_TIMESTAMP = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
_SYNTHETIC_SPAN_DURATION_MS = 1000


def safe_resolve_under(base_dir: Path, rel_path: str) -> Path:
    """Resolve `rel_path` strictly inside `base_dir` to prevent path traversal."""
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / rel_path).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError(f"Unsafe relative path outside target directory: {rel_path}")
    return candidate


def ensure_true_jpeg(img_path: Path) -> bool:
    """Ensure `img_path` is encoded as a true RGB JPEG (transcoding WebP/RGBA if needed)."""
    with img_path.open("rb") as f:
        header = f.read(16)
    if header.startswith(b"\xff\xd8\xff"):
        return False

    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            f"{img_path} is not a native JPEG (header={header[:12]!r}) and Pillow is not "
            "installed to transcode it. Run inside the llm-d-benchmark container or "
            "install Pillow (`pip install Pillow`)."
        ) from exc

    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        tmp_path = img_path.with_suffix(img_path.suffix + ".jpeg.tmp")
        rgb.save(tmp_path, format="JPEG", quality=95)
    tmp_path.replace(img_path)
    return True


def download_file(rel_path: str, dest_path: Path, retries: int = 3) -> Path:
    """Download a single file from HuggingFace if not already present."""
    if not (dest_path.exists() and dest_path.stat().st_size > 0):
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        quoted_rel = "/".join(
            urllib.parse.quote(part, safe="") for part in rel_path.split("/")
        )
        url = f"{HF_RESOLVE_BASE}/{quoted_rel}"
        if not url.startswith("https://"):
            raise ValueError(f"Only HTTPS URLs are permitted: {url}")

        last_err: Exception | None = None
        for _ in range(retries):
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "llm-d-benchmark/1.0"}
                )
                with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
                    data = resp.read()
                tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
                tmp_path.write_bytes(data)
                tmp_path.replace(dest_path)
                break
            except Exception as exc:
                last_err = exc
        else:
            raise RuntimeError(f"Failed to download {url}: {last_err}") from last_err

    if dest_path.suffix.lower() in {".jpg", ".jpeg"}:
        ensure_true_jpeg(dest_path)
    return dest_path


def _encode_jpeg_blob(img_path: Path, cache: dict[Path, str]) -> dict[str, str]:
    encoded = cache.get(img_path)
    if encoded is None:
        encoded = base64.b64encode(img_path.read_bytes()).decode("ascii")
        cache[img_path] = encoded
    return {
        "type": "blob",
        "modality": "image",
        "mime_type": "image/jpeg",
        "content": encoded,
    }


def _iso_utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")


def convert_conversations_to_otel_jsonl(
    conversations: list[dict[str, Any]],
    raw_dir: Path,
    out_jsonl: Path,
    *,
    turn_delay_ms: int = 2000,
    model_name: str = "mmshopbench",
) -> tuple[int, int, int]:
    """Convert MMShopBench conversation dicts into one inference-perf OTel JSONL file.

    Returns ``(sessions_written, total_turns, total_image_turns)``.
    """
    if turn_delay_ms < 0:
        raise ValueError(f"turn_delay_ms must be non-negative, got {turn_delay_ms}")

    b64_cache: dict[Path, str] = {}
    written = 0
    total_turns = 0
    total_image_turns = 0

    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with out_jsonl.open("w", encoding="utf-8") as out:
        for conv in conversations:
            conv_id = str(conv["conversation_id"])
            trace_id = f"mmshop_{conv_id}"
            history: list[dict[str, Any]] = []
            spans: list[dict[str, Any]] = []
            cursor_ms = 0

            for idx, rnd in enumerate(conv.get("round_results", [])):
                img_paths = [
                    safe_resolve_under(raw_dir, str(item["value"]))
                    for item in rnd.get("model_input", [])
                    if item.get("type") == "image" and item.get("value")
                ]
                txts = [
                    str(item["text"])
                    for item in rnd.get("model_input", [])
                    if item.get("type") == "text" and item.get("text")
                ]
                user_text = " ".join(txts).strip() or DEFAULT_USER_PROMPT
                if idx == 0:
                    user_text = f"{SHOPPING_AGENT_SYSTEM_PROMPT}\n\nUser: {user_text}"

                parts: list[dict[str, Any]] = [{"type": "text", "content": user_text}]
                if img_paths:
                    for img_path in img_paths:
                        parts.append(_encode_jpeg_blob(img_path, b64_cache))
                    total_image_turns += 1

                history.append({"role": "user", "parts": parts})

                raw_output = str(rnd.get("model_output", ""))
                target_out_tokens = max(64, min(512, len(raw_output) // 2))
                recorded_reply = (
                    raw_output or f"Recorded recommendation for turn {idx}."
                )
                output_messages = [
                    {
                        "role": "assistant",
                        "parts": [{"type": "text", "content": recorded_reply}],
                    }
                ]

                start_dt = _BASE_TIMESTAMP + timedelta(milliseconds=cursor_ms)
                end_dt = start_dt + timedelta(milliseconds=_SYNTHETIC_SPAN_DURATION_MS)
                cursor_ms += _SYNTHETIC_SPAN_DURATION_MS + turn_delay_ms

                spans.append(
                    {
                        "trace_id": trace_id,
                        "span_id": f"{trace_id}_turn_{idx}",
                        "name": f"chat {model_name}",
                        "start_time": _iso_utc(start_dt),
                        "end_time": _iso_utc(end_dt),
                        "attributes": {
                            "gen_ai.operation.name": "chat",
                            "gen_ai.request.model": model_name,
                            "gen_ai.request.max_tokens": target_out_tokens,
                            "gen_ai.input.messages": json.dumps(
                                history, ensure_ascii=False
                            ),
                            "gen_ai.output.messages": json.dumps(
                                output_messages, ensure_ascii=False
                            ),
                            "gen_ai.usage.output_tokens": target_out_tokens,
                        },
                    }
                )
                history.append(output_messages[0])
                total_turns += 1

            if spans:
                out.write(json.dumps({"spans": spans}, ensure_ascii=False) + "\n")
                written += 1

    return written, total_turns, total_image_turns


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Download kellyhao/mmshopbench subset and convert to "
            "inference-perf OTel JSONL."
        )
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("/requests/agentic_multimodal"),
        help=(
            "Directory to store downloaded subset and converted JSONL "
            "(default: /requests/agentic_multimodal)"
        ),
    )
    parser.add_argument(
        "--turn-delay-ms",
        type=int,
        default=2000,
        help="Recorded wait time in milliseconds between turns (default: 2000)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=16,
        help="Concurrent download workers for val_pic/*.jpg (default: 16)",
    )
    args = parser.parse_args()

    out_dir = args.output_dir.resolve()
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    trace_path = safe_resolve_under(raw_dir, TRACE_FILENAME)
    print(f"[1/3] Downloading {TRACE_FILENAME} -> {trace_path} ...")
    download_file(TRACE_FILENAME, trace_path)

    conversations = json.loads(trace_path.read_text(encoding="utf-8"))

    unique_images: dict[str, Path] = {}
    for conv in conversations:
        for rnd in conv.get("round_results", []):
            for item in rnd.get("model_input", []):
                if item.get("type") == "image" and item.get("value"):
                    rel_img = str(item["value"])
                    unique_images[rel_img] = safe_resolve_under(raw_dir, rel_img)

    print(
        f"[2/3] Downloading & verifying {len(unique_images)} images in val_pic/ "
        f"with {args.workers} workers ..."
    )
    completed = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(download_file, rel_img, dest): rel_img
            for rel_img, dest in unique_images.items()
        }
        for fut in as_completed(futures):
            fut.result()
            completed += 1
            if completed % 50 == 0 or completed == len(unique_images):
                print(f"      Processed {completed}/{len(unique_images)} images")

    out_jsonl = out_dir / "inference_perf_agentic_multimodal.jsonl"
    print(f"[3/3] Converting {len(conversations)} conversations -> {out_jsonl} ...")
    written, total_turns, total_image_turns = convert_conversations_to_otel_jsonl(
        conversations,
        raw_dir,
        out_jsonl,
        turn_delay_ms=args.turn_delay_ms,
    )
    print(
        f"Done! Wrote {written} sessions ({total_turns} total turns, "
        f"{total_image_turns} image turns) to {out_jsonl}"
    )


if __name__ == "__main__":
    main()

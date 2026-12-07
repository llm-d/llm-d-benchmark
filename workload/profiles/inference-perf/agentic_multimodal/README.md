# Agentic Multimodal Workload (`agentic_multimodal`) for `inference-perf`

This directory (`workload/profiles/inference-perf/agentic_multimodal/`) provides the dataset preparation script and usage instructions for the [`agentic_multimodal.yaml.in`](../agentic_multimodal.yaml.in) profile, benchmarking `llm-d` multimodal serving with **[`kellyhao/mmshopbench`](https://huggingface.co/datasets/kellyhao/mmshopbench)** (*MMShopBench: A Real-Log Benchmark for Multimodal, Multi-Turn Shopping Agents*) using **`inference-perf`** (`data.type: otel_trace_replay` and `load.type: trace_session_replay`).

## 1. Workload Overview

This profile mirrors the `aiperf` [`agentic_multimodal`](../../aiperf/agentic_multimodal/README.md) profile so both harnesses can run the same multi-turn VLM workload side by side, while also reporting `inference-perf` session lifecycle metrics (TFUT, per-session KV cache hit rate) and `llmd-benchmark-report` v0.2 multimodal statistics:

* **288 multi-turn conversations** (`1,301` total turns; `3` to `19` turns per session, mean `4.52` turns/session), duplicated to `576` concurrent sessions (`duplicate_sessions_target: 576`, `concurrent_sessions: 64`) with unique per-session cache-isolation prefixes (`inject_random_session_id: true`).
* **400 real product query photos** (`val_pic/*.jpg`) with variable resolutions and aspect ratios, embedded inline as base64 RGB JPEG `blob` parts in one self-contained OTel JSONL trace file.
* **Later-round image uploads (`28.3%`)**: `287` image turns occur on Round 1, while `113` image turns occur on Round 2+. Live model responses are substituted into subsequent turns while preserving prior and newly uploaded images.

## 2. Dataset Preparation

Run the conversion script to download the ~42 MB subset (`multi_run_hardcase_merged_num292_regen.json` + 400 `val_pic/*.jpg` files, skipping `bm25.pkl` and `image_embeddings.npy`), transcode any WebP-encoded `.jpg` files to true RGB JPEG, and emit one self-contained OTel JSONL file:

```bash
python3 workload/profiles/inference-perf/agentic_multimodal/convert_mmshopbench_to_inference_perf.py \
  --output-dir /requests/agentic_multimodal
```

Because images are embedded inline as base64 in `inference_perf_agentic_multimodal.jsonl`, only that single file needs to be staged on the harness PVC (no separate image path remapping is required).

## 3. Running the Benchmark

Stage `/requests/agentic_multimodal/inference_perf_agentic_multimodal.jsonl` on the harness PVC and run using `llmdbenchmark`:

```bash
llmdbenchmark --spec <your-scenario> run \
  --harness inference-perf \
  --workload agentic_multimodal.yaml \
  --dataset /requests/agentic_multimodal/inference_perf_agentic_multimodal.jsonl
```

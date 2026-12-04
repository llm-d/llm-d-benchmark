"""import_vllm_benchmark must accept any --percentile-metrics selection."""

import json

from llmd_benchmark_report.native_to_br0_2 import import_vllm_benchmark

_BASE = {
    "date": "20261201-100000",
    "backend": "vllm",
    "num_prompts": 10,
    "request_rate": 2.0,
    "max_concurrency": 4,
    "duration": 5.0,
    "completed": 10,
    "failed": 0,
    "total_input_tokens": 1000,
    "total_output_tokens": 500,
    "request_throughput": 2.0,
    "output_throughput": 100.0,
    "total_token_throughput": 300.0,
}


def _metric(name: str, base: float) -> dict:
    return {
        f"mean_{name}_ms": base,
        f"median_{name}_ms": base - 1,
        f"std_{name}_ms": 0.5,
        f"p99_{name}_ms": base + 2,
    }


def _import(tmp_path, metrics: list[str]):
    results = dict(_BASE)
    for i, name in enumerate(metrics):
        results.update(_metric(name, 10.0 * (i + 1)))
    path = tmp_path / "vllm_results.json"
    path.write_text(json.dumps(results))
    return import_vllm_benchmark(str(path))


def test_default_generative_metrics_without_e2el(tmp_path) -> None:
    # vllm bench serve defaults to --percentile-metrics ttft,tpot,itl
    latency = _import(
        tmp_path, ["ttft", "tpot", "itl"]
    ).results.request_performance.aggregate.latency
    assert latency.time_to_first_token.mean == 10.0
    assert latency.time_per_output_token.mean == 20.0
    assert latency.inter_token_latency.mean == 30.0
    assert latency.request_latency is None


def test_pooling_metrics_e2el_only(tmp_path) -> None:
    latency = _import(tmp_path, ["e2el"]).results.request_performance.aggregate.latency
    assert latency.request_latency.mean == 10.0
    assert latency.time_to_first_token is None
    assert latency.time_per_output_token is None
    assert latency.inter_token_latency is None


def test_all_metrics_keep_percentiles(tmp_path) -> None:
    latency = _import(
        tmp_path, ["ttft", "tpot", "itl", "e2el"]
    ).results.request_performance.aggregate.latency
    e2el = latency.request_latency
    assert (e2el.mean, e2el.p50, e2el.stddev, e2el.p99) == (40.0, 39.0, 0.5, 42.0)
    assert e2el.p90 is None
    assert latency.time_to_first_token.p50 == 9.0

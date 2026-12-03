"""Tests that the aiperf import handles metrics aiperf did not measure.

aiperf only computes time to first token and inter token latency for a
streaming run, and an embeddings run has no output tokens, so those blocks
are absent from ``profile_export_aiperf.json``.
"""

import json
from pathlib import Path

import pytest

from llmd_benchmark_report.native_to_br0_2 import import_aiperf

FIXTURE = Path(__file__).parent / "fixtures" / "aiperf_results.json"

STREAMING_ONLY = ("time_to_first_token", "inter_token_latency")
OUTPUT_TOKENS = (
    "output_sequence_length",
    "output_token_throughput",
    "total_token_throughput",
)


def _write(tmp_path, drop):
    results = json.loads(FIXTURE.read_text())
    for key in drop:
        results.pop(key)
    path = tmp_path / "profile_export_aiperf.json"
    path.write_text(json.dumps(results))
    return str(path)


def test_non_streaming_run_imports(tmp_path):
    br = import_aiperf(_write(tmp_path, STREAMING_ONLY))
    agg = br.results.request_performance.aggregate
    assert agg.latency.time_to_first_token is None
    assert agg.latency.inter_token_latency is None
    assert agg.latency.request_latency.mean == pytest.approx(
        json.loads(FIXTURE.read_text())["request_latency"]["avg"] / 1000
    )
    assert agg.throughput.output_token_rate is not None


def test_embeddings_run_imports(tmp_path):
    br = import_aiperf(_write(tmp_path, STREAMING_ONLY + OUTPUT_TOKENS))
    agg = br.results.request_performance.aggregate
    assert br.scenario.load.standardized.output_seq_len is None
    assert agg.requests.output_length is None
    assert agg.throughput.output_token_rate is None
    assert agg.throughput.total_token_rate is None
    assert agg.throughput.request_rate is not None
    assert agg.latency.request_latency is not None


def test_streaming_run_keeps_every_block(tmp_path):
    br = import_aiperf(_write(tmp_path, ()))
    agg = br.results.request_performance.aggregate
    assert agg.latency.time_to_first_token is not None
    assert agg.latency.inter_token_latency is not None
    assert br.scenario.load.standardized.output_seq_len is not None

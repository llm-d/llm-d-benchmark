"""Converter test: inference-perf native report -> benchmark report v0.2.1.

The input fixture (benchmark-report/tests/fixtures/inference_perf_lifecycle.yaml) is genuine
inference-perf output, captured from inference-perf's own summarize_requests
(see the fixture header). This test pins that the converter maps every
multimodal field to the right v0.2.1 location and units, performs the
native->schema renames (median->p50, p0.1->p0p1, p99.9->p99p9, *_per_sec->
*_rate, request_size_bytes->request_size, bytes->filesize, seconds->duration),
and preserves the v0.2 content it inherits from the reused v0.2 converter.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from llmd_benchmark_report.base import Units
from llmd_benchmark_report.native_to_br0_2 import (
    import_inference_perf,
)
from llmd_benchmark_report.schema_v0_2 import BenchmarkReportV021

FIXTURE = Path(__file__).parent / "fixtures" / "inference_perf_lifecycle.yaml"


@pytest.fixture(scope="module")
def native() -> dict:
    with open(FIXTURE) as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def report() -> BenchmarkReportV021:
    return import_inference_perf(str(FIXTURE))


def _assert_maps(stat, raw: dict, units: Units):
    """A converted Statistics must carry the right units and the native values,
    with inference-perf's median/p0.1/p99.9 renamed to p50/p0p1/p99p9."""
    assert stat.units == units
    assert stat.mean == raw["mean"]
    assert stat.min == raw["min"]
    assert stat.max == raw["max"]
    assert stat.p50 == raw["median"]
    assert stat.p0p1 == raw["p0.1"]
    assert stat.p99p9 == raw["p99.9"]


def test_returns_v0_2_1_report(report):
    assert isinstance(report, BenchmarkReportV021)
    assert report.version == "0.2.1"


def test_request_size_mapped(report, native):
    rs = report.results.request_performance.aggregate.requests.request_size
    _assert_maps(rs, native["successes"]["request_size_bytes"], Units.BYTES)


def test_image_stats_mapped(report, native):
    img = report.results.request_performance.aggregate.requests.multimodal.image
    raw = native["successes"]["image"]
    _assert_maps(img.count, raw["count"], Units.COUNT)
    _assert_maps(img.pixels, raw["pixels"], Units.PIXELS)
    _assert_maps(img.filesize, raw["bytes"], Units.BYTES)
    _assert_maps(img.aspect_ratio, raw["aspect_ratio"], Units.RATIO)


def test_video_stats_mapped(report, native):
    vid = report.results.request_performance.aggregate.requests.multimodal.video
    raw = native["successes"]["video"]
    _assert_maps(vid.count, raw["count"], Units.COUNT)
    _assert_maps(vid.frames, raw["frames"], Units.COUNT)
    _assert_maps(vid.pixels, raw["pixels"], Units.PIXELS)
    _assert_maps(vid.filesize, raw["bytes"], Units.BYTES)
    _assert_maps(vid.aspect_ratio, raw["aspect_ratio"], Units.RATIO)
    # inference-perf does not emit a request-side video duration, so the
    # converter must not invent one.
    assert vid.duration is None


def test_audio_stats_mapped(report, native):
    aud = report.results.request_performance.aggregate.requests.multimodal.audio
    raw = native["successes"]["audio"]
    _assert_maps(aud.count, raw["count"], Units.COUNT)
    _assert_maps(aud.duration, raw["seconds"], Units.S)
    _assert_maps(aud.filesize, raw["bytes"], Units.BYTES)


def test_media_rates_mapped(report, native):
    tp = report.results.request_performance.aggregate.throughput
    raw = native["successes"]["throughput"]
    assert tp.image_rate.units == Units.IMAGE_PER_S
    assert tp.image_rate.mean == raw["images_per_sec"]
    assert tp.video_rate.units == Units.VIDEO_PER_S
    assert tp.video_rate.mean == raw["videos_per_sec"]
    assert tp.audio_rate.units == Units.AUDIO_PER_S
    assert tp.audio_rate.mean == raw["audios_per_sec"]


def test_inherited_v0_2_content_preserved(report, native):
    """Reusing the v0.2 converter must not drop the v0.2 fields."""
    agg = report.results.request_performance.aggregate
    # Request counts and the v0.2 request_rate / token rates survive.
    assert agg.requests.total == native["successes"]["count"]
    assert (
        agg.throughput.request_rate.mean
        == native["successes"]["throughput"]["requests_per_sec"]
    )
    assert (
        agg.throughput.output_token_rate.mean
        == native["successes"]["throughput"]["output_tokens_per_sec"]
    )
    # A v0.2 latency block is still populated.
    assert agg.latency.request_latency.mean is not None


def test_roundtrips(report):
    assert BenchmarkReportV021(**report.dump()).version == "0.2.1"


def _stat_dict(val: float) -> dict:
    return {
        "mean": val,
        "min": val,
        "p0.1": val,
        "p1": val,
        "p5": val,
        "p10": val,
        "p25": val,
        "median": val,
        "p75": val,
        "p90": val,
        "p95": val,
        "p99": val,
        "p99.9": val,
        "max": val,
    }


def test_response_media_and_video_duration_mapped(tmp_path: Path, native: dict):
    """Response media, response_size_bytes, and video.seconds map onto BR v0.2."""
    import copy

    augmented = copy.deepcopy(native)
    succ = augmented["successes"]
    succ["response_size_bytes"] = _stat_dict(65536.0)
    succ["video"]["seconds"] = _stat_dict(4.5)
    succ["output_image"] = {
        "count": _stat_dict(1.0),
        "pixels": _stat_dict(1048576.0),
        "bytes": _stat_dict(42000.0),
        "aspect_ratio": _stat_dict(1.0),
    }
    succ["output_video"] = {
        "count": _stat_dict(1.0),
        "frames": _stat_dict(120.0),
        "pixels": _stat_dict(921600.0),
        "bytes": _stat_dict(1500000.0),
        "aspect_ratio": _stat_dict(16 / 9),
        "seconds": _stat_dict(5.0),
    }
    succ["output_audio"] = {
        "count": _stat_dict(1.0),
        "seconds": _stat_dict(3.25),
        "bytes": _stat_dict(96000.0),
    }
    succ["throughput"]["output_images_per_sec"] = 2.5
    succ["throughput"]["output_videos_per_sec"] = 0.25
    succ["throughput"]["output_audios_per_sec"] = 1.75

    out_file = tmp_path / "stage_0_lifecycle_metrics.yaml"
    out_file.write_text(yaml.safe_dump(augmented))

    converted = import_inference_perf(str(out_file))
    agg = converted.results.request_performance.aggregate

    _assert_maps(agg.requests.response_size, succ["response_size_bytes"], Units.BYTES)
    _assert_maps(
        agg.requests.multimodal.video.duration, succ["video"]["seconds"], Units.S
    )

    out_mm = agg.requests.output_multimodal
    assert out_mm is not None
    _assert_maps(out_mm.image.count, succ["output_image"]["count"], Units.COUNT)
    _assert_maps(out_mm.image.pixels, succ["output_image"]["pixels"], Units.PIXELS)
    _assert_maps(out_mm.image.filesize, succ["output_image"]["bytes"], Units.BYTES)
    _assert_maps(
        out_mm.image.aspect_ratio, succ["output_image"]["aspect_ratio"], Units.RATIO
    )

    _assert_maps(out_mm.video.count, succ["output_video"]["count"], Units.COUNT)
    _assert_maps(out_mm.video.frames, succ["output_video"]["frames"], Units.COUNT)
    _assert_maps(out_mm.video.pixels, succ["output_video"]["pixels"], Units.PIXELS)
    _assert_maps(out_mm.video.filesize, succ["output_video"]["bytes"], Units.BYTES)
    _assert_maps(
        out_mm.video.aspect_ratio, succ["output_video"]["aspect_ratio"], Units.RATIO
    )
    _assert_maps(out_mm.video.duration, succ["output_video"]["seconds"], Units.S)

    _assert_maps(out_mm.audio.count, succ["output_audio"]["count"], Units.COUNT)
    _assert_maps(out_mm.audio.duration, succ["output_audio"]["seconds"], Units.S)
    _assert_maps(out_mm.audio.filesize, succ["output_audio"]["bytes"], Units.BYTES)

    tp = agg.throughput
    assert tp.output_image_rate.units == Units.IMAGE_PER_S
    assert tp.output_image_rate.mean == 2.5
    assert tp.output_video_rate.units == Units.VIDEO_PER_S
    assert tp.output_video_rate.mean == 0.25
    assert tp.output_audio_rate.units == Units.AUDIO_PER_S
    assert tp.output_audio_rate.mean == 1.75


def test_response_media_omitted_when_absent(report):
    """A run without response media leaves output_multimodal and response_size unset."""
    agg = report.results.request_performance.aggregate
    assert agg.requests.response_size is None
    assert agg.requests.output_multimodal is None
    assert agg.throughput.output_image_rate is None
    assert agg.throughput.output_video_rate is None
    assert agg.throughput.output_audio_rate is None


def test_response_media_skips_unmeasured_none_subfields(tmp_path: Path, native: dict):
    """URL-only returned media reports count while leaving filesize/pixels None."""
    import copy

    augmented = copy.deepcopy(native)
    augmented["successes"]["output_image"] = {
        "count": _stat_dict(1.0),
        "pixels": None,
        "bytes": None,
        "aspect_ratio": None,
    }
    augmented["successes"]["throughput"]["output_images_per_sec"] = 1.0

    out_file = tmp_path / "stage_0_lifecycle_metrics.yaml"
    out_file.write_text(yaml.safe_dump(augmented))

    converted = import_inference_perf(str(out_file))
    img = (
        converted.results.request_performance.aggregate.requests.output_multimodal.image
    )
    _assert_maps(
        img.count, augmented["successes"]["output_image"]["count"], Units.COUNT
    )
    assert img.filesize is None
    assert img.pixels is None
    assert img.aspect_ratio is None

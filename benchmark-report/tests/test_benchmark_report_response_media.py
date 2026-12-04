"""Response media statistics in Benchmark Report v0.2 (llm-d/llm-d-benchmark#2127).

`requests.response_size`, `requests.output_multimodal`, and
`throughput.output_{image,video,audio}_rate` describe the media the server
returned, reusing the request-side payload classes. `VideoPayloadStats` gains
`duration` on both sides. Everything is optional, so a report without these
fields still validates.
"""

from __future__ import annotations

import importlib.resources

import pytest
import yaml
from pydantic import ValidationError

from llmd_benchmark_report import load_artifact, load_benchmark_report
from llmd_benchmark_report.artifacts.benchmark_report.v0_2.schema import (
    AggregateRequests,
    AggregateThroughput,
    AudioPayloadStats,
    BenchmarkReportV02,
    ImagePayloadStats,
    VideoPayloadStats,
)

EXAMPLE = importlib.resources.files("llmd_benchmark_report") / "br_v0_2_example.yaml"


def _stat(units: str, mean: float = 1.0) -> dict:
    return {"units": units, "mean": mean}


def _report_data(
    requests: dict,
    throughput: dict | None = None,
    *,
    version: str = "0.2.1",
    kind: str | None = None,
) -> dict:
    aggregate: dict = {"requests": {"total": 10, **requests}}
    if throughput is not None:
        aggregate["throughput"] = throughput
    data: dict = {
        "version": version,
        "run": {"uid": "u"},
        "results": {"request_performance": {"aggregate": aggregate}},
    }
    if kind is not None:
        data["kind"] = kind
    return data


def _report(requests: dict, throughput: dict | None = None) -> BenchmarkReportV02:
    return BenchmarkReportV02(**_report_data(requests, throughput))


def test_response_media_report_validates_and_roundtrips():
    report = _report(
        {
            "request_size": _stat("bytes", 51234.0),
            "response_size": _stat("bytes", 2405000.0),
            "multimodal": {"image": {"count": _stat("count", 1.0)}},
            "output_multimodal": {
                "image": {
                    "count": _stat("count", 4.0),
                    "filesize": _stat("bytes", 350000.0),
                    "pixels": _stat("pixels", 1048576.0),
                    "aspect_ratio": _stat("ratio", 1.0),
                },
                "video": {
                    "count": _stat("count", 1.0),
                    "frames": _stat("count", 121.0),
                    "duration": _stat("s", 5.04),
                },
                "audio": {"duration": _stat("s", 12.5)},
            },
        },
        {
            "output_image_rate": _stat("images/s", 1.5),
            "output_video_rate": _stat("videos/s", 0.4),
            "output_audio_rate": _stat("audios/s", 2.0),
        },
    )
    aggregate = report.results.request_performance.aggregate
    requests = aggregate.requests
    assert requests.request_size.mean == 51234.0
    assert requests.response_size.mean == 2405000.0
    assert requests.multimodal.image.count.mean == 1.0
    assert requests.output_multimodal.image.count.mean == 4.0
    assert requests.output_multimodal.video.duration.mean == 5.04
    assert requests.output_multimodal.audio.duration.mean == 12.5
    assert aggregate.throughput.output_image_rate.mean == 1.5
    assert aggregate.throughput.output_video_rate.mean == 0.4
    assert aggregate.throughput.output_audio_rate.mean == 2.0
    reloaded = BenchmarkReportV02(**report.dump()).results.request_performance.aggregate
    assert reloaded.requests.response_size.mean == 2405000.0
    assert reloaded.requests.output_multimodal.video.duration.mean == 5.04
    assert reloaded.throughput.output_video_rate.units == "videos/s"


def test_output_only_generation_workload_validates_and_roundtrips():
    data = _report_data(
        {
            "response_size": _stat("bytes", 514000.0),
            "output_multimodal": {
                "image": {
                    "count": _stat("count", 1.0),
                    "filesize": _stat("bytes", 512000.0),
                    "pixels": _stat("pixels", 1048576.0),
                    "aspect_ratio": _stat("ratio", 1.0),
                }
            },
        },
        {"output_image_rate": _stat("images/s", 3.2)},
        version="0.2.2",
        kind="benchmark-report",
    )
    report = load_artifact(data)
    assert type(report) is BenchmarkReportV02
    assert report.dump() == load_benchmark_report(data).dump()

    dumped_agg = report.dump()["results"]["request_performance"]["aggregate"]
    assert "multimodal" not in dumped_agg["requests"]
    assert dumped_agg["requests"]["response_size"]["mean"] == 514000.0
    assert dumped_agg["requests"]["output_multimodal"]["image"]["pixels"]["mean"] == (
        1048576.0
    )
    assert dumped_agg["throughput"]["output_image_rate"]["units"] == "images/s"


def test_request_side_duration_on_video():
    report = _report({"multimodal": {"video": {"duration": _stat("ms", 4000.0)}}})
    video = report.results.request_performance.aggregate.requests.multimodal.video
    assert video.duration.mean == 4000.0


def test_report_without_response_media_still_validates():
    report = _report(
        {"multimodal": {"image": {"count": _stat("count", 2.0)}}},
        {"image_rate": _stat("images/s", 24.0)},
    )
    aggregate = report.results.request_performance.aggregate
    assert aggregate.requests.response_size is None
    assert aggregate.requests.output_multimodal is None
    assert aggregate.throughput.output_image_rate is None
    assert aggregate.throughput.output_video_rate is None
    assert aggregate.throughput.output_audio_rate is None
    dumped = report.dump()["results"]["request_performance"]["aggregate"]
    assert "response_size" not in dumped["requests"]
    assert "output_multimodal" not in dumped["requests"]
    for key in ("output_image_rate", "output_video_rate", "output_audio_rate"):
        assert key not in dumped["throughput"]


@pytest.mark.parametrize("units", ["bytes", "MB", "GiB"])
def test_response_size_memory_units_accepted(units):
    AggregateRequests(total=1, response_size=_stat(units))


@pytest.mark.parametrize("units", ["queries/s", "count", "s"])
def test_response_size_wrong_units_rejected(units):
    with pytest.raises(
        ValidationError, match=f'Invalid units "{units}" for "response_size"'
    ):
        AggregateRequests(total=1, response_size=_stat(units))


@pytest.mark.parametrize(
    "field, units",
    [
        ("image_rate", "images/s"),
        ("video_rate", "videos/s"),
        ("audio_rate", "audios/s"),
        ("output_image_rate", "images/s"),
        ("output_video_rate", "videos/s"),
        ("output_audio_rate", "audios/s"),
    ],
)
def test_media_rate_units_accepted(field, units):
    AggregateThroughput(**{field: _stat(units)})


@pytest.mark.parametrize(
    "field, units",
    [
        ("image_rate", "videos/s"),
        ("image_rate", "audios/s"),
        ("video_rate", "images/s"),
        ("video_rate", "audios/s"),
        ("audio_rate", "images/s"),
        ("audio_rate", "videos/s"),
        ("output_image_rate", "queries/s"),
        ("output_image_rate", "videos/s"),
        ("output_image_rate", "audios/s"),
        ("output_video_rate", "tokens/s"),
        ("output_video_rate", "images/s"),
        ("output_video_rate", "audios/s"),
        ("output_audio_rate", "s"),
        ("output_audio_rate", "images/s"),
        ("output_audio_rate", "videos/s"),
    ],
)
def test_media_rate_wrong_units_rejected(field, units):
    with pytest.raises(ValidationError, match=f'Invalid units "{units}" for "{field}"'):
        AggregateThroughput(**{field: _stat(units)})


@pytest.mark.parametrize(
    "model, field, units",
    [
        (ImagePayloadStats, "count", "pixels"),
        (ImagePayloadStats, "pixels", "count"),
        (VideoPayloadStats, "count", "pixels"),
        (VideoPayloadStats, "pixels", "count"),
        (VideoPayloadStats, "frames", "pixels"),
        (AudioPayloadStats, "count", "pixels"),
    ],
)
def test_payload_quantity_units_strict(model, field, units):
    with pytest.raises(ValidationError, match=f'Invalid units "{units}" for "{field}"'):
        model(**{field: _stat(units)})


@pytest.mark.parametrize("units", ["s", "ms"])
def test_video_duration_time_units_accepted(units):
    VideoPayloadStats(duration=_stat(units))


@pytest.mark.parametrize("units", ["bytes", "count", "videos/s"])
def test_video_duration_wrong_units_rejected(units):
    with pytest.raises(
        ValidationError, match=f'Invalid units "{units}" for "duration"'
    ):
        VideoPayloadStats(duration=_stat(units))


def test_output_multimodal_wrong_units_rejected():
    with pytest.raises(ValidationError, match='Invalid units "count" for "duration"'):
        AggregateRequests(
            total=1, output_multimodal={"video": {"duration": _stat("count")}}
        )


def test_output_multimodal_unknown_modality_rejected():
    with pytest.raises(ValidationError) as excinfo:
        AggregateRequests(
            total=1, output_multimodal={"text": {"count": _stat("count")}}
        )
    assert [e["loc"] for e in excinfo.value.errors()] == [("output_multimodal", "text")]


def test_example_report_carries_response_media():
    report = BenchmarkReportV02(**yaml.safe_load(EXAMPLE.read_text()))
    aggregate = report.results.request_performance.aggregate
    assert aggregate.requests.response_size.units == "bytes"
    assert aggregate.requests.output_multimodal.video.duration.units == "s"
    assert aggregate.throughput.output_video_rate.units == "videos/s"

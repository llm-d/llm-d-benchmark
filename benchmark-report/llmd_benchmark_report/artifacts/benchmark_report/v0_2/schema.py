"""
Benchmark report v0.2.x

This module implements the whole 0.2 line. VERSION is the revision the
converters declare; a report that embeds a field of a later revision declares
that revision instead (metrics_processor._declare_version). Revisions only add
optional fields, so a report written against an earlier 0.2 revision validates
here unchanged.

Revision history:

  - 0.2.1: optional multi-modal payload statistics (image / video / audio) on
    the request aggregates; optional engine and router serving signals on the
    observability time series (scheduler queue depth, prefix-cache
    effectiveness, token counters, router pool state); optional treatment
    grouping on the workload metadata.
  - 0.2.2: optional autoscaling signals on the observability time series
    (router in-flight load, running requests, flow-control queue and
    saturation, request and error counters; engine finished requests),
    desired / ready replicas per controller, the load generator's offered
    load and SLO attainment by send time, and optional response-side media
    statistics (`response_size`, `output_multimodal`,
    `output_{image,video,audio}_rate`, and `VideoPayloadStats.duration`).
"""

import datetime
from typing import Any, Annotated, ClassVar, Literal
from enum import StrEnum, auto

from pydantic import BaseModel, Discriminator, Field, model_validator

from ...base import Artifact, ValidationIssue

# These moved to the shared header. The `as` re-exports them for importers of
# this module, which strict type checkers otherwise refuse.
from ...base import MODEL_CONFIG as MODEL_CONFIG
from ...base import Run as Run
from ...base import RunTime as RunTime
from ...registry import register
from ..base import (
    BenchmarkReport,
    Units,
    UnitsValidatedModel,
    UNITS_QUANTITY,
    UNITS_PORTION,
    UNITS_RATIO,
    UNITS_TIME,
    UNITS_MEMORY,
    UNITS_GEN_LATENCY,
    UNITS_GEN_THROUGHPUT,
    UNITS_REQUEST_THROUGHPUT,
    UNITS_POWER,
)
from .components import COMPONENTS

# BenchmarkReport schema version
VERSION = "0.2.1"

###############################################################################
# Stack details
###############################################################################


class ComponentMetadata(BaseModel):
    """Component metadata."""

    model_config = MODEL_CONFIG.copy()

    schema_version: str = "0.0.1"
    """Schema version for the component."""
    label: str
    """Unique name for this particular component."""
    cfg_id: str
    """Configuration ID, a hash of this component's configuration."""
    description: str | None = None
    """Description of this component."""


class ComponentNative(BaseModel):
    """Component configuration in native format."""

    model_config = MODEL_CONFIG.copy()

    args: dict[str, Any] | None = None
    """Command line arguments."""
    envars: dict[str, Any] | None = None
    """Environment variables."""
    config: Any | None = None
    """Configuration file details."""


class Component(BaseModel):
    """Component details."""

    model_config = MODEL_CONFIG.copy()

    metadata: ComponentMetadata
    """Component metadata."""
    standardized: Annotated[COMPONENTS, Discriminator("kind")]
    """Component configuration details in standardized format."""
    native: ComponentNative
    """Component configuration in native format."""


###############################################################################
# Experimental workload
###############################################################################


class LoadMetadata(BaseModel):
    """Workload metadata."""

    model_config = MODEL_CONFIG.copy()

    schema_version: str = "0.0.1"
    """Version of workload description schema."""
    cfg_id: str | None = None
    """Configuration ID, a hash of the workload configuration."""
    description: str | None = None
    """Descriptin of workload."""
    treatment: str | None = None
    """Name of the experiment treatment that produced this result set."""
    treatment_group: str | None = None
    """Group the treatment ran in; members of a group run concurrently."""
    concurrent_with: list[str] | None = None
    """Treatments that ran at the same time, against the same endpoint.

    Non-empty means the metrics here reflect the combined load of those
    treatments rather than this workload in isolation.
    """


class Distribution(StrEnum):
    """Distribution type.

    Attributes
        FIXED: str
            Length is a fixed value.
        GAUSSIAN: str
            Gaussian distribution, with a mean and standard deviation.
        UNIFORM: str
            Uniform distribution between a minimum and maximum value.
        OTHER: str
            An otherwise undefined distribution.
    """

    FIXED = auto()
    GAUSSIAN = auto()
    UNIFORM = auto()
    OTHER = auto()


class SequenceLength(BaseModel):
    """Sequence length."""

    model_config = MODEL_CONFIG.copy()

    distribution: Distribution
    """Sequence length distribution type."""
    value: int | float = Field(..., ge=0)
    """Primary value."""
    std_dev: float | None = Field(None, ge=0)
    """Standard deviation (if Gaussian)."""
    min: int | None = Field(None, ge=0)
    """Minimum value."""
    max: int | None = Field(None, ge=1)
    """Maximum value."""


class LoadPrefix(BaseModel):
    """Input sequence prefix details."""

    model_config = MODEL_CONFIG.copy()

    prefix_len: SequenceLength
    """Length of common prefix."""
    num_groups: int = Field(..., ge=1)
    """Number of groups of "users" that share common prefixes."""
    num_users_per_group: int = Field(..., ge=1)
    """Number of users per group."""
    num_prefixes: int = Field(..., ge=1)
    """Number of common prefixes within a group."""


class MultiTurn(BaseModel):
    """Multi-turn request configuration."""

    model_config = MODEL_CONFIG.copy()

    enabled: bool = True
    """Multi-turn requests are enabled."""
    max_turns: SequenceLength | None = None
    """Maximum number of requests per session."""


class LoadSource(StrEnum):
    """How input tokens are generated.

    Attributes
        RANDOM: str
            Tokens are randomly generated from vocabulary.
        SAMPLED: str
            Tokens are sampled from some data.
        UNKNOWN: str
            The source of tokens used is unknown.
    """

    RANDOM = auto()
    SAMPLED = auto()
    UNKNOWN = auto()


class LoadStandardized(BaseModel):
    """Workload generator configuration details in standardized format."""

    model_config = MODEL_CONFIG.copy()

    tool: str
    """Particular tool used for this component."""
    tool_version: str
    """Version of tool."""
    parallelism: int = Field(1, ge=1)
    """Number of parallel workload generators."""
    source: LoadSource
    """How input tokens are generated."""
    stage: int = Field(0, ge=0)
    """Workload stage number (if multi-stage)."""
    input_seq_len: SequenceLength
    """Input sequence length."""
    output_seq_len: SequenceLength | None = None
    """Output sequence length (if enforced)."""
    prefix: LoadPrefix | None = None
    """Input sequence prefix details."""
    multi_turn: MultiTurn | None = None
    """Multi-turn request configuration."""
    rate_qps: float | None = Field(None, gt=0)
    """Request rate, in queries per second."""
    concurrency: int | float | None = Field(None, ge=1)
    """Request concurrency."""

    @model_validator(mode="after")
    def check_concurrency(self):
        """Concurrency must be an integer, unless value is infinite."""
        if isinstance(self.concurrency, float):
            if self.concurrency != float("inf"):
                raise ValueError("concurrency must be integer or .inf")
        return self


class LoadNative(BaseModel):
    """Workload generator configuration in native format."""

    model_config = MODEL_CONFIG.copy()

    args: dict[str, Any] | None = None
    """Command line arguments."""
    envars: dict[str, Any] | None = None
    """Environment variables."""
    config: Any | None = None
    """Configuration file details."""


# ------------------------------------------------------------------------------
# Root for load
# ------------------------------------------------------------------------------


class Load(BaseModel):
    """Experimental workload details."""

    model_config = MODEL_CONFIG.copy()

    metadata: LoadMetadata
    """Workload metadata."""
    standardized: LoadStandardized
    """Workload generator configuration details in standardized format."""
    native: LoadNative
    """Workload generator configuration in native format."""


###############################################################################
# Request-level metrics
###############################################################################

# ------------------------------------------------------------------------------
# Aggregate request performance
# ------------------------------------------------------------------------------


class Statistics(BaseModel):
    """Statistical information about a property."""

    units: Units
    mean: float
    mode: float | int | None = None
    stddev: float | None = Field(None, ge=0)
    min: float | int | None = None
    p0p1: float | int | None = None
    p1: float | int | None = None
    p5: float | int | None = None
    p10: float | int | None = None
    p25: float | int | None = None
    p50: float | int | None = None  # This is the same as median
    p75: float | int | None = None
    p90: float | int | None = None
    p95: float | int | None = None
    p99: float | int | None = None
    p99p9: float | int | None = None
    max: float | int | None = None


###############################################################################
# Per-modality payload statistics
#
# Single-inheritance hierarchy so that fields shared across modalities are
# declared exactly once:
#
#   MediaPayloadStats        count, filesize              (all modalities)
#     └─ VisualPayloadStats  + pixels, aspect_ratio       (image, video)
#         ├─ ImagePayloadStats
#         └─ VideoPayloadStats  + frames, duration
#     └─ AudioPayloadStats   + duration
#
# The same classes describe request media (AggregateRequests.multimodal) and
# response media (AggregateRequests.output_multimodal).
#
# Adding a modality is a new leaf class plus one field on MultiModalRequests.
###############################################################################


class MediaPayloadStats(UnitsValidatedModel):
    """Payload statistics shared by every media modality.

    All fields are distributions over individual media instances: the ones the
    client sent under ``multimodal`` (request media), the ones the server
    returned under ``output_multimodal`` (response media). A statistic covers
    only the instances it could be measured on: a returned URL has no filesize,
    so it is left out of ``filesize`` but still counted in ``count``.
    """

    model_config = MODEL_CONFIG.copy()

    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {
        "count": [Units.COUNT],
        "filesize": UNITS_MEMORY,
    }

    count: Statistics | None = None
    """Number of media instances of this modality per request."""
    filesize: Statistics | None = None
    """Encoded size per media instance."""


class VisualPayloadStats(MediaPayloadStats):
    """Payload statistics common to pixel-based modalities (image and video)."""

    model_config = MODEL_CONFIG.copy()

    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {
        "pixels": [Units.PIXELS],
        "aspect_ratio": UNITS_RATIO,
    }

    pixels: Statistics | None = None
    """Pixel count per media instance (height x width, summed over frames)."""
    aspect_ratio: Statistics | None = None
    """Aspect ratio (width / height) per media instance."""


class ImagePayloadStats(VisualPayloadStats):
    """Image payload statistics."""

    model_config = MODEL_CONFIG.copy()


class VideoPayloadStats(VisualPayloadStats):
    """Video payload statistics."""

    model_config = MODEL_CONFIG.copy()

    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {
        "frames": [Units.COUNT],
        "duration": UNITS_TIME,
    }

    frames: Statistics | None = None
    """Number of frames per video instance."""
    duration: Statistics | None = None
    """Duration per video instance."""


class AudioPayloadStats(MediaPayloadStats):
    """Audio payload statistics."""

    model_config = MODEL_CONFIG.copy()

    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {"duration": UNITS_TIME}

    duration: Statistics | None = None
    """Duration per audio instance."""


class MultiModalRequests(BaseModel):
    """Per-modality media payload statistics, for request or response media."""

    model_config = MODEL_CONFIG.copy()

    image: ImagePayloadStats | None = None
    """Image payload statistics."""
    video: VideoPayloadStats | None = None
    """Video payload statistics."""
    audio: AudioPayloadStats | None = None
    """Audio payload statistics."""


class AggregateRequests(UnitsValidatedModel):
    """Request statistics."""

    model_config = MODEL_CONFIG.copy()

    # Declarative rules for payload-size fields; the earlier fields keep
    # their hand-written check below.
    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {
        "request_size": UNITS_MEMORY,
        "response_size": UNITS_MEMORY,
    }

    total: int = Field(..., ge=0)
    """Total number of requests sent."""
    failures: int | None = Field(None, ge=0)
    """Number of requests which responded with an error."""
    incomplete: int | None = Field(None, ge=0)
    """Number of requests which were not completed."""
    input_length: Statistics | None = None
    """Input sequence length."""
    output_length: Statistics | None = None
    """Output sequence length."""
    request_size: Statistics | None = None
    """Total encoded request size, including all media payloads."""
    response_size: Statistics | None = None
    """Total encoded response size, including all media payloads."""
    multimodal: MultiModalRequests | None = None
    """Per-modality payload statistics of the media the client sent (request media)."""
    output_multimodal: MultiModalRequests | None = None
    """Per-modality payload statistics of the media the server returned (response media)."""

    @model_validator(mode="after")
    def check_units(self):
        if self.input_length and self.input_length.units not in UNITS_QUANTITY:
            raise ValueError(
                f'Invalid units "{self.input_length.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if self.output_length and self.output_length.units not in UNITS_QUANTITY:
            raise ValueError(
                f'Invalid units "{self.output_length.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        return self


class AggregateLatency(BaseModel):
    """Aggregate response latency performance metrics."""

    model_config = MODEL_CONFIG.copy()

    time_to_first_token: Statistics | None = None
    """Time to generate the first token (TTFT)."""
    normalized_time_per_output_token: Statistics | None = None
    """Typical time to generate an output token, including first (NTPOT)."""
    # NOTE: TPOT and ITL can be terms for the same quantity, but can also have
    # different meanings within a tool. Care must be taken when choosing which
    # quantity to use, especially when comparing results across different tools.
    #
    # From GKE
    # https://cloud.google.com/kubernetes-engine/docs/concepts/machine-learning/inference
    # TPOT is calculated across the entire request
    # TPOT = (request_latency - time_to_first_token) / (total_output_tokens - 1)
    # ITL is measured between consecutive output tokens, and those results
    # aggregated to produce statistics.
    #
    # vLLM's benchmarking tools
    # https://github.com/vllm-project/vllm/issues/6531#issuecomment-2684695288
    # Obtaining TPOT statistics appears consistent with GKE definition, but
    # ITL is calculated across multiple requests.
    time_per_output_token: Statistics | None = None
    """Time to generate an output token, excluding first (TPOT, may differ from ITL depending on tool)."""
    inter_token_latency: Statistics | None = None
    """Latency between generated tokens, excluding first (ITL, may differ from TPOT depending on tool)."""
    request_latency: Statistics | None = None
    """End-to-end request latency."""

    @model_validator(mode="after")
    def check_units(self):
        if (
            self.time_to_first_token
            and self.time_to_first_token.units not in UNITS_TIME
        ):
            raise ValueError(
                f'Invalid units "{self.time_to_first_token.units}", must be'
                f" one of: {' '.join(UNITS_TIME)}"
            )
        if (
            self.normalized_time_per_output_token
            and self.normalized_time_per_output_token.units not in UNITS_GEN_LATENCY
        ):
            raise ValueError(
                f'Invalid units "{self.normalized_time_per_output_token.units}"'
                f", must be one of: {' '.join(UNITS_GEN_LATENCY)}"
            )
        if (
            self.time_per_output_token
            and self.time_per_output_token.units not in UNITS_GEN_LATENCY
        ):
            raise ValueError(
                f'Invalid units "{self.time_per_output_token.units}", must be'
                f" one of: {' '.join(UNITS_GEN_LATENCY)}"
            )
        if (
            self.inter_token_latency
            and self.inter_token_latency.units not in UNITS_GEN_LATENCY
        ):
            raise ValueError(
                f'Invalid units "{self.inter_token_latency.units}", must be'
                f" one of: {' '.join(UNITS_GEN_LATENCY)}"
            )
        if self.request_latency and self.request_latency.units not in UNITS_TIME:
            raise ValueError(
                f'Invalid units "{self.request_latency.units}", must be'
                f" one of: {' '.join(UNITS_TIME)}"
            )
        return self


class AggregateThroughput(UnitsValidatedModel):
    """Aggregate response throughput performance metrics."""

    model_config = MODEL_CONFIG.copy()

    # Declarative per-modality rules for media throughput fields; the earlier
    # fields keep their hand-written check below.
    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {
        "image_rate": [Units.IMAGE_PER_S],
        "video_rate": [Units.VIDEO_PER_S],
        "audio_rate": [Units.AUDIO_PER_S],
        "output_image_rate": [Units.IMAGE_PER_S],
        "output_video_rate": [Units.VIDEO_PER_S],
        "output_audio_rate": [Units.AUDIO_PER_S],
    }

    input_token_rate: Statistics | None = None
    """Input token rate."""
    output_token_rate: Statistics | None = None
    """Output token rate."""
    total_token_rate: Statistics | None = None
    """Total token rate (input + output)."""
    request_rate: Statistics | None = None
    """Request (query) processing rate."""
    image_rate: Statistics | None = None
    """Rate of images sent in requests (request media)."""
    video_rate: Statistics | None = None
    """Rate of videos sent in requests (request media)."""
    audio_rate: Statistics | None = None
    """Rate of audio clips sent in requests (request media)."""
    output_image_rate: Statistics | None = None
    """Rate of images returned in responses (response media)."""
    output_video_rate: Statistics | None = None
    """Rate of videos returned in responses (response media)."""
    output_audio_rate: Statistics | None = None
    """Rate of audio clips returned in responses (response media)."""

    @model_validator(mode="after")
    def check_units(self):
        if (
            self.input_token_rate
            and self.input_token_rate.units not in UNITS_GEN_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.input_token_rate.units}", must be'
                f" one of: {' '.join(UNITS_GEN_THROUGHPUT)}"
            )
        if (
            self.output_token_rate
            and self.output_token_rate.units not in UNITS_GEN_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.output_token_rate.units}"'
                f", must be one of: {' '.join(UNITS_GEN_THROUGHPUT)}"
            )
        if (
            self.total_token_rate
            and self.total_token_rate.units not in UNITS_GEN_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.total_token_rate.units}", must be'
                f" one of: {' '.join(UNITS_GEN_THROUGHPUT)}"
            )
        if (
            self.request_rate
            and self.request_rate.units not in UNITS_REQUEST_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.request_rate.units}", must be'
                f" one of: {' '.join(UNITS_REQUEST_THROUGHPUT)}"
            )
        return self


class AggregateRequestPerformance(BaseModel):
    """Aggregate performance metrics."""

    model_config = MODEL_CONFIG.copy()

    requests: AggregateRequests | None = None
    """Aggregate request details."""
    latency: AggregateLatency | None = None
    """Aggregate response latency performance metrics."""
    throughput: AggregateThroughput | None = None
    """Aggregate response throughput performance metrics."""


# ------------------------------------------------------------------------------
# Time series request performance
# ------------------------------------------------------------------------------


class TimeSeriesPoint(BaseModel):
    """Time series data point."""

    model_config = MODEL_CONFIG.copy()

    ts: datetime.datetime
    """ISO-8601 timestamp."""
    value: str | float | int | bool | None = None
    """Value for datapoint."""
    mean: float | None = None
    mode: float | int | None = None
    stddev: float | None = Field(None, ge=0)
    min: float | int | None = None
    p0p1: float | int | None = None
    p1: float | int | None = None
    p5: float | int | None = None
    p10: float | int | None = None
    p25: float | int | None = None
    p50: float | int | None = None  # This is the same as median
    p75: float | int | None = None
    p90: float | int | None = None
    p95: float | int | None = None
    p99: float | int | None = None
    p99p9: float | int | None = None
    max: float | int | None = None


class TimeSeriesData(BaseModel):
    """Time series data."""

    model_config = MODEL_CONFIG.copy()

    units: Units
    """Units for time series."""
    series: list[TimeSeriesPoint]
    """Time series data points."""


class TimeSeriesLatency(BaseModel):
    """Time series latency metrics."""

    model_config = MODEL_CONFIG.copy()

    time_to_first_token: TimeSeriesData | None = None
    """Time to generate the first token (TTFT)."""
    normalized_time_per_output_token: TimeSeriesData | None = None
    """Typical time to generate an output token, including first (NTPOT)."""
    time_per_output_token: TimeSeriesData | None = None
    """Time to generate an output token, excluding first (TPOT, may differ from ITL depending on tool)."""
    inter_token_latency: TimeSeriesData | None = None
    """Latency between generated tokens, excluding first (ITL, may differ from TPOT depending on tool)."""
    request_latency: TimeSeriesData | None = None
    """End-to-end request latency."""

    @model_validator(mode="after")
    def check_units(self):
        if (
            self.time_to_first_token
            and self.time_to_first_token.units not in UNITS_TIME
        ):
            raise ValueError(
                f'Invalid units "{self.time_to_first_token.units}", must be'
                f" one of: {' '.join(UNITS_TIME)}"
            )
        if (
            self.normalized_time_per_output_token
            and self.normalized_time_per_output_token.units not in UNITS_GEN_LATENCY
        ):
            raise ValueError(
                f'Invalid units "{self.normalized_time_per_output_token.units}"'
                f", must be one of: {' '.join(UNITS_GEN_LATENCY)}"
            )
        if (
            self.time_per_output_token
            and self.time_per_output_token.units not in UNITS_GEN_LATENCY
        ):
            raise ValueError(
                f'Invalid units "{self.time_per_output_token.units}", must be'
                f" one of: {' '.join(UNITS_GEN_LATENCY)}"
            )
        if (
            self.inter_token_latency
            and self.inter_token_latency.units not in UNITS_GEN_LATENCY
        ):
            raise ValueError(
                f'Invalid units "{self.inter_token_latency.units}", must be'
                f" one of: {' '.join(UNITS_GEN_LATENCY)}"
            )
        if self.request_latency and self.request_latency.units not in UNITS_TIME:
            raise ValueError(
                f'Invalid units "{self.request_latency.units}", must be'
                f" one of: {' '.join(UNITS_TIME)}"
            )
        return self


class TimeSeriesThroughput(BaseModel):
    """Time series throughput metrics."""

    model_config = MODEL_CONFIG.copy()

    units: Units = Units.TOKEN_PER_S

    input_token_rate: TimeSeriesData | None = None
    """Input token rate."""
    output_token_rate: TimeSeriesData | None = None
    """Output token rate."""
    total_token_rate: TimeSeriesData | None = None
    """Total token rate (input + output)."""
    request_rate: TimeSeriesData | None = None
    """Request (query) processing rate."""

    @model_validator(mode="after")
    def check_units(self):
        if (
            self.input_token_rate
            and self.input_token_rate.units not in UNITS_GEN_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.input_token_rate.units}", must be'
                f" one of: {' '.join(UNITS_GEN_THROUGHPUT)}"
            )
        if (
            self.output_token_rate
            and self.output_token_rate.units not in UNITS_GEN_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.output_token_rate.units}"'
                f", must be one of: {' '.join(UNITS_GEN_THROUGHPUT)}"
            )
        if (
            self.total_token_rate
            and self.total_token_rate.units not in UNITS_GEN_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.total_token_rate.units}", must be'
                f" one of: {' '.join(UNITS_GEN_THROUGHPUT)}"
            )
        if (
            self.request_rate
            and self.request_rate.units not in UNITS_REQUEST_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.request_rate.units}", must be'
                f" one of: {' '.join(UNITS_REQUEST_THROUGHPUT)}"
            )
        return self


class TimeSeriesRequestPerformance(BaseModel):
    """Time series performance metrics."""

    model_config = MODEL_CONFIG.copy()

    latency: TimeSeriesLatency | None = None
    """Time series latency metrics."""
    throughput: TimeSeriesThroughput | None = None
    """Time series throughput metrics."""


# ------------------------------------------------------------------------------
# Root for request performance
# ------------------------------------------------------------------------------


class RequestPerformance(BaseModel):
    """Request-level performance metrics."""

    model_config = MODEL_CONFIG.copy()

    aggregate: AggregateRequestPerformance | None = None
    """Aggregate performance metrics."""
    time_series: TimeSeriesRequestPerformance | None = None
    """Time series metrics."""


###############################################################################
# Observability metrics
###############################################################################


class ResourceMetrics(BaseModel):
    """Resource utilization metrics for a component."""

    model_config = MODEL_CONFIG.copy()

    kv_cache_usage: Statistics | None = None
    """KV cache usage percentage."""
    cache_hit_rate: Statistics | None = None
    """Prefix cache hit rate percentage."""
    gpu_cache_usage: Statistics | None = None
    """GPU cache usage percentage."""
    cpu_cache_usage: Statistics | None = None
    """CPU cache usage percentage."""
    gpu_memory_usage: Statistics | None = None
    """GPU memory usage."""
    cpu_memory_usage: Statistics | None = None
    """CPU/RAM memory usage."""
    storage_usage: Statistics | None = None
    """Storage usage."""
    gpu_utilization: Statistics | None = None
    """GPU compute utilization percentage."""
    cpu_utilization: Statistics | None = None
    """CPU utilization percentage."""
    power_consumption: Statistics | None = None
    """Power consumption."""
    running_requests: Statistics | None = None
    """Number of currently running requests."""
    waiting_requests: Statistics | None = None
    """Number of requests waiting in queue."""
    swapped_requests: Statistics | None = None
    """Number of swapped out requests."""
    preemptions: Statistics | None = None
    """Number of request preemptions due to memory pressure."""

    @model_validator(mode="after")
    def check_units(self):
        if self.kv_cache_usage and self.kv_cache_usage.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.kv_cache_usage.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.cache_hit_rate and self.cache_hit_rate.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.cache_hit_rate.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.gpu_cache_usage and self.gpu_cache_usage.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.gpu_cache_usage.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.cpu_cache_usage and self.cpu_cache_usage.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.cpu_cache_usage.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.gpu_memory_usage and self.gpu_memory_usage.units not in UNITS_MEMORY:
            raise ValueError(
                f'Invalid units "{self.gpu_memory_usage.units}", must be one of:'
                f" {' '.join(UNITS_MEMORY)}"
            )
        if self.cpu_memory_usage and self.cpu_memory_usage.units not in UNITS_MEMORY:
            raise ValueError(
                f'Invalid units "{self.cpu_memory_usage.units}", must be one of:'
                f" {' '.join(UNITS_MEMORY)}"
            )
        if self.storage_usage and self.storage_usage.units not in UNITS_MEMORY:
            raise ValueError(
                f'Invalid units "{self.storage_usage.units}", must be one of:'
                f" {' '.join(UNITS_MEMORY)}"
            )
        if self.gpu_utilization and self.gpu_utilization.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.gpu_utilization.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.cpu_utilization and self.cpu_utilization.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.cpu_utilization.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.power_consumption and self.power_consumption.units not in UNITS_POWER:
            raise ValueError(
                f'Invalid units "{self.power_consumption.units}", must be one of:'
                f" {' '.join(UNITS_POWER)}"
            )
        if self.running_requests and self.running_requests.units not in UNITS_QUANTITY:
            raise ValueError(
                f'Invalid units "{self.running_requests.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if self.waiting_requests and self.waiting_requests.units not in UNITS_QUANTITY:
            raise ValueError(
                f'Invalid units "{self.waiting_requests.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if self.swapped_requests and self.swapped_requests.units not in UNITS_QUANTITY:
            raise ValueError(
                f'Invalid units "{self.swapped_requests.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if self.preemptions and self.preemptions.units not in UNITS_QUANTITY:
            raise ValueError(
                f'Invalid units "{self.preemptions.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        return self


class TimeSeriesResourceMetrics(UnitsValidatedModel):
    """Time series resource utilization metrics."""

    model_config = MODEL_CONFIG.copy()

    # Declarative rules for the engine and router serving signals added in
    # 0.2.1; the hardware fields keep their hand-written check below.
    # Counter-derived rates are percent, not fraction, because
    # compute_ratio_series emits num/den*100.
    UNIT_RULES: ClassVar[dict[str, list[Units]]] = {
        "num_requests_running": UNITS_QUANTITY,
        "num_requests_waiting": UNITS_QUANTITY,
        "num_preemptions": UNITS_QUANTITY,
        "prefix_cache_queries": UNITS_QUANTITY,
        "prefix_cache_hits": UNITS_QUANTITY,
        "prefix_cache_hit_rate": UNITS_PORTION,
        "external_prefix_cache_queries": UNITS_QUANTITY,
        "external_prefix_cache_hits": UNITS_QUANTITY,
        "external_prefix_cache_hit_rate": UNITS_PORTION,
        "prompt_tokens": UNITS_QUANTITY,
        "generation_tokens": UNITS_QUANTITY,
        "kv_offload_store_bytes": UNITS_MEMORY,
        "kv_offload_load_bytes": UNITS_MEMORY,
        "kv_offload_store_time": UNITS_TIME,
        "kv_offload_load_time": UNITS_TIME,
        "pool_avg_kv_cache_utilization": UNITS_PORTION,
        "pool_avg_queue_size": UNITS_QUANTITY,
        "pool_avg_running_requests": UNITS_QUANTITY,
        "pool_ready_pods": UNITS_QUANTITY,
        "request_success": UNITS_QUANTITY,
        "epp_inflight_requests": UNITS_QUANTITY,
        "epp_inflight_tokens": UNITS_QUANTITY,
        "epp_request_running": UNITS_QUANTITY,
        "epp_flow_control_queue_size": UNITS_QUANTITY,
        "epp_flow_control_pool_saturation": UNITS_RATIO,
        "epp_requests": UNITS_QUANTITY,
        "epp_request_errors": UNITS_QUANTITY,
        "desired_replicas": UNITS_QUANTITY,
        "ready_replicas": UNITS_QUANTITY,
        "requests_sent": UNITS_QUANTITY,
        "requests_errored": UNITS_QUANTITY,
        "requests_errored_at_end": UNITS_QUANTITY,
        "offered_request_rate": UNITS_REQUEST_THROUGHPUT,
        "offered_input_token_rate": UNITS_GEN_THROUGHPUT,
        "offered_output_budget_rate": UNITS_GEN_THROUGHPUT,
        "slo_attainment": UNITS_PORTION,
    }

    kv_cache_usage: TimeSeriesData | None = None
    """KV cache usage percentage over time."""
    gpu_cache_usage: TimeSeriesData | None = None
    """GPU cache usage percentage over time."""
    cpu_cache_usage: TimeSeriesData | None = None
    """CPU cache usage percentage over time."""
    gpu_memory_usage: TimeSeriesData | None = None
    """GPU memory usage over time."""
    cpu_memory_usage: TimeSeriesData | None = None
    """CPU/RAM memory usage over time."""
    storage_usage: TimeSeriesData | None = None
    """Storage usage over time."""
    gpu_utilization: TimeSeriesData | None = None
    """GPU compute utilization percentage over time."""
    cpu_utilization: TimeSeriesData | None = None
    """CPU utilization percentage over time."""
    power_consumption: TimeSeriesData | None = None
    """Power consumption over time."""
    num_requests_running: TimeSeriesData | None = None
    """Requests actively decoding on the engine over time."""
    num_requests_waiting: TimeSeriesData | None = None
    """Requests queued ahead of the engine over time."""
    num_preemptions: TimeSeriesData | None = None
    """Cumulative scheduler preemptions over time."""
    prefix_cache_queries: TimeSeriesData | None = None
    """Cumulative tokens looked up in the local prefix cache."""
    prefix_cache_hits: TimeSeriesData | None = None
    """Cumulative tokens served from the local prefix cache."""
    prefix_cache_hit_rate: TimeSeriesData | None = None
    """Local prefix cache hit rate over time."""
    external_prefix_cache_queries: TimeSeriesData | None = None
    """Cumulative tokens looked up in the external (offloaded) prefix cache."""
    external_prefix_cache_hits: TimeSeriesData | None = None
    """Cumulative tokens served from the external prefix cache."""
    external_prefix_cache_hit_rate: TimeSeriesData | None = None
    """External prefix cache hit rate over time."""
    prompt_tokens: TimeSeriesData | None = None
    """Cumulative prompt tokens processed over time."""
    generation_tokens: TimeSeriesData | None = None
    """Cumulative generated tokens over time."""
    kv_offload_store_bytes: TimeSeriesData | None = None
    """Cumulative bytes written from GPU to the offload tier."""
    kv_offload_load_bytes: TimeSeriesData | None = None
    """Cumulative bytes read back from the offload tier to GPU."""
    kv_offload_store_time: TimeSeriesData | None = None
    """Cumulative time spent on GPU-to-offload transfers."""
    kv_offload_load_time: TimeSeriesData | None = None
    """Cumulative time spent on offload-to-GPU transfers."""
    pool_avg_kv_cache_utilization: TimeSeriesData | None = None
    """Router view of mean KV cache utilization across the pool."""
    pool_avg_queue_size: TimeSeriesData | None = None
    """Router view of mean queue depth across the pool."""
    pool_avg_running_requests: TimeSeriesData | None = None
    """Router view of mean running requests across the pool."""
    pool_ready_pods: TimeSeriesData | None = None
    """Endpoints the router considers ready over time."""
    request_success: TimeSeriesData | None = None
    """Cumulative requests the engine finished, summed over every finish reason. Requests the client cancels are not counted."""
    epp_inflight_requests: TimeSeriesData | None = None
    """Router's in-flight requests, summed over its series (endpoints, producers, flows), as a sum() trigger reads them. With P/D disaggregation a request is counted on both its prefill and its decode endpoint."""
    epp_inflight_tokens: TimeSeriesData | None = None
    """Router's in-flight tokens (uncached prompt, optionally plus estimated output), summed over its series. With P/D disaggregation both stages' endpoints are included."""
    epp_request_running: TimeSeriesData | None = None
    """Requests the router has dispatched whose response stream has not ended."""
    epp_flow_control_queue_size: TimeSeriesData | None = None
    """Requests held in the router's flow-control queue."""
    epp_flow_control_pool_saturation: TimeSeriesData | None = None
    """Router's pool saturation, the highest of its per-stage series. 1.0 is the gating set point; above it the pool is oversubscribed."""
    epp_requests: TimeSeriesData | None = None
    """Cumulative requests the router admitted and scheduled to an endpoint."""
    epp_request_errors: TimeSeriesData | None = None
    """Cumulative router request errors, summed over error codes. Includes model-server errors (also counted in epp_requests) and requests rejected before scheduling (not counted there)."""
    desired_replicas: TimeSeriesData | None = None
    """Replicas the controller asks for (spec.replicas) over time."""
    ready_replicas: TimeSeriesData | None = None
    """Ready replicas of the controller over time."""
    requests_sent: TimeSeriesData | None = None
    """Requests the load generator sent per bin (binned by send time)."""
    requests_errored: TimeSeriesData | None = None
    """Of the requests sent in the bin, those that failed."""
    requests_errored_at_end: TimeSeriesData | None = None
    """Failed requests binned by when they ended (aligns error bursts with their cause, e.g. a scale-down)."""
    offered_request_rate: TimeSeriesData | None = None
    """Requests sent per second in the bin: the offered rate for open-loop load, the achieved send rate for closed-loop."""
    offered_input_token_rate: TimeSeriesData | None = None
    """Prompt tokens sent per second in the bin; a failed request, which inference-perf records with no prompt tokens, counts at the run's mean."""
    offered_output_budget_rate: TimeSeriesData | None = None
    """Output tokens requested (max_tokens) per second in the bin: work asked for, not generated."""
    slo_attainment: TimeSeriesData | None = None
    """Share of the bin's requests that met every declared SLO constraint and did not fail. Only with declared constraints; no point for a bin with no requests."""

    @model_validator(mode="after")
    def check_units(self):
        if self.kv_cache_usage and self.kv_cache_usage.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.kv_cache_usage.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.gpu_cache_usage and self.gpu_cache_usage.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.gpu_cache_usage.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.cpu_cache_usage and self.cpu_cache_usage.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.cpu_cache_usage.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.gpu_memory_usage and self.gpu_memory_usage.units not in UNITS_MEMORY:
            raise ValueError(
                f'Invalid units "{self.gpu_memory_usage.units}", must be one of:'
                f" {' '.join(UNITS_MEMORY)}"
            )
        if self.cpu_memory_usage and self.cpu_memory_usage.units not in UNITS_MEMORY:
            raise ValueError(
                f'Invalid units "{self.cpu_memory_usage.units}", must be one of:'
                f" {' '.join(UNITS_MEMORY)}"
            )
        if self.storage_usage and self.storage_usage.units not in UNITS_MEMORY:
            raise ValueError(
                f'Invalid units "{self.storage_usage.units}", must be one of:'
                f" {' '.join(UNITS_MEMORY)}"
            )
        if self.gpu_utilization and self.gpu_utilization.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.gpu_utilization.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.cpu_utilization and self.cpu_utilization.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.cpu_utilization.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        if self.power_consumption and self.power_consumption.units not in UNITS_POWER:
            raise ValueError(
                f'Invalid units "{self.power_consumption.units}", must be one of:'
                f" {' '.join(UNITS_POWER)}"
            )
        return self


class ComponentObservability(BaseModel):
    """Observability metrics for a specific component."""

    model_config = MODEL_CONFIG.copy()

    component_label: str
    """References the component's label from scenario.stack[].metadata.label"""
    replica_id: str | None = None
    """Specific replica/pod identifier (optional, for per-replica metrics)."""
    aggregate: ResourceMetrics | None = None
    """Aggregate resource metrics."""
    time_series: TimeSeriesResourceMetrics | None = None
    """Time series resource metrics."""
    raw_data_path: str | None = None
    """Path to raw metrics data files."""
    graph_path: str | None = None
    """Path to visualization/graph of metrics."""


# ------------------------------------------------------------------------------
# Pod startup times
# ------------------------------------------------------------------------------


class PodStartupInfo(BaseModel):
    """Startup timing information for a single pod."""

    model_config = MODEL_CONFIG.copy()

    name: str
    """Pod name."""
    model: str | None = None
    """Model identifier."""
    role: str | None = None
    """Pod role (e.g., prefill, decode, aggregate)."""
    node: str | None = None
    """Node the pod was scheduled on."""
    creation_timestamp: datetime.datetime | None = None
    """Timestamp when the pod was created."""
    ready_timestamp: datetime.datetime | None = None
    """Timestamp when the pod became ready."""
    startup_seconds: float | None = Field(None, ge=0)
    """Time in seconds from creation to ready."""


class PodStartupTimes(BaseModel):
    """Pod startup times collected during or before the benchmark."""

    model_config = MODEL_CONFIG.copy()

    collected_at: datetime.datetime | None = None
    """Timestamp when startup times were collected."""
    pods: list[PodStartupInfo] | None = None
    """Per-pod startup information."""
    aggregate: Statistics | None = None
    """Aggregate statistics (mean, p50, p99, etc.) across all pod startup times."""
    requester_runtime_aggregate: Statistics | None = None
    """Aggregate statistics across FMA requester pods that became ready during the run."""
    graph_path: str | None = None
    """Path to pod startup times visualization."""


# ------------------------------------------------------------------------------
# Replica status
# ------------------------------------------------------------------------------


class ControllerReplicaStatus(BaseModel):
    """Replica status for a single controller (Deployment or StatefulSet)."""

    model_config = MODEL_CONFIG.copy()

    kind: str
    """Controller kind (e.g., Deployment, StatefulSet)."""
    name: str
    """Controller name."""
    model: str | None = None
    """Model identifier."""
    role: str | None = None
    """Role (e.g., prefill, decode)."""
    desired_replicas: int = Field(..., ge=0)
    """Number of desired replicas."""
    available_replicas: int = Field(..., ge=0)
    """Number of available replicas."""
    ready_replicas: int = Field(..., ge=0)
    """Number of ready replicas."""
    updated_replicas: int | None = Field(None, ge=0)
    """Number of updated replicas."""


class ReplicaStatusSnapshot(BaseModel):
    """A single point-in-time replica status snapshot."""

    model_config = MODEL_CONFIG.copy()

    timestamp: datetime.datetime | None = None
    """Timestamp when this snapshot was taken."""
    namespace: str | None = None
    """Kubernetes namespace."""
    controllers: list[ControllerReplicaStatus] | None = None
    """Per-controller replica status at this point in time."""


class ReplicaStatus(BaseModel):
    """Replica status across controllers, with optional time series and aggregate."""

    model_config = MODEL_CONFIG.copy()

    namespace: str | None = None
    """Kubernetes namespace."""
    timestamp: datetime.datetime | None = None
    """Timestamp of the latest snapshot."""
    controllers: list[ControllerReplicaStatus] | None = None
    """Per-controller replica status (latest snapshot)."""
    time_series: list[ReplicaStatusSnapshot] | None = None
    """Time series of replica status snapshots collected during the benchmark."""
    aggregate_ready_replicas: Statistics | None = None
    """Aggregate statistics (min, max, mean, etc.) of total ready replicas over time."""
    graph_path: str | None = None
    """Path to replica status visualization."""


# ------------------------------------------------------------------------------
# Root for observability
# ------------------------------------------------------------------------------


class Observability(BaseModel):
    """Observability metrics."""

    model_config = MODEL_CONFIG.copy()
    # Keep permissive — real reports include ad-hoc metric keys
    # (e.g. vllm_kv_cache_usage_perc, epp_dispatch_latency) that are
    # not yet formalized in the schema.
    model_config["extra"] = "allow"
    components: list[ComponentObservability] | None = None
    """Per-component observability metrics."""
    drop_rate: Statistics | None = None
    """Request drop rate."""
    pod_startup_times: PodStartupTimes | None = None
    """Pod startup times collected during or before the benchmark."""
    replica_status: ReplicaStatus | None = None
    """Replica status across controllers at a point in time."""

    @model_validator(mode="after")
    def check_units(self):
        if self.drop_rate and self.drop_rate.units not in UNITS_PORTION:
            raise ValueError(
                f'Invalid units "{self.drop_rate.units}", must be one of:'
                f" {' '.join(UNITS_PORTION)}"
            )
        return self


###############################################################################
# Component health
###############################################################################


class ReplicaHealth(BaseModel):
    """Health information for a specific replica."""

    model_config = MODEL_CONFIG.copy()

    replica_id: str
    """Unique identifier for this replica (e.g., pod name)."""
    restarts: int | None = Field(None, ge=0)
    """Number of times this replica restarted during the benchmark."""
    healthy: bool | None = None
    """Healthy status at completion of benchmark."""
    logs: str | None = None
    """Reference to logs for this specific replica."""


class ComponentHealth(BaseModel):
    """Health and reliability metrics for a component during the benchmark."""

    model_config = MODEL_CONFIG.copy()

    component_label: str
    """References the component's label from scenario.stack[].metadata.label"""
    total_restarts: int | None = Field(None, ge=0)
    """Total restarts across all replicas during benchmark."""
    failed_replicas: int | None = Field(None, ge=0)
    """Number of replicas that hand one or more failures during benchmark."""
    replica_health: list[ReplicaHealth] | None = None
    """Per-replica health details."""


###############################################################################
# Session-level metrics
###############################################################################


class SessionRequests(BaseModel):
    """Session-level request statistics."""

    model_config = MODEL_CONFIG.copy()

    total: int = Field(..., ge=0)
    """Total number of sessions."""
    succeeded: int | None = Field(None, ge=0)
    """Number of sessions that completed successfully."""
    failed: int | None = Field(None, ge=0)
    """Number of sessions that failed."""
    total_events: int | None = Field(None, ge=0)
    """Total number of events (requests) across all sessions."""
    total_events_completed: int | None = Field(None, ge=0)
    """Total number of events that completed successfully."""
    total_events_cancelled: int | None = Field(None, ge=0)
    """Total number of events that were cancelled."""
    session_rate: Statistics | None = None
    """Rate of session completions per second."""
    session_duration: Statistics | None = None
    """Distribution of session durations in seconds."""
    events_per_session: Statistics | None = None
    """Distribution of event (request) counts per session."""
    events_cancelled_per_session: Statistics | None = None
    """Distribution of cancelled event counts per session."""
    input_tokens_per_session: Statistics | None = None
    """Distribution of total input tokens consumed per session."""
    output_tokens_per_session: Statistics | None = None
    """Distribution of total output tokens produced per session."""

    @model_validator(mode="after")
    def check_units(self):
        if (
            self.session_rate
            and self.session_rate.units not in UNITS_REQUEST_THROUGHPUT
        ):
            raise ValueError(
                f'Invalid units "{self.session_rate.units}", must be one of:'
                f" {' '.join(UNITS_REQUEST_THROUGHPUT)}"
            )
        if self.session_duration and self.session_duration.units not in UNITS_TIME:
            raise ValueError(
                f'Invalid units "{self.session_duration.units}", must be one of:'
                f" {' '.join(UNITS_TIME)}"
            )
        if (
            self.events_per_session
            and self.events_per_session.units not in UNITS_QUANTITY
        ):
            raise ValueError(
                f'Invalid units "{self.events_per_session.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if (
            self.events_cancelled_per_session
            and self.events_cancelled_per_session.units not in UNITS_QUANTITY
        ):
            raise ValueError(
                f'Invalid units "{self.events_cancelled_per_session.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if (
            self.input_tokens_per_session
            and self.input_tokens_per_session.units not in UNITS_QUANTITY
        ):
            raise ValueError(
                f'Invalid units "{self.input_tokens_per_session.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        if (
            self.output_tokens_per_session
            and self.output_tokens_per_session.units not in UNITS_QUANTITY
        ):
            raise ValueError(
                f'Invalid units "{self.output_tokens_per_session.units}", must be one of:'
                f" {' '.join(UNITS_QUANTITY)}"
            )
        return self


class SessionPerformance(BaseModel):
    """Session-level performance metrics."""

    model_config = MODEL_CONFIG.copy()

    sessions: SessionRequests | None = None
    """Session counts and per-session distributions."""


###############################################################################
# Benchmark Report top-level classes
###############################################################################


class Scenario(BaseModel):
    """Benchmark run details."""

    model_config = MODEL_CONFIG.copy()

    stack: list[Component] | None = None
    """List of components used to build the stack."""
    load: Load | None = None
    """Experimental workload details."""


class Results(BaseModel):
    """Benchmark run details."""

    model_config = MODEL_CONFIG.copy()

    request_performance: RequestPerformance | None = None
    """Request-level performance metrics."""

    session_performance: SessionPerformance | None = None
    """Session-level performance metrics."""

    observability: Observability | None = None
    """Observability metrics."""

    profiling: Any | None = None
    """Profiling results."""

    component_health: list[ComponentHealth] | None = None
    """Component health and reliability metrics during benchmark."""


# ------------------------------------------------------------------------------
# Root class for benchmark report
# ------------------------------------------------------------------------------


@register
class BenchmarkReportV02(BenchmarkReport, Artifact):
    """Base class for a benchmark report."""

    model_config = MODEL_CONFIG.copy()
    model_config["title"] = "Benchmark Report v0.2.x"

    # One model reads the whole 0.2 line.
    VERSIONS: ClassVar[tuple[str, ...]] = ("0.2", "0.2.1", "0.2.2")
    # Written before `kind` existed; every later revision carries it.
    LEGACY_VERSIONS: ClassVar[frozenset[str]] = frozenset({"0.2", "0.2.1"})

    kind: Literal["benchmark-report"]
    """Artifact kind. Reports at 0.2 and 0.2.1 may omit it."""
    version: str = VERSION
    """Version of the schema."""
    run: Run
    """Benchmark run details."""
    scenario: Scenario | None = None
    """Stack configuration and workload details of experiment"""
    results: Results
    """Experiment results."""

    def validate(  # type: ignore[override]
        self, *, complete: bool = False
    ) -> list[ValidationIssue]:
        """Check the rules the schema cannot express. Empty when the report passes.

        The sanity rules always run. ``complete=True`` also requires the parts a
        standalone producer may leave to a later merge (rules ``incomplete-*``),
        so a partial report can be checked on its own.
        """
        # the unit rules still run as pydantic validators at load, #2098 moves them here
        issues = _check_run_and_producer(self)
        issues += _check_results(self.results)
        if complete:
            issues += _check_scenario(self.scenario)
        return issues


# ------------------------------------------------------------------------------
# Rules for BenchmarkReportV02.validate()
# ------------------------------------------------------------------------------

# Every numeric field of Statistics; stddev is already ge=0 in the schema.
_STATISTIC_VALUES = tuple(
    name for name in Statistics.model_fields if name not in ("units", "stddev")
)


# A timestamp without an offset is read as UTC, so a report that mixes naive and
# offset timestamps can still be ordered instead of raising TypeError.
def _as_utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def _issue(rule: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(rule=rule, path=path, message=message)


def _check_run_and_producer(report: BenchmarkReportV02) -> list[ValidationIssue]:
    issues = []
    time = report.run.time
    start = time.start if time else None
    end = time.end if time else None
    if start is None:
        issues.append(
            _issue("run-time-missing", "run.time.start", "run start time is not set")
        )
    if end is None:
        issues.append(
            _issue("run-time-missing", "run.time.end", "run end time is not set")
        )
    if start is not None and end is not None and _as_utc(end) < _as_utc(start):
        issues.append(
            _issue(
                "run-time-order",
                "run.time.end",
                f"run ends ({end.isoformat()}) before it starts ({start.isoformat()})",
            )
        )
    if report.producer is None:
        issues.append(
            _issue(
                "producer-missing", "producer", "producer name and version are not set"
            )
        )
    else:
        for field in ("name", "version"):
            if not getattr(report.producer, field).strip():
                issues.append(
                    _issue(
                        "producer-missing",
                        f"producer.{field}",
                        f"producer {field} is empty",
                    )
                )
    return issues


def _check_count(
    rule: str, path: str, value: int | None, total: int | None, total_path: str
) -> list[ValidationIssue]:
    if value is None or total is None or value <= total:
        return []
    return [_issue(rule, path, f"{value} is more than {total_path} ({total})")]


# Checks the Statistics fields of group (all of them, or only those named in
# metrics) for negative values.
def _check_statistics(
    rule: str,
    path: str,
    group: BaseModel | None,
    metrics: tuple[str, ...] | None = None,
) -> list[ValidationIssue]:
    issues = []
    if group is None:
        return issues
    for metric in metrics or tuple(type(group).model_fields):
        stats = getattr(group, metric)
        if not isinstance(stats, Statistics):
            continue
        for name in _STATISTIC_VALUES:
            value = getattr(stats, name)
            if value is not None and value < 0:
                issues.append(
                    _issue(rule, f"{path}.{metric}.{name}", f"{value} is negative")
                )
    return issues


def _check_results(results: Results) -> list[ValidationIssue]:
    if results.request_performance is None and results.session_performance is None:
        return [
            _issue(
                "results-missing",
                "results",
                "neither request_performance nor session_performance is set",
            )
        ]
    issues = []
    aggregate = (
        results.request_performance.aggregate if results.request_performance else None
    )
    if aggregate is not None:
        path = "results.request_performance.aggregate"
        requests = aggregate.requests
        if requests is not None:
            for field in ("failures", "incomplete"):
                issues += _check_count(
                    "request-count-exceeds-total",
                    f"{path}.requests.{field}",
                    getattr(requests, field),
                    requests.total,
                    f"{path}.requests.total",
                )
        issues += _check_statistics(
            "negative-latency", f"{path}.latency", aggregate.latency
        )
        issues += _check_statistics(
            "negative-throughput", f"{path}.throughput", aggregate.throughput
        )
    sessions = (
        results.session_performance.sessions if results.session_performance else None
    )
    if sessions is not None:
        path = "results.session_performance.sessions"
        for field in ("succeeded", "failed"):
            issues += _check_count(
                "session-count-exceeds-total",
                f"{path}.{field}",
                getattr(sessions, field),
                sessions.total,
                f"{path}.total",
            )
        for field in ("total_events_completed", "total_events_cancelled"):
            issues += _check_count(
                "session-count-exceeds-total",
                f"{path}.{field}",
                getattr(sessions, field),
                sessions.total_events,
                f"{path}.total_events",
            )
        issues += _check_statistics(
            "negative-latency", path, sessions, ("session_duration",)
        )
        issues += _check_statistics(
            "negative-throughput", path, sessions, ("session_rate",)
        )
    return issues


def _check_scenario(scenario: Scenario | None) -> list[ValidationIssue]:
    issues = []
    if scenario is None or scenario.load is None:
        issues.append(
            _issue("incomplete-scenario-load", "scenario.load", "workload is not set")
        )
    if scenario is None or not scenario.stack:
        issues.append(
            _issue("incomplete-scenario-stack", "scenario.stack", "stack is not set")
        )
    return issues


# 0.2.1 used to be a separate subclass; the name stays for existing imports.
BenchmarkReportV021 = BenchmarkReportV02

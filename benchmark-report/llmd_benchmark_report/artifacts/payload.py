"""External payload references and crash-safe Parquet IO helpers for artifacts.

Large raw artifacts (such as ``metric-time-series`` and ``request-log``) keep their
small ``Artifact`` header in JSON or YAML and point at one or more external payload
files via :class:`PayloadRef`.

Apache Parquet I/O lives behind the optional ``llmd-benchmark-report[parquet]``
extra so schema-only and validation-only consumers (such as Prism or BLIS) do not
have to install ``pyarrow``.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from .base import MODEL_CONFIG, ValidationIssue

PayloadFormat = Literal["parquet", "jsonl", "jsonl.gz"]


class PayloadRef(BaseModel):
    """Reference from a small artifact header to external payload file(s)."""

    model_config = MODEL_CONFIG.copy()

    format: PayloadFormat
    """On-disk encoding of the payload file(s), e.g. ``parquet``."""
    paths: list[str] = Field(min_length=1)
    """Relative paths to the compacted payload file or ordered chunk files."""
    sha256: dict[str, str] | None = None
    """Optional mapping of relative path -> ``sha256:<hex>`` file digest."""
    row_count: int | None = Field(default=None, ge=0)
    """Total number of rows across ``paths``, when known."""
    complete: bool = True
    """``True`` when the writer finalized cleanly; ``False`` for mid-run or crashed output."""
    schema_version: str | None = None
    """Optional payload column schema version, e.g. ``0.1``."""


def sha256_file(path: Path) -> str:
    """Return ``sha256:<hex>`` for ``path`` using streaming reads."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return f"sha256:{hasher.hexdigest()}"


def _is_safe_relative_path(raw: str) -> bool:
    if not raw or raw.startswith(("/", "\\")):
        return False
    p = Path(raw)
    if p.is_absolute():
        return False
    return ".." not in p.parts


def validate_payload_ref(
    payload: PayloadRef,
    *,
    base_dir: Path | None = None,
    path_prefix: str = "payload",
    verify_sha256: bool = True,
) -> list[ValidationIssue]:
    """Validate structural invariants and (optionally) on-disk files for ``payload``."""
    issues: list[ValidationIssue] = []
    seen: set[str] = set()
    for idx, rel in enumerate(payload.paths):
        field_path = f"{path_prefix}.paths[{idx}]"
        if not _is_safe_relative_path(rel):
            issues.append(
                ValidationIssue(
                    rule="payload.unsafe-path",
                    path=field_path,
                    message=f"payload path must be a safe relative path without '..': {rel!r}",
                )
            )
            continue
        if rel in seen:
            issues.append(
                ValidationIssue(
                    rule="payload.duplicate-path",
                    path=field_path,
                    message=f"duplicate payload path: {rel!r}",
                )
            )
            continue
        seen.add(rel)

        if base_dir is not None:
            resolved = base_dir / rel
            if not resolved.is_file():
                issues.append(
                    ValidationIssue(
                        rule="payload.missing-file",
                        path=field_path,
                        message=f"payload file does not exist: {rel!r}",
                    )
                )
                continue
            if verify_sha256 and payload.sha256 and rel in payload.sha256:
                expected = payload.sha256[rel]
                actual = sha256_file(resolved)
                if actual != expected:
                    issues.append(
                        ValidationIssue(
                            rule="payload.sha256-mismatch",
                            path=f"{path_prefix}.sha256[{rel!r}]",
                            message=(
                                f"sha256 mismatch for {rel!r}: "
                                f"expected {expected}, got {actual}"
                            ),
                        )
                    )

    if payload.sha256 is not None:
        unknown = sorted(set(payload.sha256) - seen)
        for key in unknown:
            issues.append(
                ValidationIssue(
                    rule="payload.unknown-sha256-key",
                    path=f"{path_prefix}.sha256[{key!r}]",
                    message=f"sha256 entry {key!r} is not listed in payload.paths",
                )
            )

    return issues


def _require_pyarrow() -> tuple[Any, Any]:
    try:
        import pyarrow as pa  # type: ignore[import-not-found]
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Apache Parquet support requires pyarrow. "
            "Install it with: pip install 'llmd-benchmark-report[parquet]'"
        ) from exc
    return pa, pq


def atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Write ``data`` to ``dest`` atomically via a temp file, fsync, and replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent),
        prefix=f".{dest.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_parquet_table(
    dest: Path,
    table: Any,
    *,
    compression: str = "zstd",
    row_group_size: int | None = None,
) -> None:
    _, pq = _require_pyarrow()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent),
        prefix=f".{dest.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        pq.write_table(
            table,
            str(tmp_path),
            compression=compression,
            row_group_size=row_group_size,
        )
        with tmp_path.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class ChunkedParquetWriter:
    """Crash-safe Parquet writer that flushes atomic numbered chunks mid-run.

    A single open ``ParquetWriter`` writes its footer only on ``close()``, so a
    hard ``SIGKILL`` or OOM leaves an unreadable file. This writer buffers rows in
    memory and flushes complete, valid ``part-00000.parquet`` chunks atomically via
    temp-file + ``fsync`` + ``os.replace``.

    On clean exit, :meth:`close` optionally compacts all flushed chunks into one
    sorted Parquet file (maximizing dictionary, RLE, and delta compression as well
    as row-group pruning for DuckDB/BigQuery/Prism) and returns a finalized
    :class:`PayloadRef` with ``complete=True``.
    """

    def __init__(
        self,
        base_dir: Path | str,
        *,
        schema: Any,
        subdir: str = "",
        chunk_prefix: str = "part",
        final_filename: str = "payload.parquet",
        schema_version: str | None = None,
        flush_rows: int = 50_000,
        flush_interval_sec: float = 120.0,
        compression: str = "zstd",
        on_flush: Callable[[PayloadRef], None] | None = None,
    ) -> None:
        _require_pyarrow()
        self.base_dir = Path(base_dir)
        self.subdir = subdir.strip("/")
        self.chunk_prefix = chunk_prefix
        self.final_filename = final_filename
        self.schema = schema
        self.schema_version = schema_version
        self.flush_rows = max(1, int(flush_rows))
        self.flush_interval_sec = float(flush_interval_sec)
        self.compression = compression
        self._on_flush = on_flush

        self._buffer: list[dict[str, Any]] = []
        self._chunk_paths: list[str] = []
        self._chunk_digests: dict[str, str] = {}
        self._flushed_rows = 0
        self._last_flush = time.monotonic()
        self._closed = False
        self._final_ref: PayloadRef | None = None

    @property
    def buffered_rows(self) -> int:
        return len(self._buffer)

    @property
    def total_rows(self) -> int:
        return self._flushed_rows + len(self._buffer)

    def _rel_path(self, filename: str) -> str:
        return f"{self.subdir}/{filename}" if self.subdir else filename

    def current_payload_ref(self, *, complete: bool = False) -> PayloadRef:
        """Return a :class:`PayloadRef` describing all chunks flushed so far."""
        if not self._chunk_paths:
            raise ValueError("No Parquet chunks have been flushed yet")
        return PayloadRef(
            format="parquet",
            paths=list(self._chunk_paths),
            sha256=dict(self._chunk_digests),
            row_count=self._flushed_rows,
            complete=complete,
            schema_version=self.schema_version,
        )

    def append_row(self, row: Mapping[str, Any]) -> PayloadRef | None:
        """Buffer one row and auto-flush if row or interval thresholds are reached."""
        if self._closed:
            raise RuntimeError("Cannot append to a closed ChunkedParquetWriter")
        self._buffer.append(dict(row))
        if self._should_flush():
            return self.flush()
        return None

    def append_rows(self, rows: Sequence[Mapping[str, Any]]) -> PayloadRef | None:
        """Buffer multiple rows and auto-flush if thresholds are reached."""
        if self._closed:
            raise RuntimeError("Cannot append to a closed ChunkedParquetWriter")
        for row in rows:
            self._buffer.append(dict(row))
        if self._should_flush():
            return self.flush()
        return None

    def _should_flush(self) -> bool:
        if not self._buffer:
            return False
        if len(self._buffer) >= self.flush_rows:
            return True
        if self.flush_interval_sec > 0 and (
            time.monotonic() - self._last_flush >= self.flush_interval_sec
        ):
            return True
        return False

    def flush(self) -> PayloadRef | None:
        """Atomically write buffered rows to the next numbered Parquet chunk."""
        if self._closed or not self._buffer:
            return None
        pa, _ = _require_pyarrow()
        table = pa.Table.from_pylist(self._buffer, schema=self.schema)
        chunk_idx = len(self._chunk_paths)
        rel = self._rel_path(f"{self.chunk_prefix}-{chunk_idx:05d}.parquet")
        dest = self.base_dir / rel
        _atomic_write_parquet_table(dest, table, compression=self.compression)
        self._chunk_paths.append(rel)
        self._chunk_digests[rel] = sha256_file(dest)
        self._flushed_rows += len(self._buffer)
        self._buffer.clear()
        self._last_flush = time.monotonic()
        ref = self.current_payload_ref(complete=False)
        if self._on_flush is not None:
            self._on_flush(ref)
        return ref

    def close(
        self,
        *,
        compact: bool = True,
        sort_by: Sequence[tuple[str, str]] | None = None,
        row_group_size: int | None = None,
    ) -> PayloadRef:
        """Flush remaining rows, optionally compact to one sorted Parquet file, and finalize."""
        if self._closed:
            assert self._final_ref is not None
            return self._final_ref

        pa, pq = _require_pyarrow()
        if self._buffer:
            self.flush()

        if not self._chunk_paths:
            # Emit a valid empty Parquet file with the declared schema so paths is non-empty.
            empty_table = pa.Table.from_pylist([], schema=self.schema)
            rel = self._rel_path(self.final_filename)
            dest = self.base_dir / rel
            _atomic_write_parquet_table(
                dest,
                empty_table,
                compression=self.compression,
                row_group_size=row_group_size,
            )
            self._final_ref = PayloadRef(
                format="parquet",
                paths=[rel],
                sha256={rel: sha256_file(dest)},
                row_count=0,
                complete=True,
                schema_version=self.schema_version,
            )
            self._closed = True
            return self._final_ref

        if compact:
            tables = [pq.read_table(str(self.base_dir / p)) for p in self._chunk_paths]
            combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
            if sort_by and combined.num_rows > 0:
                combined = combined.sort_by(list(sort_by))
            final_rel = self._rel_path(self.final_filename)
            final_dest = self.base_dir / final_rel
            _atomic_write_parquet_table(
                final_dest,
                combined,
                compression=self.compression,
                row_group_size=row_group_size,
            )
            final_digest = sha256_file(final_dest)
            # Remove superseded chunk files only after the compacted file is safely on disk.
            for chunk_rel in self._chunk_paths:
                if chunk_rel != final_rel:
                    (self.base_dir / chunk_rel).unlink(missing_ok=True)
            self._final_ref = PayloadRef(
                format="parquet",
                paths=[final_rel],
                sha256={final_rel: final_digest},
                row_count=int(combined.num_rows),
                complete=True,
                schema_version=self.schema_version,
            )
        else:
            self._final_ref = self.current_payload_ref(complete=True)

        self._closed = True
        return self._final_ref


def read_parquet_payload(
    payload: PayloadRef,
    base_dir: Path | str,
    *,
    columns: Sequence[str] | None = None,
    filters: Any = None,
    verify_sha256: bool = True,
) -> Any:
    """Read a Parquet :class:`PayloadRef` (single compacted file or multiple chunks).

    Supports PyArrow ``columns`` pruning and ``filters`` row-group pushdown, e.g.
    ``filters=[("metric_name", "=", "vllm:kv_cache_usage_perc")]``.
    """
    if payload.format != "parquet":
        raise ValueError(f"Expected parquet payload format, got {payload.format!r}")
    pa, pq = _require_pyarrow()
    root = Path(base_dir)
    issues = validate_payload_ref(
        payload,
        base_dir=root,
        verify_sha256=verify_sha256,
    )
    if issues:
        details = "; ".join(f"{i.rule} ({i.path}): {i.message}" for i in issues)
        raise ValueError(f"Invalid Parquet payload: {details}")

    tables = [
        pq.read_table(
            str(root / rel),
            columns=list(columns) if columns is not None else None,
            filters=filters,
        )
        for rel in payload.paths
    ]
    return pa.concat_tables(tables) if len(tables) > 1 else tables[0]

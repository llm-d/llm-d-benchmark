"""Docker Engine API capture layer for StackRecord (scrubbing lives in ..docker_scrub)."""

from __future__ import annotations

import copy
import datetime
import json
import subprocess
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Protocol, Sequence, runtime_checkable

from ...base import Producer, Run, RunTime
from ...scrub import (
    PolicyScrubber,
    ScrubPolicy,
    ScrubPolicyRef,
)
from ..contract import (
    DockerObservation,
    DockerRead,
    DockerSection,
    OutOfBand,
    StackRecord,
    compute_stack_hash,
)
from ..docker_scrub import (
    _utc_now,
    docker_container_reference,
)
from .api import PACKAGE_VERSION, TargetUnresolvedError


@dataclass
class RawDockerSnapshot:
    """What a `DockerReader` returned for one observation (reader output, not the record schema)."""

    observed_at: datetime.datetime = field(default_factory=_utc_now)
    host_id: str | None = None
    version: dict[str, Any] | None = None
    info: dict[str, Any] | None = None
    containers: list[dict[str, Any]] = field(default_factory=list)
    images: list[dict[str, Any]] = field(default_factory=list)
    networks: list[dict[str, Any]] = field(default_factory=list)
    reads: list[DockerRead] = field(default_factory=list)


@runtime_checkable
class DockerReader(Protocol):
    """Read-only Docker Engine snapshot interface (mockable in tests, live via `docker` CLI)."""

    def snapshot(
        self,
        containers: Sequence[str] | None = None,
        all_containers: bool = False,
    ) -> RawDockerSnapshot: ...


def _short_error(stderr: str, fallback: str) -> str:
    for line in stderr.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:240]
    return fallback


def _parse_json_object(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_list(stdout: str) -> list[dict[str, Any]] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    return [item for item in parsed if isinstance(item, dict)]


class DockerCliReader:
    """Zero-dependency read-only Docker Engine reader backed by the `docker` CLI."""

    def __init__(
        self,
        *,
        binary: str = "docker",
        host: str | None = None,
        context: str | None = None,
        timeout_sec: int = 15,
    ) -> None:
        self.binary = binary
        self.host = host
        self.context = context
        self.timeout_sec = timeout_sec

    def _base_cmd(self) -> list[str]:
        cmd = [self.binary]
        if self.context:
            cmd.extend(["--context", self.context])
        if self.host:
            cmd.extend(["-H", self.host])
        return cmd

    def _run(self, args: list[str]) -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                self._base_cmd() + args,
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except FileNotFoundError:
            return 127, "", f"{self.binary}: command not found"
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {self.timeout_sec}s"
        except OSError as exc:
            return 1, "", str(exc)

    def snapshot(
        self,
        containers: Sequence[str] | None = None,
        all_containers: bool = False,
    ) -> RawDockerSnapshot:
        observed_at = _utc_now()
        reads: list[DockerRead] = []

        # 1. GET /version
        rc, out, err = self._run(["version", "--format", "json"])
        version = _parse_json_object(out) if rc == 0 else None
        if rc == 0 and version is not None:
            reads.append(DockerRead(path="/version", ok=True))
        else:
            version = None
            reads.append(
                DockerRead(
                    path="/version", ok=False, error=_short_error(err, f"exit {rc}")
                )
            )

        # 2. GET /info
        rc, out, err = self._run(["info", "--format", "json"])
        info = _parse_json_object(out) if rc == 0 else None
        host_id: str | None = None
        if rc == 0 and info is not None and not info.get("ServerErrors"):
            host_id = str(info.get("ID") or info.get("Name") or "") or None
            reads.append(DockerRead(path="/info", ok=True))
        else:
            server_err = ""
            if (
                isinstance(info, dict)
                and isinstance(info.get("ServerErrors"), list)
                and info["ServerErrors"]
            ):
                server_err = str(info["ServerErrors"][0])
            info = None
            reads.append(
                DockerRead(
                    path="/info",
                    ok=False,
                    error=_short_error(err or server_err, f"exit {rc}"),
                )
            )

        # 3. Discover container IDs (unless explicitly targeted).
        target_ids: list[str] = []
        if containers is None:
            ps_args = ["ps", "-aq"] if all_containers else ["ps", "-q"]
            ps_path = "/containers/json?all=1" if all_containers else "/containers/json"
            rc, out, err = self._run(ps_args)
            if rc == 0:
                target_ids = [line.strip() for line in out.splitlines() if line.strip()]
                reads.append(DockerRead(path=ps_path, ok=True))
            else:
                reads.append(
                    DockerRead(
                        path=ps_path, ok=False, error=_short_error(err, f"exit {rc}")
                    )
                )
        else:
            target_ids = [str(c).strip() for c in containers if str(c).strip()]

        # 4. Inspect containers (`docker inspect`).
        inspected_containers: list[dict[str, Any]] = []
        if target_ids:
            rc, out, err = self._run(["inspect", *target_ids])
            parsed = _parse_json_list(out)
            if parsed is not None:
                inspected_containers = parsed
            if rc == 0 and parsed is not None:
                reads.append(DockerRead(path="/containers/{id}/json", ok=True))
            else:
                reads.append(
                    DockerRead(
                        path="/containers/{id}/json",
                        ok=False,
                        error=_short_error(err, f"exit {rc}"),
                    )
                )

        # 5. Inspect referenced images (`docker image inspect`).
        image_refs: list[str] = []
        seen_images: set[str] = set()
        for ctr in inspected_containers:
            img_id = ctr.get("Image")
            if isinstance(img_id, str) and img_id and img_id not in seen_images:
                seen_images.add(img_id)
                image_refs.append(img_id)

        inspected_images: list[dict[str, Any]] = []
        if image_refs:
            rc, out, err = self._run(["image", "inspect", *image_refs])
            parsed_imgs = _parse_json_list(out)
            if parsed_imgs is not None:
                inspected_images = parsed_imgs
            if rc == 0 and parsed_imgs is not None:
                reads.append(DockerRead(path="/images/{id}/json", ok=True))
            else:
                reads.append(
                    DockerRead(
                        path="/images/{id}/json",
                        ok=False,
                        error=_short_error(err, f"exit {rc}"),
                    )
                )

        # 6. Inspect referenced networks (`docker network inspect`).
        network_refs: list[str] = []
        seen_networks: set[str] = set()
        for ctr in inspected_containers:
            net_settings = ctr.get("NetworkSettings")
            if not isinstance(net_settings, dict):
                continue
            networks_map = net_settings.get("Networks")
            if not isinstance(networks_map, dict):
                continue
            for net_name, net_cfg in networks_map.items():
                ref = ""
                if (
                    isinstance(net_cfg, dict)
                    and isinstance(net_cfg.get("NetworkID"), str)
                    and net_cfg["NetworkID"]
                ):
                    ref = net_cfg["NetworkID"]
                elif isinstance(net_name, str) and net_name:
                    ref = net_name
                if ref and ref not in seen_networks:
                    seen_networks.add(ref)
                    network_refs.append(ref)

        inspected_networks: list[dict[str, Any]] = []
        if network_refs:
            rc, out, err = self._run(["network", "inspect", *network_refs])
            parsed_nets = _parse_json_list(out)
            if parsed_nets is not None:
                inspected_networks = parsed_nets
            if rc == 0 and parsed_nets is not None:
                reads.append(DockerRead(path="/networks/{id}", ok=True))
            else:
                reads.append(
                    DockerRead(
                        path="/networks/{id}",
                        ok=False,
                        error=_short_error(err, f"exit {rc}"),
                    )
                )

        return RawDockerSnapshot(
            observed_at=observed_at,
            host_id=host_id,
            version=version,
            info=info,
            containers=inspected_containers,
            images=inspected_images,
            networks=inspected_networks,
            reads=reads,
        )


def _container_matches_target(container: dict[str, Any], target: str) -> bool:
    want = target.strip().lstrip("/")
    if not want:
        return False
    cid = str(container.get("Id") or "")
    cname = str(container.get("Name") or "").lstrip("/")
    if want == cname or want == cid:
        return True
    if len(want) >= 6 and cid.startswith(want):
        return True
    return False


def _filter_snapshot_for_targets(
    snap: RawDockerSnapshot,
    targets: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    matched_containers = [
        c
        for c in snap.containers
        if any(_container_matches_target(c, t) for t in targets)
    ]
    if not matched_containers:
        return [], [], []

    image_ids = {str(c.get("Image")) for c in matched_containers if c.get("Image")}
    image_names = {
        str((c.get("Config") or {}).get("Image"))
        for c in matched_containers
        if isinstance(c.get("Config"), dict) and (c.get("Config") or {}).get("Image")
    }
    matched_images = [
        img
        for img in snap.images
        if str(img.get("Id") or "") in image_ids
        or any(str(tag) in image_names for tag in (img.get("RepoTags") or []))
    ]

    net_ids: set[str] = set()
    net_names: set[str] = set()
    for c in matched_containers:
        networks_map = (c.get("NetworkSettings") or {}).get("Networks")
        if isinstance(networks_map, dict):
            for nname, ncfg in networks_map.items():
                net_names.add(str(nname))
                if isinstance(ncfg, dict) and ncfg.get("NetworkID"):
                    net_ids.add(str(ncfg["NetworkID"]))
    matched_networks = [
        net
        for net in snap.networks
        if str(net.get("Id") or "") in net_ids
        or str(net.get("Name") or "") in net_names
    ]
    return matched_containers, matched_images, matched_networks


def _coerce_read(read: DockerRead | dict[str, Any]) -> DockerRead:
    if isinstance(read, DockerRead):
        return read
    return DockerRead(**read)


def build_docker_stack_record(
    snapshots: RawDockerSnapshot | Sequence[RawDockerSnapshot],
    *,
    target_containers: Sequence[str] | None = None,
    out_of_band: Sequence[dict[str, Any]] | None = None,
    run_uid: str | None = None,
    run_eid: str | None = None,
    run_user: str | None = None,
    derived_from: list[str] | None = None,
    scrub: bool = True,
    policy: ScrubPolicy | None = None,
    salt: str | None = None,
) -> StackRecord:
    """Build (and by default scrub) a `StackRecord` from one or more Docker Engine snapshots.

    Raises `TargetUnresolvedError` when `target_containers` is given and matches nothing
    in the first snapshot.
    """
    snaps = [snapshots] if isinstance(snapshots, RawDockerSnapshot) else list(snapshots)
    if not snaps:
        raise ValueError("at least one Docker snapshot is required")

    target_list = (
        [str(t) for t in target_containers] if target_containers is not None else None
    )
    observations: list[DockerObservation] = []
    targets: list[dict[str, Any]] = []

    for index, snap in enumerate(snaps):
        if target_list is not None:
            containers, images, networks = _filter_snapshot_for_targets(
                snap, target_list
            )
            if index == 0:
                if not containers:
                    raise TargetUnresolvedError(
                        f"target containers {target_list!r} matched no container in the first Docker snapshot"
                    )
                targets = [docker_container_reference(c) for c in containers]
        else:
            containers = copy.deepcopy(snap.containers)
            images = copy.deepcopy(snap.images)
            networks = copy.deepcopy(snap.networks)

        observations.append(
            DockerObservation(
                time=snap.observed_at,
                version=copy.deepcopy(snap.version),
                info=copy.deepcopy(snap.info),
                containers=containers,
                images=images,
                networks=networks,
                reads=[_coerce_read(r) for r in snap.reads],
            )
        )

    first = snaps[0]
    host_id = first.host_id
    if not host_id and isinstance(first.info, dict):
        host_id = str(first.info.get("ID") or first.info.get("Name") or "") or None

    oob_entries = [OutOfBand(**entry) for entry in (out_of_band or [])]
    oob_dicts = [entry.model_dump(mode="json") for entry in oob_entries]
    scrub_policy = PolicyScrubber(policy).policy

    rec = StackRecord(
        kind="stack-record",
        version=StackRecord.VERSIONS[-1],
        run=Run(
            uid=run_uid or f"sr-{uuid.uuid4().hex[:12]}",
            eid=run_eid,
            cid=host_id,
            user=run_user,
            time=RunTime(start=observations[0].time, end=observations[-1].time),
        ),
        producer=Producer(name="stack-record", version=PACKAGE_VERSION),
        derived_from=derived_from,
        stack_hash=compute_stack_hash(
            out_of_band=oob_dicts,
            policy=scrub_policy,
            docker_observation=observations[0],
        ),
        anonymized=False,
        scrub_policy=ScrubPolicyRef(
            version=scrub_policy.policy_version,
            digest=scrub_policy.digest,
            profile=scrub_policy.profile,
        ),
        docker=DockerSection(
            targets=targets,
            observations=observations,
        ),
        out_of_band=oob_entries,
    )
    if scrub:
        return rec.anonymize(policy=scrub_policy, salt=salt)
    return rec


@dataclass
class DockerCaptureSession:
    """Handle yielded by `with capture_docker(...) as session:`."""

    target_containers: list[str] | None = None
    all_containers: bool = False
    record: StackRecord | None = None
    snapshots: list[RawDockerSnapshot] = field(default_factory=list)
    out_of_band: list[dict[str, Any]] = field(default_factory=list)
    _reader: DockerReader | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def checkpoint(self) -> RawDockerSnapshot:
        """Read the Docker Engine now (thread-safe). Adds one observation to the record."""
        if self._reader is None:
            raise RuntimeError("DockerCaptureSession has no attached DockerReader")
        with self._lock:
            snap = self._reader.snapshot(
                containers=self.target_containers,
                all_containers=self.all_containers,
            )
            self.snapshots.append(snap)
            return snap

    def add_out_of_band(
        self,
        *,
        method: str,
        path: str,
        response: Any,
        target: dict[str, Any] | None = None,
    ) -> None:
        """Attach a verbatim response from an API outside the Docker Engine (e.g. `/server_info`)."""
        self.out_of_band.append(
            {
                "target": target,
                "request": {"method": method, "path": path},
                "response": response,
            }
        )


def capture_docker_once(
    *,
    containers: Sequence[str] | None = None,
    target_containers: Sequence[str] | None = None,
    all_containers: bool = False,
    host: str | None = None,
    context: str | None = None,
    reader: DockerReader | None = None,
    out_of_band: Sequence[dict[str, Any]] | None = None,
    run_uid: str | None = None,
    run_eid: str | None = None,
    run_user: str | None = None,
    derived_from: list[str] | None = None,
    scrub: bool = True,
    policy: ScrubPolicy | None = None,
    salt: str | None = None,
) -> StackRecord:
    """Single-function entrypoint for a point-in-time Docker Engine stack record."""
    effective_targets = (
        list(target_containers)
        if target_containers is not None
        else (list(containers) if containers is not None else None)
    )
    docker_reader = reader or DockerCliReader(host=host, context=context)
    snap = docker_reader.snapshot(
        containers=effective_targets, all_containers=all_containers
    )
    return build_docker_stack_record(
        snap,
        target_containers=effective_targets,
        out_of_band=out_of_band,
        run_uid=run_uid,
        run_eid=run_eid,
        run_user=run_user,
        derived_from=derived_from,
        scrub=scrub,
        policy=policy,
        salt=salt,
    )


@contextmanager
def capture_docker(
    *,
    containers: Sequence[str] | None = None,
    target_containers: Sequence[str] | None = None,
    all_containers: bool = False,
    host: str | None = None,
    context: str | None = None,
    reader: DockerReader | None = None,
    out_of_band: Sequence[dict[str, Any]] | None = None,
    run_uid: str | None = None,
    run_eid: str | None = None,
    run_user: str | None = None,
    derived_from: list[str] | None = None,
    scrub: bool = True,
    policy: ScrubPolicy | None = None,
    salt: str | None = None,
) -> Iterator[DockerCaptureSession]:
    """Read the Docker Engine before and after the body, and on every `session.checkpoint()`.

    Raises `TargetUnresolvedError` before the body runs when `target_containers` matches nothing.
    """
    effective_targets = (
        list(target_containers)
        if target_containers is not None
        else (list(containers) if containers is not None else None)
    )
    docker_reader = reader or DockerCliReader(host=host, context=context)
    session = DockerCaptureSession(
        target_containers=effective_targets,
        all_containers=all_containers,
        out_of_band=list(out_of_band or []),
        _reader=docker_reader,
    )
    first = session.checkpoint()
    if effective_targets is not None:
        matched, _, _ = _filter_snapshot_for_targets(first, effective_targets)
        if not matched:
            raise TargetUnresolvedError(
                f"target containers {effective_targets!r} matched no container in the first Docker snapshot"
            )

    try:
        yield session
    finally:
        session.checkpoint()
        session.record = build_docker_stack_record(
            session.snapshots,
            target_containers=effective_targets,
            out_of_band=session.out_of_band,
            run_uid=run_uid,
            run_eid=run_eid,
            run_user=run_user,
            derived_from=derived_from,
            scrub=scrub,
            policy=policy,
            salt=salt,
        )

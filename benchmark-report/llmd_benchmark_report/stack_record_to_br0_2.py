"""Offline projection from a lossless StackRecord into BR v0.2 scenario.stack[].

Reads a saved (scrubbed or unscrubbed) :class:`StackRecord` without cluster access
and derives validated :class:`llmd_benchmark_report.schema_v0_2.Component` entries.
Because projection runs offline, fixing a flag-parsing bug or adding a new consumer
field only requires re-projecting saved StackRecord files rather than re-running
benchmarks.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections import defaultdict
from typing import Any

from .artifacts.benchmark_report.v0_2.components import (
    Generic,
    HostType,
    InferenceEngine,
    InferenceEngineAccelerator,
    InferenceEngineModel,
    InferenceEngineParallelism,
)
from .artifacts.benchmark_report.v0_2.schema import (
    Component,
    ComponentMetadata,
    ComponentNative,
)
from .artifacts.stack_record.contract import StackRecord

_ACCELERATOR_NODE_LABEL_KEYS = (
    "cloud.google.com/gke-tpu-accelerator",
    "cloud.google.com/gke-accelerator",
    "nvidia.com/gpu.product",
    "amd.com/gpu.product-name",
)

_ACCELERATOR_RESOURCE_KEYS = (
    "nvidia.com/gpu",
    "google.com/tpu",
    "amd.com/gpu",
    "habana.ai/gaudi",
)

_ENGINE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("vllm", ("vllm", "vllm.entrypoints")),
    ("sglang", ("sglang", "sglang.launch_server")),
    ("trtllm", ("trtllm", "tensorrt-llm", "trtllm-serve")),
)

_SCHEDULER_IMAGE_HINTS = ("inference-scheduler", "epp", "endpoint-picker")
_WORKLOAD_CONTROL_KINDS = frozenset(
    {
        "Gateway",
        "InferencePool",
        "SandboxTemplate",
        "SandboxWarmPool",
        "JobSet",
        "RayJob",
        "DynamoGraphDeployment",
    }
)


def _cfg_id(standardized: dict[str, Any], native: dict[str, Any]) -> str:
    blob = json.dumps(
        {"standardized": standardized, "native": native},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _extract_image_version(image: str | None, image_id: str | None = None) -> str:
    """Return tag or digest portion of a container image reference."""
    ref = image or ""
    if "@sha256:" in ref:
        return ref.split("@", 1)[1]
    last_segment = ref.rsplit("/", 1)[-1]
    if ":" in last_segment:
        return last_segment.rsplit(":", 1)[1]
    if image_id and "@sha256:" in image_id:
        return image_id.split("@", 1)[1]
    return "unknown"


def _resolve_env_ref(value: str, env_lookup: dict[str, str]) -> str:
    if not value or "$" not in value:
        return value

    def _repl(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return env_lookup.get(name, match.group(0))

    return re.sub(r"\$\{(\w+)\}|\$(\w+)", _repl, value)


def _extract_engine_tokens(command: list[str], args: list[str]) -> list[str]:
    """Tokenize engine CLI arguments, handling both token lists and shell scripts."""
    combined = list(command) + list(args)
    if not combined:
        return []

    # Detect `sh -c "<script>"` or `bash -c "<script>"`
    for idx, tok in enumerate(combined):
        if tok in ("-c", "-lc") and idx + 1 < len(combined):
            script = combined[idx + 1]
            match = re.search(
                r"(?:vllm\s+serve|python3?\s+-m\s+vllm\.entrypoints\S*|python3?\s+-m\s+sglang\.launch_server|trtllm-serve)\s+",
                script,
            )
            if match:
                portion = script[match.end() :].replace("\\\n", " ")
                for stop in ("\n", ";", "&&", "||"):
                    pos = portion.find(stop)
                    if pos != -1:
                        portion = portion[:pos]
                try:
                    return shlex.split(portion)
                except ValueError:
                    return portion.split()
            try:
                return shlex.split(script)
            except ValueError:
                return script.split()

    # Handle direct `vllm serve ...` or `["serve", "Qwen/...", ...]`
    if args and args[0] == "serve":
        return list(args[1:])
    if len(combined) >= 2 and combined[0].endswith("vllm") and combined[1] == "serve":
        return combined[2:]
    return list(args) if args else list(command)


def _parse_cli_flags(
    tokens: list[str], env_lookup: dict[str, str]
) -> tuple[dict[str, Any], list[str]]:
    """Parse --flag value / --flag=value tokens, resolving $VAR refs from env."""
    flags: dict[str, Any] = {}
    positionals: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            body = tok[2:]
            if "=" in body:
                key, raw_val = body.split("=", 1)
                flags[key] = _resolve_env_ref(raw_val, env_lookup)
                i += 1
            elif i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                flags[body] = _resolve_env_ref(tokens[i + 1], env_lookup)
                i += 2
            else:
                flags[body] = True
                i += 1
        elif tok.startswith("-") and len(tok) == 2:
            key = tok[1:]
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                flags[key] = _resolve_env_ref(tokens[i + 1], env_lookup)
                i += 2
            else:
                flags[key] = True
                i += 1
        else:
            positionals.append(_resolve_env_ref(tok, env_lookup))
            i += 1
    return flags, positionals


def _int_flag(flags: dict[str, Any], *names: str, default: int = 1) -> int:
    for name in names:
        raw = flags.get(name)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            return int(str(raw).strip())
        except ValueError:
            continue
    return default


def _detect_engine_tool(
    container_name: str, image: str, command: list[str], args: list[str]
) -> str | None:
    haystack = " ".join([container_name, image, *command, *args]).lower()
    if any(h in haystack for h in _SCHEDULER_IMAGE_HINTS):
        return None
    for tool, patterns in _ENGINE_PATTERNS:
        if any(pat in haystack for pat in patterns):
            return tool
    return None


def _infer_host_role(labels: dict[str, str], flags: dict[str, Any]) -> HostType:
    for key in ("llm-d.ai/role", "role", "app.kubernetes.io/component"):
        val = str(labels.get(key, "")).lower()
        if "prefill" in val:
            return HostType.PREFILL
        if "decode" in val:
            return HostType.DECODE

    kv_cfg = flags.get("kv-transfer-config")
    if isinstance(kv_cfg, str):
        low = kv_cfg.lower()
        if "kv_producer" in low:
            return HostType.PREFILL
        if "kv_consumer" in low:
            return HostType.DECODE
    return HostType.REPLICA


def _resolve_model(flags: dict[str, Any], positionals: list[str]) -> str:
    for key in ("model", "served-model-name", "model-path"):
        val = flags.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for pos in positionals:
        if (
            pos
            and not pos.startswith("<REDACTED")
            and pos not in ("serve", "python", "python3")
        ):
            return pos
    return "unknown"


def _node_accelerator_model(node: dict[str, Any] | None) -> str | None:
    if not isinstance(node, dict):
        return None
    labels = node.get("metadata", {}).get("labels") or {}
    for key in _ACCELERATOR_NODE_LABEL_KEYS:
        val = labels.get(key)
        if isinstance(val, str) and val and not val.startswith("REDACTED_VALUE"):
            return val
    return None


def _pod_accelerator_count(
    container: dict[str, Any], parallelism: InferenceEngineParallelism
) -> tuple[int, str | None]:
    resources = container.get("resources") or {}
    for section in ("limits", "requests"):
        bucket = resources.get(section) or {}
        for key in _ACCELERATOR_RESOURCE_KEYS:
            if key in bucket:
                try:
                    return int(str(bucket[key])), key
                except ValueError:
                    pass
    inferred = max(1, parallelism.tp * parallelism.pp * max(1, parallelism.dp_local))
    return inferred, None


def _k8s_env_lookup(container: dict[str, Any]) -> dict[str, str]:
    env_lookup: dict[str, str] = {}
    for entry in container.get("env") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        value = entry.get("value")
        if isinstance(name, str) and isinstance(value, str):
            env_lookup[name] = value
    return env_lookup


def _project_kubernetes(record: StackRecord) -> list[Component]:
    k8s = record.kubernetes
    if k8s is None or not k8s.observations:
        return []

    # Index latest object state from the initial observation (the run baseline).
    objects: list[dict[str, Any]] = [
        ev["object"]
        for ev in k8s.observations[0].events
        if isinstance(ev, dict) and isinstance(ev.get("object"), dict)
    ]

    nodes_by_name: dict[str, dict[str, Any]] = {}
    configmaps_by_key: dict[tuple[str | None, str], dict[str, Any]] = {}
    pods: list[dict[str, Any]] = []
    other_objects: list[dict[str, Any]] = []

    for obj in objects:
        kind = obj.get("kind")
        meta = obj.get("metadata") or {}
        name = meta.get("name")
        if kind == "Node" and isinstance(name, str):
            nodes_by_name[name] = obj
        elif kind == "ConfigMap" and isinstance(name, str):
            configmaps_by_key[(meta.get("namespace"), name)] = obj
        elif kind == "Pod":
            pods.append(obj)
        elif kind in _WORKLOAD_CONTROL_KINDS:
            other_objects.append(obj)

    engine_groups: dict[
        tuple[Any, ...], list[tuple[InferenceEngine, ComponentNative]]
    ] = defaultdict(list)
    extra_components: list[Component] = []

    for pod in pods:
        meta = pod.get("metadata") or {}
        labels = meta.get("labels") or {}
        spec = pod.get("spec") or {}
        status = pod.get("status") or {}
        node = nodes_by_name.get(spec.get("nodeName") or "")
        node_acc = _node_accelerator_model(node)

        image_id_by_name = {
            cs.get("name"): cs.get("imageID")
            for cs in (status.get("containerStatuses") or [])
            if isinstance(cs, dict)
        }

        for container in spec.get("containers") or []:
            if not isinstance(container, dict):
                continue
            cname = str(container.get("name") or "")
            image = str(container.get("image") or "")
            command = [str(x) for x in (container.get("command") or [])]
            args = [str(x) for x in (container.get("args") or [])]
            env_lookup = _k8s_env_lookup(container)
            tool_version = _extract_image_version(image, image_id_by_name.get(cname))

            engine_tool = _detect_engine_tool(cname, image, command, args)
            if engine_tool is not None:
                tokens = _extract_engine_tokens(command, args)
                flags, positionals = _parse_cli_flags(tokens, env_lookup)
                parallelism = InferenceEngineParallelism(
                    tp=_int_flag(
                        flags, "tensor-parallel-size", "tp-size", "tp", default=1
                    ),
                    dp=_int_flag(
                        flags, "data-parallel-size", "dp-size", "dp", default=1
                    ),
                    dp_local=_int_flag(flags, "data-parallel-size-local", default=1),
                    pp=_int_flag(
                        flags, "pipeline-parallel-size", "pp-size", "pp", default=1
                    ),
                    ep=_int_flag(flags, "expert-parallel-size", "ep-size", default=1),
                )
                per_pod_acc, resource_key = _pod_accelerator_count(
                    container, parallelism
                )
                acc_model = node_acc or resource_key or "unknown"
                model_name = _resolve_model(flags, positionals)
                role = _infer_host_role(labels, flags)

                std = InferenceEngine(
                    kind="inference_engine",
                    tool=engine_tool,
                    tool_version=tool_version,
                    role=role,
                    replicas=1,
                    model=InferenceEngineModel(name=model_name),
                    accelerator=InferenceEngineAccelerator(
                        model=acc_model,
                        count=per_pod_acc,
                        parallelism=parallelism,
                    ),
                )
                native = ComponentNative(
                    args=flags or None,
                    envars=env_lookup or None,
                    config={"image": image, "image_id": image_id_by_name.get(cname)},
                )
                group_key = (
                    engine_tool,
                    tool_version,
                    role.value,
                    model_name,
                    acc_model,
                    per_pod_acc,
                    parallelism.model_dump_json(),
                    json.dumps(flags, sort_keys=True),
                )
                engine_groups[group_key].append((std, native))
            elif any(h in f"{cname} {image}".lower() for h in _SCHEDULER_IMAGE_HINTS):
                flags, _ = _parse_cli_flags(args, env_lookup)
                # Attach any mounted ConfigMap payload (such as EndpointPickerConfig).
                mounted_configs: dict[str, Any] = {}
                for vol in spec.get("volumes") or []:
                    cm_ref = (
                        (vol.get("configMap") or {}).get("name")
                        if isinstance(vol, dict)
                        else None
                    )
                    if cm_ref:
                        cm = configmaps_by_key.get((meta.get("namespace"), cm_ref))
                        if cm and cm.get("data"):
                            mounted_configs[cm_ref] = cm["data"]

                std_sched = Generic(
                    kind="generic",
                    tool="llm-d-inference-scheduler",
                    tool_version=tool_version,
                )
                native_sched = ComponentNative(
                    args=flags or None,
                    envars=env_lookup or None,
                    config=mounted_configs or {"image": image},
                )
                extra_components.append(
                    Component(
                        metadata=ComponentMetadata(
                            label=f"scheduler-{cname or 'epp'}",
                            cfg_id=_cfg_id(
                                std_sched.model_dump(), native_sched.model_dump()
                            ),
                        ),
                        standardized=std_sched,
                        native=native_sched,
                    )
                )

    components: list[Component] = []
    for idx, (_key, members) in enumerate(
        sorted(engine_groups.items(), key=lambda item: item[0])
    ):
        first_std, first_native = members[0]
        replica_count = len(members)
        grouped = first_std.model_copy(
            update={
                "replicas": replica_count,
                "accelerator": first_std.accelerator.model_copy(
                    update={"count": first_std.accelerator.count * replica_count}
                ),
            }
        )
        label = f"{grouped.tool}-{grouped.role.value}"
        if len(engine_groups) > 1 and any(
            k[0] == grouped.tool and k[2] == grouped.role.value and k != _key
            for k in engine_groups
        ):
            label = f"{label}-{idx}"
        components.append(
            Component(
                metadata=ComponentMetadata(
                    label=label,
                    cfg_id=_cfg_id(grouped.model_dump(), first_native.model_dump()),
                ),
                standardized=grouped,
                native=first_native,
            )
        )

    components.extend(extra_components)

    for obj in other_objects:
        kind = str(obj.get("kind") or "resource")
        api_version = str(obj.get("apiVersion") or "unknown")
        name = str((obj.get("metadata") or {}).get("name") or kind.lower())
        std_gen = Generic(
            kind="generic",
            tool=kind.lower(),
            tool_version=api_version,
        )
        native_gen = ComponentNative(
            config=obj.get("spec") if isinstance(obj.get("spec"), dict) else None,
        )
        components.append(
            Component(
                metadata=ComponentMetadata(
                    label=f"{kind.lower()}-{name}",
                    cfg_id=_cfg_id(std_gen.model_dump(), native_gen.model_dump()),
                ),
                standardized=std_gen,
                native=native_gen,
            )
        )

    return components


def _project_docker(record: StackRecord) -> list[Component]:
    docker = record.docker
    if docker is None or not docker.observations:
        return []

    obs = docker.observations[0]
    components: list[Component] = []
    for idx, container in enumerate(obs.containers):
        cfg = container.get("Config") or {}
        host_cfg = container.get("HostConfig") or {}
        image = str(cfg.get("Image") or "")
        entrypoint = [str(x) for x in (cfg.get("Entrypoint") or [])]
        cmd = [str(x) for x in (cfg.get("Cmd") or [])]
        env_lookup: dict[str, str] = {}
        for item in cfg.get("Env") or []:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                env_lookup[k] = v

        tool = _detect_engine_tool(
            str(container.get("Name") or ""), image, entrypoint, cmd
        )
        if tool is None:
            continue

        tokens = _extract_engine_tokens(entrypoint, cmd)
        flags, positionals = _parse_cli_flags(tokens, env_lookup)
        parallelism = InferenceEngineParallelism(
            tp=_int_flag(flags, "tensor-parallel-size", "tp-size", "tp", default=1),
            dp=_int_flag(flags, "data-parallel-size", "dp-size", "dp", default=1),
            dp_local=_int_flag(flags, "data-parallel-size-local", default=1),
            pp=_int_flag(flags, "pipeline-parallel-size", "pp-size", "pp", default=1),
            ep=_int_flag(flags, "expert-parallel-size", "ep-size", default=1),
        )
        acc_count = max(
            1, parallelism.tp * parallelism.pp * max(1, parallelism.dp_local)
        )
        for req in host_cfg.get("DeviceRequests") or []:
            if isinstance(req, dict):
                if isinstance(req.get("DeviceIDs"), list) and req["DeviceIDs"]:
                    acc_count = len(req["DeviceIDs"])
                elif isinstance(req.get("Count"), int) and req["Count"] > 0:
                    acc_count = req["Count"]

        std = InferenceEngine(
            kind="inference_engine",
            tool=tool,
            tool_version=_extract_image_version(image, container.get("Image")),
            role=HostType.REPLICA,
            replicas=1,
            model=InferenceEngineModel(name=_resolve_model(flags, positionals)),
            accelerator=InferenceEngineAccelerator(
                model="gpu",
                count=acc_count,
                parallelism=parallelism,
            ),
        )
        native = ComponentNative(
            args=flags or None,
            envars=env_lookup or None,
            config={"image": image},
        )
        label = f"{tool}-docker" if idx == 0 else f"{tool}-docker-{idx}"
        components.append(
            Component(
                metadata=ComponentMetadata(
                    label=label,
                    cfg_id=_cfg_id(std.model_dump(), native.model_dump()),
                ),
                standardized=std,
                native=native,
            )
        )
    return components


def project_stack_record_to_br0_2(record: StackRecord) -> list[Component]:
    """Project a Kubernetes or Docker StackRecord offline into BR v0.2 scenario.stack[]."""
    components: list[Component] = []
    if record.kubernetes is not None:
        components.extend(_project_kubernetes(record))
    if record.docker is not None:
        components.extend(_project_docker(record))
    return components

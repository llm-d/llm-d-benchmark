# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Docker Engine API scrubbing and canonicalization for ``StackRecord.docker``."""

from __future__ import annotations

import copy
import datetime
from typing import Any

from ..scrub import (
    CANONICAL_SALT,
    IdentityMap,
    PolicyScrubber,
    ScrubStats,
    is_withheld_token,
    pseudonymize,
    withheld_key,
    withheld_token,
)
from .contract import (
    DockerObservation,
    DockerRead,
    DockerSection,
    sha256_hex,
)

_BUILTIN_DOCKER_NETWORKS = frozenset({"bridge", "host", "none", "default"})
_LOOPBACK_OR_WILDCARD_IPS = frozenset({"", "0.0.0.0", "::", "127.0.0.1", "::1"})
_LOOPBACK_CIDRS = frozenset({"127.0.0.0/8", "::1/128"})
_PUBLIC_REGISTRY_HOSTS = frozenset(
    {
        "docker.io",
        "index.docker.io",
        "registry-1.docker.io",
        "quay.io",
        "ghcr.io",
        "nvcr.io",
        "registry.k8s.io",
        "k8s.gcr.io",
        "gke.gcr.io",
        "mcr.microsoft.com",
        "public.ecr.aws",
    }
)
_PUBLIC_DOCKER_LABEL_KEYS = frozenset(
    {
        "org.opencontainers.image.title",
        "org.opencontainers.image.version",
        "org.opencontainers.image.revision",
        "org.opencontainers.image.created",
        "org.opencontainers.image.vendor",
        "org.opencontainers.image.licenses",
        "org.opencontainers.image.ref.name",
        "com.nvidia.volumes.needed",
        "com.nvidia.cuda.version",
        "com.nvidia.cudnn.version",
        "com.nvidia.nccl.version",
        "com.nvidia.tensorrt.version",
    }
)
_READABLE_DOCKER_LABEL_PREFIXES = (
    "org.opencontainers.image.",
    "com.docker.compose.",
    "com.nvidia.",
)
_PROXY_INFO_KEYS = frozenset(
    {"HTTPProxy", "HTTPSProxy", "HttpProxy", "HttpsProxy", "NoProxy"}
)
_NETWORK_IDENTITY_KEYS = frozenset(
    {
        "EndpointID",
        "SandboxID",
        "SandboxKey",
        "MacAddress",
        "IPAddress",
        "IPv4Address",
        "IPv6Address",
        "GlobalIPv6Address",
        "LinkLocalIPv6Address",
        "Gateway",
        "IPv6Gateway",
    }
)
_CANONICAL_INFO_FIELDS = frozenset(
    {
        "ServerVersion",
        "KernelVersion",
        "OperatingSystem",
        "OSVersion",
        "OSType",
        "Architecture",
        "NCPU",
        "MemTotal",
        "Runtimes",
        "DefaultRuntime",
        "CgroupDriver",
        "CgroupVersion",
        "Driver",
        "Isolation",
        "SecurityOptions",
    }
)
_EPHEMERAL_CONTAINER_FIELDS = (
    "Id",
    "Name",
    "Created",
    "State",
    "RestartCount",
    "NetworkSettings",
    "GraphDriver",
    "ResolvConfPath",
    "HostnamePath",
    "HostsPath",
    "LogPath",
    "MountLabel",
    "ProcessLabel",
    "ExecIDs",
    "AppArmorProfile",
    "SizeRw",
    "SizeRootFs",
)


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def docker_container_reference(container: dict[str, Any]) -> dict[str, Any]:
    """Minimal reference (`id`, `name`, `image`) pointing at a captured Docker container."""
    ref: dict[str, Any] = {}
    if container.get("Id"):
        ref["id"] = str(container["Id"])
    if container.get("Name"):
        ref["name"] = str(container["Name"]).lstrip("/")
    cfg = container.get("Config")
    if isinstance(cfg, dict) and cfg.get("Image"):
        ref["image"] = str(cfg["Image"])
    elif container.get("Image"):
        ref["image"] = str(container["Image"])
    return ref


def _scrub_strings_only(
    node: Any,
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    prefix: str,
) -> Any:
    """Recursively scrub string leaves without rewriting arbitrary structural `Name`/`ID` keys."""
    if isinstance(node, dict):
        return {
            scrubber.scrub_string(
                str(k), field_path=prefix, salt=salt, stats=stats
            ): _scrub_strings_only(
                v, scrubber=scrubber, salt=salt, stats=stats, prefix=f"{prefix}.{k}"
            )
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [
            _scrub_strings_only(
                item, scrubber=scrubber, salt=salt, stats=stats, prefix=prefix
            )
            for item in node
        ]
    if isinstance(node, str):
        return scrubber.scrub_string(node, field_path=prefix, salt=salt, stats=stats)
    return node


def _pseudonymize_network_name(name: str, salt: str) -> str:
    if not name or name in _BUILTIN_DOCKER_NETWORKS:
        return name
    return pseudonymize("docker_network", name, salt)


def _scrub_docker_labels(
    labels: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    field_path: str,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_k, raw_v in labels.items():
        k = str(raw_k)
        v = "" if raw_v is None else str(raw_v)
        if scrubber.is_secret_key(k):
            out[withheld_key(k, salt)] = "<REDACTED_SECRET>"
            if stats:
                stats.record_redaction("secret_field", 1)
            continue
        if k in _PUBLIC_DOCKER_LABEL_KEYS or scrubber._is_allowed_metadata_key(k):
            out[k] = scrubber.scrub_string(
                v, field_path=f"{field_path}.{k}", salt=salt, stats=stats
            )
            continue
        readable = scrubber._is_readable_key(k) or any(
            k.startswith(p) for p in _READABLE_DOCKER_LABEL_PREFIXES
        )
        out_key = k if readable else withheld_key(k, salt)
        out[out_key] = withheld_token(v, salt, scope=("docker_label", k))
        if stats:
            stats.record_redaction("metadata_value_withheld", 1)
    return out


def _scrub_docker_env_list(
    env_list: list[Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    extra_allowed_env_keys: frozenset[str] | None = None,
) -> list[Any]:
    out: list[Any] = []
    for item in env_list:
        if not isinstance(item, str) or "=" not in item:
            out.append(
                scrubber.scrub_value(
                    item, field_path="docker.env", salt=salt, stats=stats
                )
            )
            continue
        key, val = item.split("=", 1)
        if scrubber.is_secret_key(key):
            out.append(f"{key}=<REDACTED_SECRET>")
            if stats:
                stats.record_redaction("secret_field", 1)
                stats.redacted_env_keys.add(key)
            continue
        if scrubber.is_allowed_public_env_key(key) or (
            extra_allowed_env_keys is not None
            and key in extra_allowed_env_keys
            and key not in scrubber.policy.blocked_public_env_keys
        ):
            cleaned = scrubber.scrub_string(
                val, field_path=f"docker.env.{key}", salt=salt, stats=stats
            )
            out.append(f"{key}={cleaned}")
        else:
            out.append(f"{key}={pseudonymize(f'env:{key}', val, salt)}")
            if stats:
                stats.record_redaction("env_redacted", 1)
                stats.redacted_env_keys.add(key)
    return out


def _scrub_args_or_cmd(
    items: list[Any],
    *,
    scrubber: PolicyScrubber,
    id_map: IdentityMap,
    salt: str,
    stats: ScrubStats | None,
    field_path: str,
) -> list[Any]:
    if all(isinstance(x, str) for x in items):
        return scrubber.scrub_args_list(items, identity_map=id_map, stats=stats)
    return [
        scrubber.scrub_value(
            a, field_path=field_path, salt=salt, identity_map=id_map, stats=stats
        )
        for a in items
    ]


def _scrub_docker_config(
    cfg: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    id_map: IdentityMap,
    prefix: str,
    extra_args: list[Any] | None = None,
) -> dict[str, Any]:
    raw_env_map: dict[str, str] = {}
    if isinstance(cfg.get("Env"), list):
        for entry in cfg["Env"]:
            if isinstance(entry, str) and "=" in entry:
                ek, ev = entry.split("=", 1)
                raw_env_map[ek] = ev
    combined_args: list[Any] = []
    if isinstance(cfg.get("Cmd"), list):
        combined_args.extend(cfg["Cmd"])
    if isinstance(extra_args, list):
        combined_args.extend(extra_args)
    referenced_env_keys = scrubber.extract_referenced_env_vars(
        cfg.get("Entrypoint"),
        combined_args,
        env_values=raw_env_map,
    )
    out: dict[str, Any] = {}
    for k, v in cfg.items():
        if k == "Hostname" and isinstance(v, str) and v:
            out[k] = pseudonymize("hostname", v, salt)
        elif k == "Domainname" and isinstance(v, str) and v:
            out[k] = pseudonymize("domainname", v, salt)
        elif k == "Env" and isinstance(v, list):
            out[k] = _scrub_docker_env_list(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                extra_allowed_env_keys=referenced_env_keys,
            )
        elif k == "Image" and isinstance(v, str):
            out[k] = scrubber.scrub_string(
                v, field_path=f"{prefix}.Image", salt=salt, stats=stats
            )
        elif k in ("Cmd", "Entrypoint") and isinstance(v, list):
            out[k] = _scrub_args_or_cmd(
                v,
                scrubber=scrubber,
                id_map=id_map,
                salt=salt,
                stats=stats,
                field_path=f"{prefix}.{k}",
            )
        elif k == "Labels" and isinstance(v, dict):
            out[k] = _scrub_docker_labels(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                field_path=f"{prefix}.Labels",
            )
        elif k == "Healthcheck" and isinstance(v, dict):
            hc = dict(v)
            if isinstance(hc.get("Test"), list):
                hc["Test"] = _scrub_args_or_cmd(
                    hc["Test"],
                    scrubber=scrubber,
                    id_map=id_map,
                    salt=salt,
                    stats=stats,
                    field_path=f"{prefix}.Healthcheck.Test",
                )
            out[k] = _scrub_strings_only(
                hc,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"{prefix}.Healthcheck",
            )
        else:
            out[k] = _scrub_strings_only(
                v, scrubber=scrubber, salt=salt, stats=stats, prefix=f"{prefix}.{k}"
            )
    return out


def _scrub_graph_driver(
    driver: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in driver.items():
        if k == "Data" and isinstance(v, dict):
            out[k] = {
                str(dk): (
                    pseudonymize("graphdriver_path", dv, salt)
                    if isinstance(dv, str) and dv
                    else dv
                )
                for dk, dv in v.items()
            }
        else:
            out[k] = _scrub_strings_only(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"docker.GraphDriver.{k}",
            )
    return out


def _scrub_mount_entry(
    mount: Any,
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    prefix: str,
) -> Any:
    if not isinstance(mount, dict):
        return _scrub_strings_only(
            mount, scrubber=scrubber, salt=salt, stats=stats, prefix=prefix
        )
    out: dict[str, Any] = {}
    for k, v in mount.items():
        if k == "Source" and isinstance(v, str) and v:
            out[k] = pseudonymize("mount_source", v, salt)
        elif k == "Name" and isinstance(v, str) and v:
            out[k] = pseudonymize("docker_volume", v, salt)
        elif k == "VolumeOptions" and isinstance(v, dict):
            vol_opts = dict(v)
            if isinstance(vol_opts.get("Labels"), dict):
                vol_opts["Labels"] = _scrub_docker_labels(
                    vol_opts["Labels"],
                    scrubber=scrubber,
                    salt=salt,
                    stats=stats,
                    field_path=f"{prefix}.VolumeOptions.Labels",
                )
            out[k] = _scrub_strings_only(
                vol_opts,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"{prefix}.VolumeOptions",
            )
        else:
            out[k] = _scrub_strings_only(
                v, scrubber=scrubber, salt=salt, stats=stats, prefix=f"{prefix}.{k}"
            )
    return out


def _scrub_container_mode_ref(value: str, salt: str) -> str:
    if value.startswith("container:"):
        target = value.split(":", 1)[1]
        if target:
            return f"container:{pseudonymize('docker_container_id', target, salt)}"
    return value


def _scrub_port_bindings(
    bindings: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    prefix: str,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for port_key, entries in bindings.items():
        if not isinstance(entries, list):
            out[str(port_key)] = entries
            continue
        cleaned_entries: list[Any] = []
        for entry in entries:
            if not isinstance(entry, dict):
                cleaned_entries.append(entry)
                continue
            item = dict(entry)
            host_ip = item.get("HostIp")
            if isinstance(host_ip, str) and host_ip not in _LOOPBACK_OR_WILDCARD_IPS:
                item["HostIp"] = pseudonymize("docker_ip", host_ip, salt)
            cleaned_entries.append(
                _scrub_strings_only(
                    item,
                    scrubber=scrubber,
                    salt=salt,
                    stats=stats,
                    prefix=f"{prefix}.{port_key}",
                )
            )
        out[str(port_key)] = cleaned_entries
    return out


def _scrub_docker_host_config(
    host_cfg: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in host_cfg.items():
        if k == "Binds" and isinstance(v, list):
            scrubbed_binds: list[Any] = []
            for b in v:
                if isinstance(b, str) and ":" in b:
                    src, rest = b.split(":", 1)
                    scrubbed_rest = scrubber.scrub_string(
                        rest,
                        field_path="docker.HostConfig.Binds",
                        salt=salt,
                        stats=stats,
                    )
                    scrubbed_binds.append(
                        f"{pseudonymize('mount_source', src, salt)}:{scrubbed_rest}"
                    )
                else:
                    scrubbed_binds.append(
                        scrubber.scrub_value(
                            b,
                            field_path="docker.HostConfig.Binds",
                            salt=salt,
                            stats=stats,
                        )
                    )
            out[k] = scrubbed_binds
        elif k == "Mounts" and isinstance(v, list):
            out[k] = [
                _scrub_mount_entry(
                    m,
                    scrubber=scrubber,
                    salt=salt,
                    stats=stats,
                    prefix="docker.HostConfig.Mounts",
                )
                for m in v
            ]
        elif k == "NetworkMode" and isinstance(v, str):
            if v.startswith("container:"):
                out[k] = _scrub_container_mode_ref(v, salt)
            else:
                out[k] = _pseudonymize_network_name(v, salt)
        elif k in ("IpcMode", "PidMode") and isinstance(v, str):
            out[k] = _scrub_container_mode_ref(v, salt)
        elif k == "PortBindings" and isinstance(v, dict):
            out[k] = _scrub_port_bindings(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix="docker.HostConfig.PortBindings",
            )
        elif k == "ExtraHosts" and isinstance(v, list):
            out[k] = [
                (
                    f"{pseudonymize('hostname', item.split(':', 1)[0], salt)}:"
                    f"{item.split(':', 1)[1] if item.split(':', 1)[1] in ('host-gateway', '127.0.0.1', '::1') else pseudonymize('docker_ip', item.split(':', 1)[1], salt)}"
                    if isinstance(item, str) and ":" in item
                    else _scrub_strings_only(
                        item,
                        scrubber=scrubber,
                        salt=salt,
                        stats=stats,
                        prefix="docker.HostConfig.ExtraHosts",
                    )
                )
                for item in v
            ]
        elif k == "Dns" and isinstance(v, list):
            out[k] = [
                (
                    pseudonymize("docker_ip", item, salt)
                    if isinstance(item, str) and item not in _LOOPBACK_OR_WILDCARD_IPS
                    else item
                )
                for item in v
            ]
        elif k == "DnsSearch" and isinstance(v, list):
            out[k] = [
                (
                    pseudonymize("domainname", item, salt)
                    if isinstance(item, str) and item
                    else item
                )
                for item in v
            ]
        elif k in ("Links", "VolumesFrom") and isinstance(v, list):
            out[k] = [
                (
                    pseudonymize("docker_container_name", item, salt)
                    if isinstance(item, str) and item
                    else item
                )
                for item in v
            ]
        elif k == "ContainerIDFile" and isinstance(v, str) and v:
            out[k] = pseudonymize("host_path", v, salt)
        elif k == "LogConfig" and isinstance(v, dict):
            lc = dict(v)
            if isinstance(lc.get("Config"), dict):
                lc["Config"] = {
                    str(lk): (
                        "<REDACTED_SECRET>"
                        if scrubber.is_secret_key(str(lk))
                        else scrubber.scrub_string(
                            str(lv),
                            field_path=f"docker.HostConfig.LogConfig.{lk}",
                            salt=salt,
                            stats=stats,
                        )
                    )
                    for lk, lv in lc["Config"].items()
                }
            out[k] = lc
        else:
            out[k] = _scrub_strings_only(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"docker.HostConfig.{k}",
            )
    return out


def _scrub_network_endpoint(
    endpoint: Any,
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
    prefix: str,
) -> Any:
    if not isinstance(endpoint, dict):
        return _scrub_strings_only(
            endpoint, scrubber=scrubber, salt=salt, stats=stats, prefix=prefix
        )
    out: dict[str, Any] = {}
    for k, v in endpoint.items():
        if k == "NetworkID" and isinstance(v, str) and v:
            out[k] = pseudonymize("docker_network_id", v, salt)
        elif k in _NETWORK_IDENTITY_KEYS and isinstance(v, str) and v:
            out[k] = pseudonymize(f"docker:{k}", v, salt)
        elif k in ("Aliases", "DNSNames") and isinstance(v, list):
            out[k] = [
                (
                    pseudonymize("docker_alias", item, salt)
                    if isinstance(item, str) and item
                    else item
                )
                for item in v
            ]
        elif k == "Links" and isinstance(v, list):
            out[k] = [
                (
                    pseudonymize("docker_container_name", item, salt)
                    if isinstance(item, str) and item
                    else item
                )
                for item in v
            ]
        elif k == "IPAMConfig" and isinstance(v, dict):
            ipam_out: dict[str, Any] = {}
            for ik, iv in v.items():
                if isinstance(iv, str) and iv:
                    ipam_out[ik] = pseudonymize("docker_ip", iv, salt)
                elif isinstance(iv, list):
                    ipam_out[ik] = [
                        (
                            pseudonymize("docker_ip", x, salt)
                            if isinstance(x, str) and x
                            else x
                        )
                        for x in iv
                    ]
                else:
                    ipam_out[ik] = iv
            out[k] = ipam_out
        else:
            out[k] = _scrub_strings_only(
                v, scrubber=scrubber, salt=salt, stats=stats, prefix=f"{prefix}.{k}"
            )
    return out


def _scrub_docker_network_settings(
    net: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in net.items():
        if k in _NETWORK_IDENTITY_KEYS and isinstance(v, str) and v:
            out[k] = pseudonymize(f"docker:{k}", v, salt)
        elif k == "Ports" and isinstance(v, dict):
            out[k] = _scrub_port_bindings(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix="docker.NetworkSettings.Ports",
            )
        elif k == "Networks" and isinstance(v, dict):
            nets_out: dict[str, Any] = {}
            for net_name, ep in v.items():
                scrubbed_name = _pseudonymize_network_name(str(net_name), salt)
                nets_out[scrubbed_name] = _scrub_network_endpoint(
                    ep,
                    scrubber=scrubber,
                    salt=salt,
                    stats=stats,
                    prefix=f"docker.NetworkSettings.Networks.{scrubbed_name}",
                )
            out[k] = nets_out
        elif k in ("SecondaryIPAddresses", "SecondaryIPv6Addresses") and isinstance(
            v, list
        ):
            out[k] = [
                (
                    {
                        **entry,
                        **(
                            {"Addr": pseudonymize("docker_ip", entry["Addr"], salt)}
                            if isinstance(entry.get("Addr"), str) and entry["Addr"]
                            else {}
                        ),
                    }
                    if isinstance(entry, dict)
                    else pseudonymize("docker_ip", str(entry), salt)
                )
                for entry in v
            ]
        else:
            out[k] = _scrub_strings_only(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"docker.NetworkSettings.{k}",
            )
    return out


def _scrub_docker_container(
    container: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    id_map = IdentityMap(salt=salt)
    out: dict[str, Any] = {}
    for k, v in container.items():
        if k == "Id" and isinstance(v, str):
            out[k] = pseudonymize("docker_container_id", v, salt)
        elif k == "Name" and isinstance(v, str):
            out[k] = "/" + pseudonymize("docker_container_name", v.lstrip("/"), salt)
        elif (
            k in ("ResolvConfPath", "HostnamePath", "HostsPath", "LogPath")
            and isinstance(v, str)
            and v
        ):
            out[k] = pseudonymize(k, v, salt)
        elif k == "Config" and isinstance(v, dict):
            out[k] = _scrub_docker_config(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                id_map=id_map,
                prefix="docker.Config",
                extra_args=container.get("Args")
                if isinstance(container.get("Args"), list)
                else None,
            )
        elif k == "Args" and isinstance(v, list):
            out[k] = _scrub_args_or_cmd(
                v,
                scrubber=scrubber,
                id_map=id_map,
                salt=salt,
                stats=stats,
                field_path="docker.Args",
            )
        elif k == "Mounts" and isinstance(v, list):
            out[k] = [
                _scrub_mount_entry(
                    m, scrubber=scrubber, salt=salt, stats=stats, prefix="docker.Mounts"
                )
                for m in v
            ]
        elif k == "HostConfig" and isinstance(v, dict):
            out[k] = _scrub_docker_host_config(
                v, scrubber=scrubber, salt=salt, stats=stats
            )
        elif k == "NetworkSettings" and isinstance(v, dict):
            out[k] = _scrub_docker_network_settings(
                v, scrubber=scrubber, salt=salt, stats=stats
            )
        elif k == "GraphDriver" and isinstance(v, dict):
            out[k] = _scrub_graph_driver(v, scrubber=scrubber, salt=salt, stats=stats)
        else:
            out[k] = _scrub_strings_only(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"docker.container.{k}",
            )
    return out


def _scrub_docker_image(
    image: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    id_map = IdentityMap(salt=salt)
    out: dict[str, Any] = {}
    for k, v in image.items():
        if k in ("Config", "ContainerConfig") and isinstance(v, dict):
            out[k] = _scrub_docker_config(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                id_map=id_map,
                prefix=f"docker.image.{k}",
            )
        elif k == "Container" and isinstance(v, str) and v:
            out[k] = pseudonymize("docker_container_id", v, salt)
        elif k == "GraphDriver" and isinstance(v, dict):
            out[k] = _scrub_graph_driver(v, scrubber=scrubber, salt=salt, stats=stats)
        else:
            out[k] = _scrub_strings_only(
                v, scrubber=scrubber, salt=salt, stats=stats, prefix=f"docker.image.{k}"
            )
    return out


def _scrub_docker_network(
    network: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in network.items():
        if k == "Name" and isinstance(v, str):
            out[k] = _pseudonymize_network_name(v, salt)
        elif k == "Id" and isinstance(v, str) and v:
            out[k] = pseudonymize("docker_network_id", v, salt)
        elif k == "Labels" and isinstance(v, dict):
            out[k] = _scrub_docker_labels(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                field_path="docker.network.Labels",
            )
        elif k == "IPAM" and isinstance(v, dict):
            ipam = dict(v)
            if isinstance(ipam.get("Config"), list):
                cfg_out: list[Any] = []
                for entry in ipam["Config"]:
                    if not isinstance(entry, dict):
                        cfg_out.append(entry)
                        continue
                    c_entry: dict[str, Any] = {}
                    for ck, cv in entry.items():
                        if (
                            ck in ("Subnet", "IPRange", "Gateway")
                            and isinstance(cv, str)
                            and cv
                        ):
                            c_entry[ck] = pseudonymize(
                                f"docker_ipam_{ck.lower()}", cv, salt
                            )
                        elif ck == "AuxiliaryAddresses" and isinstance(cv, dict):
                            c_entry[ck] = {
                                pseudonymize("hostname", str(ak), salt): pseudonymize(
                                    "docker_ip", str(av), salt
                                )
                                for ak, av in cv.items()
                            }
                        else:
                            c_entry[ck] = _scrub_strings_only(
                                cv,
                                scrubber=scrubber,
                                salt=salt,
                                stats=stats,
                                prefix=f"docker.network.IPAM.{ck}",
                            )
                    cfg_out.append(c_entry)
                ipam["Config"] = cfg_out
            out[k] = _scrub_strings_only(
                ipam,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix="docker.network.IPAM",
            )
        elif k == "Containers" and isinstance(v, dict):
            ctrs_out: dict[str, Any] = {}
            for cid, cinfo in v.items():
                scrubbed_cid = pseudonymize("docker_container_id", str(cid), salt)
                if isinstance(cinfo, dict):
                    c_out: dict[str, Any] = {}
                    for ck, cv in cinfo.items():
                        if ck == "Name" and isinstance(cv, str) and cv:
                            c_out[ck] = pseudonymize(
                                "docker_container_name", cv.lstrip("/"), salt
                            )
                        elif (
                            ck in _NETWORK_IDENTITY_KEYS and isinstance(cv, str) and cv
                        ):
                            c_out[ck] = pseudonymize(f"docker:{ck}", cv, salt)
                        else:
                            c_out[ck] = _scrub_strings_only(
                                cv,
                                scrubber=scrubber,
                                salt=salt,
                                stats=stats,
                                prefix=f"docker.network.Containers.{ck}",
                            )
                    ctrs_out[scrubbed_cid] = c_out
                else:
                    ctrs_out[scrubbed_cid] = cinfo
            out[k] = ctrs_out
        else:
            out[k] = _scrub_strings_only(
                v,
                scrubber=scrubber,
                salt=salt,
                stats=stats,
                prefix=f"docker.network.{k}",
            )
    return out


def _scrub_docker_info(
    info: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in info.items():
        if k == "ID" and isinstance(v, str) and v:
            out[k] = pseudonymize("docker_host_id", v, salt)
        elif k == "Name" and isinstance(v, str) and v:
            out[k] = pseudonymize("hostname", v, salt)
        elif k == "DockerRootDir" and isinstance(v, str) and v:
            out[k] = pseudonymize("docker_root_dir", v, salt)
        elif k in _PROXY_INFO_KEYS and isinstance(v, str) and v:
            out[k] = (
                "<REDACTED_PROXY>"
                if "@" in v
                else pseudonymize("docker_proxy", v, salt)
            )
            if stats:
                stats.record_redaction("proxy_url", 1)
        elif k in ("ClusterStore", "ClusterAdvertise") and isinstance(v, str) and v:
            out[k] = pseudonymize(f"docker:{k}", v, salt)
        elif k == "Swarm" and isinstance(v, dict):
            swarm_out: dict[str, Any] = {}
            for sk, sv in v.items():
                if sk == "NodeID" and isinstance(sv, str) and sv:
                    swarm_out[sk] = pseudonymize("docker_swarm_node_id", sv, salt)
                elif sk == "NodeAddr" and isinstance(sv, str) and sv:
                    swarm_out[sk] = pseudonymize("docker_ip", sv, salt)
                elif sk == "RemoteManagers" and isinstance(sv, list):
                    rms: list[Any] = []
                    for rm in sv:
                        if isinstance(rm, dict):
                            rm_out = dict(rm)
                            if (
                                isinstance(rm_out.get("NodeID"), str)
                                and rm_out["NodeID"]
                            ):
                                rm_out["NodeID"] = pseudonymize(
                                    "docker_swarm_node_id", rm_out["NodeID"], salt
                                )
                            if isinstance(rm_out.get("Addr"), str) and rm_out["Addr"]:
                                rm_out["Addr"] = pseudonymize(
                                    "docker_ip", rm_out["Addr"], salt
                                )
                            rms.append(rm_out)
                        else:
                            rms.append(rm)
                    swarm_out[sk] = rms
                elif sk == "Cluster" and isinstance(sv, dict):
                    cl_out = dict(sv)
                    if isinstance(cl_out.get("ID"), str) and cl_out["ID"]:
                        cl_out["ID"] = pseudonymize(
                            "docker_swarm_cluster_id", cl_out["ID"], salt
                        )
                    swarm_out[sk] = _scrub_strings_only(
                        cl_out,
                        scrubber=scrubber,
                        salt=salt,
                        stats=stats,
                        prefix="docker.info.Swarm.Cluster",
                    )
                else:
                    swarm_out[sk] = _scrub_strings_only(
                        sv,
                        scrubber=scrubber,
                        salt=salt,
                        stats=stats,
                        prefix=f"docker.info.Swarm.{sk}",
                    )
            out[k] = swarm_out
        elif k == "Labels" and isinstance(v, list):
            scrubbed_labels: list[Any] = []
            for item in v:
                if isinstance(item, str) and "=" in item:
                    lk, lv = item.split("=", 1)
                    if scrubber.is_secret_key(lk):
                        scrubbed_labels.append(
                            f"{withheld_key(lk, salt)}=<REDACTED_SECRET>"
                        )
                    else:
                        scrubbed_labels.append(
                            f"{withheld_key(lk, salt)}={withheld_token(lv, salt, scope=('docker_daemon_label', lk))}"
                        )
                elif isinstance(item, str):
                    scrubbed_labels.append(
                        withheld_token(item, salt, scope=("docker_daemon_label",))
                    )
                else:
                    scrubbed_labels.append(item)
            out[k] = scrubbed_labels
        elif k == "RegistryConfig" and isinstance(v, dict):
            rc_out: dict[str, Any] = {}
            for rk, rv in v.items():
                if rk == "IndexConfigs" and isinstance(rv, dict):
                    idx_out: dict[str, Any] = {}
                    for host_k, host_cfg in rv.items():
                        is_public = str(host_k).lower() in _PUBLIC_REGISTRY_HOSTS
                        out_host = (
                            str(host_k)
                            if is_public
                            else pseudonymize("docker_registry", str(host_k), salt)
                        )
                        if isinstance(host_cfg, dict):
                            hc_out = dict(host_cfg)
                            if isinstance(hc_out.get("Name"), str) and not is_public:
                                hc_out["Name"] = out_host
                            idx_out[out_host] = _scrub_strings_only(
                                hc_out,
                                scrubber=scrubber,
                                salt=salt,
                                stats=stats,
                                prefix="docker.info.RegistryConfig.IndexConfigs",
                            )
                        else:
                            idx_out[out_host] = host_cfg
                    rc_out[rk] = idx_out
                elif rk == "InsecureRegistryCIDRs" and isinstance(rv, list):
                    rc_out[rk] = [
                        (
                            item
                            if isinstance(item, str) and item in _LOOPBACK_CIDRS
                            else pseudonymize("docker_cidr", str(item), salt)
                        )
                        for item in rv
                    ]
                else:
                    rc_out[rk] = _scrub_strings_only(
                        rv,
                        scrubber=scrubber,
                        salt=salt,
                        stats=stats,
                        prefix=f"docker.info.RegistryConfig.{rk}",
                    )
            out[k] = rc_out
        elif k == "ClientInfo" and isinstance(v, dict):
            ci_out: dict[str, Any] = {}
            for ck, cv in v.items():
                if ck == "Context" and isinstance(cv, str) and cv and cv != "default":
                    ci_out[ck] = pseudonymize("docker_context", cv, salt)
                elif ck == "Plugins" and isinstance(cv, list):
                    plugs: list[Any] = []
                    for p in cv:
                        if isinstance(p, dict):
                            p_out = dict(p)
                            ppath = p_out.get("Path")
                            if isinstance(ppath, str) and ppath.startswith(
                                ("/home/", "/Users/", "/usr/local/google/")
                            ):
                                p_out["Path"] = pseudonymize("host_path", ppath, salt)
                            plugs.append(
                                _scrub_strings_only(
                                    p_out,
                                    scrubber=scrubber,
                                    salt=salt,
                                    stats=stats,
                                    prefix="docker.info.ClientInfo.Plugins",
                                )
                            )
                        else:
                            plugs.append(p)
                    ci_out[ck] = plugs
                else:
                    ci_out[ck] = _scrub_strings_only(
                        cv,
                        scrubber=scrubber,
                        salt=salt,
                        stats=stats,
                        prefix=f"docker.info.ClientInfo.{ck}",
                    )
            out[k] = ci_out
        else:
            out[k] = _scrub_strings_only(
                v, scrubber=scrubber, salt=salt, stats=stats, prefix=f"docker.info.{k}"
            )
    return out


def _scrub_docker_version(
    version: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None,
) -> dict[str, Any]:
    out = _scrub_strings_only(
        version, scrubber=scrubber, salt=salt, stats=stats, prefix="docker.version"
    )
    if isinstance(out, dict) and isinstance(out.get("Client"), dict):
        ctx = out["Client"].get("Context")
        if isinstance(ctx, str) and ctx and ctx != "default":
            out["Client"]["Context"] = pseudonymize("docker_context", ctx, salt)
    return out


def scrub_docker_section(
    section: DockerSection,
    *,
    scrubber: PolicyScrubber,
    salt: str,
    stats: ScrubStats | None = None,
) -> DockerSection:
    """Return a scrubbed copy of a `DockerSection` using the shared `PolicyScrubber`."""
    if scrubber.is_secrets_only:
        raw = section.model_dump(mode="json")
        return DockerSection.model_validate(
            scrubber.scrub_value(raw, field_path="docker", stats=stats)
        )
    out_targets: list[dict[str, Any]] = []
    for t in section.targets:
        t_copy: dict[str, Any] = {}
        for k, v in t.items():
            if k in ("id", "Id") and isinstance(v, str):
                t_copy[k] = pseudonymize("docker_container_id", v, salt)
            elif k in ("name", "Name") and isinstance(v, str):
                t_copy[k] = pseudonymize("docker_container_name", v.lstrip("/"), salt)
            else:
                t_copy[k] = scrubber.scrub_value(
                    v, field_path=f"docker.targets.{k}", salt=salt, stats=stats
                )
        out_targets.append(t_copy)

    out_obs: list[DockerObservation] = []
    for obs in section.observations:
        out_obs.append(
            DockerObservation(
                time=obs.time,
                version=(
                    _scrub_docker_version(
                        obs.version, scrubber=scrubber, salt=salt, stats=stats
                    )
                    if obs.version is not None
                    else None
                ),
                info=(
                    _scrub_docker_info(
                        obs.info, scrubber=scrubber, salt=salt, stats=stats
                    )
                    if obs.info is not None
                    else None
                ),
                containers=[
                    _scrub_docker_container(
                        c, scrubber=scrubber, salt=salt, stats=stats
                    )
                    for c in obs.containers
                ],
                images=[
                    _scrub_docker_image(img, scrubber=scrubber, salt=salt, stats=stats)
                    for img in obs.images
                ],
                networks=[
                    _scrub_docker_network(
                        net, scrubber=scrubber, salt=salt, stats=stats
                    )
                    for net in obs.networks
                ],
                reads=[
                    DockerRead(
                        path=scrubber.scrub_string(
                            r.path,
                            field_path="docker.reads.path",
                            salt=salt,
                            stats=stats,
                        ),
                        ok=r.ok,
                        error=(
                            scrubber.scrub_string(
                                r.error,
                                field_path="docker.reads.error",
                                salt=salt,
                                stats=stats,
                            )
                            if r.error
                            else None
                        ),
                    )
                    for r in obs.reads
                ],
            )
        )

    return DockerSection(targets=out_targets, observations=out_obs)


def _strip_withheld_label_entries(labels: Any) -> Any:
    if not isinstance(labels, dict):
        return labels
    return {k: v for k, v in labels.items() if not is_withheld_token(k)}


def canonical_docker_payload(
    obs_dict: dict[str, Any],
    *,
    scrubber: PolicyScrubber,
) -> dict[str, Any]:
    """Deterministic, salt-independent canonical form of a `DockerObservation` for `stack_hash`."""
    obs = DockerObservation.model_validate(obs_dict)
    scrubbed = scrub_docker_section(
        DockerSection(observations=[obs]), scrubber=scrubber, salt=CANONICAL_SALT
    ).observations[0]

    containers: list[dict[str, Any]] = []
    for c in scrubbed.containers:
        c_norm = copy.deepcopy(c)
        for ephemeral in _EPHEMERAL_CONTAINER_FIELDS:
            c_norm.pop(ephemeral, None)
        cfg = c_norm.get("Config")
        if isinstance(cfg, dict):
            cfg.pop("Hostname", None)
            cfg.pop("Domainname", None)
            if isinstance(cfg.get("Labels"), dict):
                cleaned_labels = _strip_withheld_label_entries(cfg["Labels"])
                if cleaned_labels:
                    cfg["Labels"] = cleaned_labels
                else:
                    cfg.pop("Labels", None)
            if isinstance(cfg.get("Env"), list):
                cfg["Env"] = sorted(str(e) for e in cfg["Env"])
        host_cfg = c_norm.get("HostConfig")
        if isinstance(host_cfg, dict):
            host_cfg.pop("ContainerIDFile", None)
        containers.append(c_norm)

    images: list[dict[str, Any]] = []
    for img in scrubbed.images:
        img_norm = copy.deepcopy(img)
        for ephemeral in ("GraphDriver", "Metadata", "Container"):
            img_norm.pop(ephemeral, None)
        for cfg_key in ("Config", "ContainerConfig"):
            icfg = img_norm.get(cfg_key)
            if isinstance(icfg, dict):
                icfg.pop("Hostname", None)
                icfg.pop("Domainname", None)
                if isinstance(icfg.get("Labels"), dict):
                    cleaned_labels = _strip_withheld_label_entries(icfg["Labels"])
                    if cleaned_labels:
                        icfg["Labels"] = cleaned_labels
                    else:
                        icfg.pop("Labels", None)
                if isinstance(icfg.get("Env"), list):
                    icfg["Env"] = sorted(str(e) for e in icfg["Env"])
        images.append(img_norm)

    return {
        "version": scrubbed.version,
        "info": (
            {k: v for k, v in scrubbed.info.items() if k in _CANONICAL_INFO_FIELDS}
            if scrubbed.info is not None
            else None
        ),
        "containers": sorted(containers, key=sha256_hex),
        "images": sorted(images, key=sha256_hex),
    }

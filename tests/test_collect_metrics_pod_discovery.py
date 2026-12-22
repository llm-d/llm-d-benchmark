"""Pod discovery in collect_metrics.sh (get_pod_info / get_epp_pod_info).

The real shell functions run against a fake kubectl that serves a list of pods
and evaluates label selectors (equality, existence, set-based) the way the API
server does, so each case checks which pods the harness would scrape.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
import yaml

COLLECT_METRICS = (
    Path(__file__).resolve().parent.parent
    / "workload"
    / "harnesses"
    / "collect_metrics.sh"
)

# Fake kubectl: supports exactly the calls the discovery functions make.
#   get pods -l SEL --field-selector=status.phase=Running -o jsonpath=...
#   get pods -n NS                      (table: NAME READY STATUS ...)
#   get pod -n NS NAME -o jsonpath='{.status.podIP}'
_FAKE_KUBECTL = r"""
import json, os, re, sys

pods = json.load(open(os.environ["FAKE_PODS"]))
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write(json.dumps(args) + "\n")


def opt(name):
    for i, a in enumerate(args):
        if a == name:
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def requirements(selector):
    parts, depth, cur = [], 0, ""
    for ch in selector:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def matches(labels, selector):
    for req in requirements(selector):
        m = re.fullmatch(r"(\S+)\s+(in|notin)\s+\((.*)\)", req)
        if m:
            key, op, values = m.group(1), m.group(2), {
                v.strip() for v in m.group(3).split(",")
            }
            if op == "in" and labels.get(key) not in values:
                return False
            if op == "notin" and key in labels and labels[key] in values:
                return False
        elif req.startswith("!"):
            if req[1:] in labels:
                return False
        elif "!=" in req:
            key, value = req.split("!=", 1)
            if labels.get(key) == value:
                return False
        elif "=" in req:
            key, value = req.split("=", 1)
            if labels.get(key.rstrip("=")) != value:
                return False
        elif req not in labels:
            return False
    return True


positional, skip = [], False
for a in args:
    if skip:
        skip = False
    elif a in ("-n", "--namespace", "-o", "-l"):
        skip = True
    elif not a.startswith("-"):
        positional.append(a)

if positional[:2] == ["get", "pod"]:
    name = positional[2]
    for p in pods:
        if p["name"] == name:
            print(p["ip"], end="")
    sys.exit(0)

selector = opt("-l")
if opt("-o") == "json":
    if positional[1:2] == ["resourceclaims"]:
        print('{"items": []}')
        sys.exit(0)
    items = (
        pods
        if selector is None
        else [p for p in pods if matches(p["labels"], selector)]
    )
    print(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "PodList",
                "items": [
                    {
                        "metadata": {"name": p["name"], "labels": p["labels"]},
                        "spec": (
                            {"nodeName": "node-1"}
                            if p["phase"] == "Running"
                            else {}
                        ),
                        "status": {
                            "phase": p["phase"],
                            "conditions": [
                                {
                                    "type": "Ready",
                                    "status": (
                                        "True" if p["phase"] == "Running" else "False"
                                    ),
                                }
                            ],
                        },
                    }
                    for p in items
                ],
            }
        )
    )
    sys.exit(0)
if selector is None:
    print("NAME READY STATUS RESTARTS AGE")
    for p in pods:
        print(f"{p['name']} 1/1 {p['phase']} 0 1d")
    sys.exit(0)

phase = (opt("--field-selector") or "").removeprefix("status.phase=")
for p in pods:
    if matches(p["labels"], selector) and (not phase or p["phase"] == phase):
        print(f"{p['name']} {p['ip']}")
"""


def _pod(name: str, labels: dict[str, str], phase: str = "Running") -> dict:
    crc = zlib.crc32(name.encode())
    ip = f"10.{crc % 250}.{crc // 250 % 250}.{crc // 62500 % 250}"
    return {"name": name, "labels": labels, "phase": phase, "ip": ip}


def _discover(tmp_path: Path, pods: list[dict], function: str, **env: str) -> list[str]:
    """Run a discovery function; return the discovered pod names."""
    pods_file = tmp_path / "pods.json"
    pods_file.write_text(json.dumps(pods))
    fake = tmp_path / "kubectl"
    fake.write_text(f"#!{sys.executable}\n{_FAKE_KUBECTL}")
    fake.chmod(0o755)
    functions = tmp_path / "collect_metrics_functions.sh"
    functions.write_text(
        COLLECT_METRICS.read_text().split("# Main command dispatcher")[0]
    )
    base_env = {
        k: v for k, v in os.environ.items() if not k.startswith("LLMDBENCH_METRICS_")
    }
    result = subprocess.run(
        # Called in a command substitution, as collect_metrics_snapshot does.
        ["bash", "-c", f'source {functions}; info=$({function} ns); echo "$info"'],
        env={
            **base_env,
            "KUBECTL_CMD": str(fake),
            "FAKE_PODS": str(pods_file),
            "FAKE_CALLS": str(tmp_path / "calls.log"),
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(tmp_path),
            **env,
        },
        check=True,
        capture_output=True,
        text=True,
    )
    lines = [line.split() for line in result.stdout.splitlines() if line.strip()]
    by_name = {p["name"]: p["ip"] for p in pods}
    for name, ip in lines:
        assert by_name[name] == ip
    return [name for name, _ in lines]


# --- Fixtures modelled on real deployments ---------------------------------

MODELSERVICE = [
    _pod(
        "ms-decode-abc",
        {
            "llm-d.ai/inferenceServing": "true",
            "llm-d.ai/role": "decode",
            "llm-d.ai/model": "m",
        },
    ),
    _pod(
        "ms-prefill-abc",
        {
            "llm-d.ai/inferenceServing": "true",
            "llm-d.ai/role": "prefill",
            "llm-d.ai/model": "m",
        },
    ),
    _pod(
        "ms-decode-old",
        {"llm-d.ai/inferenceServing": "true", "llm-d.ai/role": "decode"},
        phase="Failed",
    ),
    _pod("gaie-m-epp-xyz", {"inferencepool": "gaie-m-epp"}),
    # FMA requester: role=requester, never a vLLM server.
    _pod("fma-requester-1", {"llm-d.ai/role": "requester"}),
]

STANDALONE = [
    _pod("vllm-standalone-m-0", {"stood-up-via": "standalone", "app": "m"}),
    _pod("unrelated-decode-tool", {"app": "tool"}),
]

# llm-d guide deployed with LeaderWorkerSet + the llm-d router chart.
LLMD_GUIDE = [
    _pod(
        f"glm-production-0-40c5-{role}-0{suffix}",
        {
            "llm-d.ai/role": role,
            "llm-d.ai/model": "GLM-5.3",
            "leaderworkerset.sigs.k8s.io/worker-index": str(index),
        },
    )
    for role in ("decode", "prefill")
    for index, suffix in ((0, ""), (1, "-1"), (2, "-2"), (3, "-3"))
] + [
    _pod(
        "glm-g1-decode-epp-6f8f-m7hmz",
        {
            "llm-d-router-gateway": "glm-g1-decode-epp",
            "llm-d.ai/igw-mode": "llm-d-router-gateway",
        },
    ),
    _pod(
        "glm-g1-epp-ccdc-l4sx4",
        {
            "llm-d-router-gateway": "glm-g1-epp",
            "llm-d.ai/igw-mode": "llm-d-router-gateway",
        },
    ),
    _pod(
        "glm-production-epp-v36-54bd-qf7kd",
        {"llm-d.ai/component": "epp"},
    ),
    _pod(
        "glm-rehearsal-epp-decode-v38-f975-lzw6l",
        {"llm-d.ai/component": "epp"},
    ),
    _pod(
        "glm-g1-decode-epp-6f8f-2sjvq",
        {"llm-d.ai/igw-mode": "llm-d-router-gateway"},
        phase="Failed",
    ),
    _pod("glm-production-proxy-5778-hmpw9", {"llm-d.ai/component": "proxy"}),
    _pod("glm-g1-coordinator-5987-99j7x", {"app.kubernetes.io/component": "x"}),
]
LLMD_GUIDE_VLLM = [p["name"] for p in LLMD_GUIDE[:8]]
LLMD_GUIDE_EPP = [
    "glm-g1-decode-epp-6f8f-m7hmz",
    "glm-g1-epp-ccdc-l4sx4",
    "glm-production-epp-v36-54bd-qf7kd",
    "glm-rehearsal-epp-decode-v38-f975-lzw6l",
]

# No useful labels at all: only names identify the pods.
NAME_ONLY = [
    _pod("m-decode-0", {"app": "m"}),
    _pod("m-decode-1", {"app": "m"}),
    _pod("m-decode-epp-abc", {"app": "m-epp"}),
    _pod("m-decode-2", {"app": "m"}, phase="Pending"),
]


# --- vLLM pods: existing setups are unchanged ------------------------------


def test_modelservice_labels(tmp_path: Path) -> None:
    assert _discover(tmp_path, MODELSERVICE, "get_pod_info") == [
        "ms-decode-abc",
        "ms-prefill-abc",
    ]
    # One kubectl call, exactly as before: nothing new runs when the label matches.
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert len(calls) == 1
    assert "llm-d.ai/inferenceServing=true" in json.loads(calls[0])


def test_standalone_label(tmp_path: Path) -> None:
    assert _discover(tmp_path, STANDALONE, "get_pod_info") == ["vllm-standalone-m-0"]


def test_modelservice_label_wins_over_role_labels(tmp_path: Path) -> None:
    pods = MODELSERVICE + LLMD_GUIDE
    assert _discover(tmp_path, pods, "get_pod_info") == [
        "ms-decode-abc",
        "ms-prefill-abc",
    ]


def test_name_pattern_fallback(tmp_path: Path) -> None:
    pods = [p for p in NAME_ONLY if "epp" not in p["name"]]
    assert _discover(tmp_path, pods, "get_pod_info") == ["m-decode-0", "m-decode-1"]


def test_custom_name_pattern_keeps_precedence_over_role_labels(
    tmp_path: Path,
) -> None:
    assert _discover(
        tmp_path,
        LLMD_GUIDE,
        "get_pod_info",
        LLMDBENCH_METRICS_POD_PATTERN="prefill",
    ) == [p for p in LLMD_GUIDE_VLLM if "prefill" in p]


# --- vLLM pods: llm-d role labels (regression: old code scraped the EPPs) ---


def test_llmd_role_labels_find_all_lws_pods_and_no_epp(tmp_path: Path) -> None:
    found = _discover(tmp_path, LLMD_GUIDE, "get_pod_info")
    assert found == LLMD_GUIDE_VLLM
    assert not any("epp" in name for name in found)


def test_name_fallback_skips_epp_pods(tmp_path: Path) -> None:
    found = _discover(tmp_path, NAME_ONLY, "get_pod_info")
    assert "m-decode-epp-abc" not in found


# --- vLLM pods: explicit selector ------------------------------------------


def test_explicit_selector_overrides_discovery(tmp_path: Path) -> None:
    found = _discover(
        tmp_path,
        MODELSERVICE + LLMD_GUIDE,
        "get_pod_info",
        LLMDBENCH_METRICS_POD_SELECTOR=(
            "llm-d.ai/model=GLM-5.3,llm-d.ai/role in (decode),"
            "leaderworkerset.sigs.k8s.io/worker-index=0"
        ),
    )
    assert found == ["glm-production-0-40c5-decode-0"]


def test_explicit_selector_matching_nothing_does_not_fall_back(
    tmp_path: Path,
) -> None:
    found = _discover(
        tmp_path,
        NAME_ONLY,
        "get_pod_info",
        LLMDBENCH_METRICS_POD_SELECTOR="app=does-not-exist",
    )
    assert found == []


# --- EPP pods ---------------------------------------------------------------


def test_epp_inferencepool_label(tmp_path: Path) -> None:
    assert _discover(tmp_path, MODELSERVICE, "get_epp_pod_info") == ["gaie-m-epp-xyz"]


def test_epp_llmd_router_labels(tmp_path: Path) -> None:
    found = _discover(tmp_path, LLMD_GUIDE, "get_epp_pod_info")
    assert sorted(found) == sorted(LLMD_GUIDE_EPP)


def test_epp_labels_add_to_name_matches(tmp_path: Path) -> None:
    """EPPs found by name are kept next to labelled ones (as before the labels)."""
    pods = [
        _pod("ds-flash-epp-c8d8-jwks7", {"app.kubernetes.io/name": "ds-flash-epp"}),
        _pod("ds-flash-rehearsal-epp-v36-576gp", {"llm-d.ai/component": "epp"}),
        _pod("ds-flash-scheduler-abc", {"llm-d.ai/component": "epp"}),
        _pod("ds-flash-proxy-d945-gppv4", {"llm-d.ai/component": "proxy"}),
    ]
    assert _discover(tmp_path, pods, "get_epp_pod_info") == [
        "ds-flash-rehearsal-epp-v36-576gp",
        "ds-flash-scheduler-abc",
        "ds-flash-epp-c8d8-jwks7",
    ]


def test_epp_found_by_label_without_epp_in_name(tmp_path: Path) -> None:
    pods = [
        _pod("router-scheduler-abc", {"llm-d.ai/component": "epp"}),
        _pod("gw-scheduler-def", {"llm-d.ai/igw-mode": "llm-d-router-gateway"}),
    ]
    assert _discover(tmp_path, pods, "get_epp_pod_info") == [
        "router-scheduler-abc",
        "gw-scheduler-def",
    ]


def test_epp_pod_with_both_llmd_labels_listed_once(tmp_path: Path) -> None:
    pods = [
        _pod(
            "x-epp-1",
            {"llm-d.ai/component": "epp", "llm-d.ai/igw-mode": "standalone"},
        )
    ]
    assert _discover(tmp_path, pods, "get_epp_pod_info") == ["x-epp-1"]


def test_epp_name_fallback(tmp_path: Path) -> None:
    assert _discover(tmp_path, NAME_ONLY, "get_epp_pod_info") == ["m-decode-epp-abc"]


def test_epp_explicit_selector(tmp_path: Path) -> None:
    assert _discover(
        tmp_path,
        LLMD_GUIDE,
        "get_epp_pod_info",
        LLMDBENCH_METRICS_EPP_POD_SELECTOR="llm-d-router-gateway=glm-g1-decode-epp",
    ) == ["glm-g1-decode-epp-6f8f-m7hmz"]


# --- Accelerator allocation: explicit selector scopes the snapshot ------------


def _accelerator_snapshot(tmp_path: Path, pods: list[dict], **env: str) -> dict:
    """Run collect_accelerator_allocation; return the parsed timeseries."""
    pods_file = tmp_path / "pods.json"
    pods_file.write_text(json.dumps(pods))
    fake = tmp_path / "kubectl"
    fake.write_text(f"#!{sys.executable}\n{_FAKE_KUBECTL}")
    fake.chmod(0o755)
    functions = tmp_path / "collect_metrics_functions.sh"
    functions.write_text(
        COLLECT_METRICS.read_text().split("# Main command dispatcher")[0]
    )
    base_env = {
        k: v for k, v in os.environ.items() if not k.startswith("LLMDBENCH_METRICS_")
    }
    harnesses = COLLECT_METRICS.parent
    run_script = f"source {functions}; SCRIPT_DIR={harnesses}; "
    run_script += "collect_accelerator_allocation"
    subprocess.run(
        # collect_accelerator_allocation runs accelerator_accounting.py from
        # SCRIPT_DIR, which the test points back at the real harnesses dir.
        ["bash", "-c", run_script],
        env={
            **base_env,
            "KUBECTL_CMD": str(fake),
            "FAKE_PODS": str(pods_file),
            "FAKE_CALLS": str(tmp_path / "calls.log"),
            "LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR": str(tmp_path),
            "LLMDBENCH_VLLM_COMMON_NAMESPACE": "ns",
            **env,
        },
        check=True,
        capture_output=True,
        text=True,
    )
    timeseries = tmp_path / "metrics" / "processed"
    timeseries = timeseries / "accelerator_allocation_timeseries.json"
    return json.loads(timeseries.read_text())


def test_accelerator_snapshot_lists_every_pod_without_selector(
    tmp_path: Path,
) -> None:
    pods = MODELSERVICE + STANDALONE
    ts = _accelerator_snapshot(tmp_path, pods)
    names = {p["name"] for p in ts["snapshots"][-1]["pods"]}
    # Terminal-phase pods (ms-decode-old, Failed) are excluded by design;
    # everything else in the namespace is in the snapshot.
    assert names == {p["name"] for p in pods if p["phase"] != "Failed"}


def test_accelerator_snapshot_respects_explicit_selector(tmp_path: Path) -> None:
    ts = _accelerator_snapshot(
        tmp_path,
        MODELSERVICE + STANDALONE,
        LLMDBENCH_METRICS_POD_SELECTOR="llm-d.ai/model=m",
    )
    names = {p["name"] for p in ts["snapshots"][-1]["pods"]}
    # Only the pods the selector matches -- the standalone and EPP pods in
    # the shared namespace are not billed to this run.
    assert names == {"ms-decode-abc", "ms-prefill-abc"}


def test_accelerator_snapshot_selector_wins_over_model_filter(
    tmp_path: Path,
) -> None:
    # LLMDBENCH_HARNESS_STACK_NAME is always populated in a real harness pod.
    # An explicit selector is authoritative, so a stack name that does not
    # match the pods' llm-d.ai/model labels must not empty the snapshot.
    ts = _accelerator_snapshot(
        tmp_path,
        MODELSERVICE,
        LLMDBENCH_METRICS_POD_SELECTOR="llm-d.ai/role=decode",
        LLMDBENCH_HARNESS_STACK_NAME="some-other-stack",
    )
    names = [p["name"] for p in ts["snapshots"][-1]["pods"]]
    assert names == ["ms-decode-abc"]


def test_accelerator_snapshot_keeps_pending_pods_with_selector(
    tmp_path: Path,
) -> None:
    # Unlike pod discovery (status.phase=Running), the snapshot keeps Pending
    # pods: they carry the scheduled/ready billing information.
    pods = [
        _pod("m-decode-0", {"llm-d.ai/model": "m"}, phase="Running"),
        _pod("m-decode-1", {"llm-d.ai/model": "m"}, phase="Pending"),
    ]
    ts = _accelerator_snapshot(
        tmp_path, pods, LLMDBENCH_METRICS_POD_SELECTOR="llm-d.ai/model=m"
    )
    entries = {p["name"]: p for p in ts["snapshots"][-1]["pods"]}
    assert set(entries) == {"m-decode-0", "m-decode-1"}
    assert entries["m-decode-1"]["scheduled"] is False
    assert entries["m-decode-1"]["ready"] is False


def test_accelerator_snapshot_passes_selector_to_kubectl(tmp_path: Path) -> None:
    _accelerator_snapshot(
        tmp_path,
        MODELSERVICE,
        LLMDBENCH_METRICS_POD_SELECTOR="llm-d.ai/model=m",
    )
    calls = [
        json.loads(line) for line in (tmp_path / "calls.log").read_text().splitlines()
    ]
    pods_calls = [args for args in calls if "pods" in args]
    assert any("-l" in args and "llm-d.ai/model=m" in args for args in pods_calls), (
        pods_calls
    )


@pytest.mark.parametrize(
    "selector",
    ["llm-d.ai/role in (decode,prefill)", "app notin (a, b),!x", "k!=v,k2"],
)
def test_fake_kubectl_parses_selectors(tmp_path: Path, selector: str) -> None:
    """Guard the fake itself: it must accept the selector forms used above."""
    _discover(
        tmp_path,
        LLMD_GUIDE,
        "get_pod_info",
        LLMDBENCH_METRICS_POD_SELECTOR=selector,
    )


# --- Config plumbing: monitoring.podSelector / eppPodSelector -> pod env -----

_REPO = Path(__file__).resolve().parent.parent
_STEP_PATH = _REPO / "llmdbenchmark" / "run" / "steps" / "step_07_deploy_harness.py"
_HARNESS_POD_TEMPLATE = (
    _REPO / "config" / "templates" / "jinja" / "20_harness_pod.yaml.j2"
)


def _harness_pod_env(monitoring: dict) -> dict[str, str]:
    spec = importlib.util.spec_from_file_location(
        "step_07_deploy_harness_pod_discovery", _STEP_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    values = {
        "pod_name": "bench-pod",
        "harness_command": "llm-d-benchmark.sh",
        "deploy_method": "modelservice",
        "cluster_type": "kind",
        "endpoint_url": "http://endpoint",
        "stack_type": "llm-d",
        "experiment_id": "exp-1",
        "results_dir": "/requests/exp-1",
        "model_id_label": "model",
        "namespace": {"name": "bench"},
        "model": {"name": "test-model"},
        "images": {
            "benchmark": {
                "repository": "example.com/bench",
                "tag": "latest",
                "pullPolicy": "IfNotPresent",
            }
        },
        "harness": {
            "name": "inference-perf",
            "namespace": "bench",
            "podLabel": "llmdbench-harness-launcher",
            "resources": {"cpu": "1", "memory": "1Gi"},
            "inferencePerf": {"rayonNumThreads": "1"},
            "resultsDirPrefix": "/requests",
            "stackName": "model",
        },
        "experiment": {"workspaceDir": "/workspace"},
        "vllmCommon": {"inferencePort": 8000},
        "standalone": {
            "enabled": False,
            "launcher": {"enabled": False},
            "vllm": {"loadFormat": "auto"},
        },
        "fma": {"enabled": False},
        "storage": {"workloadPvc": {"name": "workload-pvc"}},
        "huggingface": {"enabled": False},
        "monitoring": {
            "metricsScrapeEnabled": True,
            "metricsPath": "/metrics",
            **monitoring,
        },
        "decode": {"vllm": {"port": 8200}},
        "router": {"monitoring": {}},
    }
    rendered = module.DeployHarnessStep._render_template(
        _HARNESS_POD_TEMPLATE.read_text(encoding="utf-8"), values
    )
    pod = yaml.safe_load(rendered)
    return {
        item["name"]: item.get("value") for item in pod["spec"]["containers"][0]["env"]
    }


def test_selectors_reach_the_harness_pod() -> None:
    selector = "llm-d.ai/model=GLM-5.3,llm-d.ai/role in (decode,prefill)"
    env = _harness_pod_env(
        {"podSelector": selector, "eppPodSelector": "llm-d.ai/igw-mode"}
    )
    assert env["LLMDBENCH_METRICS_POD_SELECTOR"] == selector
    assert env["LLMDBENCH_METRICS_EPP_POD_SELECTOR"] == "llm-d.ai/igw-mode"


@pytest.mark.parametrize("monitoring", [{}, {"podSelector": "", "eppPodSelector": ""}])
def test_empty_selectors_render_no_env(monitoring: dict) -> None:
    """Unset or empty: no env entry, so -g / extraEnvVars can still set them."""
    env = _harness_pod_env(monitoring)
    assert "LLMDBENCH_METRICS_POD_SELECTOR" not in env
    assert "LLMDBENCH_METRICS_EPP_POD_SELECTOR" not in env


def test_defaults_leave_selectors_empty() -> None:
    defaults = yaml.safe_load(
        (_REPO / "config" / "templates" / "values" / "defaults.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert defaults["monitoring"]["podSelector"] == ""
    assert defaults["monitoring"]["eppPodSelector"] == ""

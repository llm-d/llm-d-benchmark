"""Unit tests for collectors."""

# pylint: disable=duplicate-code,protected-access

import unittest
from typing import Optional
from unittest.mock import Mock

import pykube
from llmd_benchmark_report.schema_v0_2_components import HostType

from llm_d_stack_discovery.discovery.collectors.base import BaseCollector
from llm_d_stack_discovery.discovery.collectors.vllm import VLLMCollector
from llm_d_stack_discovery.models.components import Component


class _ConcreteCollector(BaseCollector):
    """Minimal concrete subclass of BaseCollector for testing."""

    def collect(self, resource: pykube.objects.APIObject) -> Optional[Component]:
        return None


class TestBaseCollector(unittest.TestCase):
    """Test BaseCollector functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.api = Mock()
        self.collector = _ConcreteCollector(self.api)

    def test_filter_env_vars(self):
        """Test environment variable filtering."""
        env_vars = [
            {"name": "MODEL_NAME", "value": "llama-2"},
            {"name": "HF_TOKEN", "value": "hf_abcdef123456"},
            {"name": "API_KEY", "value": "sk-1234567890"},
            {"name": "PORT", "value": "8000"},
            {"name": "SECRET_PASSWORD", "value": "supersecret"},
        ]

        filtered = self.collector._filter_env_vars(env_vars)

        # Check that sensitive values are redacted
        for env in filtered:
            if (
                "TOKEN" in env["name"]
                or "KEY" in env["name"]
                or "SECRET" in env["name"]
            ):
                self.assertEqual(env["value"], "<REDACTED>")
            else:
                self.assertNotEqual(env["value"], "<REDACTED>")

    def test_parse_command_args(self):
        """Test command and argument parsing."""
        command = ["python", "-m", "vllm.entrypoints.openai.api_server"]
        args = [
            "--model",
            "meta-llama/Llama-2-70b",
            "--tensor-parallel-size",
            "8",
            "--port",
            "8000",
            "--gpu-memory-utilization",
            "0.95",
            "--enable-prefix-caching",
        ]

        parsed = self.collector.parse_command_args(command, args)

        self.assertEqual(parsed["command"], "python")
        self.assertEqual(parsed["flags"]["model"], "meta-llama/Llama-2-70b")
        self.assertEqual(parsed["flags"]["tensor-parallel-size"], "8")
        self.assertEqual(parsed["flags"]["port"], "8000")
        self.assertEqual(parsed["flags"]["gpu-memory-utilization"], "0.95")
        self.assertEqual(parsed["flags"]["enable-prefix-caching"], True)

    def test_parse_command_args_equals_form(self):
        """--flag=value is one flag with its value, not a boolean flag."""
        parsed = self.collector.parse_command_args(
            ["vllm"],
            [
                "serve",
                "m",
                "--tensor-parallel-size=8",
                '--kv-transfer-config={"a":"b=c"}',
                "--v",
                "4",
            ],
        )
        self.assertEqual(parsed["flags"]["tensor-parallel-size"], "8")
        self.assertEqual(parsed["flags"]["kv-transfer-config"], '{"a":"b=c"}')
        self.assertEqual(parsed["flags"]["v"], "4")
        self.assertEqual(parsed["positional"], ["serve", "m"])


class TestVLLMCollector(unittest.TestCase):
    """Test VLLMCollector functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.api = Mock()
        self.collector = VLLMCollector(self.api)

    def test_is_vllm_pod(self):
        """Test vLLM pod detection."""
        # Create vLLM pod
        vllm_pod = Mock()
        vllm_pod.obj = {
            "spec": {
                "containers": [
                    {
                        "command": [
                            "python",
                            "-m",
                            "vllm.entrypoints.openai.api_server",
                        ],
                        "image": "vllm/vllm-openai:latest",
                    }
                ]
            }
        }

        # Create non-vLLM pod
        other_pod = Mock()
        other_pod.obj = {
            "spec": {
                "containers": [
                    {
                        "command": ["nginx"],
                        "image": "nginx:latest",
                    }
                ]
            }
        }

        self.assertTrue(self.collector._is_vllm_pod(vllm_pod))
        self.assertFalse(self.collector._is_vllm_pod(other_pod))

    def test_determine_role(self):
        """Test role determination from various label sources."""
        vllm_config = {}

        cases = [
            # app.kubernetes.io/component labels
            (
                {"app.kubernetes.io/component": "prefill-engine"},
                HostType.PREFILL,
                "k8s component prefill",
            ),
            (
                {"app.kubernetes.io/component": "decode-engine"},
                HostType.DECODE,
                "k8s component decode",
            ),
            # llm-d.ai/role labels (current production)
            (
                {"llm-d.ai/role": "prefill"},
                HostType.PREFILL,
                "llm-d.ai prefill",
            ),
            (
                {"llm-d.ai/role": "decode"},
                HostType.DECODE,
                "llm-d.ai decode",
            ),
            (
                {"llm-d.ai/role": "both"},
                HostType.REPLICA,
                "llm-d.ai both",
            ),
            # llm-d.io/role labels (legacy backward compat)
            (
                {"llm-d.io/role": "prefill"},
                HostType.PREFILL,
                "llm-d.io prefill",
            ),
            (
                {"llm-d.io/role": "decode"},
                HostType.DECODE,
                "llm-d.io decode",
            ),
            (
                {"llm-d.io/role": "both"},
                HostType.REPLICA,
                "llm-d.io both",
            ),
            # llm-d.ai takes precedence over llm-d.io when both present
            (
                {"llm-d.ai/role": "prefill", "llm-d.io/role": "decode"},
                HostType.PREFILL,
                "llm-d.ai takes precedence",
            ),
            # No role labels -> REPLICA
            (
                {},
                HostType.REPLICA,
                "no labels",
            ),
        ]

        for labels, expected, description in cases:
            with self.subTest(description):
                pod = Mock()
                pod.obj = {"metadata": {"labels": labels}}
                self.assertEqual(
                    self.collector._determine_role(pod, vllm_config),
                    expected,
                )

    def test_clean_gpu_model_name(self):
        """Test GPU model name cleaning."""
        test_cases = [
            ("NVIDIA-A100-SXM4-80GB", "A100-80GB"),
            ("NVIDIA-H100-SXM5-94GB", "H100-94GB"),
            ("Tesla-V100-SXM2-32GB", "V100-32GB"),
            ("NVIDIA-RTX-4090", "RTX-4090"),
            ("A100-PCIE-40GB", "A100-40GB"),
        ]

        for input_name, expected in test_cases:
            result = self.collector._clean_gpu_model_name(input_name)
            self.assertEqual(result, expected)

    def test_extract_vllm_config_with_non_numeric_values(self):
        """Pass 'auto' as tensor-parallel-size, verify it defaults to 1."""
        parsed_args = {
            "command": "python",
            "flags": {
                "model": "test-model",
                "tensor-parallel-size": "auto",
                "pipeline-parallel-size": "auto",
                "port": "invalid",
                "gpu-memory-utilization": "auto",
                "max-model-len": "dynamic",
                "max-num-seqs": "unlimited",
                "max-num-batched-tokens": "N/A",
            },
            "positional": [],
        }
        pod_info = {"env": []}

        pod = Mock()
        pod.obj = {"metadata": {"labels": {}}, "spec": {"containers": []}}

        config = self.collector._extract_vllm_config(parsed_args, pod_info, pod)

        self.assertIsNone(config["tensor_parallel_size"])
        self.assertIsNone(config["pipeline_parallel_size"])
        self.assertEqual(config["port"], 8000)
        self.assertIsNone(config["gpu_memory_utilization"])
        self.assertIsNone(config["max_model_len"])
        self.assertIsNone(config["max_num_seqs"])
        self.assertIsNone(config["max_num_batched_tokens"])


class TestVLLMCollectorServeArgs(unittest.TestCase):
    """vLLM flags read from the shell-script form llm-d-benchmark deploys."""

    # The form config/templates/jinja/_macros.j2 renders for standalone and
    # modelservice pods: a preprocess step, then vllm serve with $VAR values.
    SCRIPT = (
        "python3 /setup/preprocess/set_llmdbench_environment.py; "
        "source $HOME/llmdbench_env.sh; "
        "vllm serve /model-cache/models/Qwen/Qwen3-32B \\\n"
        "  --host 0.0.0.0 \\\n"
        "  --served-model-name Qwen/Qwen3-32B \\\n"
        "  --port $VLLM_INFERENCE_PORT \\\n"
        "  --max-model-len $VLLM_MAX_MODEL_LEN \\\n"
        "  --tensor-parallel-size ${VLLM_TENSOR_PARALLELISM} \\\n"
        "  --gpu-memory-utilization $VLLM_ACCELERATOR_MEM_UTIL \\\n"
        "  --max-num-seqs $VLLM_MAX_NUM_SEQS \\\n"
        "  --enable-prefix-caching\n"
    )

    def setUp(self):
        self.collector = VLLMCollector(Mock())

    @staticmethod
    def _env(tp="4"):
        return [
            {"name": "VLLM_INFERENCE_PORT", "value": "8200"},
            {"name": "VLLM_MAX_MODEL_LEN", "value": "16384"},
            {"name": "VLLM_TENSOR_PARALLELISM", "value": tp},
            {"name": "VLLM_ACCELERATOR_MEM_UTIL", "value": "0.9"},
            {"name": "VLLM_MAX_NUM_SEQS", "value": "<REDACTED>"},
        ]

    def _pod(self, command, args, tp="4", name="decode-0"):
        pod = Mock()
        pod.kind = "Pod"
        pod.name = name
        container = {
            "name": "vllm",
            "image": "vllm/vllm-openai:v0.11.0",
            "command": command,
            "env": self._env(tp),
            "resources": {"requests": {"nvidia.com/gpu": tp}},
        }
        if args is not None:
            container["args"] = args
        pod.obj = {
            "metadata": {"name": name, "namespace": "bench", "labels": {}},
            "spec": {"containers": [container]},
        }
        return pod

    def _config(self, command, args):
        pod_info = {"command": command, "args": args, "env": self._env()}
        parsed = self.collector._parse_serve_args(pod_info)
        return self.collector._extract_vllm_config(parsed, pod_info, Mock())

    def test_shell_script_args(self):
        config = self._config(["/bin/bash", "-c"], [self.SCRIPT])
        self.assertEqual(config["model"], "Qwen/Qwen3-32B")
        self.assertEqual(config["tensor_parallel_size"], 4)
        self.assertEqual(config["port"], 8200)
        self.assertEqual(config["max_model_len"], 16384)
        self.assertEqual(config["gpu_memory_utilization"], 0.9)
        self.assertTrue(config["enable_prefix_caching"])

    def test_redacted_reference_stays_unresolved(self):
        config = self._config(["/bin/bash", "-c"], [self.SCRIPT])
        self.assertIsNone(config["max_num_seqs"])

    def test_shell_script_in_command(self):
        config = self._config(["/bin/sh", "-c", self.SCRIPT], [])
        self.assertEqual(config["tensor_parallel_size"], 4)
        self.assertEqual(config["max_model_len"], 16384)

    def test_token_list_env_reference(self):
        config = self._config(
            ["vllm", "serve"],
            ["Qwen/Qwen3-32B", "--tensor-parallel-size", "$VLLM_TENSOR_PARALLELISM"],
        )
        self.assertEqual(config["tensor_parallel_size"], 4)

    def test_equals_form(self):
        config = self._config(
            ["vllm", "serve"],
            [
                "Qwen/Qwen3-32B",
                "--tensor-parallel-size=2",
                "--max-model-len=8192",
                "--enforce-eager",
            ],
        )
        self.assertEqual(config["tensor_parallel_size"], 2)
        self.assertEqual(config["max_model_len"], 8192)

    def test_report_parallelism_and_grouping(self):
        """A TP4 and a TP2 pod report their own tp and are not one group."""
        # pylint: disable=import-outside-toplevel
        from llm_d_stack_discovery.models.components import DiscoveryResult
        from llm_d_stack_discovery.output.benchmark_report import (
            discovery_to_stack_components,
        )

        components = [
            self.collector.collect(
                self._pod(["/bin/bash", "-c"], [self.SCRIPT], tp=tp, name=f"p-{tp}")
            )
            for tp in ("4", "2")
        ]
        result = DiscoveryResult(
            url="http://example.com/v1", timestamp="t", components=components
        )
        engines = [
            c["standardized"]
            for c in discovery_to_stack_components(result)
            if c["standardized"]["kind"] == "inference_engine"
        ]
        self.assertEqual(
            sorted(
                (e["accelerator"]["parallelism"]["tp"], e["replicas"]) for e in engines
            ),
            [(2, 1), (4, 1)],
        )


if __name__ == "__main__":
    unittest.main()

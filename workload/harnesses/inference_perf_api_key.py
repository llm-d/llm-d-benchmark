"""Hand the endpoint API key to inference-perf without writing it anywhere.

``harness.apiKeySecret`` puts the key in the harness pod as ``HARNESS_API_KEY``
through a ``secretKeyRef``. ``add_to_argv`` appends ``--server.api_key <key>`` to
inference-perf's own ``sys.argv``, inside the Python process, so the key is never
on a shell command line that a ``set -x`` trace would print, and never in the
profile ConfigMap or the rendered config file.

The variable name has no ``LLMDBENCH_`` prefix on purpose: the image entrypoint
prints every ``LLMDBENCH_*`` variable to the pod log.

inference-perf before 0.7.1 prints the merged config, key included, to its log and
saves it in the results. 0.7.1 redacts it. With an older inference-perf the run
stops here instead of sending the key.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Mapping, MutableSequence

ENV_VAR = "HARNESS_API_KEY"
FLAG = "--server.api_key"


def _redacts_api_key() -> bool:
    """True when inference-perf keeps the key out of its log and saved config (0.7.1+)."""
    try:
        return importlib.util.find_spec("inference_perf.config.redaction") is not None
    except ModuleNotFoundError:
        return False


def add_to_argv(
    argv: MutableSequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Append the API key flag to *argv* when ``HARNESS_API_KEY`` is set.

    Does nothing when the variable is absent, which is every run that does not set
    ``harness.apiKeySecret``.
    """
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ
    if ENV_VAR not in environ:
        return
    key = environ[ENV_VAR]
    if not key:
        raise SystemExit(
            f"{ENV_VAR} is empty: the Secret key named by harness.apiKeySecret "
            "holds no value"
        )
    if not _redacts_api_key():
        raise SystemExit(
            "harness.apiKeySecret needs inference-perf 0.7.1 or later: older "
            "versions write the API key to their log and saved config"
        )
    argv += [FLAG, key]

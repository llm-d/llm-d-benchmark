"""Run ``aiperf`` with the endpoint API key from ``HARNESS_API_KEY``.

``harness.apiKeySecret`` puts the key in the harness pod as ``HARNESS_API_KEY``
through a ``secretKeyRef``. aiperf takes it only as ``--api-key``, and a flag on
the shell command line is readable in ``/proc/<pid>/cmdline`` and in ``set -x``
traces. This launcher appends the flag to ``sys.argv`` inside Python and then
runs aiperf's own entry point, so the key is never on any command line. aiperf
starts its services with multiprocessing, which hands them the configuration
over a pipe, not argv; its JSON exports redact ``api_key``.

Usage, exactly as ``aiperf``: ``python3 aiperf_api_key.py profile <args>``.
Without ``HARNESS_API_KEY`` it runs aiperf unchanged.
"""

from __future__ import annotations

import os
import sys

ENV_VAR = "HARNESS_API_KEY"
FLAG = "--api-key"


def argv_with_key(argv: list[str], environ: dict[str, str]) -> list[str]:
    """*argv* for aiperf, with ``--api-key <key>`` added when the key is set."""
    if ENV_VAR not in environ:
        return list(argv)
    key = environ[ENV_VAR]
    if not key:
        raise SystemExit(
            f"{ENV_VAR} is empty: the Secret key named by harness.apiKeySecret has no value"
        )
    if any(arg == FLAG or arg.startswith(FLAG + "=") for arg in argv):
        raise SystemExit(f"{FLAG} is already set; harness.apiKeySecret supplies it")
    return [*argv, FLAG, key]


def main() -> None:
    sys.argv = ["aiperf", *argv_with_key(sys.argv[1:], dict(os.environ))]
    # Running this file puts its directory, the harness scripts, first on sys.path;
    # aiperf must import its own modules, never a harness helper of the same name.
    here = os.path.dirname(os.path.realpath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != here]
    from aiperf.cli import app

    sys.exit(app())


# Guarded: multiprocessing's spawn re-imports this file as __mp_main__ in every
# aiperf service, which must not start aiperf again.
if __name__ == "__main__":
    main()

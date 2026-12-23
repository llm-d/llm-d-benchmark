"""Helpers for reading ``vllm serve`` arguments out of a pod spec.

Pods deployed by llm-d-benchmark (standalone and modelservice) start vLLM from
a shell script, ``command: [<shell>, -c]`` with the whole script as the single
``args`` entry, and pass most values through ``$VAR`` references to the
container env. These helpers turn that form back into argument tokens and
resolve the references, so the collector and the report conversion read the
same values.
"""

import re
import shlex
from typing import Any, Dict, Iterable, List, Optional

_SERVE_RE = re.compile(r"vllm\s+serve\s+")
_ENV_REF_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")
REDACTED = "<REDACTED>"


def serve_tokens_from_script(raw_args: Optional[List[str]]) -> Optional[List[str]]:
    """Tokens after ``vllm serve`` when *raw_args* is one shell script string.

    The script is cut at the end of the ``vllm serve`` command (first bare
    newline or semicolon, after line continuations are joined) and split with
    :func:`shlex.split`.

    Returns:
        The tokens, or None when *raw_args* is already a token list, holds no
        ``vllm serve`` command, or cannot be split.
    """
    if not raw_args or len(raw_args) != 1 or raw_args[0].startswith("--"):
        return None

    match = _SERVE_RE.search(raw_args[0])
    if not match:
        return None

    vllm_portion = raw_args[0][match.end() :]

    # Collapse shell line continuations (backslash + newline)
    vllm_portion = vllm_portion.replace("\\\n", " ")

    # Trim at first bare newline or semicolon (end of the vllm command)
    for end_char in ("\n", ";"):
        idx = vllm_portion.find(end_char)
        if idx != -1:
            vllm_portion = vllm_portion[:idx]

    try:
        return shlex.split(vllm_portion)
    except ValueError:
        return None


def extract_vllm_serve_tokens(raw_args: Optional[List[str]]) -> List[str]:
    """Extract tokenized vllm serve arguments from raw pod args.

    Handles two formats:
    1. Pre-tokenized arg lists (e.g. ["--model", "llama"]) -- returned as-is.
    2. Single shell script strings containing ``vllm serve`` -- see
       :func:`serve_tokens_from_script`.

    Anything else is returned unchanged.
    """
    if not raw_args:
        return []
    tokens = serve_tokens_from_script(raw_args)
    return raw_args if tokens is None else tokens


def env_lookup(env: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """Map env var names to literal values, skipping redacted and unset ones."""
    lookup: Dict[str, str] = {}
    for entry in env or []:
        value = entry.get("value")
        if value and value != REDACTED:
            lookup[entry.get("name", "")] = value
    return lookup


def resolve_env_ref(value: str, lookup: Dict[str, str]) -> str:
    """Resolve environment variable references in a string value.

    Handles ``$VAR`` and ``${VAR}`` patterns.  Unknown variables are left
    as-is so the caller can see something was unresolved.
    """
    if not value or "$" not in value:
        return value

    def _replacer(m: re.Match) -> str:
        var_name = m.group(1) or m.group(2)
        return lookup.get(var_name, m.group(0))

    return _ENV_REF_RE.sub(_replacer, value)

"""Scenarios must not use llm-d API versions that the router removes in v1.2."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_CONFIG = Path(__file__).resolve().parents[1] / "config"
_FILES = [p for p in sorted(_CONFIG.rglob("*")) if p.suffix in {".yaml", ".yml", ".j2"}]

# Matches "llm-d.ai/v1alpha1" and "llm-d.ai/v1alpha2", but not another API group
# that ends the same way, such as fma.llm-d.ai/v1alpha1.
_REMOVED = re.compile(r"(?<![\w.-])llm-d\.ai/v1alpha[12]\b")


@pytest.mark.parametrize("path", _FILES, ids=lambda p: str(p.relative_to(_CONFIG)))
def test_no_removed_llm_d_api_version(path):
    found = [
        f"{path.name}:{n}: {line.strip()}"
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if _REMOVED.search(line)
    ]
    assert not found, "llm-d.ai/v1 replaces these versions:\n" + "\n".join(found)

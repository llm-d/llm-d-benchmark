"""Pin that a non-editable install ships workload/.

The run steps load profiles and harness scripts from ``workload/`` next to
the installed ``llmdbenchmark`` package (``Path(__file__).parents[3]``), and
the analysis scripts import ``workload.harnesses``. If ``pyproject.toml``
stops packaging any of it, ``pip install`` (not ``-e``) breaks
``llmdbenchmark run`` at step 05 (#2202). This checks the setuptools
configuration statically, so it needs no build backend.
"""

from __future__ import annotations

import fnmatch
import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WORKLOAD = _REPO_ROOT / "workload"


def _setuptools_config() -> dict:
    with (_REPO_ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)["tool"]["setuptools"]


def _package_is_found(name: str, find: dict) -> bool:
    included = any(fnmatch.fnmatchcase(name, p) for p in find.get("include", ["*"]))
    excluded = any(fnmatch.fnmatchcase(name, p) for p in find.get("exclude", []))
    return included and not excluded


def _workload_files() -> list[Path]:
    return sorted(
        p
        for p in _WORKLOAD.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    )


def test_workload_packages_are_found() -> None:
    find = _setuptools_config()["packages"]["find"]
    for package in ("workload", "workload.harnesses"):
        assert (_REPO_ROOT / Path(*package.split(".")) / "__init__.py").is_file()
        assert _package_is_found(package, find), (
            f"{package} is not packaged by [tool.setuptools.packages.find]"
        )


def test_every_workload_file_is_installed() -> None:
    patterns = _setuptools_config()["package-data"].get("workload", [])
    shipped: set[Path] = set()
    for pattern in patterns:
        shipped.update(p for p in _WORKLOAD.glob(pattern) if p.is_file())
    # Modules of the found packages are installed without package-data.
    for package_dir in (_WORKLOAD, _WORKLOAD / "harnesses"):
        shipped.update(package_dir.glob("*.py"))

    missing = [
        str(p.relative_to(_REPO_ROOT)) for p in _workload_files() if p not in shipped
    ]
    assert not missing, f"not installed by a non-editable install: {missing}"

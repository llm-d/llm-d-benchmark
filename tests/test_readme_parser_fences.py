"""Tests for CommonMark fenced code block tracking in readme_parser."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from llmdbenchmark.kustomize.readme_parser import CommandPhase, parse_guide_readme


def _write_readme(tmp_path: Path, body: str) -> Path:
    guide_dir = tmp_path / "test-guide"
    guide_dir.mkdir(exist_ok=True)
    readme = guide_dir / "README.md"
    readme.write_text(textwrap.dedent(body), encoding="utf-8")
    return readme


def test_monitoring_promql_does_not_swallow_cleanup(tmp_path: Path) -> None:
    readme = _write_readme(
        tmp_path,
        """\
        # Monitoring

        ```promql
        sum(rate(vllm_request_success_total[5m]))
        ```

        ## Cleanup

        ```bash
        kubectl delete namespace demo
        ```
        """,
    )
    parsed = parse_guide_readme(readme)
    assert parsed.get_commands(CommandPhase.MONITORING) == []
    assert all("kubectl delete" not in c.raw for c in parsed.get_deploy_commands())
    assert [c.raw for c in parsed.get_cleanup_commands()] == [
        "kubectl delete namespace demo"
    ]


@pytest.mark.parametrize(
    "info_tag", ["promql", "text", "yaml", "json", "python", "console"]
)
@pytest.mark.parametrize("shell_tag", ["", "bash", "sh", "shell"])
def test_non_shell_fence_ignored_and_following_shell_parsed(
    tmp_path: Path, info_tag: str, shell_tag: str
) -> None:
    readme = _write_readme(
        tmp_path,
        f"""\
        # Prerequisites

        ```{info_tag}
        export FOO=bar
        ## Cleanup
        kubectl apply -f fake.yaml
        ```

        ```{shell_tag}
        export REAL_VAR=ok
        kubectl apply -f real.yaml
        ```
        """,
    )
    parsed = parse_guide_readme(readme)
    assert parsed.variables == {"REAL_VAR": "ok"}
    assert parsed.get_cleanup_commands() == []
    assert [c.raw for c in parsed.get_commands(CommandPhase.PREREQUISITES)] == [
        "kubectl apply -f real.yaml"
    ]


@pytest.mark.parametrize(
    ("body", "expected_prereq", "expected_cleanup"),
    [
        pytest.param(
            "````markdown\n```bash\nkubectl apply -f inner.yaml\n```\n"
            "## Cleanup\nkubectl delete ns inner\n````\n"
            "```bash\nkubectl apply -f after.yaml\n```\n",
            ["kubectl apply -f after.yaml"],
            [],
            id="longer-backtick-wraps-shorter",
        ),
        pytest.param(
            "~~~yaml\n```\n~~~\n## Cleanup\n```bash\nkubectl delete ns demo\n```\n",
            [],
            ["kubectl delete ns demo"],
            id="tilde-ignores-single-backtick-close",
        ),
        pytest.param(
            "~~~markdown\n~~~yaml\n## Cleanup\n~~~\n"
            "```bash\nkubectl apply -f after.yaml\n```\n",
            ["kubectl apply -f after.yaml"],
            [],
            id="tilde-close-rejects-info-string",
        ),
        pytest.param(
            "```bash\n```promql\nkubectl apply -f after.yaml\n```\n",
            ["kubectl apply -f after.yaml"],
            [],
            id="backtick-close-rejects-info-string",
        ),
        pytest.param(
            "````bash\nkubectl apply -f first.yaml\n```\n"
            "kubectl apply -f second.yaml\n````\n",
            ["kubectl apply -f first.yaml", "kubectl apply -f second.yaml"],
            [],
            id="shell-close-requires-opening-length",
        ),
        pytest.param(
            "```foo```\n```bash\nkubectl apply -f after.yaml\n```\n",
            ["kubectl apply -f after.yaml"],
            [],
            id="inline-backtick-span-ignored",
        ),
        pytest.param(
            "```text\n<!-- llm-d-cicd:skip start -->\n```\n"
            "```bash\nkubectl apply -f after.yaml\n```\n",
            ["kubectl apply -f after.yaml"],
            [],
            id="non-shell-ignores-skip-marker",
        ),
        pytest.param(
            "```html\n<details><summary>Example</summary>\n```\n"
            "## Cleanup\n```bash\nkubectl delete ns demo\n```\n",
            [],
            ["kubectl delete ns demo"],
            id="details-inside-fence-ignored",
        ),
        pytest.param(
            "```bash\n## Cleanup\nkubectl apply -f after.yaml\n```\n",
            ["kubectl apply -f after.yaml"],
            [],
            id="heading-inside-shell-fence-ignored",
        ),
    ],
)
def test_fence_boundaries(
    tmp_path: Path,
    body: str,
    expected_prereq: list[str],
    expected_cleanup: list[str],
) -> None:
    parsed = parse_guide_readme(_write_readme(tmp_path, f"# Prerequisites\n\n{body}"))
    assert [
        c.raw for c in parsed.get_commands(CommandPhase.PREREQUISITES)
    ] == expected_prereq
    assert [c.raw for c in parsed.get_cleanup_commands()] == expected_cleanup

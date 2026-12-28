"""Tests for CommonMark fenced code block tracking in readme_parser."""

from __future__ import annotations

from pathlib import Path

import pytest

from llmdbenchmark.kustomize.readme_parser import (
    CommandPhase,
    DeployMode,
    ParsedGuide,
    parse_guide_readme,
)


def _parse(tmp_path: Path, lines: list[str]) -> ParsedGuide:
    guide_dir = tmp_path / "test-guide"
    guide_dir.mkdir(exist_ok=True)
    readme = guide_dir / "README.md"
    readme.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return parse_guide_readme(readme)


def _commands(parsed: ParsedGuide) -> list[tuple[CommandPhase, DeployMode, str]]:
    return [(command.phase, command.mode, command.raw) for command in parsed.commands]


def test_four_space_indented_fence_inside_text_block_keeps_cleanup_separate(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "",
            "```text",
            "example:",
            "    ```",
            "```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete ns demo",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete ns demo")
    ]


@pytest.mark.parametrize(
    ("open_indent", "close_indent"),
    [("   ", "    "), ("    ", "    ")],
)
def test_list_relative_fence_indentation_keeps_cleanup_separate(
    tmp_path: Path, open_indent: str, close_indent: str
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            f"{open_indent}```bash",
            "   kubectl get svc",
            f"{close_indent}```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_list_container_end_restores_top_level_four_space_rejection(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "   ```bash",
            "   kubectl get svc",
            "   ```",
            "",
            "## Cleanup",
            "",
            "    ```bash",
            "    kubectl delete -f old.yaml",
            "    ```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
    ]


def test_unclosed_list_fence_ends_with_container(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "   ```bash",
            "   kubectl get svc",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_nested_list_relative_fence_indentation(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Outer",
            "   - Inner",
            "     ```bash",
            "     kubectl get svc",
            "      ```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_list_relative_fence_allows_three_extra_spaces(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "      ```bash",
            "      kubectl get svc",
            "      ```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_unclosed_non_shell_list_fence_ends_with_container(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "   ```text",
            "   kubectl delete -f fake.yaml",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_list_relative_fence_closes_before_trailing_list_text(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "   ```bash",
            "   kubectl get svc",
            "    ```",
            "   kubectl get nodes",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_over_indented_list_marker_does_not_create_container(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "       - not a list",
            "",
            "         ```bash",
            "         kubectl get svc",
            "         ```",
        ],
    )
    assert _commands(parsed) == []


def test_list_marker_with_five_spaces_uses_one_space_indent(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1.     Example",
            "",
            "       ```bash",
            "       kubectl get svc",
            "       ```",
        ],
    )
    assert _commands(parsed) == []


@pytest.mark.parametrize(
    ("open_indent", "close_indent"),
    [
        ("", ""),
        (" ", " "),
        ("  ", "  "),
        ("   ", "   "),
        ("   ", ""),
        ("", "   "),
        ("  ", "   "),
    ],
)
def test_up_to_three_leading_spaces_on_fences_are_valid(
    tmp_path: Path, open_indent: str, close_indent: str
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            f"{open_indent}```bash",
            "kubectl apply -f demo.yaml",
            f"{close_indent}```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f demo.yaml")
    ]


@pytest.mark.parametrize("prefix", ["    ", "\t"])
def test_four_spaces_or_tab_do_not_open_a_fence(tmp_path: Path, prefix: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            f"{prefix}```bash",
            "kubectl apply -f leaked.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == []


@pytest.mark.parametrize("prefix", ["    ", "\t"])
def test_four_spaces_or_tab_do_not_close_a_fence(tmp_path: Path, prefix: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash",
            "kubectl apply -f first.yaml",
            f"{prefix}```",
            "kubectl apply -f second.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f first.yaml"),
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f second.yaml"),
    ]


@pytest.mark.parametrize("close_len", [4, 5])
def test_longer_closing_fence_closes_shorter_open(
    tmp_path: Path, close_len: int
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash",
            "kubectl apply -f first.yaml",
            "`" * close_len,
            "",
            "## Cleanup",
            "```bash",
            "kubectl delete ns demo",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f first.yaml"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete ns demo"),
    ]


def test_shorter_closing_fence_does_not_close_longer_open(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "````bash",
            "kubectl apply -f first.yaml",
            "```",
            "kubectl apply -f second.yaml",
            "````",
            "## Cleanup",
            "```bash",
            "kubectl delete ns demo",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f first.yaml"),
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f second.yaml"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete ns demo"),
    ]


@pytest.mark.parametrize(
    ("open_fence", "close_line"),
    [
        ("```text", "~~~"),
        ("~~~text", "```"),
    ],
)
def test_mismatched_fence_character_does_not_close(
    tmp_path: Path, open_fence: str, close_line: str
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            open_fence,
            close_line,
            "## Cleanup",
            "kubectl delete ns demo",
            open_fence[:3],
            "```bash",
            "kubectl apply -f real.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f real.yaml")
    ]


@pytest.mark.parametrize("marker", ["``", "~~"])
def test_two_character_fences_are_not_fences(tmp_path: Path, marker: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            f"{marker}bash",
            "kubectl apply -f leaked.yaml",
            marker[0] * 3,
        ],
    )
    assert _commands(parsed) == []


@pytest.mark.parametrize("trailing", [" ", "\t", " \t"])
def test_closing_fence_allows_trailing_spaces_and_tabs(
    tmp_path: Path, trailing: str
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash",
            "kubectl apply -f first.yaml",
            f"```{trailing}",
            "## Cleanup",
            "```bash",
            "kubectl delete ns demo",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f first.yaml"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete ns demo"),
    ]


@pytest.mark.parametrize("trailing", [" bash", " foo", " `", " ~"])
def test_closing_fence_rejects_trailing_text(tmp_path: Path, trailing: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash",
            "kubectl apply -f first.yaml",
            f"```{trailing}",
            "kubectl apply -f second.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f first.yaml"),
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f second.yaml"),
    ]


def test_backtick_info_string_with_backtick_is_not_a_fence(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash `inline`",
            "kubectl apply -f leaked.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == []


def test_tilde_info_string_allows_backticks(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "~~~text `inline`",
            "## Cleanup",
            "```bash",
            "kubectl delete ns demo",
            "```",
            "~~~",
            "```bash",
            "kubectl apply -f real.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f real.yaml")
    ]


def test_longer_outer_fence_swallows_shorter_inner_fence(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "````markdown",
            "```bash",
            "kubectl apply -f inner.yaml",
            "```",
            "## Cleanup",
            "kubectl delete ns inner",
            "````",
            "```bash",
            "kubectl apply -f after.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f after.yaml")
    ]


def test_details_outside_fences_sets_and_restores_mode(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash",
            "kubectl apply -f pre.yaml",
            "```",
            "<details>",
            "<summary>Gateway mode</summary>",
            "```bash",
            "kubectl apply -f gateway.yaml",
            "```",
            "</details>",
            "```bash",
            "kubectl apply -f post.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f pre.yaml"),
        (CommandPhase.ROUTER, DeployMode.GATEWAY, "kubectl apply -f gateway.yaml"),
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f post.yaml"),
    ]


def test_details_markup_inside_fences_is_ignored(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```text",
            "<details>",
            "<summary>Gateway mode</summary>",
            "</details>",
            "```",
            "```bash",
            "kubectl apply -f one.yaml",
            "```",
            "```bash <details>",
            "kubectl apply -f two.yaml",
            "</details>",
            "```",
            "```text <details><summary>Gateway mode</summary>",
            "</details>",
            "```",
            "## Cleanup",
            "```bash",
            "kubectl delete ns demo",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f one.yaml"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete ns demo"),
    ]


def test_details_close_inside_fence_does_not_end_outer_details(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "<details>",
            "<summary>Gateway mode</summary>",
            "```bash",
            "kubectl apply -f inside.yaml",
            "</details>",
            "```",
            "```bash",
            "kubectl apply -f still-gateway.yaml",
            "```",
            "</details>",
            "```bash",
            "kubectl apply -f restored.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.ROUTER, DeployMode.GATEWAY, "kubectl apply -f inside.yaml"),
        (
            CommandPhase.ROUTER,
            DeployMode.GATEWAY,
            "kubectl apply -f still-gateway.yaml",
        ),
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f restored.yaml"),
    ]


def test_skip_markers_in_fence_opener_and_body_are_ignored(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            "```bash <!-- llm-d-cicd:skip start -->",
            "kubectl apply -f kept.yaml",
            "```",
            "```text",
            "<!-- llm-d-cicd:skip start -->",
            "```",
            "```bash",
            "kubectl apply -f after.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f after.yaml"),
    ]


@pytest.mark.parametrize(
    "tag",
    [
        "yaml",
        "json",
        "promql",
        "text",
        "python",
        "html",
        "markdown",
        "console",
        "zsh",
    ],
)
def test_non_shell_tags_are_ignored(tmp_path: Path, tag: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            f"```{tag}",
            "## Cleanup",
            "kubectl delete ns demo",
            "export FAKE=1",
            "```",
            "```bash",
            "kubectl apply -f real.yaml",
            "```",
        ],
    )
    assert parsed.variables == {}
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f real.yaml")
    ]


@pytest.mark.parametrize("tag", ["", "bash", "sh", "shell", "bash  "])
def test_shell_tags_are_parsed(tmp_path: Path, tag: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            f"```{tag}",
            "kubectl apply -f demo.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f demo.yaml")
    ]


@pytest.mark.parametrize(
    ("opener", "closer"),
    [
        ("~~~bash", "~~~"),
        ("~~~", "~~~"),
        ("```BASH", "```"),
        ("```  bash  ", "```"),
        ("```bash title=Example", "```"),
    ],
)
def test_unsupported_shell_fence_forms_are_not_executable(
    tmp_path: Path, opener: str, closer: str
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            opener,
            "## Cleanup",
            "kubectl delete ns demo",
            "export FAKE=1",
            closer,
            "```bash",
            "kubectl apply -f real.yaml",
            "```",
        ],
    )
    assert parsed.variables == {}
    assert _commands(parsed) == [
        (CommandPhase.PREREQUISITES, DeployMode.ANY, "kubectl apply -f real.yaml")
    ]


@pytest.mark.parametrize("opener", ["```bash", "```text", "~~~yaml"])
def test_unclosed_fence_emits_nothing(tmp_path: Path, opener: str) -> None:
    parsed = _parse(
        tmp_path,
        [
            "# Prerequisites",
            opener,
            "kubectl apply -f half-open.yaml",
        ],
    )
    assert _commands(parsed) == []


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. Example",
                "",
                "   ```bash",
                "\tkubectl get svc",
                "   ```",
                "",
                "## Cleanup",
                "",
                "```bash",
                "kubectl delete -f old.yaml",
                "```",
            ],
            [
                (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
                (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
            ],
            id="tab-body",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. Example",
                "",
                "\t```bash",
                "   kubectl get svc",
                "   ```",
                "",
                "## Cleanup",
                "",
                "```bash",
                "kubectl delete -f old.yaml",
                "```",
            ],
            [
                (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
                (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
            ],
            id="tab-opener",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. Example",
                "",
                "   ```bash",
                "   kubectl get svc",
                "\t```",
                "",
                "## Cleanup",
                "",
                "```bash",
                "kubectl delete -f old.yaml",
                "```",
            ],
            [
                (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
                (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
            ],
            id="tab-closer",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. ```bash",
                "   kubectl get svc",
                "   ```",
                "",
                "## Cleanup",
                "",
                "```bash",
                "kubectl delete -f old.yaml",
                "```",
            ],
            [
                (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
                (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
            ],
            id="list-marker-line-fence",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. ````text",
                "   ```bash",
                "   kubectl delete -f fake.yaml",
                "   ```",
                "   ````",
            ],
            [],
            id="list-marker-line-text",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. Example",
                "",
                "   ````text",
                "\tExample",
                "   ```bash",
                "   kubectl delete -f fake.yaml",
                "   ```",
                "   ````",
            ],
            [],
            id="tab-body-inner-example",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "\t```bash",
                "\tkubectl get svc",
                "\t```",
            ],
            [],
            id="top-level-tab-rejected",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1. Example",
                "",
                "\t   ```bash",
                "\t   kubectl delete -f fake.yaml",
                "\t   ```",
            ],
            [],
            id="tab-relative-four-columns-rejected",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1.\tExample",
                "",
                "       ```bash",
                "       kubectl get svc",
                "       ```",
            ],
            [(CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc")],
            id="tab-gap-marker-content-indent",
        ),
        pytest.param(
            [
                "## Monitoring",
                "",
                "1.     ```bash",
                "       kubectl get svc",
                "       ```",
                "## Cleanup",
            ],
            [],
            id="large-gap-marker-fence-rejected",
        ),
    ],
)
def test_gfm_tab_stops_and_list_marker_fences(
    tmp_path: Path, lines: list[str], expected: list[tuple]
) -> None:
    assert _commands(_parse(tmp_path, lines)) == expected


def test_mixed_space_tab_closer_in_list_does_not_expose_literal_example(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "   ```bash",
            "   kubectl get svc",
            "   \t```",
            "",
            "   ````text",
            "   kubectl delete -f fake.yaml",
            "   ````",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_mixed_space_tab_opener_in_list_is_relative_to_content_column(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "",
            "   \t```bash",
            "   kubectl get svc",
            "    ```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_nested_list_markers_on_one_line_keep_inner_text_fence_literal(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. - ````text",
            "     ```bash",
            "     kubectl delete -f fake.yaml",
            "     ```",
            "     ````",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml")
    ]


def test_nested_list_markers_on_one_line_open_bash_fence(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. - ```bash",
            "     kubectl get svc",
            "     ```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]


def test_nested_list_mixed_tab_opener_and_closer_are_list_relative(
    tmp_path: Path,
) -> None:
    parsed = _parse(
        tmp_path,
        [
            "## Monitoring",
            "",
            "1. Example",
            "   - Nested",
            "",
            "\t\t```bash",
            "     kubectl get svc",
            "\t ```",
            "",
            "## Cleanup",
            "",
            "```bash",
            "kubectl delete -f old.yaml",
            "```",
        ],
    )
    assert _commands(parsed) == [
        (CommandPhase.MONITORING, DeployMode.ANY, "kubectl get svc"),
        (CommandPhase.CLEANUP, DeployMode.ANY, "kubectl delete -f old.yaml"),
    ]

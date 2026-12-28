"""Parse deployment commands from llm-d guide README.md files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class CommandPhase(str, Enum):
    PREREQUISITES = "prerequisites"
    ROUTER = "router"
    MODELSERVER = "modelserver"
    MONITORING = "monitoring"
    COORDINATOR = "coordinator"
    AUTOSCALING = "autoscaling"
    VERIFY = "verify"
    CLEANUP = "cleanup"


class DeployMode(str, Enum):
    STANDALONE = "standalone"
    GATEWAY = "gateway"
    ANY = "any"


@dataclass
class GuideCommand:
    """A single extracted command with its phase and deployment mode."""

    raw: str
    phase: CommandPhase
    mode: DeployMode = DeployMode.ANY
    # From a preceding ``# only when VAR=a or b and OTHER=c:`` comment: one
    # ``(VAR, values)`` clause per variable. The command runs only when every
    # variable resolves to one of its values (AND across clauses, OR within).
    when: tuple[tuple[str, tuple[str, ...]], ...] | None = None

    def applies(self, variables: dict[str, str]) -> bool:
        """Whether this command's ``only when`` guard (if any) holds."""
        if self.when is None:
            return True
        return all(variables.get(name, "") in values for name, values in self.when)

    def describe_when(self) -> str:
        """The guard in llm-d's ``guide.py`` form, e.g. ``SIGNAL=queue or saturation``."""
        if self.when is None:
            return ""
        return " and ".join(
            f"{name}={' or '.join(values)}" for name, values in self.when
        )

    def __str__(self) -> str:
        return self.raw


# Match a bash `export VAR=…` line, capturing the value with proper bash
# quoting semantics:
#   * "double-quoted"  — captured verbatim (may contain spaces, ${VAR}, $(cmd), …)
#   * 'single-quoted'  — captured verbatim
#   * unquoted         — captured up to the first whitespace or `#` comment
#                        (may be empty, e.g. `export VAR=`)
# A trailing `# comment` after the value (with intervening whitespace) is stripped.
_EXPORT_RE = re.compile(
    r"""
    ^\s*export\s+(?P<name>\w+)=
    (?:
        "(?P<dq>[^"]*)"
      | '(?P<sq>[^']*)'
      | (?P<uq>[^\s\#]*)
    )
    \s*(?:\#.*)?$
    """,
    re.VERBOSE,
)


@dataclass
class ParsedGuide:
    """Parsed deployment commands from a guide README."""

    guide_name: str
    commands: list[GuideCommand] = field(default_factory=list)
    variables: dict[str, str] = field(default_factory=dict)

    def get_commands(
        self,
        phase: CommandPhase,
        mode: DeployMode = DeployMode.STANDALONE,
    ) -> list[GuideCommand]:
        """Return commands matching *phase* and compatible with *mode*."""
        return [
            c
            for c in self.commands
            if c.phase == phase and c.mode in (mode, DeployMode.ANY)
        ]

    def get_deploy_commands(
        self, mode: DeployMode = DeployMode.STANDALONE
    ) -> list[GuideCommand]:
        """Return all deployment commands (prerequisites + router + modelserver + monitoring + coordinator)."""
        phases = (
            CommandPhase.PREREQUISITES,
            CommandPhase.ROUTER,
            CommandPhase.MODELSERVER,
            CommandPhase.MONITORING,
            CommandPhase.COORDINATOR,
        )
        return [
            c
            for c in self.commands
            if c.phase in phases and c.mode in (mode, DeployMode.ANY)
        ]

    def get_cleanup_commands(
        self, mode: DeployMode = DeployMode.STANDALONE
    ) -> list[GuideCommand]:
        return self.get_commands(CommandPhase.CLEANUP, mode)

    def get_verify_commands(
        self, mode: DeployMode = DeployMode.STANDALONE
    ) -> list[GuideCommand]:
        return self.get_commands(CommandPhase.VERIFY, mode)


# ---------------------------------------------------------------------------
# Internal state machine
# ---------------------------------------------------------------------------


class _Section(str, Enum):
    PREAMBLE = "preamble"
    PREREQUISITES = "prerequisites"
    ROUTER_STANDALONE = "router_standalone"
    ROUTER_GATEWAY = "router_gateway"
    MODELSERVER = "modelserver"
    MONITORING = "monitoring"
    COORDINATOR = "coordinator"
    AUTOSCALING = "autoscaling"
    VERIFICATION = "verification"
    CLEANUP = "cleanup"
    IGNORED = "ignored"


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")
_LIST_ITEM_RE = re.compile(
    r"^(?P<marker>[-+*]|\d{1,9}[.)])(?P<gap>[ \t]+|$)(?P<rest>.*)$"
)
_SHELL_FENCE_INFO_RE = re.compile(r"^(?:bash|sh|shell)?[ \t]*$")


def _leading_columns(line: str) -> tuple[int, str]:
    columns = 0
    index = 0
    for char in line:
        if char == " ":
            columns += 1
            index += 1
        elif char == "\t":
            columns += 4 - columns % 4
            index += 1
        else:
            break
    return columns, line[index:]


def _update_list_containers(line: str, list_indents: list[int]) -> str | None:
    if not line.strip():
        return None
    indent, rest = _leading_columns(line)
    while list_indents and indent < list_indents[-1]:
        list_indents.pop()
    marker_match = _LIST_ITEM_RE.match(rest)
    if marker_match is None:
        return None
    base = list_indents[-1] if list_indents else 0
    if indent - base > 3:
        return None
    column = indent
    remainder: str | None = None
    while marker_match is not None:
        marker = marker_match.group("marker")
        gap = marker_match.group("gap")
        remainder = marker_match.group("rest")
        marker_end = column + len(marker)
        gap_column = marker_end
        for char in gap:
            if char == "\t":
                gap_column += 4 - gap_column % 4
            else:
                gap_column += 1
        gap_columns = gap_column - marker_end
        content_gap = gap_columns if 1 <= gap_columns <= 4 else 1
        column = marker_end + content_gap
        list_indents.append(column)
        if gap_columns > 4:
            return " " * (gap_columns - 1) + remainder
        marker_match = _LIST_ITEM_RE.match(remainder)
    return remainder


def _expand_leading_tabs(line: str, start_column: int) -> str:
    column = start_column
    index = 0
    prefix: list[str] = []
    while index < len(line):
        char = line[index]
        if char == " ":
            prefix.append(" ")
            column += 1
        elif char == "\t":
            width = 4 - column % 4
            prefix.append(" " * width)
            column += width
        else:
            break
        index += 1
    return "".join(prefix) + line[index:]


def _strip_container_indent(line: str, container_indent: int) -> str:
    if container_indent == 0:
        return line
    columns = 0
    index = 0
    while index < len(line) and columns < container_indent:
        char = line[index]
        if char == " ":
            columns += 1
            index += 1
        elif char == "\t":
            next_column = columns + 4 - columns % 4
            if next_column > container_indent:
                leftover = next_column - container_indent
                return " " * leftover + _expand_leading_tabs(
                    line[index + 1 :], next_column
                )
            columns = next_column
            index += 1
        else:
            return ""
    if columns < container_indent:
        return ""
    return _expand_leading_tabs(line[index:], columns)


def _fence_opener(line: str) -> re.Match[str] | None:
    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    if match.group("fence")[0] == "`" and "`" in match.group("info"):
        return None
    return match


def _is_shell_fence(fence_char: str, info: str) -> bool:
    return fence_char == "`" and bool(_SHELL_FENCE_INFO_RE.match(info))


def _fence_closes(
    line: str, fence_char: str, fence_len: int, container_indent: int
) -> bool:
    match = _FENCE_CLOSE_RE.match(_strip_container_indent(line, container_indent))
    if match is None:
        return False
    fence = match.group("fence")
    return fence[0] == fence_char and len(fence) >= fence_len


_DETAILS_OPEN = re.compile(r"<details>", re.IGNORECASE)
_DETAILS_CLOSE = re.compile(r"</details>", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"<summary[^>]*>(.*?)</summary>", re.IGNORECASE | re.DOTALL)

# Skip-region markers.  Guide authors can wrap one or more bash blocks in
# ``<!-- llm-d-cicd:skip start -->`` / ``<!-- llm-d-cicd:skip end -->`` to
# instruct this parser to ignore them entirely: no GuideCommand is
# emitted and no ``export`` variables are harvested.  The markers
# themselves are standard HTML comments, so they render as nothing on
# GitHub.  Whitespace inside the comment is tolerated, and matching is
# case-insensitive.
_SKIP_BLOCK_START = re.compile(
    r"<!--\s*llm-d-cicd\s*:\s*skip\s+start\s*-->", re.IGNORECASE
)
_SKIP_BLOCK_END = re.compile(r"<!--\s*llm-d-cicd\s*:\s*skip\s+end\s*-->", re.IGNORECASE)

_SKIP_PREFIXES = (
    "export ",
    "git clone",
    "git checkout",
    "cd ",
    "curl ",
    "envsubst",
    "chmod ",
    "#",
)

_KEEP_PREFIXES = ("kubectl", "helm", "kustomize", "oc ")


def _classify_heading(text: str, current: _Section) -> _Section:
    """Map a heading string to a parser section."""
    lower = text.lower().strip()

    if "prerequisite" in lower:
        return _Section.PREREQUISITES
    if "cleanup" in lower or "uninstall" in lower or "removal" in lower:
        return _Section.CLEANUP
    if (
        "verification" in lower
        or "verify" in lower
        or "test request" in lower
        or "send test" in lower
    ):
        return _Section.VERIFICATION
    if "autoscal" in lower or "keda" in lower:
        # A guide title ("... + KEDA Autoscaling") is not an autoscaling step.
        if current == _Section.PREAMBLE:
            return current
        return _Section.AUTOSCALING
    if "monitoring" in lower:
        return _Section.MONITORING
    # Checked before the router rule: "HTTP front door with the router
    # coordinator" is a Coordinator step. A guide title or overview
    # mention ("Coordinator Disaggregation", "When to use the Coordinator")
    # is not.
    if "coordinator" in lower:
        if current == _Section.PREAMBLE:
            return current
        return _Section.COORDINATOR
    if "deploy the model server" in lower or "model server" in lower:
        return _Section.MODELSERVER
    if "standalone mode" in lower or "standalone" in lower:
        if current in (_Section.PREAMBLE, _Section.PREREQUISITES):
            return current
        return _Section.ROUTER_STANDALONE
    if (
        "deploy the llm-d router" in lower
        or "deploy the router" in lower
        or "router" in lower
    ):
        return _Section.ROUTER_STANDALONE
    if "benchmark" in lower or "report" in lower:
        return _Section.IGNORED
    if "installation" in lower:
        return current

    return current


def _section_to_phase_mode(
    section: _Section,
) -> tuple[CommandPhase, DeployMode] | None:
    mapping = {
        _Section.PREREQUISITES: (CommandPhase.PREREQUISITES, DeployMode.ANY),
        _Section.ROUTER_STANDALONE: (CommandPhase.ROUTER, DeployMode.STANDALONE),
        _Section.ROUTER_GATEWAY: (CommandPhase.ROUTER, DeployMode.GATEWAY),
        _Section.MODELSERVER: (CommandPhase.MODELSERVER, DeployMode.ANY),
        _Section.MONITORING: (CommandPhase.MONITORING, DeployMode.ANY),
        _Section.COORDINATOR: (CommandPhase.COORDINATOR, DeployMode.ANY),
        _Section.AUTOSCALING: (CommandPhase.AUTOSCALING, DeployMode.ANY),
        _Section.VERIFICATION: (CommandPhase.VERIFY, DeployMode.ANY),
        _Section.CLEANUP: (CommandPhase.CLEANUP, DeployMode.ANY),
    }
    return mapping.get(section)


def _should_keep_command(line: str) -> bool:
    """True if the line is a deployable command we should capture."""
    stripped = line.strip()
    if not stripped:
        return False
    if any(stripped.startswith(p) for p in _SKIP_PREFIXES):
        return False
    if any(stripped.startswith(p) for p in _KEEP_PREFIXES):
        return True
    return False


# ``# only when INFRA_PROVIDER=coreweave:`` guards the commands after it in
# the same code block. llm-d's ``scripts/guide.py`` renders a step's ``when:``
# filter as ``VAR=a or b`` within a variable and `` and `` across variables
# (e.g. ``# only when SIGNAL=inflight and ENV=ocp:``); ``VAR=a,b`` is also
# accepted for hand-written guards.
_ONLY_WHEN_RE = re.compile(r"^\s*#\s*only when\b(?P<expr>.*?)\s*:?\s*$", re.IGNORECASE)
_WHEN_CLAUSE_RE = re.compile(
    r"^(?P<name>\w+)=(?P<values>[\w./,-]+(?:\s+or\s+[\w./,-]+)*)$"
)
_WHEN_AND_RE = re.compile(r"\s+and\s+")
_WHEN_OR_RE = re.compile(r"\s+or\s+|,")


def _only_when(
    line: str,
) -> tuple[bool, tuple[tuple[str, tuple[str, ...]], ...] | None]:
    """Parse an ``# only when ...:`` guard comment.

    Returns ``(is_guard, clauses)``. ``is_guard`` is True for any ``# only
    when`` comment; ``clauses`` is None when its expression cannot be parsed.
    """
    m = _ONLY_WHEN_RE.match(line)
    if not m:
        return False, None
    expr = m.group("expr").strip()
    if not expr:
        return True, None
    clauses: list[tuple[str, tuple[str, ...]]] = []
    for part in _WHEN_AND_RE.split(expr):
        cm = _WHEN_CLAUSE_RE.match(part.strip())
        if not cm:
            return True, None
        values = tuple(v for v in _WHEN_OR_RE.split(cm.group("values")) if v)
        if not values:
            return True, None
        clauses.append((cm.group("name"), values))
    return True, tuple(clauses)


def _join_continuations(lines: list[str]) -> list[str]:
    """Join lines ending with ``\\`` into single commands."""
    result: list[str] = []
    buf = ""
    for line in lines:
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1].strip() + " "
        else:
            buf += stripped.strip()
            if buf:
                result.append(buf)
            buf = ""
    if buf:
        result.append(buf)
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse_guide_readme(readme_path: Path, guide_name: str | None = None) -> ParsedGuide:
    """Parse a guide README.md and return structured deployment commands.

    Args:
        readme_path: Absolute path to the guide's README.md file.
        guide_name: Optional override; defaults to the parent directory name.

    Returns:
        A ``ParsedGuide`` with categorised commands.

    Skip regions:
        Bash blocks wrapped between ``<!-- llm-d-cicd:skip start -->`` and
        ``<!-- llm-d-cicd:skip end -->`` are ignored: no commands are
        emitted and no ``export`` variables are harvested from them.
        Heading and ``<details>`` state continue to update inside a skip
        region so section transitions remain correct.  The markers must
        appear outside of fenced code blocks (HTML comments inside a
        fence are literal text and are not interpreted).
    """
    if guide_name is None:
        guide_name = readme_path.parent.name

    text = readme_path.read_text(encoding="utf-8")
    lines = text.splitlines()

    parsed = ParsedGuide(guide_name=guide_name, variables={})
    section = _Section.PREAMBLE
    in_code_block = False
    fence_char = ""
    fence_len = 0
    fence_container_indent = 0
    in_shell_block = False
    code_lines: list[str] = []
    list_indents: list[int] = []

    # <details> tracking
    details_depth = 0
    details_mode: DeployMode | None = None
    saved_section: _Section | None = None

    # llm-d-cicd:skip region tracking.  When True, completed fenced
    # blocks are discarded instead of yielding GuideCommands / variables.
    skip_active = False

    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if in_code_block:
            container_ended = (
                fence_container_indent > 0
                and bool(line.strip())
                and _leading_columns(line)[0] < fence_container_indent
            )
            if not container_ended and not _fence_closes(
                line, fence_char, fence_len, fence_container_indent
            ):
                code_lines.append(line)
                continue
            in_code_block = False
            fence_char = ""
            fence_len = 0
            fence_container_indent = 0
            was_shell_block = in_shell_block
            in_shell_block = False
            if not was_shell_block:
                code_lines = []
                if container_ended:
                    index -= 1
                continue
            if skip_active:
                # Block is inside a llm-d-cicd:skip region -- drop
                # everything (no commands, no harvested variables).
                code_lines = []
                if container_ended:
                    index -= 1
                continue
            joined = _join_continuations(code_lines)
            for cmd_text in joined:
                export_match = _EXPORT_RE.match(cmd_text.strip())
                if export_match:
                    # Pick the first non-None value group (double-quoted,
                    # single-quoted, or unquoted). At least one always
                    # matches when the outer regex matched.
                    value = next(
                        v
                        for v in (
                            export_match.group("dq"),
                            export_match.group("sq"),
                            export_match.group("uq"),
                        )
                        if v is not None
                    )
                    parsed.variables[export_match.group("name")] = value
            pm = _section_to_phase_mode(section)
            if pm is not None:
                phase, default_mode = pm
                when = None
                for cmd_text in joined:
                    is_guard, guard = _only_when(cmd_text)
                    if is_guard:
                        # A guard replaces the previous one. A guard we
                        # cannot parse must not leave the previous one in
                        # place for the commands after it.
                        when = guard
                    if _should_keep_command(cmd_text):
                        mode = (
                            details_mode if details_mode is not None else default_mode
                        )
                        parsed.commands.append(
                            GuideCommand(
                                raw=cmd_text, phase=phase, mode=mode, when=when
                            )
                        )
            code_lines = []
            if container_ended:
                index -= 1
            continue

        marker_content = _update_list_containers(line, list_indents)
        container_indent = list_indents[-1] if list_indents else 0
        fence_line = (
            marker_content
            if marker_content is not None
            else _strip_container_indent(line, container_indent)
        )

        open_match = _fence_opener(fence_line)
        if open_match is not None:
            fence = open_match.group("fence")
            in_code_block = True
            fence_char = fence[0]
            fence_len = len(fence)
            fence_container_indent = container_indent
            in_shell_block = _is_shell_fence(fence_char, open_match.group("info"))
            code_lines = []
            continue

        if _SKIP_BLOCK_END.search(line):
            skip_active = False
            continue
        if _SKIP_BLOCK_START.search(line):
            skip_active = True
            continue

        if _DETAILS_OPEN.search(line):
            details_depth += 1
            if details_depth == 1:
                saved_section = section
            continue

        if _DETAILS_CLOSE.search(line):
            if details_depth > 0:
                details_depth -= 1
            if details_depth == 0:
                details_mode = None
                if saved_section is not None:
                    section = saved_section
                    saved_section = None
            continue

        summary_match = _SUMMARY_RE.search(line)
        if summary_match and details_depth > 0:
            summary_text = summary_match.group(1).lower()
            if "gateway" in summary_text:
                details_mode = DeployMode.GATEWAY
                section = _Section.ROUTER_GATEWAY
            elif (
                "accelerator" in summary_text
                or "other" in summary_text
                or "nccl" in summary_text
                or "gke" in summary_text
            ):
                details_mode = DeployMode.ANY
            elif "monitoring" in summary_text:
                section = _Section.MONITORING
            continue

        heading_match = _HEADING_RE.match(line)
        if heading_match and details_depth == 0:
            heading_text = heading_match.group(2)
            section = _classify_heading(heading_text, section)

    return parsed

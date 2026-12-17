import hashlib
import json
import re
import shlex
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath
from string import punctuation
from urllib.parse import unquote

import pytest
from graphite.routing.registry import BUNDLED_PROFILES


ROOT = Path(__file__).resolve().parents[1]
URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
DANGEROUS_URI_SCHEMES = frozenset(("data", "javascript", "vbscript"))
CORE_ROUTING_DOCUMENTS = ("README.md", "ARCHITECTURE.md")


def discover_routing_evidence_documents(root: Path = ROOT) -> tuple[str, ...]:
    notes = root / "docs/superpowers/implementation-notes"
    return tuple(sorted(
        path.relative_to(root).as_posix()
        for path in notes.glob("*.md")
        if "routing" in path.name or "model-pool" in path.name or "provider-lifecycle" in path.name
    ))


def routing_operator_documents() -> tuple[str, ...]:
    return (*CORE_ROUTING_DOCUMENTS, *discover_routing_evidence_documents())
DOCUMENTS = (
    "README.md",
    "CONTRIBUTING.md",
    "ARCHITECTURE.md",
    "RELEASING.md",
    *discover_routing_evidence_documents(),
)
SECRET_VALUE = re.compile(
    r"(?i)\b(?:sk-(?:proj-)?[a-z0-9_-]{12,}|ghp_[a-z0-9]{20,}|"
    r"github_pat_[a-z0-9_]{20,}|xox[baprs]-[a-z0-9-]{12,}|"
    r"AIza[a-z0-9_-]{20,})\b"
)
API_KEY_ASSIGNMENT = re.compile(
    r'''(?i)\bGRAPHITE_LLM_API_KEY\s*=\s*(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^\s`]+)'''
)
AUTHORIZATION_BEARER = re.compile(
    r'''(?i)\bAuthorization\s*:\s*Bearer\s+(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^\s`]+)'''
)
PURE_ENV_REFERENCE = re.compile(
    r"(?i)(?:\$\{[A-Z_][A-Z0-9_]*\}|\$[A-Z_][A-Z0-9_]*|"
    r"\$env:[A-Z_][A-Z0-9_]*)"
)


def read_document(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_adaptive_routing_boundary_is_documented() -> None:
    readme = read_document("README.md").casefold()
    architecture = read_document("ARCHITECTURE.md").casefold()
    contributing = read_document("CONTRIBUTING.md").casefold()
    combined = re.sub(r"\s+", " ", "\n".join((readme, architecture, contributing)))

    for required in (
        "claude code",
        "codex",
        "subscription",
        "openrouter",
        "capability snapshot",
        "detached worktree",
        "single-use approval",
        "no automatic retry",
        "capacity_unavailable",
        "high-risk",
        "untrusted",
        "incident response",
        "graphite route recommend",
        "graphite route run",
        "graphite route status",
        "graphite route policy",
    ):
        assert required in combined
    assert "openrouter is reserved for" in combined
    assert "ollama is not a development-routing provider" in combined
    assert "it never merges" in combined


def test_hardened_routing_model_pool_and_evidence_are_documented() -> None:
    readme = read_document("README.md")
    architecture = read_document("ARCHITECTURE.md")
    evidence = read_document(
        "docs/superpowers/implementation-notes/2026-07-14-router-model-pool-evidence.md"
    )
    combined = "\n".join((readme, architecture, evidence)).casefold()

    for model_id in BUNDLED_PROFILES:
        assert model_id in combined
    for required in (
        "30-day minimum retirement runway",
        "provider-reported usage class",
        "inventory presence does not authorize a model",
            "graphite route recoverable",
            "graphite route reconcile",
        "legacy_unrecoverable",
        "read-only history",
    ):
        assert required in combined

    removal_history = document_section(evidence, "## Removed and migration history")
    assert "glm-5:cloud" in removal_history.casefold()
    before_removal_history = evidence[: evidence.index("## Removed and migration history")]
    assert "glm-5:cloud" not in "\n".join(
        (readme, architecture, before_removal_history)
    ).casefold()

    observed = {
        "kimi-k2.7-code:cloud": "eda07a6592375dcbde7cf167b6d6b368cdd28e244f9d71559fb59919aca882fa",
        "minimax-m2.7:cloud": "06daa293c105f0bd71fd19420e4d15cae66cc5f71cb8f55b4f998e96ec8ab67a",
        "nemotron-3-super:cloud": "be3943c5a818be61a08f3563b971e392bfc12e506e296fb186c870f5c63377a4",
        "minimax-m3:cloud": "d03a959f45c04ab183e245922ecb46ebccfb9d5e55bdee5e9055271ee70195e3",
    }
    for model_id, digest in observed.items():
        assert model_id in evidence
        assert digest in evidence


def _markdown_table(section: str) -> tuple[tuple[str, ...], list[tuple[str, ...]]]:
    lines = [line for line in section.splitlines() if line.startswith("|")]
    assert len(lines) >= 3
    parsed = [tuple(cell.strip() for cell in line.strip("|").split("|")) for line in lines]
    assert all(re.fullmatch(r":?-{3,}:?", cell) for cell in parsed[1])
    return parsed[0], parsed[2:]


def test_active_routing_evidence_table_matches_the_approved_snapshot() -> None:
    evidence = read_document(
        "docs/superpowers/implementation-notes/2026-07-14-router-model-pool-evidence.md"
    )
    section = document_section(evidence, "## Approved profile evidence")
    header, rows = _markdown_table(section)
    assert header == (
        "Model ID",
        "Digest",
        "Context",
        "Roles",
        "Usage class",
        "Provider capabilities",
        "Official Ollama URL",
        "Accessed",
        "Status",
        "Effort",
    )
    assert len(rows) == len(BUNDLED_PROFILES)
    assert {row[0].strip("`") for row in rows} == set(BUNDLED_PROFILES)
    expected = {
        "`kimi-k2.7-code:cloud`": (
            "`eda07a6592375dcbde7cf167b6d6b368cdd28e244f9d71559fb59919aca882fa`",
            "262144",
            "primary coding, coding",
            "high",
            "vision, thinking, completion, tools",
            "<https://ollama.com/library/kimi-k2.7-code>",
        ),
        "`minimax-m2.7:cloud`": (
            "`06daa293c105f0bd71fd19420e4d15cae66cc5f71cb8f55b4f998e96ec8ab67a`",
            "204800",
            "coding, agentic",
            "medium",
            "completion, tools, thinking",
            "<https://ollama.com/library/minimax-m2.7:cloud>",
        ),
        "`nemotron-3-super:cloud`": (
            "`be3943c5a818be61a08f3563b971e392bfc12e506e296fb186c870f5c63377a4`",
            "262144",
            "reasoning, review",
            "medium",
            "completion, tools, thinking",
            "<https://ollama.com/library/nemotron-3-super:cloud>",
        ),
        "`minimax-m3:cloud`": (
            "`d03a959f45c04ab183e245922ecb46ebccfb9d5e55bdee5e9055271ee70195e3`",
            "524288",
            "long-context, agentic",
            "high",
            "completion, tools, thinking, vision",
            "<https://ollama.com/library/minimax-m3:cloud>",
        ),
    }
    for row in rows:
        assert row[1:7] == expected[row[0]]
        assert row[7:] == ("2026-07-14", "provisional", "`default` only")
        entry = BUNDLED_PROFILES[row[0].strip("`")]
        assert int(row[2]) == entry.profile.context_window_tokens
        role_labels = {"coding_primary": "primary coding", "long_context": "long-context"}
        assert row[3] == ", ".join(
            role_labels.get(role.value, role.value.replace("_", " "))
            for role in entry.roles
        )
        assert row[4] == entry.usage_class.value
        assert row[6] == f"<{entry.evidence_url}>"
        assert row[7] == entry.evidence_accessed
        assert entry.profile.provisional is True
        assert entry.retirement_date is None
        assert tuple(e.value for e in entry.profile.supported_efforts) == ("default",)
        assert {effort.value: dict(payload) for effort, payload in entry.effort_payloads.items()} == {"default": {}}

    canonical = [
        {
            "model_id": row[0].strip("`"),
            "digest": row[1].strip("`"),
            "context": int(row[2]),
            "provider_capabilities": row[5].split(", "),
        }
        for row in sorted(rows, key=lambda item: item[0].strip("`"))
    ]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() in evidence


def test_cli_router_trust_migration_and_readiness_boundaries_are_documented() -> None:
    combined = re.sub(
        r"\s+",
        " ",
        "\n".join((read_document("README.md"), read_document("ARCHITECTURE.md"))),
    ).casefold()
    for phrase in (
        "claude.ai",
        "logged in using chatgpt",
        "executable replacement",
        "separately approved, read-only review by the other provider",
        "source, prompts, responses, diff contents, paths, secrets, and raw diagnostics",
        "subscription cost is `unknown`, never zero",
        "cannot change the provider allowlist, permission ceiling, risk ceilings, or autonomy",
        "stop all graphite routing writers",
        "events-schema-v4.sha256.json",
        "rollback is a database restore, not an in-place downgrade",
        "tested forward fix",
    ):
        assert phrase in combined, phrase


def test_routing_docs_state_each_authority_and_recovery_gate() -> None:
    combined = re.sub(
        r"\s+",
        " ",
        "\n".join(read_document(name) for name in routing_operator_documents()),
    ).casefold()
    required = (
        "authenticated claude code and codex subscription clis",
        "does not accept or use anthropic/openai api keys",
        "executable replacement",
        "detached worktree",
        "single-use approval",
        "prompt-hash-bound",
        "commit-bound",
        "token-bound",
        "capacity-only route-pool transition",
        "read-only review by the other provider",
        "cherry-pickable commit",
        "it never merges",
        "non-tty",
        "json mode",
        "ci",
        "`--yes` cannot grant consent",
        "source, prompts, responses, diff contents, paths, secrets, and raw diagnostics",
        "subscription cost is `unknown`, never zero",
        "rollback is a database restore, not an in-place downgrade",
        "stop every process that can write",
        "tested forward fix",
        "legacy_unrecoverable",
        "read-only history",
    )
    for phrase in required:
        assert phrase in combined, phrase


def test_glm5_references_are_confined_to_labelled_history_sections() -> None:
    # Guards the retired Ollama alias glm-5/glm-5:cloud only; the distinct
    # operator-approved OpenRouter model z-ai/glm-5.2 is current, not history.
    documents = routing_operator_documents()
    found = 0
    labels = ("removed", "historical", "migration", "superseded")
    retired = re.compile(r"glm-5(?!\.2)", re.IGNORECASE)
    for name in documents:
        current_heading = ""
        for line in read_document(name).splitlines():
            if line.startswith("#"):
                current_heading = line.casefold()
            if retired.search(line):
                found += 1
                assert any(label in current_heading for label in labels), (name, line)
    assert found > 0


def test_routing_operator_docs_are_secret_path_and_link_safe() -> None:
    absolute_host_path = re.compile(
        r"(?i)(?:(?<![a-z])[a-z]:[\\/]|\\\\|/(?:home|users|var|tmp)/)[^\s`]*"
    )
    failures: list[str] = []
    for name in routing_operator_documents():
        document = read_document(name)
        if credential_example_linter_has_violation(document):
            failures.append(f"{name}: credential-like literal")
        failures.extend(document_link_diagnostics(ROOT / name, document))
    for name in discover_routing_evidence_documents():
        if absolute_host_path.search(read_document(name)):
            failures.append(f"{name}: absolute host path")
    assert not failures, "Unsafe routing documentation:\n" + "\n".join(failures)


def test_routing_evidence_is_not_described_as_authorization_authority() -> None:
    notes = re.sub(
        r"\s+",
        " ",
        "\n".join(read_document(name) for name in discover_routing_evidence_documents()),
    ).casefold()
    assert not re.search(
        r"evidence (?:note|record)\s+(?:is|serves as|remains)\s+"
        r"(?:the\s+)?(?:current\s+)?(?:profile\s+)?(?:authorization\s+)?authority",
        notes,
    )
    assert "`routing.registry.bundled_profiles`" in notes
    assert "authorization authority" in notes


def test_routing_evidence_discovery_includes_future_relevant_notes(tmp_path: Path) -> None:
    notes = tmp_path / "docs/superpowers/implementation-notes"
    notes.mkdir(parents=True)
    (notes / "future-routing-audit.md").write_text("# Historical\n", encoding="utf-8")
    (notes / "future-model-pool.md").write_text("# Removed\n", encoding="utf-8")
    (notes / "unrelated.md").write_text("# Other\n", encoding="utf-8")

    assert discover_routing_evidence_documents(tmp_path) == (
        "docs/superpowers/implementation-notes/future-model-pool.md",
        "docs/superpowers/implementation-notes/future-routing-audit.md",
    )


def document_section(document: str, heading: str) -> str:
    """Return one Markdown section without coupling tests to the whole document."""
    start = document.index(heading)
    body_start = start + len(heading)
    next_heading = document.find("\n## ", body_start)
    return document[start : next_heading if next_heading != -1 else len(document)]


def _inline_code_spans(line: str) -> Iterator[str]:
    index = 0
    while index < len(line):
        if line[index] != "`" or _is_escaped(line, index):
            index += 1
            continue
        run_length = len(line[index:]) - len(line[index:].lstrip("`"))
        content_start = index + run_length
        search_index = content_start
        while search_index < len(line):
            closing_start = line.find("`", search_index)
            if closing_start == -1:
                return
            closing_length = len(line[closing_start:]) - len(
                line[closing_start:].lstrip("`")
            )
            if closing_length == run_length:
                content = line[content_start:closing_start]
                if (
                    len(content) >= 2
                    and content.startswith(" ")
                    and content.endswith(" ")
                    and content.strip()
                ):
                    content = content[1:-1]
                yield content
                index = closing_start + closing_length
                break
            search_index = closing_start + closing_length
        else:
            return


def markdown_code_fragments(markdown: str) -> Iterator[tuple[int, str]]:
    """Yield fenced, indented, and inline code; prose is intentionally excluded."""
    fence: tuple[str, int, int, int] | None = None
    fenced_lines: list[str] = []
    indented_start: int | None = None
    indented_lines: list[str] = []
    for line_number, line in enumerate(markdown.splitlines(), start=1):
        quote_depth, content = _blockquote_content(line)
        run = _fence_run(content)
        if fence:
            marker, length, opening_depth, opening_line = fence
            if (
                run
                and run[0] == marker
                and run[1] >= length
                and quote_depth == opening_depth
                and not content[run[2] :].strip()
            ):
                yield opening_line, "\n".join(fenced_lines)
                fence = None
                fenced_lines = []
            else:
                fenced_lines.append(content)
            continue
        indented_content: str | None = None
        if content.startswith("\t"):
            indented_content = content[1:]
        elif content.startswith("    "):
            indented_content = content[4:]
        if indented_content is not None:
            if indented_start is None:
                indented_start = line_number
            indented_lines.append(indented_content)
            continue
        if indented_start is not None and not content.strip():
            indented_lines.append("")
            continue
        if indented_start is not None:
            yield indented_start, "\n".join(indented_lines)
            indented_start = None
            indented_lines = []
        if run:
            fence = (run[0], run[1], quote_depth, line_number)
            fenced_lines = []
            continue
        for span in _inline_code_spans(content):
            yield line_number, span
    if fence:
        yield fence[3], "\n".join(fenced_lines)
    if indented_start is not None:
        yield indented_start, "\n".join(indented_lines)


def _shell_command_segments(code: str) -> Iterator[list[str]]:
    logical_code = re.sub(r"(?:\\|`|\^)[ \t]*\r?\n[ \t]*", " ", code)
    for command_line in logical_code.splitlines():
        lexer = shlex.shlex(
            command_line,
            posix=False,
            punctuation_chars=";&|",
        )
        lexer.whitespace_split = True
        lexer.commenters = "#"
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        segment: list[str] = []
        for token in tokens:
            if token and set(token) <= {";", "&", "|"}:
                if segment:
                    yield segment
                    segment = []
            else:
                segment.append(token)
        if segment:
            yield segment


def _manager_name(token: str) -> str | None:
    executable = token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1]
    executable = executable.casefold()
    for suffix in (".cmd", ".exe", ".com"):
        executable = executable.removesuffix(suffix)
    return executable if executable in {"npm", "pnpm", "yarn", "bun"} else None


def _is_global_typescript_install(tokens: list[str]) -> bool:
    folded = [token.strip("\"'").casefold().rstrip(".,;:") for token in tokens]
    if not folded:
        return False
    manager = _manager_name(folded[0])
    if manager is None:
        return False
    command = folded[1:]
    actions = {
        "npm": {"install", "i"},
        "pnpm": {"add", "install", "i"},
        "yarn": {"add"},
        "bun": {"add", "install"},
    }[manager]
    options_with_values = {
        "--cache",
        "--config",
        "--cwd",
        "--dir",
        "--filter",
        "--location",
        "--prefix",
        "--registry",
        "--userconfig",
        "--workspace",
    }
    action_index: int | None = None
    index = 0
    while index < len(command):
        item = command[index]
        if item in actions:
            action_index = index
            break
        if manager == "yarn" and index == 0 and item == "global":
            index += 1
            continue
        if item == "--":
            return False
        if item.startswith("--"):
            option_name, separator, _ = item.partition("=")
            if not separator and option_name in options_with_values:
                if index + 1 >= len(command):
                    return False
                index += 2
            else:
                index += 1
            continue
        if item.startswith("-") and item != "-":
            index += 1
            continue
        return False
    if action_index is None:
        return False
    has_typescript = any(
        re.fullmatch(r"typescript(?:@[^\s]+)?", item)
        or re.fullmatch(r"-g(?:=)?typescript(?:@[^\s]+)?", item)
        for item in command[action_index + 1 :]
    )
    if not has_typescript:
        return False
    for index, item in enumerate(command):
        short_options = (
            item[1:] if item.startswith("-") and not item.startswith("--") else ""
        )
        if (
            (manager == "yarn" and item == "global" and index < action_index)
            or item == "--global"
            or item.startswith("--global=")
            or (
                item.startswith("--location=")
                and item.partition("=")[2].startswith("global")
            )
            or (
                item == "--location"
                and index + 1 < len(command)
                and command[index + 1].startswith("global")
            )
            or (
                short_options
                and (
                    short_options.startswith(("g=", "gtypescript"))
                    or (
                        re.fullmatch(r"[A-Za-z]+", short_options) is not None
                        and "g" in short_options
                    )
                )
            )
        ):
            return True
    return False


def global_typescript_install_diagnostics(markdown: str) -> list[str]:
    """Find global TypeScript installs shown as executable Markdown code."""
    diagnostics: list[str] = []
    for line_number, code in markdown_code_fragments(markdown):
        if any(_is_global_typescript_install(tokens) for tokens in _shell_command_segments(code)):
            diagnostics.append(f"line {line_number}: global TypeScript install command")
    return diagnostics


def credential_example_linter_has_violation(text: str) -> bool:
    """Lint documentation for credential examples that are not pure placeholders."""
    if SECRET_VALUE.search(text):
        return True
    placeholders = {"...", "redacted", "placeholder", "your-api-key"}
    for pattern in (API_KEY_ASSIGNMENT, AUTHORIZATION_BEARER):
        for match in pattern.finditer(text):
            value = match.group("value").strip("\"'")
            value_folded = value.casefold()
            if (
                value_folded in placeholders
                or (value.startswith("<") and value.endswith(">"))
                or PURE_ENV_REFERENCE.fullmatch(value)
            ):
                continue
            if len(value) >= 12:
                return True
    return False


def validator_path_is_fully_qualified(value: str, shell: str) -> bool:
    """Model the documented shell-specific fully qualified validator-path contract."""
    if not value:
        return False
    path_type = PureWindowsPath if shell == "powershell" else PurePosixPath
    return path_type(value).is_absolute()


def _is_escaped(text: str, index: int) -> bool:
    backslashes = 0
    index -= 1
    while index >= 0 and text[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _fence_run(line: str) -> tuple[str, int, int] | None:
    stripped = line.lstrip(" ")
    indentation = len(line) - len(stripped)
    if indentation > 3 or not stripped:
        return None
    marker = stripped[0]
    if marker not in ("`", "~"):
        return None
    length = len(stripped) - len(stripped.lstrip(marker))
    return (marker, length, indentation + length) if length >= 3 else None


def _blockquote_content(line: str) -> tuple[int, str]:
    index = 0
    while index < min(3, len(line)) and line[index] == " ":
        index += 1
    if index == len(line) or line[index] != ">":
        return 0, line

    depth = 0
    while index < len(line) and line[index] == ">":
        depth += 1
        index += 1
        if index < len(line) and line[index] in (" ", "\t"):
            index += 1
    return depth, line[index:]


def _mask_inline_code_and_comments(
    line: str, in_html_comment: bool
) -> tuple[str, bool]:
    visible = list(line)
    index = 0
    while index < len(line):
        if in_html_comment:
            comment_end = line.find("-->", index)
            if comment_end == -1:
                visible[index:] = " " * (len(line) - index)
                return "".join(visible), True
            comment_end += 3
            visible[index:comment_end] = " " * (comment_end - index)
            index = comment_end
            in_html_comment = False
            continue

        if line.startswith("<!--", index):
            in_html_comment = True
            continue

        if line[index] != "`":
            index += 1
            continue

        run_length = len(line[index:]) - len(line[index:].lstrip("`"))
        search_index = index + run_length
        closing_end: int | None = None
        while search_index < len(line):
            closing_start = line.find("`", search_index)
            if closing_start == -1:
                break
            closing_length = len(line[closing_start:]) - len(
                line[closing_start:].lstrip("`")
            )
            if closing_length == run_length:
                closing_end = closing_start + closing_length
                break
            search_index = closing_start + closing_length
        if closing_end is None:
            index += run_length
            continue
        visible[index:closing_end] = " " * (closing_end - index)
        index = closing_end

    return "".join(visible), in_html_comment


def _parse_title(text: str, start: int, line_number: int) -> int:
    opener = text[start]
    if opener not in ('"', "'", "("):
        raise ValueError(f"line {line_number}: unsupported Markdown link title")
    closer = ")" if opener == "(" else opener
    index = start + 1
    while index < len(text):
        if text[index] == closer and not _is_escaped(text, index):
            return index + 1
        index += 1
    raise ValueError(f"line {line_number}: unterminated Markdown link title")


def _parse_destination(
    text: str, start: int, line_number: int, *, inline: bool
) -> tuple[str, int]:
    """Parse CommonMark-like inline/reference destinations used by root docs."""
    index = start
    while index < len(text) and text[index].isspace():
        index += 1
    if index == len(text):
        raise ValueError(
            f"line {line_number}: multiline Markdown links are unsupported"
        )
    if inline and text[index] == ")":
        raise ValueError(f"line {line_number}: empty Markdown link destination")

    if text[index] == "<":
        destination_start = index + 1
        index = destination_start
        while index < len(text):
            if text[index] == ">" and not _is_escaped(text, index):
                target = text[destination_start:index]
                index += 1
                break
            index += 1
        else:
            raise ValueError(f"line {line_number}: unterminated angle link destination")
    else:
        destination_start = index
        depth = 0
        while index < len(text):
            character = text[index]
            if character == "\\" and index + 1 < len(text):
                index += 2
                continue
            if character == "(":
                depth += 1
            elif character == ")":
                if inline and depth == 0:
                    break
                if depth == 0:
                    raise ValueError(
                        f"line {line_number}: unbalanced Markdown link destination"
                    )
                depth -= 1
            elif character.isspace() and depth == 0:
                break
            index += 1
        if depth:
            raise ValueError(f"line {line_number}: unbalanced Markdown link destination")
        target = text[destination_start:index]

    had_separator = index < len(text) and text[index].isspace()
    while index < len(text) and text[index].isspace():
        index += 1
    if inline and index < len(text) and text[index] == ")":
        return target, index + 1
    if not inline and index == len(text):
        return target, index
    if not had_separator or index == len(text):
        raise ValueError(f"line {line_number}: malformed Markdown link destination")

    index = _parse_title(text, index, line_number)
    while index < len(text) and text[index].isspace():
        index += 1
    if inline:
        if index == len(text) or text[index] != ")":
            raise ValueError(f"line {line_number}: malformed Markdown link title")
        return target, index + 1
    if index != len(text):
        raise ValueError(f"line {line_number}: trailing reference-link content")
    return target, index


def _reference_destination_start(line: str) -> int | None:
    stripped = line.lstrip(" ")
    indent = len(line) - len(stripped)
    if indent > 3 or not stripped.startswith("["):
        return None
    index = indent + 1
    while index < len(line):
        if line[index] == "]" and not _is_escaped(line, index):
            return index + 2 if line[index + 1 : index + 2] == ":" else None
        index += 1
    return None


def scan_markdown_links(markdown: str) -> Iterator[tuple[int, str]]:
    """Yield line/target pairs for inline, image, and reference-definition links.

    The scanner ignores fenced/indented/inline code and HTML comments. It handles
    nested/empty labels, balanced or escaped destination parentheses, angle
    destinations, blockquote-contained fences, and optional link titles.
    Malformed supported link forms raise ValueError instead of disappearing;
    multiline links and reference definitions are intentionally unsupported.
    """
    fence: tuple[str, int, int] | None = None
    in_html_comment = False
    for line_number, line in enumerate(markdown.splitlines(), start=1):
        quote_depth, content = _blockquote_content(line)
        run = _fence_run(content)
        if fence:
            if (
                run
                and run[0] == fence[0]
                and run[1] >= fence[1]
                and quote_depth == fence[2]
                and not content[run[2] :].strip()
            ):
                fence = None
            continue

        if not in_html_comment and (
            content.startswith("\t") or content.startswith("    ")
        ):
            continue

        visible, in_html_comment = _mask_inline_code_and_comments(
            content, in_html_comment
        )
        run = _fence_run(visible)
        if run:
            fence = (run[0], run[1], quote_depth)
            continue

        reference_start = _reference_destination_start(visible)
        if reference_start is not None:
            target, _ = _parse_destination(
                visible, reference_start, line_number, inline=False
            )
            yield line_number, target
            continue

        index = 0
        label_depth = 0
        while index < len(visible):
            if visible[index] == "[" and not _is_escaped(visible, index):
                label_depth += 1
            elif visible[index] == "]" and not _is_escaped(visible, index):
                if (
                    label_depth
                    and index + 1 < len(visible)
                    and visible[index + 1] == "("
                ):
                    target, index = _parse_destination(
                        visible, index + 2, line_number, inline=True
                    )
                    yield line_number, target
                    label_depth = 0
                    continue
                label_depth = max(0, label_depth - 1)
            index += 1
    if fence:
        raise ValueError("unterminated Markdown fence")


def _markdown_path(raw_target: str) -> str:
    index = 0
    while index < len(raw_target):
        if raw_target[index] == "\\" and index + 1 < len(raw_target):
            index += 2
            continue
        if raw_target[index] in ("?", "#"):
            return raw_target[:index]
        index += 1
    return raw_target


def _unescape_markdown(text: str) -> str:
    characters: list[str] = []
    index = 0
    while index < len(text):
        if (
            text[index] == "\\"
            and index + 1 < len(text)
            and text[index + 1] in punctuation
        ):
            index += 1
        characters.append(text[index])
        index += 1
    return "".join(characters)


def link_target_diagnostic(document_path: Path, raw_target: str) -> str | None:
    markdown_target = _unescape_markdown(raw_target)
    if not markdown_target or markdown_target.startswith("#"):
        return None

    encoded_path = _markdown_path(markdown_target)
    if URI_SCHEME.match(encoded_path) and not WINDOWS_DRIVE.match(encoded_path):
        scheme = encoded_path.partition(":")[0].casefold()
        if scheme in DANGEROUS_URI_SCHEMES:
            return f"unsafe URI scheme is not allowed: {scheme}"
        return None
    if not encoded_path:
        return None

    decoded_path = unquote(encoded_path)
    if WINDOWS_DRIVE.match(decoded_path):
        return "Windows drive target is not repository-local"
    if decoded_path.startswith(("//", "\\\\")):
        return "UNC or protocol-relative target is not repository-local"
    repository_root = ROOT.resolve()
    portable_path = decoded_path.replace("\\", "/")
    resolved_target = (document_path.parent / portable_path).resolve()
    if not resolved_target.is_relative_to(repository_root):
        return "target escapes repository"
    if not resolved_target.exists():
        return "target does not exist"
    return None


def document_link_diagnostics(document_path: Path, markdown: str) -> list[str]:
    diagnostics: list[str] = []
    for line_number, raw_target in scan_markdown_links(markdown):
        diagnostic = link_target_diagnostic(document_path, raw_target)
        if diagnostic:
            diagnostics.append(
                f"{document_path.name}:{line_number}: {diagnostic}: {raw_target!r}"
            )
    return diagnostics


def test_contributing_guide_has_required_sections() -> None:
    contributing = read_document("CONTRIBUTING.md")
    lines = set(contributing.splitlines())

    required_headings = (
        "# Contributing to Graphite",
        "## Development setup",
        "## Engineering workflow",
        "## Testing and quality gates",
        "## Security expectations",
        "## Model-agnostic design",
        "## Contribution conventions",
        "## Pull request checklist",
    )

    for heading in required_headings:
        assert heading in lines


def test_readme_links_to_contributor_guides() -> None:
    readme = read_document("README.md")

    assert "[Contributor guide](CONTRIBUTING.md)" in readme
    assert "[Architecture guide](ARCHITECTURE.md)" in readme
    assert "[Release guide](RELEASING.md)" in readme


@pytest.mark.parametrize("name", ["README.md", "AGENTS.md", "RELEASING.md", "CONTRIBUTING.md", "ARCHITECTURE.md"])
def test_the_documents_people_and_agents_follow_keep_the_dash_p(name: str) -> None:
    """The README tells readers to keep `-P`, so every example here must.

    `python -m graphite` puts the current directory first on `sys.path`, and a
    `graphite.py` at a repository root is then imported in place of the
    installed package. Until 2026-12-16 five README examples showed that form.
    Until #205 so did `AGENTS.md`, which agents read as instructions, and the
    contributor and release checklists.

    The dated records under `docs/` are left as written, and
    `docs/knowledge-base.md` names the form on purpose, to explain it.
    """
    document = read_document(name)

    assert "python -P -m graphite" in document
    assert "python -m graphite" not in document


def test_readme_documents_system_readiness_and_optional_activation() -> None:
    readme = read_document("README.md")
    lines = set(readme.splitlines())

    assert "## System readiness and optional integrations" in lines
    for command in (
        "python -P -m graphite doctor .",
        "python -P -m graphite doctor . --deep",
        "python -P -m graphite doctor . --deep --include-llm",
    ):
        assert command in lines

    required_phrases = (
        "ready",
        "optional",
        "degraded",
        "blocked",
        "exit code",
        "external private temporary workspace",
        "selected repository remains read-only",
        "no-follow lease",
        "native Job Object",
        "POSIX process group",
        "same-user process namespace",
        "best-effort trust boundary",
        'python -m pip install --user "graphite-code[mcp]"',
        "guarded distribution-record import manifest",
        "current working directory, user-site, and attacker-controlled selected-root shadows",
        "validate-packages.cjs typescript",
        "project-local TypeScript",
        "never executes or transpiles untrusted project JavaScript",
        "local Ollama",
        "newly rotated, session-scoped",
        "GRAPHITE_LLM_API_KEY",
        "provider dashboard",
        "synthetic content only",
        "no repository data",
        "no redirects or retries",
        "GRAPHITE_LLM_MAX_OUTPUT_TOKENS",
        "16-token cap",
    )
    readme_folded = readme.casefold()
    for phrase in required_phrases:
        assert phrase.casefold() in readme_folded


def test_readme_pins_typescript_consent_and_onboarding_lifecycle() -> None:
    section = document_section(
        read_document("README.md"),
        "## Consent-gated project-local TypeScript activation",
    )
    folded = section.casefold()

    for phrase in (
        "graphite init",
        "graphite bootstrap",
        "project-local typescript is missing. install it with <manager> as a development dependency? [y/n]",
        "prompts exactly once",
        "defaults to no",
        "eligibility reads and snapshots",
        "before the prompt",
        "before validator, network, or any manifest, lockfile, or dependency-store mutation",
        "explicit `y` or `yes`",
        "empty input, eof, malformed input",
        "no remembered consent",
        "json, ci, redirected stdin, redirected stdout, and `--yes`",
        "never prompt, validate, or install",
        "onboarding files are written before activation",
        "validation_failed`, `installation_failed`, and `verification_failed",
        "exit code 1",
        "preserved",
        "graphite_package_validator",
        "does not install global typescript",
    ):
        assert phrase in folded


def test_contributing_pins_typescript_eligibility_and_manual_workflow() -> None:
    section = document_section(
        read_document("CONTRIBUTING.md"),
        "## TypeScript activation maintenance contract",
    )
    folded = section.casefold()

    for phrase in (
        "npm 8–11",
        "pnpm 11",
        "bun 1",
        "package-lock.json",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
        "package.json#packagemanager",
        "unsafe manager configuration",
        "https://registry.npmjs.org/",
        "private registries",
        "lifecycle scripts disabled",
        "does not infer `@types/*`",
    ):
        assert phrase in folded
    assert "yarn is" in folded
    assert "guidance_only" in folded

    workflow_steps = (
        "1. set `graphite_package_validator`",
        "2. fail closed",
        "3. run the validator for the exact package name `typescript`",
        "4. only after successful validation",
        "5. rerun `graphite doctor` or onboarding",
    )
    positions = [folded.index(step) for step in workflow_steps]
    assert positions == sorted(positions)


def test_architecture_pins_typescript_activation_security_boundary() -> None:
    section = document_section(
        read_document("ARCHITECTURE.md"),
        "## Consent-gated TypeScript activation boundary",
    )
    folded = section.casefold()

    for phrase in (
        "typescript_activation.py",
        "dependency_install.py",
        "build, report, check, doctor, daemon, watch, and mcp",
        "no installation authority",
        "shell=false",
        "bounded output",
        "shared deadline",
        "ambient registry tokens",
        "no automatic rollback",
        "process-local",
        "do not make graphite unhackable",
        "empty temporary root",
        "posix",
        "typescript activation results expose only",
        "bounded external symlink-launcher route",
        "argv retains the lexical manager name",
        "validator and control-file symlink rules remain strict",
        "every root-to-leaf directory/component binding",
        "group/world-writable non-sticky ancestors fail closed",
        "canonical trusted-node plus lexical-launcher argv",
        "child `path` is never used to select node",
        "ambiguous or unsupported interpreters fail closed",
        "same-uid process may still race",
    ):
        assert phrase in folded


def test_architecture_documents_current_llm_transport_and_token_bounds() -> None:
    architecture = read_document("ARCHITECTURE.md")
    architecture_folded = architecture.casefold()

    for phrase in (
        "hard 64 KiB HTTP response cap",
        "redirects disabled",
        "no retries",
        "configured output-token bounds are normalized to 1–4096 with a default of 512",
        "probe forces 16",
    ):
        assert phrase.casefold() in architecture_folded

    for stale_claim in (
        "not currently capped explicitly",
        "do not currently impose an explicit byte or character cap on a successful provider response",
    ):
        assert stale_claim not in architecture_folded


def test_mcp_docs_distinguish_trusted_source_overlap_from_project_shadows() -> None:
    readme = read_document("README.md")
    architecture = read_document("ARCHITECTURE.md")

    for document in (readme, architecture):
        assert "exact origin-verified trusted Graphite source" in document
        assert "may be inside the selected repository" in document
        assert "attacker-controlled selected-root shadows" in document

    assert "does not import Graphite or MCP from the selected repository" not in readme


def test_authoritative_doctor_design_documents_static_typescript_detection() -> None:
    design = read_document(
        "docs/superpowers/specs/2026-07-12-system-readiness-doctor-design.md"
    )
    historical_plan = read_document(
        "docs/superpowers/plans/2026-07-12-system-readiness-doctor.md"
    )

    for phrase in (
        "static `require.resolve('typescript')` detection",
        "trusted external Node executable",
        "does not load, execute, or transpile project-controlled JavaScript",
        "optional and unverified",
        "no OS network sandbox",
        "compiler-execution design was therefore superseded",
    ):
        assert phrase in design

    for stale_claim in (
        "A TypeScript compiler-backed synthetic resolution probe",
        "Doctor then reports the resolved compiler path/version and deep-probe result",
        "TypeScript compiler probe succeeds",
    ):
        assert stale_claim not in design

    assert "Final implementation deviation" in historical_plan
    assert "static `require.resolve('typescript')` detection" in historical_plan
    assert "superseded" in historical_plan
    assert "no OS network sandbox" in historical_plan


def test_optional_activation_docs_reject_unsafe_examples() -> None:
    readme = read_document("README.md")
    contributing = read_document("CONTRIBUTING.md")
    documents = "\n".join((readme, contributing))
    assert "<absolute-path-to-validator>" in readme
    assert "<absolute-path-to-validator>" in contributing
    concrete_validator_path = re.compile(
        r"(?i)(?:[A-Z]:[\\/]|\\\\|/(?!<))[^\r\n`\"]*validate-packages\.cjs"
    )
    assert concrete_validator_path.search(documents) is None
    assert global_typescript_install_diagnostics(documents) == []
    assert not credential_example_linter_has_violation(documents)

    assert "defaults to 512" in readme
    assert "1–4096" in readme
    assert "16-token cap" in readme


@pytest.mark.parametrize(
    "markdown",
    (
        "`npm install -gtypescript`",
        "Use `npm --global install typescript` only in this mutant.",
        "```sh\npnpm add --global typescript\n```",
        "```sh\nbun add typescript --global=true\n```",
        "```sh\nnpm install --location global typescript\n```",
        "```sh\nnpm --location=global install typescript\n```",
        "```sh\nnpm install typescript@latest --location=global-prefix\n```",
        "```sh\nyarn global add typescript\n```",
        "```powershell\nC:\\tools\\npm.cmd -Dg install typescript\n```",
        "```sh\nnpm install --global \\\n  typescript\n```",
        "```powershell\nnpm install --global `\n  typescript\n```",
        "```batch\nnpm install --global ^\n  typescript\n```",
        "    npm install --global typescript",
        "Use `pnpm i -g typescript` only in this mutant.",
    ),
)
def test_global_typescript_install_diagnostics_rejects_code_mutants(
    markdown: str,
) -> None:
    assert global_typescript_install_diagnostics(markdown)


@pytest.mark.parametrize(
    "markdown",
    (
        "The prose words npm install, global, and TypeScript describe policy only.",
        "Do not copy the prose command npm install --global typescript.",
        "Use `npm install --save-dev --ignore-scripts typescript` locally.",
        "```sh\npnpm add -D typescript\nbun add --dev typescript@5.9.0\n```",
        "`npm config set location global typescript` is not an install command.",
        "`yarn add global typescript` installs two local packages.",
        "`npm run install --global typescript` invokes a local script.",
        "    npm run install --global typescript",
        "```powershell\nnpm install --save-dev `\n  typescript\n```",
        "```batch\npnpm i -D ^\n  typescript\n```",
        "    pnpm i -D typescript",
        "`npm --location global run install --global typescript` runs a script.",
    ),
)
def test_global_typescript_install_diagnostics_allows_local_code_or_prose(
    markdown: str,
) -> None:
    assert global_typescript_install_diagnostics(markdown) == []


def test_credential_example_linter_is_precise() -> None:
    prohibited = (
        "GRAPHITE_LLM_API_KEY=" + "live-secret-value-12345",
        'GRAPHITE_LLM_API_KEY="literal secret value"',
        "GRAPHITE_LLM_API_KEY=" + "sk-" + "a" * 20,
        "Authorization: Bearer " + "sk-" + "b" * 20,
        'Authorization: Bearer "literal session credential"',
        "provider credential " + "ghp_" + "c" * 24,
    )
    allowed = (
        "token-based-authentication",
        "key-value_configuration",
        "GRAPHITE_LLM_API_KEY",
        "GRAPHITE_LLM_API_KEY=...",
        "GRAPHITE_LLM_API_KEY=<provider-secret>",
        "GRAPHITE_LLM_API_KEY=${SESSION_SECRET}",
        "GRAPHITE_LLM_API_KEY=$env:SESSION_SECRET",
        "Authorization: Bearer <session-token>",
    )
    disguised_literals = (
        "GRAPHITE_LLM_API_KEY=${SESSION_SECRET:-literal-secret-value}",
        "GRAPHITE_LLM_API_KEY=$env:SESSION_SECRET:literal-secret-value",
        "Authorization: Bearer ${TOKEN:-literal-secret-value}",
    )

    for example in prohibited:
        assert credential_example_linter_has_violation(example)
    for example in disguised_literals:
        assert credential_example_linter_has_violation(example)
    for example in allowed:
        assert not credential_example_linter_has_violation(example)


def test_every_mcp_install_is_gated_by_local_validation() -> None:
    install_pattern = re.compile(r"(?i)\bpip install\b.*\[[^\]]*mcp[^\]]*\]")
    found: list[str] = []

    for document_name in ("README.md", "CONTRIBUTING.md"):
        lines = read_document(document_name).splitlines()
        for index, line in enumerate(lines):
            if not install_pattern.search(line):
                continue
            found.append(f"{document_name}:{index + 1}")
            section_start = max(
                (offset for offset in range(index) if lines[offset].startswith("#")),
                default=-1,
            )
            preceding_window = "\n".join(lines[max(section_start + 1, index - 36) : index])
            assert "package-validation policy" in preceding_window.casefold(), (
                f"{document_name}:{index + 1} installs MCP without preceding policy"
            )
            assert "GRAPHITE_PACKAGE_VALIDATOR" in preceding_window, (
                f"{document_name}:{index + 1} lacks a configurable validator"
            )
            assert re.search(
                r"node\s+(?:\"\$GRAPHITE_PACKAGE_VALIDATOR\"|"
                r"\$env:GRAPHITE_PACKAGE_VALIDATOR)\s+mcp\b",
                preceding_window,
            ), f"{document_name}:{index + 1} does not run the configured validator"
            assert "stop" in preceding_window.casefold(), (
                f"{document_name}:{index + 1} does not fail closed"
            )
            assert (
                "[System.IO.Path]::IsPathFullyQualified("
                "$env:GRAPHITE_PACKAGE_VALIDATOR)"
                in preceding_window
            ), f"{document_name}:{index + 1} lacks the PowerShell qualified-path guard"
            assert 'case "$GRAPHITE_PACKAGE_VALIDATOR" in' in preceding_window, (
                f"{document_name}:{index + 1} lacks the POSIX absolute-path guard"
            )
    assert found, "No MCP activation install instructions were found"


def test_validator_workflow_is_portable_fail_closed_and_scoped() -> None:
    readme = read_document("README.md")
    contributing = read_document("CONTRIBUTING.md")
    combined = "\n".join((readme, contributing))

    for document in (readme, contributing):
        assert "GRAPHITE_PACKAGE_VALIDATOR" in document
        document_folded = document.casefold()
        assert "unset" in document_folded
        assert "relative" in document_folded
        assert "missing" in document_folded
        assert "stop" in document_folded
        assert (
            "environment-specific" in document_folded
            or "for your environment" in document_folded
        )
        assert "do not download" in document_folded

    contributing_folded = contributing.casefold()
    assert "repository-reviewed declared `.[dev]` extra" in contributing_folded
    assert "does not require per-package validation" in contributing_folded
    assert "optional activation installs" in contributing_folded
    assert "adding or changing external dependencies or package names" in contributing_folded
    assert "validate-packages.cjs typescript" in combined


def test_validator_path_contract_rejects_relative_and_empty_values() -> None:
    for shell in ("powershell", "posix"):
        for value in ("", "validate-packages.cjs", "./validate-packages.cjs"):
            assert not validator_path_is_fully_qualified(value, shell)

    for value in (r"C:validate-packages.cjs", r"\validate-packages.cjs"):
        assert not validator_path_is_fully_qualified(value, "powershell")

    assert validator_path_is_fully_qualified(
        r"C:\<trusted-tools>\validate-packages.cjs", "powershell"
    )
    assert validator_path_is_fully_qualified(
        r"\\trusted-server\tools\validate-packages.cjs", "powershell"
    )
    assert validator_path_is_fully_qualified(
        "/<trusted-tools>/validate-packages.cjs", "posix"
    )
    assert not validator_path_is_fully_qualified(
        r"C:\trusted-tools\validate-packages.cjs", "posix"
    )


def test_validator_snippets_require_shell_specific_absolute_paths() -> None:
    for document_name in ("README.md", "CONTRIBUTING.md"):
        document = read_document(document_name)
        assert (
            "[System.IO.Path]::IsPathFullyQualified("
            "$env:GRAPHITE_PACKAGE_VALIDATOR)"
            in document
        )
        assert "[System.IO.Path]::IsPathRooted(" not in document
        assert 'case "$GRAPHITE_PACKAGE_VALIDATOR" in' in document
        assert "/*) ;;" in document
        assert "never execute a relative repository-local validator" in document.casefold()


def test_workspace_security_docs_match_source_semantics() -> None:
    readme = read_document("README.md")
    architecture = read_document("ARCHITECTURE.md")
    workspace_source = (ROOT / "src/graphite/probe_workspace.py").read_text(
        encoding="utf-8"
    )
    probes_source = (ROOT / "src/graphite/doctor_probes.py").read_text(
        encoding="utf-8"
    )

    assert 'sddl = f"D:P(A;OICI;FA;;;' in workspace_source
    assert "_CORE_PROBE_SLOT_ACTIVE" in probes_source
    assert "_CORE_PROBE_SLOT_LOCK" in probes_source
    for document in (readme, architecture):
        document_folded = document.casefold()
        assert "created with a protected, inheritable current-user dacl" in document_folded
        assert "pinned" in document_folded
        assert "reparse" in document_folded
        assert "identity" in document_folded
        assert "same interpreter/process" in document_folded
        assert not re.search(
            r"(?:checks?|validates?|revalidates?).{0,100}d?acl.{0,100}"
            r"before and after (?:each|every) phase",
            document_folded,
        )
        assert not re.search(
            r"d?acl (?:is|are) (?:checked|validated|revalidated)"
            r".{0,60}(?:each|every) phase",
            document_folded,
        )


def test_contributing_documents_doctor_test_and_security_contracts() -> None:
    contributing = read_document("CONTRIBUTING.md")
    contributing_folded = contributing.casefold()

    required_phrases = (
        "stable doctor JSON",
        "redaction",
        "deadlines",
        "process cleanup",
        "missing tools",
        "optional semantics",
        "validate-packages.cjs typescript",
        "no live provider calls in automated tests",
        "fake worker",
        "fake provider",
        "fake process boundary",
        "selected root is hostile",
        "raw outputs, raw errors, secrets, or absolute paths",
        "Windows and POSIX",
    )
    for phrase in required_phrases:
        assert phrase.casefold() in contributing_folded


def test_architecture_documents_doctor_and_deep_probe_boundary() -> None:
    architecture = read_document("ARCHITECTURE.md")
    lines = set(architecture.splitlines())
    architecture_folded = architecture.casefold()

    assert "### Doctor and deep-probe boundary" in lines
    required_phrases = (
        "fast checks are read-only",
        "external private temporary workspace",
        "native process containment",
        "cleanup coordination",
        "guarded distribution-record import manifest",
        "static no-exec",
        "synthetic content only",
        "isolated bounded worker",
        "optional states do not block core",
        "no repository data or model context",
        "same-user process namespace",
        "best effort",
        "bounded parse, schema, and output",
    )
    for phrase in required_phrases:
        assert phrase.casefold() in architecture_folded


def test_markdown_link_scanner_handles_supported_forms_and_fences() -> None:
    markdown = "\n".join(
        (
            "````python",
            "[ignored](missing.md)",
            "```",
            "````",
            "~~~",
            "![also ignored](missing.png)",
            "~~~",
            "[simple](README.md)",
            "[](empty.md)",
            "[outer [inner]](nested.md)",
            "![image](image.png)",
            "[balanced](docs/a(b).md)",
            r"[escaped](docs/a\(b\).md)",
            '[angle](<docs/a b.md> "Title")',
            "[query](README.md?download=1#usage)",
            "[parenthesized title](README.md (Root document))",
            "[guide]: CONTRIBUTING.md 'Contributor guide'",
        )
    )

    assert list(scan_markdown_links(markdown)) == [
        (8, "README.md"),
        (9, "empty.md"),
        (10, "nested.md"),
        (11, "image.png"),
        (12, "docs/a(b).md"),
        (13, r"docs/a\(b\).md"),
        (14, "docs/a b.md"),
        (15, "README.md?download=1#usage"),
        (16, "README.md"),
        (17, "CONTRIBUTING.md"),
    ]


def test_markdown_link_scanner_ignores_code_comments_and_quoted_fences() -> None:
    markdown = "\n".join(
        (
            "`[inline](missing.md)` [first](README.md)",
            "``code ` [long span](missing.md)`` [second](CONTRIBUTING.md)",
            "    [indented](missing.md)",
            "\t[tab indented](missing.md)",
            "<!-- [single comment](missing.md) --> [third](ARCHITECTURE.md)",
            "<!--",
            "[multiline comment](missing.md)",
            "--> [fourth](RELEASING.md)",
            "> ```python",
            "> [quoted fence](missing.md)",
            "> ```",
            "> > ~~~~",
            "> > [nested quoted fence](missing.md)",
            "> > ~~~~",
            "> [fifth](README.md)",
        )
    )

    assert list(scan_markdown_links(markdown)) == [
        (1, "README.md"),
        (2, "CONTRIBUTING.md"),
        (5, "ARCHITECTURE.md"),
        (8, "RELEASING.md"),
        (15, "README.md"),
    ]


def test_markdown_link_scanner_rejects_malformed_single_line_forms() -> None:
    malformed = (
        "[missing close](README.md",
        "[unterminated angle](<README.md)",
        "[unsupported title](README.md title)",
        '[unterminated title](README.md "title)',
        "[trailing title content](README.md 'title' trailing)",
        "[empty]()",
        "[empty reference]:",
    )

    for markdown in malformed:
        with pytest.raises(ValueError, match=r"line 1:"):
            list(scan_markdown_links(markdown))


def test_markdown_link_scanner_reports_multiline_forms_as_unsupported() -> None:
    for markdown in ("[link](\nREADME.md)", "[reference]:\nREADME.md"):
        with pytest.raises(ValueError, match="multiline Markdown links are unsupported"):
            list(scan_markdown_links(markdown))


def test_link_target_diagnostic_normalizes_before_security_checks() -> None:
    document_path = ROOT / "README.md"
    unsafe_targets = (
        ("C:outside.md", "Windows drive target is not repository-local"),
        ("C:/outside.md", "Windows drive target is not repository-local"),
        (r"C:\outside.md", "Windows drive target is not repository-local"),
        ("%43%3Aoutside.md", "Windows drive target is not repository-local"),
        ("%43%3A%2Foutside.md", "Windows drive target is not repository-local"),
        ("//server/share.md", "UNC or protocol-relative target is not repository-local"),
        (r"\\\\server\share.md", "UNC or protocol-relative target is not repository-local"),
        ("%2F%2Fserver%2Fshare.md", "UNC or protocol-relative target is not repository-local"),
        ("%5C%5Cserver%5Cshare.md", "UNC or protocol-relative target is not repository-local"),
        ("../outside.md", "target escapes repository"),
        ("%2E%2E%2Foutside.md", "target escapes repository"),
        ("%2e%2e%5coutside.md", "target escapes repository"),
    )

    for target, expected in unsafe_targets:
        assert link_target_diagnostic(document_path, target) == expected


def test_link_target_diagnostic_skips_non_local_targets_and_queries() -> None:
    document_path = ROOT / "README.md"

    for target in (
        "https://example.com/docs",
        "http://example.com/docs",
        "mailto:docs@example.com",
        "ftp://example.com/docs",
        "#usage",
    ):
        assert link_target_diagnostic(document_path, target) is None

    assert link_target_diagnostic(document_path, "README.md?download=1#usage") is None


def test_link_target_diagnostic_classifies_uri_before_percent_decoding() -> None:
    document_path = ROOT / "README.md"

    for target in (
        "https%3A%2F%2Fexample.com%2Fdocs",
        "javascript%3Aalert%281%29",
        "data%3Atext%2Fplain%2Chello",
        "vbscript%3AMsgBox%281%29",
    ):
        assert link_target_diagnostic(document_path, target) == "target does not exist"


def test_link_target_diagnostic_rejects_dangerous_uri_schemes() -> None:
    document_path = ROOT / "README.md"
    dangerous_targets = (
        ("javascript:alert(1)", "javascript"),
        ("JaVaScRiPt:alert(1)", "javascript"),
        ("data:text/html,<script>alert(1)</script>", "data"),
        ("DaTa:text/plain,hello", "data"),
        ("vbscript:MsgBox(1)", "vbscript"),
        ("VbScRiPt:MsgBox(1)", "vbscript"),
    )

    for target, scheme in dangerous_targets:
        assert link_target_diagnostic(document_path, target) == (
            f"unsafe URI scheme is not allowed: {scheme}"
        )


def test_link_target_diagnostic_splits_after_markdown_unescaping() -> None:
    document_path = ROOT / "README.md"

    assert link_target_diagnostic(document_path, r"README.md\#usage") is None
    assert link_target_diagnostic(document_path, r"README.md\?download=1") is None


def test_document_link_diagnostics_reports_unsafe_and_missing_targets() -> None:
    markdown = "\n".join(
        (
            "[safe](README.md)",
            "[external](https://example.com/docs)",
            "[fragment](#usage)",
            "[drive](%43%3Aoutside.md)",
            "[missing](missing-document.md)",
            "[script](JaVaScRiPt:alert(1))",
            "[embedded](data:text/html,unsafe)",
            "[legacy](VBSCRIPT:MsgBox(1))",
        )
    )

    assert document_link_diagnostics(ROOT / "README.md", markdown) == [
        "README.md:4: Windows drive target is not repository-local: "
        "'%43%3Aoutside.md'",
        "README.md:5: target does not exist: 'missing-document.md'",
        "README.md:6: unsafe URI scheme is not allowed: javascript: "
        "'JaVaScRiPt:alert(1)'",
        "README.md:7: unsafe URI scheme is not allowed: data: "
        "'data:text/html,unsafe'",
        "README.md:8: unsafe URI scheme is not allowed: vbscript: "
        "'VBSCRIPT:MsgBox(1)'",
    ]


def test_relative_markdown_links_resolve() -> None:
    failures: list[str] = []

    for document_name in DOCUMENTS:
        document_path = ROOT / document_name
        failures.extend(
            document_link_diagnostics(document_path, read_document(document_name))
        )

    assert not failures, "Broken local Markdown links:\n" + "\n".join(failures)


def test_contributor_guides_have_no_draft_markers() -> None:
    markers = ("T" + "ODO", "T" + "BD", "F" + "IXME")
    failures: list[str] = []

    for document_name in DOCUMENTS[1:]:
        document = read_document(document_name)
        for marker in markers:
            if marker in document:
                failures.append(f"{document_name}: contains draft marker {marker!r}")

    assert not failures, "Contributor guides contain draft markers:\n" + "\n".join(
        failures
    )


def test_architecture_guide_has_pipeline_and_boundaries() -> None:
    architecture = read_document("ARCHITECTURE.md")
    lines = set(architecture.splitlines())

    required_headings = (
        "# Graphite architecture",
        "## System context",
        "## Processing pipeline",
        "## Module map",
        "## Trust boundaries",
        "## Artifacts and state",
        "## Failure behavior",
        "## Extension points and invariants",
    )

    for heading in required_headings:
        assert heading in lines

    boundary_labels = (
        "**Repository input.**",
        "**Process boundary.**",
        "**Artifact and browser boundary.**",
        "**Model and network boundary.**",
    )

    for label in boundary_labels:
        assert label in lines

    architecture_lower = architecture.lower()
    assert "repository input" in architecture_lower
    assert "model provider" in architecture_lower


def test_overlay_boundary_is_documented_as_non_authoritative_and_isolated() -> None:
    readme = read_document("README.md")
    architecture = read_document("ARCHITECTURE.md")
    combined = f"{readme}\n{architecture}".casefold()

    required = (
        "graphite overlay build",
        "provider-lifecycle",
        "model identity",
        "routing-policy digest",
        "canonical bundle fingerprint",
        "content-addressed",
        "manifest-last",
        "failure category",
        "non-authoritative",
        "independently stale",
        "reparse",
        "restrictive",
        "canonical readers never load",
    )
    for phrase in required:
        assert phrase in combined

    assert "query`, `context`, `impact`, validation, routing, watch, and daemon do not read overlays" in readme
    assert "raw provider diagnostics" in combined
    assert "never argv or a repository file" in readme


def test_provider_lifecycle_operator_and_v5_recovery_are_documented() -> None:
    combined = re.sub(
        r"\s+",
        " ",
        f"{read_document('README.md')}\n{read_document('ARCHITECTURE.md')}",
    ).casefold()
    for phrase in (
        "graphite lifecycle list",
        "graphite lifecycle status",
        "graphite lifecycle history",
        "lifecycle policy prepare",
        "lifecycle verification prepare",
        "verification_required",
        "never directly to `active`",
        "lazy identity check",
        "cannot activate a provider",
        "schema-v4 to schema-v5",
        "events-schema-v4.sqlite3",
        "pragma foreign_key_check",
        "tested forward fix",
        "one-step",
        "capacity_unavailable",
    ):
        assert phrase in combined, phrase


def test_release_guide_has_gates_and_version_sources() -> None:
    releasing = read_document("RELEASING.md")
    lines = set(releasing.splitlines())

    required_headings = (
        "# Releasing Graphite",
        "## Current release model",
        "## Preconditions",
        "## Prepare the version",
        "## Verification gates",
        "## Build and inspect artifacts",
        "## Tag and publish",
        # Retention is a REQUIRED section, not an optional appendix: rollback is
        # "reinstall the last known-good wheel", which only works for a wheel
        # somebody kept. Building into a scratch directory passes every gate in
        # this guide and still leaves nothing to roll back to.
        "## Retention and rollback",
        "## Verify and recover",
    )

    for heading in required_headings:
        assert heading in lines

    releasing_lower = releasing.lower()
    assert "pyproject.toml" in releasing_lower
    assert "src/graphite/__init__.py" in releasing_lower
    assert "model" in releasing_lower
    assert "--no-isolation" in releasing
    assert "--no-index" in releasing
    assert "python -m pip check" in releasing
    assert "git diff --cached" in releasing
    assert "git status --short" in releasing
    assert "sha256" in releasing_lower
    assert "--llm none" in releasing
    assert "never recreate or move a public tag" in releasing_lower
    assert "never reuse a released version" in releasing_lower
    assert "sys.argv[1]" in releasing
    assert "normalized forward slashes" in releasing_lower
    assert "shell metacharacters" in releasing_lower


def test_release_guide_names_the_real_version_source() -> None:
    """The assertions above check that words APPEAR; this one checks the
    instruction is right.

    `"pyproject.toml" in releasing` survived the guide going stale: it told the
    operator to set `[project].version`, a field that no longer exists, and every
    substring assertion still passed. Following it would abort the next build --
    Hatchling refuses a field declared both statically and dynamically -- so the
    failure would land on whoever next tried to cut a release, with the doc
    tests green the whole way.

    Pinned against the packaging config itself rather than against a literal, so
    the two cannot drift apart: whatever `pyproject.toml` actually does is what
    the guide has to describe.
    """
    import tomllib

    releasing = read_document("RELEASING.md")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "version" in pyproject["project"].get("dynamic", []), (
        "this test encodes a dynamic version; if that changed deliberately, "
        "update the guide and this test together"
    )

    assert "dynamic" in releasing, "the guide must say the version is declared dynamic"
    assert "[tool.hatch.version]" in releasing, (
        "the guide must name where the build reads the version from"
    )
    assert "src/graphite/__init__.py" in releasing, (
        "the guide must name the single authoritative version source"
    )

    # The field may be NAMED -- forbidding it is useful -- but never instructed.
    # Checking for a prohibition in the same sentence rather than matching exact
    # wording, so rewording the guide does not fail this for the wrong reason.
    prohibitions = ("not", "never", "refus", "abort", "must not", "no ")
    offenders = [
        line.strip()
        for line in releasing.splitlines()
        if "[project].version" in line
        and not any(word in line.lower() for word in prohibitions)
    ]
    assert not offenders, (
        "RELEASING.md mentions `[project].version` without forbidding it; with a "
        f"dynamic version that field makes the build abort: {offenders}"
    )


def machine_local_path_offences(root: Path = ROOT, home: Path | None = None) -> tuple[str, ...]:
    """Report shipped-doc lines that name THIS checkout or THIS user's home.

    Derived from `root`/`home` rather than matched against a literal, so this is
    not a check for one contributor's drive letter: it fails on any machine
    whose documents name their own location, which is the property that
    actually breaks for the next reader.

    Absolute paths in general stay legal, deliberately --
    `test_validator_snippets_require_shell_specific_absolute_paths` REQUIRES
    them, and a placeholder like `/opt/tools/validate` names nobody's machine.
    Only self-reference is the defect.
    """
    home_dir = Path.home() if home is None else home
    needles: set[str] = set()
    # `root.parent` is not decoration -- it is the form that actually shipped.
    # This check derived from `root` alone, so it caught `<parent>/graphite` and
    # was blind to `<parent>`, which is exactly what the README used as its
    # example path in 22 places and what the wheel METADATA therefore published.
    # It passed the entire time. A check scoped one directory too narrow reads
    # as coverage and is not.
    for base in (root, root.parent, home_dir):
        needles.update({str(base), base.as_posix()})
        # MSYS/Git-Bash renders `F:/x` as `/f/x`, and a doc written in a Git Bash
        # shell says it that way. Found by reading the very lines this check was
        # about to fix: it caught two forms on one README and missed a third on
        # the next line down. Derived, not listed, so it stays true per machine.
        drive, _, tail = base.as_posix().partition("/")
        if drive.endswith(":"):
            needles.add(f"/{drive[:-1].lower()}/{tail}")
    offences: list[str] = []
    for name in DOCUMENTS:
        path = root / name
        if not path.exists():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for needle in sorted(needles):
                if needle and needle in line:
                    offences.append(f"{name}:{lineno} embeds {needle!r}")
                    break
    return tuple(offences)


def test_shipped_docs_never_name_the_checkout_they_ship_from() -> None:
    """A document that names where this clone happens to live is broken for everyone else.

    `README.md` shipped a `pip install -e <this checkout>` as its ONLY
    install instruction -- correct on exactly one computer -- and `README.md` is
    also the packaging `readme`, so it is the front page wherever this project
    is distributed.

    Every existing check in this module read that same line and passed it. They
    assert required phrases, section ordering, credential-example safety and
    that each link target exists on disk, and a developer's own path violates
    none of those. The line was not missed by the checks so much as invisible to
    them, which is why the fix is a check and not an edit.
    """
    assert machine_local_path_offences() == ()


def test_machine_local_path_check_is_not_vacuous(tmp_path: Path) -> None:
    """The check must fire on a planted offence and stay quiet on a placeholder.

    Without this, a scanner that silently examined nothing -- a renamed
    document, an unreadable path, an empty `DOCUMENTS` -- would report a clean
    repository forever, which is the failure mode this whole module exists to
    prevent.
    """
    home = tmp_path / "home"
    home.mkdir()
    drive, _, tail = tmp_path.as_posix().partition("/")
    msys = f"/{drive[:-1].lower()}/{tail}" if drive.endswith(":") else tmp_path.as_posix()
    (tmp_path / "README.md").write_text(
        f"pip install -e {tmp_path.as_posix()}\n"
        f"cache lives in {home}\n"
        f"cp {msys}/skill/SKILL.md ~/skills/\n"
        f"graphite daemon {tmp_path.parent.as_posix()}\n"
        "graphite init /opt/tools/example\n",
        encoding="utf-8",
    )
    offences = machine_local_path_offences(root=tmp_path, home=home)

    # Line 3 is the MSYS spelling of line 1's path, and is the form that slipped
    # past the first version of this check one line below the offence it caught.
    #
    # Line 4 names the PARENT and not the checkout, which is the form that
    # actually shipped: 22 README examples and the wheel METADATA carried it
    # while this check derived from `root` alone and passed. Planting it here is
    # what stops the widened needle being decoration -- the check was never
    # broken, it was scoped one directory too narrow, and nothing said so.
    assert len(offences) == 4, offences
    for expected in ("README.md:1", "README.md:2", "README.md:3", "README.md:4"):
        assert any(expected in offence for offence in offences), (expected, offences)
    # Line 5 is the placeholder `/opt/tools/example`, which names nobody's
    # machine and must stay legal -- absolute paths are REQUIRED elsewhere in
    # this module. Its line number moved when the parent-form offence was
    # inserted above; a positional assertion that silently follows the wrong
    # line is the same false-pass this whole test exists to prevent.
    assert not any("README.md:5" in offence for offence in offences)


def test_the_release_procedure_names_the_artifacts_the_build_actually_produces() -> None:
    """A release runbook that names the wrong file is a STOP condition, not a typo.

    `RELEASING.md` instructs the maintainer to "Stop for extra, missing, or
    mismatched artifacts". So when the distribution was renamed to
    `graphite-code`, the runbook kept naming `graphite-VERSION-py3-none-any.whl`
    and the next release would have halted at that step -- on a doc line, with
    the build itself perfectly correct.

    Nothing caught it because nothing was looking: the rename touched
    `pyproject.toml`, `cli.py` and a test pinning the constant, and the runbook
    is prose. Measured against a real build, the artifacts are
    `graphite_code-0.2.1-py3-none-any.whl` and `graphite_code-0.2.1.tar.gz` --
    the DISTRIBUTION name, normalised to underscores, which is neither the
    import package name nor the string in `pyproject.toml` verbatim.
    """
    import tomllib

    root = Path(__file__).resolve().parents[1]
    distribution = tomllib.loads(
        (root / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["name"]
    # PEP 427: every run of non-alphanumerics becomes a single underscore.
    expected = re.sub(r"[-_.]+", "_", distribution)

    releasing = (root / "RELEASING.md").read_text(encoding="utf-8")

    assert f"{expected}-VERSION-py3-none-any.whl" in releasing, (
        f"RELEASING.md does not name the wheel this project builds "
        f"({expected}-VERSION-py3-none-any.whl); a release would stop on the "
        "mismatched-artifact check"
    )
    assert f"{expected}-VERSION.tar.gz" in releasing, (
        f"RELEASING.md does not name the sdist this project builds "
        f"({expected}-VERSION.tar.gz)"
    )


def test_governance_surfaces_exist_and_point_at_each_other() -> None:
    """SECURITY.md, CODEOWNERS, issue templates, dependabot and an author: the
    surfaces a stranger checks before trusting a tool that reads their code."""
    root = Path(__file__).resolve().parents[1]
    security = (root / "SECURITY.md").read_text(encoding="utf-8")
    assert "Private vulnerability reporting" in security
    assert "1.x" in security
    assert (root / ".github" / "CODEOWNERS").read_text(encoding="utf-8").strip().startswith("* @")
    templates = root / ".github" / "ISSUE_TEMPLATE"
    assert (templates / "bug_report.yml").is_file()
    assert (templates / "feature_request.yml").is_file()
    assert "SECURITY.md" in (templates / "config.yml").read_text(encoding="utf-8")
    dependabot = (root / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert '"github-actions"' in dependabot and '"pip"' in dependabot
    import tomllib

    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["authors"] and project["authors"][0]["name"], project.get("authors")


def test_security_policy_names_every_scanner_ci_requires() -> None:
    """SECURITY.md's scanner list went stale once: pip-audit joined the CI gate
    (aramid 0.10.0, run 33807490089) and the policy kept saying no dependency
    audit ran, until f1edda2. Every label the CI `security` job requires in a
    gate's `tools_ran` must be named in the list that opens the policy's "What
    is checked on every push" section -- not merely somewhere further down."""
    import ast

    ci = read_document(".github/workflows/ci.yml")
    required: set[str] = set()
    for gate in ("Pre-commit gate", "Pre-push gate"):
        start = ci.index(f"- name: {gate}")
        end = ci.find("- name:", start + 1)
        step = ci[start : end if end != -1 else len(ci)]
        need = re.search(r"^\s*need = (\{[^}]*\})", step, re.MULTILINE)
        # A parser that finds nothing would make every policy pass.
        assert need, f"the CI {gate} step no longer declares `need = {{...}}`"
        labels = ast.literal_eval(need.group(1))
        assert labels, f"the CI {gate} step requires no scanner"
        required |= labels

    policy = read_document("SECURITY.md")
    section = policy.split("## What is checked on every push", 1)[1]
    opening_list = re.split(r"^#{2,3} ", section, maxsplit=1, flags=re.MULTILINE)[0]
    opening_list = opening_list.casefold()
    missing = sorted(
        label
        for label in required
        if not re.search(rf"(?<![\w-]){re.escape(label)}(?![\w-])", opening_list)
    )
    assert not missing, (
        f"CI requires {missing} to run, but SECURITY.md's 'What is checked on "
        "every push' list does not name them"
    )


def test_the_gate_reports_artifact_uploads_no_dot_path() -> None:
    """The `aramid-gate-reports` artifact carries the tests slot's log, the one
    record that names a failing test. It was taken from `.aramid/logs/` with
    `include-hidden-files: true`, a flag that covers every path of the step, so
    a broader pattern added there later would publish other dot files with it
    (aramid 4720a1de). The log is copied into a plain folder first."""
    ci = read_document(".github/workflows/ci.yml")
    at = ci.index("name: aramid-gate-reports")
    step = ci[ci.rindex("- uses: actions/upload-artifact", 0, at) : ci.index("\n\n", at)]
    listed = re.search(r"^(\s*)path: \|\n((?:\1  .*\n?)+)", step, re.MULTILINE)
    # A parser that finds nothing would pass every rule below.
    assert listed, "the aramid-gate-reports step no longer lists its paths"
    paths = [line.strip() for line in listed.group(2).splitlines() if line.strip()]

    assert "include-hidden-files" not in step
    dotted = [p for p in paths if p.startswith(".") or "/." in p]
    assert not dotted, f"the gate reports upload names dot paths: {dotted}"
    assert "gate-logs/python*.log" in paths, paths
    assert re.search(r"^\s*retention-days: \d+$", step, re.MULTILINE), "the gate reports keep no short retention"
    stage = ci[ci.index("- name: Stage the tests slot's log") : at]
    assert ".aramid/logs/python*.log" in stage and "gate-logs/" in stage, stage


def test_benchmarks_table_has_no_placeholders_and_backs_the_declared_size() -> None:
    """`capabilities` declares supported_repo_files on the strength of a row in
    docs/benchmarks.md; a row with an angle-bracket placeholder is not a
    measurement."""
    import json
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    text = (root / "docs" / "benchmarks.md").read_text(encoding="utf-8")
    rows = [line for line in text.splitlines() if line.startswith("| 20")]
    assert rows, "no dated rows"
    assert not any("<" in row for row in rows), rows
    declared = json.loads(
        subprocess.run([sys.executable, "-P", "-m", "graphite", "capabilities", "--json"], capture_output=True, text=True, check=True, cwd=root).stdout
    )["limits"]
    assert declared["supported_repo_files"] == 7000
    assert "docs/benchmarks.md" in declared["supported_repo_files_basis"]
    # The declaration is derived from measured rows, and the page must say
    # which ones: the densest real repository and the synthetic corpus.
    assert "Django" in text and "7 400" in text and "18 000" in text
    assert any("django/django" in row for row in rows), "no real-repository row"

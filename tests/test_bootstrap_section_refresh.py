"""`bootstrap` replaces an AGENTS.md section an earlier graphite wrote (#205).

`ensure_agents` appended its section only when the heading was absent, so a
repository bootstrapped by an older version kept the old text for good, ten
`python -m graphite` commands included, while `bootstrap` printed
`already current`. Fixing the generator in 1.10.0 did not fix what it had
already written.

The rule: a section that is exactly a text an earlier version wrote is
replaced. Anything else under the heading is somebody's edit and is left alone.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from graphite import bootstrap
from graphite.bootstrap import GRAPHITE_AGENTS_SECTION, bootstrap_project, ensure_agents
from graphite.cli import main
from graphite.typescript_activation import ActivationOutcome, ActivationResult

#: What 0.2.0 to 1.9.4 wrote: today's text before `-P` went in (a2205ec).
SHIPPED_UNTIL_1_9_4 = GRAPHITE_AGENTS_SECTION.replace("python -P -m graphite", "python -m graphite")
#: What a development checkout wrote from cbeb92e until a75eef2 reworded one
#: sentence. Never in a tagged release, but it is what graphite's own
#: AGENTS.md held until this change.
DEVELOPMENT_CHECKOUT = SHIPPED_UNTIL_1_9_4.replace(
    "(importable from any repository). Canonical graph commands run locally, never read provider"
    " credentials, and never use LLM or network inference; model output belongs only in an explicit"
    " non-authoritative overlay.",
    "(importable from any repository), runs locally by default, and should not use LLM or network"
    " calls unless explicitly configured.",
)

EARLIER_TEXTS = [
    pytest.param(SHIPPED_UNTIL_1_9_4, id="shipped-0.2.0-to-1.9.4"),
    pytest.param(DEVELOPMENT_CHECKOUT, id="development-checkout"),
]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


@pytest.mark.parametrize(
    ("text", "digest"),
    [
        pytest.param(SHIPPED_UNTIL_1_9_4, "d2a57fe86a711fa2b25e3b79048f6e0bb32afc760ae833a483e1d48b7cde7513", id="shipped-0.2.0-to-1.9.4"),
        pytest.param(DEVELOPMENT_CHECKOUT, "1020d566b025030b8d83a6f82c2bc0f0f280a7b61496d11e8f424ba00c58a021", id="development-checkout"),
    ],
)
def test_the_fixtures_are_the_texts_in_this_repositorys_history(text: str, digest: str) -> None:
    """The two fixtures are built from today's text, so prove what they are.

    Each digest was read from `git show <commit>:src/graphite/bootstrap.py`
    for every commit that touched the file. A fixture that drifts from the
    text really on disk in older repositories would test nothing.
    """
    assert _sha256(text) == digest


def test_changing_the_section_means_registering_the_text_it_replaces() -> None:
    """The guard for the cause of #205, not for its symptom.

    If this fails, the section text changed. Add the text it replaces to
    `_SUPERSEDED_AGENTS_SECTIONS` first: otherwise every repository that holds
    it keeps it for good, which is the defect this file exists for. Then freeze
    the two fixtures above, which are derived from the text you changed, and
    update the digest here.
    """
    assert _sha256(GRAPHITE_AGENTS_SECTION) == "a9babfb98e179bb4f868f0b18fe2e28e8204969d72d3bb111ed378808f20d5b6"


@pytest.mark.parametrize("earlier", EARLIER_TEXTS)
def test_a_section_an_earlier_version_wrote_is_replaced(tmp_path: Path, earlier: str) -> None:
    before = "# Existing Notes\n\nKeep this line.\n\n"
    after = "\n<!-- another tool's block -->\nKeep this one too.\n"
    path = tmp_path / "AGENTS.md"
    _write(path, before + earlier + after)

    result = ensure_agents(path, "project")

    assert _read(path) == before + GRAPHITE_AGENTS_SECTION + after
    assert result["changed"] is True
    assert result["section_state"] == "superseded"


@pytest.mark.parametrize("earlier", EARLIER_TEXTS)
def test_a_section_at_the_end_of_a_file_with_no_final_newline_is_replaced(tmp_path: Path, earlier: str) -> None:
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n\n" + earlier.rstrip("\n"))

    ensure_agents(path, "project")

    assert _read(path) == "# Notes\n\n" + GRAPHITE_AGENTS_SECTION.rstrip("\n")


@pytest.mark.parametrize("earlier", EARLIER_TEXTS)
def test_a_file_that_begins_with_the_section_is_replaced(tmp_path: Path, earlier: str) -> None:
    """A heading at the very first character is still a heading.

    Every other fixture here puts a title above the section, so a search that
    skipped offset 0 passed them all.
    """
    path = tmp_path / "AGENTS.md"
    _write(path, earlier)

    result = ensure_agents(path, "project")

    assert _read(path) == GRAPHITE_AGENTS_SECTION
    assert result["section_state"] == "superseded"


@pytest.mark.parametrize(
    ("existing", "kept"),
    [
        pytest.param(None, "# project Agent Notes\n\n", id="no-file"),
        pytest.param("", "", id="an-empty-file"),
        pytest.param("# Notes", "# Notes\n\n", id="no-final-newline"),
        pytest.param("# Notes\n", "# Notes\n\n", id="one-final-newline"),
        pytest.param("# Notes\n\n", "# Notes\n\n", id="a-blank-line-already"),
    ],
)
def test_a_new_section_follows_exactly_one_blank_line(tmp_path: Path, existing, kept: str) -> None:
    """The path that appends is older than #205 and had no exact test.

    The tests it had asked only that the heading was somewhere in the file, so
    a section glued to the last line, or pushed down by a second blank line,
    passed them. `ensure_agents` was changed around these lines, so they are
    pinned here.
    """
    path = tmp_path / "AGENTS.md"
    if existing is not None:
        _write(path, existing)

    result = ensure_agents(path, "project")

    assert _read(path) == kept + GRAPHITE_AGENTS_SECTION
    assert result["changed"] is True
    assert result["section_state"] == "absent"


def test_the_second_run_finds_nothing_left_to_replace(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n\n" + SHIPPED_UNTIL_1_9_4)
    ensure_agents(path, "project")
    refreshed = path.read_bytes()

    again = ensure_agents(path, "project")

    assert path.read_bytes() == refreshed
    assert again["changed"] is False
    assert again["section_state"] == "current"


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda text: text.replace("broad file reads", "wide file reads"), id="one-word-changed"),
        pytest.param(lambda text: text.replace("python -m graphite watch . --impact\n", ""), id="one-command-removed"),
        pytest.param(lambda text: text.replace("stale output, rebuild", "stale output,  rebuild"), id="one-space-added"),
    ],
)
def test_a_section_somebody_edited_is_left_alone(tmp_path: Path, edit) -> None:
    """Only an exact earlier text is graphite's to replace."""
    edited = edit(SHIPPED_UNTIL_1_9_4)
    assert edited != SHIPPED_UNTIL_1_9_4, "the edit did not apply, so this arm would test the unedited text"
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n\n" + edited)
    original = path.read_bytes()

    result = ensure_agents(path, "project")

    assert path.read_bytes() == original
    assert result["changed"] is False
    assert result["section_state"] == "unrecognized"


def test_a_line_added_after_the_section_survives_its_replacement(tmp_path: Path) -> None:
    """The boundary from the other side: the section itself is still exact."""
    added = "\nA line the owner added under the section.\n"
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n\n" + SHIPPED_UNTIL_1_9_4 + added)

    ensure_agents(path, "project")

    assert _read(path) == "# Notes\n\n" + GRAPHITE_AGENTS_SECTION + added


def test_an_earlier_copy_is_replaced_even_beside_a_current_one(tmp_path: Path) -> None:
    """A current copy elsewhere in the file must not hide the stale one."""
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n\n" + GRAPHITE_AGENTS_SECTION + "\n" + DEVELOPMENT_CHECKOUT)

    result = ensure_agents(path, "project")

    assert _read(path) == "# Notes\n\n" + GRAPHITE_AGENTS_SECTION + "\n" + GRAPHITE_AGENTS_SECTION
    assert result["section_state"] == "superseded"


def test_two_earlier_copies_in_one_file_are_both_replaced(tmp_path: Path) -> None:
    """Each replacement changes the length of the text before the next one.

    The two earlier texts and today's all differ in length, so a replacement
    made at a stale offset would cut into the text around it.
    """
    between = "\nA paragraph between the two copies.\n\n"
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n\n" + DEVELOPMENT_CHECKOUT + between + SHIPPED_UNTIL_1_9_4 + "\nThe end.\n")

    ensure_agents(path, "project")

    assert _read(path) == "# Notes\n\n" + GRAPHITE_AGENTS_SECTION + between + GRAPHITE_AGENTS_SECTION + "\nThe end.\n"


def test_a_file_with_no_section_still_gets_one(tmp_path: Path) -> None:
    """Control: the path that already worked reports what it found."""
    path = tmp_path / "AGENTS.md"
    _write(path, "# Notes\n")

    result = ensure_agents(path, "project")

    assert _read(path) == "# Notes\n\n" + GRAPHITE_AGENTS_SECTION
    assert result["changed"] is True
    assert result["section_state"] == "absent"


@pytest.mark.parametrize(
    ("text", "state"),
    [
        pytest.param("# Notes\n", "absent", id="absent"),
        pytest.param("# Notes\n\n" + GRAPHITE_AGENTS_SECTION, "current", id="current"),
        pytest.param("# Notes\n\n" + GRAPHITE_AGENTS_SECTION.rstrip("\n"), "current", id="current-no-final-newline"),
        pytest.param("# Notes\n\n" + SHIPPED_UNTIL_1_9_4, "superseded", id="superseded"),
        pytest.param(SHIPPED_UNTIL_1_9_4, "superseded", id="superseded-at-the-first-character"),
        pytest.param("# Notes\r\n\r\n" + SHIPPED_UNTIL_1_9_4.replace("\n", "\r\n"), "superseded", id="superseded-crlf"),
        pytest.param("# Notes\r\n\r\n" + GRAPHITE_AGENTS_SECTION.replace("\n", "\r\n"), "current", id="current-crlf"),
        pytest.param("# Notes\n\n## Automatic Graphite Consult\n\nOur own words.\n", "unrecognized", id="unrecognized"),
    ],
)
def test_the_state_of_a_document_is_named(text: str, state: str) -> None:
    """`doctor` reads the file as bytes, so the state must not depend on line endings."""
    assert bootstrap.agents_section_state(text) == state


def _bootstrap_text(tmp_path: Path, capsys, monkeypatch) -> str:
    monkeypatch.setattr(
        "graphite.cli.activate_typescript",
        lambda request: ActivationResult(ActivationOutcome.GUIDANCE_ONLY, None, "non_interactive"),
    )
    assert main(["bootstrap", str(tmp_path), "--yes", "--no-build", "--no-validate"]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize(
    ("document", "line"),
    [
        pytest.param(None, "  - agents: updated (", id="no-file"),
        pytest.param("# Notes\n\n" + GRAPHITE_AGENTS_SECTION, "  - agents: already current (", id="current"),
        pytest.param("# Notes\n\n" + SHIPPED_UNTIL_1_9_4, "  - agents: refreshed, an earlier version's section replaced (", id="superseded"),
        pytest.param(
            "# Notes\n\n## Automatic Graphite Consult\n\nOur own words.\n",
            "  - agents: left unchanged, its section is not a text graphite wrote (",
            id="unrecognized",
        ),
    ],
)
def test_the_command_says_what_it_did_to_the_section(tmp_path: Path, capsys, monkeypatch, document, line: str) -> None:
    """`already current` over a section it did not recognise was the old answer."""
    if document is not None:
        _write(tmp_path / "AGENTS.md", document)

    output = _bootstrap_text(tmp_path, capsys, monkeypatch)

    assert [row for row in output.splitlines() if row.startswith("  - agents:")] == [f"{line}{tmp_path / 'AGENTS.md'})"]


def test_bootstrap_project_carries_the_state_through(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "# Notes\n\n" + DEVELOPMENT_CHECKOUT)

    result = bootstrap_project(tmp_path).to_dict()

    assert result["agents"]["section_state"] == "superseded"
    assert "python -m graphite" not in _read(tmp_path / "AGENTS.md")

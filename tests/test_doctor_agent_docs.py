"""Doctor check: an agent instruction file that launches graphite by
`python -m` without `-P` (#205).

`agent-hooks` reads hook commands and `managed-docs` compares files with Git.
Nothing read what an instruction file tells an agent to RUN, so an AGENTS.md
section an older `bootstrap` wrote kept ten unprotected launches while doctor
read `ready`.

This check REPORTS; it never rewrites. It reports counts and file names from a
fixed list, never the text it read.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from graphite import agent_settings, doctor
from graphite import init as init_module
from graphite.bootstrap import GRAPHITE_AGENTS_SECTION, bootstrap_project
from graphite.config import Config
from graphite.doctor import run_doctor
from graphite.init import GRAPHITE_DOC, PLATFORMS, ensure_graphite_doc, ensure_platform_file, managed_doc_paths

SHIPPED_UNTIL_1_9_4 = GRAPHITE_AGENTS_SECTION.replace("python -P -m graphite", "python -m graphite")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


# --- the rule, applied to prose -------------------------------------------

@pytest.mark.parametrize(
    ("text", "count"),
    [
        # The form, and the fix for it.
        pytest.param("python -m graphite check .", 1, id="bare"),
        pytest.param("python -P -m graphite check .", 0, id="with-P"),
        # The module boundary, from both sides.
        pytest.param("python -m graphitex build", 0, id="another-package-with-the-same-prefix"),
        pytest.param("python -m graphite.mcp", 1, id="a-submodule-of-the-package"),
        pytest.param("python -m graphite-tools", 0, id="another-distribution"),
        pytest.param("python -m pytest -q", 0, id="another-module"),
        # A flag that reads like hardening and is not.
        pytest.param("python -B -m graphite build .", 1, id="dash-B-is-not-dash-P"),
        pytest.param("python -B -P -m graphite build .", 0, id="dash-P-among-other-flags"),
        # An option that takes its value as the next word.
        pytest.param("python -X utf8 -m graphite build .", 1, id="option-with-a-value"),
        pytest.param("python -X utf8 -P -m graphite build .", 0, id="option-with-a-value-then-P"),
        pytest.param("python -W ignore -m graphite build .", 1, id="warning-option-with-a-value"),
        # Other spellings of the interpreter.
        pytest.param("python3 -m graphite build .", 1, id="python3"),
        pytest.param("py -3 -m graphite build .", 1, id="py-launcher"),
        pytest.param(r"C:\Python314\python.exe -m graphite build .", 1, id="windows-path"),
        pytest.param("/usr/bin/python3 -m graphite build .", 1, id="posix-path"),
        # What graphite's own text calls equivalent: not a module launch.
        pytest.param("graphite check .", 0, id="console-script"),
        # How it is written in a document.
        pytest.param("Use `python -m graphite context` first.", 1, id="inline-code"),
        pytest.param("Run python -m graphite.", 1, id="sentence-end"),
        pytest.param("Run python -m graphite, then read the output.", 1, id="before-a-comma"),
        pytest.param("(python -m graphite check .)", 1, id="in-parentheses"),
        pytest.param("**python -m graphite check .**", 1, id="in-bold"),
        pytest.param("$ python -m graphite check .", 1, id="after-a-prompt"),
        pytest.param("Use `python -m graphite context`; if `python -m graphite check .` is stale, rebuild.", 2, id="two-on-one-line"),
        pytest.param("python -m graphite check .\npython -m graphite impact x\n", 2, id="two-lines"),
        pytest.param("python -m graphite check .\r\npython -P -m graphite impact x\r\n", 1, id="crlf"),
        # Hard-wrapped prose can break a command inside its inline code.
        pytest.param("Before a review, always run `python -m\ngraphite build .` from the root.", 1, id="wrapped-after-dash-m"),
        pytest.param("Before a review, always run `python\n-m graphite build .` from the root.", 1, id="wrapped-after-the-interpreter"),
        pytest.param("Before a review, always run `python -P\n-m graphite build .` from the root.", 0, id="wrapped-with-P"),
        # One command must not be read into the next.
        pytest.param("Run `python tool.py`, then `python -P -m graphite build .`.", 0, id="a-script-then-a-safe-launch"),
        pytest.param("Run `python tool.py`, then `python -m graphite build .`.", 1, id="a-script-then-a-bare-launch"),
        pytest.param("python -P tool.py -m graphite", 0, id="dash-m-is-the-scripts-own-argument"),
        # The text ends before the command does: nothing to count, and nothing
        # to read past the last word.
        pytest.param("Run it with python", 0, id="the-interpreter-is-the-last-word"),
        pytest.param("Run it with python -B", 0, id="an-option-is-the-last-word"),
        pytest.param("Run it with python -X", 0, id="an-option-that-takes-a-value-is-the-last-word"),
        pytest.param("Run it with python -X utf8", 0, id="an-option-and-its-value-are-the-last-words"),
        pytest.param("Run it with python -m", 0, id="dash-m-is-the-last-word"),
        # Not a launch at all.
        pytest.param("The python package graphite is installed with -m in mind.", 0, id="the-words-apart"),
        pytest.param("python -m", 0, id="no-module-named"),
        pytest.param("", 0, id="empty"),
    ],
)
def test_unprotected_launches_are_counted(text: str, count: int) -> None:
    assert agent_settings.count_unprotected_module_launches(text) == count


def test_the_section_older_versions_wrote_holds_ten(tmp_path: Path) -> None:
    """The real text, not a line written for the test."""
    assert agent_settings.count_unprotected_module_launches(SHIPPED_UNTIL_1_9_4) == 10
    assert agent_settings.count_unprotected_module_launches(GRAPHITE_AGENTS_SECTION) == 0


# --- which files are read ---------------------------------------------------

def test_the_files_read_are_the_instruction_files_graphite_knows() -> None:
    paths = {path.as_posix() for path in init_module.agent_doc_paths()}

    assert paths == {"GRAPHITE.md"} | {rel for spec in PLATFORMS.values() for rel in spec.files}
    assert "AGENTS.md" in paths and "CLAUDE.md" in paths
    # Launch CONFIG is other checks' business: it is JSON, and `init` rewrites it.
    assert not paths & {".mcp.json", ".vscode/tasks.json", ".claude/settings.json"}


def test_every_instruction_file_is_also_a_managed_file() -> None:
    assert set(init_module.agent_doc_paths()) < set(managed_doc_paths())


# --- the check --------------------------------------------------------------

def test_no_instruction_file_is_not_a_finding(tmp_path: Path) -> None:
    check = doctor.check_agent_docs(tmp_path)

    assert check.status == "optional"
    assert check.details == {
        "watched": (),
        "unreadable": (),
        "unprotected_launches": 0,
        "findings": (),
        "bootstrap_section": "absent",
    }
    assert check.remediation == ()


def test_clean_instruction_files_are_ready(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "# Notes\n\nRun `python -P -m graphite check .` first.\n")
    _write(tmp_path / "CLAUDE.md", "# Notes\n\nNothing about launching.\n")

    check = doctor.check_agent_docs(tmp_path)

    assert check.status == "ready"
    assert check.details == {
        "watched": ("AGENTS.md", "CLAUDE.md"),
        "unreadable": (),
        "unprotected_launches": 0,
        "findings": (),
        "bootstrap_section": "absent",
    }
    assert check.remediation == ()


def test_what_graphite_writes_today_is_ready(tmp_path: Path) -> None:
    """The detector must not cry wolf over the generator's own output.

    Every managed text is written the way `init` and `bootstrap` write it, so a
    template that gains an unprotected launch fails here.
    """
    bootstrap_project(tmp_path)
    ensure_graphite_doc(tmp_path / "GRAPHITE.md")
    for spec in PLATFORMS.values():
        for rel in spec.files:
            ensure_platform_file(tmp_path / rel, spec=spec)

    check = doctor.check_agent_docs(tmp_path)

    assert check.status == "ready", check.details
    assert check.details["watched"] == tuple(path.as_posix() for path in init_module.agent_doc_paths())
    assert check.details["bootstrap_section"] == "current"
    assert "python -P -m graphite" in GRAPHITE_DOC  # so the scan above read launches, not their absence


def test_the_section_an_older_bootstrap_wrote_is_reported(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "# Notes\n\n" + SHIPPED_UNTIL_1_9_4)

    check = doctor.check_agent_docs(tmp_path)

    assert check.status == "degraded"
    assert check.details["unprotected_launches"] == 10
    assert check.details["findings"] == ({"file": "AGENTS.md", "launches": 10},)
    assert check.details["bootstrap_section"] == "superseded"
    assert any("graphite bootstrap" in step for step in check.remediation)


def test_a_launch_somebody_else_wrote_is_reported_without_the_bootstrap_advice(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "# Notes\n\nRun `python -P -m graphite check .` first.\n")
    _write(tmp_path / ".github" / "copilot-instructions.md", "Always run python -m graphite build . before a review.\n")

    check = doctor.check_agent_docs(tmp_path)

    assert check.status == "degraded"
    assert check.details["findings"] == ({"file": ".github/copilot-instructions.md", "launches": 1},)
    assert check.details["unprotected_launches"] == 1
    assert check.details["bootstrap_section"] == "absent"
    assert check.remediation
    assert not any("graphite bootstrap" in step for step in check.remediation)


def test_findings_are_counted_per_file_and_in_total(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "python -m graphite check .\npython -m graphite impact x\n")
    _write(tmp_path / "GEMINI.md", "python -m graphite build .\n")
    _write(tmp_path / "CLAUDE.md", "python -P -m graphite build .\n")

    check = doctor.check_agent_docs(tmp_path)

    assert check.details["findings"] == ({"file": "AGENTS.md", "launches": 2}, {"file": "GEMINI.md", "launches": 1})
    assert check.details["unprotected_launches"] == 3
    assert "3 launch(es)" in check.summary and "2 agent instruction file(s)" in check.summary


def test_a_file_outside_the_list_is_not_read(tmp_path: Path) -> None:
    """A README is for people; it is not what an agent is told to follow."""
    _write(tmp_path / "AGENTS.md", "# Notes\n")
    _write(tmp_path / "README.md", "python -m graphite build .\n")
    _write(tmp_path / "docs" / "AGENTS.md", "python -m graphite build .\n")

    assert doctor.check_agent_docs(tmp_path).status == "ready"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"\xff\xfe not utf-8 \xff", id="not-utf-8"),
        pytest.param(b"x" * (1024 * 1024 + 1), id="over-the-size-limit"),
    ],
)
def test_a_file_that_cannot_be_read_is_not_reported_clean(tmp_path: Path, content: bytes) -> None:
    """Unreadable is not clean: an absent finding must not pass for a verified one."""
    (tmp_path / "AGENTS.md").write_bytes(content)
    _write(tmp_path / "CLAUDE.md", "python -P -m graphite build .\n")

    check = doctor.check_agent_docs(tmp_path)

    assert check.status == "degraded"
    assert check.details["unreadable"] == ("AGENTS.md",)
    assert check.details["watched"] == ("AGENTS.md", "CLAUDE.md")
    assert check.details["bootstrap_section"] == "unreadable"
    assert check.details["unprotected_launches"] == 0
    assert any("details.unreadable" in step for step in check.remediation)


def test_a_file_exactly_at_the_size_limit_is_read(tmp_path: Path) -> None:
    line = b"python -m graphite build .\n"
    (tmp_path / "AGENTS.md").write_bytes(line + b" " * (1024 * 1024 - len(line)))

    check = doctor.check_agent_docs(tmp_path)

    assert check.details["unreadable"] == ()
    assert check.details["unprotected_launches"] == 1


def test_a_directory_of_that_name_is_not_a_file(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").mkdir()

    assert doctor.check_agent_docs(tmp_path).status == "optional"


def test_details_carry_no_path_and_no_text(tmp_path: Path) -> None:
    marker = "a-phrase-only-this-file-holds"
    _write(tmp_path / "AGENTS.md", f"{marker}\npython -m graphite build .\n")

    check = doctor.check_agent_docs(tmp_path)
    everything = repr(check.details) + check.summary + " ".join(check.remediation)

    assert check.status == "degraded"
    assert str(tmp_path) not in everything
    assert marker not in everything


def test_doctor_runs_the_check(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "python -m graphite build .\n")

    report = run_doctor(tmp_path, Config(), daemon_base=tmp_path)

    found = [c for c in report["checks"] if c["code"] == "agent-docs"]
    assert len(found) == 1 and found[0]["status"] == "degraded", found
    assert found[0]["label"] == "Agent docs"

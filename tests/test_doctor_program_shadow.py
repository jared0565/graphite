"""Doctor check: a file at the repository root named like a program graphite's
generated config launches by bare name (channel round 338).

`.mcp.json`, the agent hooks and the VS Code task all name `python` bare. They
are tracked files that must work on every machine, so they cannot carry an
absolute interpreter path. `-P` covers which MODULE runs, not which PROGRAM:
cmd.exe looks in the working directory before PATH unless
`NoDefaultCurrentDirectoryInExePath` is set, so a `python.cmd` at the repo root
runs in the interpreter's place.

This check REPORTS; it never deletes. It reads names only, never contents.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from graphite.doctor import check_program_shadow, run_doctor
from graphite.config import Config


def _repo(tmp_path: Path, *, onboarded: bool = True) -> Path:
    if onboarded:
        (tmp_path / "GRAPHITE.md").write_text("x", encoding="utf-8")
    return tmp_path


def test_un_onboarded_repo_is_not_a_finding(tmp_path: Path) -> None:
    """graphite wrote no launch config there, so nothing of its own is exposed."""
    root = _repo(tmp_path, onboarded=False)
    (root / "python.cmd").write_text("@echo x", encoding="utf-8")

    assert check_program_shadow(root).status == "optional"


def test_a_clean_root_is_ready(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "python_notes.md").write_text("x", encoding="utf-8")
    (root / "pythonx.cmd").write_text("x", encoding="utf-8")
    (root / "python.txt").write_text("x", encoding="utf-8")
    (root / "python").write_text("x", encoding="utf-8")  # no extension: not what cmd.exe runs

    check = check_program_shadow(root)

    assert check.status == "ready"
    assert check.details == {"onboarded": True, "shadowing_files": ()}


@pytest.mark.parametrize(
    "name",
    ["python.cmd", "python.exe", "python.bat", "python.com", "PYTHON.CMD", "graphite.cmd", "graphite-mcp.exe"],
)
def test_a_program_named_file_at_the_root_is_reported(tmp_path: Path, name: str) -> None:
    root = _repo(tmp_path)
    (root / name).write_text("@echo x", encoding="utf-8")

    check = check_program_shadow(root)

    assert check.status == "degraded"
    assert check.details["shadowing_files"] == (name.lower(),)
    assert check.remediation


def test_a_directory_of_that_name_is_not_a_program(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "python.cmd").mkdir()

    assert check_program_shadow(root).status == "ready"


def test_only_the_root_is_read(tmp_path: Path) -> None:
    """The generated launches run with the repository root as the working directory."""
    root = _repo(tmp_path)
    (root / "tools").mkdir()
    (root / "tools" / "python.cmd").write_text("@echo x", encoding="utf-8")

    assert check_program_shadow(root).status == "ready"


def test_details_carry_no_path(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "python.bat").write_text("x", encoding="utf-8")
    (root / "python.cmd").write_text("x", encoding="utf-8")

    check = check_program_shadow(root)

    assert check.details["shadowing_files"] == ("python.bat", "python.cmd")
    assert str(tmp_path) not in repr(check.details) + check.summary + " ".join(check.remediation)


def test_doctor_runs_the_check(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "python.cmd").write_text("@echo x", encoding="utf-8")

    report = run_doctor(root, Config(), daemon_base=root)

    found = [c for c in report["checks"] if c["code"] == "program-shadow"]
    assert len(found) == 1 and found[0]["status"] == "degraded", found

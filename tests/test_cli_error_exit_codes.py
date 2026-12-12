"""Error paths of the CLI must exit with exactly 1, not merely with "not 0".

aramid mutation row 01a02ebb (`return 1 -> 2` in `cli.py`) spans every `return 1`
in the file. A hand run of each one on 2026-12-12 found these error paths
survived the whole suite: their tests, where they had any, never pinned the
code. An exit code is an interface: scripts branch on 1 ("the thing failed")
against 2 ("you called it wrong"), and `channel` documents exactly that split.
The routing and lifecycle paths of the same row are pinned in
`test_routing_cli.py`, next to the fakes they need.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from graphite.cli import main


def _git(root: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", "-C", str(root), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture
def empty_channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A channel `require_channel` accepts, holding no rounds."""
    monkeypatch.setenv("GRAPHITE_PROJECTS_ROOT", str(tmp_path))
    root = tmp_path / ".agent-channel"
    (root / "rounds").mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(root))
    (root / "PROTOCOL.md").write_text("# Protocol\n", encoding="utf-8")
    return root


def test_validate_of_a_graph_that_is_not_json_exits_1(tmp_path: Path, capsys) -> None:
    graph = tmp_path / "graph.json"
    graph.write_text("{ not json", encoding="utf-8")

    assert main(["validate", "--graph-json", str(graph)]) == 1
    assert "invalid graph json" in capsys.readouterr().err


def test_daemon_status_with_no_status_file_exits_1(tmp_path: Path, capsys) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    assert main(["daemon-status", str(tmp_path), "--state-dir", str(state_dir)]) == 1
    assert "daemon status not found" in capsys.readouterr().err


def test_channel_register_refused_by_the_channel_exits_1(
    empty_channel: Path, tmp_path: Path, capsys
) -> None:
    """A name the channel rejects is a refusal (1), unlike a missing argument (2)."""
    repo = tmp_path / "repo"
    repo.mkdir()

    assert main(["channel", "register", str(repo), "Not An Agent"]) == 1
    assert capsys.readouterr().err.startswith("[graphite] ")


def test_channel_show_of_a_missing_round_exits_1(empty_channel: Path, capsys) -> None:
    """The human form; the `--json` form is pinned in test_cli_channel_attribution."""
    assert main(["channel", "show", "999"]) == 1
    assert "no round 999" in capsys.readouterr().err

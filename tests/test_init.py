"""Tests for Graphite AI platform initialization."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from graphite import init as init_module
from graphite.cli import main
from graphite.init import MANAGED_BEGIN, init_project, resolve_platform_selection
from graphite.typescript_activation import ActivationOutcome, ActivationResult


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_init_project_creates_shared_graphite_and_platform_files(tmp_path: Path) -> None:
    _write(tmp_path / ".gitignore", "/*\n!/.gitignore\n")

    first = init_project(tmp_path, platforms=["codex", "claude", "visual-studio"]).to_dict()
    second = init_project(tmp_path, platforms=["codex", "claude", "visual-studio"]).to_dict()

    assert first["graphite_doc"]["changed"] is True
    assert second["graphite_doc"]["changed"] is False
    graphite_doc = (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")
    assert "## Canonical Graph Isolation" in graphite_doc
    assert "do not read" in graphite_doc
    assert "provider credentials" in graphite_doc
    assert "GRAPHITE_LLM_API_KEY" not in graphite_doc
    assert "Follow `GRAPHITE.md`" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "Follow `GRAPHITE.md`" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Follow `GRAPHITE.md`" in (tmp_path / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")

    gitignore = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert "!/GRAPHITE.md" in gitignore
    assert "!/AGENTS.md" in gitignore
    assert "!/CLAUDE.md" in gitignore
    assert "!/.github/" in gitignore
    assert "!/.github/copilot-instructions.md" in gitignore


def test_init_project_preserves_existing_instruction_content(tmp_path: Path) -> None:
    _write(tmp_path / "CLAUDE.md", "# Existing Claude Notes\n\nKeep this line.\n")

    result = init_project(tmp_path, platforms=["claude"]).to_dict()
    text = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")

    assert result["platform_files"][0]["changed"] is True
    assert "Keep this line." in text
    assert "Follow `GRAPHITE.md`" in text


def test_resolve_platform_selection_accepts_aliases_numbers_and_all() -> None:
    assert resolve_platform_selection(["1, claude-code, copilot"]) == ("codex", "claude", "visual-studio")
    assert "windsurf" in resolve_platform_selection(["all"])
    assert resolve_platform_selection(["gemini-cli"]) == ("gemini",)


def test_init_gemini_platform_writes_gemini_md(tmp_path: Path) -> None:
    result = init_project(tmp_path, platforms=["gemini"]).to_dict()

    text = (tmp_path / "GEMINI.md").read_text(encoding="utf-8")
    assert result["platforms"] == ["gemini"]
    assert "Follow `GRAPHITE.md`" in text


def test_graphite_doc_uses_shell_agnostic_invocation(tmp_path: Path) -> None:
    init_project(tmp_path, platforms=["claude"])
    doc = (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")

    assert "python -P -m graphite check ." in doc
    assert "python -P -m graphite context <target-file>" in doc
    # No machine-specific install path may leak into project files. The
    # guard is the SHAPE rather than one literal: the legacy default is
    # gone, and what must never appear is any absolute path at all.
    import re

    assert "_tools" not in doc
    assert not re.search(r"[A-Za-z]:[\\/]", doc), doc


def test_init_writes_versioned_managed_markers_and_is_idempotent(tmp_path: Path) -> None:
    from graphite.init import DOC_VERSION

    first = init_project(tmp_path, platforms=["claude"]).to_dict()
    second = init_project(tmp_path, platforms=["claude"]).to_dict()

    begin = f"<!-- graphite:managed version={DOC_VERSION} -->"
    for rel in ("GRAPHITE.md", "CLAUDE.md"):
        text = (tmp_path / rel).read_text(encoding="utf-8")
        assert begin in text
        assert "<!-- graphite:managed-end -->" in text
    assert first["graphite_doc"]["changed"] is True
    assert second["graphite_doc"]["changed"] is False
    assert second["graphite_doc"]["action"] == "already current"
    assert second["platform_files"][0]["action"] == "already current"


def test_init_refreshes_outdated_managed_region_preserving_surrounding_content(tmp_path: Path) -> None:
    from graphite.init import DOC_VERSION

    _write(
        tmp_path / "GRAPHITE.md",
        "user preamble\n\n"
        "<!-- graphite:managed version=1 -->\n"
        "OLD MANAGED BODY\n"
        "<!-- graphite:managed-end -->\n"
        "\nuser suffix\n",
    )
    result = init_project(tmp_path, platforms=["claude"]).to_dict()
    text = (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")

    assert result["graphite_doc"]["changed"] is True
    assert result["graphite_doc"]["action"] == "refreshed"
    assert "user preamble" in text
    assert "user suffix" in text
    assert "OLD MANAGED BODY" not in text
    assert f"<!-- graphite:managed version={DOC_VERSION} -->" in text
    assert "## Required Workflow" in text


def test_init_leaves_legacy_unversioned_docs_untouched(tmp_path: Path) -> None:
    legacy_doc = (
        "# Graphite Development Context\n\n"
        "## Required Workflow\n\n"
        "Hand-curated legacy instructions.\n"
    )
    legacy_pointer = (
        "# Notes\n\nFollow `GRAPHITE.md`; use `graph-out/graph.json` as the shared graph.\n"
    )
    _write(tmp_path / "GRAPHITE.md", legacy_doc)
    _write(tmp_path / "CLAUDE.md", legacy_pointer)

    result = init_project(tmp_path, platforms=["claude"]).to_dict()

    assert result["graphite_doc"]["changed"] is False
    assert result["graphite_doc"]["action"] == "legacy unversioned"
    assert result["platform_files"][0]["changed"] is False
    assert result["platform_files"][0]["action"] == "legacy unversioned"
    assert (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8") == legacy_doc
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == legacy_pointer


def test_init_adopt_upgrades_legacy_docs_without_losing_content(tmp_path: Path) -> None:
    """#13: init could not upgrade a legacy doc at all -- it reported success,
    changed nothing and exited 0, so 're-init the consumers' silently no-opped
    on exactly the repos that most needed the update.

    --adopt is the opt-in. It must APPEND, never overwrite: legacy docs carried
    hand-written owner policy, and blind regeneration would destroy it.
    """
    legacy_doc = (
        "# Graphite Development Context\n\n"
        "## Required Workflow\n\n"
        "Hand-curated legacy instructions.\n"
    )
    owner_policy = (
        "# Notes\n\nFollow `GRAPHITE.md`; use `graph-out/graph.json` as the shared graph.\n\n"
        "IMPORTANT OWNER RULE: only the ops app may touch the Admin API.\n"
    )
    _write(tmp_path / "GRAPHITE.md", legacy_doc)
    _write(tmp_path / "CLAUDE.md", owner_policy)

    result = init_project(tmp_path, platforms=["claude"], adopt=True).to_dict()

    assert result["graphite_doc"]["action"] == "adopted"
    assert result["graphite_doc"]["changed"] is True
    assert result["platform_files"][0]["action"] == "adopted"

    doc = (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")
    pointer = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")

    # The managed marker is now present -- this is what the rollout survey greps.
    assert MANAGED_BEGIN in doc
    assert MANAGED_BEGIN in pointer
    # Nothing hand-written was lost.
    assert "Hand-curated legacy instructions." in doc
    assert "IMPORTANT OWNER RULE: only the ops app may touch the Admin API." in pointer


def test_init_adopt_is_idempotent_and_later_runs_refresh_normally(tmp_path: Path) -> None:
    """Once adopted, the doc is marked, so an ordinary init refreshes it."""
    _write(
        tmp_path / "GRAPHITE.md",
        "# Graphite Development Context\n\n## Required Workflow\n\nLegacy.\n",
    )

    first = init_project(tmp_path, platforms=["claude"], adopt=True).to_dict()
    assert first["graphite_doc"]["action"] == "adopted"

    # No --adopt this time: it is already managed, so the legacy branch is gone.
    second = init_project(tmp_path, platforms=["claude"]).to_dict()
    assert second["graphite_doc"]["action"] == "already current"
    assert "Legacy." in (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")


def test_init_never_downgrades_or_touches_damaged_managed_regions(tmp_path: Path) -> None:
    newer = (
        "<!-- graphite:managed version=999999 -->\n"
        "FUTURE BODY\n"
        "<!-- graphite:managed-end -->\n"
    )
    damaged = "<!-- graphite:managed version=1 -->\nNO END MARKER\n"
    _write(tmp_path / "GRAPHITE.md", newer)
    _write(tmp_path / "CLAUDE.md", damaged)

    result = init_project(tmp_path, platforms=["claude"]).to_dict()

    assert result["graphite_doc"]["changed"] is False
    assert result["graphite_doc"]["action"] == "newer than tool"
    assert result["platform_files"][0]["changed"] is False
    assert result["platform_files"][0]["action"] == "managed markers damaged"
    assert (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8") == newer
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == damaged


def test_template_change_requires_doc_version_bump() -> None:
    import hashlib

    from graphite import init as init_module

    digest = hashlib.sha256(
        "\x00".join(
            [init_module.GRAPHITE_DOC, init_module.SHARED_POINTER, init_module.CURSOR_POINTER]
        ).encode("utf-8")
    ).hexdigest()
    assert (init_module.DOC_VERSION, digest) == (
        16,
        "c9bc9f7d00b50847d3781f9a73ab2fbc0a60f9b645de929afdc806ab51d7122e",
    ), "template content changed: bump DOC_VERSION and update this pinned digest"


def test_init_cli_json_no_build(tmp_path: Path, capsys) -> None:
    result = main([
        "init",
        str(tmp_path),
        "--platform",
        "codex,claude",
        "--no-build",
        "--no-validate",
        "--json",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert result == 0
    assert payload["platforms"] == ["codex", "claude"]
    assert payload["build"]["requested"] is False
    assert payload["validation"]["requested"] is False
    graphite_doc = (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")
    assert "## Canonical Graph Isolation" in graphite_doc
    assert "GRAPHITE_LLM_API_KEY" not in graphite_doc
    assert (tmp_path / "AGENTS.md").exists()
    assert (tmp_path / "CLAUDE.md").exists()


def test_init_cli_list_platforms(capsys) -> None:
    result = main(["init", "--list-platforms"])
    out = capsys.readouterr().out

    assert result == 0
    assert "codex" in out
    assert "claude" in out
    assert "visual-studio" in out


def test_init_json_includes_noninteractive_typescript_activation(tmp_path, capsys, monkeypatch) -> None:
    calls = []
    expected = ActivationResult(ActivationOutcome.GUIDANCE_ONLY, None, "non_interactive")
    monkeypatch.setattr("graphite.cli.activate_typescript", lambda request: calls.append(request) or expected)

    result = main(["init", str(tmp_path), "--platform", "codex", "--no-build", "--no-validate", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert result == 0
    assert payload["typescript_activation"] == expected.to_dict()
    assert calls[0].json_mode is True
    assert calls[0].stdin_is_tty is False or calls[0].stdout_is_tty is False


def test_init_fatal_activation_preserves_onboarding_and_returns_one(tmp_path, capsys, monkeypatch) -> None:
    expected = ActivationResult(ActivationOutcome.VALIDATION_FAILED, None, "validator_missing")
    monkeypatch.setattr("graphite.cli.activate_typescript", lambda request: expected)

    result = main(["init", str(tmp_path), "--platform", "codex", "--no-build", "--no-validate", "--json"])
    capsys.readouterr()

    assert result == 1
    assert (tmp_path / "GRAPHITE.md").exists()


@pytest.mark.parametrize(
    ("extra_args", "ci", "stdin_tty", "stdout_tty"),
    [
        (["--json"], False, True, True),
        ([], True, True, True),
        ([], False, False, True),
        ([], False, True, False),
    ],
)
def test_init_noninteractive_boundaries_never_prompt_for_platform_or_activation(
    tmp_path, capsys, monkeypatch, extra_args, ci, stdin_tty, stdout_tty
) -> None:
    calls = []
    if ci:
        monkeypatch.setenv("CI", "true")
    else:
        monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr("graphite.cli.sys.stdin.isatty", lambda: stdin_tty)
    monkeypatch.setattr("graphite.cli.sys.stdout.isatty", lambda: stdout_tty)
    monkeypatch.setattr(
        "graphite.init._prompt_for_platforms",
        lambda **kwargs: pytest.fail("platform prompt called"),
    )
    monkeypatch.setattr(
        "graphite.cli.activate_typescript",
        lambda request: calls.append(request)
        or ActivationResult(ActivationOutcome.GUIDANCE_ONLY, None, "non_interactive"),
    )

    result = main(
        ["init", str(tmp_path), "--no-build", "--no-validate", *extra_args]
    )
    capsys.readouterr()

    assert result == 0
    assert calls and (not calls[0].stdin_is_tty or not calls[0].stdout_is_tty or calls[0].json_mode)


def test_init_human_guidance_uses_exact_fixed_workflow(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(
        "graphite.cli.activate_typescript",
        lambda request: ActivationResult(ActivationOutcome.GUIDANCE_ONLY, None, "non_interactive"),
    )
    main(["init", str(tmp_path), "--yes", "--no-build", "--no-validate"])
    output = capsys.readouterr().out
    expected = [
        "    1. Set GRAPHITE_PACKAGE_VALIDATOR=<absolute-validator-path>.",
        "    2. Fail closed if GRAPHITE_PACKAGE_VALIDATOR is unset, relative, missing, or not a regular file.",
        "    3. Run: node <absolute-validator-path> typescript",
        "    4. With <project-manager>, add local dev dependency typescript with scripts disabled.",
        "    5. Rerun graphite doctor or onboarding to confirm detection.",
    ]
    assert [line for line in output.splitlines() if line.startswith("    ")] == expected
    assert "global install" not in output.lower()
    assert str(tmp_path) not in "\n".join(expected)


def test_v5_templates_state_graphite_first_contract(tmp_path: Path) -> None:
    init_project(tmp_path, platforms=["claude", "cursor"])

    doc = (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")
    pointer = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    cursor = (tmp_path / ".cursor" / "rules" / "graphite.mdc").read_text(encoding="utf-8")

    assert "Graphite-first is required" in doc
    assert "| Question shape | Run first |" in doc
    assert 'python -P -m graphite query "callers <symbol>"' in doc
    assert "say so" in doc  # fallback disclosure rule
    assert "Graphite-first is required" in pointer
    assert "literal text and filename lookups" in pointer
    assert "Graphite-first is required" in cursor


def test_init_installs_agent_hook_wiring_and_allowlists_it(tmp_path: Path) -> None:
    _write(tmp_path / ".gitignore", "/*\n!/.gitignore\n")

    result = init_project(tmp_path, platforms=["claude"]).to_dict()
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))

    assert result["agent_hooks"]["action"] == "created"
    # Strict is the default now: applying it by sweeping every repo decays as
    # soon as a new repo appears, and the sweep rebuilds repos nobody opened.
    assert result["agent_hooks"]["mode"] == "strict"
    commands = [
        h["command"]
        for entry in settings["hooks"]["PreToolUse"]
        for h in entry["hooks"]
    ]
    assert "python -P -m graphite agent-hook pre-tool-use --mode strict" in commands
    gitignore = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    lines = gitignore.splitlines()
    assert "!/.claude/" in lines
    assert "/.claude/*" in lines
    assert "!/.claude/settings.json" in lines
    assert lines.index("!/.claude/") < lines.index("/.claude/*") < lines.index("!/.claude/settings.json")


def test_init_strict_flag_and_mode_preserved_on_reinit(tmp_path: Path) -> None:
    first = init_project(tmp_path, platforms=["claude"], agent_hooks_mode="strict").to_dict()
    second = init_project(tmp_path, platforms=["claude"]).to_dict()

    assert first["agent_hooks"]["mode"] == "strict"
    assert second["agent_hooks"]["mode"] == "strict"
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    joined = json.dumps(settings)
    assert "--mode strict" in joined
    assert "--mode remind" not in joined


def test_init_no_agent_hooks_skips_wiring(tmp_path: Path) -> None:
    result = init_project(tmp_path, platforms=["claude"], install_agent_hooks=False).to_dict()

    assert result["agent_hooks"]["action"] == "skipped"
    assert not (tmp_path / ".claude").exists()


def test_reinit_of_v4_repo_refreshes_docs_and_adds_wiring(tmp_path: Path) -> None:
    _write(
        tmp_path / "GRAPHITE.md",
        "<!-- graphite:managed version=4 -->\nOLD V4 BODY\n<!-- graphite:managed-end -->\n",
    )

    result = init_project(tmp_path, platforms=["claude"]).to_dict()

    assert result["graphite_doc"]["action"] == "refreshed"
    assert "Graphite-first is required" in (tmp_path / "GRAPHITE.md").read_text(encoding="utf-8")
    assert (tmp_path / ".claude" / "settings.json").exists()


def test_init_cli_strict_flag(tmp_path: Path, capsys) -> None:
    code = main(
        ["init", str(tmp_path), "--platform", "claude", "--strict", "--no-build", "--no-validate", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["agent_hooks"]["mode"] == "strict"


def test_init_wires_stop_hook(tmp_path: Path) -> None:
    init_project(tmp_path, platforms=["claude"])
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [h["command"] for entry in settings["hooks"]["Stop"] for h in entry["hooks"]]
    assert commands == ["python -P -m graphite agent-hook stop"]


def test_doc_version_is_16_and_template_documents_answer_contract():
    from graphite import init as graphite_init

    assert graphite_init.DOC_VERSION == 16
    template = graphite_init.GRAPHITE_DOC
    assert "decision_grade" in template
    assert "advisory" in template
    assert "inconclusive" in template
    assert '"inconclusive": true' in template
    assert "caveats" in template
    assert "python -P -m graphite incidents list" in template
    assert "recurring incidents belong in a governed round" in template


def test_the_mcp_launch_is_not_shadowable(tmp_path: Path) -> None:
    """`.mcp.json` launches `python -m graphite.mcp` with the consumer's repo
    root as cwd, so a `graphite.py` -- or a `graphite/` directory -- there wins
    over the installed package. Same defect as the agent hooks (round 49) and
    the git trampolines (round 52), on a surface neither fix covered; found by
    codex-agent in operation-firewall, round 62.

    This one is the worst of the three. MCP is how every non-Claude agent
    reaches graphite, so a shadowed launch means the agent is talking to
    whatever the repo planted, over the channel broker's own transport.
    """
    from graphite.init import MCP_SERVER_NAME, ensure_mcp_config

    path = tmp_path / ".mcp.json"
    ensure_mcp_config(path)

    entry = json.loads(path.read_text(encoding="utf-8"))["mcpServers"][MCP_SERVER_NAME]
    assert entry["args"][0] == "-P", entry
    assert entry["args"] == ["-P", "-m", "graphite.mcp"], entry


@pytest.mark.parametrize(
    ("writer", "relpath"),
    [
        ("ensure_mcp_config", ".mcp.json"),
        ("ensure_vscode_activation_task", ".vscode/tasks.json"),
    ],
)
@pytest.mark.parametrize("preexisting", [None, b'{\r\n  "x": 1\r\n}\r\n'])
def test_init_json_files_are_written_with_lf_endings(
    tmp_path: Path, writer: str, relpath: str, preexisting: bytes | None
) -> None:
    """Both files are COMMITTED in consumer repos. Written in text mode with the
    platform default, Windows emitted CRLF -- so a repo whose `.gitattributes`
    says `eol=lf` held `i/lf w/crlf` for `.mcp.json` (seen in graphite's own
    working copy, 2026-12-08), and a working-tree build differed from CI by
    content. Every other managed file already goes through
    `atomic_write_text(newline="")`. A pre-existing CRLF file is normalised on
    rewrite, because the writer re-serialises the whole document anyway.

    Falsifiable only on Windows (POSIX text mode already writes LF); the CI
    matrix runs windows-latest."""
    path = tmp_path / relpath
    if preexisting is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(preexisting)

    getattr(init_module, writer)(path)

    raw = path.read_bytes()
    assert b"\r" not in raw, raw[:120]
    assert raw.endswith(b"}\n"), raw[-20:]


def test_the_vscode_activation_task_is_not_shadowable(tmp_path: Path) -> None:
    """Same defect, and this one fires by itself: `runOn: folderOpen` means
    opening the folder in VS Code, Cursor or Antigravity executes it. Nobody
    has to invoke anything for a planted `graphite.py` to run."""
    from graphite.init import VSCODE_ACTIVATION_LABEL, ensure_vscode_activation_task

    path = tmp_path / ".vscode" / "tasks.json"
    ensure_vscode_activation_task(path)

    tasks = json.loads(path.read_text(encoding="utf-8"))["tasks"]
    task = next(t for t in tasks if t["label"] == VSCODE_ACTIVATION_LABEL)
    assert "-P -m graphite" in task["command"], task


def test_the_vscode_activation_task_shows_a_failure_and_ignores_the_cwd(tmp_path: Path) -> None:
    """Channel round 338. The task still fires on folder open, so it must not be
    invisible, and its `python` must not be found in the repository root: a
    cmd.exe shell runs a `python.cmd` from the working directory before PATH
    unless this variable is set. An entry an older graphite wrote is replaced."""
    from graphite.init import VSCODE_ACTIVATION_LABEL, ensure_vscode_activation_task

    path = tmp_path / ".vscode" / "tasks.json"
    path.parent.mkdir()
    old = {
        "label": VSCODE_ACTIVATION_LABEL,
        "type": "shell",
        "command": "python -P -m graphite activate .",
        "presentation": {"reveal": "never", "panel": "dedicated"},
        "runOptions": {"runOn": "folderOpen"},
    }
    path.write_text(json.dumps({"version": "2.0.0", "tasks": [old]}), encoding="utf-8")

    ensure_vscode_activation_task(path)

    tasks = json.loads(path.read_text(encoding="utf-8"))["tasks"]
    assert [t["label"] for t in tasks] == [VSCODE_ACTIVATION_LABEL]
    task = tasks[0]
    assert task["presentation"]["reveal"] == "silent", task
    assert task["options"]["env"] == {"NoDefaultCurrentDirectoryInExePath": "1"}, task
    assert task["runOptions"] == {"runOn": "folderOpen"}, task


def test_rerunning_init_repairs_an_already_vulnerable_mcp_entry(tmp_path: Path) -> None:
    """The rollout property, and the reason this is worth more than a doctor
    report. Round 62 read `init` as unable to repair these files. It can:
    graphite's OWN entry is replaced unconditionally on every run, and only
    foreign entries are preserved. So every consumer is repaired by the `init`
    they already run -- no hand-editing, no per-repo survey.
    """
    from graphite.init import MCP_SERVER_NAME, ensure_mcp_config

    path = tmp_path / ".mcp.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    MCP_SERVER_NAME: {"command": "python", "args": ["-m", "graphite.mcp"]},
                    "someone-else": {"command": "node", "args": ["server.js"]},
                }
            }
        ),
        encoding="utf-8",
    )

    ensure_mcp_config(path)

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert servers[MCP_SERVER_NAME]["args"] == ["-P", "-m", "graphite.mcp"]
    # A foreign server is never touched -- destroying hand-written config is the
    # #13 mistake, and repairing our own entry must not become a licence to.
    assert servers["someone-else"] == {"command": "node", "args": ["server.js"]}


# --- which git `init` launches (channel round 304) -----------------------------


def test_init_repo_probe_launches_git_by_an_absolute_path_outside_the_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    trusted = tmp_path / "trusted bin"
    repo.mkdir()
    trusted.mkdir()
    name = "git.exe" if os.name == "nt" else "git"
    real = trusted / name
    for candidate in (real, repo / name):
        candidate.write_text("", encoding="utf-8")
        candidate.chmod(0o755)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", str(repo), str(trusted))))
    seen: list[list[str]] = []

    def record(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="true\n", stderr="")

    monkeypatch.setattr(init_module.subprocess, "run", record)

    assert init_module._is_git_repo(repo) is True
    assert [Path(argv[0]) for argv in seen] == [real.resolve()]


def test_init_help_names_strict_as_the_default_and_remind_as_the_opt_out(capsys):
    """`init` writes strict wiring unless `--remind` is given; the help must say so."""
    with pytest.raises(SystemExit):
        main(["init", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    strict_at, remind_at = text.rindex("--strict "), text.rindex("--remind ")
    strict_help = text[strict_at:remind_at]
    remind_help = text[remind_at:text.index("--no-agent-hooks", remind_at)]
    assert "the default" in strict_help
    assert "default" not in remind_help

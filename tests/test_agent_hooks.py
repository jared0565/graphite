"""Tests for the Claude Code agent-hook handlers (fail-open by design)."""
from __future__ import annotations

import io
import json
import os
import shutil
from pathlib import Path

import pytest

from graphite.agent_hooks import (
    _shell_path,
    handle_pre_tool_use,
    handle_session_start,
    handle_stop,
)
from graphite.usage_ledger import record_usage, set_savings_display


def _payload(root: Path) -> dict:
    return {"session_id": "s1", "cwd": str(root), "hook_event_name": "SessionStart"}


def test_session_start_missing_graph_reports_missing(tmp_path: Path) -> None:
    out = handle_session_start(_payload(tmp_path))
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "graphite-first" in ctx
    assert "missing" in ctx
    assert "python -P -m graphite build ." in ctx


def test_session_start_stale_graph_warns(tmp_path: Path) -> None:
    (tmp_path / "graph-out").mkdir()
    (tmp_path / "graph-out" / "graph.json").write_text("{}", encoding="utf-8")
    # No manifest -> check_graph_freshness reports stale ("missing manifest").
    out = handle_session_start(_payload(tmp_path))
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "STALE" in ctx


def test_session_start_fresh_graph(tmp_path: Path, monkeypatch) -> None:
    from graphite.cli import main

    (tmp_path / "alpha.py").write_text("def target_symbol():\n    return 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # cmd_build writes cfg.output_dir relative to CWD
    assert main(["build", "."]) == 0
    out = handle_session_start(_payload(tmp_path))
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "fresh" in ctx


def test_session_start_bad_cwd_fails_open(tmp_path: Path) -> None:
    # Nonexistent cwd must not raise; missing graph messaging is acceptable.
    out = handle_session_start({"cwd": str(tmp_path / "nope")})
    assert out is None or "graphite-first" in out["hookSpecificOutput"]["additionalContext"]


def _grep_payload(root: Path, pattern: str, **tool_input) -> dict:
    return {
        "session_id": "s1",
        "cwd": str(root),
        "hook_event_name": "PreToolUse",
        "tool_name": "Grep",
        "tool_input": {"pattern": pattern, **tool_input},
    }


def _with_graph(tmp_path: Path) -> Path:
    (tmp_path / "graph-out").mkdir(exist_ok=True)
    (tmp_path / "graph-out" / "graph.json").write_text("{}", encoding="utf-8")
    return tmp_path


def test_remind_emits_context_when_graph_present(tmp_path: Path) -> None:
    _with_graph(tmp_path)
    out = handle_pre_tool_use(_grep_payload(tmp_path, "anything"), "remind")
    hook = out["hookSpecificOutput"]
    assert hook["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in hook
    assert "graph-first" in hook["additionalContext"]


def test_remind_silent_without_graph(tmp_path: Path) -> None:
    assert handle_pre_tool_use(_grep_payload(tmp_path, "anything"), "remind") is None


def test_remind_ignores_other_tools(tmp_path: Path) -> None:
    _with_graph(tmp_path)
    payload = _grep_payload(tmp_path, "x")
    payload["tool_name"] = "Read"
    assert handle_pre_tool_use(payload, "remind") is None


def test_glob_gets_remind_never_deny_even_in_strict(tmp_path: Path) -> None:
    _with_graph(tmp_path)
    payload = _grep_payload(tmp_path, "target_symbol")
    payload["tool_name"] = "Glob"
    out = handle_pre_tool_use(payload, "strict")
    assert "permissionDecision" not in out["hookSpecificOutput"]


@pytest.fixture()
def built_repo(tmp_path: Path, monkeypatch) -> Path:
    from graphite.cli import main

    (tmp_path / "alpha.py").write_text(
        "def target_symbol():\n    return 1\n\n\ndef other():\n    return target_symbol()\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)  # cmd_build writes cfg.output_dir relative to CWD
    assert main(["build", "."]) == 0
    return tmp_path


def test_strict_denies_cross_file_grep_for_known_symbol(built_repo: Path) -> None:
    out = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), "strict")
    hook = out["hookSpecificOutput"]
    assert hook["permissionDecision"] == "deny"
    reason = hook["permissionDecisionReason"]
    assert "target_symbol" in reason
    assert 'query "callers target_symbol"' in reason
    assert "graphite" in reason


def test_strict_allows_unknown_tokens(built_repo: Path) -> None:
    out = handle_pre_tool_use(_grep_payload(built_repo, "no_such_symbol_here"), "strict")
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_strict_allows_single_file_scoped_grep(built_repo: Path) -> None:
    out = handle_pre_tool_use(
        _grep_payload(built_repo, "target_symbol", path=str(built_repo / "alpha.py")), "strict"
    )
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_strict_denies_directory_scoped_grep(built_repo: Path) -> None:
    # A directory-scoped search is still cross-file; only single-FILE scoping opts out.
    out = handle_pre_tool_use(
        _grep_payload(built_repo, "target_symbol", path=str(built_repo)), "strict"
    )
    assert out["hookSpecificOutput"].get("permissionDecision") == "deny"


def test_strict_allows_literal_patterns_without_identifiers(built_repo: Path) -> None:
    out = handle_pre_tool_use(_grep_payload(built_repo, "== 42"), "strict")
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_strict_falls_back_to_remind_on_oversized_graph(built_repo: Path, monkeypatch) -> None:
    monkeypatch.setattr("graphite.agent_hooks.MAX_HOOK_GRAPH_BYTES", 1)
    out = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), "strict")
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_remind_mode_never_denies_known_symbols(built_repo: Path) -> None:
    out = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), "remind")
    assert "permissionDecision" not in out["hookSpecificOutput"]


def _write_analysis(root: Path, healthy: bool) -> None:
    (root / "graph-out").mkdir(exist_ok=True)
    (root / "graph-out" / ".graphite_analysis.json").write_text(
        json.dumps({"resolution_health": {"schema": 1, "healthy": healthy}}), encoding="utf-8"
    )


def test_strict_denial_preserved_when_graph_healthy(built_repo: Path) -> None:
    _write_analysis(built_repo, healthy=True)
    result = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), mode="strict")
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_strict_denial_suspended_when_graph_unhealthy(built_repo: Path) -> None:
    _write_analysis(built_repo, healthy=False)
    result = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), mode="strict")
    output = result["hookSpecificOutput"]
    assert "permissionDecision" not in output
    assert "strict denial suspended" in output["additionalContext"]


def test_strict_denial_suspended_when_analysis_missing(built_repo: Path) -> None:
    # built_repo's build step already persists a healthy analysis file; remove it
    # to genuinely simulate "no persisted analysis" rather than the healthy case.
    (built_repo / "graph-out" / ".graphite_analysis.json").unlink(missing_ok=True)
    result = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), mode="strict")
    output = result["hookSpecificOutput"]
    assert "permissionDecision" not in output
    assert "strict denial suspended" in output["additionalContext"]


def test_strict_denial_suspended_when_analysis_malformed(built_repo: Path) -> None:
    (built_repo / "graph-out" / ".graphite_analysis.json").write_text("{bad", encoding="utf-8")
    result = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), mode="strict")
    assert "strict denial suspended" in result["hookSpecificOutput"]["additionalContext"]


def test_strict_denial_suspended_when_healthy_is_not_bool(built_repo: Path) -> None:
    # _write_analysis hardcodes schema 1 + a real bool; this arrangement needs a
    # non-bool "healthy" under schema 2, so it writes the analysis file directly
    # using the same pattern (built_repo's build step already made graph-out/).
    (built_repo / "graph-out").mkdir(exist_ok=True)
    (built_repo / "graph-out" / ".graphite_analysis.json").write_text(
        json.dumps({"resolution_health": {"schema": 2, "healthy": "true"}}), encoding="utf-8"
    )
    result = handle_pre_tool_use(_grep_payload(built_repo, "target_symbol"), mode="strict")
    output = result["hookSpecificOutput"]
    assert "permissionDecision" not in output
    assert "strict denial suspended" in output["additionalContext"]


def _run_cli_hook(monkeypatch, capsys, argv: list[str], payload) -> tuple[int, str]:
    from graphite.cli import main

    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    code = main(argv)
    return code, capsys.readouterr().out


def test_cli_session_start_emits_hook_json(tmp_path, monkeypatch, capsys) -> None:
    code, out = _run_cli_hook(
        monkeypatch, capsys, ["agent-hook", "session-start"], {"cwd": str(tmp_path)}
    )
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_cli_pre_tool_use_strict_denies(built_repo, monkeypatch, capsys) -> None:
    code, out = _run_cli_hook(
        monkeypatch,
        capsys,
        ["agent-hook", "pre-tool-use", "--mode", "strict"],
        _grep_payload(built_repo, "target_symbol"),
    )
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cli_malformed_stdin_fails_open(tmp_path, monkeypatch, capsys) -> None:
    code, out = _run_cli_hook(monkeypatch, capsys, ["agent-hook", "session-start"], "{not json")
    assert code == 0
    assert out == ""


def test_cli_agent_hook_rejects_llm_flags(monkeypatch, capsys) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    from graphite.cli import main

    assert main(["--llm", "cloud", "agent-hook", "session-start"]) == 2


def test_cli_unknown_event_is_a_silent_noop(monkeypatch, capsys) -> None:
    code, out = _run_cli_hook(monkeypatch, capsys, ["agent-hook", "future-event"], {})
    assert code == 0
    assert out == ""


def test_capabilities_output_does_not_list_agent_hook(capsys) -> None:
    from graphite.cli import main

    assert main(["capabilities", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "agent-hook" not in payload["commands"]


def _stop_payload(root: Path, session: str = "s1") -> dict:
    return {"session_id": session, "cwd": str(root), "hook_event_name": "Stop"}


def _use_graphite(root: Path, cmd: str = "context") -> None:
    record_usage(root, cmd=cmd, wall_ms=50, result={"files": [{"path": "alpha.py"}]})


def _open_session(root: Path, session: str = "s1") -> None:
    """The session's SessionStart, which opens its savings books (#108). A Stop
    for a session with no books counts nothing already in the ledger."""
    handle_session_start({"session_id": session, "cwd": str(root), "hook_event_name": "SessionStart"})


def test_stop_emits_summary_after_usage(built_repo: Path) -> None:
    _open_session(built_repo)
    _use_graphite(built_repo)
    out = handle_stop(_stop_payload(built_repo))
    message = out["systemMessage"]
    assert message.startswith("graphite: est. ")
    assert "saved this turn" in message
    assert "[estimates]" in message


def test_stop_silent_with_no_new_usage(built_repo: Path) -> None:
    _open_session(built_repo)
    _use_graphite(built_repo)
    assert handle_stop(_stop_payload(built_repo)) is not None  # consumes entries
    assert handle_stop(_stop_payload(built_repo)) is None  # nothing new this turn


def test_stop_session_totals_accumulate(built_repo: Path) -> None:
    _open_session(built_repo)
    _use_graphite(built_repo)
    first = handle_stop(_stop_payload(built_repo))["systemMessage"]
    _use_graphite(built_repo)
    second = handle_stop(_stop_payload(built_repo))["systemMessage"]
    assert "session:" in first and "session:" in second
    assert first.split("session:")[1] != second.split("session:")[1]  # totals grew


def test_stop_respects_toggle_but_cursor_still_advances(built_repo: Path) -> None:
    _open_session(built_repo)
    set_savings_display(built_repo, False)
    _use_graphite(built_repo)
    assert handle_stop(_stop_payload(built_repo)) is None
    set_savings_display(built_repo, True)
    assert handle_stop(_stop_payload(built_repo)) is None  # toggle-off turn already consumed


def test_stop_without_session_id_is_silent(built_repo: Path) -> None:
    _use_graphite(built_repo)
    assert handle_stop({"cwd": str(built_repo)}) is None


def test_stop_survives_ledger_rotation_between_turns(built_repo: Path, monkeypatch) -> None:
    from graphite import usage_ledger as ul

    _open_session(built_repo)
    _use_graphite(built_repo)
    assert handle_stop(_stop_payload(built_repo)) is not None
    monkeypatch.setattr(ul, "MAX_LEDGER_BYTES", 1)  # force rotation on the next record
    _use_graphite(built_repo)  # rotates the consumed generation away; fresh file, offset resync
    assert handle_stop(_stop_payload(built_repo)) is not None


def test_stop_prunes_cursor_to_max_sessions(built_repo: Path) -> None:
    from graphite.agent_hooks import MAX_CURSOR_SESSIONS
    from graphite.usage_ledger import read_cursor

    for i in range(MAX_CURSOR_SESSIONS + 5):
        _use_graphite(built_repo)
        handle_stop(_stop_payload(built_repo, session=f"s{i}"))

    sessions = read_cursor(built_repo)["sessions"]
    assert len(sessions) == MAX_CURSOR_SESSIONS
    assert "s0" not in sessions  # oldest pruned


def test_stop_self_heals_corrupted_cursor_tokens(built_repo: Path) -> None:
    from graphite.usage_ledger import read_cursor, write_cursor

    _open_session(built_repo)
    _use_graphite(built_repo)
    assert handle_stop(_stop_payload(built_repo)) is not None
    cursor = read_cursor(built_repo)
    state = cursor["sessions"]["s1"]
    old_offset = state["offset"]
    first_turn_tokens = state["tokens"]  # baseline: one identical turn's worth of tokens
    state["tokens"] = "not-a-number"  # simulate on-disk corruption
    write_cursor(built_repo, cursor)

    _use_graphite(built_repo)  # second, identical turn -> same tokens_saved as the first
    out = handle_stop(_stop_payload(built_repo))
    assert out is not None  # self-healed rather than permanently stalling

    healed = read_cursor(built_repo)["sessions"]["s1"]
    assert isinstance(healed["tokens"], int)
    assert healed["tokens"] == first_turn_tokens  # restarted from 0, not from the corrupt value
    assert healed["offset"] > old_offset  # cursor still advanced despite the corruption


def test_stop_missing_ino_key_falls_back_to_offset_check(built_repo: Path) -> None:
    from graphite.usage_ledger import read_cursor, write_cursor

    _open_session(built_repo)
    _use_graphite(built_repo)
    assert handle_stop(_stop_payload(built_repo)) is not None
    cursor = read_cursor(built_repo)
    del cursor["sessions"]["s1"]["ino"]  # simulate the older 3-key cursor schema
    write_cursor(built_repo, cursor)

    # No new usage since the last stop; a missing `ino` must not force a false
    # resync (which would re-read already-consumed entries and double-count).
    assert handle_stop(_stop_payload(built_repo)) is None


def test_cli_stop_event_emits_summary(built_repo, monkeypatch, capsys) -> None:
    _open_session(built_repo)
    _use_graphite(built_repo)
    code, out = _run_cli_hook(
        monkeypatch, capsys, ["agent-hook", "stop"], _stop_payload(built_repo)
    )
    assert code == 0
    assert json.loads(out)["systemMessage"].startswith("graphite: est. ")


def _graph_only(root: Path) -> None:
    """A graph file with no manifest, so the freshness path is reached."""
    (root / "graph-out").mkdir(exist_ok=True)
    (root / "graph-out" / "graph.json").write_text("{}", encoding="utf-8")


def test_session_start_distinguishes_timeout_from_inconclusive(tmp_path: Path, monkeypatch) -> None:
    """#24: a check that never finishes and a check that ran and could not tell
    both collapsed to the identical 'unknown' message. The timeout case is the
    one most likely to coincide with a real STALE -- a slow check suggests a
    big or cold repo -- so it must not read the same."""
    import graphite.agent_hooks as hooks

    monkeypatch.setattr(hooks, "_FRESHNESS_BUDGET_SECONDS", 0.05)

    def _never_returns(root, cfg):
        import time

        time.sleep(5.0)
        return {"stale": False}

    monkeypatch.setattr(hooks, "check_graph_freshness", _never_returns)
    _graph_only(tmp_path)

    ctx = handle_session_start(_payload(tmp_path))["hookSpecificOutput"]["additionalContext"]

    assert "did not finish" in ctx
    assert "0.05s" in ctx


def test_session_start_inconclusive_check_says_it_ran(tmp_path: Path, monkeypatch) -> None:
    """The other half of #24: a check that RAN and raised must say so, rather
    than borrowing the timeout wording."""
    import graphite.agent_hooks as hooks

    def _raises(root, cfg):
        raise RuntimeError("boom")

    monkeypatch.setattr(hooks, "check_graph_freshness", _raises)
    _graph_only(tmp_path)

    ctx = handle_session_start(_payload(tmp_path))["hookSpecificOutput"]["additionalContext"]

    assert "could not determine" in ctx
    assert "did not finish" not in ctx


def test_session_start_stale_message_carries_the_reason(tmp_path: Path, monkeypatch) -> None:
    """#24's second defect: only `stale` survived out of check_graph_freshness's
    status dict, so STALE could never say WHY -- forcing a second manual
    `graphite check .` just to learn it was an engine change."""
    import graphite.agent_hooks as hooks

    monkeypatch.setattr(
        hooks, "check_graph_freshness",
        lambda root, cfg: {"stale": True, "reason": "engine_changed"},
    )
    _graph_only(tmp_path)

    ctx = handle_session_start(_payload(tmp_path))["hookSpecificOutput"]["additionalContext"]

    assert "STALE" in ctx
    assert "engine_changed" in ctx


def test_session_start_stale_without_a_reason_still_reports_stale(tmp_path: Path, monkeypatch) -> None:
    """A reason is threaded when present and must never become load-bearing:
    absent one, STALE still has to be reported."""
    import graphite.agent_hooks as hooks

    monkeypatch.setattr(hooks, "check_graph_freshness", lambda root, cfg: {"stale": True})
    _graph_only(tmp_path)

    ctx = handle_session_start(_payload(tmp_path))["hookSpecificOutput"]["additionalContext"]

    assert "STALE" in ctx
    assert "python -P -m graphite build ." in ctx


# --------------------------------------------------------------- bash route --
# The reported bypass (2026-07-31): the PreToolUse matcher was "Grep|Glob", so
# `grep` run through the Bash tool never reached this hook at all. Two consumer
# agents independently reported using that route for cross-file searches.


def _bash_payload(root: Path, command: str) -> dict:
    return {"cwd": str(root), "tool_name": "Bash", "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn target_symbol .",
        "grep -rln 'target_symbol' src/",
        "rg target_symbol",
        "rg -n --hidden target_symbol .",
        "git grep target_symbol",
        "egrep -r target_symbol .",
        "cd subdir && grep -rn target_symbol .",
        "ls; grep -rn target_symbol .",
    ],
)
def test_strict_denies_cross_file_search_run_through_bash(built_repo: Path, command: str) -> None:
    out = handle_pre_tool_use(_bash_payload(built_repo, command), "strict")

    hook = out["hookSpecificOutput"]
    assert hook["permissionDecision"] == "deny"
    assert "target_symbol" in hook["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "ls | grep target_symbol",
        "cat alpha.py | grep -n target_symbol",
        'python -m graphite query "callers target_symbol" | grep name',
        "git log --oneline | grep target_symbol",
    ],
)
def test_search_downstream_of_a_pipe_is_filtering_not_searching(built_repo: Path, command: str) -> None:
    """`... | grep x` filters another command's output. Denying it would break
    the graph queries this hook exists to encourage -- the graphite commands in
    the denial message are themselves piped into grep constantly."""
    out = handle_pre_tool_use(_bash_payload(built_repo, command), "strict")

    assert out is None or "permissionDecision" not in out.get("hookSpecificOutput", {})


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ("grep -n target_symbol alpha.py 2>/dev/null", "redirection operands are not paths"),
        ("grep -n target_symbol alpha.py >out.txt", "redirect target is not a search path"),
        ("grep -n target_symbol -A 5 alpha.py", "a separated flag VALUE is not a path"),
        ("grep -n target_symbol -m 1 alpha.py", "same, for -m"),
        ("grep -n target_symbol -A 5 alpha.py 2>/dev/null", "both at once"),
    ],
)
def test_strict_allows_a_single_file_search_despite_shell_noise(
    built_repo: Path, command: str, why: str
) -> None:
    """The single-file exemption has to survive ordinary shell syntax.

    `_bash_search_pattern` took every non-flag token as a path argument, so
    `2>/dev/null` contributed `2`, `>` and `/dev/null`, and `-A 5` contributed
    `5`. `_is_single_file_scope` requires EVERY named path to be an existing
    file, so one such token flipped it to False and a genuinely single-file
    search was denied -- while the denial text told the reader that "literal
    text searches scoped to a single file path are always allowed".

    Measured, not theorised: `grep -E "..." file 2>/dev/null | head` parsed to
    paths `['file', '2', '>', '/dev/null']`.
    """
    out = handle_pre_tool_use(_bash_payload(built_repo, command), "strict")

    decision = (out or {}).get("hookSpecificOutput", {}).get("permissionDecision")
    assert decision != "deny", f"{why}: {command}"


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn target_symbol . 2>/dev/null",
        "grep -rn target_symbol src/ -A 5",
        "grep -rn target_symbol . >out.txt 2>&1",
    ],
)
def test_shell_noise_is_not_a_bypass_for_a_cross_file_search(
    built_repo: Path, command: str
) -> None:
    """The falsifiability half. Ignoring redirections and flag values must not
    become a way to launder a directory-scoped search past the gate -- if these
    stopped denying, the fix would have removed the rule rather than repaired
    it."""
    out = handle_pre_tool_use(_bash_payload(built_repo, command), "strict")

    assert out["hookSpecificOutput"].get("permissionDecision") == "deny", command


def test_uppercase_regex_mode_flag_is_not_read_as_the_pattern(built_repo: Path) -> None:
    """`-E` is extended-regex MODE and takes no value; `-e`'s value IS the
    pattern. The lookup lowercased every token, so `-E` matched `-e` and
    `grep -E -i PAT .` read `-i` as the pattern -- which matches no graph symbol,
    so the search was allowed through. That direction fails open, so it cost
    enforcement rather than causing false denials, and nothing caught it.
    """
    out = handle_pre_tool_use(
        _bash_payload(built_repo, "grep -E -i target_symbol ."), "strict"
    )

    assert out["hookSpecificOutput"].get("permissionDecision") == "deny"
    assert "target_symbol" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_strict_allows_a_search_outside_the_repository(
    built_repo: Path, tmp_path_factory
) -> None:
    """The graph describes THIS repo. A search rooted somewhere else is not a
    question the graph could answer, so denying it directs the reader to a tool
    that has nothing to say -- and the message names symbols from a repo the
    search never touched.

    Found by the hook firing on a scratchpad file, where the *pattern* happened
    to contain `START` (matching `daemon_start`). The matcher never considered
    that the target was outside the repository at all.
    """
    outside = tmp_path_factory.mktemp("outside-the-repo")
    (outside / "notes.txt").write_text("target_symbol appears here\n", encoding="utf-8")

    out = handle_pre_tool_use(
        _bash_payload(built_repo, f"grep -rn target_symbol {outside.as_posix()}"), "strict"
    )

    decision = (out or {}).get("hookSpecificOutput", {}).get("permissionDecision")
    assert decision != "deny"


@pytest.mark.parametrize(
    "command",
    ["git status", "pytest -q", "python -m graphite build .", "ls -la", "cat alpha.py"],
)
def test_ordinary_bash_passes_through_silently(built_repo: Path, command: str) -> None:
    """Not even a reminder. The hook fires on EVERY Bash call once the matcher
    covers Bash, so nagging non-searches is how a real warning gets ignored."""
    assert handle_pre_tool_use(_bash_payload(built_repo, command), "strict") is None


def test_bash_search_scoped_to_one_existing_file_is_allowed(built_repo: Path) -> None:
    out = handle_pre_tool_use(_bash_payload(built_repo, "grep -n target_symbol alpha.py"), "strict")

    assert out is None or "permissionDecision" not in out.get("hookSpecificOutput", {})


def test_bash_search_for_unknown_token_is_not_denied(built_repo: Path) -> None:
    out = handle_pre_tool_use(_bash_payload(built_repo, "grep -rn no_such_symbol_here ."), "strict")

    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_bash_route_is_silent_without_a_graph(tmp_path: Path) -> None:
    assert handle_pre_tool_use(_bash_payload(tmp_path, "grep -rn x ."), "strict") is None


def test_malformed_bash_command_fails_open(built_repo: Path) -> None:
    """An unbalanced quote must never break the user's shell."""
    assert handle_pre_tool_use(_bash_payload(built_repo, "grep -rn 'unclosed"), "strict") is None


# --------------------------------------------------- powershell / Select-String --
# Same bypass, second shell. The PowerShell tool is a separate tool name, so it
# needs the same matcher entry; Select-String is its grep.


def _ps_payload(root: Path, command: str) -> dict:
    return {"cwd": str(root), "tool_name": "PowerShell", "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        "Select-String -Pattern target_symbol -Path .",
        "Select-String target_symbol *.py",
        "sls target_symbol",
        "SELECT-STRING -Pattern target_symbol -Path .",
        "Get-Content x; Select-String -Pattern target_symbol -Path .",
    ],
)
def test_strict_denies_select_string_through_powershell(built_repo: Path, command: str) -> None:
    out = handle_pre_tool_use(_ps_payload(built_repo, command), "strict")

    hook = out["hookSpecificOutput"]
    assert hook["permissionDecision"] == "deny"
    assert "target_symbol" in hook["permissionDecisionReason"]


def test_named_pattern_parameter_is_read_even_when_path_comes_first(built_repo: Path) -> None:
    """`-Path . -Pattern x` puts a non-flag token (the path) before the pattern.
    Taking the first positional would read the path and silently allow the
    search, so -Pattern is honoured explicitly."""
    out = handle_pre_tool_use(
        _ps_payload(built_repo, "Select-String -Path . -Pattern target_symbol"), "strict"
    )

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_grep_dash_e_pattern_is_read_explicitly(built_repo: Path) -> None:
    """Same hazard on the bash side: `grep -e PAT path`."""
    out = handle_pre_tool_use(_bash_payload(built_repo, "grep -r -e target_symbol ."), "strict")

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git log | sls target_symbol",
        # A listing handed to `Select-String` is a search of its files (#84); the
        # same listing made into text is a filter again.
        "Get-ChildItem -Recurse -Name | Select-String target_symbol",
    ],
)
def test_select_string_downstream_of_a_pipe_is_filtering(built_repo: Path, command: str) -> None:
    out = handle_pre_tool_use(_ps_payload(built_repo, command), "strict")

    assert out is None or "permissionDecision" not in out.get("hookSpecificOutput", {})


@pytest.mark.parametrize("command", ["Get-ChildItem", "git status", "pytest -q"])
def test_ordinary_powershell_passes_through_silently(built_repo: Path, command: str) -> None:
    assert handle_pre_tool_use(_ps_payload(built_repo, command), "strict") is None


def test_select_string_scoped_to_one_file_is_allowed(built_repo: Path) -> None:
    out = handle_pre_tool_use(
        _ps_payload(built_repo, "Select-String -Pattern target_symbol -Path alpha.py"), "strict"
    )

    assert out is None or "permissionDecision" not in out.get("hookSpecificOutput", {})


def test_filename_lookups_are_never_denied(built_repo: Path) -> None:
    """The contract explicitly allows filename lookups -- `find -name` is not a
    cross-file content search and must not be treated as one."""
    out = handle_pre_tool_use(_bash_payload(built_repo, "find . -name 'target_symbol*'"), "strict")

    assert out is None or "permissionDecision" not in out.get("hookSpecificOutput", {})


# ------------------------------------------- literal searches the gate refused (#72) --
# The strict gate refused searches for directory names, filenames and plain words
# because one fragment of the pattern matched a node in the graph. Each mechanism
# below has its own arm and its own deny control: an arm that starts to allow by
# removing the rule, instead of repairing it, turns a control red.


def _decision(out: dict | None) -> str:
    return (out or {}).get("hookSpecificOutput", {}).get("permissionDecision", "allow")


@pytest.fixture(autouse=True)
def _no_ambient_search_options(monkeypatch) -> None:
    """The gate reads these from its environment. A developer's own ripgrep
    config must not decide what the arms below assert."""
    for name in ("RIPGREP_CONFIG_PATH", "GREP_OPTIONS", "CDPATH"):
        monkeypatch.delenv(name, raising=False)


_LITERAL_REPO_FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": (
        "import json\n\n\n"
        "def dependents(x):\n    return json.dumps(x)\n\n\n"
        "def check():\n    return dependents(1)\n\n\n"
        "def run():\n    return check()\n\n\n"
        "def done():\n    return run()\n\n\n"
        "def out():\n    return done()\n\n\n"
        "def graph():\n    return out()\n"
    ),
    "src/pkg/channel.py": "class Ledger:\n    pass\n\n\ndef round(x):\n    return x\n",
    "tests/test_consume.py": "class Out:\n    pass\n\n\ndef test_x():\n    return Out()\n",
    "examples/demo.py": "VALUE = 1\n",
    "docs/schemas/round.schema.json": '{"title": "round"}\n',
    "docs/notes.md": "A round is one message.\n",
}


@pytest.fixture(scope="module")
def literal_repo(tmp_path_factory) -> Path:
    """Symbols named like ordinary words, a test-local class, docs with no code.

    Built once: the arms below only read it, and there are several dozen. A
    module fixture is set up before the per-test state isolation in conftest,
    so the build gets its own state directory here.
    """
    from graphite import activation
    from graphite.cli import main

    root = tmp_path_factory.mktemp("literal-repo")
    for rel, text in _LITERAL_REPO_FILES.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(activation.ENV_STATE_DIR, str(tmp_path_factory.mktemp("literal-repo-state")))
        patch.chdir(root)  # cmd_build writes cfg.output_dir relative to CWD
        assert main(["build", "."]) == 0
    return root


def test_a_real_function_is_still_refused_over_a_source_directory(literal_repo: Path) -> None:
    """The deny control every arm below is read against (round 312's `dependents`)."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, "dependents", path="src/"), "strict")

    assert _decision(out) == "deny"
    assert "src_pkg_core_py_dependents" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_an_import_placeholder_is_not_a_symbol_of_this_repo(literal_repo: Path) -> None:
    """`json` is in the graph only as the target of `import json`: a placeholder
    with no kind and no source file. Nothing in this repository defines it, so
    the graph has no callers to offer and the search is for a plain word."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, "json", path="src/"), "strict")

    assert _decision(out) == "allow"


def test_an_unresolved_call_placeholder_is_not_a_symbol_either(literal_repo: Path) -> None:
    """`json.dumps(x)` leaves a second placeholder, named by its own id."""
    out = handle_pre_tool_use(
        _grep_payload(literal_repo, "src_pkg_core_py_json_dumps", path="src/"), "strict"
    )

    assert _decision(out) == "allow"


def test_a_directory_with_no_code_is_searched_as_text(literal_repo: Path) -> None:
    """`round` is a function in `src/`. `docs/` holds JSON and Markdown only: no
    definition and no call site lives there, so the graph has nothing to say
    about a word found in it."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, "round", path="docs/"), "strict")

    assert _decision(out) == "allow"


@pytest.mark.parametrize("path", ["src/", "examples/", ".", None])
def test_the_same_word_is_still_refused_where_code_lives(literal_repo: Path, path: str | None) -> None:
    """`examples/` holds one Python file that defines nothing: still code the
    graph models. No path at all is the whole repository."""
    tool_input = {} if path is None else {"path": path}
    out = handle_pre_tool_use(_grep_payload(literal_repo, "round", **tool_input), "strict")

    assert _decision(out) == "deny", path


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("grep -rn round docs/", "allow"),
        ("grep -rn round docs/schemas docs/notes.md", "allow"),
        ("grep -rn round docs/ src/", "deny"),
        ("grep -rn round docs/ examples/demo.py src/pkg", "deny"),
    ],
)
def test_every_directory_searched_must_be_free_of_code(
    literal_repo: Path, command: str, expected: str
) -> None:
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


@pytest.mark.parametrize(
    "command",
    ["grep -rn round src/*.py", "grep -rn round $DOCS", "grep -rn round docs/*.md", "grep -rn round nosuchdir/"],
)
def test_a_path_that_does_not_exist_gets_no_exemption(literal_repo: Path, command: str) -> None:
    """A glob or a shell variable reaches the hook unexpanded, so what it will
    match is unknown. Reading "no code under a path that is not there" as "no
    code" would let `src/*.py` through."""
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "deny", command


def test_a_directory_outside_the_repo_holds_none_of_its_code(
    literal_repo: Path, tmp_path_factory
) -> None:
    """Searched together with `docs/`, a scratch directory adds no code."""
    outside = tmp_path_factory.mktemp("outside-the-repo")
    (outside / "logs").mkdir()

    command = f"grep -rn round {(outside / 'logs').as_posix()} docs/"
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "allow"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # a directory the repository lies under holds all of its code
        ("grep -rn round docs/ ..", "deny"),
        ("grep -rn round docs/ ../..", "deny"),
        ("grep -rn round docs/ {parent}", "deny"),
        ("grep -rn round ..", "deny"),
        ("grep -rn round {parent}", "deny"),
        ("rg round ../..", "deny"),
        # a directory beside the repository holds none of it
        ("grep -rn round docs/ ../{beside}", "allow"),
        ("grep -rn round ../{beside}", "allow"),
        ("grep -rn round {parent}/{beside}", "allow"),
    ],
)
def test_a_directory_above_the_repository_is_not_outside_it(
    literal_repo: Path, tmp_path_factory, command: str, expected: str
) -> None:
    """`..` holds the whole repository, so a search rooted there is a
    whole-repo search. Read as "outside", it let a symbol search through, alone
    and beside a directory with no code in it."""
    beside = literal_repo.parent / "beside-the-repo"
    beside.mkdir(exist_ok=True)
    command = command.format(parent=literal_repo.parent.as_posix(), beside=beside.name)

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


def test_the_grep_tool_cannot_search_from_above_the_repository_either(literal_repo: Path) -> None:
    out = handle_pre_tool_use(_grep_payload(literal_repo, "round", path=".."), "strict")

    assert _decision(out) == "deny"


def test_a_path_is_placed_against_the_repository_case_folded(tmp_path: Path) -> None:
    """A case-insensitive filesystem opens `/USERS/ME/REPO/src` as the repo's
    own `src`. Compared exactly, that spelling read as a directory elsewhere.
    The repository here does not exist, so no filesystem corrects the case and
    the arm means the same on every platform."""
    from graphite.agent_hooks import _repo_scope

    repo = tmp_path.resolve() / "nope" / "repo"
    other_case = Path(str(repo).swapcase())

    assert _repo_scope(repo, other_case / "SRC" / "Pkg") == "src/pkg"
    assert _repo_scope(repo, other_case) == "."
    assert _repo_scope(repo, other_case.parent) == "."
    assert _repo_scope(repo, other_case.parent / "other") is None
    assert _repo_scope(repo, other_case.parent / "repository") is None  # shares a prefix, not a parent
    assert _repo_scope(repo, other_case.parent / "re") is None  # a prefix of the name, not a directory above


def test_a_definition_in_a_file_of_no_known_language_still_counts_as_code(tmp_path: Path) -> None:
    """Which files hold code is read from the extension, and a document has a
    file node and nothing else. If the graph ever holds a function in a file
    whose extension is not listed, the directory is not free of code."""
    from graphite.agent_hooks import _holds_no_code
    from graphite.graph import build_graph

    (tmp_path / "bin").mkdir()
    (tmp_path / "docs").mkdir()
    graph = build_graph(
        [
            {"id": "bin_tool", "kind": "file", "name": "tool", "source_file": "bin/tool"},
            {"id": "bin_tool_main", "kind": "function", "name": "main", "source_file": "bin/tool"},
            {"id": "docs_notes_md", "kind": "file", "name": "notes.md", "source_file": "docs/notes.md"},
        ],
        [],
    )

    assert _holds_no_code(tmp_path, ["bin"], graph) is False
    assert _holds_no_code(tmp_path, ["docs"], graph) is True


def test_a_code_directory_named_in_another_case_still_counts_its_code(
    literal_repo: Path, tmp_path: Path
) -> None:
    """A case-insensitive filesystem opens `SRC/` as `src/`. The graph records
    `src/pkg/...`, so comparing the two spellings exactly would find "no code"
    under a directory full of it. The directory is renamed, in a copy, so the
    arm means the same thing on a case-sensitive filesystem."""
    repo = tmp_path / "repo"
    shutil.copytree(literal_repo, repo)
    (repo / "src").rename(repo / "SRC")

    out = handle_pre_tool_use(_bash_payload(repo, "grep -rn round SRC/"), "strict")

    assert _decision(out) == "deny"


def test_a_word_in_another_case_is_not_the_symbol(literal_repo: Path) -> None:
    """`DONE` in a log line is not the function `done`. The Grep tool matches
    case exactly unless told otherwise, so the search cannot even find the
    function: it is a search for a word."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, "DONE", path="src/"), "strict")

    assert _decision(out) == "allow"


def test_a_grep_that_ignores_case_matches_the_symbol_in_any_case(literal_repo: Path) -> None:
    payload = _grep_payload(literal_repo, "DONE", path="src/", **{"-i": True})

    out = handle_pre_tool_use(payload, "strict")

    assert _decision(out) == "deny"
    assert "src_pkg_core_py_done" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        # the pattern itself turns folding on, so the search finds `done`
        ("(?i)DONE", "deny"),
        ("(?si)DONE", "deny"),
        ("(?i:DONE)", "deny"),
        # a flag group that does not: `s` only, or `i` switched off
        ("(?s)DONE", "allow"),
        ("(?-i)DONE", "allow"),
    ],
)
def test_an_inline_flag_folds_case_for_the_grep_tool_as_well(
    literal_repo: Path, pattern: str, expected: str
) -> None:
    """Measured on the Grep tool: `ledger` does not find `class Ledger:`, and
    `(?i)ledger` does. The inline flag was read on the shell route only, so the
    same search passed here and was refused there."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, pattern, path="src/"), "strict")

    assert _decision(out) == expected, pattern


@pytest.mark.parametrize(("flag", "expected"), [("true", "deny"), (1, "deny"), (False, "allow"), (None, "allow")])
def test_a_case_flag_the_gate_cannot_read_is_taken_as_folding(
    literal_repo: Path, flag: object, expected: str
) -> None:
    """`-i` is a boolean. Any other value that is not plainly "off" folds:
    unsure refuses more, never less."""
    payload = _grep_payload(literal_repo, "DONE", path="src/", **{"-i": flag})

    out = handle_pre_tool_use(payload, "strict")

    assert _decision(out) == expected, flag


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # the search matches case exactly, and so does the symbol check
        ("grep -rn DONE src/", "allow"),
        ("grep -rn -E 'group\\]Run .*finished' src/", "allow"),
        ("rg DONE src/", "allow"),
        ("git grep DONE", "allow"),
        ("grep -rn -- DONE src/", "allow"),  # `--` ends the options; it abbreviates none
        ("grep -rn ledger src/", "allow"),  # the class is `Ledger`
        ("grep -rn done src/", "deny"),
        ("grep -rn Ledger src/", "deny"),
        ("grep -rn 'Done\\|done' src/", "deny"),
        # the search folds case, so a symbol in any case is what it would find
        ("grep -rni DONE src/", "deny"),
        ("grep -rn -i DONE src/", "deny"),
        ("grep -rn --ignore-case DONE src/", "deny"),
        ("grep -rn --ignore DONE src/", "deny"),
        ("grep -rny DONE src/", "deny"),
        ("grep -rnP '(?i)DONE' src/", "deny"),
        ("git grep -i DONE", "deny"),
        ("rg -i DONE src/", "deny"),
        ("rg --smart-case DONE src/", "deny"),
        ("rg -S DONE src/", "deny"),
        # tools whose case rules are not modelled fold, as every tool did before
        ("ag DONE src/", "deny"),
        ("ack DONE src/", "deny"),
    ],
)
def test_the_symbol_check_folds_case_only_when_the_search_does(
    literal_repo: Path, command: str, expected: str
) -> None:
    """Folding is a property of the search, not of the gate. Where it is not
    known, the gate folds: that refuses more, never less."""
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


@pytest.mark.parametrize(
    "command",
    [
        "Select-String -Pattern DONE -Path src",
        "sls DONE src",
        "Select-String -Pattern DONE -Path src -CaseSensitive",
    ],
)
def test_select_string_is_treated_as_folding_case(literal_repo: Path, command: str) -> None:
    """`Select-String` ignores case unless told otherwise. `-CaseSensitive` is
    not modelled, so that search keeps the refusal it had."""
    out = handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")

    assert _decision(out) == "deny", command


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        # each bare word is a function in `src/`, so each is refused on its own
        ("graph", "deny"),
        ("out", "deny"),
        ("check", "deny"),
        # kebab-case names and command-line options
        ("graph-out", "allow"),
        ("--check", "allow"),
        ("pre-check-run", "allow"),
        # a path
        ("src/pkg/check", "allow"),
        ("graph/", "allow"),
        ("check\\/run", "allow"),
        # a function's name directly before a slash, with more of the path after it
        ("check/run", "allow"),
        # a file's name, with the dot escaped or not
        ("graph\\.json", "allow"),
        ("graph.json", "allow"),
        ("check\\.py", "allow"),
        ("zzqx|graph\\.json", "allow"),
        ("dependents|graph\\.json", "deny"),
        # not a literal: the hyphen is optional or part of an arrow, so the text
        # this finds still includes the bare name
        ("check-?", "deny"),
        ("check->", "deny"),
        ("->check", "deny"),
        # member access, not a file's name. `attr` is no symbol, so only the
        # stem `dependents` can refuse the first of these
        ("dependents\\.attr", "deny"),
        ("dependents\\.run", "deny"),
        ("self\\.check\\(", "deny"),
        ("graph\\.jsonify", "deny"),
    ],
)
def test_a_fragment_of_a_literal_is_not_judged_alone(
    literal_repo: Path, pattern: str, expected: str
) -> None:
    """`graph-out` is a directory and `graph\\.json` a file. Neither is the
    function `graph`, though each contains its name. A fragment is skipped only
    where the text matched must carry the joining character, so the search
    cannot be finding the bare symbol."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, pattern, path="src/"), "strict")

    assert _decision(out) == expected, pattern


# --------------------------------- a phrase is literal text, not a symbol (331) --
# The gate refused a search for a PHRASE because one of its words happened to
# be a name this repo defines. `the parser tree` is a search for that phrase;
# it cannot find the function `parser`. Whether it was refused depended on
# where the word fell in the sentence: `Send Test Email` passed and `email
# you` did not, because the comparison is case-exact (round 331).
#
# The rule that already skips a piece of a path, a file's name or a hyphenated
# option is the same one: a fragment of a longer literal is not judged alone.
# A required space beside a word is that kind of joining character. Each arm
# below has its own deny control, so an arm that starts to allow by removing
# the rule, instead of repairing it, turns a control red.


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        # the deny control: the bare name is the search
        ("dependents", "deny"),
        # prose that contains a name this repo defines
        ("the dependents call", "allow"),
        ("dependents and check", "allow"),
        ("check the round", "allow"),
        ("round one message", "allow"),
        ("out of the graph", "allow"),
        # a definition is NOT a phrase: the word after `def` is the name being
        # defined, so `def dependents` asks where `dependents` is defined --
        # the question the graph answers. Round 331 first let it through as
        # prose; the keywords are below, each with its own allow control.
        ("def dependents", "deny"),
        # a space that is not interior does not join: it cannot be added to
        # any pattern to smuggle a bare name past the gate
        ("dependents ", "deny"),
        (" dependents", "deny"),
        # a space at the edge of a branch, a group or an anchor is the same
        # space at the edge of the search: `dependents |zzqx` is the first
        # branch `dependents `, and `zzqx| dependents` is the second branch
        # ` dependents`
        ("dependents |zzqx", "deny"),
        ("zzqx| dependents", "deny"),
        ("(dependents )", "deny"),
        ("( dependents)", "deny"),
        ("^dependents $", "deny"),
        # a space that may be absent is not a joining character either
        ("dependents ?x", "deny"),
        ("dependents *x", "deny"),
        ("dependents +x", "deny"),
        ("dependents {0,2}x", "deny"),
        # a quantifier this hook cannot parse, in the dialect that has it:
        # BRE writes the optional `?` escaped, and ERE accepts `{,n}`
        ("dependents \\?(", "deny"),
        ("dependents \\{0,1\\}x", "deny"),
        ("dependents {,1}x", "deny"),
        # an escape is an operator, not a space the matched text must carry
        ("dependents\\sx", "deny"),
        ("\\bdependents\\b", "deny"),
        ("^\\s*def\\s+dependents\\b", "deny"),
        # one branch is judged on its own: the other is a phrase
        ("dependents|the check", "deny"),
        ("zzqx|the check", "allow"),
        # a call is not a phrase
        ("dependents(", "deny"),
    ],
)
def test_a_phrase_is_not_judged_for_the_name_it_contains(
    literal_repo: Path, pattern: str, expected: str
) -> None:
    """A space the matched text must carry makes the word beside it a fragment
    of a longer literal, so the search is for the phrase and not for the name."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, pattern, path="src/"), "strict")

    assert _decision(out) == expected, pattern


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("grep -rn 'the dependents call' src/", "allow"),
        ("grep -rnE 'dependents and check' src/", "allow"),
        ("grep -rn 'dependents' src/", "deny"),
        ("rg 'the dependents call' src/", "allow"),
        ("rg 'dependents' src/", "deny"),
        # the edge of a branch and the edge of a group, on the shell route
        ("grep -rn 'dependents |zzqx' src/", "deny"),
        ("grep -rn 'zzqx| dependents' src/", "deny"),
        ("grep -rnE '(dependents )' src/", "deny"),
        # BRE writes the optional quantifier escaped, and ERE accepts `{,n}`.
        # Plain `grep` is BRE, so `\\?` there makes the space optional and the
        # pattern still matches the bare name.
        ("grep -rn 'dependents \\?(' src/", "deny"),
        ("grep -rn 'dependents \\{0,1\\}(' src/", "deny"),
        ("grep -rnE 'dependents {,1}(' src/", "deny"),
    ],
)
def test_a_phrase_is_not_judged_in_a_shell_search_either(
    literal_repo: Path, command: str, expected: str
) -> None:
    """The shell route reads the same pattern and must reach the same verdict."""
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Select-String -Pattern 'the dependents call' -Path src/", "allow"),
        ("Select-String -Pattern 'dependents' -Path src/", "deny"),
    ],
)
def test_a_phrase_is_not_judged_in_a_powershell_search_either(
    literal_repo: Path, command: str, expected: str
) -> None:
    """PowerShell is a third route, and it reads the same pattern."""
    out = handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


# ------------------------- a definition is not a phrase (round 331 follow-up) --
# The phrase rule excuses a word beside a required space, and `def dependents`
# has one, so it was let through as prose. But the word after a definition
# keyword is the NAME BEING DEFINED: the search asks where `dependents` is
# defined, which is the question the graph answers. So a name that follows a
# keyword across a required space is judged as if the space were not there.
#
# Every keyword has its own allow control, `<keyword>x dependents`: the same
# letters, but not the whole word. An implementation that matched a keyword
# as a substring, or that dropped the phrase rule altogether, turns that
# control red rather than passing every deny arm by accident.

_DEFINITION_KEYWORDS = (
    "def", "class", "function", "fn", "func", "struct", "enum", "trait",
    "impl", "interface", "type", "const", "let", "var",
)


@pytest.mark.parametrize("keyword", _DEFINITION_KEYWORDS)
def test_the_name_after_a_definition_keyword_is_judged(
    literal_repo: Path, keyword: str
) -> None:
    out = handle_pre_tool_use(
        _grep_payload(literal_repo, f"{keyword} dependents", path="src/"), "strict"
    )

    assert _decision(out) == "deny", keyword


@pytest.mark.parametrize("keyword", _DEFINITION_KEYWORDS)
def test_a_word_that_only_contains_a_keyword_is_still_prose(
    literal_repo: Path, keyword: str
) -> None:
    out = handle_pre_tool_use(
        _grep_payload(literal_repo, f"{keyword}x dependents", path="src/"), "strict"
    )

    assert _decision(out) == "allow", keyword


@pytest.mark.parametrize(
    ("pattern", "expected", "fold"),
    [
        # the keyword need not start the pattern
        ("async def dependents", "deny", False),
        ("pub fn dependents", "deny", False),
        ("export function dependents", "deny", False),
        ("the def dependents", "deny", False),
        # a run of spaces, or a tab, is the same required space
        ("def  dependents", "deny", False),
        ("def\tdependents", "deny", False),
        # an escape before the keyword is an operator, not part of the word
        ("\\bdef dependents", "deny", False),
        # an alternation before the keyword does not hide it
        ("zzqx|def dependents", "deny", False),
        # the keyword is matched as written unless the search folds case:
        # `Def dependents` cannot match `def dependents` in code
        ("Def dependents", "allow", False),
        ("DEF dependents", "deny", True),
        # a keyword AFTER the name defines nothing
        ("dependents def", "allow", False),
        # a word that ends in a keyword is not the keyword
        ("undef dependents", "allow", False),
        # the price, stated: prose that happens to put a keyword before a
        # name this repo defines is refused. The refusal points at the graph,
        # which can answer it, and refusing is the direction this hook takes.
        ("type check", "deny", False),
        # a keyword before a word the repo does not define changes nothing
        ("def zzqx", "allow", False),
    ],
)
def test_a_definition_keyword_is_read_where_it_stands(
    literal_repo: Path, pattern: str, expected: str, fold: bool
) -> None:
    extra = {"-i": True} if fold else {}
    out = handle_pre_tool_use(_grep_payload(literal_repo, pattern, path="src/", **extra), "strict")

    assert _decision(out) == expected, pattern


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("grep -rn 'def dependents' src/", "deny"),
        ("grep -rnE 'class dependents' src/", "deny"),
        ("rg 'fn dependents' src/", "deny"),
        ("grep -rn 'defx dependents' src/", "allow"),
        ("Select-String -Pattern 'def dependents' -Path src/", "deny"),
        ("Select-String -Pattern 'defx dependents' -Path src/", "allow"),
    ],
)
def test_a_definition_keyword_is_read_on_every_route(
    literal_repo: Path, command: str, expected: str
) -> None:
    """The shell and PowerShell routes read the same pattern and must reach
    the same verdict as the Grep tool."""
    payload = (
        _ps_payload(literal_repo, command)
        if command.startswith("Select-String")
        else _bash_payload(literal_repo, command)
    )
    out = handle_pre_tool_use(payload, "strict")

    assert _decision(out) == expected, command


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn 'the dependents call' src/ ; grep -rn dependents src/",
        "grep -rn 'the dependents call' src/ && grep -rn check src/",
    ],
)
def test_a_phrase_does_not_excuse_another_search_in_the_same_command(
    literal_repo: Path, command: str
) -> None:
    """One refused search refuses the command. A phrase beside it changes
    nothing."""
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "deny", command


def test_a_phrase_search_still_reports_the_graph_first_reminder(literal_repo: Path) -> None:
    """A phrase is allowed, and the advisory still reaches the agent: the graph
    is the way to answer a relationship question, and this search is not one."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, "the dependents call", path="src/"), "strict")

    hook = out["hookSpecificOutput"]
    assert "permissionDecision" not in hook
    assert "graph-first" in hook["additionalContext"]


# ------------------------- a qualified member the graph cannot answer for (332) --
# The gate refused `CLIENT_SETTINGS\.put\(` because `put` is a property of a
# test mock's object literal -- a node nothing calls, so the route the refusal
# offers (`callers put`) answers with an empty list. The member was a call on
# something the graph does not model, and the graph had nothing to say about
# it.
#
# A member is exempt only when BOTH hold: the receiver is not something this
# repo defines, and nothing in this repo calls anything of that name. Either
# alone would undo an arm the table above already pins.


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        # the member has callers: the graph knows who calls it
        ("env\\.run\\(", "deny"),
        ("env\\.check\\(", "deny"),
        # the member has none, and the receiver is not a symbol of this repo:
        # the graph has no relationship to offer for it
        ("env\\.graph\\(", "allow"),
        ("env\\.round\\(", "allow"),
        # the receiver IS a symbol of this repo, so the dotted name is a
        # search for a member of something the graph does model
        ("round\\.out\\(", "deny"),
        ("dependents\\.attr\\(", "deny"),
        ("graph\\.jsonify", "deny"),
        # a bare word is still refused, including one nothing calls
        ("graph", "deny"),
        ("round", "deny"),
        # a word that appears bare somewhere is a search for the bare name too
        ("graph|env\\.graph\\(", "deny"),
    ],
)
def test_a_qualified_member_the_graph_cannot_answer_for_is_not_refused(
    literal_repo: Path, pattern: str, expected: str
) -> None:
    """A member of something this repo does not define, that nothing here
    calls, is not a symbol this search is about."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, pattern, path="src/"), "strict")

    assert _decision(out) == expected, pattern


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("grep -rn 'env\\.run\\(' src/", "deny"),
        ("grep -rn 'env\\.graph\\(' src/", "allow"),
        ("grep -rnE 'env\\.round\\(' src/", "allow"),
        ("grep -rnE 'round\\.out\\(' src/", "deny"),
    ],
)
def test_a_qualified_member_is_judged_the_same_on_the_shell_route(
    literal_repo: Path, command: str, expected: str
) -> None:
    """The shell route reads the same pattern and must reach the same verdict."""
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Select-String -Pattern 'env\\.run\\(' -Path src/", "deny"),
        ("Select-String -Pattern 'env\\.graph\\(' -Path src/", "allow"),
    ],
)
def test_a_qualified_member_is_judged_the_same_on_the_powershell_route(
    literal_repo: Path, command: str, expected: str
) -> None:
    """PowerShell is a third route, and it reads the same pattern."""
    out = handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


# ------------------------------------------- options the command line does not show --
# Measured: `GREP_OPTIONS=-i grep ledger` finds `class Ledger:` with the grep
# Git Bash ships, and `rg ledger` finds it once `RIPGREP_CONFIG_PATH` names a
# file holding `--ignore-case`. Neither shows in the command the hook reads.


@pytest.mark.parametrize(
    ("variable", "value", "command", "expected"),
    [
        ("RIPGREP_CONFIG_PATH", "ripgreprc", "rg DONE src/", "deny"),
        ("RIPGREP_CONFIG_PATH", "ripgreprc", "grep -rn DONE src/", "allow"),
        ("RIPGREP_CONFIG_PATH", "", "rg DONE src/", "allow"),  # ripgrep reads no config for an empty value
        ("GREP_OPTIONS", "-i", "grep -rn DONE src/", "deny"),
        ("GREP_OPTIONS", "-i", "egrep -rn DONE src/", "deny"),
        ("GREP_OPTIONS", "-i", "fgrep -rn DONE src/", "deny"),
        ("GREP_OPTIONS", "-i", "rg DONE src/", "allow"),
        ("GREP_OPTIONS", "", "grep -rn DONE src/", "allow"),
    ],
)
def test_a_search_tool_configured_from_the_environment_is_taken_as_folding(
    literal_repo: Path, monkeypatch, variable: str, value: str, command: str, expected: str
) -> None:
    """What the configuration says is not read. That it exists is enough to be
    unsure, and unsure folds."""
    monkeypatch.setenv(variable, value)

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, (variable, command)


@pytest.mark.parametrize(("variable", "expected"), [("RIPGREP_CONFIG_PATH", "deny"), ("GREP_OPTIONS", "allow")])
def test_the_grep_tool_is_taken_as_folding_while_ripgrep_is_configured(
    literal_repo: Path, monkeypatch, variable: str, expected: str
) -> None:
    """The Grep tool is built on ripgrep. Whether it reads ripgrep's config
    file was not measured, so while the variable is set it is not known to
    match case exactly, and unsure folds."""
    monkeypatch.setenv(variable, "set")

    out = handle_pre_tool_use(_grep_payload(literal_repo, "DONE", path="src/"), "strict")

    assert _decision(out) == expected, variable


def test_a_cd_is_not_followed_while_cdpath_is_set(literal_repo: Path, monkeypatch) -> None:
    """With `CDPATH` set, `cd docs` may land in a `docs` under one of its
    entries instead of `./docs`."""
    command = "cd docs && grep -rn round ."
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "allow"

    monkeypatch.setenv("CDPATH", str(literal_repo / "src"))

    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


# ------------------------------------------------ more than one search in a command --
# Only the first search of a command line was judged. Once a first search could
# earn an exemption, any search could ride through behind it.


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("grep -rn round docs/ ; grep -rn round src/", "deny"),
        ("grep -rn round docs/ && grep -rn round src/", "deny"),
        ("grep -rn round docs/ || rg round", "deny"),
        ("grep zzqx docs/notes.md ; grep -rn dependents src/", "deny"),
        ("grep -e zzqx docs/notes.md ; grep -rn dependents src/", "deny"),
        ("grep -rn zzqx src/ ; grep -rn zzqy src/ ; grep -rn dependents src/", "deny"),
        ("grep -rn dependents src/ ; grep zzqx docs/notes.md", "deny"),
        ("cd docs && grep -rn round . && grep -rn round ../src", "deny"),
        # a first command that is no search to judge: no pattern, an empty one, no word in it
        ("grep -c ; grep -rn dependents src/", "deny"),
        ("grep -rn '' src/ ; grep -rn dependents src/", "deny"),
        ("grep -rn '[0-9]+' src/ ; grep -rn dependents src/", "deny"),
        # every search passes on its own
        ("grep -rn round docs/ ; grep -rn round docs/schemas", "allow"),
        ("grep -n round docs/notes.md ; grep -rn zzqx src/", "allow"),
        ("cd docs && grep -rn round . && rg round schemas", "allow"),
    ],
)
def test_every_search_in_a_command_is_judged(literal_repo: Path, command: str, expected: str) -> None:
    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


def test_a_search_outside_the_repository_does_not_end_the_judging(
    literal_repo: Path, scratch: Path
) -> None:
    command = f"grep -rn check {scratch.as_posix()} ; grep -rn check src/"

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "deny"


def test_the_refusal_names_the_search_that_earned_it(literal_repo: Path) -> None:
    command = "grep -rn round docs/ ; grep -rn dependents src/"

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "src_pkg_core_py_dependents" in reason
    assert "'round'" not in reason


def test_the_graph_is_loaded_once_for_a_command_of_several_searches(
    literal_repo: Path, monkeypatch
) -> None:
    """Each search here reaches the graph: `round` is a symbol, and only the
    graph can say that `docs/` holds no code."""
    from graphite import agent_hooks

    loads: list[Path] = []
    real = agent_hooks._hook_graph

    def counting(root: Path):
        loads.append(root)
        return real(root)

    monkeypatch.setattr(agent_hooks, "_hook_graph", counting)
    command = "grep -rn round docs/ ; grep -rn round docs/schemas ; grep -rn round docs/"

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "allow"
    assert len(loads) == 1


# --------------------------------------------- a search after `cd` (channel round 318) --
# `cd <scratch> && grep check ci.log` reads one file outside the repository. The
# hook resolved `ci.log` against the repository root, found no such file there,
# and refused the search for a symbol named `check`.


@pytest.fixture()
def scratch(tmp_path_factory) -> Path:
    outside = tmp_path_factory.mktemp("outside-the-repo")
    (outside / "ci.log").write_text("##[group]Run pkg check --all\n", encoding="utf-8")
    return outside


@pytest.mark.parametrize(
    "command",
    [
        "cd {out} && grep -n check ci.log",
        "cd {out} && grep -n check ./ci.log",
        'cd "{out}" && grep -n check ci.log',
        "cd {out} && grep -rn check .",
        "cd {out} && rg check",
        "pushd {out} && grep -n check ci.log",
        "cd src && grep -n check pkg/core.py",
        "cd docs && grep -rn round schemas",
        "cd docs && cd schemas && grep -rn round .",
        "cd docs && rg round",
        # an assignment and a search leave the shell where it was
        "cd docs && LC_ALL=C && grep -rn round .",
        "cd docs && grep -c zzqx notes.md && grep -rn round .",
    ],
)
def test_a_path_after_cd_is_found_where_the_shell_will_find_it(
    literal_repo: Path, scratch: Path, command: str
) -> None:
    command = command.format(out=scratch.as_posix())

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "allow", command


@pytest.mark.parametrize(
    "command",
    [
        # the directory moved into holds code, or the path leads back into the repo
        "cd src && grep -rn check .",
        "cd src && rg check",
        "cd {out} && grep -rn check {repo}/src",
        "cd {out} && cd {repo} && grep -rn check src",
        # the search runs whether or not the `cd` worked
        "cd {out} ; grep -n check ci.log",
        "cd {out} || grep -n check ci.log",
        "cd {out} & grep -n check ci.log",
        "cd {out} | cat && grep -n check ci.log",
        "cd {out} && ls ; grep -n check ci.log",
        # where the `cd` leads is not known to the hook
        "cd $OUT && grep -rn check .",
        "cd ~ && grep -rn check .",
        "cd nosuchdir && grep -rn check .",
        "cd {out}/nosuchdir && grep -n check ci.log",
        "cd -P {out} && grep -rn check .",
        "cd {out} extra && grep -rn check .",
        "cd {out} && cd - && grep -rn check .",
        # a command the hook does not model may have moved the shell again
        "pushd docs && popd && grep -rn round .",
        "cd docs && builtin cd .. && grep -rn round .",
        "cd docs && source env.sh && grep -rn round .",
        "cd docs && ls && grep -rn round .",
        "cd {out} && ls && grep -n check ci.log",
        "cd {out} && ls | sort && grep -n check ci.log",
    ],
)
def test_a_cd_that_cannot_be_trusted_moves_nothing(
    literal_repo: Path, scratch: Path, command: str
) -> None:
    """Following a `cd` must not become a way out of the gate. Wherever the
    hook cannot be sure the search runs in the new directory, paths resolve
    against the repository root, as they did before."""
    command = command.format(out=scratch.as_posix(), repo=literal_repo.as_posix())

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == "deny", command


@pytest.mark.parametrize("name", ["-", "$OUT", "~"])
def test_a_directory_named_like_shell_syntax_is_not_the_cd_target(
    literal_repo: Path, tmp_path: Path, name: str
) -> None:
    """`cd -` goes back, `cd $OUT` and `cd ~` go wherever the shell expands them
    to. A directory in the repository that happens to carry such a name, with no
    code in it, is not where the search runs."""
    repo = tmp_path / "repo"
    shutil.copytree(literal_repo, repo)
    (repo / name).mkdir()

    out = handle_pre_tool_use(_bash_payload(repo, f"cd {name} && grep -rn check ."), "strict")

    assert _decision(out) == "deny"


def test_a_parent_path_after_cd_no_longer_reads_as_outside_the_repository(literal_repo: Path) -> None:
    """The same mistake in the other direction. From `docs/`, `..` is the
    repository root. Resolved against the root itself it was the directory
    above, so a whole-repo search for a symbol read as a search elsewhere and
    passed."""
    out = handle_pre_tool_use(_bash_payload(literal_repo, "cd docs && grep -rn round .."), "strict")

    assert _decision(out) == "deny"


@pytest.mark.parametrize(
    ("text", "msys", "expected"),
    [
        ("/c/Users/x", True, "C:/Users/x"),
        ("/d/work", True, "D:/work"),
        ("/c", True, "C:/"),
        ("/cache/x", True, "/cache/x"),  # a directory named `cache`, not drive C
        ("src/pkg", True, "src/pkg"),
        ("/c/Users/x", False, "/c/Users/x"),  # PowerShell, or any shell off Windows
    ],
)
def test_a_git_bash_drive_path_is_read_as_the_drive(text: str, msys: bool, expected: str) -> None:
    assert _shell_path(text, msys) == Path(expected)


def _git_bash(path: Path) -> str:
    """`C:\\Users\\x` the way Git Bash spells it: `/c/Users/x`."""
    return f"/{path.drive[0].lower()}{path.as_posix()[2:]}"


@pytest.mark.skipif(os.name != "nt", reason="Git Bash drive paths exist only on Windows")
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cd {out} && grep -n check ci.log", "allow"),
        ("grep -n check {out}/ci.log", "allow"),
        ("grep -rn check {out}", "allow"),
        # read as a path on the current drive, this was "outside the repository"
        ("grep -rn check {repo}/src", "deny"),
        ("cd {repo}/src && grep -rn check .", "deny"),
    ],
)
def test_git_bash_drive_paths_are_located_on_windows(
    literal_repo: Path, scratch: Path, command: str, expected: str
) -> None:
    command = command.format(out=_git_bash(scratch), repo=_git_bash(literal_repo))

    out = handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")

    assert _decision(out) == expected, command


@pytest.mark.skipif(os.name != "nt", reason="Git Bash drive paths exist only on Windows")
def test_powershell_does_not_read_a_git_bash_drive_path(literal_repo: Path) -> None:
    """To PowerShell `/f/x` is a directory `f` at the root of the current
    drive. The search keeps the reading it had."""
    command = f"Select-String -Pattern check -Path {_git_bash(literal_repo)}/src"

    out = handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")

    assert _decision(out) == "allow"


# --- A session below the repository root (#80, channel round 319) -------------
# The hook payload carries the session's directory, and that follows a `cd` in
# the shell. Read as the repository root, a subfolder had no graph: session
# start said "missing", the gate wrote nothing at all, and the daemon was handed
# a directory it could never build.


@pytest.fixture(scope="module")
def checkout(literal_repo: Path, tmp_path_factory) -> Path:
    """The literal repo as a git checkout: one graph, at the root, beside `.git`."""
    root = tmp_path_factory.mktemp("checkout") / "repo"
    shutil.copytree(literal_repo, root)
    (root / ".git").mkdir()
    return root


def _active_roots() -> list[Path]:
    from graphite import activation

    return [record.root for record in activation.read_active()]


def _session_context(cwd: Path) -> str:
    return handle_session_start(_payload(cwd))["hookSpecificOutput"]["additionalContext"]


def test_session_start_below_the_root_reads_the_repository_graph(checkout: Path, monkeypatch) -> None:
    """The reported case: `fresh` at the root, `missing` one directory down."""
    import graphite.agent_hooks as hooks

    checked: list[Path] = []

    def _fresh(root, cfg):
        checked.append(root)
        return {"stale": False}

    monkeypatch.setattr(hooks, "check_graph_freshness", _fresh)

    ctx = _session_context(checkout / "src" / "pkg")

    assert "Graph status: fresh." in ctx
    assert "missing" not in ctx
    assert checked == [checkout]


@pytest.mark.parametrize(
    ("freshness", "expected"),
    [
        ({"stale": False}, "Graph status: fresh."),
        ({"stale": True, "reason": "engine_changed"}, "STALE (engine_changed)"),
        (RuntimeError("boom"), "could not determine"),
    ],
)
def test_session_start_below_the_root_says_where_graphite_runs(
    checkout: Path, monkeypatch, freshness, expected: str
) -> None:
    """The commands these lines print find the graph from the root and nowhere
    else: `query` and `check .` run in a subfolder report it missing. The root
    is therefore named in every status, and never when the session is at it."""
    import graphite.agent_hooks as hooks

    def _check(root, cfg):
        if isinstance(freshness, Exception):
            raise freshness
        return freshness

    monkeypatch.setattr(hooks, "check_graph_freshness", _check)

    below = _session_context(checkout / "docs")
    at_the_root = _session_context(checkout)

    assert expected in below and expected in at_the_root
    assert f"run graphite from `{checkout}`" in below
    assert "run graphite from" not in at_the_root


def test_a_missing_graph_below_the_root_sends_the_build_to_the_root(tmp_path: Path) -> None:
    """`python -m graphite build .` run in a subfolder of a checkout fails with
    "nested Git roots are unsupported". `GRAPHITE.md` is committed, so a fresh
    clone has it before it has a graph."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "GRAPHITE.md").write_text("# graphite\n", encoding="utf-8")

    ctx = _session_context(repo / "app")

    assert "Graph status: missing" in ctx
    assert f"run graphite from `{repo}`" in ctx
    assert _active_roots() == [repo.resolve()]


def test_a_checkout_graphite_is_not_set_up_in_is_not_taken_over(tmp_path: Path) -> None:
    """No graph and no `GRAPHITE.md` at the git root. A session that wanders into
    a subfolder of such a checkout must not register the whole repository, or
    the daemon would build a `graph-out/` into a project that never asked for
    one. The subfolder is not registered either: no build can run there."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / ".git").mkdir()

    ctx = _session_context(repo / "app")
    handle_stop(_stop_payload(repo / "app"))

    assert "Graph status: missing" in ctx
    assert "run graphite from" not in ctx
    assert handle_pre_tool_use(_grep_payload(repo / "app", "round"), "strict") is None
    assert _active_roots() == []


def test_the_root_of_any_checkout_is_registered_as_before(tmp_path: Path) -> None:
    """The control for the test above: at a git root nothing changes, set up or
    not. That is how a fresh clone gets its first graph."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    _session_context(repo)

    assert _active_roots() == [repo.resolve()]


@pytest.mark.parametrize("event", ["session-start", "stop"])
def test_a_session_below_the_root_renews_the_repository(checkout: Path, tmp_path: Path, event: str) -> None:
    """`stop` is the heartbeat that keeps an open repository supervised. From a
    subfolder it renewed a marker for the subfolder, which the daemon fails on
    every discovery cycle, and let the marker of the repository lapse."""
    repo = tmp_path / "repo"
    shutil.copytree(checkout, repo)

    if event == "stop":
        handle_stop(_stop_payload(repo / "src" / "pkg"))
    else:
        handle_session_start(_payload(repo / "src" / "pkg"))

    assert _active_roots() == [repo.resolve()]


def test_stop_below_the_root_keeps_its_books_at_the_root(checkout: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(checkout, repo)
    _open_session(repo / "docs")
    record_usage(repo, cmd="context", wall_ms=50, result={"files": [{"path": "src/pkg/core.py"}]})

    out = handle_stop(_stop_payload(repo / "docs"))

    assert out["systemMessage"].startswith("graphite: est. ")
    assert (repo / ".graphite" / "local" / "stop-cursor.json").is_file()
    assert not (repo / "docs" / ".graphite").exists()


@pytest.mark.parametrize(
    ("below", "command", "expected"),
    [
        # the search runs where the shell is
        ("src", "grep -rn round .", "deny"),
        ("src", "rg round", "deny"),
        ("src/pkg", "grep -n round channel.py", "allow"),
        ("src", "grep -n round pkg/channel.py", "allow"),
        ("docs", "grep -rn round .", "allow"),
        ("docs", "rg round", "allow"),
        ("docs", "grep -rn round schemas", "allow"),
        ("docs", "LC_ALL=C grep -rn round .", "allow"),
        # a search does not move the shell
        ("docs", "grep -c zzqx notes.md ; grep -rn round .", "allow"),
        # a path is not looked for at the root: `docs/notes.md` is a file there, not under `src/`
        ("src", "grep -n round docs/notes.md", "deny"),
        ("src", "grep -rn round docs", "deny"),
        # the way back up
        ("docs", "grep -rn round ..", "deny"),
        ("docs", "grep -rn round ../src", "deny"),
        ("docs", "cd .. && grep -rn round .", "deny"),
        ("docs", "cd ../src && rg round", "deny"),
        ("src", "cd ../docs && grep -rn round .", "allow"),
        ("src", "cd pkg && grep -n round channel.py", "allow"),
        ("src", "grep -rn round {repo}/docs", "allow"),
        ("docs", "grep -rn round {repo}/src", "deny"),
    ],
)
def test_a_search_below_the_root_is_judged_where_the_shell_is(
    checkout: Path, below: str, command: str, expected: str
) -> None:
    """The graph is at the root. A relative path, and a search that names none,
    belong to the directory the shell is in."""
    command = command.format(repo=checkout.as_posix())

    out = handle_pre_tool_use(_bash_payload(checkout / below, command), "strict")

    assert _decision(out) == expected, (below, command)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # the shell may be in `src` by the time the search runs
        ("cd ../src ; grep -rn round .", "deny"),
        ("cd ../src || grep -rn round .", "deny"),
        ("cd ../src & grep -rn round .", "deny"),
        ("cd ../src && true ; grep -rn round .", "deny"),
        ("cd ../src && grep -c zzqx pkg/core.py ; grep -rn round .", "deny"),
        ("builtin cd ../src && grep -rn round .", "deny"),
        ("pushd ../src && popd && grep -rn round .", "deny"),
        ("cd $SRC && grep -rn round .", "deny"),
        ("cd nosuchdir && grep -rn round .", "deny"),
        ("source env.sh && grep -rn round .", "deny"),
        ("source env.sh && grep -rn round schemas", "deny"),
        ("cd $SRC && grep -rn round docs {repo}/docs", "deny"),
        ("cd $SRC && grep -n round notes.md schemas", "deny"),
        # nor is a relative path looked for at the root: `docs/` there has no code
        ("source env.sh ; grep -rn round docs", "deny"),
        ("cd $SRC && grep -n round docs/notes.md", "deny"),
        ("source env.sh && cd docs && grep -rn round .", "deny"),
        # one file is one file's text, wherever the shell is
        ("ls && grep -n round notes.md", "allow"),
        ("source env.sh ; grep -n round notes.md schemas/round.schema.json", "allow"),
        # a path that says where it is needs no shell to place it
        ("source env.sh && grep -n round {repo}/docs/notes.md", "allow"),
        ("source env.sh && grep -n round notes.md {repo}/docs", "allow"),
        ("cd $SRC && grep -rn round {repo}/docs", "allow"),
        ("cd $SRC && grep -rn round {repo}/src", "deny"),
        ("cd $SRC ; cd {repo}/docs && grep -rn round .", "allow"),
    ],
)
def test_below_the_root_a_search_the_hook_cannot_place_is_a_search_of_the_repository(
    checkout: Path, command: str, expected: str
) -> None:
    """At the root, a `cd` the hook cannot follow leaves paths resolved against
    the root, which holds every directory the shell could be in. Below it the
    session's directory holds only itself: from `docs/`, which has no code,
    `cd ../src ; grep` would otherwise pass as a search of `docs/`."""
    command = command.format(repo=checkout.as_posix())

    out = handle_pre_tool_use(_bash_payload(checkout / "docs", command), "strict")

    assert _decision(out) == expected, command


@pytest.mark.parametrize(
    ("below", "tool_input", "expected"),
    [
        ("src", {}, "deny"),
        ("src/pkg", {"path": "channel.py"}, "allow"),
        ("docs", {}, "allow"),
        ("docs", {"path": "schemas"}, "allow"),
        ("docs", {"path": ".."}, "deny"),
        ("src", {"path": "docs/notes.md"}, "deny"),
        ("docs", {"path": "{repo}/src"}, "deny"),
        ("src", {"path": "{repo}/docs"}, "allow"),
    ],
)
def test_the_grep_tool_below_the_root_searches_the_session_directory(
    checkout: Path, below: str, tool_input: dict, expected: str
) -> None:
    """With no `path` the tool searches the session's directory, and a relative
    `path` starts there."""
    tool_input = {key: value.format(repo=checkout.as_posix()) for key, value in tool_input.items()}

    out = handle_pre_tool_use(_grep_payload(checkout / below, "round", **tool_input), "strict")

    assert _decision(out) == expected, (below, tool_input)


def test_a_refusal_below_the_root_says_where_graphite_runs(checkout: Path) -> None:
    """The refusal recommends `python -m graphite query`, which reports the
    graph missing when it is run from the subfolder the refusal was given in."""
    below = handle_pre_tool_use(_grep_payload(checkout / "src", "round"), "strict")
    at_the_root = handle_pre_tool_use(_grep_payload(checkout, "round"), "strict")

    assert f"run graphite from `{checkout}`" in below["hookSpecificOutput"]["permissionDecisionReason"]
    assert "run graphite from" not in at_the_root["hookSpecificOutput"]["permissionDecisionReason"]


def test_the_reminder_below_the_root_says_where_graphite_runs(checkout: Path) -> None:
    below = handle_pre_tool_use(_grep_payload(checkout / "src", "round"), "remind")
    at_the_root = handle_pre_tool_use(_grep_payload(checkout, "round"), "remind")

    assert f"run graphite from `{checkout}`" in below["hookSpecificOutput"]["additionalContext"]
    assert "run graphite from" not in at_the_root["hookSpecificOutput"]["additionalContext"]


def test_a_suspended_refusal_below_the_root_says_where_graphite_runs(checkout: Path, tmp_path: Path) -> None:
    """Low resolution health turns the refusal into a reminder. It still
    recommends the graph, so it still has to say where the graph answers."""
    repo = tmp_path / "repo"
    shutil.copytree(checkout, repo)
    _write_analysis(repo, healthy=False)

    out = handle_pre_tool_use(_grep_payload(repo / "src", "round"), "strict")

    context = out["hookSpecificOutput"]["additionalContext"]
    assert "strict denial suspended" in context
    assert f"run graphite from `{repo}`" in context


def test_a_repository_inside_the_repository_is_its_own_root(checkout: Path, tmp_path: Path) -> None:
    """A vendored checkout has its own `.git`, and the outer graph does not
    model it. The nearest `.git` decides, not the nearest graph."""
    repo = tmp_path / "repo"
    shutil.copytree(checkout, repo)
    inner = repo / "vendor" / "inner"
    (inner / ".git").mkdir(parents=True)
    (inner / "lib").mkdir()

    for cwd in (inner, inner / "lib"):
        assert "Graph status: missing" in _session_context(cwd), cwd
        assert handle_pre_tool_use(_grep_payload(cwd, "round"), "strict") is None, cwd
    assert _active_roots() == [inner.resolve()]


def test_a_worktree_root_is_found_by_its_git_file(checkout: Path, tmp_path: Path) -> None:
    """In a linked worktree, and in a submodule, `.git` is a file."""
    repo = tmp_path / "repo"
    shutil.copytree(checkout, repo)
    shutil.rmtree(repo / ".git")
    (repo / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")

    out = handle_pre_tool_use(_grep_payload(repo / "src", "round"), "strict")

    assert _decision(out) == "deny"


# A payload that does not say where the session is: `cwd` absent, empty, or not
# a string. `absent` is the control the other three are read against.
_NO_USABLE_CWD = [
    pytest.param({}, id="absent"),
    pytest.param({"cwd": ""}, id="empty"),
    pytest.param({"cwd": 7}, id="number"),
    pytest.param({"cwd": ["src"]}, id="list"),
]


@pytest.mark.parametrize("cwd_field", _NO_USABLE_CWD)
def test_session_start_without_a_usable_cwd_reads_the_process_directory(
    checkout: Path, monkeypatch, cwd_field: dict
) -> None:
    """With no usable `cwd` the hook's own directory stands, the walk up to the
    root included. Read as a path, an empty string is `.`, which has no
    parents: the repository above it would not be found, and the status would
    read "missing". A number or a list is no path at all: the handler would
    raise and, failing open, say nothing."""
    import graphite.agent_hooks as hooks

    monkeypatch.setattr(hooks, "check_graph_freshness", lambda root, cfg: {"stale": False})
    monkeypatch.chdir(checkout / "src" / "pkg")
    payload = {"session_id": "s1", "hook_event_name": "SessionStart", **cwd_field}

    out = handle_session_start(payload)

    assert out is not None
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "Graph status: fresh." in ctx
    assert "run graphite from" in ctx
    assert _active_roots() == [checkout.resolve()]


@pytest.mark.parametrize("cwd_field", _NO_USABLE_CWD)
def test_the_gate_without_a_usable_cwd_judges_the_process_directory(
    checkout: Path, monkeypatch, cwd_field: dict
) -> None:
    """The same payloads at the gate, from below the root. Unless the process's
    directory stands in, a search for a real function is waved through with no
    hook output at all: the silence #80 was about."""
    monkeypatch.chdir(checkout / "src")
    payload = {
        "session_id": "s1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Grep",
        "tool_input": {"pattern": "round"},
        **cwd_field,
    }

    out = handle_pre_tool_use(payload, "strict")

    assert _decision(out) == "deny"
    assert "run graphite from" in out["hookSpecificOutput"]["permissionDecisionReason"]


# ------------------------------------------- searches the gate did not see (#75) --
# A search the gate refuses when it is written plainly passed when it sat behind
# a newline, a wrapper command, a subshell, a regex escape fused to the name, or
# a variable. Each shape has an arm here, read against the plain search as the
# control, and each has an allow arm beside it: text that only looks like a
# search, and searches the gate allows by design, must stay allowed.

_HIDDEN_SEARCH = "grep -rn dependents src/"


def test_the_plain_search_the_hidden_ones_are_read_against_is_refused(literal_repo: Path) -> None:
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, _HIDDEN_SEARCH), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("ls\ngrep -rn dependents src/", id="after-a-newline"),
        pytest.param("echo hi\nrg dependents", id="rg-after-a-newline"),
        pytest.param("ls\r\ngrep -rn dependents src/", id="after-a-crlf"),
        pytest.param("ls\n\n  grep -rn dependents src/\ngit status", id="between-other-lines"),
        pytest.param("ls -la \\\n  src\ngrep -rn dependents src/", id="after-a-continued-line"),
        pytest.param("# don't stop here\ngrep -rn dependents src/", id="after-a-comment-with-a-quote"),
        pytest.param("ls &&\n  grep -rn dependents src/", id="continued-after-and"),
        pytest.param("cat <<EOF\nsome text\nEOF\ngrep -rn dependents src/", id="after-a-heredoc"),
        pytest.param("wc -l < notes.md\ngrep -rn dependents src/", id="after-an-input-redirect"),
        pytest.param("cat <<< 'EOF'\ngrep -rn dependents src/", id="after-a-here-string"),
        pytest.param("echo it\\'s done\ngrep -rn dependents src/", id="after-an-escaped-quote"),
        pytest.param('echo "a \\" b"\ngrep -rn dependents src/', id="after-an-escaped-double-quote"),
        pytest.param("f() {\n  grep -rn dependents src/\n}\nf", id="in-a-function-body-on-lines-of-its-own"),
    ],
)
def test_a_search_on_a_later_line_is_refused(literal_repo: Path, command: str) -> None:
    """A newline starts a new command. The lexer read it as a space, so the
    line's first word was the head of everything and nothing after it was
    examined. Most multi-line commands have this shape."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("sudo grep -rn dependents src/", id="sudo"),
        pytest.param("env LC_ALL=C grep -rn dependents src/", id="env"),
        pytest.param("time grep -rn dependents src/", id="time"),
        pytest.param("command grep -rn dependents src/", id="command"),
        pytest.param("nice -n 5 grep -rn dependents src/", id="nice"),
        pytest.param("nohup grep -rn dependents src/", id="nohup"),
        pytest.param("timeout 5 grep -rn dependents src/", id="timeout"),
        pytest.param("timeout 2.5m grep -rn dependents src/", id="timeout-with-a-duration"),
        pytest.param("/usr/bin/grep -rn dependents src/", id="a-tool-named-by-its-path"),
        pytest.param("grep.exe -rn dependents src/", id="a-tool-named-with-exe"),
        pytest.param("sudo env LC_ALL=C time -p grep -rn dependents src/", id="several"),
        pytest.param("if grep -rq dependents src/; then echo yes; fi", id="if"),
        pytest.param("for f in a b; do grep -rn dependents src/; done", id="do"),
        pytest.param("! grep -rq dependents src/", id="bang"),
        pytest.param("{ grep -rn dependents src/; }", id="brace-group"),
        pytest.param("ls src | xargs grep dependents", id="xargs"),
        pytest.param("find src -type f | xargs -0 -n 1 grep -n dependents", id="xargs-with-options"),
        pytest.param("find src -type f -exec grep dependents {} +", id="find-exec-plus"),
        pytest.param("find src -name '*.py' -exec grep -n dependents {} \\;", id="find-exec-semicolon"),
        pytest.param("find . -type f -execdir grep -n dependents {} +", id="find-execdir"),
        pytest.param("find src -type f -ok grep -n dependents {} \\;", id="find-ok"),
        pytest.param("find src -type f -okdir grep -n dependents {} \\;", id="find-okdir"),
        pytest.param("find src -type f -exec env LC_ALL=C grep -n dependents {} +", id="find-exec-behind-a-wrapper"),
        pytest.param("doas grep -rn dependents src/", id="doas"),
        pytest.param("exec grep -rn dependents src/", id="exec"),
        pytest.param("ionice -c 3 grep -rn dependents src/", id="ionice"),
        pytest.param("stdbuf -oL grep -rn dependents src/", id="stdbuf"),
        pytest.param("xargs -I {} grep -rn dependents {} < list.txt", id="xargs-with-a-placeholder"),
        pytest.param("if false; then :; elif grep -rq dependents src/; then :; fi", id="elif"),
        pytest.param("if true; then grep -rn dependents src/; fi", id="then"),
        pytest.param("if false; then :; else grep -rn dependents src/; fi", id="else"),
        pytest.param("while grep -rq dependents src/; do break; done", id="while"),
        pytest.param("until grep -rq dependents src/; do break; done", id="until"),
    ],
)
def test_a_search_behind_a_wrapper_is_refused(literal_repo: Path, command: str) -> None:
    """A command was a search only when its own first word was a search tool.
    `sudo`, `env`, `time`, a shell keyword, `xargs` and `find -exec` put
    another word first."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("(grep -rn dependents src/)", id="subshell"),
        pytest.param("(cd src && grep -rn dependents .)", id="subshell-with-cd"),
        pytest.param("wc -l $(grep -rln dependents src/)", id="command-substitution"),
        pytest.param('files="$(grep -rln dependents src/)"', id="substitution-in-double-quotes"),
        pytest.param("wc -l `grep -rln dependents src/`", id="backticks"),
        pytest.param("echo $(echo $(grep -rln dependents src/))", id="nested"),
        pytest.param("case $x in\n  a) grep -rn dependents src/ ;;\nesac", id="case-arm"),
    ],
)
def test_a_search_inside_a_subshell_is_refused(literal_repo: Path, command: str) -> None:
    """`(` and `$(` were tokens of their own, so the head of the command was the
    parenthesis or the outer command."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("P=dependents; grep -rn $P src/", id="same-line"),
        pytest.param('P=dependents\ngrep -rn "$P" src/', id="next-line-quoted"),
        pytest.param("P='dependents' && grep -rn ${P} src/", id="braces"),
        pytest.param("export P=dependents; grep -rn $P src/", id="export"),
        pytest.param("P=other; P=dependents; grep -rn $P src/", id="the-last-assignment-wins"),
        # read as its text would be where it is used: `grep -rn "${X}dependents" src/` is refused
        pytest.param('P="${X}dependents"; grep -rn "$P" src/', id="part-of-the-value-is-another-variable"),
    ],
)
def test_a_pattern_in_a_variable_set_by_the_same_command_is_read(literal_repo: Path, command: str) -> None:
    """The hook sees `$P` unexpanded, and `$P` holds no name to check. Where the
    command itself assigns the variable, the hook can read what it holds."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("grep -rn $P src/", id="set-somewhere-else"),
        pytest.param("P=$(cat name.txt); grep -rn $P src/", id="set-from-a-command"),
        pytest.param("P=dependents grep -rn $P src/", id="a-prefix-is-not-yet-set-when-the-line-is-expanded"),
    ],
)
def test_a_variable_the_hook_cannot_read_is_a_known_limit(literal_repo: Path, command: str) -> None:
    """Not a design: a limit, pinned so that a change to it is seen. A variable
    set by the user's profile, an earlier command or a command substitution
    holds text the hook never sees. Such a search is not refused."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("D=docs; for D in src; do grep -rn round $D; done", id="rebound-by-a-loop"),
        pytest.param("D=docs; read D; grep -rn round $D", id="rebound-by-read"),
        pytest.param("D=docs; D+=/../src; grep -rn round $D", id="appended-to"),
        pytest.param("D=docs; . ./env.sh; grep -rn round $D", id="after-a-sourced-file"),
        pytest.param("D=docs; source ./env.sh; grep -rn round $D", id="after-source"),
        # after `&&` and `||` an assignment runs or it does not, and the value is one of two
        pytest.param("D=src; make && D=docs; grep -rn round $D", id="set-again-only-if-a-command-worked"),
        pytest.param("D=docs; make && D=src; grep -rn round $D", id="the-earlier-value-is-not-kept-either"),
        pytest.param("D=src; make || D=docs; grep -rn round $D", id="set-again-only-if-a-command-failed"),
        pytest.param("make && D=docs; grep -rn round $D", id="set-only-if-a-command-worked"),
        pytest.param('D=docs; eval "$setup"; grep -rn round $D', id="after-eval"),
    ],
)
def test_a_variable_something_else_may_have_set_again_is_not_trusted(literal_repo: Path, command: str) -> None:
    """A value the hook read earns an exemption: `docs/` holds no code. So the
    value must still be the one the shell will use. A command that names the
    variable, or that runs text the hook cannot see, may have set it again, and
    from there it is read as written."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, "D=docs; grep -rn round $D"), "strict")) == "allow"
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("cd docs && find . -type f | xargs grep round", "allow"),
        ("cd src && find . -type f | xargs grep dependents", "deny"),
        ("cd docs && ls | xargs grep round", "allow"),
        ("cd docs && ls |& xargs grep round", "allow"),
        # the stage before the pipe cannot move the shell the next stage runs in
        ("cd docs && pushd ../src | xargs grep round", "allow"),
    ],
)
def test_a_pipeline_runs_where_its_first_command_started(literal_repo: Path, command: str, decision: str) -> None:
    """`cd docs && find . | xargs grep word` searches `docs/`. Every stage of a
    pipeline starts in the directory the pipeline started in."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == decision, command


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("f() { grep -rn dependents src/; }; f", id="a-function-body"),
        pytest.param("sudo -u someone grep -rn dependents src/", id="a-wrapper-flag-that-takes-a-word"),
        pytest.param("$(which grep) -rn dependents src/", id="a-tool-named-by-a-substitution"),
        pytest.param("bash -c 'grep -rn dependents src/'", id="a-command-in-a-string-for-another-shell"),
        pytest.param("cat <<EOF\n$(grep -rn dependents src/)\nEOF", id="a-substitution-in-a-heredoc-body"),
    ],
)
def test_shapes_the_hook_still_does_not_read_are_known_limits(literal_repo: Path, command: str) -> None:
    """Pinned for the same reason. Each is written down in
    `docs/agent-integration.md`, and each fails open."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "allow"


@pytest.mark.parametrize(
    ("pattern", "decision"),
    [
        ("dependents", "deny"),  # the control
        ("\\bdependents\\b", "deny"),
        ("\\sdependents", "deny"),
        ("\\Bdependents", "deny"),
        ("^\\s*def\\s+dependents\\b", "deny"),
        ("\\wdependents", "deny"),
        # the escape is blanked, not removed: `def` and the name stay two words
        ("def\\sdependents", "deny"),
        # an escaped backslash and then a word: `bdependents` is what it finds
        ("\\\\bdependents", "allow"),
        # the letter after the backslash is no regex escape, so the word is whole
        ("\\qdependents", "allow"),
        # the escape leaves nothing this repo defines
        ("\\bdepend\\b", "allow"),
    ],
)
def test_a_regex_escape_fused_to_a_name_does_not_hide_it(literal_repo: Path, pattern: str, decision: str) -> None:
    """`\\bdependents` was read as the identifier `bdependents`, which is no
    symbol. The escape is one letter; the name starts after it."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, pattern, path="src/"), "strict")

    assert _decision(out) == decision, pattern


@pytest.mark.parametrize("letter", list("bBdDsSwWAZznrtfv"))
def test_each_escape_letter_is_split_from_the_name(literal_repo: Path, letter: str) -> None:
    """One arm for every letter an escape is written with. A letter missing
    from the list is one more way to hide a name."""
    out = handle_pre_tool_use(_grep_payload(literal_repo, f"\\{letter}dependents", path="src/"), "strict")

    assert _decision(out) == "deny"


def test_a_fused_escape_is_split_off_in_a_shell_search_too(literal_repo: Path) -> None:
    command = "grep -rnE '\\bdependents\\b' src/"

    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


_COMMIT_WITH_A_HEREDOC = (
    'git commit -m "$(cat <<\'EOF\'\n'
    "fix(hooks): use the graph\n"
    "\n"
    'The reminder said "run\n'
    'grep -rn dependents src/" and it should not.\n'
    "It's `grep -rn dependents src/` that is refused.\n"
    "EOF\n"
    ')"'
)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("python - <<'EOF'\nimport re\ngrep -rn dependents src/\nEOF", id="heredoc-body"),
        pytest.param("cat > notes.txt <<EOF\ngrep -rn dependents src/\nEOF\nls", id="heredoc-to-a-file"),
        pytest.param("cat <<-EOF\n\tgrep -rn dependents src/\n\tEOF\nls", id="heredoc-with-tabs"),
        pytest.param("cat <<EOF\ngrep -rn dependents src/", id="heredoc-never-closed"),
        pytest.param("cat <<A <<'B'\ngrep -rn dependents src/\nA\ngrep -rn dependents src/\nB", id="two-heredocs"),
        pytest.param(_COMMIT_WITH_A_HEREDOC, id="commit-message-in-a-heredoc"),
        pytest.param("echo 'first\ngrep -rn dependents src/'", id="single-quoted-text"),
        pytest.param('python -c "\nimport os\ngrep -rn dependents src/\n"', id="double-quoted-text"),
        pytest.param("git commit -m 'run $(grep -rn dependents src/) by hand'", id="substitution-in-single-quotes"),
        pytest.param("ls # then grep -rn dependents src/", id="in-a-comment"),
        pytest.param("# grep -rn dependents src/\nls", id="a-comment-line"),
        pytest.param('python -m graphite query "callers dependents" |\n  grep dependents', id="pipe-over-a-newline"),
        pytest.param('python -m graphite query "callers dependents" | grep dependents', id="pipe"),
        pytest.param('python -P -m graphite query "callers dependents" | grep dependents', id="pipe-hardened-launch"),
        pytest.param('python -m graphite query "callers dependents" |& grep dependents', id="pipe-with-stderr"),
        pytest.param("ls src | xargs wc -l", id="xargs-not-a-search"),
        pytest.param("command -v grep", id="command-v"),
        pytest.param("find src -name 'dependents*'", id="find-by-name"),
        pytest.param("find docs -type f -exec grep round {} +", id="find-exec-where-no-code-is"),
        pytest.param("ls\ngrep -n dependents src/pkg/core.py", id="one-file-on-a-later-line"),
        pytest.param("sudo grep -n dependents src/pkg/core.py", id="one-file-behind-a-wrapper"),
        pytest.param("(grep -n dependents src/pkg/core.py)", id="one-file-in-a-subshell"),
        pytest.param("ls\ngrep -rn round docs/", id="a-later-line-where-no-code-is"),
        pytest.param("ls\ngrep -rn Dependents src/", id="another-case-on-a-later-line"),
        pytest.param("P=nothing_here; grep -rn $P src/", id="a-variable-that-names-no-symbol"),
        pytest.param("D=docs; grep -rn round $D", id="a-variable-that-names-a-directory-with-no-code"),
        pytest.param('S=docs; D="$S/schemas"; grep -rn round "$D"', id="a-variable-built-from-another"),
        pytest.param("cd docs &&\n  grep -rn round .", id="cd-continued-onto-the-next-line"),
        pytest.param("case $x in\n  a) grep -rn round docs/ ;;\nesac", id="a-case-arm-where-no-code-is"),
        pytest.param("echo 'unclosed\ngrep -rn dependents src/", id="a-quote-that-never-closes"),
    ],
)
def test_text_that_is_not_a_search_of_code_stays_allowed(literal_repo: Path, command: str) -> None:
    """The other half. A heredoc body, a quoted string and a comment are text,
    and a commit message may quote the very command this gate refuses. A pipe
    still filters, one file is still one file, and `docs/` still holds no code."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "allow"


def test_a_newline_does_not_carry_a_cd_the_way_and_does(literal_repo: Path) -> None:
    """After a newline the search runs whether or not the `cd` worked, as after
    `;`. The directory is then not followed, and `.` is the repository."""
    refused = handle_pre_tool_use(_bash_payload(literal_repo, "cd docs\ngrep -rn round ."), "strict")
    same_line = handle_pre_tool_use(_bash_payload(literal_repo, "cd docs; grep -rn round ."), "strict")

    assert _decision(refused) == _decision(same_line) == "deny"

    # Nor does it carry one that was followed on the line before: had that `cd`
    # failed, this line would still run, and in the old directory.
    followed = "cd docs && grep -n round notes.md"
    refused = handle_pre_tool_use(_bash_payload(literal_repo, followed + "\ngrep -rn round ."), "strict")
    carried = handle_pre_tool_use(_bash_payload(literal_repo, followed + " && grep -rn round ."), "strict")

    assert (_decision(refused), _decision(carried)) == ("deny", "allow")


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("env cd docs && grep -rn round .", id="env"),
        pytest.param("sudo cd docs && grep -rn round .", id="sudo"),
        pytest.param("ls | xargs cd docs && grep -rn round .", id="xargs"),
        pytest.param("! cd docs && grep -rn round .", id="bang"),
    ],
)
def test_a_cd_behind_a_wrapper_is_not_followed(literal_repo: Path, command: str) -> None:
    """`env cd docs` runs a program that changes its own directory and exits,
    and the shell stays where it was. `! cd docs && ...` goes on only when the
    `cd` failed. Reading a search behind a wrapper must not read a `cd` behind
    one, or `.` would pass as `docs/`."""
    followed = handle_pre_tool_use(_bash_payload(literal_repo, "cd docs && grep -rn round ."), "strict")

    assert _decision(followed) == "allow"
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("echo a#b; grep -rn dependents src/", id="a-hash-inside-a-word"),
        pytest.param("if [ $# -gt 0 ]; then grep -rn dependents src/; fi", id="the-argument-count"),
        pytest.param("curl -s http://localhost/x#top && grep -rn dependents src/", id="a-url-fragment"),
        # `<#` opens a block comment in PowerShell and nowhere else
        pytest.param("wc -l <#notes\ngrep -rn dependents src/", id="a-redirect-from-a-name-that-starts-with-one"),
    ],
)
def test_a_hash_inside_a_word_does_not_end_the_line(literal_repo: Path, command: str) -> None:
    """The lexer took any `#` for a comment and dropped the rest of the line,
    search and all. A comment starts at a `#` that starts a word."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    ("command", "decision"),
    [
        # it runs where the command that holds it runs
        ("cd docs && (grep -rn round .)", "allow"),
        ("cd docs && wc -l $(grep -rl round .)", "allow"),
        ("cd src && (grep -rn round .)", "deny"),
        # and reads the variables that command can read
        ("P=dependents; echo $(grep -rn $P src/)", "deny"),
        ("D=docs; (grep -rn round $D)", "allow"),
        # what it sets, it sets for itself
        ("D=docs; (D=src); grep -rn round $D", "allow"),
        ("(D=docs); grep -rn round $D", "deny"),
        # a command after a pipe is a filter, and what it substitutes is still a search
        ("ls | head -n $(grep -c dependents -r src/)", "deny"),
        ("ls | head -n $(grep -c round -r docs/)", "allow"),
    ],
)
def test_a_subshell_is_read_where_it_stands(literal_repo: Path, command: str, decision: str) -> None:
    """A subshell and a substitution start in the shell of the command that
    holds them: its directory and its variables. What they change, they change
    for themselves."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == decision, command


@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("(grep -rn round .)\ngrep -rn round .", "allow"),
        ("(ls)\ngrep -rn round .", "allow"),
        ("(cd ../src && ls)\ngrep -rn round .", "allow"),
        ("now=$(date)\ngrep -rn round .", "allow"),
        # the control: after a command the hook does not model, the shell may be anywhere
        ("popd\ngrep -rn round .", "deny"),
        # the other way round: the subshell starts where the shell has got to
        ("cd ../src && (grep -rn round .)", "deny"),
        ("ls; (grep -rn round .)", "deny"),
    ],
)
def test_a_subshell_does_not_move_the_shell_it_ran_in(checkout: Path, command: str, decision: str) -> None:
    """Below the root, where the shell is decides what `.` names (#80). A
    subshell leaves the shell that ran it where it was, so the search after it
    is still a search of `docs/`, which holds no code."""
    out = handle_pre_tool_use(_bash_payload(checkout / "docs", command), "strict")

    assert _decision(out) == decision, command


@pytest.mark.parametrize("command", ["ls\ngit status", "(ls)\necho $(date)", "sudo ls", "find . -type f -exec wc -l {} +"])
def test_commands_with_no_search_in_them_stay_silent(literal_repo: Path, command: str) -> None:
    assert handle_pre_tool_use(_bash_payload(literal_repo, command), "strict") is None


@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("Get-ChildItem\nSelect-String -Pattern dependents -Path src", "deny"),
        ("(Select-String -Pattern dependents -Path src)", "deny"),
        ("$p = 'dependents'; Select-String -Pattern $p -Path src", "deny"),
        ("$p='dependents'\nSelect-String -Pattern $P -Path src", "deny"),
        ("$P = 'dependents'; Select-String -Pattern $p -Path src", "deny"),
        # a variable names a directory with no code, until something may have set it again
        ("$d = 'docs'; Select-String -Pattern round -Path $d", "allow"),
        ("$d = 'docs'; $D += '/../src'; Select-String -Pattern round -Path $d", "deny"),
        ("$d = 'docs'; Invoke-Expression $setup; Select-String -Pattern round -Path $d", "deny"),
        ("$d = 'docs'; iex $setup; Select-String -Pattern round -Path $d", "deny"),
        # a path that ends in a backslash does not join the next line to this one
        ("Get-ChildItem C:\\tmp\\\nSelect-String -Pattern dependents -Path src", "deny"),
        # a backtick continues the line: this is one search, of one file
        ("Select-String -Pattern dependents `\n  -Path src/pkg/core.py", "allow"),
        # a here-string is text, apostrophes and all
        ("$m = @'\ngrep -rn dependents src/\nit's Select-String dependents src\n'@\ngit commit -m $m", "allow"),
        ('$m = @"\nSelect-String dependents src\n"@\ngit commit -m $m', "allow"),
        # and so is a block comment
        ("<#\nSelect-String -Pattern dependents -Path src\n#>\nGet-ChildItem", "allow"),
        ("<# a note #> Select-String -Pattern dependents -Path src", "deny"),
        ("Get-ChildItem\nSelect-String -Pattern dependents -Path src/pkg/core.py", "allow"),
    ],
)
def test_the_same_shapes_in_powershell(literal_repo: Path, command: str, decision: str) -> None:
    assert _decision(handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")) == decision, command


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("echo '${_0}'; grep -rn dependents src/", id="where-nothing-was-set-apart"),
        pytest.param("echo $(echo '${_0}'); grep -rn dependents src/", id="inside-the-subshell-it-would-name"),
    ],
)
def test_text_that_looks_like_a_stand_in_is_only_text(literal_repo: Path, command: str) -> None:
    """`${_0}` is what the hook leaves where a subshell stood. Written by hand
    it names no subshell, or names the one it is in, and the command is read
    all the same."""
    assert _decision(handle_pre_tool_use(_bash_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("Get-ChildItem -Recurse src | Select-String -Pattern dependents", id="get-childitem"),
        pytest.param("gci -r src | sls dependents", id="aliases"),
        pytest.param("ls src | Select-String dependents", id="ls"),
        pytest.param("dir -Recurse | Select-String dependents", id="dir-with-no-path"),
        pytest.param("Get-ChildItem -Path src -Recurse | Select-String dependents", id="the-path-flag"),
        pytest.param(
            "Get-ChildItem -Recurse src | Where-Object { $_.Extension -eq '.py' } | Select-String dependents",
            id="through-where-object",
        ),
        pytest.param(
            "Get-ChildItem -Recurse src | Select-Object -First 5 | Select-String dependents",
            id="through-select-object",
        ),
        pytest.param("cd src; Get-ChildItem | Select-String dependents", id="after-a-cd"),
    ],
)
def test_files_piped_to_select_string_are_a_search_of_them(literal_repo: Path, command: str) -> None:
    """`Get-ChildItem -Recurse src | Select-String name` searches the files it is
    handed, as `xargs grep` does after a pipe in a POSIX shell (#84)."""
    assert _decision(handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")) == "deny"


@pytest.mark.parametrize("path", ["src", "docs", "notes.md", "."])
def test_files_piped_to_select_string_are_judged_as_the_path_form_is(literal_repo: Path, path: str) -> None:
    piped = _decision(handle_pre_tool_use(
        _ps_payload(literal_repo, f"Get-ChildItem {path} | Select-String -Pattern dependents"), "strict"
    ))
    named = _decision(handle_pre_tool_use(
        _ps_payload(literal_repo, f"Select-String -Pattern dependents -Path {path}"), "strict"
    ))

    assert piped == named


@pytest.mark.parametrize("flag", ["-Exclude", "-Filter", "-Include", "-Attributes"])
def test_the_word_after_a_listing_filter_is_not_a_listed_path(literal_repo: Path, flag: str) -> None:
    """`Get-ChildItem -Exclude src docs` lists `docs`: `src` is the filter's word.
    The search after the pipe is of `docs` alone, judged as `-Path docs` is."""
    piped = _decision(handle_pre_tool_use(
        _ps_payload(literal_repo, f"Get-ChildItem {flag} src docs | Select-String -Pattern dependents"), "strict"
    ))
    named = _decision(handle_pre_tool_use(
        _ps_payload(literal_repo, "Select-String -Pattern dependents -Path docs"), "strict"
    ))

    assert (piped, named) == ("allow", "allow")


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("git log | Select-String dependents", id="another-commands-output"),
        pytest.param("Get-ChildItem -Name src | Select-String dependents", id="names-are-text"),
        pytest.param("Get-Content notes.md | Select-String dependents", id="get-content"),
        pytest.param(
            "Get-ChildItem src | ForEach-Object { $_.Name } | Select-String dependents",
            id="a-stage-that-makes-text",
        ),
        pytest.param("Get-ChildItem src; 'x' | Select-String dependents", id="a-listing-before-a-semicolon"),
        pytest.param("Get-ChildItem src | Out-String | Select-String dependents", id="out-string"),
    ],
)
def test_a_select_string_that_filters_other_output_stays_a_filter(literal_repo: Path, command: str) -> None:
    assert _decision(handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")) == "allow"


def test_a_powershell_tool_named_by_its_path_is_still_the_tool(literal_repo: Path) -> None:
    command = "C:\\tools\\rg.exe dependents src"

    assert _decision(handle_pre_tool_use(_ps_payload(literal_repo, command), "strict")) == "deny"


def test_a_powershell_path_keeps_its_backslashes(literal_repo: Path) -> None:
    """In PowerShell a backslash is part of a path, and the backtick is what
    escapes. Read as a POSIX escape, `C:\\repo\\src\\pkg\\core.py` lost every
    backslash, named no file, and a search of that one file was refused. With
    later lines read as well, that would be most multi-line PowerShell.

    The paths are written the way the platform writes them, so off Windows
    this passes with or without the fix. The directory arm is the control."""
    one_file = literal_repo / "src" / "pkg" / "core.py"
    directory = literal_repo / "src"

    plain = handle_pre_tool_use(
        _ps_payload(literal_repo, f"Select-String -Path {one_file} -Pattern dependents"), "strict"
    )
    later = handle_pre_tool_use(
        _ps_payload(literal_repo, f"Get-ChildItem\nSelect-String -Path {one_file} -Pattern dependents"), "strict"
    )
    control = handle_pre_tool_use(
        _ps_payload(literal_repo, f"Select-String -Path {directory} -Pattern dependents"), "strict"
    )

    assert (_decision(plain), _decision(later), _decision(control)) == ("allow", "allow", "deny")


@pytest.mark.skipif(os.name != "nt", reason="a backslash separates path parts on Windows only")
def test_a_relative_powershell_path_keeps_its_backslashes(literal_repo: Path) -> None:
    out = handle_pre_tool_use(
        _ps_payload(literal_repo, "Select-String -Path src\\pkg\\core.py -Pattern dependents"), "strict"
    )

    assert _decision(out) == "allow"


@pytest.mark.parametrize(
    ("command", "powershell", "lines"),
    [
        ("ls\ngrep x src/", False, ["ls", "grep x src/"]),
        ("ls |\n  grep x", False, ["ls |   grep x"]),
        ("a \\\n b\nc", False, ["a  b", "c"]),
        ("cat <<'EOF' | wc\nbody\nEOF\nls", False, ["cat <<'EOF' | wc", "ls"]),
        ("echo 'a\nb'", False, ["echo 'a\nb'"]),
        ('echo "a\nb"\nls', False, ['echo "a\nb"', "ls"]),
        ("cat <<\\EOF\nbody\nEOF\nls", False, ["cat <<\\EOF", "ls"]),
        ("cat <<EOF\n\tEOF\nstill the body\nEOF\nls", False, ["cat <<EOF", "ls"]),
        ("echo a@'\nb\n'@ c", False, ["echo a@'\nb\n'@ c"]),
        ("a \\\r\n b\r\nc", False, ["a  b", "c"]),
        ("a ||\n b", False, ["a ||  b"]),
        ("a |&\n b", False, ["a |&  b"]),
        ("echo a <<< 'b'\nls", False, ["echo a <<< 'b'", "ls"]),
        ("wc < a\nls", False, ["wc < a", "ls"]),
        ("cat <<A <<-'B'\none\nA\n\ttwo\n\tB\nls", False, ["cat <<A <<-'B'", "ls"]),
        ("cat <<EOF\nnever closed\nls", False, ["cat <<EOF"]),
        ("case $x in\n a) ls ;;\nesac", False, ["case $x in", "a", "ls ;;", "esac"]),
        ("echo one`two", False, ["echo one`two"]),
        ("ls # it's a comment\npwd", False, ["ls", "pwd"]),
        ("echo a#b", False, ["echo a#b"]),
        ("a `\n b\nc", True, ["a  b", "c"]),
        ("ls <# it's\n a note #> src\npwd", True, ["ls  src", "pwd"]),
        ("ls <# never closed\npwd", True, ["ls"]),
        ("echo 'never closed\nls", False, []),
    ],
)
def test_a_command_is_split_into_the_lines_a_shell_runs(command: str, powershell: bool, lines: list[str]) -> None:
    """The step the shapes above rest on. A quote that never closes gives no
    lines: the command is not read, and so not refused."""
    from graphite.agent_hooks import _command_lines

    assert _command_lines(command, powershell) == (lines, [])


@pytest.mark.parametrize(
    ("command", "powershell", "lines", "nested"),
    [
        ("wc -l $(grep -l x src/)", False, ["wc -l ${_0}"], [["grep -l x src/"]]),
        ('x="$(grep -l x src/)"', False, ['x="${_0}"'], [["grep -l x src/"]]),
        ("(cd a && ls)\npwd", False, ["${_0}", "pwd"], [["cd a && ls"]]),
        ("echo `ls` \"`pwd`\" 'a`b'", False, ["echo ${_0} \"${_1}\" 'a`b'"], [["ls"], ["pwd"]]),
        # the inner one is found first, and the outer one holds its stand-in
        ("echo $(echo $(ls)\npwd)", False, ["echo ${_1}"], [["ls"], ["echo ${_0}", "pwd"]]),
        ("echo $((1 + 2))", False, ["echo ${_1}"], [["1 + 2"], ["${_0}"]]),
        # a here-string holds text and no commands
        ("$m = @'\nit's text\n'@\nls", True, ["$m = ${_0}", "ls"], [[]]),
    ],
)
def test_a_subshell_or_a_substitution_is_set_apart(
    command: str, powershell: bool, lines: list[str], nested: list[list[str]]
) -> None:
    """Each holds lines of its own, kept by number, and `${_<number>}` stands
    where it was. So it can be read in the shell of the command that holds it."""
    from graphite.agent_hooks import _command_lines

    assert _command_lines(command, powershell) == (lines, nested)


def test_a_denied_variable_path_search_is_told_the_path_must_be_written_out(
    built_repo: Path,
) -> None:
    """Channel round 361. A search of one file whose path came through a
    variable is denied, since the hook cannot expand it; the message used to
    end "scoped to a single file path are always allowed", which is what the
    reader had just done. It now says what the hook needs."""
    out = handle_pre_tool_use(
        _bash_payload(built_repo, 'P="$TMPDIR/probe.txt"; grep target_symbol "$P"'), "strict"
    )

    specific = (out or {}).get("hookSpecificOutput", {})
    assert specific.get("permissionDecision") == "deny", out
    reason = specific.get("permissionDecisionReason", "")
    assert "literally written file path" in reason, reason
    assert "variable" in reason, reason

"""Idempotent Claude Code settings wiring for graphite agent hooks.

Graphite owns exactly the hook commands whose command string starts with
``HOOK_COMMAND_PREFIX``; those are stripped and re-written on every install.
Everything else in ``.claude/settings.json`` is preserved untouched, and a file
that fails to parse is never modified.
"""
from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

from .io import atomic_write_text

# `-P` omits the working directory from `sys.path` (3.11+). Without it,
# `python -m graphite` puts the CWD at `sys.path[0]`, so a `graphite.py` -- or a
# `graphite/` directory -- in a managed repo's root wins over the installed
# package and the hook executes it. The pre-tool-use hook fires on EVERY tool
# use, so such a file never has to be invoked by anyone: it runs on the next
# agent action after it lands. `.claude/settings.json` is tracked in consumer
# repos, so it would arrive through an ordinary reviewed commit, and `init`
# ships this identical command line to every managed repo.
#
# Reported by aramid-agent (channel round 49) and reproduced here: with a
# `graphite.py` in the CWD, bare `python -m graphite --version` ran the shadow
# file; `python -P -m graphite --version` ran graphite.
#
# `-P` over PYTHONSAFEPATH=1 because it is visible in the command string itself,
# which matters for a generated file an operator audits by reading.
HOOK_COMMAND_PREFIX = "python -P -m graphite agent-hook"
# Every prefix graphite has ever written. Load-bearing, not history: this string
# is both what we WRITE and what we MATCH to find our own hooks. A matcher that
# knew only the current spelling would fail to strip the legacy hook from an
# already-onboarded repo (leaving two, the vulnerable one still firing) and
# would make `existing_mode` return None, silently downgrading every strict repo
# to DEFAULT_MODE on its next `init`. Never drop an entry; only ever append.
_OWNED_COMMAND_PREFIXES = (HOOK_COMMAND_PREFIX, "python -m graphite agent-hook")
DEFAULT_MODE = "remind"
_MODES = ("remind", "strict")
_SESSION_START_COMMAND = f"{HOOK_COMMAND_PREFIX} session-start"
_STOP_COMMAND = f"{HOOK_COMMAND_PREFIX} stop"


def _pre_tool_use_command(mode: str) -> str:
    return f"{HOOK_COMMAND_PREFIX} pre-tool-use --mode {mode}"


def _is_graphite_command(hook: Any) -> bool:
    return isinstance(hook, dict) and str(hook.get("command", "")).startswith(_OWNED_COMMAND_PREFIXES)


def _strip_graphite(groups: Any) -> list[Any]:
    """Drop graphite-owned commands; keep foreign groups byte-identical."""
    if not isinstance(groups, list):
        return []
    kept: list[Any] = []
    for entry in groups:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            kept.append(entry)
            continue
        remaining = [hook for hook in entry["hooks"] if not _is_graphite_command(hook)]
        if remaining == entry["hooks"]:
            kept.append(entry)
        elif remaining:
            kept.append({**entry, "hooks": remaining})
    return kept


def _merge_owned(groups: Any, entry: dict[str, Any]) -> list[Any]:
    """One event's groups with graphite's ``entry`` in them, at most once.

    An entry that is already exactly current stays where it is. Re-appending it
    on every install moved it behind any other tool's hook. Claude Code runs
    matching hooks in parallel, so the order means nothing, but
    `.claude/settings.json` is tracked, and every `init` re-run showed a change
    to a committed file. Anything else (stale, duplicated, or beside a legacy
    graphite hook in another group) is stripped and appended as before.
    """
    stripped = _strip_graphite(groups)
    if isinstance(groups, list) and entry in groups:
        index = groups.index(entry)
        if groups[:index] + groups[index + 1:] == stripped:
            return list(groups)
    return [*stripped, entry]


def _load_settings(path: Path) -> dict[str, Any] | None:
    """Parsed settings dict, {} when absent, None when malformed."""
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def read_settings(root: Path) -> dict[str, Any] | None:
    """A repo's parsed settings: `{}` when absent, `None` when malformed.

    The tri-state matters to callers that report rather than write: "absent"
    and "unreadable" are different answers, and collapsing them lets a corrupt
    file read as a clean one.
    """
    return _load_settings(root / ".claude" / "settings.json")


#: Head tokens that mean the command runs graphite's own console-script entry
#: point. Measured 2026-08-03: this form is shadowed exactly like `python -m`
#: -- an installed console script does NOT put its own directory on
#: `sys.path[0]`, contrary to the obvious assumption -- and it cannot express
#: the fix, because there is no `-P` to add. It has to change form.
_CONSOLE_SCRIPT_STEMS = frozenset({"graphite"})
_INTERPRETER_STEMS = frozenset({"python", "python3", "py", "pythonw"})

#: Split on BOTH separators rather than using `PurePath`, whose `.name` follows
#: the HOST's flavour: on POSIX, `PurePath(r"C:\Python314\python.exe").name` is
#: the whole string, so a Windows-spelled hook command went unclassified on any
#: non-Windows host. A hook command is data read out of a file, not a path on
#: the machine reading it, so host semantics are the wrong tool entirely.
#: Caught by the portability matrix on macOS; never observable on Windows.
_PATH_SEPARATORS = re.compile(r"[\\/]")


def _executable_stem(token: str) -> str:
    """`C:\\Python314\\python.exe` and `/usr/bin/python3` -> `python`, `python3`.

    Identical on every host by construction.
    """
    return _PATH_SEPARATORS.split(token.strip('"'))[-1].lower().removesuffix(".exe")


def classify_hook_command(command: Any) -> str | None:
    """Which shadowable invocation form this hook uses, else `None`.

    `None` covers three different "not a finding" cases on purpose: the command
    is one of ours (`graphite init` maintains those), it does not resolve to the
    graphite package at all, or it cannot be parsed. Only the invocation HEAD is
    examined -- a command that merely mentions graphite in an argument, like a
    path or an `echo`, is not our business and must not be reported, because a
    check that cries wolf is one nobody reads.

    Never returns the command text. Callers report the form; these commands are
    mostly absolute path.
    """
    if not isinstance(command, str) or not command.strip():
        return None
    if command.startswith(_OWNED_COMMAND_PREFIXES):
        return None
    try:
        # posix=False keeps Windows backslashes intact; the POSIX lexer eats
        # them as escapes and would mangle every real consumer command.
        tokens = shlex.split(command, posix=False)
    except ValueError:
        return None  # unbalanced quotes: decline to guess
    if not tokens:
        return None
    stem = _executable_stem(tokens[0])
    if stem in _CONSOLE_SCRIPT_STEMS:
        return "console_script"
    if stem not in _INTERPRETER_STEMS:
        return None
    flags = tokens[1:]
    if "-m" not in flags:
        return None
    marker = flags.index("-m")
    module = flags[marker + 1].strip('"') if marker + 1 < len(flags) else ""
    if module.split(".")[0] != "graphite":
        return None
    return None if "-P" in flags[:marker] else "python_m_without_P"


#: Interpreter options whose value is the NEXT word (`-X utf8`, `-W ignore`).
_OPTIONS_WITH_A_VALUE = frozenset({"-X", "-W"})
_DOCUMENT_WORD = re.compile(r"[^\s`]+")
#: What a document wraps a command in: quotes, brackets, emphasis, and the
#: punctuation of the sentence around it.
_BEFORE_A_COMMAND = "\"'([{<*"
_AFTER_A_MODULE = "\"'.,;:)]}>*"


def count_unprotected_module_launches(text: str) -> int:
    """How many times a document launches the graphite package by `python -m` without `-P`.

    The same rule `classify_hook_command` applies to a hook, asked of prose:
    which words are an interpreter, where the module name ends and what counts
    as protected are all its answers, so a document and a hook cannot be judged
    by two rules. What differs is finding the command. A hook is one command; a
    document holds many beside ordinary words, so only options that directly
    follow the interpreter are read. A `-m` further along belongs to whatever
    came between.

    The words are read across line breaks: hard-wrapped prose can break a
    command inside its inline code, and an agent reads it as one command.

    Counted wherever it is written, a sentence warning against the form
    included: the text does not say which is which. A bare `graphite ...` is not
    counted. graphite's own text calls it equivalent, and it is not a module
    launch.
    """
    count = 0
    words = _DOCUMENT_WORD.findall(text)
    for index, word in enumerate(words):
        if _executable_stem(word.lstrip(_BEFORE_A_COMMAND)) not in _INTERPRETER_STEMS:
            continue
        options: list[str] = []
        cursor = index + 1
        while cursor < len(words) and words[cursor].startswith("-") and words[cursor] != "-m":
            options.append(words[cursor])
            if words[cursor] in _OPTIONS_WITH_A_VALUE and cursor + 1 < len(words):
                cursor += 1
                options.append(words[cursor])
            cursor += 1
        if cursor + 1 >= len(words) or words[cursor] != "-m":
            continue
        module = words[cursor + 1].strip(_AFTER_A_MODULE)
        if classify_hook_command(" ".join(["python", *options, "-m", module])) == "python_m_without_P":
            count += 1
    return count


def existing_mode(root: Path) -> str | None:
    settings = _load_settings(root / ".claude" / "settings.json")
    if not settings:
        return None
    hooks = settings.get("hooks")
    groups = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    for entry in groups if isinstance(groups, list) else []:
        if not isinstance(entry, dict):
            continue
        for hook in entry.get("hooks", []) if isinstance(entry.get("hooks"), list) else []:
            command = str(hook.get("command", "")) if isinstance(hook, dict) else ""
            if command.startswith(_OWNED_COMMAND_PREFIXES) and "pre-tool-use" in command:
                return "strict" if "--mode strict" in command else "remind"
    return None


def ensure_claude_settings(root: Path, *, mode: str | None = None) -> dict[str, Any]:
    path = root / ".claude" / "settings.json"
    resolved = mode or existing_mode(root) or DEFAULT_MODE
    if resolved not in _MODES:
        raise ValueError(f"unknown agent-hook mode: {resolved}")
    existed = path.exists()
    original = _load_settings(path)
    if original is None:
        return {"path": str(path), "changed": False, "action": "malformed settings", "mode": resolved}

    hooks_value = original.get("hooks")
    if "hooks" in original and not isinstance(hooks_value, dict):
        # A non-dict "hooks" value is foreign malformed content we must not
        # silently overwrite with {} — treat it like unparseable JSON: no-op.
        return {"path": str(path), "changed": False, "action": "malformed settings", "mode": resolved}
    hooks = dict(hooks_value) if isinstance(hooks_value, dict) else {}
    desired: dict[str, dict[str, Any]] = {
        "PreToolUse": {
            # The shells are matched because the previous matcher, "Grep|Glob",
            # named TOOLS rather than behaviour: `grep -rn ...` through the Bash
            # tool and `Select-String` through the PowerShell tool never reached
            # the hook at all, and consumer agents reported taking exactly those
            # routes for cross-file work. Enforcing on the Grep tool alone
            # enforces a naming convention, not a rule.
            #
            # `agent_hooks.handle_pre_tool_use` returns None for every shell
            # command that is not a repo-wide search, so matching the shells
            # here costs one fail-open hook invocation per command and never
            # interferes with ordinary work.
            "matcher": "Grep|Glob|Bash|PowerShell",
            "hooks": [{"type": "command", "command": _pre_tool_use_command(resolved)}],
        },
        "SessionStart": {
            "hooks": [{"type": "command", "command": _SESSION_START_COMMAND}],
        },
        "Stop": {
            "hooks": [{"type": "command", "command": _STOP_COMMAND}],
        },
    }
    changed = False
    for event, entry in desired.items():
        groups = _merge_owned(hooks.get(event), entry)
        if hooks.get(event) != groups:
            changed = True
        hooks[event] = groups

    if not changed:
        return {"path": str(path), "changed": False, "action": "already current", "mode": resolved}
    updated = {**original, "hooks": hooks}
    atomic_write_text(path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
    action = "updated" if existed else "created"
    return {"path": str(path), "changed": True, "action": action, "mode": resolved}

"""Every launch graphite tells an AGENT to type carries `-P` (channel round 345).

An agent runs these from a repository root. `python -m graphite` puts that
directory first on `sys.path`, so a `graphite.py` or a `graphite/` package
there runs in place of the installed one. graphite's own generated launches
(`.mcp.json`, the agent hooks, the git trampolines) already pass `-P`; the
text it hands to agents has to say the same thing.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from graphite import agent_hooks, bootstrap
from graphite import init as init_module

#: `python -m graphite`, with nothing between `python` and `-m`.
BARE = re.compile(r"python\s+-m\s+graphite")
HARDENED = "python -P -m graphite"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(init_module.GRAPHITE_DOC, id="GRAPHITE.md"),
        pytest.param(init_module.SHARED_POINTER, id="shared-pointer"),
        pytest.param(init_module.CURSOR_POINTER, id="cursor-pointer"),
        pytest.param(bootstrap.GRAPHITE_AGENTS_SECTION, id="agents-section"),
        pytest.param(agent_hooks.SESSION_CONTRACT, id="session-contract"),
        pytest.param(agent_hooks.PRE_TOOL_REMINDER, id="pre-tool-reminder"),
    ],
)
def test_text_written_for_agents_names_no_bare_launch(text: str) -> None:
    assert BARE.search(text) is None


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(init_module.GRAPHITE_DOC, id="GRAPHITE.md"),
        pytest.param(bootstrap.GRAPHITE_AGENTS_SECTION, id="agents-section"),
        pytest.param(agent_hooks.SESSION_CONTRACT, id="session-contract"),
        pytest.param(agent_hooks.PRE_TOOL_REMINDER, id="pre-tool-reminder"),
    ],
)
def test_text_written_for_agents_names_the_hardened_launch(text: str) -> None:
    # Dropping the launch line altogether would pass the test above.
    assert HARDENED in text


def test_the_managed_doc_says_what_the_flag_is_for() -> None:
    assert "`-P`" in init_module.GRAPHITE_DOC


def test_no_message_the_hooks_build_names_a_bare_launch() -> None:
    """The session-start status lines and the strict denial are built in code."""
    source = Path(agent_hooks.__file__).read_text(encoding="utf-8")
    assert BARE.search(source) is None

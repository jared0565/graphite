"""`serverInfo.version` is graphite's version, not the MCP SDK's (channel round 345)."""
from __future__ import annotations

import importlib.metadata

import pytest

pytest.importorskip("mcp")


def test_the_server_reports_graphites_own_version():
    import graphite
    from graphite.mcp_server import new_server

    reported = new_server().create_initialization_options().server_version

    assert reported == graphite.__version__
    # The defect was the SDK's version standing in for graphite's; where the
    # two happen to be equal this test could not tell them apart.
    assert graphite.__version__ != importlib.metadata.version("mcp")


def test_main_serves_the_server_that_reports_it(monkeypatch):
    """`main` must build its server through `new_server`, not a bare `Server`."""
    import graphite.mcp_server as mcp_server

    built = []

    def recording():
        raise_after = RuntimeError("built")
        built.append(True)
        raise raise_after

    monkeypatch.setattr(mcp_server, "new_server", recording)
    with pytest.raises(RuntimeError, match="built"):
        mcp_server.main()
    assert built == [True]

"""Smoke tests for the Graphite MCP server tools."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

# ONE deadline for the whole handshake, measured from before the server starts
# (#198). It is a HANG GUARD, not a tuned window: every wait returns the moment
# its reply arrives, so its size costs nothing while the server works.
#
# Derived, not raised until green. A real `graphite.mcp` child pays an
# interpreter start, the package imports and a build of two TypeScript files.
# Measured 2026-12-11 (Windows, CPython 3.14.5, n=20 each, the five replies of
# this exact handshake):
#   idle                         total p90  4.3s   (initialize max  2.4s)
#   24 CPU burners on 12 cores   total p90 35.4s   (initialize max 24.1s, max 38.8s)
# Under that load the old fixed 10s `initialize` window was exceeded by 19 of
# the 20 runs, which is the failure #198 saw while another full suite ran
# beside this one. 4x the loaded p90 of the total, the rule
# `cold_manifest_build_budget` in conftest.py follows, is 141.5s; 150s is that
# rounded up. Re-derive it if the server's startup or the load model changes.
#
# One deadline instead of a window per reply, for two reasons. A per-reply
# `queue.get(timeout=...)` restarts on every unrelated message, so a reply that
# follows other traffic was not bounded by it at all. And a single number makes
# the hang cost exact: a server that
# never answers costs this one test one guard plus teardown, on one worker. The
# test uses its own `tmp_path` and no shared cache, so nothing cascades.
_HANDSHAKE_HANG_GUARD_SECONDS = 150.0

# THE CEILING. CI runs pytest with `--timeout=120 --timeout-method=thread`, which
# calls `os._exit` and takes the whole xdist worker down with it. A guard above
# 120s therefore needs its own per-test timeout above its worst case: the guard,
# the two bounded `communicate(timeout=3)` waits on the failure path, the
# `wait(timeout=3)` in `finally`, and a minute for setup and the rest.
_TEST_TIMEOUT_SECONDS = int(_HANDSHAKE_HANG_GUARD_SECONDS) + 9 + 60

# What the reader thread posts when the server's stdout ends or emits something
# that is not JSON. `recv` fails at once on it: with a long guard, a crashed
# server must not be waited out.
_STREAM_ENDED = "stream_ended"


def _with_local_graphite_src() -> dict[str, str]:
    env = os.environ.copy()
    src = Path(__file__).resolve().parents[1] / "src"
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(src) if not existing else f"{src}{os.pathsep}{existing}"
    return env


def _call_tools(cwd: Path, hang_guard: float = _HANDSHAKE_HANG_GUARD_SECONDS) -> list[dict]:
    deadline = time.monotonic() + hang_guard
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "graphite.mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(cwd),
        env=_with_local_graphite_src(),
    )

    messages: "queue.Queue[dict]" = queue.Queue()
    pending: dict[int, dict] = {}

    def read_stdout() -> None:
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                messages.put({_STREAM_ENDED: "mcp server closed stdout"})
                return
            try:
                messages.put(json.loads(line))
            except json.JSONDecodeError:
                messages.put({_STREAM_ENDED: f"mcp server wrote a non-JSON line: {line!r}"})
                return

    threading.Thread(target=read_stdout, daemon=True).start()

    def send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def fail(reason: str) -> AssertionError:
        proc.terminate()
        try:
            _, stderr = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr = proc.communicate(timeout=3)
        return AssertionError(f"{reason}; stderr={stderr}")

    def recv(expected_id: int) -> dict:
        if expected_id in pending:
            return pending.pop(expected_id)
        while True:
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    raise queue.Empty
                msg = messages.get(timeout=remaining)
            except queue.Empty:
                raise fail(
                    f"timed out waiting for MCP response id={expected_id}: the "
                    f"{hang_guard:g}s handshake hang guard is spent"
                ) from None
            if _STREAM_ENDED in msg:
                raise fail(f"{msg[_STREAM_ENDED]} while waiting for MCP response id={expected_id}")
            msg_id = msg.get("id")
            if msg_id == expected_id:
                return msg
            if isinstance(msg_id, int):
                pending[msg_id] = msg

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
        )
        init = recv(1)
        assert init["result"]["serverInfo"]["name"] == "graphite"

        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = recv(2)
        tool_names = {t["name"] for t in tools["result"]["tools"]}
        assert tool_names >= {"graphite_query", "graphite_summary", "graphite_community", "graphite_refresh"}

        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "graphite_refresh", "arguments": {}}})
        refresh_result = recv(3)
        refresh_text = refresh_result["result"]["content"][0]["text"]
        refresh_data = json.loads(refresh_text)
        assert refresh_data["success"] is True, refresh_data

        send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "graphite_query", "arguments": {"query": "stats"}},
            }
        )
        query_result = recv(4)

        send({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "graphite_summary", "arguments": {}}})
        summary_result = recv(5)

        return [query_result, summary_result]
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.mark.timeout(_TEST_TIMEOUT_SECONDS)
def test_mcp_tools(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "math.ts").write_text(
        "export function add(a: number, b: number): number {\n  return a + b;\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "app.ts").write_text(
        "import { add } from './math';\n\nexport const total = add(1, 2);\n",
        encoding="utf-8",
    )

    results = _call_tools(tmp_path)
    query_text = results[0]["result"]["content"][0]["text"]
    summary_text = results[1]["result"]["content"][0]["text"]
    query_data = json.loads(query_text)
    summary_data = json.loads(summary_text)

    assert "node_count" in query_data
    assert query_data["node_count"] > 0
    assert "node_count" in summary_data
    assert "edge_count" in summary_data
    assert "god_nodes" in summary_data



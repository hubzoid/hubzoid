"""hubzoid.server: hosted MCP calls count as running work, so a drain before
a stop waits for them (a GET notification stream does not)."""
from __future__ import annotations

import asyncio

from hubzoid import server


def test_a_hosted_mcp_call_counts_as_running_work_until_it_ends():
    inflight = server._InFlight()
    seen = []

    async def mcp_app(scope, receive, send):
        seen.append((scope["method"], inflight.busy()))

    wrapped = server._CountCalls(mcp_app, inflight)
    asyncio.run(wrapped({"type": "http", "method": "POST"}, None, None))
    asyncio.run(wrapped({"type": "http", "method": "GET"}, None, None))
    assert seen == [("POST", True), ("GET", False)] and not inflight.busy()

    async def failing(scope, receive, send):
        raise RuntimeError("tool failed")

    try:
        asyncio.run(server._CountCalls(failing, inflight)({"type": "http", "method": "POST"}, None, None))
    except RuntimeError:
        pass
    assert not inflight.busy()

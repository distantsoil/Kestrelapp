"""#163 S0 probe P5 (design 1 item 6): does an MCP tool call outlive the POST that carried it?

The real SSE transport: `kestrel.mcp.server.sse_app()` served by uvicorn on a free loopback port,
as `serve_mcp` serves it, driven over `GET /sse` plus `POST /messages/` by a raw client. One tool
(`get_run_status`) has its work faked to block on an event. Loopback only; invented text only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json


async def _sse_messages(response, queue: asyncio.Queue) -> None:
    """Every SSE event on the stream, as (event name, data), in order."""
    event, data = "message", []
    async for line in response.aiter_lines():
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data.append(line[len("data:"):].strip())
        elif not line and data:
            await queue.put((event, "\n".join(data)))
            event, data = "message", []


async def _reply(queue: asyncio.Queue, request_id: int, within: float) -> dict:
    """The JSON-RPC reply with this id, read off the SSE stream."""
    async with asyncio.timeout(within):
        while True:
            event, data = await queue.get()
            if event == "message":
                message = json.loads(data)
                if message.get("id") == request_id:
                    return message


def test_an_mcp_tool_call_outlives_its_post(monkeypatch):
    """Pin (design 1 item 6), observed on 533a3f83 (fastmcp 3.4.10 on mcp 1.30.0): the POST that
    carries a `tools/call` is answered (202) while the tool is still running, so the tool call
    outlives its POST; the tool's result arrives later on the SSE stream, after it finishes. The
    POST was even answered before the tool started on one run: it acknowledges receipt only."""
    import httpx
    import uvicorn

    from kestrel.db import migrate
    from kestrel.db.engine import reset_engine
    from kestrel.desktop import shell
    from kestrel.mcp.server import sse_app
    from kestrel.web import queries, serve

    migrate.run_migrations()
    events: list[str] = []
    within = serve.GRACEFUL_REQUEST_S + 1

    gate: dict[str, asyncio.Event] = {}

    async def blocked(_session):
        events.append("tool started")
        gate["started"].set()
        await gate["release"].wait()
        events.append("tool finished")
        return {"invented": "a run that is not real", "latest_run": None}

    monkeypatch.setattr(queries, "live_activity", blocked)

    async def go() -> None:
        release = gate["release"] = asyncio.Event()
        tool_started = gate["started"] = asyncio.Event()
        sock, port = serve.bind_free_port(ladder=False, host="127.0.0.1")
        server = uvicorn.Server(uvicorn.Config(sse_app(), log_level="warning", lifespan="on"))
        server.install_signal_handlers = lambda: None
        ready = asyncio.Event()
        real_startup = server.startup

        async def startup(*args, **kwargs):
            await real_startup(*args, **kwargs)
            ready.set()

        server.startup = startup
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        base = f"http://127.0.0.1:{port}"
        try:
            async with asyncio.timeout(shell.QUIT_JOIN_S):
                await ready.wait()
            async with httpx.AsyncClient(timeout=shell.QUIT_JOIN_S) as client, client.stream(
                "GET", f"{base}/sse"
            ) as stream:
                queue: asyncio.Queue = asyncio.Queue()
                reader = asyncio.create_task(_sse_messages(stream, queue))
                try:
                    async with asyncio.timeout(shell.QUIT_JOIN_S):
                        event, endpoint = await queue.get()
                    assert event == "endpoint", (event, endpoint)
                    url = f"{base}{endpoint}"

                    async def post(message: dict) -> httpx.Response:
                        return await client.post(url, json={"jsonrpc": "2.0", **message})

                    await post({"id": 1, "method": "initialize", "params": {
                        "protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "invented-probe", "version": "0"}}})
                    await _reply(queue, 1, shell.QUIT_JOIN_S)
                    await post({"method": "notifications/initialized"})

                    async def call() -> int:
                        answer = await post({"id": 2, "method": "tools/call", "params": {
                            "name": "get_run_status", "arguments": {}}})
                        events.append(f"post answered {answer.status_code}")
                        return answer.status_code

                    calling = asyncio.create_task(call())
                    async with asyncio.timeout(shell.QUIT_JOIN_S):
                        await tool_started.wait()
                    await asyncio.wait({calling}, timeout=within)
                    events.append(f"tool released, post answered: {calling.done()}")
                    release.set()
                    await calling
                    result = await _reply(queue, 2, shell.QUIT_JOIN_S)
                finally:
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError, httpx.HTTPError):
                        await reader
            assert "error" not in result and not result["result"].get("isError"), result
        finally:
            release.set()
            server.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(serving), timeout=shell.QUIT_JOIN_S)
            except TimeoutError:
                server.force_exit = True
                await serving
            sock.close()
            await reset_engine()

    asyncio.run(go())
    # The POST may be answered before or after the tool starts (observed both ways); what is
    # pinned is that it is answered while the tool is still blocked.
    assert sorted(events[:2]) == ["post answered 202", "tool started"], events
    assert events[2:] == ["tool released, post answered: True", "tool finished"], events

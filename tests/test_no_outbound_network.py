"""The test suite refuses to reach any host but this machine (tests/conftest.py)."""

from __future__ import annotations

import asyncio
import socket

import httpx
import pytest
from conftest import OutboundNetworkInTest, _is_loopback


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.1", "::1", "[::1]", "localhost", None])
def test_loopback_hosts_are_allowed(host):
    assert _is_loopback(host)


@pytest.mark.parametrize("host", ["boards.example.com", "93.184.216.34", "10.0.0.5", "2001:db8::1"])
def test_other_hosts_are_not(host):
    assert not _is_loopback(host)


def test_a_dns_lookup_of_a_public_name_is_refused():
    with pytest.raises(OutboundNetworkInTest):
        socket.getaddrinfo("boards.example.com", 443)


def test_a_direct_connection_to_a_public_address_is_refused():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(OutboundNetworkInTest):
            s.connect(("93.184.216.34", 443))


def test_an_async_http_client_cannot_reach_a_public_host():
    async def go():
        async with httpx.AsyncClient() as client:
            await client.get("https://boards.example.com/v1/jobs")

    with pytest.raises((OutboundNetworkInTest, httpx.ConnectError)) as info:
        asyncio.run(go())
    # The guard names the host it refused; compared whole, not as a substring (CodeQL).
    # httpx hands the resolver the host as bytes.
    assert str(info.value) in {
        "test tried to look up 'boards.example.com'",
        "test tried to look up b'boards.example.com'",
    }


def test_loopback_still_connects():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2) as client:
            conn, _ = server.accept()
            with conn:
                client.sendall(b"ok")
                assert conn.recv(2) == b"ok"


def test_this_machines_own_name_is_allowed():
    assert _is_loopback(socket.gethostname())
    socket.getaddrinfo(socket.gethostname(), None)


def test_a_name_the_machine_got_after_the_run_began_is_allowed(monkeypatch):
    assert not _is_loopback("Renamed-Mac.example.com")
    monkeypatch.setattr(socket, "gethostname", lambda: "Renamed-Mac.example.com")
    assert _is_loopback("Renamed-Mac.example.com")
    assert not _is_loopback("boards.example.com")



def test_the_served_app_cannot_reach_a_public_host():
    """D-TEST-792: the app a browser test drives runs on the loop uvicorn picks for it
    (web.serve._make_server, as running_server builds it). That loop must be one the guard sees:
    uvloop resolves and connects in libuv and went around it unseen, on Linux and macOS only."""
    import threading

    from kestrel.web.serve import _make_server, bind_free_port, wait_for_health

    seen: list[BaseException | None] = []

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while (msg := await receive())["type"] != "lifespan.shutdown":
                await send({"type": msg["type"] + ".complete"})
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["path"] == "/out":
            try:
                async with httpx.AsyncClient() as c:
                    await c.get("https://boards.example.com/")
                seen.append(None)
            except BaseException as exc:  # noqa: BLE001 - recorded for the assertion below
                seen.append(exc)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"status":"ok"}'})

    sock, port = bind_free_port(ladder=False, host="127.0.0.1")
    server = _make_server(app, log_level="warning")
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        assert wait_for_health(port, timeout=15.0)
        with httpx.Client() as c:
            c.get(f"http://127.0.0.1:{port}/out", timeout=15.0)
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
    assert len(seen) == 1
    assert isinstance(seen[0], OutboundNetworkInTest), repr(seen[0])

"""Access from other devices follows this computer to a new network (D-SEC-39991).

The Host and Origin checks of the web app and the MCP port allow this computer's own addresses.
The list was read once at start, so after sleep or a new network the phone was refused until a
restart, and the web app read it again on the event loop for every change. Invented addresses;
nothing leaves the process."""

from __future__ import annotations

import asyncio
import socket
import sys

import pytest
from fastapi.testclient import TestClient

from kestrel.web import auth

KEY = "invented-lan-key"
FIRST, SECOND = "192.168.7.20", "10.44.5.6"
PHONE = ("192.168.7.31", 5000)


class Network:
    """What the operating system answers, and how often and from where it was asked."""

    def __init__(self) -> None:
        self.ip = FIRST
        self.now = 1000.0
        self.reads = 0
        self.on_the_loop = 0

    def lan_host_ip(self) -> str:
        self.reads += 1
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self.on_the_loop += 1
        return self.ip


@pytest.fixture
def network(monkeypatch, _isolate_data_home):
    from kestrel.db import migrate

    real_name = socket.gethostname

    def no_name() -> str:
        # Windows asks for the name whenever an event loop starts; only auth goes without it.
        if sys._getframe(1).f_globals["__name__"] == auth.__name__:
            raise OSError("no host name in this test")
        return real_name()

    migrate.run_migrations()
    net = Network()
    monkeypatch.setenv("KESTREL_SERVER__BIND_ALL", "true")
    monkeypatch.setattr(auth, "lan_host_ip", net.lan_host_ip)
    monkeypatch.setattr(socket, "gethostname", no_name)  # this machine's own is never looked up
    monkeypatch.setattr(auth, "_monotonic", lambda: net.now, raising=False)
    auth.set_cached_key(KEY)
    yield net
    auth.reset_cache()


@pytest.fixture
def web(network):
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False), base_url=f"http://{FIRST}:8765", client=PHONE,
                    headers={"X-Kestrel-Key": KEY}, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def mcp(network):
    from kestrel.mcp.server import sse_app

    with TestClient(sse_app(bind_all=True), base_url="http://127.0.0.1:9110", client=PHONE,
                    headers={"X-Kestrel-Key": KEY}, raise_server_exceptions=False) as c:
        yield c


def _change(web, host: str) -> int:
    """A change sent from Kestrel's own page, opened at `host`."""
    return web.post("/api/scan/now",
                    headers={"Host": f"{host}:8765", "Origin": f"http://{host}:8765"}).status_code


def _call(mcp, host: str, origin: str | None = None) -> int:
    headers = {"Host": f"{host}:9110", **({"Origin": origin} if origin else {})}
    return mcp.post("/messages/?session_id=abc", json={"jsonrpc": "2.0", "method": "ping"},
                    headers=headers).status_code


def test_the_phone_reaches_kestrel_at_its_new_address_without_a_restart(web, network):
    assert _change(web, FIRST) == 200
    network.ip, network.now = SECOND, network.now + 3
    assert web.get("/health", headers={"Host": f"{SECOND}:8765"}).status_code == 200
    assert _change(web, SECOND) == 200


def test_the_mcp_port_answers_at_the_new_address_without_a_restart(mcp, network):
    assert _call(mcp, FIRST) not in (403, 421)
    network.ip, network.now = SECOND, network.now + 3
    assert _call(mcp, SECOND, f"http://{SECOND}:9110") not in (403, 421)


def test_the_address_lookup_never_runs_on_the_event_loop(web, mcp, network):
    for _ in range(3):
        assert _change(web, FIRST) == 200
        assert _call(mcp, FIRST) not in (403, 421)
        network.now += 60
    assert network.reads and network.on_the_loop == 0


def test_an_address_this_computer_no_longer_has_is_refused(web, mcp, network):
    assert _change(web, FIRST) == 200
    assert _call(mcp, FIRST) not in (403, 421)
    network.ip, network.now = SECOND, network.now + 60
    assert _change(web, FIRST) == 400
    assert _call(mcp, FIRST) == 421


@pytest.mark.parametrize("host", ["evil.example", "192.168.7.99", "10.44.5.6.evil.example"])
def test_a_name_that_is_not_this_computers_is_refused_before_and_after_a_change(
    web, mcp, network, host
):
    """DNS rebinding: a foreign name that leads to this computer is still not its name."""
    for _ in range(2):
        assert web.get("/health", headers={"Host": f"{host}:8765"}).status_code == 400
        assert _change(web, host) == 400
        assert web.post("/api/scan/now",
                        headers={"Origin": f"http://{host}:8765"}).status_code == 403
        assert _call(mcp, host) == 421
        assert _call(mcp, FIRST, f"http://{host}:9110") == 403
        network.ip, network.now = SECOND, network.now + 3
        web.get("/health", headers={"Host": f"{SECOND}:8765"})
        network.ip = FIRST
        network.now += 60


def test_unknown_names_cannot_make_kestrel_look_its_addresses_up_again_and_again(web, network):
    web.get("/health")
    before = network.reads
    for n in range(20):
        web.get("/health", headers={"Host": f"n{n}.evil.example"})
    assert network.reads == before


def test_the_window_on_this_computer_waits_for_no_lookup(network):
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False), base_url="http://127.0.0.1:8765",
                    client=("127.0.0.1", 1)) as c:
        before = network.reads
        assert c.get("/health").status_code == 200
        r = c.post("/api/scan/now", headers={"Origin": "http://127.0.0.1:8765"})
        assert r.status_code == 200
    assert network.reads == before

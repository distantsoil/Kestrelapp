"""Kestrel frees model memory only on this computer (D-VRAM-11, D-LLM-38301).

Invariant: an unload (keep_alive 0), and the /api/ps read before it, goes only to the Ollama on
this computer. What a step does on a network server never touches this computer's models, and a
step here never touches a network server's.

The real client, the real worker and the doctor's real probe client run against stand-in model
servers on loopback ports. The network server's address (a literal private one) is connected to
its stand-in, so a request to it is seen there; no Ollama is contacted.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.config import get_settings
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Opportunity, Task
from kestrel.llm.client import LLMClient, ModelLoadCrashed, OllamaClient
from kestrel.pipeline._shared import HandlerOutcome
from kestrel.pipeline.worker import TierStats, Worker
from tests import test_pipeline_view as pipeline_view

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

NETWORK_HOST = "192.168.1.50"
CRASH = {"error": "llama-server process has terminated: exit status 0xc0000005"}
REPLY = {"choices": [{"message": {"content": "{}"}}], "usage": {}}
MSGS = [{"role": "user", "content": "INVENTED PROMPT TEXT"}]
CHAT, PS, UNLOAD = "/v1/chat/completions", "/api/ps", "/api/generate"
UNLOADED = "the unload was answered"
OTHER_MODEL = "invented-other:8b"  # what every stand-in lists as loaded


class _Server(ThreadingHTTPServer):
    """A stand-in model server: its first `crashes` chats answer Ollama's load crash, /api/ps
    lists one loaded model, and every request is recorded as (path, model)."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.crashes = 0
        self.slow_unload_s = 0.0  # when set, an unload takes this long and records its end too
        self.loaded = [OTHER_MODEL]
        self.seen: list[tuple[str, str | None]] = []
        self.unloads: list[dict] = []
        self.url = f"http://127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format: str, *args) -> None:
        pass

    def _answer(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.server.seen.append((self.path, None))
        self._answer(200, {"models": [{"name": m, "model": m} for m in self.server.loaded]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.path, body.get("model")))
        if self.path == UNLOAD:
            self.server.unloads.append(body)
            if self.server.slow_unload_s:
                time.sleep(self.server.slow_unload_s)
                self.server.seen.append((UNLOADED, body.get("model")))
        if self.path == CHAT and self.server.crashes > 0:
            self.server.crashes -= 1
            self._answer(500, CRASH)
            return
        self._answer(200, REPLY)


@pytest.fixture
def servers(monkeypatch):
    """`here`: the Ollama on this computer. `second`: another model server on this computer.
    `network`: an Ollama elsewhere on the local network."""
    made = {name: _Server() for name in ("here", "second", "network")}
    for server in made.values():
        threading.Thread(target=server.serve_forever, daemon=True).start()
    network = made["network"]
    network.url = f"http://{NETWORK_HOST}:11434"

    # Only the connection is redirected, for the async client and the doctor's blocking one: the
    # request itself still carries the network address, and conftest's guard stays in place.
    real_async = asyncio.base_events.BaseEventLoop.create_connection
    real_sync = socket.create_connection

    async def create_connection(self, protocol_factory, host=None, port=None, **kw):
        if host == NETWORK_HOST:
            host, port = "127.0.0.1", network.server_port
        return await real_async(self, protocol_factory, host, port, **kw)

    def create_connection_sync(address, *args, **kw):
        if address[0] == NETWORK_HOST:
            address = ("127.0.0.1", network.server_port)
        return real_sync(address, *args, **kw)

    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "create_connection", create_connection)
    monkeypatch.setattr(socket, "create_connection", create_connection_sync)
    yield SimpleNamespace(**made)
    for server in made.values():
        server.shutdown()
        server.server_close()


def _settings(servers, *, native: str, tier1: str, tier2: str = "here"):
    """Settings whose Tier 1 and Tier 2 each run on the named stand-in and whose Ollama address
    (`ollama_native_url`) is the stand-in `native`."""
    s = get_settings().model_copy(deep=True)
    s.llm.ollama_native_url = getattr(servers, native).url
    base = s.llm.backends[s.llm.tiers["tier1"].backend]
    for name in ("here", "second", "network"):
        s.llm.backends[f"invented-{name}"] = base.model_copy(
            update={"base_url": f"{getattr(servers, name).url}/v1"})
    for tier, name in (("tier1", tier1), ("tier2", tier2)):
        s.llm.tiers[tier] = s.llm.tiers[tier].model_copy(update={"backend": f"invented-{name}"})
    return s


def _paths(server: _Server) -> list[str]:
    return [path for path, _model in server.seen]


# (where the step runs, which server the Ollama address names); at least one is on the network.
ELSEWHERE = [("network", "here"), ("network", "network"), ("here", "network")]


# ------------------------------------------------------------------------ after a load crash
@pytest.mark.parametrize(("runs_on", "native"), ELSEWHERE)
async def test_a_crash_involving_a_network_server_gets_one_plain_retry(servers, runs_on, native):
    crashed = getattr(servers, runs_on)
    crashed.crashes = 1
    settings = _settings(servers, native=native, tier1=runs_on)
    assert await LLMClient(settings).complete(tier="tier1", messages=MSGS) is not None
    assert _paths(crashed) == [CHAT, CHAT]
    others = [s for s in (servers.here, servers.second, servers.network) if s is not crashed]
    assert [s.seen for s in others] == [[], []]


@pytest.mark.parametrize(("runs_on", "native"), ELSEWHERE)
async def test_a_second_crash_involving_a_network_server_is_the_plain_error(
    servers, runs_on, native
):
    crashed = getattr(servers, runs_on)
    crashed.crashes = 5
    settings = _settings(servers, native=native, tier1=runs_on)
    with pytest.raises(ModelLoadCrashed) as err:
        await LLMClient(settings).complete(tier="tier1", messages=MSGS)
    assert err.value.message == ModelLoadCrashed.PLAIN_MESSAGE
    assert _paths(crashed) == [CHAT, CHAT]  # one retry, no more
    others = [s for s in (servers.here, servers.second, servers.network) if s is not crashed]
    assert [s.seen for s in others] == [[], []]


@pytest.mark.parametrize("runs_on", ["here", "second"])
async def test_a_crash_on_this_computer_still_frees_this_computers_memory(servers, runs_on):
    """Unchanged, a second model server on this computer included: one memory, one recovery."""
    crashed = getattr(servers, runs_on)
    crashed.crashes = 1
    settings = _settings(servers, native="here", tier1=runs_on)
    assert await LLMClient(settings).complete(tier="tier1", messages=MSGS) is not None
    assert _paths(crashed).count(CHAT) == 2
    assert [p for p in _paths(servers.here) if p != CHAT] == [PS, UNLOAD]
    assert servers.here.unloads == [{"model": OTHER_MODEL, "keep_alive": 0}]
    assert servers.network.seen == []


async def test_a_crash_at_localhost_still_recovers(servers):
    """The other spelling of this computer: the step at localhost, the address at 127.0.0.1."""
    servers.here.crashes = 1
    settings = _settings(servers, native="here", tier1="here")
    backend = settings.llm.backends["invented-here"]
    backend.base_url = backend.base_url.replace("127.0.0.1", "localhost")
    assert await LLMClient(settings).complete(tier="tier1", messages=MSGS) is not None
    assert _paths(servers.here) == [CHAT, PS, UNLOAD, CHAT]


# ------------------------------------------------------------------------- on a tier switch
def _drain(settings, *steps, concurrency: int = 1, sends: bool = True) -> None:
    """The real worker drains each step in turn: (task type, one override or None per task).
    Every task is one real client call on the settings the worker resolved for it, or none when
    `sends` is False (a role the step passes over)."""
    ids = list(asyncio.run(pipeline_view._seed()).values())

    def handler(tier: str):
        async def score(sm, client, settings, *, opportunity_id, profiles, **kw):
            if sends or tier == "tier2":
                await client.complete(tier=tier, messages=MSGS)
            return HandlerOutcome("t1_pass" if tier == "tier1" else "t2_done", 1)

        return score

    async def go() -> None:
        engine = make_async_engine(paths.db_path())
        try:
            sm = async_sessionmaker(engine, expire_on_commit=False)
            worker = Worker(sm, LLMClient(settings), settings)
            for task_type, overrides in steps:
                async with sm() as s:
                    for oid, override in zip(ids, overrides, strict=False):
                        (await s.get(Opportunity, oid)).stage = (
                            "t0_pass" if task_type == "t1" else "t1_pass")
                        payload = {"opportunity_id": oid}
                        if override is not None:  # as Score again queues it
                            payload |= {"model_override": override, "rescore": True}
                        s.add(Task(type=task_type, payload=payload, status="pending"))
                    await s.commit()
                stats = TierStats()
                await worker.drain_tier(
                    task_type, concurrency, handler("tier1" if task_type == "t1" else "tier2"),
                    stats)
                assert (stats.completed, stats.errors) == (len(overrides), 0)
        finally:
            await engine.dispose()

    asyncio.run(go())


def _run_both_tiers(settings) -> None:
    _drain(settings, ("t1", [None]), ("t2", [None]))


def _chats(servers) -> list[tuple[str, str]]:
    """(server, model) of every chat, to show that each step ran where the case says."""
    return [(name, model) for name in ("here", "second", "network")
            for path, model in getattr(servers, name).seen if path == CHAT]


@pytest.mark.parametrize(
    ("tier1", "tier2", "native"),
    [("network", "here", "here"), ("here", "network", "here"), ("network", "network", "here"),
     ("network", "network", "network"), ("here", "here", "network"),
     ("second", "here", "here")],  # that model ran on another server, not on this Ollama
)
def test_a_tier_switch_unloads_nothing_the_ollama_here_did_not_run(servers, tier1, tier2, native):
    settings = _settings(servers, native=native, tier1=tier1, tier2=tier2)
    first, second = (settings.llm.tiers[t].model for t in ("tier1", "tier2"))
    assert first != second
    _run_both_tiers(settings)
    assert sorted(_chats(servers)) == sorted([(tier1, first), (tier2, second)])
    every = [p for name in ("here", "second", "network") for p in _paths(getattr(servers, name))]
    assert every == [CHAT, CHAT]


@pytest.mark.parametrize("tier2", ["here", "second"])
def test_a_tier_switch_on_this_computer_still_unloads_the_previous_model(servers, tier2):
    """Unchanged: the previous step's model ran on the Ollama here and the next step needs the
    same computer's memory."""
    settings = _settings(servers, native="here", tier1="here", tier2=tier2)
    first = settings.llm.tiers["tier1"].model
    _run_both_tiers(settings)
    assert servers.here.seen[:2] == [(CHAT, first), (UNLOAD, first)]
    assert servers.here.unloads == [{"model": first, "keep_alive": 0}]
    assert servers.second.unloads == servers.network.unloads == []


# ------------------------------------------- a model picked for one run or one Score again
# The step runs where the pick says, not where the step is configured.
PICKED = "kestrel-tier3"  # its context window holds either step's prompt


def _pick(server: str) -> dict:
    return {"backend": f"invented-{server}", "model": PICKED}


def _models(settings) -> tuple[str, str]:
    return settings.llm.tiers["tier1"].model, settings.llm.tiers["tier2"].model


def test_a_pick_on_this_computer_unloads_the_previous_model_first(servers):
    """Tier 2 is configured on the network and the task's own model runs here."""
    settings = _settings(servers, native="here", tier1="here", tier2="network")
    first, _second = _models(settings)
    _drain(settings, ("t1", [None]), ("t2", [_pick("here")]))
    assert servers.here.seen == [(CHAT, first), (UNLOAD, first), (CHAT, PICKED)]
    assert servers.network.seen == []


def test_a_pick_on_the_network_unloads_nothing(servers):
    """The reverse: Tier 2 is configured here and the task's own model runs on the network."""
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    first, _second = _models(settings)
    _drain(settings, ("t1", [None]), ("t2", [_pick("network")]))
    assert servers.here.seen == [(CHAT, first)]
    assert servers.network.seen == [(CHAT, PICKED)]


@pytest.mark.parametrize(("configured", "picked"), [("network", "here"), ("here", "network")])
def test_mixed_picks_in_one_drain_unload_before_the_task_that_runs_here(
    servers, configured, picked
):
    settings = _settings(servers, native="here", tier1="here", tier2=configured)
    first, second = _models(settings)
    _drain(settings, ("t1", [None]), ("t2", [None, _pick(picked)]))
    here, there = (PICKED, second) if picked == "here" else (second, PICKED)
    assert servers.here.seen == [(CHAT, first), (UNLOAD, first), (CHAT, here)]
    assert servers.network.seen == [(CHAT, there)]


def test_the_picked_model_that_ran_here_is_the_one_unloaded(servers):
    """Tier 1 is configured on the network; Score again ran it here on another model."""
    settings = _settings(servers, native="here", tier1="network", tier2="here")
    _first, second = _models(settings)
    _drain(settings, ("t1", [_pick("here")]), ("t2", [None]))
    assert servers.here.seen == [(CHAT, PICKED), (UNLOAD, PICKED), (CHAT, second)]
    assert servers.network.seen == []


def test_a_configured_model_that_did_not_run_here_is_not_unloaded(servers):
    """Tier 1 is configured here; its one task ran on the network."""
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    _first, second = _models(settings)
    _drain(settings, ("t1", [_pick("network")]), ("t2", [None]))
    assert servers.here.seen == [(CHAT, second)]
    assert servers.network.seen == [(CHAT, PICKED)]


def test_a_step_that_sent_nothing_leaves_nothing_to_unload(servers):
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    _first, second = _models(settings)
    _drain(settings, ("t1", [None]), ("t2", [None]), sends=False)
    assert servers.here.seen == [(CHAT, second)]


def test_every_model_the_previous_step_ran_here_is_unloaded(servers):
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    first, second = _models(settings)
    _drain(settings, ("t1", [None, _pick("here")]), ("t2", [None]))
    assert sorted(servers.here.seen[:2]) == sorted([(CHAT, first), (CHAT, PICKED)])
    assert sorted(servers.here.seen[2:4]) == sorted([(UNLOAD, first), (UNLOAD, PICKED)])
    assert servers.here.seen[4:] == [(CHAT, second)]


@pytest.fixture
def unloads_at_once(monkeypatch):
    """How many unloads were under way each time one was sent. Every one gives the loop many
    turns before it goes out, so any sent beside it are counted; no clock is involved."""
    from kestrel.llm import egress

    real, under_way, counts = egress.send, [0], []

    async def send(client, url, **kw):
        if not url.endswith(UNLOAD):
            return await real(client, url, **kw)
        under_way[0] += 1
        for _ in range(50):
            await asyncio.sleep(0)
        counts.append(under_way[0])
        try:
            return await real(client, url, **kw)
        finally:
            under_way[0] -= 1

    monkeypatch.setattr(egress, "send", send)
    return counts


def test_the_unloads_before_a_step_wait_together(servers, unloads_at_once):
    """An Ollama that is slow to answer costs one wait, not one for each remembered model."""
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    first, second = _models(settings)
    _drain(settings, ("t1", [None, _pick("here")]), ("t2", [None]))
    assert sorted(servers.here.seen[2:4]) == sorted([(UNLOAD, first), (UNLOAD, PICKED)])
    assert servers.here.seen[4:] == [(CHAT, second)]  # still only after both
    assert unloads_at_once == [2, 2]


async def test_the_unloads_after_a_crash_wait_together(servers, unloads_at_once):
    servers.here.crashes = 1
    servers.here.loaded = [OTHER_MODEL, "invented-third:8b"]
    settings = _settings(servers, native="here", tier1="here")
    assert await LLMClient(settings).complete(tier="tier1", messages=MSGS) is not None
    assert _paths(servers.here) == [CHAT, PS, UNLOAD, UNLOAD, CHAT]
    assert unloads_at_once == [2, 2]


@pytest.mark.parametrize(("address", "asked"), [
    ("http://127.0.0.1:11434", True),
    (f"http://{NETWORK_HOST}:11434", False),
    ("http://203.0.113.9:11434", False),  # the internet
    ("http://invented-box:11434", False),  # a name is never looked up
])
async def test_unload_model_itself_asks_only_this_computer(monkeypatch, address, asked):
    """Its own rule, whatever its callers checked first: nothing reaches the sender."""
    from kestrel.llm import client as client_mod

    sent: list[str] = []

    async def send(client, url, **kw):
        sent.append(url)
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    monkeypatch.setattr(client_mod.egress, "send", send)
    async with httpx.AsyncClient() as http:
        assert await client_mod.unload_model(http, address, OTHER_MODEL) is asked
    assert sent == ([f"{address}{UNLOAD}"] if asked else [])


def test_the_model_the_next_task_uses_is_never_unloaded(servers):
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    _drain(settings, ("t1", [_pick("here")]), ("t2", [_pick("here")]))
    assert servers.here.seen == [(CHAT, PICKED), (CHAT, PICKED)]


def test_no_task_starts_here_until_the_unload_is_answered(servers):
    """Two tasks at once: the second waits for the unload the first one started."""
    servers.here.slow_unload_s = 0.4
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    first, second = _models(settings)
    _drain(settings, ("t1", [None]), ("t2", [None, None]), concurrency=2)
    assert servers.here.seen == [
        (CHAT, first), (UNLOAD, first), (UNLOADED, first), (CHAT, second), (CHAT, second)]


def test_a_step_with_no_queued_work_is_not_the_next_step(servers):
    settings = _settings(servers, native="here", tier1="here", tier2="here")
    first, second = _models(settings)
    _drain(settings, ("t1", [None]), ("t2", []), ("t1", [None]), ("t2", [None]))
    assert servers.here.seen == [
        (CHAT, first), (CHAT, first), (UNLOAD, first), (CHAT, second)]


# --------------------------------------------------------------------- the doctor's probes
def _probe(servers, runs_on: str, native: str) -> None:
    from kestrel.doctor import _ProbeClient

    client = OllamaClient(f"{getattr(servers, runs_on).url}/v1", getattr(servers, native).url)
    _ProbeClient(client).chat("kestrel-tier1", MSGS)


@pytest.mark.parametrize(("runs_on", "native"), ELSEWHERE)
def test_a_doctor_probe_involving_a_network_server_unloads_nothing(servers, runs_on, native):
    probed = getattr(servers, runs_on)
    probed.crashes = 1
    _probe(servers, runs_on, native)
    assert _paths(probed) == [CHAT, CHAT]
    others = [s for s in (servers.here, servers.second, servers.network) if s is not probed]
    assert [s.seen for s in others] == [[], []]


def test_a_doctor_probe_on_this_computer_still_unloads(servers):
    servers.here.crashes = 1
    _probe(servers, "here", "here")
    assert _paths(servers.here) == [PS, UNLOAD, CHAT, PS, UNLOAD, CHAT]

"""#230 step 5a, the doorway under the client: `kestrel/llm/egress.py` `send` is the one place in
kestrel/llm that posts a model request, and the one place that asks the stored consent state
immediately before a request to an online provider.

INVARIANT: no request to an online provider leaves `LLMClient` without the stored state being
read immediately before it, once per request, including a repair and a retry on the same client.

Held here:
- every post, put, patch, request or stream call in kestrel/llm is `egress.send` or one of the
  listed local-engine calls (each with its reason and its exact count), so a new direct post in
  any module fails, naming the file and function;
- `LLMClient.complete` (both of its requests) and `LLMClient.embed` go through `egress.send`;
- one online request reads the stored state exactly once, and a request to this computer never;
- a send that ends before the request is made (held for consent, or cancelled during the state
  check) leaves the in-flight count as it found it and closes the client it opened (the one
  side-effect difference of this step, D-ARCH-13).

Invented keys, models and text; nothing leaves the machine.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import httpx
import pytest

from kestrel.config import get_settings
from kestrel.db.engine import get_sessionmaker
from kestrel.llm import client as client_mod
from kestrel.llm import consent
from kestrel.llm.client import LLMClient, OnlineSendHeld
from kestrel.services import setup_state
from tests.test_online_send_gate import ASK, IN_USE, _load, _put
from tests.test_settings_routes import _client

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ROOT = Path(__file__).resolve().parents[1]
LLM = ROOT / "kestrel" / "llm"

# The method names that put a request on the wire through an httpx client or the httpx module.
WIRE_METHODS = frozenset({"post", "put", "patch", "request", "stream"})

# Every wire call in kestrel/llm that is not egress.send, by (file, function), with its exact
# count and why it stays: send itself and the five local-engine POST sites. A new site, a
# changed count or a listed site that is gone fails.
LISTED: dict[tuple[str, str], tuple[int, str]] = {
    ("kestrel/llm/egress.py", "send"): (1, "the doorway itself"),
    ("kestrel/llm/client.py", "OllamaClient.unload_others"): (
        1, "the local engine's own unload (/api/generate keep_alive 0) on the native URL; "
           "model names only"),
    ("kestrel/llm/client.py", "OllamaClient.show"): (
        1, "the local engine's /api/show on the native URL; a model name only"),
    ("kestrel/llm/client.py", "OllamaClient.chat"): (
        1, "the sync client of the local backend (doctor, bench, CLI); every caller builds it "
           "from llm.backends['local'], and memo step 5a routes complete and embed only"),
    ("kestrel/llm/client.py", "OllamaClient.chat_with_usage"): (
        1, "as OllamaClient.chat: the doctor's thinking check on the local backend"),
    ("kestrel/llm/client.py", "unload_model"): (
        1, "the local engine's unload on the native URL (worker tier switch, load-crash "
           "recovery); a model name only"),
}

# The request sites that go through the doorway, by function, with their exact count.
THROUGH_SEND: dict[tuple[str, str], int] = {
    ("kestrel/llm/client.py", "LLMClient.complete"): 2,  # the request, the load-crash retry
    ("kestrel/llm/client.py", "LLMClient.embed"): 1,
}


def _sites(path: Path) -> tuple[dict[str, int], dict[str, int]]:
    """(wire calls, egress.send calls) per qualified function name in one module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    wire: dict[str, int] = {}
    sends: dict[str, int] = {}

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                name = ".".join(scope) or "<module>"
                owner = child.func.value
                owner_name = owner.id if isinstance(owner, ast.Name) else None
                if child.func.attr == "send" and owner_name in ("egress", "_egress"):
                    sends[name] = sends.get(name, 0) + 1
                elif child.func.attr in WIRE_METHODS:
                    wire[name] = wire.get(name, 0) + 1
            visit(child, scope)

    visit(tree, [])
    return wire, sends


def _all_sites() -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    wire: dict[tuple[str, str], int] = {}
    sends: dict[tuple[str, str], int] = {}
    for path in sorted(LLM.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        w, s = _sites(path)
        wire.update({(rel, fn): n for fn, n in w.items()})
        sends.update({(rel, fn): n for fn, n in s.items()})
    return wire, sends


def test_no_module_in_the_llm_layer_posts_except_through_send():
    wire, _ = _all_sites()
    unlisted = sorted(f"{f}:{fn} ({n})" for (f, fn), n in wire.items() if (f, fn) not in LISTED)
    assert not unlisted, (
        "a request is posted in kestrel/llm without going through egress.send: "
        f"{unlisted}; route it through kestrel.llm.egress.send"
    )
    changed = sorted(f"{f}:{fn} {wire.get((f, fn), 0)} != {n}"
                     for (f, fn), (n, _why) in LISTED.items() if wire.get((f, fn), 0) != n)
    assert not changed, f"a listed wire call changed or is gone: {changed}"


def test_complete_and_embed_go_through_send():
    _, sends = _all_sites()
    assert sends == THROUGH_SEND


def test_the_owner_test_finds_a_direct_post_in_a_new_module(tmp_path):
    """The guard can fail: a scratch function that posts directly is named."""
    scratch = tmp_path / "scratch.py"
    scratch.write_text(
        "async def bypass(client, url):\n    return await client.post(url, json={})\n",
        encoding="utf-8",
    )
    wire, sends = _sites(scratch)
    assert wire == {"bypass": 1} and sends == {}


# ------------------------------------------------------------------- the state read, per request
@pytest.fixture
def wire(monkeypatch) -> list[httpx.Request]:
    """Every request that reaches a real transport is recorded and refused."""
    sent: list[httpx.Request] = []

    async def ahandle(self, request):
        sent.append(request)
        raise httpx.ConnectError("test: the network is closed")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    return sent


@pytest.fixture
def key(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")


def test_one_online_request_reads_the_stored_state_once(monkeypatch, key, wire):
    reads: list[int] = []
    real = consent.inference_now

    async def counted(settings):
        reads.append(1)
        return await real(settings)

    async def go():
        sm = get_sessionmaker()
        async with sm() as s:
            await _put(s, **IN_USE)
        settings = await _load(sm)
        monkeypatch.setattr(consent, "inference_now", counted)
        with pytest.raises(httpx.ConnectError):
            await LLMClient(settings).complete(tier="tier2", messages=ASK)

    with _client():
        asyncio.run(go())
    assert len(reads) == 1
    assert [r.url.host for r in wire] == ["openrouter.ai"]


def test_a_request_to_this_computer_reads_no_stored_state(monkeypatch, wire):
    reads: list[int] = []

    async def counted(settings):
        reads.append(1)
        raise AssertionError("a local request must not read the online state")

    monkeypatch.setattr(consent, "inference_now", counted)
    settings = get_settings().model_copy(deep=True)
    tier = settings.llm.tiers["tier1"]
    assert not settings.llm.backends[tier.backend].external
    with pytest.raises(httpx.ConnectError):
        asyncio.run(LLMClient(settings).complete(tier="tier1", messages=ASK))
    assert reads == []
    assert len(wire) == 1


# ----------------------------------------------------------- a held send cleans up after itself
def test_a_held_send_leaves_the_in_flight_count_and_closes_its_own_client(key, wire):
    opened: list[httpx.AsyncClient] = []

    async def go():
        sm = get_sessionmaker()
        async with sm() as s:
            await _put(s, **IN_USE)
        settings = await _load(sm)
        llm = LLMClient(settings)
        real_new = llm._new_client

        def tracked(backend):
            c = real_new(backend)
            opened.append(c)
            return c

        llm._new_client = tracked
        model = settings.llm.tiers["tier2"].model
        before = client_mod.in_flight(model)
        async with sm() as s:
            await setup_state.set_run_mode(s, "local", settings)
            await s.commit()
        with pytest.raises(OnlineSendHeld):
            await llm.complete(tier="tier2", messages=ASK)
        return before, client_mod.in_flight(model)

    with _client():
        before, after = asyncio.run(go())
    assert wire == []
    assert after == before
    assert len(opened) == 1 and opened[0].is_closed


def test_a_local_model_named_like_the_held_online_one_still_unloads(key, wire):
    """The leak's own side effect, gone: a local Ollama model whose name equals the online
    tier's model name (":latest" aside) is unloaded normally after a held send, instead of
    being skipped as in use for the rest of the process."""
    unloads: list[str] = []

    def ollama(request: httpx.Request) -> httpx.Response:
        unloads.append(request.url.path)
        return httpx.Response(200, json={})

    async def go():
        sm = get_sessionmaker()
        async with sm() as s:
            await _put(s, **IN_USE)
        settings = await _load(sm)
        llm = LLMClient(settings)
        same_name = settings.llm.tiers["tier2"].model + ":latest"
        assert client_mod.in_flight(same_name) == 0
        async with sm() as s:
            await setup_state.set_run_mode(s, "local", settings)
            await s.commit()
        with pytest.raises(OnlineSendHeld):
            await llm.complete(tier="tier2", messages=ASK)
        async with httpx.AsyncClient(transport=httpx.MockTransport(ollama)) as local:
            return await client_mod.unload_model(local, "http://127.0.0.1:11434", same_name)

    with _client():
        unloaded = asyncio.run(go())
    assert wire == []
    assert unloaded is True
    assert unloads == ["/api/generate"]


def test_a_send_cancelled_during_the_state_check_cleans_up(monkeypatch, key, wire):
    """A send that ends before the request for a reason other than a hold: cancelled while the
    stored state is being read. The in-flight count is back where it was, the call's own client
    is closed, and nothing went on the wire."""
    opened: list[httpx.AsyncClient] = []

    async def go():
        sm = get_sessionmaker()
        async with sm() as s:
            await _put(s, **IN_USE)
        settings = await _load(sm)
        llm = LLMClient(settings)
        real_new = llm._new_client

        def tracked(backend):
            c = real_new(backend)
            opened.append(c)
            return c

        llm._new_client = tracked
        reading = asyncio.Event()

        async def slow_read(_settings):
            reading.set()
            await asyncio.Event().wait()  # never answers; the call is cancelled here

        monkeypatch.setattr(consent, "inference_now", slow_read)
        model = settings.llm.tiers["tier2"].model
        before = client_mod.in_flight(model)
        task = asyncio.create_task(llm.complete(tier="tier2", messages=ASK))
        await reading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return before, client_mod.in_flight(model)

    with _client():
        before, after = asyncio.run(go())
    assert wire == []
    assert after == before
    assert len(opened) == 1 and opened[0].is_closed

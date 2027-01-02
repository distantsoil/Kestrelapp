"""#230 steps 5a and 5b, the doorway: `kestrel/llm/egress.py` (`send`, `stream`, `send_sync`) is
the one place in kestrel/llm and in the moved request sites that makes a request to a model
server or provider, each naming its purpose, and `send` is the one place that asks the stored
consent state immediately before a model request to an online provider.

INVARIANT: no request to an online provider leaves `LLMClient` without the stored state being
read immediately before it, once per request, including a repair and a retry on the same client;
and no request leaves the doorway without one of its purposes (a missing one fails closed).

Held here:
- every request call (post, put, patch, request, stream on anything; get, delete, head, options
  on httpx or an httpx client) in kestrel/llm and in MOVED_FILES is made by the doorway itself,
  so a new direct request in any of them fails, naming the file and function;
- every doorway call names the purpose recorded for it (THROUGH_SEND), and every caller of
  providers.verify_key and list_models names the purpose recorded for it (CALLERS);
- a missing or unknown purpose raises egress.NoPurpose before any request (step 5b);
- one online request reads the stored state exactly once, and a request to this computer, a key
  check or a provider read never;
- a send that ends before the request is made (held for consent, or cancelled during the state
  check) leaves the in-flight count as it found it and closes the client it opened (the one
  side-effect difference of step 5a, D-ARCH-13).

Invented keys, models and text; nothing leaves the machine.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import httpx
import pytest

from kestrel.config import BackendConfig, get_settings
from kestrel.db.engine import get_sessionmaker
from kestrel.llm import client as client_mod
from kestrel.llm import consent, egress
from kestrel.llm import providers as prov
from kestrel.llm.client import LLMClient, OnlineSendHeld
from kestrel.services import setup_state
from tests.test_online_send_gate import ASK, IN_USE, _load, _put
from tests.test_settings_routes import _client

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ROOT = Path(__file__).resolve().parents[1]
LLM = ROOT / "kestrel" / "llm"

# The request sites step 5b moved through the doorway that live outside kestrel/llm (#230 step
# 5b, D-ARCH-14). Each file is scanned whole, like every module in kestrel/llm.
MOVED_FILES: tuple[str, ...] = (
    "kestrel/services/hosted_balance.py",
    "kestrel/services/lan_servers.py",
    "kestrel/services/model_tasks.py",
    "kestrel/setup.py",
    "kestrel/web/pages/models_ui.py",
    "kestrel/web/routes_control.py",
)

# The method names that put a request on the wire. post, put, patch, request and stream count on
# any receiver (as in step 5a); get, delete, head and options count on the httpx module or on a
# name bound to an httpx client in the same function (a parameter annotated as one, or a name
# assigned or opened from httpx.AsyncClient(...) / httpx.Client(...)), so a dict's .get is not
# a request. A decorator (@router.post) is not a call made by the function.
WIRE_METHODS = frozenset({"post", "put", "patch", "request", "stream"})
CLIENT_ONLY_METHODS = frozenset({"get", "delete", "head", "options"})
DOORWAY = frozenset({"send", "send_claude", "stream", "send_sync"})

# Every wire call that is not made through the doorway, by (file, function), with its exact
# count and why it stays: only the doorway itself. Step 5a also listed five local-engine POST
# sites in kestrel/llm/client.py (OllamaClient.unload_others, show, chat, chat_with_usage and
# unload_model); step 5b moved them, and every other request site above, through the doorway.
# A new site, a changed count or a listed site that is gone fails.
LISTED: dict[tuple[str, str], tuple[int, str]] = {
    ("kestrel/llm/egress.py", "send"): (2, "the doorway itself (its GET and its POST)"),
    ("kestrel/llm/egress.py", "stream"): (1, "the doorway itself (a streamed request)"),
    ("kestrel/llm/egress.py", "send_sync"): (2, "the doorway itself (httpx.get and httpx.post)"),
}

# Every doorway call, by function, with the purpose it names and the count. "<purpose>" is a
# function that passes its own `purpose` argument on (providers.verify_key and list_models,
# whose callers are pinned in CALLERS). A wrong purpose, a missing one or a new site fails.
THROUGH_SEND: dict[tuple[str, str], dict[str, int]] = {
    ("kestrel/llm/chatgpt_auth.py", "_http"): {"key_check": 2},
    ("kestrel/llm/client.py", "LLMClient._complete_claude"): {"inference": 1},
    ("kestrel/llm/client.py", "LLMClient.complete"): {"inference": 2},  # request, load-crash retry
    ("kestrel/llm/client.py", "LLMClient.embed"): {"inference": 1},
    ("kestrel/llm/client.py", "OllamaClient.version"): {"local": 1},
    ("kestrel/llm/client.py", "OllamaClient.list_models"): {"local": 1},
    ("kestrel/llm/client.py", "OllamaClient.list_models_with_digests"): {"local": 1},
    ("kestrel/llm/client.py", "OllamaClient.unload_others"): {"local": 2},  # /api/ps, unload
    ("kestrel/llm/client.py", "OllamaClient.show"): {"local": 1},
    ("kestrel/llm/client.py", "OllamaClient.chat"): {"local": 1},
    ("kestrel/llm/client.py", "OllamaClient.chat_with_usage"): {"local": 1},
    ("kestrel/llm/client.py", "unload_model"): {"local": 1},
    ("kestrel/llm/client.py", "unload_loaded_models"): {"local": 1},
    # D-VRAM-3: /api/ps, then keep_alive 0 for each of Kestrel's own loaded models, after a run
    # and on quit.
    ("kestrel/llm/profiles.py", "_release_sync"): {"local": 2},
    # Review r1: /api/ps for the parallel count the running Ollama uses (the doctor's fit check).
    ("kestrel/llm/profiles.py", "running_parallel"): {"local": 1},
    ("kestrel/llm/providers.py", "verify_key"): {"<purpose>": 2},  # /key, or the model list
    ("kestrel/llm/providers.py", "list_models"): {"<purpose>": 1},
    ("kestrel/services/hosted_balance.py", "_fetch"): {"provider_read": 1},
    ("kestrel/services/lan_servers.py", "test_connection"): {"local": 1},
    ("kestrel/services/model_tasks.py", "_stream_lines"): {"local": 1},  # pull and create
    ("kestrel/setup.py", "ollama_version"): {"local": 1},
    ("kestrel/setup.py", "ollama_tags"): {"local": 1},
    ("kestrel/web/pages/models_ui.py", "_create_derived"): {"local": 1},
    ("kestrel/web/routes_control.py", "_probe_ollama"): {"local": 1},
}

# The callers of providers.verify_key and providers.list_models, each with the purpose that
# matches what it did before step 5b (memo step 5b): the four Test paths and Connect are
# key_check; the Online models Test (it stays gated by its own check) and the model list are
# provider_read. The balance reads through the doorway itself (THROUGH_SEND).
CALLERS: dict[tuple[str, str], dict[str, int]] = {
    ("kestrel/llm/chatgpt_plan.py", "list_models"): {"key_check": 1},
    ("kestrel/llm/client.py", "LLMClient.complete"): {"provider_read": 1},
    ("kestrel/setup.py", "step_hosted"): {"key_check": 2},
    ("kestrel/cli.py", "provider_test._go"): {"key_check": 2},
    ("kestrel/web/pages/settings.py", "_keybox_op"): {"key_check": 1},
    ("kestrel/services/other_service.py", "key_action"): {"key_check": 1},
    ("kestrel/services/hosted_connect.py", "_connect_provider"): {"key_check": 2},
    ("kestrel/web/pages/settings.py", "hosted_test"): {"provider_read": 2},
    ("kestrel/services/hosted_models.py", "fetch_models"): {"provider_read": 1},
}


def _client_names(fn: ast.AST) -> set[str]:
    """The names bound to an httpx client inside one function (see WIRE_METHODS)."""

    def builds_client(node: ast.AST | None) -> bool:
        return node is not None and any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr in ("AsyncClient", "Client")
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "httpx"
            for n in ast.walk(node))

    names: set[str] = set()
    if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
        for a in [*fn.args.args, *fn.args.kwonlyargs, *fn.args.posonlyargs]:
            if a.annotation is not None and "Client" in ast.unparse(a.annotation):
                names.add(a.arg)
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and builds_client(n.value):
            names.update(t.id for t in n.targets if isinstance(t, ast.Name))
        elif isinstance(n, ast.withitem) and isinstance(n.optional_vars, ast.Name) and \
                builds_client(n.context_expr):
            names.add(n.optional_vars.id)
    return names


def _purpose_of(call: ast.Call) -> str:
    for kw in call.keywords:
        if kw.arg == "purpose":
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                return kw.value.value
            if isinstance(kw.value, ast.Name):
                return f"<{kw.value.id}>"
            return "<expression>"
    return "<none>"


ByPurpose = dict[str, dict[str, int]]


def _scan(path: Path) -> tuple[dict[str, int], ByPurpose, ByPurpose]:
    """(wire calls, doorway calls by purpose, verify_key/list_models calls by purpose) per
    qualified function name in one module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    wire: dict[str, int] = {}
    sends: dict[str, dict[str, int]] = {}
    callers: dict[str, dict[str, int]] = {}

    def bump(table: dict[str, dict[str, int]], name: str, purpose: str) -> None:
        row = table.setdefault(name, {})
        row[purpose] = row.get(purpose, 0) + 1

    def visit(node: ast.AST, scope: list[str], clients: set[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, [*scope, child.name], clients)
                continue
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = ast.Module(body=child.body, type_ignores=[])
                visit(inner, [*scope, child.name], clients | _client_names(child))
                continue
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                name = ".".join(scope) or "<module>"
                owner = child.func.value
                owner_name = owner.id if isinstance(owner, ast.Name) else None
                attr = child.func.attr
                if attr in DOORWAY and owner_name in ("egress", "_egress"):
                    bump(sends, name, _purpose_of(child))
                elif attr in ("verify_key", "list_models") and owner_name in ("prov", "providers"):
                    bump(callers, name, _purpose_of(child))
                elif attr in WIRE_METHODS or (
                        attr in CLIENT_ONLY_METHODS and (owner_name == "httpx"
                                                         or owner_name in clients)):
                    wire[name] = wire.get(name, 0) + 1
            visit(child, scope, clients)

    visit(tree, [], set())
    return wire, sends, callers


def _sites(path: Path) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """(wire calls, doorway calls by purpose) per qualified function name in one module."""
    wire, sends, _ = _scan(path)
    return wire, sends


def _scanned() -> list[Path]:
    return sorted({*LLM.rglob("*.py"), *(ROOT / f for f in MOVED_FILES)})


def _all_sites() -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], dict[str, int]]]:
    wire: dict[tuple[str, str], int] = {}
    sends: dict[tuple[str, str], dict[str, int]] = {}
    for path in _scanned():
        rel = path.relative_to(ROOT).as_posix()
        w, s = _sites(path)
        wire.update({(rel, fn): n for fn, n in w.items()})
        sends.update({(rel, fn): n for fn, n in s.items()})
    return wire, sends


def _all_callers() -> dict[tuple[str, str], dict[str, int]]:
    found: dict[tuple[str, str], dict[str, int]] = {}
    for path in sorted((ROOT / "kestrel").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        found.update({(rel, fn): n for fn, n in _scan(path)[2].items()})
    return found


def test_no_module_in_the_llm_layer_posts_except_through_send():
    wire, _ = _all_sites()
    unlisted = sorted(f"{f}:{fn} ({n})" for (f, fn), n in wire.items() if (f, fn) not in LISTED)
    assert not unlisted, (
        "a request is made in kestrel/llm or a moved request site without going through the "
        f"doorway: {unlisted}; route it through kestrel.llm.egress (send, stream or send_sync)"
    )
    changed = sorted(f"{f}:{fn} {wire.get((f, fn), 0)} != {n}"
                     for (f, fn), (n, _why) in LISTED.items() if wire.get((f, fn), 0) != n)
    assert not changed, f"a listed wire call changed or is gone: {changed}"


def test_complete_and_embed_go_through_send():
    """Every doorway call in the scanned files, with the purpose it names (5b: every request
    site, not only complete and embed)."""
    _, sends = _all_sites()
    assert sends == THROUGH_SEND


def test_claude_cli_inference_is_called_only_from_the_doorway():
    calls = []
    for path in sorted((ROOT / "kestrel").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls.extend(path.relative_to(ROOT).as_posix() for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                     and node.func.attr == "complete" and isinstance(node.func.value, ast.Name)
                     and node.func.value.id == "claude_cli")
    assert calls == ["kestrel/llm/egress.py"]


def test_each_caller_of_the_key_check_and_the_model_list_names_its_purpose():
    assert _all_callers() == CALLERS


def test_the_owner_test_finds_a_direct_post_in_a_new_module(tmp_path):
    """The guard can fail: a scratch function that posts directly is named."""
    scratch = tmp_path / "scratch.py"
    scratch.write_text(
        "async def bypass(client, url):\n    return await client.post(url, json={})\n",
        encoding="utf-8",
    )
    wire, sends = _sites(scratch)
    assert wire == {"bypass": 1} and sends == {}


def test_the_owner_test_finds_a_direct_get_and_reads_each_purpose(tmp_path):
    """A GET on a client bypasses the doorway and is named; a dict's .get and a decorator are
    not requests; a doorway call is counted under the purpose it names, or "<none>"."""
    scratch = tmp_path / "scratch.py"
    scratch.write_text(
        "import httpx\n"
        "@router.post('/x')\n"
        "async def page(rows):\n    return rows.get('k')\n"
        "async def bypass(url, client: httpx.AsyncClient):\n    return await client.get(url)\n"
        "async def opened(url):\n"
        "    async with httpx.AsyncClient() as http:\n        return await http.get(url)\n"
        "def blocking(url):\n    return httpx.get(url)\n"
        "async def through(client, url):\n"
        "    await egress.send(client, url, purpose='local', method='GET')\n"
        "    await egress.send(client, url)\n"
        "    return prov.verify_key(b, purpose='key_check'), prov.list_models(b)\n",
        encoding="utf-8",
    )
    wire, sends, callers = _scan(scratch)
    assert wire == {"bypass": 1, "opened": 1, "blocking": 1}
    assert sends == {"through": {"local": 1, "<none>": 1}}
    assert callers == {"through": {"key_check": 1, "<none>": 1}}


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


# ------------------------------------------------------- a caller that forgets the purpose (5b)
def _keyed_backend() -> BackendConfig:
    return BackendConfig(provider="openrouter", base_url="https://openrouter.ai/api/v1",
                         external=True, api_key="sk-or-v1-invented-key-not-real")


def test_a_key_check_or_model_list_without_a_purpose_fails_closed(wire, monkeypatch):
    """The refusing default (memo step 5b): verify_key and list_models called without a
    purpose raise NoPurpose before any request, with a key saved, and nothing reaches a
    transport."""
    built: list[int] = []
    real_init = httpx.AsyncClient.__init__

    def counted(self, *a, **k):
        built.append(1)
        real_init(self, *a, **k)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", counted)
    backend = _keyed_backend()
    with pytest.raises(egress.NoPurpose):
        asyncio.run(prov.verify_key(backend))
    with pytest.raises(egress.NoPurpose):
        asyncio.run(prov.list_models(backend))
    with pytest.raises(egress.NoPurpose):
        asyncio.run(prov.verify_key(backend, purpose="inference "))  # not a purpose
    assert wire == [] and built == []
    # The same calls with a purpose do reach the (closed) wire, so the refusal above is the
    # missing purpose and nothing else.
    st = asyncio.run(prov.verify_key(backend, purpose="key_check"))
    assert st.ok is False and [r.url.path for r in wire] == ["/api/v1/key"]


def test_the_doorway_refuses_a_missing_unknown_or_misplaced_purpose(wire, monkeypatch):
    sync_sent: list[httpx.Request] = []

    def handle(self, request):
        sync_sent.append(request)
        raise httpx.ConnectError("test: the network is closed")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    url = "http://127.0.0.1:11434/api/ps"

    async def go():
        async with httpx.AsyncClient() as client:
            for kw in ({}, {"purpose": "connect"}, {"purpose": None},
                       {"purpose": "key_check", "online": True},
                       {"purpose": "provider_read", "online": True}):
                with pytest.raises(egress.NoPurpose):
                    await egress.send(client, url, method="GET", **kw)
            with pytest.raises(egress.NoPurpose):
                egress.stream(client, "POST", url, json={})
            with pytest.raises(egress.NoPurpose):
                egress.stream(client, "POST", url, purpose="inference", json={})

    asyncio.run(go())
    for kw in ({}, {"purpose": "escalation"}, {"purpose": "inference"}):
        with pytest.raises(egress.NoPurpose):
            egress.send_sync("GET", url, **kw)
    assert wire == [] and sync_sent == []
    with pytest.raises(httpx.ConnectError):
        egress.send_sync("GET", url, purpose="local", timeout=1.0)
    assert [r.url.path for r in sync_sent] == ["/api/ps"]


def test_a_key_check_reads_no_stored_state(monkeypatch, wire):
    """key_check, provider_read and local never read the stored state in the doorway (their
    callers keep their own checks), so the read count per request is unchanged by step 5b."""

    async def counted(settings):
        raise AssertionError("only an online inference request reads the stored state")

    monkeypatch.setattr(consent, "inference_now", counted)
    for purpose in ("key_check", "provider_read"):
        asyncio.run(prov.verify_key(_keyed_backend(), purpose=purpose))
    assert len(wire) == 2

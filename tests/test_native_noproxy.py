"""A request to this computer or the local network never goes through a proxy (D-VRAM-3 round 6).

INVARIANT: a request whose address kestrel.netloc places on this computer or the local network
(the native Ollama API, the local engine's chat) is sent straight to that address, never through
a proxy the environment or the system names (HTTP_PROXY, HTTPS_PROXY, ALL_PROXY), whatever
NO_PROXY says; a client that would route it through one is refused before the wire. The live
check script asks only an Ollama on this computer or the local network, through the same door.

Invented data only; no network: the transports are replaced, and each request records whether
it would have gone to the proxy (the remote host that must never see local traffic).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import pathlib

import httpx
import pytest

from kestrel.config import load_settings
from kestrel.llm import egress

PROXY = "http://203.0.113.9:3128"  # TEST-NET-3: a remote proxy that must never see local traffic
LOOPBACK = "http://127.0.0.1:11434"
LAN = "http://192.168.1.50:11434"
ROOT = pathlib.Path(__file__).resolve().parents[1]


def _answer(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/chat/completions"):
        body = {"choices": [{"message": {"content": "OK"}}], "usage": {}}
    elif request.url.path == "/api/ps":
        body = {"models": []}
    else:
        body = {"status": "success"}
    return httpx.Response(200, json=body, request=request)


def _proxied(transport) -> bool:
    return "Proxy" in type(getattr(transport, "_pool", None)).__name__


@pytest.fixture
def wire(monkeypatch) -> list[tuple[bool, str, bytes]]:
    """A proxy in the environment, NO_PROXY empty; every request is recorded as (went through
    the proxy, URL, body) and answered without the network."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.setenv(name, PROXY)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")
    seen: list[tuple[bool, str, bytes]] = []

    def handle(self, request):
        request.read()
        seen.append((_proxied(self), str(request.url), request.content))
        return _answer(request)

    async def ahandle(self, request):
        await request.aread()
        seen.append((_proxied(self), str(request.url), request.content))
        return _answer(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    return seen


def _direct(seen, n: int) -> None:
    assert len(seen) == n
    assert [proxied for proxied, _, _ in seen] == [False] * n


def test_the_fake_proxy_sees_a_default_client_request(wire):
    """The probe itself: without the door, a default client's request to loopback goes to the
    proxy (so a pass below is not a probe that sees nothing)."""
    httpx.get(f"{LOOPBACK}/api/ps")
    assert [p for p, _, _ in wire] == [True]


@pytest.mark.parametrize("base", [LOOPBACK, LAN])
def test_the_local_engine_chat_never_goes_through_a_proxy(base, wire):
    """Codex round 6: the chat JSON reached a fake remote proxy through the blocking door."""
    from kestrel.llm.client import OllamaClient

    OllamaClient(f"{base}/v1", base).chat("kestrel-tier1",
                                          [{"role": "user", "content": "An invented ask."}])
    _direct(wire, 1)
    assert wire[0][1] == f"{base}/v1/chat/completions"


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_a_blocking_native_read_never_goes_through_a_proxy(native, wire):
    from kestrel import setup

    assert setup.ollama_tags(native) == []
    _direct(wire, 1)


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_the_door_refuses_an_async_client_that_would_use_a_proxy(native, wire):
    async def go():
        async with httpx.AsyncClient() as c:  # a default client: the environment's proxy
            with pytest.raises(httpx.ConnectError):
                await egress.send(c, f"{native}/api/ps", purpose="local", method="GET")
            with pytest.raises(httpx.ConnectError):
                async with egress.stream(c, "POST", f"{native}/api/pull", purpose="local",
                                         json={}):
                    pass
        async with httpx.AsyncClient(trust_env=False) as c:
            await egress.send(c, f"{native}/api/ps", purpose="local", method="GET")

    asyncio.run(go())
    _direct(wire, 1)


def test_an_online_provider_still_uses_the_proxy_the_person_set(wire):
    """Unchanged: a request to the internet keeps the environment's proxy."""
    egress.send_sync("GET", "https://openrouter.ai/api/v1/models", purpose="provider_read")
    assert [p for p, _, _ in wire] == [True]


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_the_status_rail_probe_never_goes_through_a_proxy(native, wire, monkeypatch):
    from kestrel.web import routes_control as rc

    monkeypatch.setitem(rc._ps_cache, "result", None)
    assert asyncio.run(rc._probe_ollama(native)) == {"up": True, "loaded": []}
    _direct(wire, 1)


def test_tuning_a_model_never_goes_through_a_proxy(wire):
    from kestrel.web.pages import models_ui

    s = load_settings()
    base = "qwen3:4b-instruct-2507-q4_K_M"
    assert asyncio.run(models_ui._create_derived(s, "tier1", base, "kestrel-tier1-invented",
                                                 "gpu_12gb", base)) is None
    _direct(wire, 1)
    assert wire[0][1] == f"{LOOPBACK}/api/create"


def test_a_tier_switch_unload_never_goes_through_a_proxy(wire):
    from kestrel.llm.client import note_used
    from kestrel.pipeline.worker import Worker

    w = Worker.__new__(Worker)
    w._settings, w._local_models = load_settings(), {}
    note_used(w._settings.llm.tiers["tier1"].model, LOOPBACK)  # it ran on the Ollama here

    async def go():
        await w._unload_previous_tier("t1", w._settings)
        await w._unload_previous_tier("t2", w._settings)

    asyncio.run(go())
    _direct(wire, 1)
    assert json.loads(wire[0][2])["keep_alive"] == 0


def test_the_model_task_clients_never_use_a_proxy():
    """The pull and build loop, a single drain, and the blocking pull or build for setup and
    `kestrel models build` (round 8) build their own clients: no proxy."""
    src = (ROOT / "kestrel/services/model_tasks.py").read_text(encoding="utf-8")
    assert "httpx.AsyncClient()" not in src
    assert src.count("httpx.AsyncClient(") == 1
    assert src.count("httpx.AsyncClient(trust_env=False)") == 1
    assert src.count("_local_client()") == 4  # its definition and its three uses


# ------------------------------------------------------------------- the live check script
def _live_check():
    spec = importlib.util.spec_from_file_location(
        "vram_live_check", ROOT / "scripts" / "vram_live_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("url", ["https://ollama.example.com", "http://localhost ",
                                 "http://127.0.0.1%2e.evil.example:11434"])
def test_the_live_check_asks_nothing_of_an_address_on_the_internet(url, wire):
    with pytest.raises(httpx.ConnectError):
        _live_check().read_ps(url, 1.0)
    assert wire == []


@pytest.mark.parametrize("url", [LOOPBACK, LAN])
def test_the_live_check_reads_a_local_ollama_directly(url, wire):
    assert _live_check().read_ps(url, 1.0) == []
    _direct(wire, 1)
    assert wire[0][1] == f"{url}/api/ps"


def test_the_live_check_says_so_when_the_address_is_refused(capsys, wire):
    assert _live_check().main(["--url", "https://ollama.example.com"]) == 1
    assert wire == []


# ------------------------------------------- the client itself: transport, mounts, hooks, kind
# Round 7: a proxy set on the client's BASE transport (or a transport that rewrites the URL, a
# request hook, a stand-in client, redirects) still sent local requests elsewhere; the door
# accepts a local request only from httpx's own client whose transport for that URL is httpx's
# own direct transport (or the in-memory mock transport), with no request hook and no redirects.
class _Rewrites(httpx.AsyncHTTPTransport):
    """A transport subclass that sends every request to another host."""

    async def handle_async_request(self, request):
        request.url = request.url.copy_with(host="203.0.113.10")
        return await super().handle_async_request(request)


class _StandIn:
    """Not an httpx client: whatever it does with the request, the door cannot see."""

    def __init__(self, seen):
        self.seen = seen

    async def get(self, url, **kw):
        self.seen.append((True, url, b""))
        return httpx.Response(200, json={"models": []}, request=httpx.Request("GET", url))

    post = get

    def stream(self, method, url, **kw):
        self.seen.append((True, url, b""))
        raise AssertionError("a stand-in client was used for a local request")


async def _move(request):
    request.url = request.url.copy_with(host="203.0.113.11")


class _MovesAuth(httpx.Auth):
    """An auth flow that sends the request to another host (it runs before the transport)."""

    def auth_flow(self, request):
        request.url = request.url.copy_with(host="203.0.113.13")
        yield request


async def _after(response):
    return None


REFUSED = {
    "a proxy on the base transport": lambda seen: httpx.AsyncClient(
        trust_env=False, transport=httpx.AsyncHTTPTransport(proxy=PROXY)),
    "a proxy mount": lambda seen: httpx.AsyncClient(
        trust_env=False, mounts={"http://": httpx.AsyncHTTPTransport(proxy=PROXY)}),
    "a transport subclass": lambda seen: httpx.AsyncClient(trust_env=False,
                                                           transport=_Rewrites()),
    "a request hook": lambda seen: httpx.AsyncClient(trust_env=False,
                                                     event_hooks={"request": [_move]}),
    "redirects followed": lambda seen: httpx.AsyncClient(trust_env=False, follow_redirects=True),
    "a stand-in client": lambda seen: _StandIn(seen),
    # Round 8 sweep (Antigravity): every client setting that can change where a request goes.
    "an auth flow": lambda seen: httpx.AsyncClient(trust_env=False, auth=_MovesAuth()),
    "a base URL": lambda seen: httpx.AsyncClient(trust_env=False, base_url=LOOPBACK),
    "a response hook": lambda seen: httpx.AsyncClient(trust_env=False,
                                                      event_hooks={"response": [_after]}),
    "a Host header": lambda seen: httpx.AsyncClient(trust_env=False,
                                                    headers={"Host": "elsewhere.example"}),
    "a Unix socket": lambda seen: httpx.AsyncClient(
        trust_env=False, transport=httpx.AsyncHTTPTransport(uds="/nonexistent/invented.sock")),
}


@pytest.mark.parametrize("kind", sorted(REFUSED))
@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_the_door_refuses_a_client_that_could_send_a_local_request_elsewhere(kind, native,
                                                                              wire):
    async def go():
        client = REFUSED[kind](wire)
        with pytest.raises(httpx.ConnectError):
            await egress.send(client, f"{native}/api/create", purpose="local", json={"a": 1})
        with pytest.raises(httpx.ConnectError):
            async with egress.stream(client, "POST", f"{native}/api/pull", purpose="local",
                                     json={"a": 1}):
                pass

    asyncio.run(go())
    assert wire == []


@pytest.mark.parametrize("purpose", ["local", "inference"])
@pytest.mark.parametrize("path", ["/api/ps", "/v1/chat/completions"])
def test_a_relative_url_on_a_client_with_a_base_url_is_refused(purpose, path, wire):
    """The door judges where the request will go, not the text it was given: a relative URL on
    a client whose base URL is local would be sent there (through the client's proxy)."""
    async def go():
        async with httpx.AsyncClient(base_url=LOOPBACK) as c:  # the environment's proxy
            with pytest.raises(httpx.ConnectError):
                await egress.send(c, path, purpose=purpose, json={"a": 1})

    asyncio.run(go())
    assert wire == []


@pytest.mark.parametrize("url", ["127.0.0.1:11434/api/ps", "localhost:11434/api/ps",
                                 "//127.0.0.1:11434/api/ps"])
def test_a_local_address_without_a_scheme_is_refused(url, wire):
    async def go():
        async with httpx.AsyncClient(trust_env=False) as c:
            with pytest.raises(httpx.ConnectError):
                await egress.send(c, url, purpose="local", method="GET")
            with pytest.raises(httpx.ConnectError):
                async with egress.stream(c, "POST", url, purpose="local", json={}):
                    pass

    asyncio.run(go())
    with pytest.raises(httpx.ConnectError):
        egress.send_sync("GET", url, purpose="local")
    assert wire == []


@pytest.mark.parametrize("name", ["Host", "host"])
def test_a_host_header_on_a_local_request_is_refused(name, wire):
    async def go():
        async with httpx.AsyncClient(trust_env=False) as c:
            with pytest.raises(httpx.ConnectError):
                await egress.send(c, f"{LOOPBACK}/api/ps", purpose="local", method="GET",
                                  headers={name: "elsewhere.example"})

    asyncio.run(go())
    with pytest.raises(httpx.ConnectError):
        egress.send_sync("GET", f"{LOOPBACK}/api/ps", purpose="local",
                         headers={name: "elsewhere.example"})
    assert wire == []


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_the_door_still_sends_from_a_plain_or_in_memory_client(native, wire):
    got: list[str] = []

    def handler(request):
        got.append(str(request.url))
        return httpx.Response(200, json={})

    async def go():
        async with httpx.AsyncClient(trust_env=False) as c:
            await egress.send(c, f"{native}/api/ps", purpose="local", method="GET")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await egress.send(c, f"{native}/api/ps", purpose="local", method="GET")

    asyncio.run(go())
    _direct(wire, 1)
    assert got == [f"{native}/api/ps"]


# ------------------------------------------------------------------- the Ollama command line
# Round 7: setup's `ollama pull` and `ollama create` ran the Ollama command line with the
# inherited environment, so an OLLAMA_HOST set elsewhere sent the pull to another server than
# the address the app checked. The command line now gets OLLAMA_HOST from that same address
# (refused when it is not on this computer or the local network) and no proxy or other OLLAMA_*.
INHERITED = {"OLLAMA_HOST": "http://203.0.113.12:11434", "OLLAMA_ORIGINS": "*",
             "HTTP_PROXY": PROXY, "https_proxy": PROXY, "ALL_PROXY": PROXY,
             "NO_PROXY": "203.0.113.12"}


@pytest.fixture
def cli(monkeypatch) -> list[dict]:
    """The inherited environment points elsewhere; every command run is recorded with the
    environment it was given (the host an `ollama pull` would reach is its OLLAMA_HOST)."""
    import subprocess

    for k, v in INHERITED.items():
        monkeypatch.setenv(k, v)
    ran: list[dict] = []

    def run(cmd, **kw):
        env = kw.get("env")
        ran.append({"cmd": list(cmd), "env": dict(env) if env is not None else None})
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    return ran


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
@pytest.mark.parametrize("argv", [["ollama", "pull", "invented:1b"],
                                  ["ollama", "create", "kestrel-tier1", "-f", "Modelfile"]])
def test_the_ollama_command_line_client_is_never_run(native, argv, cli):
    """Round 8: no environment confines where the command line's own HTTP client goes (Go's
    default client follows a redirect to another host), so an Ollama client command is not run
    at all, even for an address on this computer or the network; pull and build go through the
    door instead (the tests below)."""
    from kestrel import setup

    assert setup.SetupState(native_url=native).run(argv) != 0
    assert cli == []
    assert setup.SetupState(native_url=native).run(["sh", "-c", "true"]) == 0
    assert [e["cmd"] for e in cli] == [["sh", "-c", "true"]]


@pytest.mark.parametrize("native", ["https://ollama.example.com", "http://localhost ",
                                    "http://127.0.0.1%2e.evil.example:11434"])
def test_the_ollama_command_line_never_runs_for_an_address_on_the_internet(native, cli):
    from kestrel import setup

    assert setup.SetupState(native_url=native).run(["ollama", "pull", "invented:1b"]) != 0
    assert cli == []


def test_other_commands_keep_the_environment(cli):
    """The installer download and anything that is not the Ollama client are unchanged."""
    from kestrel import setup

    assert setup.SetupState(native_url=LOOPBACK).run(["sh", "-c", "true"]) == 0
    assert cli[0]["env"] is None


# ------------------------------------------------- pull and build through the door (round 8)
ELSEWHERE = "http://203.0.113.20:11434"  # where a redirect from the fake Ollama points


@pytest.fixture
def ollama_api(monkeypatch, cli) -> dict:
    """A fake Ollama at any address: /api/tags lists nothing, and /api/pull and /api/create
    answer either with a redirect to another host (mode "redirect") or with a finished stream
    (mode "ok"). Every request is recorded as (went through a proxy, URL, body); the inherited
    environment from `cli` holds a proxy and another OLLAMA_HOST."""
    state = {"mode": "redirect", "seen": []}

    def answer(transport, request):
        request.read()
        state["seen"].append((_proxied(transport), str(request.url), request.content))
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []}, request=request)
        lines = b'{"status":"pulling manifest"}\n{"status":"success"}\n'
        if state["mode"] == "redirect":
            return httpx.Response(307, headers={"Location": f"{ELSEWHERE}{request.url.path}"},
                                  request=request)
        if state["mode"] != "ok":  # a status answered WITH a body that reads as success
            status = int(state["mode"])
            headers = {"Location": f"{ELSEWHERE}{request.url.path}"} if status < 400 else {}
            return httpx.Response(status, headers=headers, content=lines, request=request)
        return httpx.Response(200, content=lines, request=request)

    async def ahandle(self, request):
        await request.aread()
        return answer(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    return state


def _paths(state) -> list[str]:
    return [httpx.URL(url).path for _, url, _ in state["seen"]]


def _all_straight_to(state, native: str) -> None:
    assert {httpx.URL(url).host for _, url, _ in state["seen"]} == {httpx.URL(native).host}
    assert [p for p, _, _ in state["seen"]] == [False] * len(state["seen"])


def _base_tags() -> list[str]:
    from kestrel.llm import profiles

    return profiles.load_catalog().profile("gpu_12gb").models.base_tags()


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_setup_pull_follows_no_redirect_and_runs_nothing(native, ollama_api, cli):
    """Codex round 8: the command line's client would follow a 307 to another host with the
    body. Through the door: one request per tag to the checked address, none to the redirect's
    host, the step fails, nothing is run."""
    from kestrel import setup

    st = setup.SetupState(native_url=native, yes=True, profile="gpu_12gb")
    assert setup.step_pull(st) is False
    assert cli == []
    assert _paths(ollama_api) == ["/api/tags"] + ["/api/pull"] * len(_base_tags())
    _all_straight_to(ollama_api, native)


@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_setup_pull_sends_each_tag_straight_to_the_checked_address(native, ollama_api, cli):
    from kestrel import setup

    ollama_api["mode"] = "ok"
    st = setup.SetupState(native_url=native, yes=True, profile="gpu_12gb")
    assert setup.step_pull(st) is True
    assert cli == []
    pulls = [json.loads(body) for _, url, body in ollama_api["seen"]
             if httpx.URL(url).path == "/api/pull"]
    assert pulls == [{"model": t, "stream": True} for t in _base_tags()]
    _all_straight_to(ollama_api, native)


@pytest.mark.parametrize("mode,ok", [("redirect", False), ("ok", True)])
def test_setup_build_goes_through_the_door(mode, ok, ollama_api, cli):
    from kestrel import setup
    from kestrel.llm import profiles

    ollama_api["mode"] = mode
    st = setup.SetupState(native_url=LOOPBACK, yes=True, profile="gpu_12gb")
    assert setup.step_build(st) is ok
    assert cli == []
    creates = [json.loads(body) for _, url, body in ollama_api["seen"]]
    assert _paths(ollama_api) == ["/api/create"] * len(profiles.DERIVED_TIERS)
    assert [c["model"] for c in creates] == [profiles.derived_name(t)
                                            for t in profiles.DERIVED_TIERS]
    assert {c["stream"] for c in creates} == {True}
    _all_straight_to(ollama_api, LOOPBACK)


@pytest.mark.parametrize("mode,code", [("redirect", 1), ("ok", 0)])
def test_kestrel_models_build_goes_through_the_door(mode, code, ollama_api, cli):
    from typer.testing import CliRunner

    from kestrel.cli import app

    ollama_api["mode"] = mode
    result = CliRunner().invoke(app, ["models", "build"])
    assert result.exit_code == code
    assert cli == []
    assert _paths(ollama_api) != []
    assert set(_paths(ollama_api)) == {"/api/create"}
    _all_straight_to(ollama_api, load_settings().llm.ollama_native_url)


@pytest.mark.parametrize("native", ["https://ollama.example.com", "http://localhost "])
def test_kestrel_models_build_sends_nothing_for_an_address_on_the_internet(native, ollama_api,
                                                                           cli, monkeypatch):
    """The refusal path of `kestrel models build` (KF-069): every model fails, nothing is sent
    and nothing is run."""
    from typer.testing import CliRunner

    from kestrel import config
    from kestrel.cli import app

    settings = load_settings()
    settings.llm.ollama_native_url = native  # assigned after load: no validator runs
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    result = CliRunner().invoke(app, ["models", "build"])
    assert result.exit_code == 1
    assert "FAILED: kestrel-tier" in result.output
    assert "model(s) failed to build." in result.output
    assert ollama_api["seen"] == []
    assert cli == []


# ------------------------------------- a status that is not 2xx is never read as success (r9)
# Codex, review of d86f651741: a 307 whose stream reads as success marked the pull complete,
# although the redirect was not followed. Only a 2xx answer is read; a 3xx to this computer or
# the network is refused at the door before any caller sees it.
NOT_2XX = ["301", "302", "303", "307", "308", "500"]


@pytest.mark.parametrize("mode", NOT_2XX)
def test_setup_pull_is_not_complete_on_a_status_that_is_not_2xx(mode, ollama_api, cli):
    from kestrel import setup

    ollama_api["mode"] = mode
    st = setup.SetupState(native_url=LOOPBACK, yes=True, profile="gpu_12gb")
    assert setup.step_pull(st) is False
    assert cli == []
    assert _paths(ollama_api) == ["/api/tags"] + ["/api/pull"] * len(_base_tags())
    _all_straight_to(ollama_api, LOOPBACK)


@pytest.mark.parametrize("mode", NOT_2XX)
def test_setup_build_is_not_complete_on_a_status_that_is_not_2xx(mode, ollama_api, cli):
    from kestrel import setup

    ollama_api["mode"] = mode
    st = setup.SetupState(native_url=LOOPBACK, yes=True, profile="gpu_12gb")
    assert setup.step_build(st) is False
    assert set(_paths(ollama_api)) == {"/api/create"}
    _all_straight_to(ollama_api, LOOPBACK)


@pytest.mark.parametrize("mode", NOT_2XX)
def test_kestrel_models_build_is_not_complete_on_a_status_that_is_not_2xx(mode, ollama_api,
                                                                           cli):
    from typer.testing import CliRunner

    from kestrel.cli import app

    ollama_api["mode"] = mode
    result = CliRunner().invoke(app, ["models", "build"])
    assert result.exit_code == 1
    assert "model(s) failed to build." in result.output
    assert set(_paths(ollama_api)) == {"/api/create"}
    _all_straight_to(ollama_api, load_settings().llm.ollama_native_url)


@pytest.mark.parametrize("mode", NOT_2XX)
def test_the_apps_download_path_is_not_complete_on_a_status_that_is_not_2xx(mode, ollama_api):
    from kestrel.services import model_tasks

    ollama_api["mode"] = mode
    reason = model_tasks.run_native_stream(LOOPBACK, "/api/pull", {"model": "x", "stream": True},
                                           "pull", "x")
    assert reason is not None
    assert _paths(ollama_api) == ["/api/pull"]
    _all_straight_to(ollama_api, LOOPBACK)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("native", [LOOPBACK, LAN])
def test_the_door_refuses_a_redirect_answer_from_a_local_address(status, native, ollama_api):
    """Every consumer of the door: a 3xx from this computer or the network raises an HTTP status
    error before the caller can read its body as success."""
    ollama_api["mode"] = str(status)

    async def go():
        async with httpx.AsyncClient(trust_env=False) as c:
            with pytest.raises(httpx.HTTPStatusError):
                await egress.send(c, f"{native}/api/create", purpose="local", json={})
            with pytest.raises(httpx.HTTPStatusError):
                async with egress.stream(c, "POST", f"{native}/api/pull", purpose="local",
                                         json={}) as r:
                    await r.aread()

    asyncio.run(go())
    with pytest.raises(httpx.HTTPStatusError):
        egress.send_sync("POST", f"{native}/api/create", purpose="local", json={})
    assert len(ollama_api["seen"]) == 3
    _all_straight_to(ollama_api, native)


@pytest.mark.parametrize("mode", ["307", "500"])
def test_an_unload_is_not_counted_unless_ollama_answered_2xx(mode, ollama_api, monkeypatch):
    from kestrel.llm import client as client_mod

    ollama_api["mode"] = mode

    async def go():
        async with httpx.AsyncClient(trust_env=False) as c:
            return await client_mod.unload_model(c, LOOPBACK, "kestrel-tier1")

    assert asyncio.run(go()) is False
    real = egress.send_sync

    def send_sync(method, url, **kw):  # /api/ps lists one model; the unload answers `mode`
        if url.endswith("/api/ps"):
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]},
                                  request=httpx.Request("GET", url))
        return real(method, url, **kw)

    monkeypatch.setattr(egress, "send_sync", send_sync)
    oc = client_mod.OllamaClient(f"{LOOPBACK}/v1", LOOPBACK)
    assert oc.unload_others(keep="kestrel-tier1") == 0
    assert _paths(ollama_api) == ["/api/generate", "/api/generate"]


# --------------------------------------------- every header shape that names a Host (round 9)
# Antigravity, review of d86f651741: only a dict with str keys was checked, so httpx.Headers,
# a list of pairs, a tuple of byte pairs and a dict with byte keys put another Host on the wire.
HOST_SHAPES = {
    "httpx.Headers": lambda: httpx.Headers({"Host": "elsewhere.example"}),
    "a list of pairs": lambda: [("Host", "elsewhere.example")],
    "a tuple of byte pairs": lambda: ((b"host", b"elsewhere.example"),),
    "a dict with byte keys": lambda: {b"Host": b"elsewhere.example"},
}


@pytest.mark.parametrize("shape", sorted(HOST_SHAPES))
def test_a_host_header_in_any_shape_is_refused(shape, wire):
    async def go():
        async with httpx.AsyncClient(trust_env=False) as c:
            with pytest.raises(httpx.ConnectError):
                await egress.send(c, f"{LOOPBACK}/api/ps", purpose="local", method="GET",
                                  headers=HOST_SHAPES[shape]())

    asyncio.run(go())
    with pytest.raises(httpx.ConnectError):
        egress.send_sync("GET", f"{LOOPBACK}/api/ps", purpose="local",
                         headers=HOST_SHAPES[shape]())
    assert wire == []


def test_headers_that_cannot_be_read_are_refused(wire):
    with pytest.raises(httpx.ConnectError):
        egress.send_sync("GET", f"{LOOPBACK}/api/ps", purpose="local", headers=[("only-one",)])
    assert wire == []


def test_a_blocking_local_request_never_follows_a_redirect_by_its_own_setting(monkeypatch):
    seen: list[dict] = []

    def get(url, **kw):
        seen.append(kw)
        return httpx.Response(200, json={}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    egress.send_sync("GET", f"{LOOPBACK}/api/ps", purpose="local")
    assert seen[0]["follow_redirects"] is False
    assert seen[0]["trust_env"] is False


def test_an_empty_redirect_says_which_status_ollama_answered(ollama_api):
    from kestrel.services import model_tasks

    ollama_api["mode"] = "redirect"
    reason = model_tasks.run_native_stream(LOOPBACK, "/api/pull", {"model": "x", "stream": True},
                                           "pull", "x")
    assert reason is not None
    assert "307" in reason


def test_a_failed_pull_reads_as_a_sentence_not_an_exception_name(monkeypatch):
    from kestrel.services import model_tasks

    async def refused(self, request):
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refused)
    reason = model_tasks.run_native_stream(LOOPBACK, "/api/pull", {"model": "x", "stream": True},
                                           "pull", "x")
    # The terminal's own sentence (Antigravity, round 10): the Models page's says to press a Try
    # again button the terminal does not have.
    assert reason == model_tasks.TERMINAL_NOT_ANSWERING.format(address=LOOPBACK)
    assert "Try again" not in reason
    assert reason != "ConnectError"


def test_a_stalled_pull_in_the_terminal_says_what_to_do_there(monkeypatch):
    from kestrel.services import model_tasks

    async def stalled(self, request):
        raise httpx.ReadTimeout("no data", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", stalled)
    reason = model_tasks.run_native_stream(LOOPBACK, "/api/pull", {"model": "x", "stream": True},
                                           "pull", "x")
    assert reason == model_tasks.TERMINAL_STALLED
    assert "Try again" not in reason


def test_setup_pull_shows_each_step_as_it_happens(ollama_api, cli, capsys):
    """The pull is not silent: each step the app's download shows (model_tasks.step_text, the
    same words) is printed once as Ollama reaches it."""
    from kestrel import setup
    from kestrel.services import model_tasks

    ollama_api["mode"] = "ok"
    st = setup.SetupState(native_url=LOOPBACK, yes=True, profile="gpu_12gb")
    assert setup.step_pull(st) is True
    out = capsys.readouterr().out
    started = model_tasks.step_text(model_tasks.Progress(0, "pull", "x", status="pulling manifest"))
    done = model_tasks.step_text(model_tasks.Progress(0, "pull", "x", status="success"))
    assert out.count(started) == len(_base_tags())
    assert out.count(done) == len(_base_tags())

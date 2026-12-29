"""Every request to the local engine goes through one door, and that door never sends one to the
internet (D-VRAM-3 round 5).

INVARIANT: a request made for the local engine (egress purpose "local": the native Ollama API
/api/version, /api/tags, /api/show, /api/ps, /api/generate, /api/create, /api/pull, and the
local engine's chat and a network server's model list) is never sent to an address
kestrel.netloc classifies as the internet, whatever the consent state; it is refused before the
wire as a connection that did not answer. An address on this computer or the local network is
unchanged. A contract test holds every request built from the native address to that door.

Invented data only; no network (every request reaching a transport is recorded and refused).
"""

from __future__ import annotations

import ast
import asyncio
import functools
import pathlib
import re

import httpx
import pytest

from kestrel.config import load_settings
from kestrel.llm import egress

INTERNET = ["http://localhost ", "https://ollama.example.com", "http://localhost\t:11434",
            "http://127.0.0.1%2e.evil.example:11434"]
NOT_INTERNET = ["http://127.0.0.1:11434", "http://localhost:11434", "http://192.168.1.50:11434"]


@pytest.fixture
def wire(monkeypatch) -> list[str]:
    """Every request that reaches httpx's transports or one-shot functions, by URL text."""
    seen: list[str] = []

    async def ahandle(self, request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"models": [], "version": "0.0.0"}, request=request)

    def one_shot(url, **kw):
        seen.append(url)
        return httpx.Response(200, json={"models": [], "version": "0.0.0"},
                              request=httpx.Request("GET", "http://127.0.0.1/"))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    monkeypatch.setattr(httpx, "get", one_shot)
    monkeypatch.setattr(httpx, "post", one_shot)
    return seen


def _settings(native: str):
    s = load_settings()
    s.llm.ollama_native_url = native  # assigned after load: no settings validator runs
    return s


# ------------------------------------------------------------------------------ the door itself
@pytest.mark.parametrize("url", INTERNET)
def test_the_door_refuses_a_local_request_to_the_internet(url, wire):
    async def go():
        async with httpx.AsyncClient() as c:
            with pytest.raises(httpx.ConnectError):
                await egress.send(c, f"{url}/api/ps", purpose="local", method="GET")
            with pytest.raises(httpx.ConnectError):
                async with egress.stream(c, "POST", f"{url}/api/pull", purpose="local",
                                         json={}):
                    pass

    asyncio.run(go())
    with pytest.raises(httpx.ConnectError):
        egress.send_sync("GET", f"{url}/api/version", purpose="local")
    assert wire == []


@pytest.mark.parametrize("url", NOT_INTERNET)
def test_the_door_still_sends_a_local_request_on_this_computer_or_the_network(url, wire):
    async def go():
        async with httpx.AsyncClient() as c:
            await egress.send(c, f"{url}/api/ps", purpose="local", method="GET")

    asyncio.run(go())
    egress.send_sync("GET", f"{url}/api/version", purpose="local")
    assert wire == [f"{url}/api/ps", f"{url}/api/version"]


# ---------------------------------------------------------------------- each class of caller
@pytest.mark.parametrize("native", INTERNET)
@pytest.mark.parametrize("call", [
    lambda oc: oc.version(),
    lambda oc: oc.list_models(),
    lambda oc: oc.list_models_with_digests(),
    lambda oc: oc.show("kestrel-tier1"),
])
def test_the_local_engine_client_sends_nothing_to_an_internet_native_address(native, call, wire):
    from kestrel.llm.client import OllamaClient

    with pytest.raises(httpx.HTTPError):
        call(OllamaClient("http://127.0.0.1:11434/v1", native))
    assert wire == []


@pytest.mark.parametrize("base", INTERNET)
def test_the_local_engine_chat_sends_nothing_to_an_internet_address(base, wire):
    from kestrel.llm.client import OllamaClient

    with pytest.raises(httpx.HTTPError):
        OllamaClient(f"{base}/v1", "http://127.0.0.1:11434").chat(
            "kestrel-tier1", [{"role": "user", "content": "Say OK."}])
    assert wire == []


@pytest.mark.parametrize("native", INTERNET)
def test_setup_reads_nothing_from_an_internet_native_address(native, wire):
    from kestrel import setup

    assert setup.ollama_version(native) is None
    assert setup.ollama_tags(native) is None
    assert wire == []


@pytest.mark.parametrize("native", INTERNET)
def test_the_running_parallel_read_asks_nothing_of_an_internet_native_address(native, wire):
    from kestrel.llm import profiles

    assert profiles.running_parallel(_settings(native)) is None
    assert wire == []


@pytest.mark.parametrize("native", INTERNET)
def test_the_status_rail_probe_asks_nothing_of_an_internet_native_address(native, wire,
                                                                          monkeypatch):
    from kestrel.web import routes_control as rc

    monkeypatch.setitem(rc._ps_cache, "result", None)
    assert asyncio.run(rc._probe_ollama(native)) == {"up": False, "loaded": []}
    assert wire == []


@pytest.mark.parametrize("native", INTERNET)
def test_tuning_a_model_sends_no_create_to_an_internet_native_address(native, wire):
    """/api/create, inspected but not exercised by the review: refused the same way."""
    from kestrel.web.pages import models_ui

    base = "qwen3:4b-instruct-2507-q4_K_M"
    err = asyncio.run(models_ui._create_derived(_settings(native), "tier1", base,
                                                "kestrel-tier1-invented", "gpu_12gb", base))
    assert err is not None
    assert wire == []


@pytest.mark.parametrize("native", INTERNET)
@pytest.mark.parametrize("path", ["/api/pull", "/api/create"])
def test_a_download_or_build_streams_nothing_from_an_internet_native_address(native, path, wire):
    from kestrel.services import model_tasks as mt

    async def go():
        async with httpx.AsyncClient() as c:
            await mt._stream_lines(c, f"{native}{path}", {"model": "x"},
                                   mt.Progress(1, "pull", "x"), 1)

    with pytest.raises(httpx.HTTPError):
        asyncio.run(go())
    assert wire == []


@pytest.mark.parametrize("address", INTERNET)
def test_a_network_server_test_sends_nothing_to_the_internet(address, wire):
    from kestrel.services import lan_servers

    result = asyncio.run(lan_servers.test_connection(f"{address}/v1", ""))
    assert result["ok"] is False
    assert wire == []


@pytest.mark.parametrize("native", NOT_INTERNET)
def test_a_native_read_on_this_computer_or_the_network_is_unchanged(native, wire):
    from kestrel import setup

    assert setup.ollama_version(native) == "0.0.0"
    assert wire == [f"{native}/api/version"]


# ------------------------------------------------------------------------------- the contract
# What makes a URL "built from the native address": a name for it, Ollama's port, or one of
# Ollama's own API paths, and any local or module-level name assigned from one of those.
_NATIVE_ID = re.compile(r"(?i)native_url|ollama_url|ollama_host")
_NATIVE_TEXT = re.compile(
    r":11434|^/api/(ps|tags|version|show|generate|create|pull|push|delete|copy|chat|embed|"
    r"embeddings|blobs)\b")
_DOOR = {"send", "send_sync", "stream"}
_URL_AT = {"send": 1, "send_sync": 1, "stream": 2}
# A call by one of these names puts a request on the wire in some HTTP library in the tree
# (httpx module or client, requests, urllib, aiohttp); any of them whose arguments are built
# from the native address, other than the door, is a leak.
_WIRE = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream",
         "send", "urlopen", "fetch", "build_request", "ws_connect"}
_SHELL = {("subprocess", "run"), ("subprocess", "Popen"), ("subprocess", "call"),
          ("subprocess", "check_call"), ("subprocess", "check_output"), ("os", "system"),
          ("os", "popen")}
SCANNED = ("kestrel", "scripts")


def _is_source(n: ast.AST) -> bool:
    if isinstance(n, ast.Name):
        return bool(_NATIVE_ID.search(n.id))
    if isinstance(n, ast.Attribute):
        return bool(_NATIVE_ID.search(n.attr))
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return bool(_NATIVE_TEXT.search(n.value))
    return False


# Calls whose result is a URL built from their arguments; any other call's result is not the
# address, even when an argument is (an object that carries the address is not a URL).
_URL_BUILDERS = {"Request", "URL", "urljoin", "join", "format", "str", "quote", "rstrip",
                 "strip", "lstrip", "removesuffix", "replace", "lower"}


def _built_from(expr: ast.AST | None, tainted: set[str], sources: bool = True) -> bool:
    """Whether EXPR is the native address or a string or URL built from it."""
    if expr is None:
        return False
    if isinstance(expr, ast.Name):
        return expr.id in tainted or (sources and _is_source(expr))
    if isinstance(expr, ast.Constant):
        return sources and _is_source(expr)
    if isinstance(expr, ast.Attribute):
        return (sources and _is_source(expr)) or _built_from(expr.value, tainted, sources) and (
            expr.attr in _URL_BUILDERS)
    if isinstance(expr, ast.Call):
        f = expr.func
        if isinstance(f, ast.Name) and (f.id in tainted or (sources and _is_source(f))):
            return True  # a function that returns the address
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) \
            else None
        if name not in _URL_BUILDERS:
            return False
        if isinstance(f, ast.Attribute) and _built_from(f.value, tainted, sources):
            return True  # a string method on the address
        return any(_built_from(a, tainted, sources) for a in _args(expr))
    if isinstance(expr, (ast.Lambda, ast.Dict, ast.DictComp, ast.SetComp, ast.GeneratorExp,
                         ast.ListComp)):
        return False
    return any(_built_from(c, tainted, sources) for c in ast.iter_child_nodes(expr)
               if isinstance(c, ast.expr))


def _targets(node: ast.AST) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Assign):
        nodes = node.targets
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
        nodes = [node.target]
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        nodes = [node.target]
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        nodes = [node.optional_vars]
    else:
        return out
    for t in nodes:
        out += [x.id for x in ast.walk(t) if isinstance(x, ast.Name)]
    return out


def _value(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.withitem):
        return node.context_expr
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return node.iter
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
        return node.value
    return None


def _taint(body: ast.AST, start: set[str], sources: bool) -> set[str]:
    names = set(start)
    changed = True
    while changed:
        changed = False
        for n in ast.walk(body):
            if _built_from(_value(n), names, sources):
                for t in _targets(n):
                    if t not in names:
                        names.add(t)
                        changed = True
    return names


def _callee(call: ast.Call) -> tuple[str | None, str | None]:
    """(owner name or None, called name)."""
    f = call.func
    if isinstance(f, ast.Name):
        return None, f.id
    if isinstance(f, ast.Attribute):
        owner = f.value.id if isinstance(f.value, ast.Name) else None
        return owner, f.attr
    return None, None


def _args(call: ast.Call) -> list[ast.AST]:
    return [*call.args, *(k.value for k in call.keywords)]


def _params(fn: ast.AST) -> list[str]:
    a = fn.args
    return [p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)]


def _units(tree: ast.Module):
    """(qualified name, node, params, enclosing class) for each top-level function, each method,
    and the module's own statements (as "<module>")."""
    yield "<module>", ast.Module(body=[s for s in tree.body if not isinstance(
        s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], type_ignores=[]), [], None
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield top.name, top, _params(top), None
        elif isinstance(top, ast.ClassDef):
            for m in top.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    params = _params(m)
                    if params and params[0] in ("self", "cls"):
                        params = params[1:]
                    yield f"{top.name}.{m.name}", m, params, top.name


def _module_of(dotted: str, known: set[str]) -> str | None:
    base = dotted.replace(".", "/")
    for cand in (f"{base}.py", f"{base}/__init__.py"):
        if cand in known:
            return cand
    return None


def _imports(tree: ast.Module, known: set[str]) -> tuple[dict[str, tuple[str, str]],
                                                         dict[str, str]]:
    """(name -> (module file, function) for `from m import f`, alias -> module file)."""
    funcs: dict[str, tuple[str, str]] = {}
    mods: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            for a in n.names:
                sub = _module_of(f"{n.module}.{a.name}", known)
                if sub:
                    mods[a.asname or a.name] = sub
                else:
                    owner = _module_of(n.module, known)
                    if owner:
                        funcs[a.asname or a.name] = (owner, a.name)
        elif isinstance(n, ast.Import):
            for a in n.names:
                mod = _module_of(a.name, known)
                if mod and a.asname:
                    mods[a.asname] = mod
    return funcs, mods


_HTTP_MODULES = {"httpx", "requests", "aiohttp", "urllib", "request"}
_CLIENTISH = re.compile(r"(?i)http|client|session")
_CLIENT_MAKERS = re.compile(r"(Async)?Client$|Session$|ClientSession$|AsyncClient$")


def _clients(fn: ast.AST) -> set[str]:
    """Names bound to an HTTP client in this unit: a parameter annotated as a client or session,
    or a name assigned or opened from a client constructor."""
    names: set[str] = set()
    if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            if a.annotation is not None and _CLIENT_MAKERS.search(ast.unparse(a.annotation)):
                names.add(a.arg)
    for n in ast.walk(fn):
        value = _value(n)
        if isinstance(value, ast.Call) and _CLIENT_MAKERS.search(ast.unparse(value.func)):
            names.update(_targets(n))
    return names


def _http_receiver(call: ast.Call, clients: set[str]) -> bool:
    """Whether CALL is made on an HTTP library or an HTTP client: httpx/requests/aiohttp/urllib,
    a client built inline, a name bound to one, or a name or attribute that says it is one."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id == "urlopen"
    if not isinstance(f, ast.Attribute):
        return False
    v = f.value
    if isinstance(v, ast.Name):
        return v.id in _HTTP_MODULES or v.id in clients or bool(_CLIENTISH.search(v.id))
    if isinstance(v, ast.Attribute):
        return (isinstance(v.value, ast.Name) and v.value.id in _HTTP_MODULES) or bool(
            _CLIENTISH.search(v.attr))
    if isinstance(v, ast.Call):
        return bool(_CLIENT_MAKERS.search(ast.unparse(v.func)))
    return False


def _wire_url(call: ast.Call) -> ast.AST | None:
    """The URL argument of an HTTP call: the first, or the second after a method name."""
    _, name = _callee(call)
    at = 1 if name in ("request", "build_request", "stream") else 0  # (method, url, ...)
    if len(call.args) > at:
        return call.args[at]
    return next((k.value for k in call.keywords if k.arg in ("url", "uri")), None)


def _classify(call: ast.Call, tainted: set[str], sources: bool,
              helpers: dict[tuple[str, str], dict[str, tuple[str, int]]], clients: set[str],
              resolve=None) -> str | None:
    """'door' (through the door with purpose local), 'leak', or None (not a request built
    from the native address)."""
    owner, name = _callee(call)
    if owner == "egress" and name in _DOOR:
        at = _URL_AT[name]
        url = call.args[at] if len(call.args) > at else next(
            (k.value for k in call.keywords if k.arg == "url"), None)
        if not _built_from(url, tainted, sources):
            return None
        purpose = next((k.value for k in call.keywords if k.arg == "purpose"), None)
        ok = isinstance(purpose, ast.Constant) and purpose.value == "local"
        return "door" if ok else "leak"
    if (owner, name) in _SHELL:
        return "leak" if any(_built_from(a, tainted, sources) for a in _args(call)) else None
    if name in _WIRE and _http_receiver(call, clients):
        return "leak" if _built_from(_wire_url(call), tainted, sources) else None
    target = resolve(call) if resolve is not None else None
    if target is not None and target in helpers:
        kinds = set()
        entry = helpers[target]
        for i, a in enumerate(call.args):
            if _built_from(a, tainted, sources):
                kinds |= {k for p, (k, at) in entry.items() if at == i}
        for k in call.keywords:
            if k.arg in entry and _built_from(k.value, tainted, sources):
                kinds.add(entry[k.arg][0])
        if "leak" in kinds:
            return "leak"
        if "door" in kinds:
            return "door"
    return None


def _trees(root: pathlib.Path) -> dict[str, ast.Module]:
    out = {}
    for top in SCANNED:
        for path in sorted((root / top).rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if rel != "kestrel/llm/egress.py":  # the door itself
                out[rel] = ast.parse(path.read_text(encoding="utf-8"))
    return out


def _resolver(rel: str, cls: str | None, tree_defs: dict[str, set[str]],
              imports: tuple[dict[str, tuple[str, str]], dict[str, str]]):
    """A function naming the definition (file, qualified name) a call refers to, or None: one in
    the same module, one imported by name, `module.f`, or `self.f` in the same class."""
    funcs, mods = imports
    here = tree_defs.get(rel, set())

    def resolve(call: ast.Call) -> tuple[str, str] | None:
        f = call.func
        if isinstance(f, ast.Name):
            if f.id in here:
                return rel, f.id
            return funcs.get(f.id)
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id in ("self", "cls") and cls is not None:
                return rel, f"{cls}.{f.attr}"
            if f.value.id in mods:
                return mods[f.value.id], f.attr
        return None

    return resolve


def _helpers(units) -> dict[tuple[str, str], dict[str, tuple[str, int]]]:
    """For each definition, the parameters whose value reaches a request: (kind, position),
    kind 'door' or 'leak'. Followed through helpers until nothing changes."""
    found: dict[tuple[str, str], dict[str, tuple[str, int]]] = {}
    changed = True
    while changed:
        changed = False
        for rel, name, fn, params, calls, clients, resolve in units:
            if not params:
                continue
            for i, p in enumerate(params):
                names = _taint(fn, {p}, sources=False)
                kinds = {_classify(c, names, False, found, clients, resolve)
                         for c in calls} - {None}
                if not kinds:
                    continue
                kind = "leak" if "leak" in kinds else "door"
                entry = found.setdefault((rel, name), {})
                if entry.get(p, ("", 0))[0] not in (kind, "leak"):
                    entry[p] = (kind, i)
                    changed = True
    return found


def scan(trees: dict[str, ast.Module]) -> tuple[list[str], list[str]]:
    """(every request built from the native address as 'file function', the leaks)."""
    known = set(trees)
    defs = {rel: {u[0] for u in _units(tree)} for rel, tree in trees.items()}
    units = []
    modules = {}
    for rel, tree in trees.items():
        imports = _imports(tree, known)
        for name, fn, params, cls in _units(tree):
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            units.append((rel, name, fn, params, calls, _clients(fn),
                          _resolver(rel, cls, defs, imports)))
            if name == "<module>":
                modules[rel] = _taint(fn, set(), sources=True)
    helpers = _helpers(units)
    sites: set[str] = set()
    leaks: set[str] = set()
    for rel, name, fn, _, calls, clients, resolve in units:
        names = _taint(fn, modules[rel], sources=True)
        for c in calls:
            kind = _classify(c, names, True, helpers, clients, resolve)
            if kind is not None:
                sites.add(f"{rel} {name}")
                if kind == "leak":
                    leaks.add(f"{rel}:{c.lineno} {name}")
    return sorted(sites), sorted(leaks)


def _scan_text(text: str) -> tuple[list[str], list[str]]:
    return scan({"kestrel/invented.py": ast.parse(text)})


ROOT = pathlib.Path(__file__).resolve().parents[1]

# Every function that makes a request built from the native address, all through the door
# with purpose "local" (directly, or by handing the address to a helper that does). A new site,
# or one that is gone, fails: the list proves the scan still reaches each one.
NATIVE_SITES = [
    "kestrel/cli.py models_build",
    "kestrel/llm/client.py LLMClient.complete",
    "kestrel/llm/client.py OllamaClient.list_models",
    "kestrel/llm/client.py OllamaClient.list_models_with_digests",
    "kestrel/llm/client.py OllamaClient.show",
    "kestrel/llm/client.py OllamaClient.unload_others",
    "kestrel/llm/client.py OllamaClient.version",
    "kestrel/llm/client.py unload_loaded_models",
    "kestrel/llm/client.py unload_model",
    "kestrel/llm/profiles.py _release_sync",
    "kestrel/llm/profiles.py running_parallel",
    "kestrel/pipeline/worker.py Worker._unload_previous_tier",
    "kestrel/services/model_tasks.py drain_once",
    "kestrel/services/model_tasks.py run_loop",
    "kestrel/services/model_tasks.py run_native_stream",
    "kestrel/setup.py _ollama_api",
    "kestrel/setup.py _wait_for_ollama",
    "kestrel/setup.py ollama_tags",
    "kestrel/setup.py ollama_version",
    "kestrel/setup.py step_build",
    "kestrel/setup.py step_ollama",
    "kestrel/setup.py step_pull",
    "kestrel/web/app.py _setup_models_loop",
    "kestrel/web/pages/models_ui.py _create_derived",
    "kestrel/web/routes_control.py _model_row",
    "kestrel/web/routes_control.py _probe_ollama",
    "scripts/vram_live_check.py read_ps",
]


@functools.lru_cache(maxsize=1)
def _tree_scan() -> tuple[list[str], list[str]]:
    return scan(_trees(ROOT))


@pytest.mark.timeout(240)  # near 60 s on GitHub's Windows computer (D-TEST-40495)
def test_every_request_built_from_the_native_address_goes_through_the_local_door():
    """A request whose URL is built from the native address is made through the doorway with
    purpose "local", the one place that refuses an internet address and any proxy. A request
    through any HTTP client in the tree, a shell command, or the door under another purpose
    fails here, in kestrel/ and scripts/."""
    sites, leaks = _tree_scan()
    assert leaks == []
    assert sites == NATIVE_SITES


def test_the_extension_never_names_the_native_api():
    """The browser extension talks to Kestrel's own server only; it never names Ollama's port or
    its API paths."""
    found = []
    for path in sorted((ROOT / "extension").rglob("*")):
        if path.suffix in (".js", ".html", ".json") and path.is_file():
            text = path.read_text(encoding="utf-8")
            if re.search(r":11434|/api/(ps|tags|version|show|generate|create|pull)\b", text):
                found.append(path.name)
    assert found == []
    assert (ROOT / "extension" / "background.js").is_file()


# Each kind of leak, written the way a future contributor might: the scan must name it.
LEAKS = {
    "httpx module": "def f(native_url):\n    httpx.get(native_url + '/api/ps')\n",
    "httpx client built inline": (
        "def f(settings):\n    httpx.Client().get(settings.llm.ollama_native_url)\n"),
    "annotated async client": (
        "async def f(c: httpx.AsyncClient, native_url):\n"
        "    await c.get(f'{native_url}/api/ps')\n"),
    "stored client": (
        "class C:\n    def f(self):\n        return self._http.post(self.native_url, json={})\n"),
    "requests": "import requests\ndef f(native_url):\n    requests.get(native_url)\n",
    "urllib": (
        "import urllib.request\ndef f(native_url):\n"
        "    req = urllib.request.Request(native_url + '/api/tags')\n"
        "    urllib.request.urlopen(req)\n"),
    "aiohttp": (
        "async def f(session, native_url):\n"
        "    async with session.get(native_url) as r:\n        return r\n"),
    "curl": (
        "import subprocess\ndef f(native_url):\n"
        "    subprocess.run(['curl', native_url + '/api/ps'])\n"),
    "helper": (
        "def fetch(u):\n    return httpx.get(u)\n"
        "def f(settings):\n    return fetch(settings.llm.ollama_native_url)\n"),
    "helper chain": (
        "def low(u):\n    return httpx.get(u)\n"
        "def mid(x):\n    return low(x)\n"
        "def f(native_url):\n    return mid(native_url)\n"),
    "door, other purpose": (
        "def f(native_url):\n"
        "    egress.send_sync('GET', native_url + '/api/ps', purpose='provider_read')\n"),
    "door, purpose passed in": (
        "def f(native_url, why):\n    egress.send_sync('GET', native_url, purpose=why)\n"),
    "Ollama's port only": (
        "URL = 'http://127.0.0.1:11434'\ndef f():\n    httpx.get(URL)\n"),
    "Ollama's API path only": "def f(base):\n    httpx.get(f'{base}/api/ps')\n",
    "httpx.stream, URL second": (
        "def f(native_url):\n    httpx.stream('POST', f'{native_url}/api/pull')\n"),
    "a client the function opened": (
        "async def f(settings):\n    async with httpx.AsyncClient() as http:\n"
        "        await http.post(f'{settings.llm.ollama_native_url}/api/generate')\n"),
    "a client named for what it is not": (
        "async def f(native_url):\n    async with httpx.AsyncClient() as pool:\n"
        "        await pool.stream('POST', native_url)\n"),
    "httpx.stream, a method held in a name": (
        "def f(native_url, method):\n    httpx.stream(method, native_url)\n"),
    "annotated assignment": (
        "def f(settings):\n    url: str = settings.llm.ollama_native_url\n"
        "    httpx.get(url)\n"),
}


@pytest.mark.parametrize("kind", sorted(LEAKS))
def test_the_contract_names_each_kind_of_leak(kind):
    sites, leaks = _scan_text(LEAKS[kind])
    assert len(leaks) == 1
    assert sites != []


def test_the_contract_passes_a_request_through_the_door():
    clean = (
        "def low(url):\n    return egress.send_sync('GET', url, purpose='local')\n"
        "def f(settings):\n"
        "    egress.send_sync('GET', settings.llm.ollama_native_url + '/api/ps', purpose='local')\n"
        "    return low(settings.llm.ollama_native_url + '/api/tags')\n"
    )
    sites, leaks = _scan_text(clean)
    assert leaks == []
    assert sites == ["kestrel/invented.py f"]


def test_the_door_is_the_only_place_that_decides_local():
    """The refusal is written once, in egress; the recovery guard in client asks the door."""
    from kestrel.llm import client

    assert client.recovery_allowed("https://ollama.example.com") is False
    assert egress.local_address("https://ollama.example.com") is False
    assert egress.local_address("http://192.168.1.50:11434") is True
    src = pathlib.Path(client.__file__).read_text(encoding="utf-8")
    body = src[src.index("def recovery_allowed("):src.index("def note_used(")]
    assert "egress.local_address(" in body


@pytest.mark.parametrize("native", ["", "   ", "\t"])
def test_no_native_address_is_not_a_local_one(native, wire):
    """An empty or whitespace-only native address names no server: the recovery guard and the
    door both say no, as client.on_this_computer does."""
    from kestrel.llm import client

    assert egress.local_address(native) is False
    assert client.recovery_allowed(native) is False
    assert client.on_this_computer(native) is False
    assert asyncio.run(client.unload_loaded_models(httpx.AsyncClient(), native, 1.0)) == 0
    assert wire == []


# A leak written into a real module: the scan of that module, as it is, must name it (so the
# scan reaches the files that hold the native requests, not only invented text).
REAL_LEAKS = {
    "kestrel/pipeline/worker.py": (
        "async def _invented_leak(self):\n"
        "    async with httpx.AsyncClient() as http:\n"
        "        await http.post(f'{self._settings.llm.ollama_native_url}/api/generate')\n"),
    "kestrel/web/routes_control.py": (
        "def _invented_leak(native_url):\n"
        "    httpx.stream('POST', f'{native_url}/api/pull')\n"),
    "kestrel/services/model_tasks.py": (
        "async def _invented_leak(native_url):\n"
        "    await _stream_lines(httpx.AsyncClient(), native_url, {}, None, 1)\n"
        "    egress.send_sync('GET', native_url, purpose='provider_read')\n"),
    "scripts/vram_live_check.py": (
        "def _invented_leak(url):\n"
        "    import urllib.request\n"
        "    return urllib.request.urlopen(f'{url}/api/ps')\n"),
}


@pytest.mark.parametrize("rel", sorted(REAL_LEAKS))
def test_a_leak_written_into_a_real_module_is_named(rel):
    text = (ROOT / rel).read_text(encoding="utf-8") + "\n\n" + REAL_LEAKS[rel]
    _, clean = scan({rel: ast.parse((ROOT / rel).read_text(encoding="utf-8"))})
    _, leaks = scan({rel: ast.parse(text)})
    assert clean == []
    assert [x.split(" ")[1] for x in leaks] == ["_invented_leak"]


# ------------------------------------------------------- the Ollama command line, by contract
_LAUNCH = _SHELL | {("asyncio", "create_subprocess_exec")}


def _ollama_cli_problems(tree: ast.AST, rel: str) -> list[str]:
    """A direct run of the Ollama command-line client, other than `ollama serve`, is a leak
    whatever its environment: its HTTP client follows a redirect to another host, which nothing
    outside it can stop (round 8). Pull and build go through the door (model_tasks) instead.
    Read: a subprocess or os call whose argument list (a list or tuple literal, or a name
    assigned one in the same module) starts with "ollama", and asyncio.create_subprocess_exec
    whose first argument is "ollama". Not read: an argument list built any other way (a
    wrapper, a joined string); the runtime refusal in SetupState.run covers setup's runner."""
    lists = {t.id: n.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
             and isinstance(n.value, (ast.List, ast.Tuple))
             for t in n.targets if isinstance(t, ast.Name)}
    out: set[str] = set()
    for c in ast.walk(tree):
        if not (isinstance(c, ast.Call) and _callee(c) in _LAUNCH and c.args):
            continue
        if _callee(c) == ("asyncio", "create_subprocess_exec"):
            elts = list(c.args)
        else:
            argv = c.args[0]
            if isinstance(argv, ast.Name):
                argv = lists.get(argv.id, argv)
            if not isinstance(argv, (ast.List, ast.Tuple)):
                continue
            elts = list(argv.elts)
        words = [e.value if isinstance(e, ast.Constant) else None for e in elts]
        if words[:1] == ["ollama"] and words[1:2] != ["serve"]:
            out.add(f"{rel}:{c.lineno}")
    return sorted(out)


def test_no_ollama_command_line_client_is_run():
    found = []
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            found += _ollama_cli_problems(ast.parse(path.read_text(encoding="utf-8")), rel)
    assert found == []


@pytest.mark.parametrize("text,problems", [
    ("def f(tag):\n    subprocess.run(['ollama', 'pull', tag])\n", 1),
    ("def f(tag):\n    subprocess.Popen(['ollama', 'create', tag], env=os.environ)\n", 1),
    ("def f(u, tag):\n    env = clean_env(u)\n"
     "    subprocess.run(['ollama', 'pull', tag], env=env)\n", 1),
    ("subprocess.check_output(['ollama', 'list'])\n", 1),
    ("def f():\n    subprocess.Popen(['ollama', 'serve'])\n", 0),
    ("def f():\n    subprocess.run(['sh', '-c', 'true'])\n", 0),
    ("def f(tag):\n    subprocess.run(('ollama', 'pull', tag))\n", 1),
    ("async def f(tag):\n    await asyncio.create_subprocess_exec('ollama', 'pull', tag)\n", 1),
    ("async def f():\n    await asyncio.create_subprocess_exec('ollama', 'serve')\n", 0),
    ("def f(tag):\n    argv = ['ollama', 'pull', tag]\n    subprocess.run(argv)\n", 1),
])
def test_the_command_line_contract_names_every_client_run(text, problems):
    assert len(_ollama_cli_problems(ast.parse(text), "kestrel/invented.py")) == problems


# ------------------------------------------- every door response is checked for 2xx (round 9)
# Codex, review of d86f651741: a streamed answer was read as success after checking only for
# status >= 400, so a 307 with a success body completed a pull. Every response that comes out of
# the door is checked for a 2xx answer in the same function before it is used.
_TWO_XX_CHECKS = ("raise_for_status", "raise_for_provider_status", "is_success", "_unload_taken")


def _two_xx_checked(fn: ast.AST, name: str) -> bool:
    for n in ast.walk(fn):
        if isinstance(n, ast.Attribute) and n.attr in ("raise_for_status", "is_success") and (
                isinstance(n.value, ast.Name) and n.value.id == name):
            return True
        if isinstance(n, ast.Call) and _callee(n)[1] in _TWO_XX_CHECKS and any(
                isinstance(a, ast.Name) and a.id == name for a in n.args):
            return True
        if isinstance(n, ast.Compare) and isinstance(n.left, ast.Attribute) and (
                n.left.attr == "status_code" and isinstance(n.left.value, ast.Name)
                and n.left.value.id == name
                and all(isinstance(op, (ast.Eq, ast.NotEq)) for op in n.ops)
                and all(isinstance(c, ast.Constant) and c.value == 200 for c in n.comparators)):
            return True
    return False


def _unchecked_door_responses(tree: ast.AST, rel: str) -> list[str]:
    out: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        parents = {c: p for p in ast.walk(fn) for c in ast.iter_child_nodes(p)}
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and _callee(call)[0] == "egress"
                    and _callee(call)[1] in _DOOR):
                continue
            node = parents.get(call)
            if isinstance(node, ast.Await):
                node, outer = parents.get(node), node
            else:
                outer = call
            name = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(
                    node.targets[0], ast.Name):
                name = node.targets[0].id
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                name = node.optional_vars.id
            elif isinstance(node, ast.Attribute) and node.attr == "raise_for_status" and (
                    node.value is outer):
                continue  # (await egress.send(...)).raise_for_status()
            if name is None or not _two_xx_checked(fn, name):
                out.add(f"{rel}:{call.lineno} {fn.name}")
    return sorted(out)


def test_every_door_response_is_checked_for_2xx_before_it_is_used():
    found = []
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel == "kestrel/llm/egress.py":
                continue
            found += _unchecked_door_responses(ast.parse(path.read_text(encoding="utf-8")), rel)
    assert found == []


@pytest.mark.parametrize("text,problems", [
    ("async def f(c, u):\n    async with egress.stream(c, 'POST', u, purpose='local') as r:\n"
     "        if r.status_code >= 400:\n            raise E\n        return await r.aread()\n", 1),
    ("def f(u):\n    egress.send_sync('POST', u, purpose='local')\n    return True\n", 1),
    ("async def f(c, u):\n    await egress.send(c, u, purpose='local')\n    return True\n", 1),
    ("def f(u):\n    r = egress.send_sync('GET', u, purpose='local')\n    return r.json()\n", 1),
    ("def f(u):\n    r = egress.send_sync('GET', u, purpose='local')\n"
     "    if r.status_code < 300:\n        return r.json()\n", 1),
    ("def f(u):\n    r = egress.send_sync('GET', u, purpose='local')\n    r.raise_for_status()\n"
     "    return r.json()\n", 0),
    ("async def f(c, u):\n    async with egress.stream(c, 'POST', u, purpose='local') as r:\n"
     "        if not r.is_success:\n            raise E\n", 0),
    ("async def f(c, u):\n    (await egress.send(c, u, purpose='local')).raise_for_status()\n", 0),
    ("def f(u):\n    r = egress.send_sync('GET', u, purpose='local')\n"
     "    if r.status_code != 200:\n        return None\n    return r.json()\n", 0),
])
def test_the_2xx_contract_names_an_unchecked_response(text, problems):
    assert len(_unchecked_door_responses(ast.parse(text), "kestrel/invented.py")) == problems

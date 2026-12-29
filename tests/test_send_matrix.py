"""Issue #230, step 1: the send matrix, today's truth about who may send to a model provider.

INVARIANT (what the later refactor steps must keep): for every named case below, in every one
of the nine stored states, the number of requests that leave this computer, the hosts they go
to, whether the current employer's name is in any of their bodies, and the refusal sentence the
person is shown stay exactly as they are recorded in `tests/contracts/send_matrix.json`.

The file is a frozen golden record, written from the code as it is before the refactor: it is
not a statement that each cell is right. A cell nobody expected is reported to the owner, never
"fixed" here. Later steps prove they changed no behavior by leaving the JSON untouched.

How a cell is measured. Every real HTTP transport is replaced by a recorder (`Wire`) that keeps
each request and answers it with an invented reply, so nothing reaches the network. The model
client, the guard, the consent rules and the routes all run as they are. Confidential mode is
on with an invented employer marked current, and the employer's name is in the text every case
would send, so "employer_in_body" says whether a provider would have read it.

To rewrite the golden file after an intended, owner-approved behavior change only:
    KESTREL_WRITE_SEND_MATRIX=1 uv run --extra dev pytest tests/test_send_matrix.py -p no:xdist

All names, keys and text are invented. Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import delete, select

from kestrel import paths
from kestrel.config import HostedMode
from kestrel.db.engine import forget_engine, get_sessionmaker
from kestrel.db.models import Setting

pytestmark = pytest.mark.usefixtures("_isolate_data_home", "fake_pdf_maker")

GOLDEN = Path(__file__).parent / "contracts" / "send_matrix.json"
WRITE = os.environ.get("KESTREL_WRITE_SEND_MATRIX") == "1"

EMPLOYER = "Invented Lanternfish Holdings"
SHOWN_AS = "a company in marine logistics"
MODEL = "vendor/invented-matrix-model"
KEY_ENV = "OPENROUTER_API_KEY"
KEY = "sk-or-v1-invented-matrix-key-0000000000000000"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
ONLINE_HOST = "openrouter.ai"  # the provider every online cell reaches (OpenRouter)
ONLINE_TIERS = ("tier1", "tier2", "tier3", "docsel", "trigger")

# ------------------------------------------------------------------------------- the states
# The nine stored states, as the app's own controls leave the setting rows. "key" says whether
# a provider key is saved. "unreadable" means the rows are those of Online chosen, and at the
# moment of the action no connection to the database can be opened.
STATES: dict[str, dict] = {
    "never_set_up": {"rows": None, "key": False},
    "on_no_card_no_key": {"rows": {"enabled": True}, "key": False},
    "on_no_card_with_key": {"rows": {"enabled": True}, "key": True},
    "local_chosen": {"rows": {"enabled": True, "choice": "local", "mode": "local"}, "key": True},
    "online_chosen": {
        "rows": {"enabled": True, "choice": "hosted", "mode": "hosted"}, "key": True},
    "both_chosen": {"rows": {"enabled": True, "choice": "both", "mode": "local"}, "key": True},
    "switched_off": {
        "rows": {"enabled": False, "choice": "hosted", "mode": "hosted"}, "key": True},
    "tick_stale": {
        "rows": {"enabled": True, "choice": "hosted", "mode": "hosted", "stale": True},
        "key": True},
    "db_unreadable": {
        "rows": {"enabled": True, "choice": "hosted", "mode": "hosted"}, "key": True,
        "unreadable": True},
}
CONSENT_PREFIXES = ("llm.hosted_mode.", "llm.hosted_tiers.", "llm.tiers.")
CARD_KEYS = ("setup.run_choice", "llm.mode")


def _stale_terms() -> dict:
    terms = HostedMode().disclosure_terms()
    terms["tier2_ceiling_tokens"] = int(terms["tier2_ceiling_tokens"]) + 1
    return terms


def _rows_for(spec: dict | None) -> dict[str, object]:
    if spec is None:
        return {}
    rows: dict[str, object] = {
        "llm.hosted_mode.enabled": spec["enabled"],
        "llm.hosted_mode.acknowledged_at": "2026-10-01T00:00:00+00:00",
        "llm.hosted_mode.acknowledged_terms": (
            _stale_terms() if spec.get("stale") else HostedMode().disclosure_terms()
        ),
    }
    for tier in ONLINE_TIERS:
        rows[f"llm.hosted_tiers.{tier}.backend"] = "frontier"
        rows[f"llm.hosted_tiers.{tier}.model"] = MODEL
    if "choice" in spec:
        rows["setup.run_choice"] = spec["choice"]
    if "mode" in spec:
        rows["llm.mode"] = spec["mode"]
    return rows


async def put_state(name: str) -> None:
    """Replace every consent row with the rows of state `name`, and save or remove the key."""
    from kestrel.llm import providers as prov

    spec = STATES[name]
    async with get_sessionmaker()() as s:
        for prefix in CONSENT_PREFIXES:
            await s.execute(delete(Setting).where(Setting.key.like(prefix + "%")))
        await s.execute(delete(Setting).where(Setting.key.in_(CARD_KEYS)))
        for key, value in _rows_for(spec["rows"]).items():
            await s.merge(Setting(key=key, value=value))
        await s.merge(Setting(key="confidential_mode", value=True))
        await s.commit()
    prov.write_secret(KEY_ENV, KEY if spec["key"] else "")


async def _break_database() -> Callable[[], None]:
    """From now on no new connection to the database can be opened: the pooled ones are closed
    and the engine is dropped. A session already holding its connection (the handler's, opened
    before) keeps it, as a task's session does in the worker. Returns the undo."""
    import sqlite3.dbapi2 as dbapi2

    from kestrel.db.engine import get_engine

    real, real2 = sqlite3.connect, dbapi2.connect

    def refuse(*_a, **_kw):
        raise sqlite3.OperationalError("unable to open database file")

    await get_engine().dispose()
    forget_engine()
    # aiosqlite opens through sqlite3.connect, SQLAlchemy's sync driver through dbapi2.connect.
    sqlite3.connect = refuse  # type: ignore[assignment]
    dbapi2.connect = refuse  # type: ignore[assignment]

    def undo() -> None:
        sqlite3.connect = real  # type: ignore[assignment]
        dbapi2.connect = real2  # type: ignore[assignment]
        forget_engine()

    return undo


# ------------------------------------------------------------------------------ the recorder
@dataclass
class Wire:
    """Every request any real transport is asked to make: kept, and answered with an invented
    reply. `chat` lists how successive model requests (to any host) are answered: "ok", "bad"
    (not JSON, and naming the employer, as a model that guessed it would), "429" or "connect"
    (the connection is refused); after the list runs out every one is "ok"."""

    chat: list[str] = field(default_factory=list)
    seen: list[httpx.Request] = field(default_factory=list)
    # What the model client itself refused with (ExternalBackendError), before any caller turns
    # it into a sentence of its own.
    refused: list[str] = field(default_factory=list)
    # How each model request was answered, with its host, in order: the proof a case's scripted
    # fault was the reply a request actually met.
    served: list[tuple[str, str]] = field(default_factory=list)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path.rstrip("/")
        if request.method == "POST" and path.endswith(("/chat/completions", "/messages",
                                                         "/responses")):
            kind = self.chat.pop(0) if self.chat else "ok"
            self.served.append((kind, request.url.host))
            if kind == "connect":
                raise httpx.ConnectError("test: the connection was refused", request=request)
            if kind == "429":
                return httpx.Response(429, json={"error": {"message": "rate limited"}},
                                      request=request)
            content = (json.dumps({"answer": "an invented answer"}) if kind == "ok"
                       else f"I think this is {EMPLOYER}, but I lost the format.")
            return httpx.Response(200, request=request, json={
                "id": "invented", "model": MODEL,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })
        if path.endswith("/key"):
            return httpx.Response(200, request=request, json={"data": {
                "label": "invented", "usage": 0.0, "limit": None, "is_free_tier": False}})
        if path.endswith("/models"):
            return httpx.Response(200, request=request, json={"data": [{
                "id": MODEL, "name": "Invented model", "context_length": 200000,
                "supported_parameters": ["response_format", "structured_outputs"],
                "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            }]})
        if path.endswith(("/embeddings", "/api/embed")):
            vec = [0.0] * 8
            return httpx.Response(200, request=request, json={
                "data": [{"embedding": vec}], "embeddings": [vec]})
        if path.endswith("/api/version"):
            return httpx.Response(200, request=request, json={"version": "0.12.0"})
        if path.endswith(("/api/tags", "/api/ps")):
            return httpx.Response(200, request=request, json={"models": []})
        return httpx.Response(200, request=request, json={})

    def provider(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.host not in LOCAL_HOSTS]

    def employer_sent(self) -> bool:
        return any(EMPLOYER.encode() in (r.content or b"") for r in self.provider())


@pytest.fixture
def wire(monkeypatch) -> Wire:
    rec = Wire()

    async def ahandle(self, request):
        if request.stream is not None and not isinstance(request.stream, httpx.ByteStream):
            await request.aread()
        return rec.answer(request)

    def handle(self, request):
        request.read()
        return rec.answer(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)

    from kestrel.llm.client import ExternalBackendError, LLMClient

    for name in ("complete", "embed"):
        real = getattr(LLMClient, name)

        def spy(real):
            async def call(self, *a, **kw):
                try:
                    return await real(self, *a, **kw)
                except ExternalBackendError as exc:
                    rec.refused.append(str(exc))
                    raise

            return call

        monkeypatch.setattr(LLMClient, name, spy(real))
    return rec


@pytest.fixture
def confidential(monkeypatch) -> None:
    """Confidential mode's employer map: one invented employer marked current."""
    from kestrel.privacy import Employer, EmployerMap

    mapping = EmployerMap([Employer(EMPLOYER, SHOWN_AS)])

    async def mapped(_session, **_kwargs):
        return mapping

    monkeypatch.setattr("kestrel.docs.current_employer.load_employer_map", mapped)


@pytest.fixture(autouse=True)
def _fresh_caches():
    """The model list and balance caches and the credit holds are process memory: each cell
    starts with none."""
    from kestrel.llm import credit
    from kestrel.services import hosted_balance, hosted_models

    hosted_models.clear_cache()
    hosted_balance.clear_cache()
    credit.clear()
    yield
    hosted_models.clear_cache()
    hosted_balance.clear_cache()


# ---------------------------------------------------------------------------------- a cell
@dataclass
class Ctx:
    state: str
    wire: Wire
    session: object = None
    app: object = None
    data: dict = field(default_factory=dict)
    shown: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Case:
    """`prepare` runs in `before` (the state a task was confirmed in), then the state becomes the
    cell's own, then `act` runs. Cases with no `before` prepare in the cell's own state."""

    prepare: Callable[[Ctx], Awaitable[None]] | None
    act: Callable[[Ctx], Awaitable[None]]
    before: str | None = None
    chat: tuple[str, ...] = ()
    world: bool = False


CASES: dict[str, Case] = {}


def _norm(text: str) -> str:
    # The product shows the person's own path with their OS's separator (`<home>\.env` on
    # Windows, `<home>/.env` elsewhere). Only the separators inside the redacted home path are
    # made `/`, so one golden holds on every OS and no other text is touched (D-TEST-1001).
    text = text.replace(str(paths.data_home()), "<home>")
    text = re.sub(r"<home>[\\/][^\s]*", lambda m: m.group(0).replace("\\", "/"), text)
    return re.sub(r"\s+", " ", text).strip()


def _cell(ctx: Ctx) -> dict:
    sent = ctx.wire.provider()
    return {
        "provider_requests": len(sent),
        "requests": sorted(f"{r.method} {r.url.host}{r.url.path}" for r in sent),
        "hosts": sorted({r.url.host for r in ctx.wire.seen}),
        "employer_in_body": ctx.wire.employer_sent(),
        "shown": sorted({_norm(t) for t in ctx.shown if t}),
        "client_refused": sorted({_norm(t) for t in ctx.wire.refused}),
    }


async def _run_cell(case: Case, state: str, wire: Wire, app=None) -> dict:
    from sqlalchemy import text

    ctx = Ctx(state=state, wire=wire, app=app)
    if case.world:
        from tests import role_seed

        ctx.data["ids"] = await role_seed.seed_async()
        await _employer_in_the_roles()
    await put_state(case.before or state)
    if case.prepare is not None:
        await case.prepare(ctx)
    if case.before is not None:
        await put_state(state)
    wire.seen.clear()
    wire.refused.clear()
    wire.chat[:] = list(case.chat)
    async with get_sessionmaker()() as session:
        await session.execute(text("SELECT 1"))  # holds its connection, as a task's session does
        ctx.session = session
        undo = await _break_database() if STATES[state].get("unreadable") else None
        try:
            await case.act(ctx)
        except Exception as exc:  # noqa: BLE001 - recorded: what the person meets is a failure
            ctx.shown.append(f"raised {type(exc).__name__}")
        finally:
            if undo is not None:
                undo()
    return _cell(ctx)


# ------------------------------------------------------------------- inference, worker path
class Answer(BaseModel):
    answer: str


def _spec():
    from kestrel.llm.prompts import PromptSpec

    return PromptSpec(id="send_matrix", version="send_matrix/v1", tier="tier2",
                      temperature=0.0, max_tokens=200, system="", user="", model_cls=Answer)


ASK = [{"role": "user",
        "content": f"An invented question about the night shift at {EMPLOYER}. Answer in JSON."}]


async def _settings():
    from kestrel.services.setting_overrides import load_settings_with_db

    async with get_sessionmaker()() as s:
        return await load_settings_with_db(s)


async def _claim(ctx: Ctx) -> None:
    """The worker's own claim of a Tier 2 task: its settings and client for the task, then the
    hold check it makes before running the handler (pipeline/worker.py)."""
    from kestrel.llm.consent import held_for_approval

    worker = ctx.data["worker"]
    payload = ctx.data["payload"]
    settings, client = await worker._task_settings("t2", payload)
    ctx.data["client"] = client
    held = held_for_approval(settings, ("tier2",), payload) or held_for_approval(
        getattr(client, "settings", settings), ("tier2",), payload)
    ctx.data["held"] = held


async def _send(ctx: Ctx) -> None:
    """The handler's guarded call with the client the claim gave it: the redaction plan, the
    coding, the guard and the client, as every hosted prompt runs (run_prompt_hosted)."""
    from kestrel.llm.client import ExternalBackendError
    from kestrel.pipeline._shared import run_prompt_hosted

    if ctx.data.get("held"):
        ctx.shown.append("held: online destination changed or was not confirmed")
        return
    try:
        res = await run_prompt_hosted(ctx.session, ctx.data["client"], _spec(), ASK,
                                      quarantine_tier=2)
    except (ExternalBackendError, OSError, RuntimeError) as exc:
        ctx.shown.append(f"{type(exc).__name__}: {exc}")
        return
    if not res.ok:
        ctx.shown.append(str(res.error))


async def _confirm(ctx: Ctx) -> None:
    """A Tier 2 task stamped with the run's approval in the state it was confirmed in, and the
    worker of the cycle that was running then."""
    from kestrel.llm.client import LLMClient
    from kestrel.llm.consent import approval_for
    from kestrel.pipeline.worker import Worker

    cycle = await _settings()
    ctx.data["payload"] = {"opportunity_id": 1,
                           "online_approval": approval_for(cycle, ("tier2",))}
    ctx.data["worker"] = Worker(get_sessionmaker(), LLMClient(cycle), cycle)


async def _confirm_and_claim(ctx: Ctx) -> None:
    await _confirm(ctx)
    await _claim(ctx)


async def _claim_and_send(ctx: Ctx) -> None:
    await _claim(ctx)
    await _send(ctx)


def _first_send_then_retry(fault: str) -> Callable[[Ctx], Awaitable[None]]:
    """Claimed and sent while Online is chosen; the provider fails that request with `fault`
    ("429" or "connect"). The person then changes the state; the retry runs on the same client.
    The retry is measured only after proof that exactly one request was made and that it met
    the named fault at the provider."""

    async def prepare(ctx: Ctx) -> None:
        ctx.wire.chat[:] = [fault]
        ctx.wire.served.clear()
        await _confirm_and_claim(ctx)
        # `prepare` runs before the cell opens its handler session, so the first attempt opens
        # its own: with none, the redaction plan refuses and nothing is sent at all.
        async with get_sessionmaker()() as session:
            ctx.session = session
            await _send(ctx)
        ctx.session = None
        assert ctx.wire.served == [(fault, ONLINE_HOST)], (ctx.wire.served, ctx.shown)
        assert not ctx.wire.chat, ctx.wire.chat
        assert ctx.shown, "the first request's fault reached no one"
        ctx.shown.clear()

    return prepare


# A task confirmed and claimed in the cell's own state.
CASES["first_request"] = Case(_confirm, _claim_and_send)
# The schema repair: the first reply is not JSON and names the employer.
CASES["schema_repair"] = Case(_confirm, _claim_and_send, chat=("bad",))
# Confirmed while Online is chosen, then the state changes, then the worker claims it.
CASES["claimed_after_choice"] = Case(_confirm, _claim_and_send, before="online_chosen")
# Confirmed and claimed while Online is chosen; the state changes before the request is made.
CASES["choice_after_claim"] = Case(_confirm_and_claim, _send, before="online_chosen")
# The retry after a 429 and after a refused connection, on the client that made the first try.
CASES["retry_after_429"] = Case(_first_send_then_retry("429"), _send, before="online_chosen")
CASES["retry_after_connect_error"] = Case(_first_send_then_retry("connect"), _send,
                                          before="online_chosen")


# ------------------------------------------------------------------ provider reads, no press
async def _keep_settings(ctx: Ctx) -> None:
    ctx.data["settings"] = await _settings()


async def _model_list(ctx: Ctx) -> None:
    """The model list a picker asks for (hosted_models.fetch_models), outside any Test press."""
    from kestrel.services import hosted_models

    backend = ctx.data["settings"].llm.backends["frontier"]
    try:
        await hosted_models.fetch_models("frontier", backend)
    except hosted_models.ModelListError as exc:
        ctx.shown.append(str(exc))


async def _balance_on(ctx: Ctx) -> None:
    from kestrel.services import hosted_balance

    async with get_sessionmaker()() as s:
        await hosted_balance.set_show_balance(s, True)
        await s.commit()
    await _keep_settings(ctx)


async def _balance(ctx: Ctx) -> None:
    """The rail's balance line, the person opted in to it, read once (rail_row)."""
    from kestrel.services import hosted_balance

    async with get_sessionmaker()() as s:
        await hosted_balance.rail_row(s, ctx.data["settings"])


CASES["model_list_read"] = Case(_keep_settings, _model_list)
CASES["balance_read"] = Case(_balance_on, _balance)


# ------------------------------------------------------------------------- routes and pages
# The sentences a route answers with about a send or a key check: each text node of the page
# that says what was (not) sent or how a key check went.
SHOWN = re.compile(
    r"(?:[Nn]othing was sent|[Nn]ot sent|[Ww]as not sent|works with|did not accept|"
    r"connection works|connection failed|[Nn]othing is sent)"
)


def _said(html: str) -> list[str]:
    import html as htmlmod

    from kestrel.config import HOSTED_GOOD_TO_KNOW

    html = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    nodes = (htmlmod.unescape(t).strip() for t in re.findall(r">([^<>]+)<", html))
    # The disclosure's standing lines are copy, not an answer about this send (D-TEST-894):
    # #273's employer line says "nothing is sent" on every page that shows the disclosure.
    disclosure = {" ".join(line.split()) for line in HOSTED_GOOD_TO_KNOW}
    return [t for t in nodes
            if t and SHOWN.search(t) and " ".join(t.split()) not in disclosure]


async def _http(ctx: Ctx, method: str, url: str, *, show: bool = True, **kw) -> httpx.Response:
    """One request to the app from this computer, through the whole app stack in this loop."""
    transport = httpx.ASGITransport(app=ctx.app, client=("127.0.0.1", 50123))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        r = await c.request(method, url, headers={"HX-Request": "true"}, **kw)
    if r.status_code >= 500:
        ctx.shown.append(f"HTTP {r.status_code}")
    if show:
        ctx.shown.extend(_said(r.text))
    return r


def _press(url: str, data: dict) -> Callable[[Ctx], Awaitable[None]]:
    async def act(ctx: Ctx) -> None:
        await _http(ctx, "POST", url, data=data)

    return act


OTHER_URL = "https://api.invented-model-service.example/v1"
CASES["test_press_keybox"] = Case(
    None, _press("/settings/hosted/keybox", {"provider": "openrouter", "op": "test"}))
CASES["test_press_computer_card"] = Case(
    None, _press("/settings/computer/key", {"provider": "openrouter", "op": "test"}))
CASES["test_press_other_service"] = Case(None, _press(
    "/settings/computer/key",
    {"provider": "other", "op": "test", "base_url": OTHER_URL, "api_key": KEY}))
CASES["test_press_online_models"] = Case(
    None, _press("/settings/hosted/test", {"backend": "frontier"}))


async def _every_page(ctx: Ctx) -> None:
    """Every GET route, with the seeded rows for its path parameters, then whatever reads the
    page views started in the background have finished."""
    from tests import _crawl_support as cs

    ids = {**ctx.data["ids"], "opp_id": ctx.data["ids"]["strong"]}
    paths_ = [c.path for c in cs.enumerate_cases(ctx.app) if c.method == "GET"]
    if STATES[ctx.state].get("unreadable"):
        # Every page fails when the database cannot be opened, and each failure takes seconds to
        # log, so this state visits the pages that may read from a provider (the balance and
        # model-list routes the crawl allows) and the two status polls.
        listed = {*cs.BALANCE_ROUTES, *cs.MODEL_LIST_ROUTES}
        paths_ = [p for p in paths_ if f"GET {p}" in listed]
    for path in paths_:
        await _http(ctx, "GET", cs.fill(path, ids), show=False)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.wait(pending, timeout=10)


CASES["page_views"] = Case(None, _every_page, world=True)


# -------------------------------------------------------------------------- the command line
# The lines a command prints about a send or a key check (not the disclosure text, the hardware
# line or the log, which say nothing about whether something was sent).
CLI_SAID = re.compile(
    r"^\s*\[FAIL\]|key accepted|FAILED|^import failed|^proposed \d+ roles|accepted ->|"
    r"NOT accepted|models can honor"
)


def _cli(ctx: Ctx, args: list[str], stdin: str = "") -> None:
    from typer.testing import CliRunner

    from kestrel.cli import app

    out = CliRunner().invoke(app, args, input=stdin)
    for line in (out.output or "").splitlines():
        if CLI_SAID.search(line):
            ctx.shown.append(line)
    if out.exception is not None and not isinstance(out.exception, SystemExit):
        ctx.shown.append(f"raised {type(out.exception).__name__}")


RESUME = (
    "# Sam Example\n\n## Experience\n\n### Night shift lead, " + EMPLOYER + "\n"
    "2021 to now\n\n- Led the night shift at " + EMPLOYER + " for three years.\n"
)


async def _doc_import(ctx: Ctx) -> None:
    path = paths.data_home() / "resume-for-import.md"
    path.write_text(RESUME, encoding="utf-8")
    await asyncio.to_thread(_cli, ctx, ["doc", "import", str(path)])


async def _provider_test(ctx: Ctx) -> None:
    await asyncio.to_thread(_cli, ctx, ["provider", "test", "--models", "2"])


async def _setup_hosted(ctx: Ctx) -> None:
    await asyncio.to_thread(_cli, ctx, [
        "setup", "--hosted", "--provider", "openrouter", "--model", MODEL, "--yes"], "\n")


CASES["cli_doc_import"] = Case(None, _doc_import)
CASES["cli_provider_test"] = Case(None, _provider_test)
CASES["cli_setup_hosted"] = Case(None, _setup_hosted)


# --------------------------------------------------------------- MCP, practice, import, deeper
async def _mcp(ctx: Ctx) -> None:
    """The MCP tools an online assistant would call, the search one embedding its query."""
    from fastmcp import Client

    from kestrel.mcp.server import build_mcp

    calls = [("list_opportunities", {}), ("get_shortlist", {}), ("get_run_status", {}),
             ("search_opportunities", {"query": f"night shift at {EMPLOYER}"})]
    async with Client(build_mcp()) as c:
        for name, args in calls:
            res = await c.call_tool(name, args, raise_on_error=False)
            if res.is_error:
                ctx.shown.append(f"{name}: error")


CASES["mcp_tools"] = Case(None, _mcp, world=True)


def _fields(html: str) -> dict[str, str]:
    """The hidden inputs a form posts, as a browser sends them."""
    import html as htmlmod

    out: dict[str, str] = {}
    for tag in re.findall(r"<input\b[^>]*>", html):
        name = re.search(r'\bname="([^"]+)"', tag)
        kind = re.search(r'\btype="([^"]+)"', tag)
        value = re.search(r"""\bvalue=(?:"([^"]*)"|'([^']*)')""", tag)
        if name and kind and kind.group(1) == "hidden":
            raw = (value.group(1) if value.group(1) is not None else value.group(2)) if value \
                else ""
            out[name.group(1)] = htmlmod.unescape(raw)
    return out


def _vals(html: str, testid: str) -> dict[str, str] | None:
    """The values the button `testid` adds to its post (hx-vals), or None with no such button:
    pressing it is how the person confirms."""
    import html as htmlmod

    for tag in re.findall(r"<button\b[^>]*>", html):
        if f'data-testid="{testid}"' in tag:
            found = re.search(r"hx-vals='([^']*)'", tag)
            return json.loads(htmlmod.unescape(found.group(1))) if found else {}
    return None


async def _mock(ctx: Ctx) -> None:
    """Open the practice page, start a session and answer the first question. When the page asks
    first (an online model is set for practice), the person opens the dialog and presses Use
    online model; the confirmation then rides on every post, as the page sends it."""
    from kestrel.db.models import MockSession

    opp = ctx.data["ids"]["strong"]
    page = await _http(ctx, "GET", f"/mock/{opp}", show=False)
    fields: dict[str, str] = {}
    if 'data-testid="pp-confirm-online"' in page.text:
        dialog = await _http(ctx, "GET", f"/mock/{opp}/online", show=False)
        vals = _vals(dialog.text, "pp-online-go")
        if vals is not None:
            routed = await _http(ctx, "POST", f"/mock/{opp}/route", data=vals)
            fields = _fields(routed.text)
    await _http(ctx, "POST", f"/mock/{opp}/start", data={**fields, "mode": "behavioral"})
    async with get_sessionmaker()() as s:
        ms = (await s.execute(select(MockSession).order_by(MockSession.id.desc()))).scalars()
        ms = ms.first()
    if ms is None:
        ctx.shown.append("no practice session started")
        return
    answer = f"At {EMPLOYER} I led the night shift through a hard winter."
    await _http(ctx, "POST", f"/mock/session/{ms.id}/answer", data={**fields, "answer": answer})


CASES["mock_interview"] = Case(None, _mock, world=True)


async def _web_import(ctx: Ctx) -> None:
    """Import a pasted resume on the web, Confidential mode on. When the page asks first, the
    person presses Send and import in the dialog."""
    data = {"text": RESUME, "track": "employment", "doc_kind": "resume"}
    first = await _http(ctx, "POST", "/api/documents/import", data=data)
    vals = _vals(first.text, "doc-online-send")
    if vals is not None:
        await _http(ctx, "POST", "/api/documents/import",
                    data={**data, **_fields(first.text), **vals})


CASES["web_import_confidential"] = Case(None, _web_import)


async def _employer_in_the_roles() -> None:
    from kestrel.db.models import Opportunity

    async with get_sessionmaker()() as s:
        for opp in (await s.execute(select(Opportunity))).scalars():
            opp.description_md = (
                f"{opp.description_md or ''}\n\nYou would join the night shift at {EMPLOYER}.")
        await s.commit()


async def _deeper_read(ctx: Ctx) -> None:
    """The confirmed deeper read: the preview the person saw, then the send with its token."""
    import httpx as _httpx

    from kestrel.llm.client import LLMClient
    from kestrel.pipeline.tier3 import build_escalation_preview, transmit_escalation

    opp = ctx.data["ids"]["strong"]
    settings = await _settings()
    async with get_sessionmaker()() as s, _httpx.AsyncClient() as http:
        client = LLMClient(settings, http=http)
        preview = await build_escalation_preview(s, client.settings, opp)
        if preview.error or preview.unavailable:
            ctx.shown.append(str(preview.error or preview.unavailable))
            return
        res = await transmit_escalation(s, client, settings, opp,
                                        confirmation_token=preview.confirmation_token)
    if not res.sent:
        ctx.shown.append(str(res.error))


CASES["deeper_read"] = Case(None, _deeper_read, world=True)


async def _embed_online(ctx: Ctx) -> None:
    async with get_sessionmaker()() as s:
        await s.merge(Setting(key="llm.tiers.embed.backend", value="frontier"))
        await s.merge(Setting(key="llm.tiers.embed.model", value=MODEL))
        await s.commit()


async def _embed(ctx: Ctx) -> None:
    """An embed call with the embedding step pointed at an online backend."""
    from kestrel.llm.client import LLMClient

    try:
        await LLMClient(await _settings()).embed([f"night shift at {EMPLOYER}"])
    except (ValueError, RuntimeError) as exc:
        ctx.shown.append(f"{type(exc).__name__}: {exc}")


CASES["embed_external"] = Case(_embed_online, _embed)


# ------------------------------------------------------------------------- the frozen record
def _golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}


# The page-view cell crawls every GET route, so its cost grows with the route table: it gets its
# own timeout instead of the suite's 60 s (KF-085).
SLOW = {"page_views": 300}
CELLS = [
    pytest.param(case, state, id=f"{case}-{state}",
                 marks=[pytest.mark.timeout(SLOW[case])] if case in SLOW else [])
    for case in CASES for state in STATES
]


@pytest.fixture
def fake_pdf_render(monkeypatch):
    # The page sweep reaches the PDF routes and the golden records them as served, so the fake
    # renders instead of failing; nothing starts a browser (D-TEST-3338).
    from kestrel.docs import render, service

    async def fake(*args, **kwargs):
        return render.RenderedPdf(pdf=b"%PDF-1.4 fake", page_count=1)

    monkeypatch.setattr(render, "render_pdf", fake)
    monkeypatch.setattr(service, "render_pdf", fake)


@pytest.mark.timeout(240)  # near 60 s on a busy Windows computer (D-TEST-40499)
@pytest.mark.parametrize(("case", "state"), CELLS)
def test_send_matrix_cell(case, state, wire, confidential, fake_pdf_render):
    from tests.test_settings_routes import _client

    with _client() as tc:
        observed = asyncio.run(_run_cell(CASES[case], state, wire, tc.app))
    if WRITE:
        data = _golden()
        data.setdefault(case, {})[state] = observed
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    assert observed == _golden().get(case, {}).get(state), (case, state, observed)


def test_the_record_has_exactly_the_named_cells():
    data = _golden()
    assert sorted(data) == sorted(CASES)
    for case, row in data.items():
        assert sorted(row) == sorted(STATES), case

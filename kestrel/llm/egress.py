"""The doorway (#230 step 5, D-ARCH-13, D-ARCH-14): every request Kestrel makes to a model
server or a model provider leaves through `send`, `send_claude`, `stream` or `send_sync`, each
naming why it is made. The inference paths share the same sealed, live approval check.

The purpose is one of `PURPOSES`:
- inference: a model request (`LLMClient.complete` and `embed`). When it goes to an online
  provider the operator did not confirm as a Tier 3 escalation, the stored state is read first
  and a held request raises `client.OnlineSendHeld` with nothing sent (D-PRIV-798 round 2).
- provider_read: a read of the provider's own data with the saved key (the model list, the
  balance, the Online models Test). The caller has already asked the rule; nothing is read here.
- key_check: a Test or Connect key check, or an explicit ChatGPT plan authentication operation.
  It carries credentials or protocol fields only (D-PRIV-820).
- local: the model server on this computer or the local network (Ollama, a LAN server). A local
  request to an address kestrel.netloc classifies as the internet is refused here, before the
  wire, whatever the consent state (`NotLocal`, D-VRAM-3 round 5): this is the one door every
  request to the native Ollama API goes through (tests/test_native_door.py holds them to it).
Any request to this computer or the local network, whatever its purpose, goes straight there and
never through a proxy (D-VRAM-3 round 6): a blocking one ignores the environment's proxy, and an
async client that would use one is refused (`NotLocal`).

A missing or unknown purpose raises `NoPurpose` before any request is built, so a caller that
forgets to say why fails closed. Only the stored-state read differs by purpose, exactly as
before this step: nothing on the wire depends on it.

tests/test_llm_egress_230.py fails when a module in kestrel/llm, or one of the moved request
sites, makes a request outside the doorway, or names another purpose than the one recorded.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import httpcore
import httpx

if TYPE_CHECKING:
    from kestrel.config import BackendConfig, Settings

PURPOSES: tuple[str, ...] = ("inference", "provider_read", "key_check", "local")

CHATGPT_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"  # noqa: S105 - public URL
CHATGPT_REVOKE_URL = "https://auth.openai.com/api/accounts/oauth/revoke"
CHATGPT_JWKS_URL = "https://auth.openai.com/.well-known/jwks.json"
_CHATGPT_FORM_URLS = (CHATGPT_TOKEN_URL, CHATGPT_REVOKE_URL)


# OWNER-ONLY DRAFT WORDING: the owner signs these off at the merge card (D-VRAM-3 round 10).
# They reach the terminal as the reason a setup pull or build, or `kestrel models build`, failed.
CHATGPT_DIRECT_ONLY = "ChatGPT authentication requires a direct connection"
CLAUDE_NATIVE_ONLY = "Claude Code inference uses the installed client"
CLAUDE_INFERENCE_ONLY = "Claude Code submits prompts only for inference"
CLAUDE_DESTINATION = "Claude plan"
CHATGPT_AUTH_REFUSED = "the request is not an allowed ChatGPT authentication operation"
NOT_SENT_INTERNET = "not sent: a request for the local engine to an address on the internet"
NOT_SENT_NO_ADDRESS = ("not sent: a request to this computer or the local network has no "
                       "usable address")
NOT_SENT_PROXY = ("not sent: a request to this computer or the local network would go through "
                  "a proxy")
NOT_FOLLOWED = ("not followed: a request to this computer or the local network was answered "
                "with a redirect ({status})")


class NoPurpose(Exception):  # noqa: N818 - the name says what is missing
    """A request was asked for without one of `PURPOSES`; nothing was sent. Deliberately not a
    ValueError or an httpx error, so no caller's failure handling reads it as a provider's
    answer."""


class NotLocal(httpx.ConnectError):
    """A request for the local engine (purpose "local") to an address that is not on this
    computer or the local network: refused before anything is built or sent. A ConnectError, so
    every caller handles it as an engine that did not answer. The message names no address."""


def local_address(url: str) -> bool:
    """Whether a request for the local engine may go to URL: not to an address kestrel.netloc
    classifies as the internet (a host name, a public IP, or text that is not exactly what a
    request would be built from), and not to no address at all."""
    from kestrel import netloc

    if not (url or "").strip():
        return False  # no address names no server: nothing is local to send to
    return netloc.classify_url(url) != netloc.INTERNET


def _local_only(purpose: str | None, url: str) -> None:
    if purpose == "local" and not local_address(url):
        raise NotLocal(NOT_SENT_INTERNET)


# httpx's own classes, captured when this module loads, so a later patch of the httpx module
# (a test's stand-in class) cannot widen what the door accepts for a local request.
_ASYNC_CLIENT = httpx.AsyncClient
_DIRECT_TRANSPORT = httpx.AsyncHTTPTransport
_IN_MEMORY_TRANSPORT = httpx.MockTransport
_DIRECT_POOL = httpcore.AsyncConnectionPool


def _sends_direct(client: Any, target: httpx.URL) -> bool:
    """Whether CLIENT can only send TARGET to TARGET. Every client setting that can choose
    another destination is checked (D-VRAM-3 rounds 7 and 8): httpx's own async client exactly
    (not a subclass or a stand-in); no auth (an auth flow runs before the transport and can
    rewrite the URL or send more requests); no base URL; no event hook of either kind; redirects
    off; no Host header; and, for this URL, httpx's own direct transport exactly, with a plain
    TCP connection pool (no proxy on the base transport or a mount, no Unix socket), or the
    in-memory transport that never touches the network. trust_env needs no check of its own:
    the proxies it adds are mounts, which the transport check sees."""
    if type(client) is not _ASYNC_CLIENT:
        return False
    if client.auth is not None or str(client.base_url) or client.follow_redirects:
        return False
    if any(client.event_hooks.get(kind) for kind in ("request", "response")):
        return False
    if "host" in client.headers:
        return False
    transport = client._transport_for_url(target)
    if type(transport) is _IN_MEMORY_TRANSPORT:
        return True
    pool = getattr(transport, "_pool", None)
    return (type(transport) is _DIRECT_TRANSPORT and type(pool) is _DIRECT_POOL
            and getattr(pool, "_uds", None) is None)


def _sets_host(headers: Any) -> bool:
    """Whether HEADERS, in any shape httpx takes (a dict with str or byte keys, a list or tuple
    of pairs, httpx.Headers), names a Host. Headers that cannot be read count as naming one
    (fail closed; D-VRAM-3 round 9)."""
    if headers is None or headers is UNSET:
        return False
    try:
        return "host" in httpx.Headers(headers)
    except (TypeError, ValueError):
        return True


def _absolute(target_text: str) -> httpx.URL:
    """TARGET_TEXT as an absolute http(s) URL with a host, else NotLocal: a local address
    without a scheme is matched by no proxy mount and is not what the classifier read."""
    try:
        target = httpx.URL(target_text)
    except httpx.InvalidURL as exc:
        raise NotLocal(NOT_SENT_NO_ADDRESS) from exc
    if target.scheme not in ("http", "https") or not target.host:
        raise NotLocal(NOT_SENT_NO_ADDRESS)
    return target


def _where(client: Any, url: str) -> str:
    """The URL the client will send to: URL joined to the client's base URL, by httpx's own
    join, when the client has one; else URL."""
    base = getattr(client, "base_url", None)
    if base is None or not str(base):
        return url
    try:
        return str(client._merge_url(url))
    except (httpx.InvalidURL, TypeError, AttributeError):
        return url


def _straight(client: Any, url: str, headers: Any = None) -> None:
    """A request to this computer or the local network goes straight to it, never through a proxy
    or anything else that could send it elsewhere (D-VRAM-3 rounds 6 to 8; D-LLM-15 for local
    inference): judged on the URL the client will actually send to (a relative URL joins the
    client's base URL), and refused before the wire unless the client can be shown to send it
    there directly. A blocking request is sent with the environment ignored (send_sync)."""
    sent_to = _where(client, url)
    if not (local_address(url) or local_address(sent_to)):
        return
    target = _absolute(sent_to)
    if _sets_host(headers) or not _sends_direct(client, target):
        raise NotLocal(NOT_SENT_PROXY)


class Redirected(httpx.HTTPStatusError):
    """A request to this computer or the local network was answered with a redirect (3xx). The
    door never follows one, and the answer is not handed to the caller to read either: its body
    could read as success (D-VRAM-3 round 9). An HTTPStatusError, so every caller handles it as
    a failed answer. The message names no address."""


def _answered(response: httpx.Response, local: bool) -> httpx.Response:
    """RESPONSE, unless it is a redirect to a request for this computer or the local network."""
    if local and 300 <= response.status_code < 400:
        raise Redirected(
            NOT_FOLLOWED.format(status=response.status_code),
            request=response.request, response=response)
    return response


@contextlib.asynccontextmanager
async def _checked_stream(cm: Any, local: bool) -> AsyncIterator[httpx.Response]:
    async with cm as response:
        yield _answered(response, local)


class _Unset:
    """A keyword the caller did not pass is not passed on, so the request is byte for byte the
    one the caller made before the doorway."""


UNSET: Any = _Unset()


def check_purpose(purpose: str | None, *, online: bool = False) -> str:
    """`purpose` when it is one of PURPOSES, else NoPurpose. Only an inference request can be
    marked online: the stored-state read belongs to inference alone."""
    if purpose not in PURPOSES:
        raise NoPurpose(
            f"a request was made without a known purpose ({purpose!r}; one of "
            f"{', '.join(PURPOSES)}); nothing was sent"
        )
    if online and purpose != "inference":
        raise NoPurpose(f"only an inference request reads the online state, not {purpose!r}; "
                        "nothing was sent")
    return purpose


def _kwargs(json: Any, headers: Any, timeout: Any) -> dict[str, Any]:
    return {k: v for k, v in (("json", json), ("headers", headers), ("timeout", timeout))
            if v is not UNSET}


async def _approval_at_door(covered: list[dict] | None, *, approval: Any,
                            online: bool, settings: Settings | None, what: str) -> None:
    from kestrel.llm import seal

    if covered is not None:
        await seal.check_at_the_door(covered, approval=approval)
    if online:
        from kestrel.llm import consent
        from kestrel.llm.client import OnlineSendHeld

        held = await consent.inference_now(settings)  # type: ignore[arg-type]
        if not held.allowed:
            raise OnlineSendHeld(
                f"{what} is external and online models are not in use now ({held.sentence}); "
                "nothing was sent",
                consent.SWITCHED_OFF_REFUSAL if held.reason in consent.OFF_REASONS else None,
                consent.REPAIR_OFF_REFUSAL if held.reason in consent.OFF_REASONS else None,
            )


async def send_claude(
    *, purpose: str, settings: Settings, backend: BackendConfig, tier: str,
    covered: list[dict], schema: dict | None, timeout_s: float, approval: Any,
) -> tuple[str, int, int]:
    """Authorize the single prompt submitted to the installed Claude Code client."""
    from kestrel.llm import claude_cli, claude_plan, consent, providers, seal
    from kestrel.llm.client import ClaudePlanLimit, OnlineSendHeld

    confirmed = consent.escalation_confirmed(approval)
    if check_purpose(purpose, online=not confirmed) != "inference":
        raise NoPurpose(CLAUDE_INFERENCE_ONLY)
    account = backend.claude_account()
    step = settings.llm.tiers.get(tier)
    if account is None or step is None or not claude_plan.valid_model(step.model):
        raise OnlineSendHeld(claude_plan.ROUTE_HELD, claude_plan.ROUTE_HELD)
    model = step.model
    name = claude_plan.backend_name(account)

    def require_route() -> None:
        active = settings.llm.tiers.get(tier)
        if (active is None or (active.backend, active.model) != (name, model)
                or settings.llm.backends.get(name) is not backend
                or backend.claude_account() != account or seal.seal_of(covered) is None
                or (approval is not None and not confirmed)
                or not providers.plan_step_assigned(settings, tier, confirmed=confirmed)):
            raise OnlineSendHeld(claude_plan.ROUTE_HELD, claude_plan.ROUTE_HELD)
        if not claude_plan.connected(account):
            raise OnlineSendHeld(claude_plan.SIGN_IN, claude_plan.SIGN_IN)
        if claude_plan.plan_hold(account):
            raise ClaudePlanLimit(claude_plan.PROVIDER, sent=False)

    require_route()
    submitted = False
    async with contextlib.AsyncExitStack() as stack:
        async def before_send() -> None:
            nonlocal submitted
            if submitted:
                raise claude_cli.ClaudeFailed()
            await stack.enter_async_context(seal.marked(covered))
            await _approval_at_door(covered, approval=approval, online=not confirmed,
                                    settings=settings, what=CLAUDE_DESTINATION)
            require_route()
            if not consent.plan_route_current(settings, tier, name, model):
                raise OnlineSendHeld(claude_plan.ROUTE_HELD, claude_plan.ROUTE_HELD)
            seal.last_look(covered)
            submitted = True

        try:
            result = await claude_cli.complete(
                account, model, covered, schema, timeout_s, before_send,
            )
        except claude_cli.ClaudeUnavailable:
            if submitted:
                raise claude_cli.ClaudeFailed() from None
            raise OnlineSendHeld(claude_plan.SIGN_IN, claude_plan.SIGN_IN) from None
        except claude_cli.ClaudeLimit:
            claude_plan.mark_limit(account)
            raise ClaudePlanLimit(claude_plan.PROVIDER, sent=submitted) from None
        except claude_cli.ClaudeTemporaryError as exc:
            # A complete refusal before output answered the request. Close the send
            # mark normally before handing it to the queue's bounded retry policy.
            if not submitted:
                raise OnlineSendHeld(claude_plan.ROUTE_HELD, claude_plan.ROUTE_HELD) from None
            refusal = exc
        else:
            if not submitted:
                raise OnlineSendHeld(claude_plan.ROUTE_HELD, claude_plan.ROUTE_HELD)
            return result
    raise refusal


async def send(
    client: httpx.AsyncClient,
    url: str,
    *,
    purpose: str | None = None,
    method: str = "POST",
    json: Any = UNSET,
    form: Any = UNSET,
    headers: dict[str, str] | Any = UNSET,
    request_timeout: float | httpx.Timeout | None | Any = UNSET,
    settings: Settings | None = None,
    online: bool = False,
    what: str = "",
    covered: list[dict] | None = None,
    approval: Any = None,
    backend: Any = None,
    plan_tier: str | None = None,
) -> httpx.Response:
    """Make one request (POST or GET) on `client`. `online` is true only for an inference
    request to an external backend that the operator did not confirm as a Tier 3 escalation:
    the stored state is read first, and a held request raises `client.OnlineSendHeld` with
    nothing sent. `what` names the backend and tier in the refusal ("backend 'x' for tier 'y'").
    `json`, `headers` and `request_timeout` (the request's httpx timeout) are passed through
    unchanged, and one that is not given is not passed. Only the fixed ChatGPT OAuth endpoints
    accept a form, through a direct connection and with redirects disabled.

    `covered` is given for an inference request to an external backend (online, or a confirmed
    deeper read with its `approval`): the messages the body was built from. When they carry a
    seal (kestrel/llm/seal.py, #230 step 7) it must cover them for a send that leaves the
    machine, or `seal.SealRefused` is raised with nothing sent. That is asked before the
    stored online state. The plan's privacy decision is read again after both, as the last
    step before the request, with nothing awaited in between (`seal.last_look`). The leased
    task is marked as sending around all of it (`seal.marked`)."""
    _local_only(check_purpose(purpose, online=online), url)
    if (getattr(backend, "provider", None) == "claude-code"
            or getattr(backend, "engine", None) == "claude-code"):
        raise NoPurpose(CLAUDE_NATIVE_ONLY)
    _straight(client, url, headers)
    if method not in ("POST", "GET"):
        raise NoPurpose(f"the doorway makes POST and GET requests, not {method!r}")
    auth_endpoint = url in _CHATGPT_FORM_URLS or url == CHATGPT_JWKS_URL
    if auth_endpoint or form is not UNSET:
        form_allowed = url in _CHATGPT_FORM_URLS and method == "POST" and form is not UNSET
        jwks_allowed = url == CHATGPT_JWKS_URL and method == "GET" and form is UNSET
        if purpose != "key_check" or json is not UNSET or not (form_allowed or jwks_allowed):
            raise NoPurpose(CHATGPT_AUTH_REFUSED)
        if _sets_host(headers) or not _sends_direct(client, httpx.URL(url)):
            raise NotLocal(CHATGPT_DIRECT_ONLY)
    if covered is not None:
        if purpose != "inference":
            raise NoPurpose(f"only an inference request carries sealed messages, not {purpose!r}; "
                            "nothing was sent")
    from kestrel.llm import seal as _seal

    async with _seal.marked(covered):
        await _approval_at_door(covered, approval=approval, online=online,
                                settings=settings, what=what)
        if backend is not None:
            # The backend this request is for (issue 321). A service of the person's own is asked
            # of the private store before every request, so one made after a remove or an edit is
            # not sent.
            from kestrel.llm import consent as _consent
            from kestrel.llm.client import OnlineSendHeld

            # A read with the saved key needs the acceptance, as an unconfirmed send does; a key
            # check (Test, Connect) comes before it and needs only the saved address.
            refused = _consent.own_service_refusal(
                backend, what, confirmed=not online and purpose != "provider_read")
            if refused is not None:
                raise OnlineSendHeld(refused)
        from kestrel.llm import opencode_go

        go = (getattr(backend, "provider", None) == opencode_go.PROVIDER
              or getattr(backend, "api_key_env", None) == opencode_go.KEY_ENV)
        if go and backend is not None:
            from kestrel.llm.client import OnlineSendHeld

            read = (purpose in ("key_check", "provider_read") and method == "GET"
                    and json is UNSET and url in (opencode_go.USAGE, opencode_go.MODELS))
            chat = (purpose == "inference" and method == "POST" and covered is not None
                    and url == opencode_go.CHAT and (online or approval is not None))
            if (not backend.valid_go_backend() or not (read or chat)
                    or _sets_host(headers) or not _sends_direct(client, httpx.URL(url))):
                raise OnlineSendHeld(opencode_go.HELD, opencode_go.HELD)
            if chat:
                from kestrel.llm.client import _resolve_api_key

                if (not settings or not plan_tier or not isinstance(json, dict)
                        or not isinstance(json.get("model"), str)
                        or not isinstance(headers, dict)
                        or headers.get("Authorization") != f"Bearer {_resolve_api_key(backend)}"
                        or not _consent.plan_route_current(
                            settings, plan_tier, opencode_go.PROVIDER, json["model"],
                        )):
                    raise OnlineSendHeld(opencode_go.HELD, opencode_go.HELD)
        plan = getattr(backend, "provider", None) == "chatgpt"
        if plan and backend is not None:
            # Check the fixed wire contract again after every await. Only the account
            # bound to this backend may supply a bearer credential for this request.
            from kestrel.config import CHATGPT_PLAN_URL
            from kestrel.llm import chatgpt_plan
            from kestrel.llm.client import ChatGPTPlanLimit, OnlineSendHeld

            account_id = backend.plan_account()
            catalog = (purpose == "key_check" and method == "GET" and json is UNSET
                       and url == f"{CHATGPT_PLAN_URL}/models")
            # The same seal and stored reservation checks above cover a one-off
            # deeper read. Its approval is never a substitute for ordinary consent.
            inference = (purpose == "inference" and method == "POST"
                         and _seal.seal_of(covered) is not None
                         and ((online and approval is None) or
                              (not online and _consent.escalation_confirmed(approval)))
                         and url == f"{CHATGPT_PLAN_URL}/responses")
            if (not account_id or not (catalog or inference) or _sets_host(headers)
                    or not _sends_direct(client, httpx.URL(url))):
                raise OnlineSendHeld(chatgpt_plan.ROUTE_HELD, chatgpt_plan.ROUTE_HELD)
            if inference and chatgpt_plan.plan_hold(account_id):
                raise ChatGPTPlanLimit("chatgpt", sent=False)
            if inference and (
                not settings or not plan_tier or not isinstance(json, dict)
                or not isinstance(json.get("model"), str)
                or not _consent.plan_route_current(
                    settings, plan_tier, chatgpt_plan.backend_name(account_id), json["model"],
                )
            ):
                raise OnlineSendHeld(chatgpt_plan.ROUTE_HELD, chatgpt_plan.ROUTE_HELD)
        kw = _kwargs(json, headers, request_timeout)
        if form is not UNSET:
            kw["data"] = form
        reject_redirect = (
            auth_endpoint or plan or go or local_address(url) or local_address(_where(client, url))
        )
        if covered is not None:
            # The last step before handing the request to the HTTP client, after every check that
            # waits: is the plan's privacy decision still the stored one? A change made after this,
            # even while the client is still connecting, applies from the next request (#295).
            _seal.last_look(covered)
        if method == "GET":
            return _answered(await client.get(url, **kw), reject_redirect)
        return _answered(await client.post(url, **kw), reject_redirect)


def stream(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    purpose: str | None = None,
    json: Any = UNSET,
    timeout: float | httpx.Timeout | None | Any = UNSET,
) -> Any:
    """`client.stream(method, url, ...)` (an async context manager) for a streamed request to
    the model server: the local engine's pull and create. No stored state is read."""
    if check_purpose(purpose) == "inference":
        raise NoPurpose("a streamed request is never an inference request")
    _local_only(purpose, url)
    _straight(client, url)
    local = local_address(url) or local_address(_where(client, url))
    return _checked_stream(client.stream(method, url, **_kwargs(json, UNSET, timeout)), local)


def send_sync(
    method: str,
    url: str,
    *,
    purpose: str | None = None,
    json: Any = UNSET,
    headers: dict[str, str] | Any = UNSET,
    timeout: float | httpx.Timeout | None | Any = UNSET,
) -> httpx.Response:
    """One blocking request through httpx's one-shot functions (looked up on the module at call
    time, so a patch of httpx.get or httpx.post reaches it): the sync client of the local engine
    (doctor, bench, CLI, setup). No stored state is read."""
    if check_purpose(purpose) == "inference":
        raise NoPurpose("a blocking request is never an online inference request")
    _local_only(purpose, url)
    kw = _kwargs(json, headers, timeout)
    if local_address(url):
        _absolute(url)
        if _sets_host(headers):
            raise NotLocal(NOT_SENT_PROXY)
        kw["trust_env"] = False  # straight to this computer or the network, never a proxy
        kw["follow_redirects"] = False  # httpx's default, named so a later default cannot move it
    if method == "GET":
        return _answered(httpx.get(url, **kw), local_address(url))
    if method == "POST":
        return _answered(httpx.post(url, **kw), local_address(url))
    raise NoPurpose(f"the doorway makes POST and GET requests, not {method!r}")

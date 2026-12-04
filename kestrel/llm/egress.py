"""The doorway (#230 step 5, D-ARCH-13, D-ARCH-14): every request Kestrel makes to a model
server or a model provider leaves through `send`, `stream` or `send_sync`, each naming why it is
made, and `send` is the one place that asks the stored consent state immediately before a model
request to an online provider.

The purpose is one of `PURPOSES`:
- inference: a model request (`LLMClient.complete` and `embed`). When it goes to an online
  provider the operator did not confirm as a Tier 3 escalation, the stored state is read first
  and a held request raises `client.OnlineSendHeld` with nothing sent (D-PRIV-798 round 2).
- provider_read: a read of the provider's own data with the saved key (the model list, the
  balance, the Online models Test). The caller has already asked the rule; nothing is read here.
- key_check: a Test or Connect key check; the request carries only the key (D-PRIV-820).
- local: the model server on this computer or the local network (Ollama, a LAN server).

A missing or unknown purpose raises `NoPurpose` before any request is built, so a caller that
forgets to say why fails closed. Only the stored-state read differs by purpose, exactly as
before this step: nothing on the wire depends on it.

tests/test_llm_egress_230.py fails when a module in kestrel/llm, or one of the moved request
sites, makes a request outside the doorway, or names another purpose than the one recorded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from kestrel.config import Settings

PURPOSES: tuple[str, ...] = ("inference", "provider_read", "key_check", "local")


class NoPurpose(Exception):  # noqa: N818 - the name says what is missing
    """A request was asked for without one of `PURPOSES`; nothing was sent. Deliberately not a
    ValueError or an httpx error, so no caller's failure handling reads it as a provider's
    answer."""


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


async def send(
    client: httpx.AsyncClient,
    url: str,
    *,
    purpose: str | None = None,
    method: str = "POST",
    json: Any = UNSET,
    headers: dict[str, str] | Any = UNSET,
    request_timeout: float | httpx.Timeout | None | Any = UNSET,
    settings: Settings | None = None,
    online: bool = False,
    what: str = "",
    covered: list[dict] | None = None,
    approval: Any = None,
) -> httpx.Response:
    """Make one request (POST or GET) on `client`. `online` is true only for an inference
    request to an external backend that the operator did not confirm as a Tier 3 escalation:
    the stored state is read first, and a held request raises `client.OnlineSendHeld` with
    nothing sent. `what` names the backend and tier in the refusal ("backend 'x' for tier 'y'").
    `json`, `headers` and `request_timeout` (the request's httpx timeout) are passed through
    unchanged, and one that is not given is not passed.

    `covered` is given for an inference request to an external backend (online, or a confirmed
    deeper read with its `approval`): the messages the body was built from. When they carry a
    seal (kestrel/llm/seal.py, #230 step 7) it must cover them for a send that leaves the
    machine, or `seal.SealRefused` is raised with nothing sent. Asked before the stored state,
    which stays the last question before the request."""
    check_purpose(purpose, online=online)
    if method not in ("POST", "GET"):
        raise NoPurpose(f"the doorway makes POST and GET requests, not {method!r}")
    if covered is not None:
        if purpose != "inference":
            raise NoPurpose(f"only an inference request carries sealed messages, not {purpose!r}; "
                            "nothing was sent")
        from kestrel.llm import seal as _seal

        await _seal.check_at_the_door(covered, approval=approval)
    if online:
        # Looked up on the module at call time, so a patch of consent.<name> reaches it.
        from kestrel.llm import consent as _consent
        from kestrel.llm.client import OnlineSendHeld

        held = await _consent.inference_now(settings)  # type: ignore[arg-type]
        if not held.allowed:
            raise OnlineSendHeld(
                f"{what} is external and online models are not in use now ({held.sentence}); "
                "nothing was sent",
                _consent.SWITCHED_OFF_REFUSAL if held.reason in _consent.OFF_REASONS else None,
                _consent.REPAIR_OFF_REFUSAL if held.reason in _consent.OFF_REASONS else None,
            )
    kw = _kwargs(json, headers, request_timeout)
    if method == "GET":
        return await client.get(url, **kw)
    return await client.post(url, **kw)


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
    return client.stream(method, url, **_kwargs(json, UNSET, timeout))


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
    kw = _kwargs(json, headers, timeout)
    if method == "GET":
        return httpx.get(url, **kw)
    if method == "POST":
        return httpx.post(url, **kw)
    raise NoPurpose(f"the doorway makes POST and GET requests, not {method!r}")

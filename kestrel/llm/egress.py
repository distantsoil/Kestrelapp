"""The doorway under the model client (#230 step 5a, D-ARCH-13): every model request
`LLMClient` makes leaves through `send`, and `send` is the one place that asks the stored consent
state immediately before a request to an online provider.

`LLMClient.complete` keeps its early refusal (judged on the client's own settings, before any
body is built), so a held send builds nothing; `send` then asks the stored state once more for
the request itself, because a repair or a retry on the same client can be made after the person
chose On this computer or switched online off (D-PRIV-798 round 2). A request to this computer,
or one the operator confirmed as a Tier 3 escalation, reads no state here, as before.

tests/test_llm_egress_230.py fails when any module in kestrel/llm posts without going through
`send`, outside the listed local-engine calls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

    from kestrel.config import Settings


async def send(
    client: httpx.AsyncClient,
    url: str,
    *,
    json: Any,
    headers: dict[str, str],
    request_timeout: float | None,
    settings: Settings,
    online: bool,
    what: str,
) -> httpx.Response:
    """POST one model request. `online` is true for a request to an external backend that the
    operator did not confirm as a Tier 3 escalation: the stored state is read first, and a held
    request raises `client.OnlineSendHeld` with nothing sent. `what` names the backend and tier
    in the refusal ("backend 'x' for tier 'y'"). `request_timeout` is the request's httpx
    timeout, passed through unchanged."""
    if online:
        # Looked up on the module at call time, so a patch of consent.<name> reaches it.
        from kestrel.llm import consent as _consent
        from kestrel.llm.client import OnlineSendHeld

        held = await _consent.inference_now(settings)
        if not held.allowed:
            raise OnlineSendHeld(
                f"{what} is external and online models are not in use now ({held.sentence}); "
                "nothing was sent",
                _consent.SWITCHED_OFF_REFUSAL if held.reason in _consent.OFF_REASONS else None,
                _consent.REPAIR_OFF_REFUSAL if held.reason in _consent.OFF_REASONS else None,
            )
    return await client.post(url, json=json, headers=headers, timeout=request_timeout)

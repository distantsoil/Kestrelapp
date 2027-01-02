"""Account binding, catalog normalization and buffered Responses events for a ChatGPT plan."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from contextlib import suppress
from typing import TypeGuard

import httpx

from kestrel.config import CHATGPT_ACCOUNT_ID, CHATGPT_PLAN_URL, BackendConfig
from kestrel.llm import credit

BACKEND_PREFIX = "chatgpt_"
SIGN_IN = "Connect the selected ChatGPT account again before using its plan."
ROUTE_HELD = "Choose a ChatGPT plan model under Models."
CATALOG_ACTION = "Use the ChatGPT connection controls in Models to check its model list."
CATALOG_ERROR = "The ChatGPT plan model list could not be read. Try again from Models."
REPLY_ERROR = "The ChatGPT plan did not return a completed response."
INCOMPLETE = "The ChatGPT plan returned an incomplete response."
REFUSED = "The ChatGPT plan declined this request."
UNAVAILABLE = "The ChatGPT plan is temporarily unavailable."
PERMISSION = "The ChatGPT connection has insufficient permission."

# The plan preview requires streaming and does not accept a server-side output-token cap.
# The existing egress door buffers the response before parsing it. Bound the request time and
# the amount that the catalog and event parsers will process independently.
INFERENCE_TIMEOUT = 180.0
CATALOG_TIMEOUT = 30.0
_REPLY_BYTES = 8 * 1024 * 1024
_CATALOG_BYTES = 2 * 1024 * 1024
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+/-]{0,127}")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,16384}={0,2}")
_USAGE_LIMIT = "subscription_sharing_usage_limit_exceeded"
_INVALID_USER = "subscription_sharing_invalid_user"
_UNAVAILABLE_CODES = frozenset({
    "subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
})
_BEFORE_OUTPUT = frozenset({"response.created", "response.queued", "response.in_progress"})
_ERROR_MESSAGES = {
    "subscription_sharing_user_not_eligible": "This account cannot use its ChatGPT plan here.",
    "subscription_sharing_unsupported_capability": "The ChatGPT plan rejected a request option.",
    "subscription_sharing_route_not_supported": "The ChatGPT plan does not support this request.",
    "chatpass_v2_scope_not_authorized": PERMISSION,
    "chatpass_v2_invalid_authorization_context": PERMISSION,
}


class PlanResponseError(RuntimeError):
    """An unusable reply. Its fixed words never include response or credential values."""


class PlanLimitError(PlanResponseError):
    """The provider explicitly identified a limit on this app's use of the plan."""


class PlanAuthenticationError(PlanResponseError):
    """The provider answered and rejected this account credential."""

    def __init__(self) -> None:
        super().__init__(SIGN_IN)


class PlanTemporaryError(PlanResponseError):
    """The provider explicitly reported unavailability before generating an answer."""

    def __init__(self, status: int) -> None:
        super().__init__(UNAVAILABLE)
        self.status = status


def valid_model(model: object) -> TypeGuard[str]:
    return isinstance(model, str) and _SLUG.fullmatch(model) is not None


def backend_name(account_id: str) -> str:
    if not isinstance(account_id, str) or not CHATGPT_ACCOUNT_ID.fullmatch(account_id):
        from kestrel.llm.chatgpt_auth import PlanError

        raise PlanError(SIGN_IN)
    return BACKEND_PREFIX + account_id


def backend(account_id: str) -> BackendConfig:
    backend_name(account_id)  # validate before handing input to settings
    return BackendConfig(
        base_url=CHATGPT_PLAN_URL, provider="chatgpt", protocol="responses", external=True,
        chatgpt_account_id=account_id, thinking_control="none",
    )


def connected(account_id: str) -> bool:
    from kestrel.llm import chatgpt_auth

    return chatgpt_auth.connected(account_id)


def plan_hold(account_id: str, *, read_only: bool = False) -> bool:
    held = credit.held_provider(backend_name(account_id), account_id, read_only=read_only)
    return held == "chatgpt"


async def request_headers(account_id: str | None, *, accept: str) -> dict[str, str]:
    from kestrel.llm import chatgpt_auth

    if account_id is None or not connected(account_id):
        raise chatgpt_auth.PlanError(SIGN_IN)
    try:
        token = await chatgpt_auth.access_token(account_id)
    except chatgpt_auth.PlanError:
        raise chatgpt_auth.PlanError(SIGN_IN) from None
    if not isinstance(token, str) or not _BEARER.fullmatch(token):
        raise chatgpt_auth.PlanError(SIGN_IN)
    return {"Authorization": f"Bearer {token}", "Accept": accept}


async def forget_rejected_access(account_id: str, authorization: str) -> None:
    from kestrel.llm.chatgpt_auth import PlanError, invalidate_access

    # The response still requires reconnect if the local record cannot be replaced.
    with suppress(PlanError):
        await invalidate_access(account_id, authorization)


def bounded_timeout(timeout: float, maximum: float) -> float:
    return min(timeout, maximum) if math.isfinite(timeout) and timeout > 0 else maximum


async def list_models(account_id: str) -> dict[str, str]:
    """Read the selected account's catalog for an explicit Models action, in server order."""
    from kestrel.llm import providers

    models = await providers.list_models(backend(account_id), purpose="key_check")
    return {model.id: model.name for model in models}


def catalog(response: httpx.Response) -> dict[str, str]:
    if not response.is_success:
        # Direct admission and an unverified subscriber context both block
        # discovery. Neither proves revocation. Never inspect diagnostic prose.
        body = _json_object(response.content) if len(response.content) <= _CATALOG_BYTES else {}
        error = body.get("error")
        if response.status_code == 401 and (
            ("detail" in body and "error" not in body)
            or (isinstance(error, dict) and error.get("code") == _INVALID_USER)
        ):
            raise PlanResponseError(PERMISSION)
        _raise_reply_error(error, response.status_code)
    if len(response.content) > _CATALOG_BYTES:
        raise PlanResponseError(CATALOG_ERROR)
    data = _json_object(response.content)
    if not isinstance(data.get("models"), list):
        raise PlanResponseError(CATALOG_ERROR)
    models: dict[str, str] = {}
    for entry in data["models"]:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue
        slug, label = entry.get("slug"), entry.get("display_name")
        if valid_model(slug):
            models.setdefault(slug, label if isinstance(label, str) and _LABEL.fullmatch(label)
                              else slug)
    return models


def _json_object(payload: str | bytes) -> dict:
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _http_error(response: httpx.Response) -> object:
    if len(response.content) > _CATALOG_BYTES:
        return None
    return _json_object(response.content).get("error")


def _raise_reply_error(error: object, status: int | None = None, *,
                       output_may_have_started: bool = False) -> None:
    code = error.get("code") if isinstance(error, dict) else None
    if status == 401 or code == _INVALID_USER:
        raise PlanAuthenticationError()
    if isinstance(code, str):
        if code == _USAGE_LIMIT:
            raise PlanLimitError("The ChatGPT plan usage limit for this connection was reached.")
        if code in _UNAVAILABLE_CODES:
            if not output_may_have_started:
                raise PlanTemporaryError(503)
            raise PlanResponseError(UNAVAILABLE)
        if code in _ERROR_MESSAGES:
            raise PlanResponseError(_ERROR_MESSAGES[code])
    if status == 403:
        raise PlanResponseError(PERMISSION)
    if status in (429, 503):
        raise PlanTemporaryError(status)
    if status is not None and status >= 500:
        raise PlanResponseError(UNAVAILABLE)
    raise PlanResponseError(REPLY_ERROR)


def _events(raw: bytes) -> Iterator[dict]:
    try:
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError:
        raise PlanResponseError(REPLY_ERROR) from None
    # A blank line finishes each SSE event. An unterminated event at EOF cannot complete a reply.
    for event in lines.split("\n\n")[:-1]:
        fields = [line.partition(":") for line in event.split("\n")]
        payload = "\n".join(
            value.removeprefix(" ") for field, _, value in fields if field == "data"
        )
        if not payload or payload == "[DONE]":
            continue
        data = _json_object(payload)
        kind = data.get("type")
        if not isinstance(kind, str) or any(
            value.removeprefix(" ") != kind for field, _, value in fields if field == "event"
        ):
            raise PlanResponseError(REPLY_ERROR)
        yield data


def _completed_text(result: dict) -> str:
    output = result.get("output")
    if result.get("status") != "completed" or not isinstance(output, list):
        raise PlanResponseError(REPLY_ERROR)
    text: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            raise PlanResponseError(REPLY_ERROR)
        if item.get("type") == "reasoning":
            continue
        parts = item.get("content")
        if item.get("type") != "message" or not isinstance(parts, list):
            raise PlanResponseError(REPLY_ERROR)
        for part in parts:
            if not isinstance(part, dict):
                raise PlanResponseError(REPLY_ERROR)
            if part.get("type") == "refusal":
                raise PlanResponseError(REFUSED)
            if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                raise PlanResponseError(REPLY_ERROR)
            text.append(part["text"])
    if not any(text):
        raise PlanResponseError(REPLY_ERROR)
    return "".join(text)


def _tokens(usage: object, name: str) -> int:
    value = usage.get(name) if isinstance(usage, dict) else None
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else 0


def completed(response: httpx.Response) -> tuple[str, int, int]:
    if not response.is_success:
        _raise_reply_error(_http_error(response), response.status_code)
    media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "text/event-stream" or len(response.content) > _REPLY_BYTES:
        raise PlanResponseError(REPLY_ERROR)
    refused = False
    output_may_have_started = False
    for event in _events(response.content):
        kind = event["type"]
        result = event.get("response")
        if isinstance(result, dict) and (
            result.get("output", []) != [] or result.get("output_text")
        ):
            output_may_have_started = True
        if kind == "response.failed":
            _raise_reply_error(result.get("error") if isinstance(result, dict) else None,
                               output_may_have_started=output_may_have_started)
        if kind == "error":
            _raise_reply_error(event.get("error", event),
                               output_may_have_started=output_may_have_started)
        if kind == "response.incomplete":
            raise PlanResponseError(INCOMPLETE)
        if kind in ("response.refusal.delta", "response.refusal.done"):
            refused = True
        if kind == "response.completed":
            if refused:
                raise PlanResponseError(REFUSED)
            if not isinstance(result, dict):
                raise PlanResponseError(REPLY_ERROR)
            usage = result.get("usage")
            return (
                _completed_text(result), _tokens(usage, "input_tokens"),
                _tokens(usage, "output_tokens"),
            )
        # Only documented lifecycle events are known to precede model output. A completed
        # failure after output or an unfamiliar event must not trigger a second generation.
        output_may_have_started |= kind not in _BEFORE_OUTPUT
    raise PlanResponseError(REPLY_ERROR)

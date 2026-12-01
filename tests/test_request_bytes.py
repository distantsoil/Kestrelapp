"""Issue #230, step 1: the bytes of a model request, frozen.

INVARIANT (what the later refactor steps must keep): for one fixed prompt on each protocol the
model client speaks, the request it makes (method, address, headers with the key replaced, and
the body) is byte for byte what `tests/contracts/request_bytes.json` records. Moving the send
behind one doorway must not change a single byte a provider receives.

The client is the real `LLMClient.complete`; its pooled client is handed a transport that keeps
the request and answers with an invented reply, so nothing reaches the network. Headers httpx
itself adds with its own default values (the library's User-Agent, Accept, Accept-Encoding,
Connection) are left out: they belong to the library version, not to Kestrel.

To rewrite the golden file after an intended, owner-approved change to a request only:
    KESTREL_WRITE_REQUEST_BYTES=1 uv run --extra dev pytest tests/test_request_bytes.py -p no:xdist

All names and keys are invented.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from kestrel.config import HostedMode, HostedModelCaps, load_settings

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

GOLDEN = Path(__file__).parent / "contracts" / "request_bytes.json"
WRITE = os.environ.get("KESTREL_WRITE_REQUEST_BYTES") == "1"

KEY = "sk-invented-request-bytes-key-0000000000"
MODEL = "vendor/invented-bytes-model"
MESSAGES = [
    {"role": "system", "content": "You answer with one JSON object. Invented instructions."},
    {"role": "user", "content": "An invented question about an invented role, line one.\n"
     "Line two, with a quote \" and a non-ASCII letter é."},
]
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "score": {"type": "integer"}},
    "required": ["answer", "score"],
}

# protocol case -> (backend, backend changes, reasoning hint, model caps)
CASES: dict[str, tuple[str, dict, str | None, HostedModelCaps | None]] = {
    "chat_completions_openai": ("openai", {}, None, None),
    "responses_openmodel": ("openmodel", {"protocol": "responses"}, None, None),
    "messages_anthropic": ("anthropic", {}, None, None),
    "messages_openmodel": ("openmodel", {}, None, None),
    "openrouter_plain": ("frontier", {}, None, None),
    "openrouter_reasoning_off": ("frontier", {}, "none", HostedModelCaps(
        json_mode="schema", context_length=200000,
        params=["response_format", "structured_outputs", "reasoning"],
        reasoning_mandatory=False)),
}

REPLY = {
    "id": "invented", "model": MODEL,
    # chat completions
    "choices": [{"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": '{"answer": "a", "score": 1}'}}],
    # messages
    "content": [{"type": "text", "text": '{"answer": "a", "score": 1}'}],
    "stop_reason": "end_turn",
    # responses
    "output": [{"type": "message", "content": [
        {"type": "output_text", "text": '{"answer": "a", "score": 1}'}]}],
    "status": "completed",
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "input_tokens": 1, "output_tokens": 1},
}


def _settings(backend: str, changes: dict, caps: HostedModelCaps | None):
    settings = load_settings()
    b = settings.llm.backends[backend].model_copy(update={"api_key": KEY, **changes})
    settings.llm.backends[backend] = b
    tier = settings.llm.tiers["tier2"].model_copy(update={"backend": backend, "model": MODEL})
    settings.llm.tiers["tier2"] = tier
    settings.llm.hosted_mode = HostedMode(
        enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms())
    if caps is not None:
        settings.llm.hosted_model_caps[MODEL] = caps
    return settings


def _library_defaults() -> dict[str, str]:
    return {k.lower(): v for k, v in httpx.AsyncClient().headers.items()}


def _capture(case: str) -> dict:
    from kestrel.llm.client import LLMClient

    backend, changes, hint, caps = CASES[case]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=REPLY)

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = LLMClient(_settings(backend, changes, caps), http=http)
            await client.complete(tier="tier2", messages=MESSAGES, schema=SCHEMA,
                                  temperature=0.0, max_tokens=300, schema_name="bytes_v1",
                                  **({"reasoning_hint": hint} if hint else {}))

    asyncio.run(go())
    assert len(seen) == 1, (case, [str(r.url) for r in seen])
    req = seen[0]
    defaults = _library_defaults()
    headers = {
        k.lower(): v.replace(KEY, "<KEY>") for k, v in req.headers.items()
        if defaults.get(k.lower()) != v
    }
    return {
        "method": req.method,
        "url": str(req.url),
        "headers": dict(sorted(headers.items())),
        "body": req.content.decode("utf-8").replace(KEY, "<KEY>"),
    }


def _golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}


@pytest.mark.parametrize("case", list(CASES))
def test_the_request_is_byte_for_byte_the_recorded_one(case):
    observed = _capture(case)
    assert KEY not in json.dumps(observed)
    if WRITE:
        data = _golden()
        data[case] = observed
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    recorded = _golden().get(case)
    assert recorded is not None, f"no recorded request for {case}"
    assert observed["body"].encode("utf-8") == recorded["body"].encode("utf-8"), case
    assert observed == recorded, case


def test_the_record_has_exactly_the_named_protocols():
    assert sorted(_golden()) == sorted(CASES)

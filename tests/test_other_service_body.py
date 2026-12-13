"""The Other service is sent no thinking-control parameter (D-LLM-991).

Invariant: like the four shipped online backends (thinking_control none), a request to the Other
service carries neither `reasoning_effort` nor `chat_template_kwargs`: whether a service accepts
either is not verified here, and one that rejects an unknown value would decline every call.
"""
from __future__ import annotations

from kestrel.llm.client import build_request_body
from kestrel.services.other_service import Connection

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}


def _body() -> dict:
    backend = Connection(base_url="https://api.invented-service.example/v1", api_key="k").backend()
    return build_request_body(
        model="some-model", messages=[{"role": "user", "content": "hi"}], backend=backend,
        temperature=0.0, max_tokens=300, schema=SCHEMA,
    )


def test_the_other_service_backend_sends_no_thinking_control():
    backend = Connection(base_url="https://api.invented-service.example/v1").backend()
    assert backend.thinking_control == "none"


def test_the_other_service_request_body_is_exactly_this():
    body = _body()
    assert body == {
        "model": "some-model",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.0,
        "max_tokens": 300,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "response", "schema": SCHEMA},
        },
    }

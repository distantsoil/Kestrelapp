"""The consulting quick screen v3 holds `signals` to five in the schema the model is sent.

On the real local model triage_consulting/v3 looped on `signals` (one value thirty times, to the
token cap) and the reply was refused; employment's P1Triage already says maxItems 5. v2 stays as it
was. respx-mocked: nothing reaches a live endpoint."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import respx
from httpx import Response

from kestrel.config import get_settings
from kestrel.llm.client import LLMClient, json_schema_for
from kestrel.llm.guard import run_prompt
from kestrel.llm.prompts import load_prompt

_URL = "http://127.0.0.1:11434/v1/chat/completions"
_MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "triage this"}]
_SIGNALS = ["size_fit", "sector_fit", "rate_ok", "window_open", "buyer_identifiable",
            "procurement_heavy", "multi_signal_org"]


def _chat(signals: list[str]) -> Response:
    reply = {"verdict": "keep", "confidence": 0.8, "reason": "plausible", "signals": signals}
    return Response(200, json={
        "choices": [{"message": {"content": json.dumps(reply)}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 7},
    })


def _sent_schema(route) -> dict:
    body = json.loads(route.calls[0].request.content)
    return body["response_format"]["json_schema"]["schema"]


async def _run(version: str, signals: list[str]):
    spec = load_prompt(version)
    with respx.mock:
        route = respx.post(_URL).mock(return_value=_chat(signals))
        res = await run_prompt(LLMClient(get_settings()), spec, list(_MSGS))
        return res, _sent_schema(route)


async def test_the_schema_sent_for_consulting_v3_caps_signals_at_five():
    res, sent = await _run("triage_consulting/v3", ["size_fit"])
    assert res.ok
    assert sent["properties"]["signals"]["maxItems"] == 5
    assert sent["properties"]["signals"]["items"]["enum"]


def test_the_model_class_of_consulting_v3_declares_the_cap():
    sig = json_schema_for(load_prompt("triage_consulting/v3").model_cls)["properties"]["signals"]
    assert sig["maxItems"] == 5


async def test_a_looping_consulting_v3_reply_is_deduped_then_capped_not_refused():
    res, _ = await _run("triage_consulting/v3", ["size_fit"] * 30)
    assert res.ok and res.value.signals == ["size_fit"]
    res, _ = await _run("triage_consulting/v3", _SIGNALS)
    assert res.ok and res.value.signals == _SIGNALS[:5]


async def test_consulting_v2_is_unchanged_with_no_cap_in_its_schema():
    res, sent = await _run("triage_consulting/v2", _SIGNALS)
    assert "maxItems" not in sent["properties"]["signals"]
    assert res.ok and res.value.signals == _SIGNALS
    assert load_prompt("triage_consulting/v1").model_cls is load_prompt(
        "triage_consulting/v2").model_cls


def test_the_soak_and_the_app_both_screen_consulting_with_v3():
    scripts = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import soak_pay

    from kestrel.pipeline import tier1

    assert tier1._VERSION["consulting"] == soak_pay.VERSIONS["consulting"][0]
    assert tier1._VERSION["consulting"] == "triage_consulting/v3"

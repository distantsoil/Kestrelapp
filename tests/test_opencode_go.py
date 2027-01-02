"""OpenCode Go protocol fixtures. All keys, workspaces and replies are synthetic."""

from __future__ import annotations

import pytest

from kestrel.services.diagnostics import mask_tokens

KEY = "oc_sk_inventedKestrelSecret123"
MODEL = "example-fast"
GO = "https://opencode.ai/inference/go"
USAGE = {"usage": {k: {"status": "ok", "percent": 0} for k in ("rolling", "weekly", "monthly")}}


def _model(name=MODEL):
    return {
        "id": name, "name": "Example", "type": "chat", "limit": {"context": 32768},
        "modalities": {"input": ["text"], "output": ["text"]},
        "go": {"training": False, "zdr": False},
    }


def test_bare_go_key_scrubbed_in_a_diagnostic():
    assert KEY not in mask_tokens("Pasted " + KEY + " during setup")


@pytest.mark.parametrize("patch", [
    {"type": "embedding"}, {"type": "decision"}, {"go": None}, {"go": {"training": False}},
    {"go": {"training": True, "zdr": True}}, {"go": {"training": 0, "zdr": True}},
    {"modalities": {"input": ["image"], "output": ["text"]}}, {"id": "../a"},
])
def test_go_catalog_excludes_training_unknown_and_non_chat_models(patch):
    from kestrel.llm import opencode_go as go

    assert go.eligible(_model())
    assert not go.eligible(_model() | patch)


def test_go_access_requires_a_meter_response_and_never_a_public_list():
    from kestrel.llm import opencode_go as go

    assert go.valid_usage(USAGE)
    assert not go.valid_usage({"data": [_model()]})
    assert not go.valid_usage({"usage": {}})
    assert not go.valid_usage({"usage": {"monthly": {"status": "ok"}}})
    limited = {"usage": USAGE["usage"] | {"rolling": {"status": "rate-limited"}}}
    assert go.valid_usage(limited)  # valid credential even when the user has reached a limit


def test_go_headers_never_embed_user_or_job_data():
    from kestrel.llm import opencode_go as go

    session = go.new_session()
    assert session.startswith("ses_") and session != go.new_session()
    read = go.headers(KEY)
    assert set(read) == {"Authorization", "User-Agent"}
    assert read["User-Agent"].startswith("Kestrel/")
    assert read["Authorization"] == "Bearer " + KEY
    assert go.headers(KEY, session) == {**read, "x-opencode-session": session}
    with pytest.raises(ValueError):
        go.headers(KEY, "invented-role-name")


@pytest.mark.parametrize("key", ["", "oc_sk_", "sk-wrong-provider", "oc_sk_space here"])
def test_go_rejects_incomplete_or_wrong_key_without_echoing_it(key):
    from kestrel.llm import opencode_go as go

    with pytest.raises(ValueError) as exc:
        go.headers(key)
    assert not key or key not in str(exc.value)  # An empty key has no text to check.


@pytest.mark.asyncio
async def test_go_chat_format_through_the_existing_sealed_client():
    """Exercise the shipped backend, including its last privacy check."""
    import json

    import httpx

    from kestrel.config import load_settings
    from kestrel.llm import opencode_go as go
    from kestrel.llm.client import LLMClient
    from tests.approval_helper import approved_call
    from tests.test_byok import _MSGS, _SCHEMA, _settings_with

    calls = []

    def catalog(request):
        assert not request.content and "x-opencode-session" not in request.headers
        return httpx.Response(200, json={"data": [_model()]})

    def chat(request):
        assert request.headers["x-opencode-session"].startswith("ses_")
        assert request.headers["user-agent"].startswith("Kestrel/")
        body = json.loads(request.content)
        assert body["model"] == MODEL and body["response_format"]["type"] == "json_object"
        assert KEY not in request.content.decode()
        return httpx.Response(200, json={"choices": [
            {"message": {"content": '{"x":"ok"}'}, "finish_reason": "stop"},
        ]})

    handlers = {("GET", go.MODELS): catalog, ("POST", GO + "/openai/v1/chat/completions"): chat}

    def respond(request):
        target = request.method, str(request.url)
        calls.append(target)
        assert request.headers["authorization"] == "Bearer " + KEY
        return handlers[target](request)

    backend = load_settings().llm.backends[go.PROVIDER].model_copy(update={"api_key": KEY})
    from tests.test_hosted_mode import _hosted_settings

    settings = _settings_with(go.PROVIDER, backend, MODEL)
    settings.llm.hosted_mode = _hosted_settings().llm.hosted_mode
    # A saved run card also needs a saved destination for the final pre-send check.
    import asyncio

    from kestrel.llm import consent
    from tests.test_hosted_mode import _fresh_app
    from tests.test_models_chatgpt import ACK, _seed

    await asyncio.to_thread(_fresh_app)
    card = {consent.CHOICE_KEY: "both"}
    settings.llm.hosted_mode._run_card = card
    await asyncio.to_thread(_seed, {
        **card,
        **consent.assign_step_rows("frontier", go.PROVIDER, MODEL, online=True),
        consent.ENABLED_KEY: True,
        consent.ACKED_AT_KEY: ACK,
        consent.ACKED_TERMS_KEY: settings.llm.hosted_mode.disclosure_terms(),
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        answer = await LLMClient(settings, http=http).complete(
            tier="frontier", schema=_SCHEMA, **approved_call(_MSGS),
        )
    assert answer.content == '{"x":"ok"}'
    assert calls == list(handlers)


@pytest.mark.parametrize("status,body", [(401, USAGE), (403, USAGE), (200, {"data": [_model()]})])
def test_go_refuses_unverified_membership(monkeypatch, status, body):
    import respx

    from kestrel.llm import opencode_go as go
    from tests.test_hosted_connect import _fresh_app

    monkeypatch.setenv(go.KEY_ENV, KEY)
    client = _fresh_app()
    with respx.mock as router:
        router.get(go.USAGE).respond(status, json=body)
        r = client.post("/settings/hosted/connect", data={
            "provider": go.PROVIDER, "api_key": KEY + "new", "ack": "on",
        })
        assert len(router.calls) == 1
    assert KEY not in r.text and "rejected the key" in r.text


def test_go_onboarding_honors_the_existing_receipt(monkeypatch):
    import respx

    from kestrel.llm import opencode_go as go
    from tests.test_onboarding import HX, _app, _db, _jump, _rows

    monkeypatch.setenv("KESTREL_USE_SYSTEM_KEYS", "")
    client = _app()
    _jump("models", visited=["welcome"])
    r = client.post("/onboarding/models/mode", data={"mode": "hosted"}, headers=HX)
    assert go.NOTICE in r.text and "OpenCode Go" in r.text
    path = "/onboarding/models/connect"
    form = {"provider": go.PROVIDER, "api_key": KEY}
    with respx.mock as router:
        router.get(go.USAGE).respond(json=USAGE)
        router.get(go.MODELS).respond(json={"data": [
            _model("aaa") | {"go": {"training": True, "zdr": False}}, _model(),
        ]})
        client.post(path, data=form, headers=HX)
        assert not router.calls
        r = client.post(path, data=form | {"ack": "on"}, headers=HX)
        assert KEY not in r.text and "Connected to OpenCode Go" in r.text
        rows = _db(lambda s: _rows(s))
        receipt = rows["llm.hosted_mode.acknowledged_at"]
        assert receipt and rows["llm.hosted_tiers.tier1.model"] == MODEL
        r = client.post(path, data={"provider": go.PROVIDER}, headers=HX)
        assert "Connected to OpenCode Go" in r.text
        assert [str(c.request.url) for c in router.calls] == [go.USAGE, go.MODELS] * 2
        assert all(c.request.headers["authorization"] == "Bearer " + KEY for c in router.calls)
        assert _db(lambda s: _rows(s))["llm.hosted_mode.acknowledged_at"] == receipt
        assert "Online approval is current." in r.text
        client.post("/settings/hosted/mode", data={"action": "off"})
        client.post("/settings/hosted/connect", data={"provider": go.PROVIDER})
        assert len(router.calls) == 4
        assert not _db(lambda s: _rows(s))["llm.hosted_mode.enabled"]


@pytest.mark.parametrize("data", [
    [], [_model() | {"go": {"training": True, "zdr": True}}],
    [_model() | {"go": None}], [_model(), _model() | {"go": None}],
])
def test_go_holds_stale_model_before_sending_text(monkeypatch, data):
    import asyncio

    import respx

    from kestrel.llm import opencode_go as go
    from kestrel.llm.client import LLMClient, OnlineSendHeld
    from tests.test_chatgpt_plan import Verdict, _sealed
    from tests.test_hosted_mode import _db_settings, _fresh_app

    monkeypatch.setenv(go.KEY_ENV, KEY)
    client = _fresh_app()
    with respx.mock as router:
        router.get(go.USAGE).respond(json=USAGE)
        listing = router.get(go.MODELS).respond(json={"data": [_model()]})
        r = client.post("/settings/hosted/connect", data={
            "provider": go.PROVIDER, "ack": "on", "switch": "on",
        })
        assert "Connected to OpenCode Go" in r.text
        llm = LLMClient(_db_settings())
        listing.respond(json={"data": data})
        with pytest.raises(OnlineSendHeld):
            asyncio.run(llm.complete(tier="tier1", messages=_sealed(),
                                     schema=Verdict.model_json_schema()))
        assert listing.call_count == 2
        assert all(c.request.method == "GET" and not c.request.content for c in router.calls)


def test_go_key_cannot_move_or_follow_an_http_redirect(monkeypatch):
    import asyncio

    import respx

    from kestrel.config import BackendConfig, load_settings
    from kestrel.llm import opencode_go as go
    from kestrel.llm import providers as prov

    monkeypatch.setenv(go.KEY_ENV, KEY)
    backend = load_settings().llm.backends[go.PROVIDER]
    with pytest.raises(ValueError):
        BackendConfig(base_url="https://example.test", api_key_env=go.KEY_ENV, external=True)
    with respx.mock as router:
        moved = backend.model_copy(update={"base_url": "https://example.test"})
        assert not asyncio.run(prov.verify_key(moved, purpose="key_check")).ok
        assert not router.calls
        router.get(go.USAGE).respond(307, headers={"location": "https://example.test"})
        assert not asyncio.run(prov.verify_key(backend, purpose="key_check")).ok
        assert len(router.calls) == 1


def test_go_score_rechecks_consent_after_catalog(monkeypatch):
    import asyncio

    import httpx
    import respx

    from kestrel.llm import opencode_go as go
    from kestrel.llm.client import LLMClient, OnlineSendHeld
    from tests.test_chatgpt_plan import Verdict, _sealed
    from tests.test_hosted_mode import _db_settings, _fresh_app

    monkeypatch.setenv(go.KEY_ENV, KEY)
    client = _fresh_app()
    with respx.mock as router:
        router.get(go.USAGE).respond(json=USAGE)
        listing = router.get(go.MODELS).respond(json={"data": [_model()]})
        chat = router.post(go.CHAT).respond(json={"choices": [
            {"message": {"content": '{"eligible":true}'}, "finish_reason": "stop"},
        ]})
        client.post("/settings/hosted/connect", data={
            "provider": go.PROVIDER, "ack": "on", "switch": "on",
        })
        llm = LLMClient(_db_settings())

        async def score():
            return await llm.complete(tier="tier1", messages=_sealed(),
                                      schema=Verdict.model_json_schema())

        assert asyncio.run(score()).content == '{"eligible":true}'

        async def pause_during_lookup(request):
            await asyncio.to_thread(client.post, "/settings/hosted/mode", data={"action": "off"})
            return httpx.Response(200, json={"data": [_model()]})

        listing.mock(side_effect=pause_during_lookup)
        with pytest.raises(OnlineSendHeld):
            asyncio.run(score())
        with pytest.raises(OnlineSendHeld):
            asyncio.run(score())
        assert listing.call_count == 3 and chat.call_count == 1


def test_go_key_is_not_sent_to_another_preset_or_saved_under_its_name(monkeypatch):
    import respx

    from kestrel.llm import providers as prov
    from kestrel.services import setup_state
    from tests.test_hosted_mode import _fresh_app

    monkeypatch.setattr(setup_state, "probe_ollama", lambda settings, fresh=False: (None, []))
    client = _fresh_app()
    with respx.mock as router:
        for op in ("test", "save"):
            result = client.post("/models/online/key", data={
                "provider": "openai", "op": op, "api_key": KEY,
            })
            assert KEY not in result.text
        assert not router.calls
    assert prov.secret_value("OPENAI_API_KEY") != KEY


@pytest.mark.parametrize("change", ["provider", "model", "key", "none"])
def test_go_rechecks_the_destination_and_isolates_conversations(monkeypatch, change):
    import asyncio
    from contextlib import nullcontext

    import httpx
    import respx

    from kestrel.db.engine import get_sessionmaker
    from kestrel.llm import consent
    from kestrel.llm import opencode_go as go
    from kestrel.llm.client import LLMClient, OnlineSendHeld
    from tests.test_chatgpt_plan import _sealed
    from tests.test_hosted_mode import _db_settings, _fresh_app

    monkeypatch.setenv(go.KEY_ENV, KEY)
    client = _fresh_app()

    async def during_catalog(request):
        if change == "key":
            monkeypatch.setenv(go.KEY_ENV, KEY + "new")
        elif change != "none":
            async with get_sessionmaker()() as s:
                name = "frontier" if change == "provider" else go.PROVIDER
                await consent.assign_step(s, "tier1", name, "another-model", online=True)
                await s.commit()
        return httpx.Response(200, json={"data": [_model()]})

    with respx.mock as router:
        router.get(go.USAGE).respond(json=USAGE)
        listing = router.get(go.MODELS).respond(json={"data": [_model()]})
        chat = router.post(go.CHAT).respond(json={"choices": [
            {"message": {"content": '{"eligible":true}'}, "finish_reason": "stop"},
        ]})
        client.post("/settings/hosted/connect", data={
            "provider": go.PROVIDER, "ack": "on", "switch": "on",
        })
        llm = LLMClient(_db_settings())
        listing.mock(side_effect=during_catalog)
        first = _sealed()
        first_and_repairs = (first, first.seal.cover(first), _sealed())
        unchanged = change == "none"
        attempts = first_and_repairs if unchanged else (first,)
        expected = nullcontext() if unchanged else pytest.raises(OnlineSendHeld)
        with expected:
            for messages in attempts:
                asyncio.run(llm.complete(tier="tier1", messages=messages))
        sessions = [call.request.headers["x-opencode-session"] for call in chat.calls]
        assert len(sessions) == (3 if unchanged else 0)
        assert sessions[:2] == sessions[:1] * 2
        assert not set(sessions[:1]).intersection(sessions[2:])
        assert listing.call_count == 1 + len(attempts)

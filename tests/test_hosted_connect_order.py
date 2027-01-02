"""A late hosted connection cannot replace a newer saved choice."""

import asyncio
from importlib import import_module

import httpx
import pytest
import respx

from kestrel.llm import consent, providers
from kestrel.llm import opencode_go as go
from tests.test_hosted_mode import _db_settings
from tests.test_models_chatgpt import (
    ACCOUNT,
    ACK,
    CATALOG,
    PATH,
    POST,
    _fresh_app,
    _rows,
    _seed,
    _stamp,
)
from tests.test_models_chatgpt import world as world
from tests.test_onboarding import _jump
from tests.test_opencode_go import KEY, USAGE, _model

SETTINGS_CHANGED = "The settings changed since you looked."
CONNECT_PATHS = ("/onboarding/models/connect", "/settings/hosted/connect")


@pytest.fixture
def go_client(world):
    state, auth, plan = world
    real_plan = import_module("kestrel.llm.chatgpt_plan")
    plan.backend = real_plan.backend
    plan.backend_name = real_plan.backend_name
    state.account = ACCOUNT
    auth.connected = lambda account: account == ACCOUNT.id
    client = _fresh_app()
    _jump("models", visited=["welcome"])
    terms = _db_settings().llm.hosted_mode.disclosure_terms()
    _seed({
        consent.ENABLED_KEY: True,
        consent.ACKED_AT_KEY: ACK,
        consent.ACKED_TERMS_KEY: terms,
        consent.CHOICE_KEY: "hosted",
    })
    return client


def _consent_rows():
    rows = _rows()
    return {key: rows[key] for key in consent.CONSENT_ROWS}


async def _slow_go_connect(client, path, *, later_choice=None):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_listing(request):
        started.set()
        await asyncio.wait_for(release.wait(), 5)
        return httpx.Response(200, json={"data": [_model()]})

    competing = None
    with respx.mock as router:
        usage = router.get(go.USAGE).respond(json=USAGE)
        catalog = router.get(go.MODELS).mock(side_effect=slow_listing)
        if later_choice == "pause" and path.startswith("/onboarding/"):
            router.get("http://127.0.0.1:11434/api/version").respond(
                200, json={"version": "0.0.0"},
            )
            router.get("http://127.0.0.1:11434/api/tags").respond(
                200, json={"models": []},
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app),
            base_url="http://127.0.0.1",
        ) as request:
            page = await request.get(PATH)
            if later_choice == "plan":
                loaded = await request.post(POST, data={
                    "op": "load", "stamp": _stamp(page.text, "load"),
                })
            pending = asyncio.create_task(request.post(path, data={
                "provider": go.PROVIDER, "api_key": KEY, "switch": "on",
            }))
            try:
                await asyncio.wait_for(started.wait(), 5)
                if later_choice == "plan":
                    competing = await request.post(POST, data={
                        "op": "save", "stamp": _stamp(loaded.text, "save"),
                        "model": next(iter(CATALOG)),
                    })
                elif later_choice == "pause":
                    competing = await request.post(
                        "/settings/hosted/mode", data={"action": "off"},
                    )
            finally:
                release.set()
                answer = await pending
        assert usage.call_count == catalog.call_count == 1
    assert answer.status_code == 200
    return answer, competing


@pytest.mark.parametrize("path", CONNECT_PATHS)
def test_slow_go_connect_saves_with_no_new_choice(go_client, path):
    receipt = _consent_rows()
    answer, _ = asyncio.run(_slow_go_connect(go_client, path))
    backend_row, _ = consent.step_keys("tier1", online=True)
    assert _rows()[backend_row][0] == go.PROVIDER, answer.text
    assert _consent_rows() == receipt


@pytest.mark.parametrize("path", CONNECT_PATHS)
def test_slow_go_connect_preserves_newer_plan_choice(go_client, path):
    receipt = _consent_rows()
    answer, saved = asyncio.run(_slow_go_connect(go_client, path, later_choice="plan"))
    assert saved.status_code == 200
    assert "Model saved for all online steps" in saved.text, saved.text
    assert SETTINGS_CHANGED in answer.text
    assert not providers.secret_value(go.KEY_ENV)
    backend_row, _ = consent.step_keys("tier1", online=True)
    effective = _rows()[backend_row][0]
    real_plan = import_module("kestrel.llm.chatgpt_plan")
    assert effective == real_plan.backend_name(ACCOUNT.id), (
        f"slow OpenCode Go response displaced the explicitly saved plan: {effective}"
    )
    assert _consent_rows() == receipt


@pytest.mark.parametrize(("path", "shows_refusal"), [
    ("/onboarding/models/connect", False),
    ("/settings/hosted/connect", True),
])
def test_slow_go_connect_preserves_newer_pause(go_client, path, shows_refusal):
    receipt = _consent_rows()
    answer, paused = asyncio.run(_slow_go_connect(go_client, path, later_choice="pause"))
    assert paused.status_code == 200
    assert "Online models are off" in paused.text
    # The wizard's Local choice hides the online Connect panel from the reply.
    assert (SETTINGS_CHANGED in answer.text) is shows_refusal
    assert not providers.secret_value(go.KEY_ENV)
    after = _rows()
    backend_row, _ = consent.step_keys("tier1", online=True)
    assert backend_row not in after
    assert after[consent.ENABLED_KEY][0] is False
    assert after[consent.CHOICE_KEY][0] == "local"
    assert after[consent.ACKED_AT_KEY] == receipt[consent.ACKED_AT_KEY]
    assert after[consent.ACKED_TERMS_KEY] == receipt[consent.ACKED_TERMS_KEY]


def test_slow_go_key_rotation_yields_to_newer_key_rotation():
    initial_key = KEY + "Initial"
    older_key = KEY + "Older"
    newer_key = KEY + "Newer"
    client = _fresh_app()
    terms = _db_settings().llm.hosted_mode.disclosure_terms()
    _seed({
        consent.ENABLED_KEY: True,
        consent.ACKED_AT_KEY: ACK,
        consent.ACKED_TERMS_KEY: terms,
        consent.CHOICE_KEY: "hosted",
    })
    receipt = {k: _rows()[k] for k in consent.CONSENT_ROWS}

    async def race():
        started, release = asyncio.Event(), asyncio.Event()

        async def listing(req):
            if req.headers["authorization"] == f"Bearer {older_key}":
                started.set()
                await asyncio.wait_for(release.wait(), 5)
            return httpx.Response(200, json={"data": [_model()]})

        with respx.mock as router:
            usage = router.get(go.USAGE).respond(json=USAGE)
            catalog = router.get(go.MODELS).mock(side_effect=listing)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://127.0.0.1",
            ) as request:
                async def connect(key):
                    return await request.post("/settings/hosted/connect", data={
                        "provider": go.PROVIDER, "api_key": key, "switch": "on",
                    })

                answer = await connect(initial_key)
                assert answer.status_code == 200
                assert providers.secret_value(go.KEY_ENV) == initial_key
                pending = asyncio.create_task(connect(older_key))
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    answer = await connect(newer_key)
                    assert answer.status_code == 200
                    assert providers.secret_value(go.KEY_ENV) == newer_key
                finally:
                    release.set()
                    ignored = await pending
                assert SETTINGS_CHANGED in ignored.text
            assert usage.call_count == catalog.call_count == 3

    asyncio.run(race())
    after = _rows()
    assert all(after[k] == value for k, value in receipt.items())
    effective_is_newer = providers.secret_value(go.KEY_ENV) == newer_key
    assert effective_is_newer, "older OpenCode Go Connect overwrote the newer key"


FREE_SETTING = "llm.hosted_mode.free_only"
COLLECTION_SETTING = "llm.backends.frontier.hosted.data_collection"
FRONTIER_MODEL_SETTING = "llm.tiers.frontier.model"


def _slow_free_connect(*, later_choice=None):
    client = _fresh_app()
    consent.save_key("OPENROUTER_API_KEY", "sk-or-invented-fixture-key")
    free_path = "/settings/computer/free"
    base = "https://openrouter.ai/api/v1"
    offered = {"data": [{
        "id": "vendor/example:free",
        "context_length": 128000,
        "pricing": {"prompt": "0", "completion": "0"},
        "supported_parameters": ["structured_outputs"],
    }]}

    async def race():
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def listing(_request):
            nonlocal calls
            calls += 1
            if calls == 2:
                started.set()
                await asyncio.wait_for(release.wait(), 5)
            return httpx.Response(200, json=offered)

        competing = None
        prior_off = None
        with respx.mock as router:
            usage = router.get(f"{base}/key").respond(json={"data": {"label": "fixture"}})
            catalog = router.get(f"{base}/models").mock(side_effect=listing)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://127.0.0.1",
            ) as request:
                initial = await request.post("/settings/hosted/connect", data={
                    "provider": "openrouter", "ack": "on", "switch": "on",
                    "free_only": "on", "allow_training": "on",
                })
                assert "Connected to OpenRouter" in initial.text
                if later_choice == "confirm-off":
                    prior_off = await request.post(free_path, data={})
                before = await asyncio.to_thread(_rows)
                pending = asyncio.create_task(request.post(free_path, data={
                    "free_only": "on", "allow_training": "on",
                }))
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    if later_choice in ("off", "confirm-off"):
                        competing = await request.post(free_path, data={})
                    elif later_choice == "deny-training":
                        competing = await request.post("/settings/hosted/model", data={
                            "backend": "frontier", "model": before[FRONTIER_MODEL_SETTING][0],
                            "data_collection": "deny",
                        })
                finally:
                    release.set()
                    answer = await pending
            assert usage.call_count == catalog.call_count == 2
        assert answer.status_code == 200
        return answer, before, competing, prior_off

    answer, before, competing, prior_off = asyncio.run(race())
    after = _rows()
    assert all(after[key] == before[key] for key in consent.CONSENT_ROWS)
    assert after[FRONTIER_MODEL_SETTING][0] == before[FRONTIER_MODEL_SETTING][0]
    return answer, after, competing, prior_off


def test_slow_free_connect_saves_with_no_new_choice():
    _, after, _, _ = _slow_free_connect()
    assert after[FREE_SETTING][0] is True
    assert after[COLLECTION_SETTING][0] == "allow"


@pytest.mark.parametrize(("later_choice", "had_prior_off"), [
    ("off", False),
    ("confirm-off", True),
])
def test_slow_free_connect_preserves_newer_off(later_choice, had_prior_off):
    answer, after, saved, prior_off = _slow_free_connect(later_choice=later_choice)
    assert (prior_off is not None) is had_prior_off
    saved_choices = [saved] if prior_off is None else [prior_off, saved]
    assert all("Free models only is off" in choice.text for choice in saved_choices)
    assert after[FREE_SETTING][0] is False
    assert after[COLLECTION_SETTING][0] == "allow"
    assert SETTINGS_CHANGED in answer.text


def test_slow_free_connect_preserves_newer_training_denial():
    answer, after, saved, _ = _slow_free_connect(later_choice="deny-training")
    assert "Deeper reads now use" in saved.text
    assert after[FREE_SETTING][0] is True
    assert after[COLLECTION_SETTING][0] == "deny"
    assert SETTINGS_CHANGED in answer.text

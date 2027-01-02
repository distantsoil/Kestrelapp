"""The local ChatGPT account and scoring controls, with an invented account and catalog."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.testclient import TestClient

from kestrel import llm
from kestrel.config import BackendConfig
from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Setting
from kestrel.llm import consent, profiles, providers
from kestrel.web import auth as web_auth
from kestrel.web.pages import models_ui
from tests.test_hosted_mode import _db_settings, _fresh_app
from tests.test_local_only_routes import KEY, LAN_PEER, _app

PATH = "/models/chatgpt"
POST = "/models/online/chatgpt"
ACCOUNT = SimpleNamespace(id="0" * 24, label="Synthetic account")
OTHER = SimpleNamespace(id="1" * 24, label="Different synthetic account")
CATALOG = {"synthetic-z": "First choice", "synthetic-a": "Second choice"}
ACK = "2026-10-12T10:00:00+00:00"


@pytest.fixture
def world(monkeypatch):
    from kestrel.llm import chatgpt_auth

    state = SimpleNamespace(account=None, pending=False, generation=0, registered=False, held=False)

    async def start(*, new_account=False):
        state.pending = True
        state.generation += 1
        return str(state.generation + 1)

    async def cancel():
        state.pending = False
        state.generation += 1

    async def sign_out():
        state.account = None
        state.generation += 1

    auth = SimpleNamespace(
        current=lambda: state.account, pending=lambda: state.pending,
        generation=lambda: str(state.generation), last_error=lambda: None,
        has_registration=lambda: state.registered,
        start=AsyncMock(side_effect=start), cancel=AsyncMock(side_effect=cancel),
        sign_out=AsyncMock(side_effect=sign_out), PlanError=RuntimeError,
        CatalogUnavailable=chatgpt_auth.CatalogUnavailable,
    )
    plan = SimpleNamespace(
        backend_name=lambda account: f"chatgpt_{account}",
        backend=lambda account: BackendConfig(
            provider="openai", base_url="https://example.invalid/v1", external=True,
        ),
        list_models=AsyncMock(return_value=CATALOG),
        plan_hold=lambda _account, *, read_only=False: state.held,
        valid_model=lambda model: isinstance(model, str) and bool(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model)
        ),
    )
    monkeypatch.setattr(llm, "chatgpt_auth", auth, raising=False)
    monkeypatch.setattr(llm, "chatgpt_plan", plan, raising=False)
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None, raising=False)
    monkeypatch.setattr(models_ui, "_chatgpt_lock", asyncio.Lock())
    monkeypatch.setattr(models_ui, "_chatgpt_catalog_lock", asyncio.Lock())
    return state, auth, plan


def _stamp(html, operation):
    match = re.search(
        rf'name="op" value="{operation}"[^>]*>\s*'
        r'<input type="hidden" name="stamp" value="([a-f0-9]{64})"', html,
    )
    return match[1] if match else ""


def _act(client, operation, stamp, **fields):
    return client.post(POST, data={"op": operation, "stamp": stamp, **fields})


def _rows():
    async def read():
        async with get_sessionmaker()() as s:
            records = await s.scalars(select(Setting))
            return {row.key: (row.value, row.updated_at) for row in records}

    return asyncio.run(read())


def _seed(values):
    async def write():
        async with get_sessionmaker()() as s:
            for key, value in values.items():
                row = await s.get(Setting, key)
                if row is None:
                    s.add(Setting(key=key, value=value))
                else:
                    row.value = value
            await s.commit()

    asyncio.run(write())


def _load(client):
    return _act(client, "load", _stamp(client.get(PATH).text, "load"))


def test_views_and_account_actions_never_touch_consent_or_discover_models(world):
    state, auth, plan = world
    client = _fresh_app()
    baseline = _rows()
    assert "Continue with ChatGPT" in client.get("/models/online").text
    sign_in = client.get(PATH).text
    assert client.get(PATH).text == sign_in
    assert (
        "OpenAI receives a device identifier and account permissions when you sign in. "
        "No job or resume is sent. Using your plan shares your Codex allowance and may use "
        "credits. Manage usage in ChatGPT."
    ) in sign_in
    assert "Use a different account" not in sign_in
    assert (auth.start.call_count, plan.list_models.call_count, _rows()) == (0, 0, baseline)

    start_stamp = _stamp(sign_in, "start")
    pending = _act(client, "start", start_stamp)
    _act(client, "start", start_stamp)
    assert auth.start.call_args_list == [((), {})]
    assert "Waiting for ChatGPT sign-in" in pending.text
    state.registered = True
    cancelled = _act(client, "cancel", _stamp(pending.text, "cancel"))
    different = _act(client, "different", _stamp(cancelled.text, "different"))
    assert "Waiting for ChatGPT sign-in" in different.text
    assert auth.start.call_args_list == [((), {}), ((), {"new_account": True})]
    state.account, state.pending, state.generation = ACCOUNT, False, 20
    signed_in = client.get(PATH)
    assert "Synthetic account" in signed_in.text
    assert signed_in.headers["Cache-Control"] == "no-store"
    assert "synthetic-z" not in signed_in.text
    signed_out = _act(client, "disconnect", _stamp(signed_in.text, "disconnect"))
    assert "Continue with ChatGPT" in signed_out.text
    assert signed_out.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
    assert (auth.cancel.call_count, auth.sign_out.call_count, plan.list_models.call_count) == (
        1, 1, 0,
    )
    assert _rows() == baseline


def test_catalog_is_explicit_ordered_and_scope_bound_to_the_active_account(world):
    state, _, plan = world
    state.account = ACCOUNT
    client = _fresh_app()
    initial = client.get(PATH).text
    load_stamp = _stamp(initial, "load")
    loaded = _act(client, "load", load_stamp)
    _act(client, "load", load_stamp)
    assert plan.list_models.call_args_list == [((ACCOUNT.id,), {})]
    assert re.findall(r'<option value="(synthetic-[az])"', loaded.text) == list(CATALOG)
    state.account, state.generation = OTHER, 8
    blocked = _act(client, "save", _stamp(loaded.text, "save"), model="synthetic-z",
                   ack="on", enable="on")
    assert "This ChatGPT setup changed" in blocked.text
    assert "synthetic-z" not in blocked.text
    assert not any("chatgpt_" in key for key in _rows())


def test_first_save_needs_both_controls_then_fulfills_only_a_pending_hosted_choice(world):
    state, _, plan = world
    state.account = ACCOUNT
    client = _fresh_app()
    _seed({consent.CHOICE_KEY: "hosted", "llm.hosted_tiers.docsel.model": "keep-this"})
    baseline = _rows()
    loaded = _load(client)
    stamp = _stamp(loaded.text, "save")
    for controls in ({}, {"ack": "on"}, {"enable": "on"}):
        refused = _act(client, "save", stamp, model="synthetic-z", **controls)
        assert refused.headers.get("HX-Trigger-After-Swap") is None
        assert _rows() == baseline

    saved = _act(client, "save", stamp, model="synthetic-z", ack="on", enable="on")
    assert saved.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
    settings = _db_settings()
    name = plan.backend_name(ACCOUNT.id)
    assert settings.llm.mode == "hosted"
    assert settings.llm.hosted_mode.active is True
    assert [(settings.llm.tiers[tier].backend, settings.llm.tiers[tier].model)
            for tier in ("tier1", "tier2")] == [(name, "synthetic-z")] * 2
    # The owner now wants a single provider for all online work. Only explicit
    # selection changes the previous document model, never a GET or a failed save.
    assert baseline["llm.hosted_tiers.docsel.model"][0] == "keep-this"
    _assert_all_steps("synthetic-z")
    assert plan.list_models.call_count == 1
    after = _rows()
    _act(client, "save", stamp, model="synthetic-z", ack="on", enable="on")
    assert _rows() == after


def test_a_current_paused_receipt_stays_paused_and_is_preserved(world):
    state, _, _ = world
    state.account = ACCOUNT
    client = _fresh_app()
    terms = _db_settings().llm.hosted_mode.disclosure_terms()
    _seed({consent.ENABLED_KEY: False, consent.ACKED_AT_KEY: ACK,
           consent.ACKED_TERMS_KEY: terms, consent.CHOICE_KEY: "local"})
    baseline = _rows()
    loaded = _load(client)
    saved = _act(client, "save", _stamp(loaded.text, "save"), model="synthetic-a")
    assert saved.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
    after = _rows()
    assert {key: after[key] for key in (*consent.CONSENT_ROWS, consent.CHOICE_KEY)} == baseline
    assert "Online models are off" in saved.text


@pytest.mark.parametrize("saved_model", [None, "nomic-embed-text", "synthetic-embed"])
def test_hosted_only_preserves_an_explicit_local_embedding_model(world, monkeypatch, saved_model):
    state, _, _ = world
    state.account = ACCOUNT
    client = _fresh_app()
    active = SimpleNamespace(profile=profiles.HOSTED_PROFILE)
    monkeypatch.setattr(profiles, "load_active_profile", lambda: active)
    if saved_model:
        _seed({"llm.tiers.embed.model": saved_model})
    loaded = _load(client)
    saved = _act(client, "save", _stamp(loaded.text, "save"), model="synthetic-a",
                 ack="on", enable="on")
    assert saved.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
    embed = _db_settings().llm.tiers["embed"]
    expected = (
        ("local", saved_model) if saved_model else profiles.embed_route(profiles.HOSTED_PROFILE)
    )
    assert (embed.backend, embed.model) == expected


def test_selection_rejects_forged_model_and_changed_terms(world):
    state, _, _ = world
    state.account = ACCOUNT
    client = _fresh_app()
    stamp = _stamp(_load(client).text, "save")
    baseline = _rows()
    forged = _act(client, "save", stamp, model="catalog-imposter", ack="on", enable="on")
    assert "Choose a model from the current list" in forged.text
    assert "catalog-imposter" not in forged.text
    assert _rows() == baseline

    _seed({"llm.hosted_mode.jd_ceiling_tokens": 18000})
    baseline = _rows()
    stale = _act(client, "save", stamp, model="synthetic-z", ack="on", enable="on")
    assert "This ChatGPT setup changed" in stale.text
    assert _rows() == baseline


def test_a_late_cancel_or_disconnect_cannot_act_on_a_replacement(world):
    state, auth, _ = world
    state.pending = True
    client = _fresh_app()
    cancel = _stamp(client.get(PATH).text, "cancel")
    state.generation += 1
    stale_cancel = _act(client, "cancel", cancel)
    assert "Waiting for ChatGPT sign-in" in stale_cancel.text
    assert auth.cancel.call_count == 0

    state.account, state.pending = ACCOUNT, False
    disconnect = _stamp(client.get(PATH).text, "disconnect")
    state.generation += 1  # A later connection of the same identity is a different session.
    stale_signout = _act(client, "disconnect", disconnect)
    assert "Signed in to ChatGPT as" in stale_signout.text
    assert auth.sign_out.call_count == 0


def test_catalog_failures_keep_the_last_list_and_a_new_form_retries(world):
    state, auth, plan = world
    state.account = ACCOUNT
    client = _fresh_app()
    loaded = _load(client)
    stamp = _stamp(loaded.text, "load")
    plan.list_models.side_effect = auth.CatalogUnavailable(
        "ChatGPT models are temporarily unavailable.",
    )
    unavailable = _act(client, "load", stamp)
    _act(client, "load", stamp)
    assert "ChatGPT models are temporarily unavailable." in unavailable.text
    assert re.findall(r'<option value="(synthetic-[az])"', unavailable.text) == list(CATALOG)
    assert plan.list_models.call_count == 2
    plan.list_models.side_effect = None
    _act(client, "load", _stamp(unavailable.text, "load"))
    assert plan.list_models.call_count == 3


def test_sign_out_during_catalog_load_discards_the_late_model_list(world):
    state, _, plan = world
    state.account = ACCOUNT
    app = _fresh_app().app

    async def race():
        waiting = asyncio.Event()
        finish = asyncio.Event()

        async def list_models(_account):
            waiting.set()
            await finish.wait()
            return CATALOG

        plan.list_models.side_effect = list_models
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1") as client:
            page = (await client.get(PATH)).text
            load = asyncio.create_task(client.post(POST, data={
                "op": "load", "stamp": _stamp(page, "load"),
            }))
            try:
                await asyncio.wait_for(waiting.wait(), 5)
                disconnected = await asyncio.wait_for(client.post(POST, data={
                    "op": "disconnect", "stamp": _stamp(page, "disconnect"),
                }), 5)
            finally:
                finish.set()
                late = await load
        return disconnected, late

    disconnected, late = asyncio.run(race())
    assert "Continue with ChatGPT" in disconnected.text
    assert "This ChatGPT setup changed" in late.text
    assert "synthetic-z" not in late.text


def test_usage_hold_is_read_locally_without_discovering_models(world):
    state, _, plan = world
    state.account, state.held = ACCOUNT, True
    body = _fresh_app().get(PATH).text
    assert "ChatGPT plan limit reached." in body
    assert 'class="k-btn k-btn--primary" href="https://chatgpt.com/settings/usage"' in body
    assert plan.list_models.call_count == 0


def test_a_remote_key_holder_cannot_view_or_change_the_account(world, monkeypatch):
    state, auth, _ = world
    state.account = ACCOUNT
    stamp = _stamp(_fresh_app().get(PATH).text, "disconnect")
    web_auth.set_cached_key(KEY)
    app = _app(monkeypatch, tunnel=True)
    with TestClient(app, client=(LAN_PEER, 50000)) as client:
        headers = {"X-Kestrel-Key": KEY}
        get_view = client.get(PATH, headers=headers)
        post_action = client.post(POST, data={"op": "disconnect", "stamp": stamp},
                                  headers=headers)
    assert (get_view.status_code, post_action.status_code, auth.sign_out.call_count) == (
        403, 403, 0,
    )
    assert ACCOUNT.label not in get_view.text


@pytest.mark.parametrize("body", [
    "", "op=st%C3%A4rt", "op=start%0A", "op=start&op=load", "op=" + "z" * 1024,
])
def test_malformed_actions_have_a_fixed_failure(world, body):
    _, auth, plan = world
    client = _fresh_app()
    response = client.post(POST, content=body, headers={
        "content-type": "application/x-www-form-urlencoded",
    })
    assert response.status_code == 400 and response.text == "Invalid ChatGPT action."
    assert response.headers["X-Error-Code"] == "ONL-010"
    assert (auth.start.call_count, plan.list_models.call_count) == (0, 0)


def test_explicit_resume_keeps_original_receipt_and_its_timestamps(world):
    state, _, _ = world
    state.account = ACCOUNT
    client = _fresh_app()
    terms = _db_settings().llm.hosted_mode.disclosure_terms()
    _seed({consent.ENABLED_KEY: False, consent.ACKED_AT_KEY: ACK,
           consent.ACKED_TERMS_KEY: terms, consent.CHOICE_KEY: "hosted"})
    before = _rows()
    loaded = _load(client)
    assert 'name="ack"' not in loaded.text
    _act(client, "save", _stamp(loaded.text, "save"), model="synthetic-a", enable="on")
    after = _rows()
    assert after[consent.ENABLED_KEY][0] is True
    assert after[consent.ACKED_AT_KEY] == before[consent.ACKED_AT_KEY]
    assert after[consent.ACKED_TERMS_KEY] == before[consent.ACKED_TERMS_KEY]


def _assert_all_steps(model):
    rows = _rows()
    for tier in providers.HOSTED_TIERS:
        keys = consent.step_keys(tier, online=True)
        assert tuple(rows[k][0] for k in keys) == ("chatgpt_" + ACCOUNT.id, model)
    assert "llm.hosted_tiers.embed.backend" not in rows
    assert "llm.hosted_tiers.frontier.backend" not in rows


def _start_login(client):
    pending = _act(client, "start", _stamp(client.get(PATH).text, "start"))
    stamp = _stamp(pending.text, "check")
    assert stamp and 'hx-trigger="submit, focus from:window, every 1s"' in pending.text
    assert 'data-plan-finish' in pending.text
    assert 'type="submit">Check sign-in</button>' in pending.text
    assert _act(client, "check", stamp).status_code == 204
    return stamp


def _complete_login(state):
    state.account, state.pending = ACCOUNT, False
    state.generation += 1


def test_sign_in_selects_whole_plan_once_with_existing_online_approval(world):
    state, _, plan = world
    client = _fresh_app()
    _seed({consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
           consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms(),
           consent.CHOICE_KEY: "hosted", "llm.hosted_tiers.docsel.model": "previous"})
    before = _rows()
    stamp = _start_login(client)
    _complete_login(state)
    assert not _stamp(client.get(PATH).text, "finish")
    assert _rows() == before and not plan.list_models.called
    connected = _act(client, "check", stamp)
    assert "Signed in to ChatGPT as" in connected.text
    assert "Waiting for ChatGPT sign-in" not in connected.text
    assert "Cancel sign-in" not in connected.text
    assert "Load models" in connected.text
    assert _stamp(connected.text, "finish") == stamp
    assert not plan.list_models.called and _rows() == before
    ready = _act(client, "finish", stamp)
    assert _rows() == before and not _stamp(client.get(PATH).text, "apply")
    apply = _stamp(ready.text, "apply")
    assert apply
    response = _act(client, "apply", apply)
    assert response.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
    _assert_all_steps(next(iter(CATALOG)))
    after = _rows()
    assert all(before[k] == after[k] for k in consent.CONSENT_ROWS)
    assert "This ChatGPT setup changed" in _act(client, "apply", apply).text
    assert "This ChatGPT setup changed" in _act(client, "finish", stamp).text
    assert _rows() == after and plan.list_models.call_count == 1


@pytest.mark.parametrize("paused", [False, True])
def test_first_login_preselects_a_model_but_never_approves_or_unpauses(world, paused):
    state, _, plan = world
    client = _fresh_app()
    if paused:
        _seed({consent.ENABLED_KEY: False, consent.ACKED_AT_KEY: ACK,
               consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms()})
    before = _rows()
    stamp = _start_login(client)
    _complete_login(state)
    view = _act(client, "finish", stamp)
    assert '<option value="synthetic-z" selected>' in view.text
    assert _rows() == before and plan.list_models.call_count == 1
    assert ('name="ack"' in view.text) is not paused
    approve = {} if paused else {"ack": "on"}
    _act(client, "save", _stamp(view.text, "save"), model="synthetic-z", enable="on", **approve)
    _assert_all_steps("synthetic-z")


@pytest.mark.parametrize("change", ["account", "frontier", "docsel", "terms", "cancel", "forged"])
def test_stale_login_cannot_reassign_the_selected_provider(world, change):
    state, _, plan = world
    client = _fresh_app()
    stamp = _start_login(client)
    if change == "cancel":
        _act(client, "cancel", _stamp(client.get(PATH).text, "cancel"))
    else:
        _complete_login(state)
    if change == "account":
        state.generation += 1
    elif change in ("frontier", "docsel"):
        _seed({consent.step_keys(change, online=True)[1]: "later-model"})
    elif change == "terms":
        _seed({"llm.hosted_mode.jd_ceiling_tokens": 18000})
    elif change == "forged":
        stamp = "0" * 64
    before = _rows()
    _act(client, "finish", stamp)
    assert _rows() == before and not plan.list_models.called


def _chooser_with_pending_chatgpt(world, monkeypatch):
    from kestrel.llm import claude_plan
    from kestrel.services import claude_login
    from tests.test_claude_login import _action

    state, _, _ = world
    monkeypatch.setattr(claude_plan, "current", lambda: None)
    monkeypatch.setattr(claude_login, "session", claude_login.Login())
    monkeypatch.setattr(claude_login, "_executable", lambda: None)
    client = _fresh_app()
    _seed({consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
           consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms(),
           consent.CHOICE_KEY: "hosted"})
    start = _start_login(client)
    _complete_login(state)

    def start_claude():
        form = _action(client.get("/models/claude").text)
        response = client.post("/models/online/claude", data=form)
        assert "Install Claude Code" in response.text

    return client, start, start_claude


def test_automatic_choice_skips_discovery_after_a_newer_claude_choice(world, monkeypatch):
    _, _, plan = world
    client, start, start_claude = _chooser_with_pending_chatgpt(world, monkeypatch)
    before = _rows()
    start_claude()
    response = _act(client, "finish", start)
    assert not _stamp(response.text, "apply") and not plan.list_models.called
    assert _rows() == before


@pytest.mark.parametrize("change", [
    "claude_after_list", "paused", "quota", "new_account", "new_model",
])
def test_automatic_choice_yields_to_newer_intent(world, monkeypatch, change):
    state, _, plan = world
    client, start, start_claude = _chooser_with_pending_chatgpt(world, monkeypatch)
    before = _rows()
    ready = _act(client, "finish", start)
    apply = _stamp(ready.text, "apply")
    assert apply and _rows() == before
    if change == "claude_after_list":
        start_claude()
    elif change == "paused":
        _seed({consent.ENABLED_KEY: False})
    elif change == "quota":
        state.held = True
    elif change == "new_account":
        state.account = OTHER
    else:
        _seed({consent.step_keys("tier1", online=True)[1]: "manual-choice"})
    latest = _rows()
    response = _act(client, "apply", apply)
    assert "This ChatGPT setup changed" in response.text
    assert "HX-Trigger-After-Swap" not in response.headers
    assert _rows() == latest and plan.list_models.call_count == 1


def test_return_to_same_plan_consumes_automatic_choice_even_when_model_is_unchanged(world):
    state, _, _ = world
    client = _fresh_app()
    _seed({consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
           consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms(),
           consent.CHOICE_KEY: "hosted"})
    for _ in range(2):
        start = _start_login(client)
        _complete_login(state)
        ready = _act(client, "finish", start)
        apply = _stamp(ready.text, "apply")
        result = _act(client, "apply", apply)
        assert result.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
        _assert_all_steps(next(iter(CATALOG)))
        saved = _rows()
        replay = _act(client, "apply", apply)
        assert "HX-Trigger-After-Swap" not in replay.headers
        assert _rows() == saved
        _act(client, "disconnect", _stamp(result.text, "disconnect"))


def test_reopened_pending_login_reads_only_status_until_browser_returns(world):
    state, _, plan = world
    client = _fresh_app()
    before = _rows()
    stamp = _start_login(client)
    status = client.get(PATH)
    assert 'data-plan-watch' in status.text and 'data-plan-finish' not in status.text
    assert client.get(PATH + "?watch=1").status_code == 204
    _complete_login(state)
    ready = client.get(PATH + "?watch=1")
    assert 'Signed in to ChatGPT as' in ready.text
    assert "Uses your plan allowance and may use credits." in ready.text
    inline = BeautifulSoup(client.get("/models").text, "html.parser").select_one(
        "#models-chatgpt-inline",
    )
    assert "Uses your plan allowance and may use credits." in inline.get_text()
    assert 'data-plan-watch' not in ready.text and 'data-plan-finish' not in ready.text
    assert 'data-plan-apply' not in ready.text and not plan.list_models.called
    assert _rows() == before
    # A previous account's in-flight list must not stall status on the active form.
    with_lock = models_ui._chatgpt_catalog_lock

    async def check():
        async with with_lock:
            async with AsyncClient(transport=ASGITransport(app=client.app),
                                   base_url="http://127.0.0.1") as caller:
                return await asyncio.wait_for(caller.post(POST, data={
                    "op": "check", "stamp": stamp,
                }), 5)

    assert _stamp(asyncio.run(check()).text, "finish") == stamp
    assert not plan.list_models.called and _rows() == before

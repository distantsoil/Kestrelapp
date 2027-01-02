"""Claude plan selection with a synthetic account. No client or provider runs."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kestrel.llm import claude_plan, consent, profiles
from kestrel.llm import providers as prov
from kestrel.services import claude_login
from kestrel.services import setup_state as ss
from kestrel.web.pages import models_ui
from tests.test_claude_login import PATH, POST, _action
from tests.test_hosted_mode import _db_settings, _fresh_app
from tests.test_models_chatgpt import _rows, _seed

ACCOUNT = "1" * 24
OTHER = "2" * 24
REFRESH = "HX-Trigger-After-Swap"
ACK = "2026-10-12T10:00:00+00:00"


@pytest.fixture
def account(monkeypatch):
    process = Mock()
    process.wait.return_value = 0
    launch = Mock(return_value=process)
    monkeypatch.setattr(claude_login, "session", claude_login.Login())
    monkeypatch.setattr(claude_login, "_executable", lambda: Path("/synthetic/claude"))
    monkeypatch.setattr(claude_login, "_spawn", launch)
    state = SimpleNamespace(current=ACCOUNT, bound=None, held=False, launch=launch)
    check = Mock(side_effect=lambda: state.current)

    def connect(account_id):
        state.bound = account_id

    def disconnect():
        state.bound = None

    monkeypatch.setattr(claude_plan, "current", check)
    monkeypatch.setattr(claude_plan, "binding", lambda: state.bound)
    monkeypatch.setattr(claude_plan, "plan_hold", lambda unused, *, read_only=False: state.held)
    monkeypatch.setattr(claude_plan, "connect", Mock(side_effect=connect))
    monkeypatch.setattr(claude_plan, "disconnect", Mock(side_effect=disconnect))
    monkeypatch.setattr(models_ui, "_claude_link", None)
    monkeypatch.setattr(models_ui, "_claude_start_epoch", "")
    return state, check


def _start(client):
    waiting = client.post(POST, data=_action(client.get(PATH).text))
    assert "data-plan-apply" not in waiting.text
    assert claude_login.session.finished.wait(5)
    return client.post(POST, data=_action(waiting.text, "finish"))


def _apply(client, response):
    return client.post(POST, data=_action(response.text, "apply"))


def _approval(enabled):
    return {consent.ACKED_AT_KEY: ACK,
            consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms(),
            consent.ENABLED_KEY: enabled}


def test_existing_cli_sign_in_routes_all_online_steps_only_after_apply(account, monkeypatch):
    state, check = account
    monkeypatch.setattr(ss, "probe_ollama", lambda *args, **kwargs: (None, []))
    monkeypatch.setattr(ss, "detected_hardware", lambda: profiles.Hardware(os="linux", ram_gb=8))
    client = _fresh_app()
    _seed(_approval(True) | {consent.CHOICE_KEY: "hosted"})
    baseline = _rows()
    view = client.get(PATH)
    assert "Continue with Claude" in view.text
    assert check.call_count == 0
    waiting = client.post(POST, data=_action(view.text))
    state.launch.assert_called_once()
    assert "data-plan-apply" not in waiting.text
    assert (state.bound, check.call_count, _rows()) == (None, 0, baseline)
    assert claude_login.session.finished.wait(5)
    start = client.post(POST, data=_action(waiting.text, "finish"))
    assert "data-plan-apply" in start.text
    assert (state.bound, check.call_count, _rows()) == (None, 1, baseline)

    applied = _apply(client, start)
    assert check.call_count == 2
    assert (state.bound, applied.headers.get(REFRESH)) == (ACCOUNT, "chatgpt-models-saved")
    assert "Using Claude for all online steps" in applied.text
    settings = _db_settings()
    assert prov.online_assignments(settings) == [
        (claude_plan.backend_name(ACCOUNT), "sonnet"),
    ] * len(prov.HOSTED_TIERS)
    assert settings.llm.mode == "hosted"
    models = client.get("/models").text
    assert 'title="sonnet, Claude plan"' in models
    assert re.search(r'hx-get="/models/claude"[^>]*data-testid="mo-change-tier1"', models)
    assert check.call_count == 2
    after = _rows()
    _apply(client, start)
    assert _rows() == after

    disconnected = client.post(POST, data=_action(applied.text, "disconnect"))
    assert disconnected.headers.get(REFRESH) == "chatgpt-models-saved"
    assert (state.bound, state.current, _rows()) == (None, ACCOUNT, after)


def test_disclosure_appears_after_connection_and_requires_explicit_enable(account):
    state, _ = account
    client = _fresh_app()
    before = _rows()
    applied = _apply(client, _start(client))
    assert applied.headers.get(REFRESH) is None
    assert "What leaves this computer" in applied.text
    assert "Accept and turn on online models" in applied.text
    assert (state.bound, _rows()) == (ACCOUNT, before)

    save = _action(applied.text, "save") | {"model": "opus"}
    refused = client.post(POST, data=save | {"enable": "on"})
    assert "Accept the online models disclosure before saving." in refused.text
    assert _rows() == before
    approved = client.post(POST, data=save | {"ack": "on", "enable": "on"})
    assert approved.headers.get(REFRESH) == "chatgpt-models-saved"
    settings = _db_settings()
    assert settings.llm.hosted_mode.active is True
    assert prov.online_assignments(settings) == [
        (claude_plan.backend_name(ACCOUNT), "opus"),
    ] * len(prov.HOSTED_TIERS)


def test_paused_connection_keeps_current_receipt_and_accepts_only_known_models(account):
    client = _fresh_app()
    _seed(_approval(False) | {consent.CHOICE_KEY: "local"})
    baseline = _rows()
    applied = _apply(client, _start(client))
    assert applied.headers.get(REFRESH) is None
    assert "Online models are off." in applied.text
    save = _action(applied.text, "save")
    invalid = client.post(POST, data=save | {"model": "another-model"})
    assert "Choose a Claude model from the list." in invalid.text
    assert _rows() == baseline
    client.post(POST, data=save | {"model": "haiku"})
    after = _rows()
    assert {key: after[key] for key in (*consent.CONSENT_ROWS, consent.CHOICE_KEY)} == baseline


@pytest.mark.parametrize("change", ["account", "route", "pause", "limit"])
def test_late_apply_keeps_newer_settings_and_checks_the_fresh_account(account, change):
    state, check = account
    client = _fresh_app()
    _seed(_approval(True))
    start = _start(client)
    if change == "account":
        state.current = OTHER
    elif change == "route":
        _seed({"llm.hosted_tiers.tier1.model": "synthetic-choice"})
    elif change == "pause":
        _seed({consent.ENABLED_KEY: False})
    else:
        state.held = True
    before = _rows()
    applied = _apply(client, start)
    assert applied.headers.get(REFRESH) is None
    assert (_rows(), check.call_count) == (before, 2)
    assert state.bound == (ACCOUNT if change == "limit" else None)
    expected = "Claude plan limit reached." if change == "limit" else "This Claude setup changed"
    assert expected in applied.text


def test_demo_routes_are_absent_from_the_real_models_flow(account):
    _, check = account
    client = _fresh_app()
    assert "/models/claude/demo" not in client.get(PATH).text
    assert client.get("/models/claude/demo").status_code == 404
    assert client.post("/models/claude/demo", json={"action": "start"}).status_code == 404
    assert check.call_count == 0

def test_failed_login_never_adopts_an_existing_cli_session(account):
    state, check = account
    state.launch.return_value.wait.return_value = 1
    client = _fresh_app()
    _seed(_approval(True) | {consent.CHOICE_KEY: "hosted"})
    before = _rows()
    waiting = client.post(POST, data=_action(client.get(PATH).text))
    state.launch.assert_called_once()
    assert claude_login.session.finished.wait(5)
    if "data-plan-finish" in waiting.text:
        waiting = client.post(POST, data=_action(waiting.text, "finish"))
    assert "couldn't complete sign-in" in waiting.text
    assert "data-plan-apply" not in waiting.text
    assert (state.bound, check.call_count, _rows()) == (None, 0, before)


@pytest.mark.parametrize("change", ["same", "account", "catalog", "older_build"])
def test_return_to_plan_recalls_only_a_supported_model_for_that_account(
    account, monkeypatch, change,
):
    from unittest.mock import AsyncMock

    from kestrel.llm import chatgpt_auth, chatgpt_plan
    from tests import test_models_chatgpt as cg

    state, _ = account
    identity = SimpleNamespace(id=cg.ACCOUNT.id)
    listing = AsyncMock(return_value=cg.CATALOG)
    monkeypatch.setattr(chatgpt_auth, "current", lambda: chatgpt_auth.Account(identity.id, "Test"))
    monkeypatch.setattr(chatgpt_auth, "generation", lambda: identity.id)
    monkeypatch.setattr(chatgpt_plan, "list_models", listing)
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    client = _fresh_app()
    _seed({**_approval(True), consent.CHOICE_KEY: "hosted"})
    baseline = _rows()
    first = _apply(client, _start(client))
    client.post(POST, data=_action(first.text, "save") | {"model": "opus"})
    if change == "older_build":
        key = f"llm.backends.{claude_plan.backend_name(state.current)}"
        row, _ = _rows()[key]
        del row["last_plan_model"]
        _seed({key: row})
    loaded = cg._load(client)
    cg._act(client, "save", cg._stamp(loaded.text, "save"), model="synthetic-a")
    cg._assert_all_steps("synthetic-a")
    if change == "account":
        state.current = OTHER
        identity.id = cg.OTHER.id
    if change == "catalog":
        listing.return_value = {"synthetic-z": "First choice"}
    panel = client.get(PATH).text
    assert '<option value="opus" selected>' in panel
    client.post(POST, data=_action(panel, "disconnect"))
    returned = _apply(client, _start(client))
    expected = "sonnet" if change == "account" else "opus"
    assert set(prov.online_assignments(_db_settings())) == {
        (claude_plan.backend_name(state.current), expected),
    }
    assert f'<option value="{expected}" selected>' in returned.text
    # Simulate returning after restart without a cached model list.
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    reloaded = cg._load(client)
    preferred = "synthetic-a" if change in ("same", "older_build") else "synthetic-z"
    assert f'<option value="{preferred}" selected>' in reloaded.text
    assert all(_rows()[k] == baseline[k] for k in consent.CONSENT_ROWS)
    assert set(prov.online_assignments(_db_settings())) == {
        (claude_plan.backend_name(state.current), expected),
    }


def test_reopened_waiting_panel_only_observes_native_login(account):
    import threading

    state, check = account
    release = threading.Event()
    state.launch.return_value.wait.side_effect = lambda timeout: 0 if release.wait(timeout) else 1
    client = _fresh_app()
    before = _rows()
    try:
        active = client.post(POST, data=_action(client.get(PATH).text))
        assert 'data-plan-finish' in active.text and 'data-plan-watch' not in active.text
        status = client.get(PATH)
        assert 'data-plan-watch' in status.text and 'data-plan-finish' not in status.text
        assert client.get(PATH + "?watch=1").status_code == 204
    finally:
        release.set()
        assert claude_login.session.finished.wait(5)
    ready = client.get(PATH + "?watch=1")
    assert 'Claude Code reported a successful sign-in.' in ready.text
    assert 'Check sign-in' in ready.text and 'data-plan-watch' not in ready.text
    assert 'data-plan-finish' not in ready.text and 'data-plan-apply' not in ready.text
    assert (state.bound, check.call_count, _rows()) == (None, 0, before)

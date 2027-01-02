"""Run notice parity for fictional API key and subscription configurations."""

from __future__ import annotations

import asyncio

import pytest

from kestrel.config import HostedMode
from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Setting
from kestrel.llm import chatgpt_plan, claude_plan, consent, credit
from kestrel.llm.client import LLMClient, tier_credit_hold
from kestrel.pipeline.worker import Worker
from kestrel.services import run_notice, setup_state
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web import app as app_mod
from tests.test_run_mode import _app_db, _fresh_app

pytestmark = pytest.mark.usefixtures("_isolate_data_home")
ACCOUNT = "a" * 24
API_KEY = "synthetic-fixture"
ACK = "2026-10-12T10:00:00+00:00"


@pytest.fixture(params=["byok", "chatgpt", "claude"])
def route(request, monkeypatch):
    monkeypatch.setattr(credit, "_HOLDS", {})
    if request.param == "byok":
        return (
            "fictional-openrouter", "openrouter", API_KEY, "fixture/model",
            {"base_url": "https://openrouter.ai/api/v1", "provider": "openrouter",
             "external": True, "api_key": API_KEY},
        )
    if request.param == "chatgpt":
        config = chatgpt_plan.backend(ACCOUNT)
        monkeypatch.setattr(chatgpt_plan, "connected", lambda account_id: account_id == ACCOUNT)
        return (chatgpt_plan.backend_name(ACCOUNT), "chatgpt", ACCOUNT, "fixture-model",
                config.model_dump(by_alias=True, exclude_none=True))
    config = claude_plan.backend(ACCOUNT)
    monkeypatch.setattr(claude_plan, "connected", lambda account_id: account_id == ACCOUNT)
    return (claude_plan.backend_name(ACCOUNT), "claude-code", ACCOUNT, "sonnet",
            config.model_dump(by_alias=True, exclude_none=True))


async def store(sm, route, *, ready: bool, choice: str = "hosted"):
    name, _, _, model, config = route
    rows = setup_state.run_card_rows(choice, hosted_ready=True)
    rows.update({
        consent.ENABLED_KEY: True,
        consent.ACKED_AT_KEY: ACK,
        consent.ACKED_TERMS_KEY: (
            HostedMode().disclosure_terms() if ready else {"fictional": "stale"}
        ),
        f"llm.backends.{name}": config,
    })
    for tier in ("tier1", "tier2"):
        rows[f"llm.hosted_tiers.{tier}.backend"] = name
        rows[f"llm.hosted_tiers.{tier}.model"] = model
    async with sm() as session:
        for key, value in rows.items():
            await session.merge(Setting(key=key, value=value))
        await session.commit()


@pytest.mark.parametrize("circumstance", ["ready", "held", "one-run-local", "both"])
async def test_online_switch_notice_matches_worker(sm, route, circumstance):
    name, provider, hold_key, _, _ = route
    async with sm() as session:
        local = await load_settings_with_db(session)
    assert local.llm.mode == "local"
    await store(sm, route, ready=True, choice="both" if circumstance == "both" else "hosted")
    async with sm() as session:
        stored = await load_settings_with_db(session)
    follows = circumstance != "one-run-local"
    if circumstance == "held":
        credit.mark_out_of_credit(name, provider, hold_key)
    expected_hold = provider if circumstance == "held" else None
    assert tier_credit_hold(stored, "tier1") == expected_hold
    assert tier_credit_hold(stored, "tier2") == expected_hold
    worker = Worker(sm, LLMClient(local), local)
    worker.apply_settings(local, follows_stored=follows)
    resolved, _ = await worker._task_settings("t2", {})
    did_switch = resolved.llm.tiers["tier2"].backend == name
    assert did_switch is (circumstance == "ready")
    assert run_notice.picks_up_online(local, stored, follows) is did_switch


@pytest.mark.parametrize("case", ["stale", "named-local", "approval-restored"])
def test_api_queued_settings_keep_expected_paused_note(route, case, monkeypatch):
    explicit = case == "named-local"
    client = _fresh_app()

    async def seed(_session):
        await store(get_sessionmaker(), route, ready=False)

    _app_db(seed)
    response = client.post("/api/run/now", params={"mode": "local"} if explicit else {})
    assert response.status_code == 200
    assert response.json() == {"queued": True, "mode": "local"}
    fallback_reason = _app_db(load_settings_with_db).llm._fell_back
    assert fallback_reason
    if case == "approval-restored":
        async def approve(_session):
            await store(get_sessionmaker(), route, ready=True)
        _app_db(approve)
    expected_mode = "hosted" if case == "approval-restored" else "local"
    assert _app_db(load_settings_with_db).llm.mode == expected_mode
    note = ""
    original_apply = Worker.apply_settings
    reached_worker = False

    def capture_and_stop(worker, settings, *, online_approval=None, follows_stored=False):
        nonlocal note, reached_worker
        original_apply(worker, settings, online_approval=online_approval,
                       follows_stored=follows_stored)
        reached_worker = True
        note = worker.run_note or ""
        assert settings.llm.mode == "local"
        assert follows_stored is not explicit
        # Exercise the production queue consumer, before queue drains or provider I/O.
        raise asyncio.CancelledError

    monkeypatch.setattr(Worker, "apply_settings", capture_and_stop)
    monkeypatch.setattr(app_mod, "is_paused", lambda: False)

    async def resolve_one_cycle():
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(app_mod._worker_loop(asyncio.Event()), timeout=5)

    asyncio.run(resolve_one_cycle())
    assert reached_worker
    assert (fallback_reason in note, note == "") == (case == "stale", case != "stale")


@pytest.mark.parametrize("route", ["byok"], indirect=True)
async def test_status_keeps_hold_when_settings_snapshot_names_an_older_key(sm, route):
    from kestrel.web import hosted_flow

    name, provider, old_key, _, _ = route
    async with sm() as session:
        local = await load_settings_with_db(session)
    await store(sm, route, ready=True)
    async with sm() as session:
        stored = await load_settings_with_db(session)
    assert stored.llm.backends[name].api_key == old_key
    new_key = "fictional-replacement-key"
    credit.mark_out_of_credit(name, provider, new_key)

    assert run_notice.picks_up_online(local, stored, True)
    assert credit.held_provider(name, new_key) == provider
    assert "tier2" in hosted_flow.steps_sending(stored)
    assert credit.held_provider(name, new_key) == provider

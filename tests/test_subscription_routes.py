"""A live account does not authorize sending to a subscription the user just replaced."""

import asyncio

import pytest
import respx

from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Setting
from kestrel.llm import chatgpt_auth, chatgpt_plan, claude_cli, claude_plan, consent
from kestrel.llm.client import LLMClient, OnlineSendHeld
from kestrel.services.setting_overrides import load_settings_with_db
from tests.test_chatgpt_plan import ACCOUNT, API, MODEL, TOKEN, _complete, _events, _sealed
from tests.test_hosted_mode import _fresh_app


@pytest.mark.parametrize(("plan", "model"), [(claude_plan, "sonnet"), (chatgpt_plan, MODEL)])
@pytest.mark.parametrize("change", [
    "provider", "model", "unassign", "delete", "unchanged", "titles",
])
@respx.mock
def test_plan_reloads_the_saved_destination_before_handoff(monkeypatch, plan, model, change):
    _fresh_app()
    name = plan.backend_name(ACCOUNT)
    sent = []
    checked = []
    http = respx.post(f"{API}/responses").mock(return_value=_events(_complete('{"ok":true}')))

    async def switch():
        async with get_sessionmaker()() as s:
            if change == "provider":
                await consent.assign_step(s, "tier1", "frontier", model, online=True)
            elif change in ("model", "titles"):
                tier = "tier2" if change == "titles" else "tier1"
                await consent.assign_step(s, tier, name, "opus", online=True)
            elif change == "unassign":
                await consent.unassign_step(s, "tier1", online=True)
            elif change == "delete":
                await consent.remove_backend(s, name)
            await s.commit()
        checked.append(change)

    async def native(account, chosen, messages, schema, timeout_s, before_send):
        await switch()
        await before_send()
        sent.append((account, chosen))
        return '{"ok":true}', 9, 4

    async def token(account):
        await switch()
        return TOKEN

    monkeypatch.setattr(claude_plan, "connected", lambda account: account == ACCOUNT)
    monkeypatch.setattr(claude_cli, "complete", native)
    monkeypatch.setattr(chatgpt_auth, "connected", lambda account: account == ACCOUNT)
    monkeypatch.setattr(chatgpt_auth, "access_token", token)

    async def run():
        async with get_sessionmaker()() as s:
            await consent.save_backend(s, name, plan.backend(ACCOUNT).model_dump(
                by_alias=True, mode="json", exclude_none=True))
            from kestrel.config import HostedMode

            await consent.turn_on(s, "2026-10-01T00:00:00+00:00", HostedMode().disclosure_terms())
            for tier in ("tier1", "tier2"):
                await consent.assign_step(s, tier, name, model, online=True)
            s.add(Setting(key=consent.MODE_KEY, value="hosted"))
            s.add(Setting(key=consent.CHOICE_KEY, value="hosted"))
            await s.commit()
            old = await load_settings_with_db(s)
        assert old.llm.tiers["tier1"].backend == name
        if change == "titles":
            await _titles_changed_before_send(old)
            return
        call = LLMClient(old).complete(tier="tier1", messages=_sealed())
        if change == "unchanged":
            await call
        else:
            with pytest.raises(OnlineSendHeld):
                await call

    asyncio.run(run())
    assert checked == [change]
    assert len(sent) + http.call_count == int(change == "unchanged")


async def _titles_changed_before_send(old):
    """A stale confirmation cannot block a fresh Suggest again or spend a retry."""
    from sqlalchemy import select

    from kestrel.db.models import Task, TitleSuggestion
    from kestrel.services import online_consent, title_suggest
    from tests.test_title_suggestions import _seed_master

    sm = get_sessionmaker()
    await _seed_master(sm)
    async with sm() as s:
        route = await online_consent.online_route(s, old, "tier2")
        assert await title_suggest.request_title_suggestions(
            s, "manual", consent=online_consent.consent_payload(route),
        )
        await s.commit()
    await title_suggest.drain_title_suggestions(sm, LLMClient(old), old)
    async with sm() as s:
        task = (await s.scalars(select(Task).where(Task.type == title_suggest.TASK_TYPE))).one()
        assert not task.payload.get("send_started")
        assert task.status == "done" and task.retry_at is None and task.last_error is None
        assert not await s.scalar(select(TitleSuggestion))
        last = await s.get(Setting, title_suggest.LAST_RUN_KEY)
        assert last.value["status"] == "skipped_online"
        fresh = await load_settings_with_db(s)
        route = await online_consent.online_route(s, fresh, "tier2")
        assert route["model"] == "opus"
        assert await title_suggest.request_title_suggestions(
            s, "manual", consent=online_consent.consent_payload(route),
        )

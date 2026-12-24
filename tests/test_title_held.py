"""A job title suggestion held by an out-of-date online tick says so (D-UI-20311).

INVARIANT: nothing is sent while the tick is out of date, and the card never blames the
connection for a send Kestrel held. The stored rows, the real drain and the real model client are
used; only the network is closed (`wire` records every request that reaches it).
Threat model: accidents by a future contributor. Invented text only."""
from __future__ import annotations

import pytest
from sqlalchemy import select, update

from kestrel.config import get_settings
from kestrel.db.models import Quarantine, Setting, Task
from kestrel.errors import MODEL_UNREACHABLE, REFUSED_OFF
from kestrel.llm.client import LLMClient
from kestrel.llm.consent import CONSENT_DEST_KEY, CONSENT_KEY, ONLINE_OFF, destination_id
from kestrel.services import title_suggest as ts
from tests.test_online_send_gate import (  # noqa: F401 - wire and key are fixtures
    IN_USE,
    MODEL,
    NOT_IN_USE,
    _load,
    _online,
    _put,
    key,
    wire,
)
from tests.test_title_suggestions import _db, _seed_master, web  # noqa: F401 - web is a fixture

STALE = NOT_IN_USE["stale"]


async def _tier2_online(sm, **state) -> None:
    """Tier 2 itself names the online backend, so a stale tick does not move it back to a local
    model; the switch, tick and card rows as `state` says."""
    async with sm() as s:
        await s.merge(Setting(key="llm.tiers.tier2.backend", value="frontier"))
        await s.merge(Setting(key="llm.tiers.tier2.model", value=MODEL))
        await _put(s, **state)


async def _confirmed_run(sm) -> None:
    """Suggest again, confirmed for the online model while online was in use."""
    settings = await _load(sm)
    async with sm() as s:
        assert await ts.request_title_suggestions(s, "manual", consent={
            CONSENT_KEY: settings.llm.tiers["tier2"].model,
            CONSENT_DEST_KEY: destination_id(settings, "tier2"),
        })
        await s.commit()


async def _facts(sm) -> tuple[Task | None, dict, int]:
    async with sm() as s:
        task = (await s.execute(select(Task).where(Task.type == ts.TASK_TYPE))
                ).scalar_one_or_none()
        last = (await s.get(Setting, ts.LAST_RUN_KEY)).value
        rows = len((await s.execute(select(Quarantine))).scalars().all())
    return task, last, rows


def _card_says_held(page: str) -> None:
    assert f"{REFUSED_OFF} {ONLINE_OFF.split('. ', 1)[1]}".replace(">", "&gt;") in page
    assert "Code ONL-006" in page and "/help#" in page
    assert "Confirm below" not in page and "could not reach" not in page
    assert "could not finish" not in page


@pytest.mark.parametrize("state", ["stale", "off"])
@pytest.mark.parametrize("loaded", ["before", "after"])
def test_a_run_asked_for_by_hand_is_held_and_says_why(  # noqa: F811
    web, wire, key, loaded, state,  # noqa: F811
):
    """`loaded`: the worker read its settings before, or after, the tick went out of date."""
    async def go(sm):
        await _seed_master(sm)
        await _tier2_online(sm, **IN_USE)
        await _confirmed_run(sm)
        settings = await _load(sm)
        await _tier2_online(sm, **NOT_IN_USE[state])
        if loaded == "after":
            settings = await _load(sm)
        await ts.drain_title_suggestions(sm, LLMClient(settings), settings)
        return await _facts(sm)

    task, last, rows = _db(go)
    assert _online(wire) == []
    assert (task.status, task.last_error, last["status"], rows) == (
        "done", None, "skipped_online", 0)
    _card_says_held(web.get("/profile/title-suggestions").text)


def test_a_scheduled_run_is_held_and_says_why(web, wire, key):  # noqa: F811
    async def go(sm):
        await _seed_master(sm)
        await _tier2_online(sm, **STALE)
        assert await ts.maybe_request(sm, force=True) is False
        return await _facts(sm)

    task, last, rows = _db(go)
    assert (task, last["status"], rows, _online(wire)) == (None, "skipped_online", 0, [])
    _card_says_held(web.get("/profile/title-suggestions").text)


def test_a_network_failure_says_so_and_its_retry_is_held(web, wire, key):  # noqa: F811
    async def fail(sm):
        await _seed_master(sm)
        await _tier2_online(sm, **IN_USE)
        await _confirmed_run(sm)
        settings = await _load(sm)
        await ts.drain_title_suggestions(sm, LLMClient(settings), settings)
        return await _facts(sm)

    task, last, _rows = _db(fail)
    sent = len(_online(wire))
    assert sent > 0  # a real try, and the network was closed
    assert MODEL_UNREACHABLE in task.last_error and last["status"] == "error"
    assert task.status == "pending"

    async def retry(sm):
        await _tier2_online(sm, **STALE)
        async with sm() as s:  # its wait is over
            await s.execute(update(Task).values(retry_at=None))
            await s.commit()
        settings = await _load(sm)
        await ts.drain_title_suggestions(sm, LLMClient(settings), settings)
        return await _facts(sm)

    task, last, rows = _db(retry)
    assert len(_online(wire)) == sent  # the retry sent nothing
    assert (task.status, last["status"], rows) == ("done", "skipped_online", 0)
    _card_says_held(web.get("/profile/title-suggestions").text)


def test_once_the_tick_is_current_the_card_asks_for_the_confirmation(web):  # noqa: F811
    async def go(sm):
        await _seed_master(sm)
        await _tier2_online(sm, **STALE)
        await ts.maybe_request(sm, force=True)
        await _tier2_online(sm, **IN_USE)

    _db(go)
    page = web.get("/profile/title-suggestions").text
    assert "Confirm below, then press Suggest again" in page and "ONL-006" not in page


async def test_the_client_types_its_refusal_so_no_step_reads_it_as_a_failed_connection():
    """The shared cause: every guarded call gets the refusal, not a guess from its words."""
    from kestrel.llm.consent import SWITCHED_OFF_REFUSAL
    from kestrel.llm.guard import run_prompt
    from kestrel.llm.prompts import load_prompt
    from tests._crawl_support import stale_terms

    settings = get_settings().model_copy(deep=True)
    settings.llm.tiers["tier2"].backend = "frontier"
    hosted = settings.llm.hosted_mode
    hosted.enabled, hosted.acknowledged_at = True, "2026-10-01T00:00:00+00:00"
    hosted.acknowledged_terms = stale_terms()
    ask = [{"role": "user", "content": "An invented question."}]
    result = await run_prompt(LLMClient(settings), load_prompt(ts.PROMPT), ask, seal=None)
    assert (result.ok, result.refused, result.egressed) == (False, True, False)
    assert result.error == SWITCHED_OFF_REFUSAL

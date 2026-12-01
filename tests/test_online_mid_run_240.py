"""Online models turned on while a run is working (#240, owner item 42).

The run picks the change up at the NEXT role; turned off again, the next role is local again.
Invariant: nothing goes to an online model unless, at that moment, online models are switched on,
the disclosure tick is current and the stored choice is Online or Both (the one gate,
setup_state.online_send_held), including after a mid-run switch. Named cases:
(a) a run that began local, online turned on: the next Tier 2 role goes online (counted at a
    mocked provider);
(b) then turned off again: the next role is local, not refused and not sent;
(c) turned on with a stale disclosure tick: stays local;
(d) a run the person asked to be local for this run only: stays local;
(e) On this computer chosen while the switch is on: stays local;
(f) a Score again on a named local model: stays on it.
Every model call is mocked; nothing reaches the network."""

from __future__ import annotations

from typing import Any

import pytest

from kestrel.config import HostedMode
from kestrel.db.models import Setting
from kestrel.llm.client import LLMClient
from kestrel.pipeline.worker import Worker, _tier_external
from kestrel.services.setting_overrides import load_settings_with_db

_ACK = "2026-10-12T10:00:00+00:00"
_MODEL = "vendor/invented-online-model"
_OR_CHAT = "https://openrouter.ai/api/v1/chat/completions"


def _online_rows(*, choice: str = "hosted", terms: Any = None) -> dict[str, Any]:
    """The setting rows Settings writes when the person turns online models on and chooses
    Online model (or `choice`), with the disclosure ticked on today's terms unless `terms`."""
    rows: dict[str, Any] = {
        "llm.hosted_mode.enabled": True,
        "llm.hosted_mode.acknowledged_at": _ACK,
        "llm.hosted_mode.acknowledged_terms": (
            HostedMode().disclosure_terms() if terms is None else terms
        ),
        "llm.mode": choice if choice in ("hosted", "both") else "local",
        "setup.run_choice": choice,
    }
    for tier in ("tier1", "tier2"):
        rows[f"llm.hosted_tiers.{tier}.backend"] = "frontier"
        rows[f"llm.hosted_tiers.{tier}.model"] = _MODEL
    return rows


async def _write(sm, rows: dict[str, Any]) -> None:
    async with sm() as s:
        for key, value in rows.items():
            await s.merge(Setting(key=key, value=value))
        await s.commit()


async def _local_worker(sm, *, follows_stored: bool = True) -> Worker:
    """A worker on the stored settings as a run began: nothing online is set up yet."""
    async with sm() as s:
        local = await load_settings_with_db(s)
    assert local.llm.mode == "local"
    assert not _tier_external(local, "tier2")
    worker = Worker(sm, LLMClient(local), local)
    worker.apply_settings(local, follows_stored=follows_stored)
    return worker


# ---- (a) on mid-run: the next role goes online ---------------------------------------------------
async def test_online_turned_on_mid_run_reaches_the_next_role(sm):
    worker = await _local_worker(sm)
    switches: list[Any] = []
    worker.on_switch = switches.append
    await _write(sm, _online_rows())
    settings, client = await worker._task_settings("t2", {})
    assert _tier_external(settings, "tier2")
    assert settings.llm.tiers["tier2"].model == _MODEL
    assert getattr(client, "settings", None) is settings  # a per-task client, not the shared one
    assert not _tier_external(worker._client.settings, "tier2")  # the shared client unchanged
    assert worker.run_note == "Switched to online models; the rest of this run scores online."
    assert switches == [settings]


async def test_both_chosen_mid_run_moves_only_the_full_review(sm):
    worker = await _local_worker(sm)
    await _write(sm, _online_rows(choice="both"))
    t1, _ = await worker._task_settings("t1", {})
    t2, _ = await worker._task_settings("t2", {})
    assert not _tier_external(t1, "tier1")  # Both: the quick screen stays on this computer
    assert _tier_external(t2, "tier2")


# ---- (b) off again: the next role is local -------------------------------------------------------
async def test_turned_off_again_the_next_role_is_local(sm):
    worker = await _local_worker(sm)
    switches: list[Any] = []
    worker.on_switch = switches.append
    await _write(sm, _online_rows())
    online, _ = await worker._task_settings("t2", {})
    assert _tier_external(online, "tier2")
    await _write(sm, {"llm.hosted_mode.enabled": False})
    settings, client = await worker._task_settings("t2", {})
    assert settings is worker._settings
    assert client is worker._client
    assert not _tier_external(settings, "tier2")
    assert worker.run_note == "Switched to your computer; the rest of this run scores locally."
    assert switches == [online, None]


# ---- (c) to (f): stays local ---------------------------------------------------------------------
async def test_a_stale_disclosure_tick_keeps_the_run_local(sm):
    worker = await _local_worker(sm)
    await _write(sm, _online_rows(terms={"invented": "older terms"}))
    settings, _ = await worker._task_settings("t2", {})
    assert not _tier_external(settings, "tier2")
    assert worker._switched is None
    assert worker.run_note is None


async def test_a_run_asked_to_be_local_stays_local(sm):
    worker = await _local_worker(sm, follows_stored=False)
    await _write(sm, _online_rows())
    settings, client = await worker._task_settings("t2", {})
    assert settings is worker._settings
    assert client is worker._client


async def test_on_this_computer_chosen_keeps_the_run_local(sm):
    """On this computer chosen while the switch is on, the stored mode row still saying online:
    the one gate for online sends (online_send_held) is what keeps the run local."""
    worker = await _local_worker(sm)
    rows = _online_rows(choice="local")
    rows["llm.mode"] = "hosted"
    await _write(sm, rows)
    settings, _ = await worker._task_settings("t2", {})
    assert not _tier_external(settings, "tier2")
    assert worker._switched is None
    assert worker.run_note is None  # never announced as a switch either way


async def test_a_score_again_on_a_named_local_model_stays_on_it(sm):
    worker = await _local_worker(sm)
    await _write(sm, _online_rows())
    local_model = worker._settings.llm.tiers["tier2"].model
    payload = {"model_override": {"backend": "ollama", "model": local_model}}
    settings, _ = await worker._task_settings("t2", payload)
    assert not _tier_external(settings, "tier2")
    assert worker._switched is None


async def test_an_online_model_out_of_credit_keeps_the_role_here(sm, monkeypatch):
    """Online turned on while its key is on hold as out of credit (D-LLM-8): the next role keeps
    scoring on this computer rather than spending a try on a send that cannot be paid for."""
    from kestrel.llm import credit

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    worker = await _local_worker(sm)
    await _write(sm, _online_rows())
    credit.mark_out_of_credit("frontier", "OpenRouter", "sk-or-invented")
    try:
        settings, _ = await worker._task_settings("t2", {})
    finally:
        credit.clear("frontier")
    assert not _tier_external(settings, "tier2")
    assert worker._switched is None


# ---- (a) counted at the provider ---------------------------------------------------------------
async def test_the_next_full_review_is_sent_to_the_online_model(sm, monkeypatch):
    """A run began on this computer with one role waiting for the full review; the person turns
    online on (switch, tick, Online model chosen). The role is sent to the online provider,
    counted at the mock, and nothing reaches the local engine."""
    import httpx
    import respx
    from httpx import Response

    from kestrel.pipeline import worker as worker_mod
    from kestrel.pipeline.tier2 import handle_t2
    from kestrel.pipeline.worker import TierStats
    from kestrel.queue.queue import TaskQueue
    from tests.pipeline_fakes import _p2
    from tests.test_hosted_mode import _seed

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    opp_id = await _seed(sm, stage="t1_pass", with_map=False)
    worker = await _local_worker(sm)

    async def _engine_ready(settings):  # the local engine answers with every model present
        models = [str(t.model) for t in settings.llm.tiers.values() if t.model]
        return ("0.0-invented", models)

    monkeypatch.setattr(worker_mod, "_engine_probe_for", _engine_ready)
    await TaskQueue(sm).enqueue("t2", {"opportunity_id": opp_id})
    await _write(sm, _online_rows())

    with respx.mock(assert_all_called=False) as mock:
        online = mock.post(_OR_CHAT).mock(return_value=Response(200, json={
            "choices": [{"message": {"content": _p2(None)}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        }))
        local = mock.route(host="127.0.0.1").mock(return_value=Response(500))
        local_name = mock.route(host="localhost").mock(return_value=Response(500))
        async with httpx.AsyncClient() as http:
            worker._client = LLMClient(worker._settings, http=http)
            await worker.drain_tier("t2", 1, handle_t2, TierStats())
    assert online.call_count == 1
    assert local.call_count == 0 and local_name.call_count == 0


# ---- the fallback is said, never silent ----------------------------------------------------------
async def test_a_stored_online_choice_that_falls_back_says_why(sm):
    from kestrel.config import HOSTED_DISCLOSURE_CHANGED

    await _write(sm, _online_rows(terms={"invented": "older terms"}))
    async with sm() as s:
        settings = await load_settings_with_db(s)
    assert settings.llm.mode == "local"
    worker = Worker(sm, LLMClient(settings), settings)
    worker.apply_settings(settings, follows_stored=True)
    assert worker.run_note == (
        "Online models could not be used, so this run scores on this computer: "
        f"{HOSTED_DISCLOSURE_CHANGED}."
    )


async def test_online_switched_off_by_the_person_is_not_a_fallback(sm):
    rows = _online_rows()
    rows["llm.hosted_mode.enabled"] = False
    await _write(sm, rows)
    async with sm() as s:
        settings = await load_settings_with_db(s)
    worker = Worker(sm, LLMClient(settings), settings)
    worker.apply_settings(settings, follows_stored=True)
    assert settings.llm.mode == "local"
    assert worker.run_note is None


@pytest.mark.parametrize("mark", ["Switched to online models", "Online models could not be used"])
def test_the_runs_page_shows_the_run_note(mark):
    from kestrel.db.models import Run
    from kestrel.web.pages.runs_page import status_of

    note = f"{mark}; invented detail."
    run = Run(name="pipeline", status="done", counts={"scrape": {"completed": 2}}, notes=note)
    assert status_of(run)["why"] == note


# ---- which runs follow the stored choice ---------------------------------------------------------
async def test_only_a_run_with_no_mode_named_follows_the_stored_choice(sm):
    """Codex round 1, defect 1: This run only: local, named while On this computer is also the
    stored choice, is an explicit one-run choice and must never pick up online models mid-run.
    Only a Run now that names no mode (the tray, the API, Run now on the stored choice) follows
    the stored choice. A queued row from before the mark existed counts as explicit."""
    from kestrel.services.setting_overrides import (
        PENDING_RUN_MODE_KEY,
        queue_run_mode,
        take_run_request,
    )
    from kestrel.web.app import run_follows_stored_choice

    assert run_follows_stored_choice({})  # nothing queued: the scheduled run
    async with sm() as s:
        await queue_run_mode(s, "local")  # This run only: local (the person named it)
        await s.commit()
        assert not run_follows_stored_choice(await take_run_request(s))
        await queue_run_mode(s, "local", explicit=False)  # Run now, no mode named
        await s.commit()
        assert run_follows_stored_choice(await take_run_request(s))
        await s.merge(Setting(key=PENDING_RUN_MODE_KEY, value="local"))  # an older queued row
        await s.commit()
    async with sm() as s:
        assert not run_follows_stored_choice(await take_run_request(s))


# ---- Codex round 1, defect 2: stamped and local-only tasks are never switched ----------------
async def test_a_task_with_its_own_approval_stamp_is_never_switched(sm):
    worker = await _local_worker(sm)
    await _write(sm, _online_rows())
    payload = {"online_approval": {"tier2": {"backend": "ollama", "model": "invented"}}}
    settings, client = await worker._task_settings("t2", payload)
    assert not _tier_external(settings, "tier2")
    assert client is worker._client
    assert worker._switched is None and worker.run_note is None


async def test_a_local_only_role_is_scored_here_not_switched_and_held(sm, monkeypatch):
    """A background-lane role is local only. Online turned on mid-run must not switch it to an
    online client (which the local-only guard then defers): it is scored on this computer."""
    import httpx
    import respx
    from httpx import Response

    from kestrel.db.models import Task
    from kestrel.pipeline import lane
    from kestrel.pipeline import worker as worker_mod
    from kestrel.pipeline.tier2 import handle_t2
    from kestrel.pipeline.worker import TierStats
    from kestrel.queue.queue import TaskQueue
    from tests.pipeline_fakes import _p2
    from tests.test_hosted_mode import _seed

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    opp_id = await _seed(sm, stage="t1_pass", with_map=False)
    worker = await _local_worker(sm)

    async def _engine_ready(settings):
        return ("0.0-invented", [str(t.model) for t in settings.llm.tiers.values() if t.model])

    monkeypatch.setattr(worker_mod, "_engine_probe_for", _engine_ready)
    await TaskQueue(sm).enqueue("t2", {"opportunity_id": opp_id, lane.LOCAL_ONLY: True})
    await _write(sm, _online_rows())
    reply = {"choices": [{"message": {"content": _p2(None)}}],
             "usage": {"prompt_tokens": 50, "completion_tokens": 10}}
    with respx.mock(assert_all_called=False) as mock:
        online = mock.post(_OR_CHAT).mock(return_value=Response(200, json=reply))
        local = mock.route(host="127.0.0.1").mock(return_value=Response(200, json=reply))
        async with httpx.AsyncClient() as http:
            worker._client = LLMClient(worker._settings, http=http)
            stats = TierStats()
            await worker.drain_tier("t2", 1, handle_t2, stats)
    assert online.call_count == 0
    assert local.call_count >= 1
    assert stats.held == 0
    async with sm() as s:
        from sqlalchemy import select

        task = (await s.execute(select(Task).where(Task.type == "t2"))).scalars().one()
    assert task.status == "done"


# ---- Codex round 2 (owner item 82): an EMPTY approval stamp is a stamp, never a stuck task ------
async def test_an_empty_approval_stamp_runs_here_and_is_never_stuck(sm, monkeypatch):
    """An empty stamp is what a Local run writes ("approves no online destination"). Online turned
    on mid-run must not switch it to an online client, where the destination check would hold it
    pending with no call at all: a real drain scores it on this computer and nothing goes online."""
    import httpx
    import respx
    from httpx import Response
    from sqlalchemy import select

    from kestrel.db.models import Task
    from kestrel.pipeline import worker as worker_mod
    from kestrel.pipeline.tier2 import handle_t2
    from kestrel.pipeline.worker import TierStats
    from kestrel.queue.queue import TaskQueue
    from kestrel.services.online_consent import APPROVAL_KEY
    from tests.pipeline_fakes import _p2
    from tests.test_hosted_mode import _seed

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    opp_id = await _seed(sm, stage="t1_pass", with_map=False)
    worker = await _local_worker(sm)

    async def _engine_ready(settings):
        return ("0.0-invented", [str(t.model) for t in settings.llm.tiers.values() if t.model])

    monkeypatch.setattr(worker_mod, "_engine_probe_for", _engine_ready)
    await TaskQueue(sm).enqueue("t2", {"opportunity_id": opp_id, APPROVAL_KEY: {}})
    await _write(sm, _online_rows())
    reply = {"choices": [{"message": {"content": _p2(None)}}],
             "usage": {"prompt_tokens": 50, "completion_tokens": 10}}
    with respx.mock(assert_all_called=False) as mock:
        online = mock.post(_OR_CHAT).mock(return_value=Response(200, json=reply))
        local = mock.route(host="127.0.0.1").mock(return_value=Response(200, json=reply))
        async with httpx.AsyncClient() as http:
            worker._client = LLMClient(worker._settings, http=http)
            stats = TierStats()
            await worker.drain_tier("t2", 1, handle_t2, stats)
    assert online.call_count == 0
    assert local.call_count >= 1
    assert stats.held == 0
    async with sm() as s:
        task = (await s.execute(select(Task).where(Task.type == "t2"))).scalars().one()
    assert task.status == "done", (task.status, task.last_error)

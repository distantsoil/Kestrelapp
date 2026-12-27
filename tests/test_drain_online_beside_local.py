"""An online model's tasks do not wait for this computer's queue, nor the reverse (D-LLM-39404).

The worker, its queue and its lease filters are the real ones; the handler is a stand-in that
records what runs at the same moment. Within one step only: two models on this computer still
never overlap, and nothing here reaches a model."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from kestrel.db.models import Setting, Task
from kestrel.llm.client import LLMClient
from kestrel.llm.consent import approval_for, settings_with_override
from kestrel.pipeline._shared import HandlerOutcome
from kestrel.pipeline.worker import TierStats, Worker
from tests.test_out_of_credit import _two_group_settings
from tests.test_score_again import _opp

ONLINE = {"backend": "frontier", "model": "some-model"}
LOCAL = {"backend": "local", "model": "kestrel-tier3"}


def _settings(monkeypatch, configured: str, task_type: str = "t2") -> Any:
    s = _two_group_settings(monkeypatch)  # online models in use
    if configured == "online":
        tier = {"t1": "tier1", "t2": "tier2"}[task_type]
        s.llm.tiers[tier] = s.llm.tiers[tier].model_copy(update=ONLINE)
    return s


async def _queue(sm, settings: Any, task_type: str, override: dict | None = None) -> int:
    """Queue one task; an override is a confirmed Score again."""
    tier = {"t1": "tier1", "t2": "tier2"}[task_type]
    oid = await _opp(sm, stage="t0_pass" if task_type == "t1" else "t1_pass")
    payload: dict = {"opportunity_id": oid}
    if override is not None:
        run = settings_with_override(settings, tier, override)
        payload |= {"model_override": override, "rescore": True,
                    "online_approval": approval_for(run, (tier,))}
    async with sm() as s:
        s.add(Task(type=task_type, payload=payload))
        await s.commit()
    return oid


async def _rows(sm) -> list[tuple[str, int]]:
    async with sm() as s:
        return [(t.status, t.attempts)
                for t in (await s.execute(select(Task).order_by(Task.id))).scalars()]


@pytest.mark.parametrize("task_type", ["t1", "t2"])
@pytest.mark.parametrize(("configured", "pick"), [("local", ONLINE), ("online", LOCAL)])
async def test_a_score_again_starts_while_the_other_queue_is_still_running(
    sm, monkeypatch, task_type, configured, pick
):
    """Queued after the drain began, as a press during a run is."""
    settings = _settings(monkeypatch, configured, task_type)
    tier = {"t1": "tier1", "t2": "tier2"}[task_type]
    usual = settings.llm.tiers[tier].model
    for _ in range(3):
        await _queue(sm, settings, task_type)
    ran: list[tuple[int, str]] = []
    picked_ran = asyncio.Event()
    waited: list[bool] = []
    asked: list[int] = []

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        model = s.llm.tiers[tier].model
        ran.append((opportunity_id, model))
        if model == pick["model"]:
            picked_ran.set()
        elif not asked:
            asked.append(await _queue(sm, settings, task_type, pick))
            try:
                await asyncio.wait_for(picked_ran.wait(), 20)
                waited.append(True)
            except TimeoutError:
                waited.append(False)
        return HandlerOutcome("t1_reject" if task_type == "t1" else "t2_done", 1)

    stats = TierStats()
    await Worker(sm, LLMClient(settings), settings).drain_tier(task_type, 1, handler, stats)
    assert waited == [True]
    assert dict(ran)[asked[0]] == pick["model"]
    assert [m for _o, m in ran].count(usual) == 3 and len(ran) == 4  # each once, on its own model
    assert (stats.completed, stats.errors) == (4, 0)
    assert await _rows(sm) == [("done", 1)] * 4


async def test_two_models_on_this_computer_never_overlap(sm, monkeypatch):
    settings = _settings(monkeypatch, "local")
    usual = settings.llm.tiers["tier2"].model
    for override in (None, LOCAL, ONLINE, None, LOCAL, ONLINE):
        await _queue(sm, settings, "t2", override)
    now: list[str] = []
    together: set[frozenset[str]] = set()

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        model = s.llm.tiers["tier2"].model
        now.append(model)
        together.add(frozenset(now))
        await asyncio.sleep(0.2)
        together.add(frozenset(now))
        now.remove(model)
        return HandlerOutcome("t2_done", 1)

    stats = TierStats()
    await Worker(sm, LLMClient(settings), settings).drain_tier("t2", 2, handler, stats)
    assert stats.completed == 6
    assert not [t for t in together if {usual, LOCAL["model"]} <= t]
    assert [t for t in together if ONLINE["model"] in t and len(t) == 2]  # it did run beside one


async def test_a_cancelled_drain_leaves_nothing_running(sm, monkeypatch):
    settings = _settings(monkeypatch, "local")
    await _queue(sm, settings, "t2")
    await _queue(sm, settings, "t2", ONLINE)
    both = asyncio.Event()
    started: list[str] = []
    ended: list[str] = []

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        model = s.llm.tiers["tier2"].model
        started.append(model)
        if len(started) == 2:
            both.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(model)

    drain = asyncio.create_task(
        Worker(sm, LLMClient(settings), settings).drain_tier("t2", 1, handler, TierStats()))
    try:
        await asyncio.wait_for(both.wait(), 20)
    finally:
        drain.cancel()
        results = await asyncio.gather(drain, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert sorted(ended) == sorted(started) and len(ended) == 2


async def test_a_stop_ends_both_queues_after_the_tasks_in_hand(sm, monkeypatch):
    settings = _settings(monkeypatch, "local")
    for override in (None, None, ONLINE, ONLINE):
        await _queue(sm, settings, "t2", override)
    worker = Worker(sm, LLMClient(settings), settings)
    both = asyncio.Event()
    started: list[str] = []

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        started.append(s.llm.tiers["tier2"].model)
        if len(started) == 2:
            worker._stop.set()
            both.set()
        await asyncio.wait_for(both.wait(), 20)
        return HandlerOutcome("t2_done", 1)

    stats = TierStats()
    await worker.drain_tier("t2", 1, handler, stats)
    assert len(started) == 2 and stats.completed == 2
    assert sorted(await _rows(sm)) == [("done", 1)] * 2 + [("pending", 0)] * 2


async def test_an_online_pick_that_falls_back_waits_its_turn_on_this_computer(sm, monkeypatch):
    """Online models are switched off after the drain took its settings: the picks run on the
    configured model instead, and never beside this computer's own queue."""
    settings = _settings(monkeypatch, "local")
    usual = settings.llm.tiers["tier2"].model
    for override in (None, ONLINE, LOCAL, ONLINE):
        await _queue(sm, settings, "t2", override)
    async with sm() as s:
        s.add(Setting(key="llm.hosted_mode.enabled", value=False))
        await s.commit()
    now = peak = 0
    ran: list[str] = []

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        nonlocal now, peak
        now += 1
        peak = max(peak, now)
        ran.append(s.llm.tiers["tier2"].model)
        await asyncio.sleep(0.3)
        now -= 1
        return HandlerOutcome("t2_done", 1)

    stats = TierStats()
    await Worker(sm, LLMClient(settings), settings).drain_tier("t2", 1, handler, stats)
    assert sorted(ran) == sorted([usual] * 3 + [LOCAL["model"]])
    assert peak == 1
    assert await _rows(sm) == [("done", 1)] * 4


async def test_a_look_for_new_tasks_that_fails_does_not_cut_off_the_work_in_hand(sm, monkeypatch):
    from sqlalchemy.exc import OperationalError

    settings = _settings(monkeypatch, "local")
    await _queue(sm, settings, "t2")
    monkeypatch.setattr("kestrel.pipeline.worker._SIDE_POLL_S", 0.05)
    worker = Worker(sm, LLMClient(settings), settings)
    look = worker._model_groups
    started, failed = asyncio.Event(), asyncio.Event()

    async def locked_while_working(*args, **kw):
        if started.is_set() and not failed.is_set():
            failed.set()
            raise OperationalError("select", {}, Exception("database is locked"))
        return await look(*args, **kw)

    monkeypatch.setattr(worker, "_model_groups", locked_while_working)

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        started.set()
        await asyncio.wait_for(failed.wait(), 20)
        await asyncio.sleep(0.2)  # the drain has seen the failure by now
        return HandlerOutcome("t2_done", 1)

    stats = TierStats()
    await worker.drain_tier("t2", 1, handler, stats)
    assert (stats.completed, stats.errors) == (1, 0)
    assert await _rows(sm) == [("done", 1)]


# ------------------------------------------------------ which address belongs to which side
async def _ran_together(sm, settings: Any, pick: dict) -> bool:
    """Whether the real drain ran `pick`'s model beside this computer's own model."""
    usual = settings.llm.tiers["tier2"].model
    for override in (None, pick, None, pick):
        await _queue(sm, settings, "t2", override)
    now: list[str] = []
    together: set[frozenset[str]] = set()

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        model = s.llm.tiers["tier2"].model
        now.append(model)
        together.add(frozenset(now))
        await asyncio.sleep(0.2)
        together.add(frozenset(now))
        now.remove(model)
        return HandlerOutcome("t2_done", 1)

    stats = TierStats()
    worker = Worker(sm, LLMClient(settings), settings)
    beside = any(online for _, _, online in await worker._model_groups("t2"))
    await worker.drain_tier("t2", 1, handler, stats)
    assert (stats.completed, stats.held, stats.errors) == (4, 0, 0)
    assert {m for t in together for m in t} == {usual, pick["model"]}
    ran = frozenset({usual, pick["model"]}) in together
    assert ran is beside  # a model that waits is not leased on the online side either
    return ran


async def test_a_service_of_your_own_on_this_computer_waits_for_the_local_model(sm, monkeypatch):
    """It counts as online for consent whatever its address, but it uses this computer's memory."""
    from kestrel.llm import providers as prov
    from kestrel.services import other_service as svc

    here = "http://127.0.0.1:1234/v1"
    prov.write_secret(svc.URL_ENV, here)
    prov.write_secret(svc.KEY_ENV, "invented-key-123456789")
    prov.write_secret("OTHER_SERVICE_ACCEPTED_SECRET", here)
    settings = svc.apply(_settings(monkeypatch, "local"))
    assert settings.llm.backends["other"].external
    own = {"backend": "other", "model": "invented-studio-model"}
    assert await _ran_together(sm, settings, own) is False


@pytest.mark.parametrize(("address", "beside"), [
    ("http://127.0.0.1:1234/v1", False),
    ("http://localhost:1234/v1", False),
    ("http://[::1]:1234/v1", False),
    ("http://192.168.1.50:1234/v1", False),
    ("http://127.1:1234/v1", False),  # another spelling of this computer
    ("http://0.0.0.0:1234/v1", False),
    ("http://invented-box:1234/v1", False),  # a bare name says nothing of where it is
    ("http://invented-box.local:1234/v1", False),
    ("https://api.openmodel.ai/v1", True),
    ("https://8.8.8.8/v1", True),
])
async def test_only_an_address_on_the_internet_runs_beside_the_local_model(
    sm, monkeypatch, address, beside
):
    settings = _settings(monkeypatch, "local")
    settings.llm.backends["frontier"] = settings.llm.backends["frontier"].model_copy(
        update={"base_url": address})
    assert settings.llm.backends["frontier"].external
    assert await _ran_together(sm, settings, ONLINE) is beside


# ---------------------------------------------------------- a stop while a pick waits its turn
@pytest.mark.parametrize("how", ["stop", "pause"])
async def test_a_fallen_back_pick_that_waits_does_not_start_after_a_stop(sm, monkeypatch, how):
    """Already leased and waiting for the local queue: handed back as it was, its try kept."""
    settings = _settings(monkeypatch, "local")
    for override in (None, None, ONLINE, ONLINE, ONLINE):
        await _queue(sm, settings, "t2", override)
    async with sm() as s:
        s.add(Setting(key="llm.hosted_mode.enabled", value=False))
        await s.commit()
        before = {t.id: t.payload for t in (await s.execute(select(Task))).scalars()}
    halted = asyncio.Event()
    worker = Worker(sm, LLMClient(settings), settings,
                    **({"stop": halted} if how == "stop" else {"paused": halted.is_set}))
    leased_online = asyncio.Event()
    lease = worker._queue.lease

    async def watched(wid, **kw):
        task = await lease(wid, **kw)
        if task is not None and "online" in wid:
            leased_online.set()
        return task

    monkeypatch.setattr(worker._queue, "lease", watched)
    after: list[int] = []

    async def handler(sm_, client, s, *, opportunity_id, **_kw):
        if halted.is_set():
            after.append(opportunity_id)
        await asyncio.wait_for(leased_online.wait(), 20)
        await asyncio.sleep(0.3)  # the pick is now waiting its turn
        halted.set()
        return HandlerOutcome("t2_done", 1)

    stats = TierStats()
    await worker.drain_tier("t2", 3, handler, stats)
    assert leased_online.is_set() and after == []
    async with sm() as s:
        rows = list((await s.execute(select(Task).order_by(Task.id))).scalars())
    picks = [t for t in rows if (t.payload or {}).get("model_override")]
    assert [(t.status, t.attempts, t.worker_id, t.last_error) for t in picks] == [
        ("pending", 0, None, None)] * 3
    # The lease adds only its mark that nothing was sent (D-QUEUE-40021).
    assert [{k: v for k, v in t.payload.items() if (k, v) != ("send_started", False)}
            for t in picks] == [before[t.id] for t in picks]
    assert not [t for t in rows if t.status == "leased"] and stats.errors == 0

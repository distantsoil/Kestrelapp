"""The stored pre_score correction for pay Kestrel cannot compare (issue 319, change 2).

Before change 1 a role whose pay was posted in another currency, or whose dollars were assumed,
got Tier 0's `comp_above_target` weight as if the figure were stated US dollars. Migration 0045
recorded every kept role's stored pre_score once (a JSON map, role id as text to the value). The
correction takes that share back out of exactly the recorded roles still at their recorded value,
once, moves the queued tasks whose priority came from it, and never touches a stage, a reason or
a set-aside role. Each test writes the record itself, as 0045 does, and pins the day through
`prescore._today`. Invented data only; no model, no network."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
from datetime import date

import pytest
from sqlalchemy import select, text

from kestrel import paths
from kestrel.config import get_settings
from kestrel.db.models import Opportunity, Setting, Source, Task
from kestrel.pinned_day import pinned_today
from kestrel.pipeline.profile import load_profile
from kestrel.pipeline.tier0 import evaluate_tier0, run_tier0_batch
from kestrel.rules import helpers

pytestmark = pytest.mark.usefixtures("example_operator_profile")

RECORD = "tier0_pay_share.pre_score"
DONE = "tier0_prescore.d_score_921"
DAY = date(2026, 3, 10)
SHARE = 1.0  # comp_above_target's weight in the shipped filters.yml

_ROLE = dict(
    track="employment", opp_type="job_posting", title="Operations Analyst",
    remote_type="remote", country="US", seen_count=1, ghost_score=0.1, comp_min=85_000.0,
    comp_max=95_000.0, comp_currency="GBP", comp_currency_known=True, comp_interval="year",
    comp_interval_known=True, comp_source="structured",
    description_md="Builds weekly warehouse reports for a small planning team.",
)
_USD = dict(comp_currency="USD", comp_currency_known=True)
_NO_FIGURE = dict(comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
                  comp_interval=None, comp_interval_known=None, comp_source="none")


def _filters() -> dict:
    return helpers.load_filters(str(paths.config_file("filters.yml")))


def _eval(fields: dict, *, skip_blockers: bool = True):
    """Tier 0 on a transient copy of the role (never added to a session), on the pinned day."""
    opp = Opportunity(**fields)
    with pinned_today(DAY):
        return evaluate_tier0(
            opp=opp, org=None, profile=load_profile(fields["track"]),
            source=Source(track=fields["track"], kind="greenhouse", name="b", enabled=True),
            settings=get_settings(), filters=_filters(), track=fields["track"],
            skip_blockers=skip_blockers,
        )


def _stored(**kw) -> float:
    """What Tier 0 gave the role before change 1: the same role as stated US dollars."""
    result = _eval({**_ROLE, **kw, **_USD})
    assert "comp_above_target" in result.soft_hits  # the stored value carries the pay share
    return result.pre_score


def _less_share(value: float) -> float:
    return round(value - SHARE, 4)


def _pin(monkeypatch):
    """The new module, imported inside each test, with its day pinned."""
    from kestrel.pipeline import prescore

    monkeypatch.setattr(prescore, "_today", lambda: DAY)
    return prescore


async def _source(sm) -> int:
    async with sm() as s:
        src = Source(track="employment", kind="greenhouse", name="b", enabled=True)
        s.add(src)
        await s.commit()
        return src.id


async def _add(sm, src_id: int, name: str, **kw) -> int:
    async with sm() as s:
        o = Opportunity(source_id=src_id, external_id=name, **{**_ROLE, **kw})
        s.add(o)
        await s.commit()
        return o.id


async def _record(sm, values: dict[int, float]) -> None:
    """The record as migration 0045 writes it: role id as text to the stored value."""
    async with sm() as s:
        s.add(Setting(key=RECORD, value={str(k): v for k, v in values.items()}))
        await s.commit()


async def _opp(sm, oid: int) -> Opportunity:
    async with sm() as s:
        return await s.get(Opportunity, oid)


async def _rows(sm, sql: str) -> list[tuple]:
    async with sm() as s:
        return [tuple(r) for r in (await s.execute(text(sql))).all()]


def _approx(value: float):
    return pytest.approx(value, abs=1e-6)


def test_the_shared_names():
    from kestrel.pipeline import prescore

    assert (prescore.TASK_TYPE, prescore.DONE_KEY, prescore.RECORD_KEY) == (
        "t0_prescore", DONE, RECORD)


# --------------------------------------------------------------------------------- P-1
async def test_kept_roles_lose_exactly_the_pay_share_and_keep_stage_and_reason(sm, monkeypatch):
    src = await _source(sm)
    weights = {r["id"]: r["weight"] for r in _filters()["employment"]["soft_signals"]}
    assert weights["comp_above_target"] == SHARE
    stored = _stored()
    reason = "soft: title_exact, title_contains, comp_above_target, direct_ats"
    ids = {}
    for stage in ("t0_pass", "t1_pass", "t2_done", "t3_done"):
        ids[stage] = await _add(sm, src, stage, stage=stage, stage_reason=reason,
                                pre_score=stored)
    await _record(sm, {oid: stored for oid in ids.values()})
    pinned = _pin(monkeypatch)
    got = await pinned.recompute(sm, settings=get_settings())
    assert got == {"seen": 4, "changed": 4, "tasks": 0}
    for stage, oid in ids.items():
        o = await _opp(sm, oid)
        assert o.pre_score == _approx(_less_share(stored)), stage
        assert (o.stage, o.stage_reason) == (stage, reason)


# --------------------------------------------------------------------------------- P-2
async def test_set_aside_stated_dollar_unpaid_and_unrecorded_roles_untouched(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored()
    recorded = {}
    for stage in ("new", "t0_reject", "t1_reject"):
        recorded[await _add(sm, src, stage, stage=stage, stage_reason="soft: none",
                            pre_score=stored)] = stored
    # A stated-dollar role whose stored value is deliberately stale: the selection leaves it.
    recorded[await _add(sm, src, "usd", stage="t2_done", pre_score=9.25, **_USD)] = 9.25
    recorded[await _add(sm, src, "no-figure", stage="t2_done", pre_score=2.5,
                        **_NO_FIGURE)] = 2.5
    await _add(sm, src, "unrecorded", stage="t2_done", pre_score=stored)
    await _record(sm, recorded)
    async with sm() as s:
        first = next(iter(recorded))
        s.add(Task(type="t2", payload={"opportunity_id": first}, priority=int(stored * 100)))
        await s.commit()
    opps = await _rows(sm, "SELECT * FROM opportunity ORDER BY id")
    tasks = await _rows(sm, "SELECT id, type, status, priority, payload FROM task ORDER BY id")
    pinned = _pin(monkeypatch)
    got = await pinned.recompute(sm, settings=get_settings())
    assert got == {"seen": 0, "changed": 0, "tasks": 0}
    assert await _rows(sm, "SELECT * FROM opportunity ORDER BY id") == opps
    assert await _rows(
        sm, "SELECT id, type, status, priority, payload FROM task ORDER BY id") == tasks


# --------------------------------------------------------------------------------- P-3
async def test_queued_priorities_follow_the_new_value_and_nothing_else_moves(sm, monkeypatch):
    from kestrel.pipeline.lane import LANE_PRIORITY

    src = await _source(sm)
    old = _stored()
    new = _less_share(old)
    ids = {n: await _add(sm, src, n, stage="t1_pass", pre_score=old)
           for n in ("t2", "lane", "again", "leased")}
    await _record(sm, {oid: old for oid in ids.values()})
    async with sm() as s:
        s.add_all([
            Task(type="t2", payload={"opportunity_id": ids["t2"]}, priority=int(old * 100)),
            Task(type="t1", priority=LANE_PRIORITY, payload={
                "opportunity_id": ids["lane"], "lane": 1, "lane_priority": int(old * 100)}),
            Task(type="t2", priority=1000,
                 payload={"opportunity_id": ids["again"], "requested": True}),
            Task(type="t2", status="leased", worker_id="w1", lease_until="2099-01-01T00:00:00",
                 priority=int(old * 100), payload={"opportunity_id": ids["leased"]}),
        ])
        await s.commit()
    pinned = _pin(monkeypatch)
    got = await pinned.recompute(sm, settings=get_settings())
    assert got == {"seen": 4, "changed": 4, "tasks": 2}
    async with sm() as s:
        tasks = {t.opportunity_id: t for t in (await s.execute(select(Task))).scalars()}
    assert tasks[ids["t2"]].priority == int(new * 100)
    assert tasks[ids["lane"]].priority == LANE_PRIORITY
    assert tasks[ids["lane"]].payload == {
        "opportunity_id": ids["lane"], "lane": 1, "lane_priority": int(new * 100)}
    assert tasks[ids["again"]].priority == 1000
    assert tasks[ids["again"]].payload == {"opportunity_id": ids["again"], "requested": True}
    assert (tasks[ids["leased"]].status, tasks[ids["leased"]].priority) == (
        "leased", int(old * 100))
    for oid in ids.values():
        assert (await _opp(sm, oid)).pre_score == _approx(new)


# --------------------------------------------------------------------------------- P-4
async def test_hard_blockers_never_run(sm, monkeypatch):
    src = await _source(sm)
    desc = "Builds weekly reports. Requires an active TS/SCI clearance."
    full = _eval({**_ROLE, "description_md": desc}, skip_blockers=False)
    assert not full.passed and full.fired_rule == "clearance"
    stored = _stored(description_md=desc)
    reason = "soft: title_exact, comp_above_target; tier0_override"
    oid = await _add(sm, src, "cleared", description_md=desc, stage="t2_done",
                     stage_reason=reason, pre_score=stored)
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)
    await pinned.recompute(sm, settings=get_settings())
    o = await _opp(sm, oid)
    assert (o.stage, o.stage_reason) == ("t2_done", reason)
    assert o.pre_score == _approx(_less_share(stored))


# --------------------------------------------------------------------------------- P-5
async def test_only_the_pay_share_moves_not_a_fresh_evaluation(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored(seen_count=1)
    oid = await _add(sm, src, "reposted", stage="t2_done", pre_score=stored, seen_count=6)
    today = _eval({**_ROLE, "seen_count": 6}, skip_blockers=False)
    assert today.passed and "reposted_often" in today.soft_hits
    assert today.pre_score != _approx(_less_share(stored))
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)
    await pinned.recompute(sm, settings=get_settings())
    assert (await _opp(sm, oid)).pre_score == _approx(_less_share(stored))


# --------------------------------------------------------------------------------- P-6
async def test_a_partial_run_then_repeats_take_the_share_once(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored()
    ids = [await _add(sm, src, f"r{i}", stage="t2_done", pre_score=stored) for i in range(3)]
    await _record(sm, {oid: stored for oid in ids})
    pinned = _pin(monkeypatch)
    real = pinned._reprioritize
    state = {"boom": True}

    async def flaky(s, opp_id, old, new):
        if state["boom"] and opp_id == ids[1]:
            raise RuntimeError("invented failure mid-run")
        return await real(s, opp_id, old, new)

    monkeypatch.setattr(pinned, "_reprioritize", flaky)
    with contextlib.suppress(Exception):
        await pinned.recompute(sm, settings=get_settings())
    assert (await _opp(sm, ids[0])).pre_score == _approx(_less_share(stored))
    assert (await _opp(sm, ids[1])).pre_score == _approx(stored)
    state["boom"] = False
    late = await _add(sm, src, "late", stage="new", pre_score=0.0)
    await run_tier0_batch(sm, settings=get_settings())
    late_value = (await _opp(sm, late)).pre_score
    assert (await _opp(sm, late)).stage == "t0_pass"
    await pinned.recompute(sm, settings=get_settings())
    await pinned.recompute(sm, settings=get_settings())
    for oid in ids:
        assert (await _opp(sm, oid)).pre_score == _approx(_less_share(stored))
    assert (await _opp(sm, late)).pre_score == late_value


# --------------------------------------------------------------------------------- P-7
async def _types(sm, task_type: str) -> list[str]:
    async with sm() as s:
        return [t.status for t in (await s.execute(
            select(Task).where(Task.type == task_type).order_by(Task.id))).scalars()]


async def _setting(sm, key: str):
    async with sm() as s:
        return await s.get(Setting, key)


async def test_the_drain_runs_once_and_forgets_the_record(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored()
    oid = await _add(sm, src, "once", stage="t2_done", pre_score=stored)
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)
    first = await pinned.drain(sm, settings=get_settings())
    assert first["changed"] == 1
    assert await _types(sm, pinned.TASK_TYPE) == ["done"]
    assert await _setting(sm, DONE) is not None
    assert await _setting(sm, RECORD) is None
    assert (await _opp(sm, oid)).pre_score == _approx(_less_share(stored))
    opps = await _rows(sm, "SELECT * FROM opportunity ORDER BY id")
    second = await pinned.drain(sm, settings=get_settings())
    assert second == {"seen": 0, "changed": 0, "tasks": 0}
    assert await _types(sm, pinned.TASK_TYPE) == ["done"]
    assert await _rows(sm, "SELECT * FROM opportunity ORDER BY id") == opps


async def test_with_nothing_due_the_drain_finishes_with_no_task(sm, monkeypatch):
    src = await _source(sm)
    oid = await _add(sm, src, "usd", stage="t2_done", pre_score=3.5, **_USD)
    await _record(sm, {oid: 3.5})
    pinned = _pin(monkeypatch)
    got = await pinned.drain(sm, settings=get_settings())
    assert got == {"seen": 0, "changed": 0, "tasks": 0}
    assert await _types(sm, pinned.TASK_TYPE) == []
    assert await _setting(sm, DONE) is not None
    assert await _setting(sm, RECORD) is None
    assert (await _opp(sm, oid)).pre_score == 3.5


async def test_a_dead_task_is_not_queued_again_behind(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored()
    oid = await _add(sm, src, "dead", stage="t2_done", pre_score=stored)
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)
    async with sm() as s:
        s.add(Task(type=pinned.TASK_TYPE, status="dead", payload={}))
        await s.commit()
    await pinned.queue_once(sm)
    await pinned.drain(sm, settings=get_settings())
    assert await _types(sm, pinned.TASK_TYPE) == ["dead"]


async def test_an_unreadable_filters_file_is_recorded_on_the_task_not_raised(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored()
    oid = await _add(sm, src, "unreadable", stage="t2_done", pre_score=stored)
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)

    def unreadable(path):
        raise OSError("invented unreadable filters file")

    monkeypatch.setattr(helpers, "load_filters", unreadable)
    got = await pinned.drain(sm, settings=get_settings())
    assert got == {"seen": 0, "changed": 0, "tasks": 0}
    async with sm() as s:
        task = (await s.execute(select(Task).where(Task.type == pinned.TASK_TYPE))).scalar_one()
    assert task.status == "pending" and "invented unreadable filters file" in task.last_error
    assert await _setting(sm, DONE) is None
    assert (await _opp(sm, oid)).pre_score == _approx(stored)


async def test_an_unexpected_error_is_raised_and_recorded_and_a_quit_keeps_the_attempt(
    sm, monkeypatch
):
    from kestrel.queue.queue import TaskQueue

    class InventedBug(Exception):
        pass

    src = await _source(sm)
    stored = _stored()
    oid = await _add(sm, src, "bug", stage="t2_done", pre_score=stored)
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)

    async def broken(sessionmaker, *, settings):
        raise InventedBug("invented unexpected failure")

    monkeypatch.setattr(pinned, "recompute", broken)
    with pytest.raises(InventedBug, match="invented unexpected failure"):
        await pinned.drain(sm, settings=get_settings())
    await TaskQueue(sm).release_all_leased()
    async with sm() as s:
        task = (await s.execute(select(Task).where(Task.type == pinned.TASK_TYPE))).scalar_one()
    assert "invented unexpected failure" in task.last_error
    assert (task.status, task.attempts, task.worker_id) == ("pending", 1, None)
    assert await _setting(sm, DONE) is None
    assert (await _opp(sm, oid)).pre_score == _approx(stored)


# --------------------------------------------------------------------------------- P-8
async def test_a_role_tier0_scored_again_is_left_alone(sm, monkeypatch):
    src = await _source(sm)
    stored = _stored()
    rescored = _less_share(stored)
    oid = await _add(sm, src, "rescored", stage="t1_pass", pre_score=rescored)
    async with sm() as s:
        s.add(Task(type="t2", payload={"opportunity_id": oid}, priority=int(rescored * 100)))
        await s.commit()
    await _record(sm, {oid: stored})
    pinned = _pin(monkeypatch)
    got = await pinned.recompute(sm, settings=get_settings())
    assert got == {"seen": 0, "changed": 0, "tasks": 0}
    assert (await _opp(sm, oid)).pre_score == rescored
    async with sm() as s:
        (task,) = (await s.execute(select(Task).where(Task.type == "t2"))).scalars()
    assert task.priority == int(rescored * 100)


# --------------------------------------------------------------------------------- P-9
_HOSTILE = ["null", "[]", '"x"', "5", '{"a": 1}', '{"1": "x"}', '{"1": true}', '{"1": NaN}',
            '{"1": Infinity}']


@pytest.mark.parametrize("raw", _HOSTILE)
async def test_a_record_that_is_not_a_map_of_ids_to_numbers_queues_nothing(sm, monkeypatch, raw):
    src = await _source(sm)
    async with sm() as s:
        # Role 1 sits at 1.0, so `{"1": true}` read as the number 1 would make it due.
        s.add(Opportunity(id=1, source_id=src, external_id="one",
                          **{**_ROLE, "stage": "t2_done", "pre_score": 1.0}))
        await s.commit()
        await s.execute(text("INSERT INTO setting (key, value, updated_at) VALUES (:k, :v, :u)"),
                        {"k": RECORD, "v": raw, "u": "2026-01-01T00:00:00+00:00"})
        await s.commit()
    pinned = _pin(monkeypatch)
    assert await pinned.queue_once(sm) is False
    assert await _types(sm, pinned.TASK_TYPE) == []
    assert await _setting(sm, DONE) is not None
    assert (await _opp(sm, 1)).pre_score == 1.0


@pytest.mark.parametrize("raw", _HOSTILE)
def test_the_record_reader_refuses_what_is_not_an_id_and_a_finite_number(raw):
    from kestrel.pipeline import prescore

    assert prescore._record(json.loads(raw)) == {}


def test_the_record_reader_keeps_whole_ids_and_finite_numbers():
    from kestrel.pipeline import prescore

    got = prescore._record({"3": 2.5, "x": 1.0, "4": 7, "5": None})
    assert got == {3: 2.5, 4: 7.0}
    assert all(isinstance(k, int) and isinstance(v, float) for k, v in got.items())
    assert prescore._record({"6": math.nan, "7": 1.5}) == {7: 1.5}


# --------------------------------------------------------------------------------- P-10
def test_the_pipeline_sort_and_the_api_follow_the_corrected_value(monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel.db import migrate
    from kestrel.db.engine import forget_engine, make_async_engine, reset_engine
    from kestrel.web import app as app_module
    from kestrel.web.queries import OppFilters, list_opportunities

    stored = _stored()
    usd_value = round(stored - 0.5, 4)

    async def listed(sm) -> list[tuple[int, float]]:
        async with sm() as s:
            page = await list_opportunities(s, OppFilters(track="employment", sort="pre_score"))
        return [(r.opp.id, r.opp.pre_score) for r in page.rows]

    async def with_sm(fn):
        engine = make_async_engine(paths.db_path())
        try:
            return await fn(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()
            forget_engine()

    async def seed(sm) -> dict[str, int]:
        src = await _source(sm)
        ids = {"gbp": await _add(sm, src, "gbp", stage="t2_done", pre_score=stored),
               "usd": await _add(sm, src, "usd", stage="t2_done", pre_score=usd_value, **_USD)}
        await _record(sm, {ids["gbp"]: stored})
        return ids

    async def start() -> None:
        await reset_engine()
        migrate.run_migrations()

    asyncio.run(start())
    ids = asyncio.run(with_sm(seed))
    assert [i for i, _v in asyncio.run(with_sm(listed))] == [ids["gbp"], ids["usd"]]
    prescore = _pin(monkeypatch)

    async def correct(sm):
        await prescore.recompute(sm, settings=get_settings())
        return await listed(sm)

    after = asyncio.run(with_sm(correct))
    assert after == [(ids["usd"], _approx(usd_value)), (ids["gbp"], _approx(_less_share(stored)))]
    with TestClient(app_module.build_app(worker=False)) as c:
        rows = c.get("/api/opportunities?track=employment&sort=pre_score").json()["rows"]
    assert [(r["id"], r["pre_score"]) for r in rows] == after

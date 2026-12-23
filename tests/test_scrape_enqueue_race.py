"""Two writers on one data folder enqueue exactly one scrape per source (#308).

The per-event-loop lock in the scheduler only serializes callers inside one app. Two servers on
the same data folder (or any two event loops) each ran "is a scrape pending? no -> insert one",
so both could pass the check before either wrote. Each test here runs two threads, each with its
own event loop and its own engine on the same SQLite file (two processes, as far as the database
can tell), and holds both at a barrier after their check, so the race happens every run
instead of by chance. Every scan entry point that skips a source with a pending scrape is covered.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel.db import migrate
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Setting, Source, Task
from kestrel.ingest import scheduler
from kestrel.queue import TaskQueue
from kestrel.services import run_schedule as rs

TX = timezone(timedelta(hours=-5))  # a fixed offset standing in for the operator's clock
FIRE_AT = datetime(2026, 10, 14, 7, 30, tzinfo=TX)  # after the 07:00 daily time below


async def _seed(db) -> list[int]:
    engine = make_async_engine(db)
    try:
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            rows = [
                Source(name="alpha", kind="greenhouse", track="employment", enabled=True,
                       config={}, last_run_at=None),
                Source(name="beta", kind="lever", track="employment", enabled=True,
                       config={}, last_run_at=None),
            ]
            s.add_all(rows)
            await rs.save(s, rs.RunSchedule("daily", "07:00"))
            await s.commit()
            return sorted(r.id for r in rows)
    finally:
        await engine.dispose()


async def _scrape_source_ids(db) -> list[int]:
    engine = make_async_engine(db)
    try:
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            tasks = (await s.execute(select(Task).where(Task.type == "scrape"))).scalars().all()
            assert {t.status for t in tasks} <= {"pending"}
            return sorted(int(t.payload["source_id"]) for t in tasks)
    finally:
        await engine.dispose()


async def _due(s, q):
    return await scheduler.enqueue_due_scrapes(s, q)


async def _all(s, q):
    return await scheduler.enqueue_all_scrapes(s, q)


async def _fire(s, q):
    return await rs.fire_if_due(s, q, now=FIRE_AT)


ENTRY_POINTS = {"cadence": _due, "scan_now": _all, "run_schedule": _fire}


def _race(db, entry, monkeypatch) -> list[int]:
    """Run `entry` in two threads, each on its own loop and engine, both released together after
    their check. Returns each thread's own count of enqueued scrapes."""
    barrier = threading.Barrier(2, timeout=20)
    # The run schedule claims its period before any pending check, so only one writer reaches
    # that check; there both writers are held after reading the schedule instead, and race the
    # claim. The cadence and Scan now paths are held after their pending check.
    owner, name = (rs, "load") if entry is _fire else (scheduler, "_has_pending_scrape")
    original = getattr(owner, name)

    async def checked_then_wait(*args):
        found = await original(*args)
        await asyncio.to_thread(barrier.wait)  # both writers have looked; now both act
        return found

    monkeypatch.setattr(owner, name, checked_then_wait)

    results: list[int | None] = [None, None]
    errors: list[BaseException] = []

    async def one_writer(slot: int) -> None:
        engine = make_async_engine(db)
        try:
            sm = async_sessionmaker(engine, expire_on_commit=False)
            async with sm() as s:
                results[slot] = await entry(s, TaskQueue(sm))
        finally:
            await engine.dispose()

    def run(slot: int) -> None:
        try:
            asyncio.run(one_writer(slot))
        except BaseException as exc:  # noqa: BLE001  reported by the main thread below
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=run, args=(i,)) for i in (0, 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a writer did not finish"
    assert not errors, errors
    return [int(r or 0) for r in results]


@pytest.mark.parametrize("name", sorted(ENTRY_POINTS))
def test_two_writers_racing_enqueue_one_scrape_per_source(tmp_path, monkeypatch, name):
    db = tmp_path / "race.db"
    migrate.run_migrations(db)
    source_ids = asyncio.run(_seed(db))
    assert asyncio.run(_scrape_source_ids(db)) == []

    counts = _race(db, ENTRY_POINTS[name], monkeypatch)

    # Exactly one pending scrape per source, in the database...
    assert asyncio.run(_scrape_source_ids(db)) == source_ids
    # ...and the two writers' own counts agree with it: together they report two, not four.
    assert sum(counts) == len(source_ids), counts


async def test_enqueue_scrape_once_skips_a_queued_source_and_keeps_the_payload(sm):
    async with sm() as s:
        src = Source(name="gamma", kind="greenhouse", track="employment", enabled=True, config={})
        s.add(src)
        await s.commit()
    queue = TaskQueue(sm)
    payload = {"source_id": src.id, "model_label": "invented-model"}

    first = await queue.enqueue_scrape_once(payload)
    assert isinstance(first, int)
    assert await queue.enqueue_scrape_once({"source_id": src.id}) is None  # pending: skipped

    async with sm() as s:
        task = await s.get(Task, first)
        task.status = "leased"
        await s.commit()
    assert await queue.enqueue_scrape_once({"source_id": src.id}) is None  # leased: skipped

    async with sm() as s:
        task = await s.get(Task, first)
        task.status = "done"
        await s.commit()
    second = await queue.enqueue_scrape_once({"source_id": src.id})
    assert isinstance(second, int) and second != first  # finished: a new scan may queue

    async with sm() as s:
        rows = (await s.execute(select(Task).order_by(Task.id))).scalars().all()
    assert [(t.id, t.type, t.status, t.payload) for t in rows] == [
        (first, "scrape", "done", payload),
        (second, "scrape", "pending", {"source_id": src.id}),
    ]
    assert [(t.attempts, t.max_attempts, t.priority, t.opportunity_id) for t in rows] == [
        (0, 3, 0, None), (0, 3, 0, None)
    ]


@pytest.mark.parametrize("bad", [None, "7", 7.0, True, [7]])
async def test_enqueue_scrape_once_refuses_a_source_id_that_is_not_an_integer(sm, bad):
    with pytest.raises(ValueError, match="integer id"):
        await TaskQueue(sm).enqueue_scrape_once({"source_id": bad})
    async with sm() as s:
        assert (await s.execute(select(Task))).scalars().all() == []


def test_two_writers_recording_the_schedule_period_do_not_collide(tmp_path):
    """fire_if_due records the period it fired for. Two writers that both fired each wrote the
    setting row; the second insert failed on the key and crashed its scheduler tick. The write
    is an upsert, so the later writer's value stands and neither fails."""
    db = tmp_path / "period.db"
    migrate.run_migrations(db)
    a_written = threading.Event()
    b_started = threading.Event()
    errors: list[BaseException] = []

    async def writer(value: str, *, first: bool) -> None:
        engine = make_async_engine(db)
        try:
            sm = async_sessionmaker(engine, expire_on_commit=False)
            async with sm() as s:
                if first:
                    await rs._set(s, rs.LAST_KEY, value)
                    a_written.set()
                    await asyncio.to_thread(b_started.wait, 20)
                    await asyncio.sleep(0.3)  # B is inside its own write by now
                    await s.commit()
                else:
                    await asyncio.to_thread(a_written.wait, 20)
                    b_started.set()
                    await rs._set(s, rs.LAST_KEY, value)
                    await s.commit()
        finally:
            await engine.dispose()

    def run(value: str, first: bool) -> None:
        try:
            asyncio.run(writer(value, first=first))
        except BaseException as exc:  # noqa: BLE001  reported by the main thread below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=("2026-10-14", True)),
        threading.Thread(target=run, args=("2026-10-15", False)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a writer did not finish"
    assert not errors, errors

    async def read() -> list:
        engine = make_async_engine(db)
        try:
            sm = async_sessionmaker(engine, expire_on_commit=False)
            async with sm() as s:
                rows = (
                    await s.execute(select(Setting).where(Setting.key == rs.LAST_KEY))
                ).scalars().all()
                return [r.value for r in rows]
        finally:
            await engine.dispose()

    assert asyncio.run(read()) == ["2026-10-15"]


async def test_set_shows_the_new_value_to_a_session_that_already_read_the_row(sm):
    async with sm() as s:
        s.add(Setting(key=rs.LAST_KEY, value="2026-10-13"))
        await s.commit()
    async with sm() as s:
        row = await s.get(Setting, rs.LAST_KEY)
        assert row.value == "2026-10-13"
        await rs._set(s, rs.LAST_KEY, "2026-10-14")
        assert (await s.get(Setting, rs.LAST_KEY)).value == "2026-10-14"
        await s.commit()
    async with sm() as s:
        assert (await s.get(Setting, rs.LAST_KEY)).value == "2026-10-14"


def test_a_writer_that_read_the_period_before_another_fired_does_not_fire_again(tmp_path):
    """Writer B reads the schedule (not yet fired this period) and pauses; writer A fires, and
    its scrapes finish; B resumes. B's reading is stale: the period is already fired, so B
    enqueues nothing. Finished scrapes do not block a later period (checked at the end)."""
    db = tmp_path / "period-stale.db"
    migrate.run_migrations(db)
    source_ids = asyncio.run(_seed(db))

    async def scenario() -> tuple:
        engine_a, engine_b = make_async_engine(db), make_async_engine(db)
        try:
            sm_a = async_sessionmaker(engine_a, expire_on_commit=False)
            sm_b = async_sessionmaker(engine_b, expire_on_commit=False)
            b_read, b_go = asyncio.Event(), asyncio.Event()
            real_load = rs.load

            async def load_then_pause(session):
                got = await real_load(session)
                if getattr(session, "_kestrel_b", False):  # writer B only
                    b_read.set()
                    await b_go.wait()
                return got

            rs.load = load_then_pause
            try:
                async def writer_b():
                    async with sm_b() as s:
                        s._kestrel_b = True
                        return await rs.fire_if_due(s, TaskQueue(sm_b), now=FIRE_AT)

                b = asyncio.create_task(writer_b())
                await b_read.wait()
                async with sm_a() as s:
                    a_count = await rs.fire_if_due(s, TaskQueue(sm_a), now=FIRE_AT)
                async with sm_a() as s:  # A's scrapes run to the end
                    for t in (await s.execute(select(Task))).scalars().all():
                        t.status = "done"
                    await s.commit()
                b_go.set()
                b_count = await b
            finally:
                rs.load = real_load
            async with sm_a() as s:
                rows = (await s.execute(select(Task).order_by(Task.id))).scalars().all()
                after = [(int(t.payload["source_id"]), t.status) for t in rows]
                next_day = await rs.fire_if_due(s, TaskQueue(sm_a), now=FIRE_AT + timedelta(days=1))
            return a_count, b_count, after, next_day
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

    a_count, b_count, after, next_day = asyncio.run(scenario())
    assert a_count == len(source_ids)
    assert not b_count  # None or 0: the period was already fired
    assert after == [(i, "done") for i in source_ids]
    assert next_day == len(source_ids)  # the next period fires; finished scrapes do not block


@pytest.mark.parametrize("interruption", ["error", "cancel"])
async def test_an_interrupted_firing_records_nothing_and_queues_nothing(sm, interruption):
    """A firing that stops after its first source (an error, or a quit that cancels it) leaves
    nothing behind: no scrape, no recorded period or firing time. The next tick fires the period
    in full. Every way of queuing a scrape is interrupted on its second call."""
    raised: BaseException = (
        asyncio.CancelledError()
        if interruption == "cancel"
        else RuntimeError("invented enqueue failure")
    )
    calls: dict[str, int] = {}

    def second_call(name: str) -> None:
        calls[name] = calls.get(name, 0) + 1
        if calls[name] == 2:
            raise raised

    class Interrupted(TaskQueue):
        async def enqueue(self, *args, **kw):
            second_call("enqueue")
            return await super().enqueue(*args, **kw)

        async def enqueue_scrape_once(self, *args, **kw):
            second_call("enqueue_scrape_once")
            return await super().enqueue_scrape_once(*args, **kw)

        async def scrape_once_in(self, *args, **kw):
            second_call("scrape_once_in")
            return await super().scrape_once_in(*args, **kw)

    async with sm() as s:
        s.add_all([
            Source(name="delta", kind="greenhouse", track="employment", enabled=True, config={}),
            Source(name="epsilon", kind="lever", track="employment", enabled=True, config={}),
        ])
        await rs.save(s, rs.RunSchedule("daily", "07:00"))
        await s.commit()

    async with sm() as s:
        with pytest.raises(type(raised)) as caught:
            await rs.fire_if_due(s, Interrupted(sm), now=FIRE_AT)
        left_open = s.in_transaction()  # looked at before the session closes and rolls back
    assert caught.value is raised

    async with sm() as s:
        assert (await s.execute(select(Task))).scalars().all() == []
        assert await s.get(Setting, rs.LAST_KEY) is None
        assert await s.get(Setting, rs.LAST_AT_KEY) is None
    assert not left_open, "the firing left its own transaction open"

    async with sm() as s:
        assert await rs.fire_if_due(s, TaskQueue(sm), now=FIRE_AT) == 2
    async with sm() as s:
        assert (await s.get(Setting, rs.LAST_KEY)).value == "2026-10-14"
        assert await s.get(Setting, rs.LAST_AT_KEY) is not None
        assert len((await s.execute(select(Task))).scalars().all()) == 2


async def test_a_finished_scrape_does_not_block_the_next_scan_now(sm):
    async with sm() as s:
        src = Source(name="zeta", kind="greenhouse", track="employment", enabled=True, config={})
        s.add(src)
        await s.commit()
        s.add(Task(type="scrape", payload={"source_id": src.id}, status="done"))
        await s.commit()
    async with sm() as s:
        assert await scheduler.enqueue_all_scrapes(s, TaskQueue(sm)) == 1
    async with sm() as s:
        rows = (await s.execute(select(Task).order_by(Task.id))).scalars().all()
    assert [(t.payload["source_id"], t.status) for t in rows] == [
        (src.id, "done"), (src.id, "pending")
    ]

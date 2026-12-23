"""A worker cycle cut off by a quit, a restore or a reset closes its Run row as interrupted
without holding up the stop (#184 N5, D-QUEUE-22).

INVARIANT: the worker loop's own exit never awaits database work (so the stop's cancel wait is
never spent behind SQLite's busy timeout, and a restore is never refused after the loops have
stopped), the online approval is dropped as the loop ends, and the cut-off row is closed as
`interrupted`, never deleted, by the stop's own bounded release step. Invented data only; no
network."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from sqlalchemy import select

from kestrel import paths
from kestrel.db.base import utcnow_iso
from kestrel.db.engine import get_sessionmaker, reset_engine
from kestrel.db.models import Run, Task
from kestrel.pipeline import runlog
from kestrel.web import app as app_mod
from tests.test_scan_activity import _patch_loop, _seed

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _stuck_in_tier1(monkeypatch, entered: asyncio.Event, scored: list[int]) -> None:
    """Tier 1 scores a role, then sits in a model call that never looks at the stop event (an
    online call), so only the cancel ends it. Its stage record never runs: the cycle's own
    `did_work` is still False when it is cut off."""
    from kestrel.pipeline.worker import Worker

    async def _drain_tier(self, task_type, concurrency, handler, stats):
        if task_type != "t1":
            return
        scored.append(1)
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Worker, "drain_tier", _drain_tier)


async def _runs() -> list[Run]:
    async with get_sessionmaker()() as s:
        return list((await s.execute(select(Run).order_by(Run.id))).scalars().all())


def _lock_the_database() -> sqlite3.Connection:
    """Another writer holds the database, so any write the stop makes waits behind it."""
    con = sqlite3.connect(str(paths.db_path()), timeout=0, isolation_level=None)
    con.execute("BEGIN IMMEDIATE")
    return con


def _stuck_cycle(monkeypatch) -> dict:
    """A real worker loop in a cycle cut off mid Tier 1, and an event set when the stop's close
    of its row has returned (waited on, never a fixed sleep)."""
    asyncio.run(_seed([Task(type="t1", status="pending", payload={"opportunity_id": 1})]))
    stop = asyncio.Event()
    _patch_loop(monkeypatch, stop, scrape_work=False)
    state: dict = {"entered": asyncio.Event(), "scored": [], "closed": asyncio.Event()}
    _stuck_in_tier1(monkeypatch, state["entered"], state["scored"])
    monkeypatch.setattr(app_mod, "_quit_grace_s", lambda: 0.05)
    close = runlog.close_cut_off_run

    async def watched_close(*args, **kwargs) -> bool:
        try:
            return await close(*args, **kwargs)
        finally:
            state["closed"].set()

    monkeypatch.setattr(runlog, "close_cut_off_run", watched_close)

    async def lane(_stop):
        await _stop.wait()

    monkeypatch.setattr(app_mod, "_online_lane", lane)
    return state


async def _start(state: dict) -> tuple[asyncio.Event, asyncio.Task]:
    app_stop = asyncio.Event()
    worker, _lane = app_mod._spawn_work_loops(app_stop)
    await asyncio.wait_for(state["entered"].wait(), 20)
    app_mod._hold_run({"invented": "settings"}, {"approval": "invented"})
    [run] = await _runs()
    assert run.status == "running" and state["scored"]
    return app_stop, worker


async def _closed_as_interrupted(state: dict) -> None:
    await asyncio.wait_for(state["closed"].wait(), 30)
    [run] = await _runs()
    assert run.status == runlog.INTERRUPTED  # closed, never deleted
    assert run.finished_at and run.notes is None
    own_stop, w, la = app_mod._current_work_loops()
    if own_stop is not None:
        own_stop.set()
    for t in (w, la):
        if t is not None and not t.done():
            t.cancel()
    app_mod._work_loops.update(stop=None, worker=None, lane=None, app_stop=None)
    await reset_engine()


def test_a_restore_never_cuts_a_running_cycle_off_and_a_quit_then_closes_its_row(monkeypatch):
    """#163 A3 (I2): a restore or reset no longer cancels the cycle; it waits, then refuses, and
    the cycle in its unit keeps its run and its held settings. A quit that follows still cuts it
    off at once and closes its row as interrupted (D-QUEUE-20, D-QUEUE-22)."""
    state = _stuck_cycle(monkeypatch)

    async def go() -> None:
        app_stop, worker = await _start(state)
        async with app_mod.work_loops_stopped(0.2) as stopped:
            assert stopped is False
            assert not worker.done()
            assert app_mod.confirmed_run_settings() is not None
            assert app_mod._run_confirmed["online_approval"] == {"approval": "invented"}
        own_stop, w, la = app_mod._current_work_loops()
        assert w is worker, "the loop was replaced while it still ran"
        app_stop.set()
        lock = _lock_the_database()
        try:
            await app_mod._graceful_worker_shutdown(w, own_stop, also=(la,))
            assert worker.done()
            assert app_mod.confirmed_run_settings() is None
            assert app_mod._run_confirmed["online_approval"] is None
        finally:
            lock.rollback()
            lock.close()
        await _closed_as_interrupted(state)

    asyncio.run(go())


def test_a_quit_cut_off_cycle_ends_at_once_and_its_row_is_closed_as_interrupted(monkeypatch):
    state = _stuck_cycle(monkeypatch)

    async def go() -> None:
        _app_stop, worker = await _start(state)
        lock = _lock_the_database()
        try:
            own_stop, w, la = app_mod._current_work_loops()
            assert own_stop is not None
            await app_mod._graceful_worker_shutdown(w, own_stop, also=(la,))
            assert worker.done()
            assert app_mod.confirmed_run_settings() is None
            assert app_mod._run_confirmed["online_approval"] is None
        finally:
            lock.rollback()
            lock.close()
        await _closed_as_interrupted(state)

    asyncio.run(go())


def test_the_close_touches_only_the_row_that_was_cut_off():
    """After a restore the same id can name another run (the backup's): the start time must
    match, and only a row still running is closed."""
    started = "2026-01-01T00:00:00.000001+00:00"
    asyncio.run(_seed([
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=started),
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=utcnow_iso()),
        Run(name=runlog.APP_RUN_NAME, status="done", started_at=started, finished_at=started),
        Run(name="pipeline", status="running", started_at=started),
    ]))

    async def go() -> list[tuple[int, str]]:
        sm = get_sessionmaker()
        assert await runlog.close_cut_off_run(sm, 1, started)
        assert not await runlog.close_cut_off_run(sm, 2, started)  # another run's start
        assert not await runlog.close_cut_off_run(sm, 3, started)  # already finished
        assert not await runlog.close_cut_off_run(sm, 4, started)  # not this app's run
        out = [(r.id, r.status) for r in await _runs()]
        await reset_engine()
        return out

    assert asyncio.run(go()) == [(1, "interrupted"), (2, "running"), (3, "done"),
                                 (4, "running")]


def test_a_cancel_right_after_the_run_row_is_written_still_closes_it(monkeypatch):
    """Round 1 review: the cancel landed after open_run's INSERT committed but before it returned
    the id, so the cut-off record had no id and the row stayed running. The record is the cycle's
    start time, known before the row is written."""
    asyncio.run(_seed([Task(type="t1", status="pending", payload={"opportunity_id": 1})]))
    stop = asyncio.Event()
    _patch_loop(monkeypatch, stop, scrape_work=False)
    monkeypatch.setattr(app_mod, "_quit_grace_s", lambda: 0.05)
    written = asyncio.Event()
    closed = asyncio.Event()
    open_run = runlog.open_run

    async def open_then_stuck(*args, **kwargs) -> int:
        await open_run(*args, **kwargs)  # committed
        written.set()
        await asyncio.Event().wait()  # the cancel arrives before the id is handed back
        raise AssertionError("unreachable")

    monkeypatch.setattr(runlog, "open_run", open_then_stuck)
    close = runlog.close_cut_off_run

    async def watched_close(*args, **kwargs) -> bool:
        try:
            return await close(*args, **kwargs)
        finally:
            closed.set()

    monkeypatch.setattr(runlog, "close_cut_off_run", watched_close)

    async def lane(_stop):
        await _stop.wait()

    monkeypatch.setattr(app_mod, "_online_lane", lane)

    async def go() -> None:
        app_stop = asyncio.Event()
        app_mod._spawn_work_loops(app_stop)
        await asyncio.wait_for(written.wait(), 20)
        [run] = await _runs()
        assert run.status == "running"
        own_stop, w, la = app_mod._current_work_loops()
        assert own_stop is not None
        await app_mod._graceful_worker_shutdown(w, own_stop, also=(la,))
        await asyncio.wait_for(closed.wait(), 30)
        [run] = await _runs()
        assert run.status == runlog.INTERRUPTED
        app_stop.set()
        app_mod._work_loops.update(stop=None, worker=None, lane=None, app_stop=None)
        await reset_engine()

    asyncio.run(go())


def test_with_no_id_two_rows_sharing_the_start_time_are_both_left_alone():
    """Round 2 review: with the id unknown, two running app rows with the same start time were
    both closed (and the close said it closed nothing). Only exactly one match is closed."""
    started = "2026-01-01T00:00:00.000001+00:00"
    asyncio.run(_seed([
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=started),
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=started),
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=utcnow_iso()),
    ]))

    async def go() -> tuple[bool, list[tuple[int, str]]]:
        sm = get_sessionmaker()
        closed = await runlog.close_cut_off_run(sm, None, started)
        out = [(r.id, r.status) for r in await _runs()]
        await reset_engine()
        return closed, out

    assert asyncio.run(go()) == (False, [(1, "running"), (2, "running"), (3, "running")])


def test_with_no_id_the_one_row_with_that_start_time_is_closed():
    started = "2026-01-01T00:00:00.000001+00:00"
    asyncio.run(_seed([
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=started),
        Run(name=runlog.APP_RUN_NAME, status="running", started_at=utcnow_iso()),
    ]))

    async def go() -> tuple[bool, list[tuple[int, str]]]:
        sm = get_sessionmaker()
        closed = await runlog.close_cut_off_run(sm, None, started)
        out = [(r.id, r.status) for r in await _runs()]
        await reset_engine()
        return closed, out

    assert asyncio.run(go()) == (True, [(1, "interrupted"), (2, "running")])

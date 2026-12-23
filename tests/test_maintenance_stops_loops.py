"""A restore or an in-app reset stops the worker AND the online lane first (D-SEC-20), and since
#163 A3 it parks them and never cancels them (design 3 steps 3, 5 and 6a; I2, I12).

INVARIANT: a restore never leaves any work running against the wrong database, and never cuts
other work short. The worker and the lane finish the unit they hold and park; then their stop is
set and both are awaited, within one deadline (MAINTENANCE_WAIT_S). Nothing is cancelled and no
lease is handed back. A loop that has not returned by the deadline makes the operation refuse with
nothing restored or deleted; it stays the registered loop, finishes its unit normally with no
attempt spent, and only once it has returned are fresh loops started, exactly once.

The loops are stand-ins (no model, no network): the lane "holds an online call" by waiting on an
event the test sets."""

from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import get_sessionmaker, reset_engine
from kestrel.web import app as app_mod

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


async def _fresh_db() -> None:
    await reset_engine()
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    await asyncio.to_thread(migrate.run_migrations)
    await asyncio.to_thread(paths.seed_config)


@pytest.fixture
def loops(monkeypatch):
    """Stand-in worker and lane. Both stop on their event; with `busy` set the lane is in an
    online call that does not look at the event, and returns only once `release` is set. Every
    start is counted, and a cancel of either is recorded (none is expected)."""
    from kestrel.services import maintenance

    state = {"events": [], "busy": False, "release": asyncio.Event(), "spawned": 0,
             "in_call": asyncio.Event()}

    async def worker(stop):
        state["spawned"] += 1
        try:
            await stop.wait()
        except asyncio.CancelledError:
            state["events"].append("worker cancelled")
            raise
        state["events"].append("worker stopped")

    async def lane(stop):
        try:
            if state["busy"]:
                state["busy"] = False  # only the first lane is in a call
                state["in_call"].set()
                await state["release"].wait()  # the online call ignores the stop
                state["events"].append("lane call finished")
                if state.get("on_return") is not None:
                    await state["on_return"]()
                return
            await stop.wait()
        except asyncio.CancelledError:
            state["events"].append("lane cancelled")
            raise
        state["events"].append("lane stopped")

    monkeypatch.setattr(app_mod, "_worker_loop", worker)
    monkeypatch.setattr(app_mod, "_online_lane", lane)
    monkeypatch.setattr(maintenance, "_owner", None)
    monkeypatch.setitem(app_mod._respawn, "owed", False)
    app_stop = asyncio.Event()
    state["app_stop"] = app_stop
    yield state
    app_stop.set()
    own, w, la = app_mod._current_work_loops()
    if own is not None:
        own.set()
    for t in (w, la):
        if t is not None and not t.done():
            t.cancel()
    app_mod._work_loops.update(stop=None, worker=None, lane=None, app_stop=None)


async def _settle(tasks):
    for t in tasks:
        if t is not None and not t.done():
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t


async def _until(cond, what: str, limit: float = 30.0) -> None:
    """Wait for `cond()` by order of events, bounded only as a hang guard."""
    loop = asyncio.get_running_loop()
    end = loop.time() + limit
    while not cond():
        assert loop.time() < end, f"never happened: {what}"
        await asyncio.sleep(0.01)


async def test_the_lane_is_stopped_before_the_body_runs_and_both_restart_after(loops):
    await _fresh_db()
    app_mod._spawn_work_loops(loops["app_stop"])
    await asyncio.sleep(0.01)
    _own, worker, lane = app_mod._current_work_loops()

    async with app_mod.work_loops_stopped(30.0) as stopped:
        assert stopped is True
        assert worker.done() and lane.done()
        loops["events"].append("body")

    assert loops["events"].index("body") > loops["events"].index("lane stopped")
    assert "lane cancelled" not in loops["events"] and "worker cancelled" not in loops["events"]
    _own2, worker2, lane2 = app_mod._current_work_loops()
    assert worker2 is not worker and lane2 is not lane
    assert not worker2.done() and not lane2.done()
    await _settle((worker2, lane2))
    await reset_engine()


async def test_a_lane_that_outlives_the_wait_is_never_cancelled_and_nothing_is_reset(
    loops, monkeypatch
):
    """I2 (T-never-cancel): the lane's call holds a leased unit past the deadline. The reset
    refuses with nothing deleted; the call is never cancelled, its unit completes normally with
    one try spent; the lane stays the registered loop until it returns, and then exactly one
    fresh worker and lane start (review 3 B1)."""
    from kestrel.queue.queue import TaskQueue
    from kestrel.services import reset as reset_mod

    await _fresh_db()
    q = TaskQueue(get_sessionmaker())
    await q.enqueue("invented_lane_unit", {"n": 1})
    unit = await q.lease("invented-lane", types=["invented_lane_unit"])
    assert unit is not None

    async def finish_the_unit():
        await q.complete(unit.id, worker_id="invented-lane")

    loops["on_return"] = finish_the_unit
    loops["busy"] = True
    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.3)
    app_mod._spawn_work_loops(loops["app_stop"])
    await asyncio.wait_for(loops["in_call"].wait(), 30)
    _own, worker, lane = app_mod._current_work_loops()

    with pytest.raises(reset_mod.ResetBusy):
        await reset_mod.reset_in_app(get_sessionmaker())
    assert paths.db_path().exists()
    assert (await q.get(unit.id)).status == "leased", "the unit was handed back"
    assert not lane.done(), "the lane's call was cut short"
    _own, worker_now, lane_now = app_mod._current_work_loops()
    assert (worker_now, lane_now) == (worker, lane), "a loop was replaced while one still ran"
    assert loops["spawned"] == 1

    loops["release"].set()  # the online call returns on its own
    await _until(lambda: loops["spawned"] == 2, "the fresh loops after the lane returned")
    done = await q.get(unit.id)
    assert (done.status, done.attempts) == ("done", 1)
    assert "lane cancelled" not in loops["events"] and "worker cancelled" not in loops["events"]
    _own, worker2, lane2 = app_mod._current_work_loops()
    assert worker2 is not worker and lane2 is not lane
    assert not worker2.done() and not lane2.done()
    await asyncio.sleep(0.05)
    assert loops["spawned"] == 2, "the loops were started twice"
    await _settle((worker2, lane2))
    await reset_engine()


async def test_a_second_operation_awaits_the_loop_the_first_left_running(loops, monkeypatch):
    """Review 3 B1: after a refusal at the stop-and-await, a second reset's own step 5 awaits the
    old lane (still registered); it refuses again rather than run beside it, and no loop is
    started while the old one lives."""
    from kestrel.services import reset as reset_mod

    await _fresh_db()
    loops["busy"] = True
    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.2)
    app_mod._spawn_work_loops(loops["app_stop"])
    await asyncio.wait_for(loops["in_call"].wait(), 30)
    _own, _worker, lane = app_mod._current_work_loops()
    for _ in range(2):
        with pytest.raises(reset_mod.ResetBusy):
            await reset_mod.reset_in_app(get_sessionmaker())
        assert app_mod._current_work_loops()[2] is lane
        assert loops["spawned"] == 1
    loops["release"].set()
    await _until(lambda: loops["spawned"] == 2, "the fresh loops after the lane returned")
    await asyncio.sleep(0.05)
    assert loops["spawned"] == 2
    _own, worker2, lane2 = app_mod._current_work_loops()
    await _settle((worker2, lane2))
    await reset_engine()


async def test_the_restore_route_stops_the_lane_before_it_restores(loops, tmp_path):
    from kestrel.services.backup import create_backup
    from kestrel.web.app import build_app

    await _fresh_db()
    archive = await asyncio.to_thread(create_backup, tmp_path)
    app_mod._spawn_work_loops(loops["app_stop"])
    await asyncio.sleep(0.01)
    _own, worker, lane = app_mod._current_work_loops()
    seen = {}
    stops: list[float] = []
    real_stop = app_mod.stop_parked_loops

    async def recorded(limit_s):
        stops.append(limit_s)
        return await real_stop(limit_s)

    from kestrel.services import backup as bk

    real = bk.restore_backup

    def spy(*args, **kwargs):
        seen["lane_done"] = lane.done()
        seen["worker_done"] = worker.done()
        return real(*args, **kwargs)

    import kestrel.services.backup as backup_mod

    backup_mod.restore_backup = spy
    app_mod.stop_parked_loops = recorded
    try:
        transport = httpx.ASGITransport(app=build_app(worker=False), client=("127.0.0.1", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            r = await c.post("/settings/restore", files={
                "backup_file": ("b.zip", archive.read_bytes(), "application/zip")})
    finally:
        backup_mod.restore_backup = real
        app_mod.stop_parked_loops = real_stop
    assert r.status_code == 200, r.text
    assert seen == {"lane_done": True, "worker_done": True}
    assert len(stops) == 1, "the parked loops are stopped exactly once on a restore"
    assert "lane cancelled" not in loops["events"]
    _own, worker2, lane2 = app_mod._current_work_loops()
    assert not lane2.done()
    await _settle((worker2, lane2))
    await reset_engine()


async def test_the_hold_waits_for_a_lane_pass_and_the_lane_marks_its_pass(monkeypatch):
    """The wait sees the lane parked only between passes: a pass clears `_lane_idle` from its
    settings read on, and sets it again when the pass ends."""
    from kestrel.config import get_settings
    from kestrel.queue import queue as queue_mod
    from kestrel.services import setting_overrides

    lane_idle = asyncio.Event()
    lane_idle.set()
    cycle_idle = asyncio.Event()
    cycle_idle.set()
    monkeypatch.setattr(app_mod, "_lane_idle", lane_idle)
    monkeypatch.setattr(app_mod, "_cycle_idle", cycle_idle)
    monkeypatch.setitem(app_mod._work_loops, "app_stop", None)
    stop = asyncio.Event()
    seen: list[bool] = []

    async def settings_read(_s, *a, **kw):
        seen.append(lane_idle.is_set())
        assert not await app_mod.wait_for_idle_cycle(0.05), "the wait passed during a pass"
        return get_settings()

    async def release(*_a, **_kw):
        stop.set()  # one pass is enough
        return 0

    monkeypatch.setattr(setting_overrides, "load_settings_with_db", settings_read)
    monkeypatch.setattr(queue_mod, "release_holds", release)
    await asyncio.wait_for(app_mod._online_lane(stop), 30)
    assert seen == [False]
    assert lane_idle.is_set()
    assert await app_mod.wait_for_idle_cycle(0.05)


def test_the_cycle_stays_busy_through_its_housekeeping():
    """Design 5 R1, review 3 F3: the worker's idle mark for a cycle that goes on to retention is
    set only in a `finally` after `_housekeeping`, so the hold's wait covers it."""
    import ast
    from importlib import resources

    tree = ast.parse(resources.files("kestrel.web").joinpath("app.py").read_text("utf-8"))
    loop = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_worker_loop")
    guarded = [
        n for n in ast.walk(loop) if isinstance(n, ast.Try)
        and any("_housekeeping" in ast.unparse(s) for s in n.body)
        and any("_cycle_idle.set()" in ast.unparse(s) for s in n.finalbody)
    ]
    assert guarded, "_housekeeping runs outside the cycle's busy span"


async def test_the_hold_wait_does_not_pass_while_the_cycle_is_in_its_housekeeping(monkeypatch):
    """The same rule by behavior (review of A3): the real worker loop runs one idle cycle. While
    its housekeeping runs the cycle still reads busy and the hold's wait does not pass; once the
    housekeeping has ended the wait passes."""
    from kestrel.services import maintenance
    from tests.test_scan_activity import _patch_loop, _seed

    await _seed()
    cycle_idle = asyncio.Event()
    cycle_idle.set()
    lane_idle = asyncio.Event()
    lane_idle.set()
    monkeypatch.setattr(app_mod, "_cycle_idle", cycle_idle)
    monkeypatch.setattr(app_mod, "_lane_idle", lane_idle)
    monkeypatch.setattr(app_mod, "_paused", asyncio.Event())  # not paused, no hold, no quit
    monkeypatch.setattr(maintenance, "_owner", None)
    monkeypatch.setattr(maintenance, "_shutting_down", False)
    monkeypatch.setitem(app_mod._work_loops, "app_stop", None)
    stop = asyncio.Event()
    _patch_loop(monkeypatch, stop, scrape_work=False)  # the first idle wait ends the loop
    seen: list[bool] = []

    async def housekeeping(_sm, _stop):
        seen.append(cycle_idle.is_set())
        seen.append(await app_mod.wait_for_idle_cycle(0.05))

    monkeypatch.setattr(app_mod, "_housekeeping", housekeeping)
    await asyncio.wait_for(app_mod._worker_loop(stop), 30)
    assert seen == [False, False], "the cycle read idle while its housekeeping ran"
    assert cycle_idle.is_set()
    assert await app_mod.wait_for_idle_cycle(0.05)
    await reset_engine()


async def test_a_loop_that_ends_under_a_second_operation_starts_no_loop_in_its_unit(
    loops, monkeypatch
):
    """Review of A3: a first operation refused and left the lane in its call, so a respawn is
    owed. The lane returns while a second operation owns maintenance and awaits it. Nothing is
    started then: the second operation's unit runs with no loop alive, and its own exit starts
    the worker and the lane exactly once."""
    from kestrel.services import maintenance

    monkeypatch.setattr(maintenance, "_shutting_down", False)
    loops["busy"] = True
    app_mod._spawn_work_loops(loops["app_stop"])
    await asyncio.wait_for(loops["in_call"].wait(), 30)
    _own, _worker, lane = app_mod._current_work_loops()
    first: list[bool] = []

    async def refused() -> None:
        async with app_mod.work_loops_stopped(0.2) as stopped:
            first.append(stopped)

    await maintenance.begin("reset", refused).task
    assert first == [False] and not lane.done()

    awaiting = asyncio.Event()
    real_wait = app_mod._wait_unless_quit

    async def noted(aws, limit_s):
        aws = set(aws)
        if lane in aws:
            awaiting.set()
        return await real_wait(aws, limit_s)

    monkeypatch.setattr(app_mod, "_wait_unless_quit", noted)
    unit: list[object] = []

    async def second() -> None:
        async with app_mod.work_loops_stopped(3600.0) as stopped:
            unit.append(stopped)
            unit.append(loops["spawned"])
            unit.append([t.done() for t in app_mod._current_work_loops()[1:]])

    op = maintenance.begin("restore", second)
    await asyncio.wait_for(awaiting.wait(), 30)
    loops["release"].set()  # the lane's call returns while the second operation owns maintenance
    await asyncio.wait_for(op.task, 30)
    assert unit == [True, 1, [True, True]], "a loop was started into the second operation's unit"
    await _until(lambda: loops["spawned"] == 2, "the fresh loops after the second operation")
    await asyncio.sleep(0.05)
    assert loops["spawned"] == 2, "the loops were started twice"
    assert "lane cancelled" not in loops["events"] and "worker cancelled" not in loops["events"]
    _own, worker2, lane2 = app_mod._current_work_loops()
    await _settle((worker2, lane2))

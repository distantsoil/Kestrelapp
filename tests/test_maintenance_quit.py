"""#163 A4: a quit during a restore or a reset (design 3a), and the two review notes on A1.

INVARIANT: while a restore or reset owns maintenance no queue work, send or second operation
runs. A quit refuses every later operation; an operation still waiting for the loops refuses at
once with nothing changed and starts no loop; one in its unit is waited for at most
MAINTENANCE_QUIT_WAIT_S, and past that bound the quit writes nothing into the database the unit
is replacing. The hold never stays closed after the operation's task has ended.

The loops are stand-ins and every slow step is an event the test sets (no model, no network).
Waits are hang guards or the code's own constants (D-PROC-22). Invented text only."""

from __future__ import annotations

import ast
import asyncio
from importlib import resources

import pytest
import structlog

from kestrel.db.engine import reset_engine
from kestrel.services import maintenance
from kestrel.web import app as app_mod
from tests.test_maintenance_stops_loops import _fresh_db, _settle, _until, loops  # noqa: F401

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

HANG_GUARD_S = 60.0


@pytest.fixture
def coordinator(monkeypatch):
    """No owner, no quit begun, no waiters; put back in teardown (KF-006)."""
    monkeypatch.setattr(maintenance, "_owner", None)
    monkeypatch.setattr(maintenance, "_shutting_down", False)
    monkeypatch.setattr(maintenance, "_quit_waiters", set())
    yield maintenance
    assert maintenance.owner() is None, "a test left an operation owning maintenance"


# ------------------------------------------------------------------------ T-quit-ceiling


def test_the_quit_ceiling_fits_each_branch():
    """Design 3a (review 3 F2): each branch, from the code's own terms, ends at least 5 s inside
    the desktop shell's QUIT_JOIN_S. Exclusive: the unit's wait, then release and unload (no
    loop is running). Closing: the wait ends at once, then the existing quit form at the largest
    grace the setting allows."""
    from kestrel.config import Server
    from kestrel.desktop import shell
    from kestrel.web import serve

    uvicorn_sleep = 0.1
    exclusive = (uvicorn_sleep + serve.GRACEFUL_REQUEST_S + maintenance.MAINTENANCE_QUIT_WAIT_S
                 + app_mod.RELEASE_WAIT_S + app_mod.UNLOAD_WAIT_S)
    closing = (uvicorn_sleep + serve.GRACEFUL_REQUEST_S + Server(quit_grace_s=10_000).quit_grace_s
               + app_mod.CANCEL_WAIT_S + app_mod.RELEASE_WAIT_S + app_mod.UNLOAD_WAIT_S)
    assert exclusive <= shell.QUIT_JOIN_S - 5, exclusive
    assert closing <= shell.QUIT_JOIN_S - 5, closing


# ------------------------------------------------------------------------- on_shutdown


async def test_with_no_operation_the_quit_step_returns_and_refuses_a_later_begin(coordinator):
    assert await asyncio.wait_for(maintenance.on_shutdown(), HANG_GUARD_S) is True
    assert maintenance.shutting_down() and app_mod.app_stopping()

    async def body() -> None:
        raise AssertionError("a begin after the quit ran its body")

    with pytest.raises(maintenance.Busy):
        maintenance.begin("reset", body)
    assert not maintenance.closed()
    maintenance.end_shutdown()
    assert not maintenance.shutting_down()


async def test_a_quit_wakes_an_operation_waiting_for_a_cycle_and_it_changes_nothing(
    coordinator, monkeypatch
):
    """Closing, at the wait (design 3 step 3): a cycle is still running. The quit ends the wait at
    once (the deadline is far away) and the operation refuses; nothing past the check runs."""
    monkeypatch.setattr(app_mod, "_cycle_idle", asyncio.Event())  # a cycle is mid-flight
    monkeypatch.setattr(app_mod, "_lane_idle", asyncio.Event())
    monkeypatch.setitem(app_mod._work_loops, "app_stop", asyncio.Event())
    seen: list[object] = []
    waiting = asyncio.Event()
    real_wait = app_mod._wait_unless_quit

    async def noted(aws, limit_s):
        waiting.set()
        return await real_wait(aws, limit_s)

    monkeypatch.setattr(app_mod, "_wait_unless_quit", noted)

    async def body() -> None:
        async with app_mod.work_loops_stopped(3600.0) as stopped:
            seen.append(stopped)
            if stopped and not app_mod.app_stopping():
                seen.append("changed")

    op = maintenance.begin("reset", body)
    await asyncio.wait_for(waiting.wait(), HANG_GUARD_S)
    assert await asyncio.wait_for(maintenance.on_shutdown(3600.0), HANG_GUARD_S) is True
    await op.task
    assert seen == [False]
    assert not maintenance.closed()
    maintenance.end_shutdown()


async def test_a_quit_wakes_the_stop_and_await_and_no_loop_is_started(coordinator, loops):  # noqa: F811
    """Closing, at the stop-and-await (design 3 step 5): the lane is in an online call that
    ignores its stop. The quit ends the await at once; the operation refuses; the lane stays the
    registered loop for the lifespan's own stop, and no loop is started when it returns."""
    await _fresh_db()
    loops["busy"] = True
    app_mod._spawn_work_loops(loops["app_stop"])
    await asyncio.wait_for(loops["in_call"].wait(), HANG_GUARD_S)
    _own, _worker, lane = app_mod._current_work_loops()
    seen: list[bool] = []

    async def body() -> None:
        async with app_mod.work_loops_stopped(3600.0) as stopped:
            seen.append(stopped)

    op = maintenance.begin("restore", body)
    await _until(lambda: _worker.done(), "the parked worker returned")
    assert await asyncio.wait_for(maintenance.on_shutdown(3600.0), HANG_GUARD_S) is True
    await op.task
    assert seen == [False]
    assert app_mod._current_work_loops()[2] is lane
    loops["release"].set()
    await asyncio.wait_for(asyncio.shield(lane), HANG_GUARD_S)
    await asyncio.sleep(0.05)
    assert loops["spawned"] == 1, "a loop was started during the quit"
    assert "lane cancelled" not in loops["events"]
    maintenance.end_shutdown()


async def test_a_unit_running_past_the_bound_is_left_and_logged(coordinator):
    """Exclusive overrun (design 3a): the quit step waits at most its bound, never cancels the
    operation, logs it, and answers False so the lifespan skips the hand-back."""
    release = asyncio.Event()

    async def body() -> str:
        await release.wait()
        return "done"

    op = maintenance.begin("restore", body)
    await asyncio.sleep(0)
    with structlog.testing.capture_logs() as logs:
        assert await maintenance.on_shutdown(0.05) is False
    assert any(e["event"] == "maintenance_unit_unfinished_at_quit" for e in logs), logs
    assert not op.task.done(), "the quit step cancelled the operation"
    release.set()
    assert await op.task == "done"
    assert not maintenance.closed()
    maintenance.end_shutdown()


# ------------------------------------------------- SD3b: a forced exit (a second Ctrl+C)
async def test_a_unit_cancelled_by_a_forced_exit_is_logged_and_starts_no_loop(coordinator, loops):  # noqa: F811
    """Design 3a SD3b: a second Ctrl+C makes uvicorn skip the lifespan, so the quit step never
    runs and asyncio.run cancels the operation wherever it is. Cancelled in its unit, it logs
    maintenance_unit_unfinished_at_quit once, starts no loop and leaves the hold open."""
    await _fresh_db()
    app_mod._spawn_work_loops(loops["app_stop"])
    in_unit = asyncio.Event()

    async def body() -> None:
        async with app_mod.work_loops_stopped(3600.0) as stopped:
            assert stopped
            in_unit.set()
            await asyncio.Event().wait()  # the unit, still running when the process is torn down

    op = maintenance.begin("restore", body)
    await asyncio.wait_for(in_unit.wait(), HANG_GUARD_S)
    with structlog.testing.capture_logs() as logs:
        op.task.cancel()  # what asyncio.run does to every pending task
        await asyncio.wait({op.task}, timeout=HANG_GUARD_S)
        await asyncio.sleep(0.05)
    assert op.task.cancelled() and op.finished.cancelled()
    unfinished = [e for e in logs if e["event"] == "maintenance_unit_unfinished_at_quit"]
    assert unfinished == [
        {"event": "maintenance_unit_unfinished_at_quit", "log_level": "warning",
         "kind": "restore", "forced": True}
    ], logs
    assert loops["spawned"] == 1, "a loop was started while the process was torn down"
    assert not maintenance.closed()


async def test_an_operation_cancelled_before_its_unit_logs_no_unfinished_unit(
    coordinator, monkeypatch
):
    """The same forced exit while the operation still waits for the loops: nothing was changed,
    so no unit is reported as unfinished."""
    monkeypatch.setattr(app_mod, "_cycle_idle", asyncio.Event())  # a cycle is mid-flight
    monkeypatch.setattr(app_mod, "_lane_idle", asyncio.Event())
    monkeypatch.setitem(app_mod._work_loops, "app_stop", asyncio.Event())
    waiting = asyncio.Event()
    real_wait = app_mod._wait_unless_quit
    seen: list[object] = []

    async def noted(aws, limit_s):
        waiting.set()
        return await real_wait(aws, limit_s)

    monkeypatch.setattr(app_mod, "_wait_unless_quit", noted)

    async def body() -> None:
        async with app_mod.work_loops_stopped(3600.0) as stopped:
            seen.append(stopped)

    op = maintenance.begin("reset", body)
    await asyncio.wait_for(waiting.wait(), HANG_GUARD_S)
    with structlog.testing.capture_logs() as logs:
        op.task.cancel()
        await asyncio.wait({op.task}, timeout=HANG_GUARD_S)
    assert op.task.cancelled()
    assert seen == [], "the operation reached its unit"
    assert [e for e in logs if e["event"] == "maintenance_unit_unfinished_at_quit"] == []
    assert not maintenance.closed()


async def test_a_unit_that_ends_on_its_own_logs_no_unfinished_unit(coordinator, loops):  # noqa: F811
    """A restore or reset that ran its unit to the end, and one that failed in it, report no
    unfinished unit: only a cancel in the unit does."""
    await _fresh_db()
    app_mod._spawn_work_loops(loops["app_stop"])

    async def fails() -> None:
        async with app_mod.work_loops_stopped(3600.0) as stopped:
            assert stopped
            raise ValueError("invented failure in the unit")

    with structlog.testing.capture_logs() as logs:
        op = maintenance.begin("reset", fails)
        await asyncio.wait({op.task}, timeout=HANG_GUARD_S)
    assert isinstance(op.task.exception(), ValueError)
    assert [e for e in logs if e["event"] == "maintenance_unit_unfinished_at_quit"] == []
    assert not maintenance.closed()


async def test_the_quit_skips_the_hand_back_only_when_a_unit_overran(monkeypatch):
    """`hand_back=False` writes nothing into the database the unit is replacing: no lease
    release, no cut-off run closed. The default still does both."""
    from kestrel.queue.queue import TaskQueue

    await _fresh_db()
    wrote: list[str] = []

    async def release(self, *a, **kw):
        wrote.append("released")
        return 0

    async def close_runs(_sm):
        wrote.append("closed runs")

    monkeypatch.setattr(TaskQueue, "release_all_leased", release)
    monkeypatch.setattr(app_mod, "_close_cut_off_runs", close_runs)
    with structlog.testing.capture_logs() as logs:
        await app_mod._graceful_worker_shutdown(None, asyncio.Event(), 0.0, hand_back=False)
    assert wrote == []
    assert any(e["event"] == "maintenance_hand_back_skipped" for e in logs), logs
    await app_mod._graceful_worker_shutdown(None, asyncio.Event(), 0.0)
    assert wrote == ["released", "closed runs"]


def test_the_lifespan_waits_for_maintenance_before_it_stops_anything():
    """Step 0 is the lifespan's first shutdown step, before the stop is set, and its answer
    decides the hand-back; the quit state ends with the lifespan."""
    tree = ast.parse(resources.files("kestrel.web").joinpath("app.py").read_text("utf-8"))
    life = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
    final = next(n for n in ast.walk(life) if isinstance(n, ast.Try) and n.finalbody).finalbody
    text = [ast.unparse(s) for s in final]
    step0 = next(i for i, s in enumerate(text) if "maintenance.on_shutdown()" in s)
    stop_at = next(i for i, s in enumerate(text) if s == "stop.set()")
    assert step0 < stop_at
    assert any("hand_back=maintenance_done" in s for s in text)
    # The quit state ends in a `finally` around the whole lifespan, so no failed step skips it.
    outer = next(n for n in ast.walk(tree)
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan_then_end_quit")
    ending = next(n for n in ast.walk(outer) if isinstance(n, ast.Try) and n.finalbody)
    assert [ast.unparse(s) for s in ending.finalbody] == ["maintenance.end_shutdown()"]
    assert ast.unparse(ending.body[0]).startswith("async with lifespan(app):")
    assert "lifespan=lifespan_then_end_quit" in ast.unparse(tree)


# ---------------------------------------------------- the lifespan, run (review of A4)


@pytest.fixture
def lifespan_app(coordinator, loops, monkeypatch):  # noqa: F811
    """The real lifespan with a worker, on stand-in loops: no model, no network, no seeding.
    The delayed first spawn is short; each test names the task that makes it."""
    async def idle(stop):
        await stop.wait()

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(app_mod, "WORKER_DELAY_S", 0.05)
    for name in ("_delivery_loop", "_stall_monitor", "_setup_models_loop", "_update_loop"):
        monkeypatch.setattr(app_mod, name, idle)
    for name in ("_seed_shipped_sources", "_seed_shipped_layouts", "_apply_keep_awake",
                 "_start_mcp_if_enabled", "_mark_update_seen", "_rebuild_generated_sources",
                 "_release_models_on_quit"):
        monkeypatch.setattr(app_mod, name, noop)
    return loops


def _first_spawner() -> asyncio.Task:
    return next(t for t in asyncio.all_tasks() if t.get_name() == "background-loops")


async def test_the_first_spawn_starts_no_loop_once_the_quit_began(lifespan_app):
    """The quit window: the quit's first step is waiting for a restore in its unit when the
    delayed first spawn comes due. No worker or lane is started into the data being replaced,
    then or after the unit ends."""
    await _fresh_db()
    app = app_mod.build_app(worker=True)
    life = app.router.lifespan_context(app)
    await life.__aenter__()
    release = asyncio.Event()

    async def body() -> None:
        await release.wait()

    op = maintenance.begin("restore", body)  # in the same step: before the delay can end
    spawner = _first_spawner()
    leaving = asyncio.create_task(life.__aexit__(None, None, None))
    await _until(maintenance.shutting_down, "the quit's first step")
    await asyncio.wait({spawner}, timeout=HANG_GUARD_S)
    assert spawner.done(), "the first spawn never came due"
    assert not leaving.done(), "the quit did not wait for the unit"
    assert lifespan_app["spawned"] == 0, "a loop was started during the quit's wait"
    assert app_mod._current_work_loops() == (None, None, None)
    release.set()
    await asyncio.wait_for(leaving, HANG_GUARD_S)
    await op.task
    assert lifespan_app["spawned"] == 0
    await reset_engine()


async def test_the_first_spawn_waits_for_a_restore_or_reset_to_end(lifespan_app, monkeypatch):
    """The hold: a restore owns maintenance when the delayed first spawn comes due. The spawn
    waits for it (never cancelling it) and starts the worker and the lane once it has ended."""
    await _fresh_db()
    app = app_mod.build_app(worker=True)
    life = app.router.lifespan_context(app)
    await life.__aenter__()
    release = asyncio.Event()

    async def body() -> None:
        await release.wait()

    op = maintenance.begin("restore", body)
    waiting = asyncio.Event()
    real_wait = app_mod._wait_unless_quit

    async def noted(aws, limit_s):
        aws = set(aws)
        if op.finished in aws:
            waiting.set()
        return await real_wait(aws, limit_s)

    monkeypatch.setattr(app_mod, "_wait_unless_quit", noted)
    await _until(lambda: waiting.is_set() or lifespan_app["spawned"], "the first spawn came due")
    assert lifespan_app["spawned"] == 0, "a loop was started under the hold"
    assert not op.task.done(), "the first spawn cut the operation short"
    release.set()
    await _until(lambda: lifespan_app["spawned"] == 1, "the first spawn after the hold")
    assert await op.task is None
    _own, worker, lane = app_mod._current_work_loops()
    assert not worker.done() and not lane.done()
    await asyncio.wait_for(life.__aexit__(None, None, None), HANG_GUARD_S)
    assert worker.done() and lane.done()
    assert lifespan_app["spawned"] == 1
    await reset_engine()


async def test_a_shutdown_step_that_raises_still_ends_the_quit_state(coordinator, monkeypatch):
    """`end_shutdown` runs in a `finally`: a step that raises during the lifespan's shutdown does
    not leave every later restore or reset in this process refused."""
    def broken():
        raise RuntimeError("an invented shutdown failure")

    await _fresh_db()
    app = app_mod.build_app(worker=False)
    life = app.router.lifespan_context(app)
    await life.__aenter__()
    monkeypatch.setattr(app_mod, "_current_work_loops", broken)
    with pytest.raises(RuntimeError, match="an invented shutdown failure"):
        await life.__aexit__(None, None, None)
    assert not maintenance.shutting_down()
    assert not app_mod.app_stopping()
    await reset_engine()


# --------------------------------------------------------------------- review notes on A1


async def test_a_run_cancelled_before_its_first_step_reopens_the_hold(coordinator):
    """Review note 1: a `_run` cancelled before it ran (the loop closing) never reaches its
    `finally`; the task's done callback reopens the hold and resolves `finished`."""
    ran: list[str] = []

    async def body() -> None:
        ran.append("body")

    op = maintenance.begin("reset", body)
    assert maintenance.closed()
    op.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await op.task
    assert ran == []
    assert not maintenance.closed()
    assert op.finished.cancelled()


async def _failing_restore(monkeypatch, tmp_path, *, page_leaves: bool):
    """Post a restore whose unit fails after the request is (or is not) cancelled. Returns the
    captured log events and the request task, done."""
    import httpx

    from kestrel.services import backup as bk
    from kestrel.services.backup import create_backup
    from kestrel.web.app import build_app

    await _fresh_db()
    archive = await asyncio.to_thread(create_backup, tmp_path)
    monkeypatch.setattr(maintenance, "_owner", None)
    started, fail = asyncio.Event(), asyncio.Event()

    async def failing(*_a, **_kw):
        started.set()
        await fail.wait()
        raise OSError("invented: the disk went away")

    monkeypatch.setattr(bk, "restore_while_running", failing)
    transport = httpx.ASGITransport(app=build_app(worker=False), client=("127.0.0.1", 5000))
    with structlog.testing.capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            request = asyncio.create_task(c.post("/settings/restore", files={
                "backup_file": ("b.zip", archive.read_bytes(), "application/zip")}))
            await asyncio.wait_for(started.wait(), HANG_GUARD_S)
            op = maintenance.owner()
            assert op is not None
            for _ in range(int(page_leaves)):
                request.cancel()
                await asyncio.wait({request}, timeout=HANG_GUARD_S)
            fail.set()
            await asyncio.wait_for(asyncio.shield(op.task), HANG_GUARD_S)
            await asyncio.wait({request}, timeout=HANG_GUARD_S)
    return [e for e in logs if e["event"] == "restore_failed"], request


async def test_a_restore_that_fails_after_the_page_left_is_still_logged(monkeypatch, tmp_path):
    """Review note 2: the restore's failure line is written by the operation, so a page that
    went away (its request cancelled) still leaves it."""
    failed, request = await _failing_restore(monkeypatch, tmp_path, page_leaves=True)
    assert request.cancelled()
    assert [e["error_type"] for e in failed] == ["OSError"]


async def test_a_restore_failure_the_page_sees_is_logged_once(monkeypatch, tmp_path):
    failed, request = await _failing_restore(monkeypatch, tmp_path, page_leaves=False)
    r = request.result()
    assert r.status_code == 200 and "Restore failed" in r.text
    assert [e["error_type"] for e in failed] == ["OSError"]

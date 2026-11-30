"""Model downloads and builds survive a restore and a reset (#184 N2, D-QUEUE-21).

INVARIANT: a restore or a reset keeps every live task row of a model download or build (the whole
batch, any status, its own id), and those rows come from the live database only, never from the
backup. A follow-up draft the restore imports never collides with one of them. All text is
invented; nothing touches the network."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3

import pytest

from kestrel import paths
from kestrel.db.engine import get_sessionmaker, reset_engine
from kestrel.services import model_tasks
from kestrel.services.backup import create_backup, restore_backup
from tests.test_restore_import import NOW, _exec, _fresh_db, _this_computer

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

LEASE = "2099-01-01T00:00:00+00:00"
COLS = "id, type, status, payload, attempts, max_attempts, lease_until, worker_id"


def _task(tid: int, type_: str, payload: dict, status: str, *, worker=None, lease=None,
          attempts=0) -> None:
    _exec(
        "INSERT INTO task (id, type, payload, status, priority, attempts, max_attempts, "
        "lease_until, worker_id, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, 5, ?, ?, ?, ?)",
        (tid, type_, json.dumps(payload), status, attempts, lease, worker, NOW, NOW),
    )


def _model_rows() -> list[tuple]:
    return _exec(f"SELECT {COLS} FROM task WHERE type IN ('ollama_pull', 'ollama_create') "  # noqa: S608
                 "ORDER BY id")


def _build(tier: str, batch: str) -> dict:
    return {"name": f"kestrel-{tier}", "tier": tier, "base": f"invented-base-{tier}",
            "modelfile": "FROM invented-base", "profile": "invented-profile", "batch": batch}


def _live_batch() -> None:
    """This computer, mid-setup: a finished pull, one build done, one running, one waiting."""
    _task(1, "ollama_pull", {"tag": "invented-base:1b", "batch": "live"}, "done")
    _task(2, "ollama_create", _build("tier1", "live"), "done")
    _task(3, "ollama_create", _build("tier2", "live"), "leased",
          worker=model_tasks.WORKER_ID, lease=LEASE, attempts=1)
    _task(4, "ollama_create", _build("tier3", "live"), "pending")


def _backup_with_its_own_queue(tmp_path):
    """A backup whose computer had model work of its own and one finished follow-up draft, all at
    ids 1 to 3 (the ids this computer's rows use)."""
    _fresh_db()
    paths.seed_config()
    _exec("INSERT INTO org (name, normalized_name, first_seen_at, last_seen_at) VALUES "
          "('Invented Backup Org', 'invented backup org', ?, ?)", (NOW, NOW))
    _task(1, "follow_up", {"pursuit_id": 41, "result": {"subject": "Invented", "body": "Hi",
                                                        "checks": []}}, "done")
    _task(2, "ollama_pull", {"tag": "registry.invented.example/x:latest", "batch": "theirs"},
          "pending")
    _task(3, "ollama_create", _build("tier2", "theirs"), "leased", worker="other", lease=LEASE)
    return create_backup(tmp_path)


def test_a_restore_keeps_every_live_model_row_and_imports_none_from_the_backup(tmp_path):
    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()
    before = _model_rows()

    restore_backup(archive)

    assert _model_rows() == before
    assert _exec("SELECT COUNT(*) FROM task WHERE payload LIKE '%theirs%'") == [(0,)]
    assert _exec("SELECT name FROM org") == [("Invented Backup Org",)]


def test_an_imported_follow_up_draft_is_renumbered_past_the_live_rows(tmp_path):
    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()

    restore_backup(archive)

    drafts = _exec("SELECT id, status, payload FROM task WHERE type = 'follow_up'")
    assert len(drafts) == 1
    tid, status, payload = drafts[0]
    assert tid > 4 and status == "done"
    assert json.loads(payload)["result"]["body"] == "Hi"


def test_the_build_batch_still_records_its_profile_after_a_restore(tmp_path, monkeypatch):
    """The narrow fix (only the leased row) broke this: the batch looked one build long."""
    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()
    restore_backup(archive)
    asyncio.run(reset_engine())
    saved: list[str] = []
    monkeypatch.setattr(model_tasks.profiles, "save_active_profile",
                        lambda profile, *_a, **_k: saved.append(profile))
    from kestrel.queue.queue import TaskQueue

    async def finish_the_batch() -> bool:
        sm = get_sessionmaker()
        queue = TaskQueue(sm)
        assert await queue.complete(3, worker_id=model_tasks.WORKER_ID)
        assert not await model_tasks._record_profile_if_batch_done(sm, _build("tier2", "live"))
        leased = await queue.lease(model_tasks.WORKER_ID, types=list(model_tasks.TYPES),
                                   lease_seconds=60)
        assert leased is not None and leased.id == 4
        assert await queue.complete(4, worker_id=model_tasks.WORKER_ID)
        done = await model_tasks._record_profile_if_batch_done(sm, _build("tier3", "live"))
        await reset_engine()
        return done

    assert asyncio.run(finish_the_batch())
    assert saved == ["invented-profile"]


def test_a_restore_that_fails_before_the_write_leaves_the_live_rows_as_they_were(
        tmp_path, monkeypatch):
    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()
    before = _model_rows()
    from kestrel.services import backup as bk

    carry = bk._carry_model_tasks

    def carried_then_locked(*args) -> None:
        carry(*args)  # the rows are in the new database; the live one is not written yet
        raise sqlite3.OperationalError("invented lock")

    monkeypatch.setattr(bk, "_carry_model_tasks", carried_then_locked)
    with pytest.raises(sqlite3.OperationalError):
        restore_backup(archive)

    assert _model_rows() == before
    assert _exec("SELECT COUNT(*) FROM org") == [(0,)]


def test_a_reset_keeps_the_model_rows_and_empties_the_rest():
    from kestrel.services.reset import _empty_tables

    _this_computer()
    _live_batch()
    _task(9, "t1", {"opportunity_id": 7}, "pending")
    _exec("INSERT INTO org (name, normalized_name, first_seen_at, last_seen_at) VALUES "
          "('Invented Org', 'invented org', ?, ?)", (NOW, NOW))
    before = _model_rows()

    async def go() -> None:
        await _empty_tables(get_sessionmaker())
        await reset_engine()

    asyncio.run(go())

    assert _model_rows() == before
    assert _exec("SELECT COUNT(*) FROM task WHERE type = 't1'") == [(0,)]
    assert _exec("SELECT COUNT(*) FROM org") == [(0,)]


def test_the_carried_types_are_the_model_task_types():
    from kestrel.services.backup import CARRIED_TASK_TYPES

    assert CARRIED_TASK_TYPES == model_tasks.TYPES


def test_a_model_row_that_reached_the_new_database_from_the_backup_is_not_kept(
        tmp_path, monkeypatch):
    """The import brings no model row today; the carry removes one anyway, so a later change to
    the import cannot let a backup queue a download here."""
    from kestrel.services import backup as bk

    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()
    before = _model_rows()
    imported = bk._import_follow_up_drafts

    def leaky(source, target):
        n = imported(source, target)
        con = sqlite3.connect(str(target))
        try:
            with con:
                con.execute("INSERT INTO task (type, payload, status, priority, attempts, "
                            "max_attempts, created_at, updated_at) VALUES ('ollama_pull', ?, "
                            "'pending', 0, 0, 3, ?, ?)",
                            (json.dumps({"tag": "registry.invented.example/theirs"}), NOW, NOW))
        finally:
            con.close()
        return n

    monkeypatch.setattr(bk, "_import_follow_up_drafts", leaky)
    restore_backup(archive)

    assert _model_rows() == before


def test_a_setup_cancel_made_while_the_restore_writes_is_kept(tmp_path, monkeypatch):
    """Round 1 review: a Cancel on Setup that committed between the carry's read and the write
    was reverted by the write (the cancelled rows came back leased and pending). The restore the
    app runs holds the setup loop's task writes for the carry and the write, so the Cancel waits
    and lands in the restored database."""
    import threading

    from kestrel.services import backup as bk

    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()
    asyncio.run(reset_engine())
    carry = bk._carry_model_tasks
    state: dict = {"done": threading.Event()}

    async def cancel() -> None:
        async with get_sessionmaker()() as s:
            await model_tasks.cancel_all(s)
        state["done"].set()

    def carried_then_cancelled(*args) -> int:
        n = carry(*args)
        state["future"] = asyncio.run_coroutine_threadsafe(cancel(), state["loop"])
        # The Cancel either committed already (nothing holds it) or waits behind the restore.
        tick = threading.Event()
        for _ in range(3000):
            if state["done"].is_set() or model_tasks.held_writes_waiting():
                break
            tick.wait(0.01)
        return n

    monkeypatch.setattr(bk, "_carry_model_tasks", carried_then_cancelled)

    async def go() -> None:
        state["loop"] = asyncio.get_running_loop()
        await bk.restore_while_running(archive)
        await asyncio.wait_for(asyncio.wrap_future(state["future"]), 30)
        await reset_engine()

    asyncio.run(go())

    assert [(r[0], r[2]) for r in _model_rows()] == [
        (1, "done"), (2, "done"), (3, "cancelled"), (4, "cancelled")]


def _restore_with_a_write_in_the_window(tmp_path, monkeypatch, write, *, cancel_restore=False):
    """Run the app's restore; inside the restore thread, after the carry read the rows and before
    the database write, start WRITE on the loop and wait until it either committed (nothing held
    it) or waits on the gate. With CANCEL_RESTORE, the restore's awaiter is cancelled first (a
    quit while the restore runs) and the thread waits for that cancel to land."""
    import threading

    from kestrel.services import backup as bk

    archive = _backup_with_its_own_queue(tmp_path)
    _this_computer()
    _live_batch()
    asyncio.run(reset_engine())
    carry = bk._carry_model_tasks
    state: dict = {"done": threading.Event(), "cancelled": threading.Event()}
    scheduled = asyncio.Event()  # bound to the loop below on first wait

    async def run_write() -> None:
        await write()
        state["done"].set()

    def carried_then_written(*args) -> int:
        n = carry(*args)
        tick = threading.Event()
        if cancel_restore:
            state["loop"].call_soon_threadsafe(state["restore"].cancel)
            for _ in range(3000):
                if state["cancelled"].is_set():
                    break
                tick.wait(0.01)
        state["future"] = asyncio.run_coroutine_threadsafe(run_write(), state["loop"])
        state["loop"].call_soon_threadsafe(scheduled.set)
        for _ in range(3000):
            if state["done"].is_set() or model_tasks.held_writes_waiting():
                break
            tick.wait(0.01)
        return n

    monkeypatch.setattr(bk, "_carry_model_tasks", carried_then_written)

    async def go() -> None:
        state["loop"] = asyncio.get_running_loop()
        state["restore"] = asyncio.ensure_future(bk.restore_while_running(archive))
        if cancel_restore:
            with contextlib.suppress(asyncio.CancelledError):
                await state["restore"]
            state["cancelled"].set()
        else:
            await state["restore"]
        await asyncio.wait_for(scheduled.wait(), 60)
        await asyncio.wait_for(asyncio.wrap_future(state["future"]), 60)
        await reset_engine()

    asyncio.run(go())


async def _cancel_setup() -> None:
    async with get_sessionmaker()() as s:
        await model_tasks.cancel_all(s)


def test_a_cancel_of_the_restore_awaiter_keeps_the_gate_until_the_restore_ends(
        tmp_path, monkeypatch):
    """Round 2 review: a quit cancelled the restore's await while the thread was at the carry;
    the gate was released with it, and a Setup cancel then committed and was reverted."""
    _restore_with_a_write_in_the_window(tmp_path, monkeypatch, _cancel_setup, cancel_restore=True)

    assert [(r[0], r[2]) for r in _model_rows()] == [
        (1, "done"), (2, "done"), (3, "cancelled"), (4, "cancelled")]


def test_the_quit_lease_hand_back_during_a_restore_is_kept(tmp_path, monkeypatch):
    """Round 2 review: the quit's lease hand-back (every lease, the setup loop's included) ran
    without the gate, so the write put the handed-back row back to leased."""
    from kestrel.web import app as app_mod

    async def quit_hand_back() -> None:
        await app_mod._graceful_worker_shutdown(None, asyncio.Event(), grace_s=0)

    _restore_with_a_write_in_the_window(tmp_path, monkeypatch, quit_hand_back)

    assert [(r[0], r[2], r[7]) for r in _model_rows()] == [
        (1, "done", None), (2, "done", None), (3, "pending", None), (4, "pending", None)]

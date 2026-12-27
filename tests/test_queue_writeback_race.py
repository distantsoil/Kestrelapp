"""DIS-83 (D-SCORE-919 residual): a task payload write-back never overwrites a request stamp that
landed after it read the row.

The queue's fail, engine wait, defer and give back read the task, then write its payload. A
person's Score again or Try again can commit between that read and that write. Each test pauses
the write-back right after its read, commits the request from another session, lets the
write-back go on, and requires the request to still be on the row. All text is invented; no
model, no network, no sleeping: the pause is a hook at the exact point, not a timer."""

from __future__ import annotations

from unittest.mock import ANY

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.models import Opportunity, Task
from kestrel.pipeline.tasks import enqueue_once
from kestrel.queue import TaskQueue
from kestrel.queue import queue as queue_mod


async def _leased_role(sm, payload: dict | None = None) -> tuple[int, int, TaskQueue]:
    """A role with a t1 task leased to worker w1."""
    async with sm() as s:
        o = Opportunity(track="employment", opp_type="job_posting", title="Invented Analyst",
                        org_name="Fictional Org", stage="t0_pass", stage_reason="seeded",
                        seen_count=1)
        s.add(o)
        await s.flush()
        oid = o.id
        await s.commit()
    q = TaskQueue(sm)
    tid = await q.enqueue("t1", {"opportunity_id": oid})
    leased = await q.lease("w1")
    assert leased is not None and leased.id == tid
    if payload:  # what an earlier wait or hold left on the row, written while it is leased
        await _set_payload(sm, tid, {"opportunity_id": oid, **payload})
    return oid, tid, q


async def _set_payload(sm, tid: int, payload: dict) -> None:
    async with sm() as s:
        await s.execute(update(Task).where(Task.id == tid).values(payload=payload))
        await s.commit()


def _after_task_read(monkeypatch, then):
    """Run `then()` once, right after the first `session.get(Task, ...)` returns."""
    real = AsyncSession.get
    fired = []

    async def hooked(self, entity, ident, *args, **kwargs):
        out = await real(self, entity, ident, *args, **kwargs)
        if entity is Task and not fired:
            fired.append(1)
            await then()
        return out

    monkeypatch.setattr(AsyncSession, "get", hooked)
    return fired


async def _try_again(sm, oid: int) -> None:
    """The person's request finds the task live: the plain re-queue stamps it `requested`."""
    async with sm() as s:
        assert await enqueue_once(s, "t1", oid, extra={"requested": True}) is False
        await s.commit()


async def _payload(sm, tid: int) -> dict:
    async with sm() as s:
        return dict((await s.get(Task, tid)).payload or {})


WAITED = {queue_mod.WAIT_CAUSE_KEY: "engine", queue_mod.WAIT_SINCE_KEY: "2026-01-01T00:00:00Z"}


Q = queue_mod
# write-back -> (what an earlier pass left on the row, the call, what it must add to the payload)
CASES = {
    # A wait from an earlier engine outage on the row, so a plain fail rewrites the payload too.
    "fail": (WAITED, lambda q, tid, oid: q.fail(tid, "invented failure", worker_id="w1"), {}),
    "wait_engine": (None, lambda q, tid, oid: q.wait_engine(tid, "invented outage", worker_id="w1"),
                    {Q.WAIT_CAUSE_KEY: "engine", Q.WAIT_SINCE_KEY: ANY}),
    "defer": (None, lambda q, tid, oid: q.defer(tid, "invented hold", worker_id="w1",
                                                reason="invented"),
              {Q.DEFERRED_KEY: True, Q.DEFER_REASON_KEY: "invented"}),
    "give_back": (None, lambda q, tid, oid: q.give_back(
        tid, {"opportunity_id": oid, "invented_progress": 3}, worker_id="w1"),
        {"invented_progress": 3}),
}


@pytest.mark.parametrize("write_back", sorted(CASES))
async def test_a_request_that_lands_during_a_write_back_is_kept(sm, monkeypatch, write_back):
    seed, call, adds = CASES[write_back]
    oid, tid, q = await _leased_role(sm, seed)
    fired = _after_task_read(monkeypatch, lambda: _try_again(sm, oid))
    assert await call(q, tid, oid) == "pending"
    assert fired
    payload = await _payload(sm, tid)
    assert payload.get("requested") is True  # the person's request is still on the row
    # and the write-back still did exactly its own part
    mark = {} if seed else {"send_started": False}  # set by the lease; the seed replaced it
    assert payload == {"opportunity_id": oid, "requested": True, **mark, **adds}


async def test_write_backs_without_a_race_keep_their_shape(sm):
    """The plain paths: what each write-back leaves on the row, with nothing landing between."""
    oid, tid, q = await _leased_role(sm, {queue_mod.DEFERRED_KEY: True, **WAITED})
    assert await q.fail(tid, "invented failure", worker_id="w1") == "pending"
    assert await _payload(sm, tid) == {"opportunity_id": oid}
    async with sm() as s:  # lease it again at once, past the backoff
        await s.execute(update(Task).where(Task.id == tid).values(retry_at=None))
        await s.commit()
    assert (await q.lease("w1")).id == tid
    assert await q.give_back(tid, {"opportunity_id": oid, "step": 1}, worker_id="w1") == "pending"
    assert await _payload(sm, tid) == {"opportunity_id": oid, "step": 1}


async def test_score_anyway_holds_the_write_lock_from_its_stamp_to_the_commit(sm, tmp_path):
    """The Score anyway upgrade (`rescore._upgrade_waiting_t1`) reads the live t1 task and writes
    it in the caller's session. It needs no compare of its own because `enqueue_once` has already
    stamped the live task `requested` in that session, which holds SQLite's write lock until the
    caller commits: no other writer can land between its read and its write (D-QUEUE-8301)."""
    import sqlite3

    from kestrel.queue.rescore import enqueue_rescore

    async with sm() as s:
        o = Opportunity(track="employment", opp_type="job_posting", title="Invented Baker",
                        org_name="Fictional Org", stage="t0_reject", stage_reason="seeded",
                        seen_count=1)
        s.add(o)
        await s.flush()
        s.add(Task(type="t1", payload={"opportunity_id": o.id}))
        await s.commit()
        oid = o.id
    other = sqlite3.connect(str(tmp_path / "test.db"), timeout=0, isolation_level=None)
    try:
        async with sm() as s:
            result = await enqueue_rescore(s, [oid], tier0_anyway=True)
            assert result.anyway == [oid]
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")  # another writer cannot start
            await s.commit()
        other.execute("BEGIN IMMEDIATE")  # and can once the request is committed
        other.execute("ROLLBACK")
    finally:
        other.close()


async def _held_role(sm, reason: str, *, minutes: int = 5) -> tuple[int, int]:
    """A role whose t2 task was held `minutes` ago, long enough for the safety sweep."""
    from datetime import timedelta

    from kestrel.db.base import iso, utcnow
    from kestrel.services.online_consent import APPROVAL_HOLD

    async with sm() as s:
        o = Opportunity(track="employment", opp_type="job_posting", title="Invented Clerk",
                        stage="t1_pass", seen_count=1)
        s.add(o)
        await s.flush()
        t = Task(type="t2", last_error=APPROVAL_HOLD, updated_at=iso(
                     utcnow() - timedelta(minutes=minutes)),
                 payload={"opportunity_id": o.id, Q.DEFERRED_KEY: True, Q.DEFER_REASON_KEY: reason})
        s.add(t)
        await s.commit()
        return o.id, t.id


def _after_held_read(monkeypatch, then):
    """Run `then()` once, right after `release_holds` has read the held tasks."""
    real = AsyncSession.execute
    fired = []

    async def hooked(self, *args, **kwargs):
        out = await real(self, *args, **kwargs)
        if not fired:
            fired.append(1)
            await then()
        return out

    monkeypatch.setattr(AsyncSession, "execute", hooked)
    return fired


APPROVED = {"requested": True, "rescore": True, "requested_at": "2026-12-24T00:00:00+00:00",
            "online_approval": {"tier2": ["https://example.invalid/v1"]}}


@pytest.mark.parametrize("during", [True, False])
async def test_an_approval_given_while_held_tasks_are_released_is_kept(sm, monkeypatch, during):
    """D-QUEUE-39934: the person approves a held task between the read and the write of
    `release_holds`, or just before it. The task is released with the approval on it."""
    from kestrel.config import get_settings
    from kestrel.queue.rescore import _reconfirm_held

    oid, tid = await _held_role(sm, Q.REASON_APPROVAL)

    async def approve():
        async with sm() as s:
            assert await _reconfirm_held(s, "t2", oid, dict(APPROVED))
            await s.execute(update(Task).where(Task.id == tid).values(
                updated_at="2026-01-01T00:00:00.000000+00:00"))
            await s.commit()

    if during:
        fired = _after_held_read(monkeypatch, approve)
    else:
        await approve()
        fired = [1]
    assert await queue_mod.release_holds(sm, get_settings()) == 1
    assert fired
    assert await _payload(sm, tid) == {"opportunity_id": oid, **APPROVED}


async def test_a_task_held_again_for_another_reason_meanwhile_stays_held(sm, monkeypatch):
    """The stop it was held for is over, but it now waits for the person's approval: the release
    read the first reason and must not clear the second hold."""
    from kestrel.config import get_settings

    oid, tid = await _held_role(sm, Q.REASON_STOPPED)
    held = {"opportunity_id": oid, Q.DEFERRED_KEY: True, Q.DEFER_REASON_KEY: Q.REASON_APPROVAL}
    fired = _after_held_read(monkeypatch, lambda: _set_payload(sm, tid, held))
    assert await queue_mod.release_holds(sm, get_settings()) == 0
    assert fired
    assert await _payload(sm, tid) == held


@pytest.mark.parametrize("reason", [Q.REASON_STOPPED, None])
async def test_a_release_without_a_race_only_clears_the_hold(sm, reason):
    """With a reason, and for a task held before reasons were stored (the sweep's case)."""
    from kestrel.config import get_settings

    oid, tid = await _held_role(sm, reason)
    if reason is None:
        async with sm() as s:
            await s.execute(update(Task).where(Task.id == tid).values(
                payload={"opportunity_id": oid, Q.DEFERRED_KEY: True, "rescore": True},
                updated_at="2026-01-01T00:00:00.000000+00:00"))
            await s.commit()
        kept = {"opportunity_id": oid, "rescore": True}
    else:
        kept = {"opportunity_id": oid}
    assert await queue_mod.release_holds(sm, get_settings()) == 1
    assert await _payload(sm, tid) == kept
    async with sm() as s:
        task = await s.get(Task, tid)
    assert (task.status, task.last_error) == ("pending", None)

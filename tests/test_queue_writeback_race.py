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
    assert payload == {"opportunity_id": oid, "requested": True, **adds}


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

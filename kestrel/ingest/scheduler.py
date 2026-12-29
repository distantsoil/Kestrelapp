"""Recurring-scan scheduling (SPEC.md 6.5). Once a minute the app enqueues `scrape` tasks for
due, enabled sources, with guards: never enqueue for a source that already has a pending or
leased scrape. The loop is `_scheduler_loop` in kestrel/web/app.py, started by the app lifespan;
the functions here are what it, the pipeline and the tests use."""

from __future__ import annotations

import asyncio
import weakref
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import iso, utcnow
from kestrel.db.models import Setting, Source, Task
from kestrel.queue import TaskQueue
from kestrel.queue.queue import DEFER_REASON_KEY, DEFERRED_KEY, claimable


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None

# Cancel scan (D-UI-35) holds the AUTOMATIC scheduler (cadence and run schedule) for this long,
# so the due searches the operator just cancelled are not queued straight back on the next tick.
# Stored as a setting row (state, not configuration: the Scheduler config model ignores the key),
# so it survives a restart. Any explicit scan by the operator clears it.
SCAN_HOLD_KEY = "scheduler.scan_hold_until"
SCAN_HOLD = timedelta(hours=1)


async def _set_hold(session: AsyncSession, until: str | None) -> None:
    row = await session.get(Setting, SCAN_HOLD_KEY)
    if until is None:
        if row is not None:
            await session.delete(row)
        return
    if row is None:
        session.add(Setting(key=SCAN_HOLD_KEY, value=until))
    else:
        row.value = until


async def scan_hold_until(session: AsyncSession, *, now: datetime | None = None) -> datetime | None:
    """When the cancel hold ends, or None when no hold is in force."""
    row = await session.get(Setting, SCAN_HOLD_KEY)
    until = _parse(row.value if row is not None and isinstance(row.value, str) else None)
    if until is None or until <= (now or utcnow()):
        return None
    return until


async def clear_scan_hold(session: AsyncSession) -> None:
    """The operator asked for a scan: the cancel hold no longer applies. Does not commit."""
    await _set_hold(session, None)


async def due_sources(session: AsyncSession, *, now: datetime | None = None) -> list[Source]:
    from kestrel.services.tracks import load_enabled

    now_dt = now or utcnow()
    tracks = await load_enabled(session)
    # A track the operator turned off never scrapes, whatever its rows say (review finding 4):
    # its sources are hidden from Sources, so they could not be switched off by hand.
    enabled = (
        (
            await session.execute(
                select(Source).where(Source.enabled.is_(True), Source.track.in_(tracks))
            )
        ).scalars().all()
    )
    due = []
    for s in enabled:
        last = _parse(s.last_run_at)
        if last is None or (now_dt - last) >= timedelta(hours=s.cadence_hours):
            due.append(s)
    return due


async def _has_pending_scrape(session: AsyncSession, source_id: int) -> bool:
    stmt = (
        select(func.count())
        .select_from(Task)
        .where(
            Task.type == "scrape",
            Task.status.in_(("pending", "leased")),
            Task.payload["source_id"].as_integer() == source_id,
        )
    )
    return ((await session.execute(stmt)).scalar() or 0) > 0


_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _enqueue_lock() -> asyncio.Lock:
    """One lock per running event loop (a lock is bound to the loop that first waits on it)."""
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


async def enqueue_due_scrapes(
    session: AsyncSession, queue: TaskQueue, *, now: datetime | None = None, operator: bool = False
) -> int:
    """Enqueue a `scrape` task per due, enabled source that has no pending/leased scrape already.
    Returns the number enqueued. Enqueues nothing while a Cancel scan hold is in force, unless
    `operator` (an explicit scan request: the tray, onboarding), which clears the hold."""
    if operator:
        await clear_scan_hold(session)
        await session.commit()
    elif await scan_hold_until(session, now=now) is not None:
        return 0
    enqueued = 0
    # One caller at a time: a second Start searching while the first still works must see the
    # first one's scrape rows, not race it to the same source (#303 review round 1).
    async with _enqueue_lock():
        for source in await due_sources(session, now=now):
            if await _has_pending_scrape(session, source.id):
                continue  # the usual case: a cheap read, no write lock taken
            if await queue.enqueue_scrape_once({"source_id": source.id}) is None:
                continue  # another writer queued it after our check (#308)
            enqueued += 1
    return enqueued


async def enqueue_all_scrapes(
    session: AsyncSession,
    queue: TaskQueue,
    *,
    model_override: dict | None = None,
    model_label: str | None = None,
    online_approval: dict | None = None,
    reconfirm_held: bool = False,
) -> int:
    """Enqueue a scrape for every enabled source on an enabled track, due or not: the operator
    pressed Scan now. Sources with a pending or leased scrape are skipped, as everywhere else.
    Clears any Cancel scan hold. `model_override` is the one-scan model choice (D-UI-72): it rides
    on each scrape task's payload (so a restart keeps it) to the runner, which records it on the
    scrape_run. Signal searches (SEC, SAM.gov and the like) never carry it: their roles do not
    pass through the posting path, so they run on the usual models.
    """
    from kestrel.ingest.signal_sources import SIGNAL_SOURCE_KINDS
    from kestrel.services.tracks import load_enabled

    await clear_scan_hold(session)
    await session.commit()
    tracks = await load_enabled(session)
    sources = (
        await session.execute(
            select(Source).where(Source.enabled.is_(True), Source.track.in_(tracks))
        )
    ).scalars().all()
    enqueued = 0
    for src in sources:
        payload: dict = {"source_id": src.id}
        if model_override and src.kind not in SIGNAL_SOURCE_KINDS:
            payload["model_override"] = dict(model_override)
            payload["model_label"] = model_label or str(model_override.get("model") or "")
        if online_approval is not None:
            from kestrel.llm.consent import read_approval

            approval = read_approval(online_approval)
            payload["online_approval"] = approval
        if reconfirm_held:
            # Only an explicit, server-validated action can replace a stale approval. A
            # scheduler never passes this flag. The pending-state guard never edits a lease.
            from kestrel.services.online_consent import APPROVAL_HOLD

            changed = await session.execute(update(Task).where(
                Task.type == "scrape", Task.status == "pending",
                Task.last_error == APPROVAL_HOLD,
                func.json_extract(Task.payload, "$.source_id") == src.id,
            ).values(payload=payload, last_error=None, updated_at=iso(utcnow())))
            await session.commit()
            if changed.rowcount:
                enqueued += changed.rowcount
                continue
        if await _has_pending_scrape(session, src.id):
            continue
        if await queue.enqueue_scrape_once(payload) is None:
            continue  # another writer queued it after our check (#308)
        enqueued += 1
    return enqueued


async def cancel_pending_scrapes(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Cancel the scan in progress: every claimable scrape task (pending, or leased with an
    expired lease and attempts left, which a worker would pick up next), including one held by
    a switched-off track and one the queue holds under an approval hold (D-QUEUE-3, the
    operator's deliberate command is not a claim), becomes `cancelled`. A
    scrape under a LIVE lease is left to finish its current source; killing it mid-write would
    leave a half-recorded scrape run. The deferred mark is cleared with the cancellation, so
    the deferred count stays honest (a cancelled task is no longer held). No source's last_run_at
    is touched (a cancelled search did not run, and Sources must not say it did); instead a short
    scan hold stops the scheduler queuing the due ones straight back (SCAN_HOLD). Returns the
    number of rows actually cancelled. Commits."""
    now_dt = now or utcnow()
    now_s = iso(now_dt)
    res = await session.execute(
        update(Task)
        # A held scrape (switched-off track, D-UI-68) is cancelled too (review finding 1),
        # and a queue-held one (approval hold, D-QUEUE-3, #154); and a scrape sleeping in its
        # retry backoff (issue #153): an operator's stop must not leave one waiting, so every
        # pending scrape is reachable by the cancel, and its hold marks are cleared below.
        .where(
            Task.type == "scrape",
            or_(
                claimable(now_s, include_held=True, include_deferred=True),
                Task.status == "pending",
            ),
        )
        .values(
            status="cancelled", last_error="cancelled by the operator", worker_id=None,
            lease_until=None, updated_at=now_s,
            payload=func.json_remove(
                func.json_remove(Task.payload, f"$.{DEFERRED_KEY}"), f"$.{DEFER_REASON_KEY}"
            ),
        )
    )
    cancelled = int(res.rowcount or 0)
    if cancelled:
        await _set_hold(session, iso(now_dt + SCAN_HOLD))
    await session.commit()
    return cancelled

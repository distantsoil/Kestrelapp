"""Correct a stored pre_score set on posted pay that has no read (D-SCORE-921, issue 319).

Tier 0 stores `pre_score`, the sum of its soft signals, when it passes a role, and nothing
recomputes it. Before D-SCORE-920 a pay soft signal (`comp_above_target`, weight 1.0, and any
weighted pay rule an operator's filters.yml adds) could fire on pay in another currency, an
assumed or unknown currency, or a lead's rate not stated per day. That stored sum still orders the
Pipeline ("Quick-screen score" sort), the queue (a t1 or t2 task's priority is pre_score * 100),
the background lane (`lane_priority`), orphan recovery and the JSON API. The owner chose that
this change corrects it (2026-12-08: the old pre_score is part of change 2).

This runs once per database, as a `t0_prescore` task (hard rule 5: a kill mid-way resumes; every
step is idempotent). Which roles it may touch is recorded, not guessed: migration 0045 (change 1)
stored, once, the pre_score of every kept role with a posted figure as it stood before any role
was scored under D-SCORE-920 (setting `tier0_pay_share.pre_score`, role id to value). A role is
corrected only while it is still at its recorded value, so a role Tier 0 scored after the upgrade,
a role already corrected, and a role the operator reset and the sweep scored again are never
touched, however often or however far this has run.

It moves nothing but the pay rules' share. Tier 0's own evaluator (`evaluate_tier0`, blockers
skipped so no stage ever changes) runs twice on the role as it is today, on one pinned day, once
as change 1 reads its pay and once inside `margin.as_if_comparable` (the pay read as before
D-SCORE-920), and the difference is taken off the stored value. Every other signal (fresh,
reposted_often, likely_ghost, multi_signal, the profile's words and targets) is the same in both
runs and cancels, so it cannot move a stored value Tier 0 set on an earlier day. Only the stored
`pre_score` and the priorities derived from it change. Never touched: a role still at `new` (the
sweep computes it), a role a rule or the quick screen set aside (`t0_reject`, `t1_reject`; owner,
2026-12-07: "Yes, leave them"), and a role whose posted pay has a read."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date
from functools import partial
from typing import Any

import structlog
import yaml
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel import paths
from kestrel.config import Settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Opportunity, Org, Setting, Source, Task
from kestrel.errors import failure_record
from kestrel.pinned_day import pinned_today
from kestrel.pipeline.profile import load_profile
from kestrel.pipeline.tier0 import evaluate_tier0
from kestrel.rules import helpers
from kestrel.rules.margin import as_if_comparable, posted_pay_without_read

log = structlog.get_logger()

TASK_TYPE = "t0_prescore"
DONE_KEY = "tier0_prescore.d_score_921"
# Written by migration 0045 (change 1), which cannot import this module: the same string there.
RECORD_KEY = "tier0_pay_share.pre_score"
# A dead task stays dead: the dead-letter screen shows it, and a new one is not queued behind it.
_HELD = ("pending", "leased", "dead")
# Stages whose pre_score is left as it is: the sweep has not run, or the role was set aside.
_SKIP_STAGES = ("new", "t0_reject", "t1_reject")


def _priority(pre_score: float) -> int:
    """The queue priority Tier 0, Tier 1 and the reranker gate derive from a pre_score."""
    return int(pre_score * 100)


# The module's own clock alias (tests patch this name, never the global clock).
_today = date.today


def _record(value: Any) -> dict[int, float]:
    """The migration's record, read as input that may be anything (a restored backup carries its
    own): only whole role ids and finite numbers are kept."""
    out: dict[int, float] = {}
    if not isinstance(value, dict):
        return out
    for key, stored in value.items():
        try:
            oid = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(stored, (int, float)) and not isinstance(stored, bool) and math.isfinite(
                stored):
            out[oid] = float(stored)
    return out


async def _recorded(s: AsyncSession) -> dict[int, float]:
    row = await s.get(Setting, RECORD_KEY)
    return _record(row.value if row is not None else None)


def _due(opp: Opportunity, recorded: dict[int, float]) -> bool:
    """A role to correct now: recorded by the migration, in a stage this may touch, pay with no
    read (decided by the owning predicate, never by a currency test in SQL), and still at the
    value recorded (a role scored or corrected since is at another)."""
    return (
        opp.id in recorded
        and opp.stage not in _SKIP_STAGES
        and posted_pay_without_read(opp)
        and float(opp.pre_score or 0.0) == recorded[opp.id]
    )


async def _due_ids(s: AsyncSession, recorded: dict[int, float]) -> list[int]:
    ids = sorted(recorded)
    out: list[int] = []
    for i in range(0, len(ids), 500):
        rows = (await s.execute(
            select(Opportunity).where(Opportunity.id.in_(ids[i:i + 500]))
        )).scalars().all()
        out += [o.id for o in rows if _due(o, recorded)]
    return sorted(out)


async def _finish(s: AsyncSession) -> None:
    """Done: remember it, and drop the record (one row holding every kept role). The caller
    commits."""
    if await s.get(Setting, DONE_KEY) is None:
        s.add(Setting(key=DONE_KEY, value=utcnow_iso()))
    record = await s.get(Setting, RECORD_KEY)
    if record is not None:
        await s.delete(record)


async def queue_once(sessionmaker: async_sessionmaker[AsyncSession]) -> bool:
    """Queue the one recomputation unless it finished before, one is live, or one died (the
    dead-letter screen offers its retry). True when queued."""
    async with sessionmaker() as s:
        if await s.get(Setting, DONE_KEY) is not None:
            return False
        live = await s.scalar(
            select(func.count()).select_from(Task)
            .where(Task.type == TASK_TYPE, Task.status.in_(_HELD))
        )
        if live:
            return False
        if not await _due_ids(s, await _recorded(s)):
            # Nothing to correct (a new install, no record, or no kept role with such pay): done,
            # and no task row, as the re-check records a save with nothing set aside.
            await _finish(s)
            await s.commit()
            return False
        s.add(Task(type=TASK_TYPE, payload={"decision": "D-SCORE-921"}))
        await s.commit()
        return True


async def _reprioritize(s: AsyncSession, opp_id: int, old: float, new: float) -> int:
    """Move the pending t1 and t2 tasks whose priority or lane priority came from the old value.
    A priority set any other way (Score again, the lane's own floor) is left as it is."""
    moved = 0
    tasks = (await s.execute(
        select(Task).where(Task.opportunity_id == opp_id, Task.type.in_(("t1", "t2")),
                           Task.status == "pending")
    )).scalars().all()
    for t in tasks:
        if t.priority == _priority(old):
            t.priority = _priority(new)
            moved += 1
        payload = dict(t.payload or {})
        if payload.get("lane_priority") == _priority(old):
            payload["lane_priority"] = _priority(new)
            t.payload = payload
            moved += 1
    return moved


async def recompute(
    sessionmaker: async_sessionmaker[AsyncSession], *, settings: Settings
) -> dict[str, int]:
    """Take the pay rules' share off every due role's stored pre_score. Commits per role. The
    role's new value is what makes it no longer due (it is no longer at the recorded one), so a
    pass killed mid-way and run again, or run twice, never takes the share off a role twice
    (hard rule 5)."""
    filters = helpers.load_filters(str(paths.config_file("filters.yml")))
    profiles = {t: load_profile(t) for t in ("employment", "consulting")}
    counts = {"seen": 0, "changed": 0, "tasks": 0}
    async with sessionmaker() as s:
        recorded = await _recorded(s)
        ids = await _due_ids(s, recorded)
    for oid in ids:
        async with sessionmaker() as s:
            opp = await s.get(Opportunity, oid)
            if opp is None or not _due(opp, recorded):
                continue
            org = await s.get(Org, opp.org_id) if opp.org_id else None
            source = await s.get(Source, opp.source_id) if opp.source_id else None
            run = partial(evaluate_tier0, opp=opp, org=org, profile=profiles.get(opp.track),
                          source=source, settings=settings, filters=filters, track=opp.track,
                          skip_blockers=True)
            # One pinned day for both runs, so `fresh` cannot differ between them at midnight.
            with pinned_today(_today()):
                now = run().pre_score
                with as_if_comparable():
                    before = run().pre_score
            counts["seen"] += 1
            old = float(opp.pre_score or 0.0)
            new = round(old - (before - now), 4)
            if new == old:
                continue
            opp.pre_score = new
            counts["tasks"] += await _reprioritize(s, opp.id, old, new)
            counts["changed"] += 1
            await s.commit()
    return counts


async def drain(
    sessionmaker: async_sessionmaker[AsyncSession], *, settings: Settings, stop: Any = None,
    halted: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Queue the recomputation if it never finished, then run it. Called before the Tier 0
    sweep, beside the re-check. A database, file or config failure is recorded on the task
    (retried), never raised; any other error is recorded the same way, then raised unchanged."""
    from kestrel.queue.queue import TaskQueue

    total = {"seen": 0, "changed": 0, "tasks": 0}
    await queue_once(sessionmaker)
    queue = TaskQueue(sessionmaker)
    wid = "pipeline-prescore"
    while stop is None or not stop.is_set():
        if halted is not None and halted():
            break  # stop, pause or a restore's hold: claim nothing more (#163 A3b)
        task = await queue.lease(wid, types=[TASK_TYPE], lease_seconds=600)
        if task is None:
            break
        try:
            got = await recompute(sessionmaker, settings=settings)
        except (SQLAlchemyError, OSError, ValueError, yaml.YAMLError) as exc:
            # A database, file or config failure must not stop the cycle; anything else is a bug.
            log.warning("tier0_prescore_failed", error=str(exc))
            await queue.fail(task.id, failure_record(exc), worker_id=wid)
            break
        except Exception as exc:
            # Anything else is a bug and still raises, but it is recorded first: a quit inside the
            # lease would otherwise give the attempt back and the task would never be retired.
            log.warning("tier0_prescore_failed", error=str(exc))
            await queue.fail(task.id, failure_record(exc), worker_id=wid)
            raise
        await queue.complete(task.id, worker_id=wid)
        async with sessionmaker() as s:
            await _finish(s)
            await s.commit()
        for k, v in got.items():
            total[k] += v
        log.info("tier0_prescore_done", **got)
    return total

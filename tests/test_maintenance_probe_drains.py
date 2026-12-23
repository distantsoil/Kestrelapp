"""#163 S0, P1: a drain stops between units once the worker is held (design 5a, I11).

Each probe queues two units. The first unit's slow step (the faked model call, fetch or row
evaluation) pauses the worker, as a restore or reset taking its hold would. The design promises
that the drain finishes the unit it holds in its normal way, spends no extra attempt, and never
claims the next one: its task row stays queued, its attempts unchanged, with no lease (for a row
drain, the second row is untouched). On the base a probe that fails here shows the drain running
its whole queue under a hold; the slice that fixes the drain makes it pass unchanged.

Offline: every model, fetch and evaluation is a fake. Invented text only."""
from __future__ import annotations

import asyncio
import inspect

import pytest


@pytest.fixture
def held_state():
    """Save and restore the worker's process-wide hold state (KF-006)."""
    from kestrel.services import maintenance
    from kestrel.web import app as app_mod

    paused, idle = app_mod._paused, app_mod._cycle_idle
    was_paused, was_idle = paused.is_set(), idle.is_set()
    loops, owner = dict(app_mod._work_loops), maintenance._owner
    yield app_mod
    app_mod._paused, app_mod._cycle_idle = paused, idle
    paused.set() if was_paused else paused.clear()
    idle.set() if was_idle else idle.clear()
    app_mod._work_loops.clear()
    app_mod._work_loops.update(loops)
    maintenance._owner = owner


def _start_unheld(app_mod) -> None:
    """Every precondition the probes assert on: not paused, no maintenance hold, worker idle."""
    from kestrel.services import maintenance

    app_mod.set_paused(False)
    maintenance._owner = None
    app_mod._cycle_idle.set()
    assert not app_mod.is_paused()


def _drain(fn, *args, stop, **kw):
    """Call a drain as the worker would once it honors holds: `halted` only when it takes one."""
    from kestrel.web import app as app_mod

    params = inspect.signature(fn).parameters
    if "stop" in params:
        kw["stop"] = stop
    if "halted" in params:
        kw["halted"] = lambda: stop.is_set() or app_mod.is_paused()
    return fn(*args, **kw)


async def _tasks(sm, task_type: str) -> list:
    from sqlalchemy import select

    from kestrel.db.models import Task

    async with sm() as s:
        return list(
            (await s.execute(select(Task).where(Task.type == task_type).order_by(Task.id)))
            .scalars().all()
        )


async def _add_tasks(sm, task_type: str, payloads: list[dict]) -> None:
    from kestrel.db.models import Task

    async with sm() as s:
        for payload in payloads:
            s.add(Task(type=task_type, payload=payload))
        await s.commit()


def _assert_first_done(task) -> None:
    assert task.status == "done", f"the first unit did not complete normally: {task.status}"
    assert task.attempts == 1, f"the first unit spent {task.attempts} attempts, not 1"


def _assert_second_unclaimed(task) -> None:
    claim = (task.status, task.attempts, task.lease_until, task.worker_id)
    assert claim == ("pending", 0, None, None), (
        f"the drain claimed the second unit under a hold: (status, attempts, lease, worker) "
        f"= {claim}"
    )


async def _two_queued(sm, task_type: str) -> None:
    tasks = await _tasks(sm, task_type)
    assert len(tasks) == 2
    for t in tasks:
        _assert_second_unclaimed(t)  # both start queued and unclaimed


# ------------------------------------------------------------------------------ the probes


async def test_recheck_drain_stops_between_units_under_a_hold(sm, held_state, monkeypatch):
    import asyncio

    from kestrel.config import get_settings
    from kestrel.pipeline import recheck

    app_mod = held_state
    _start_unheld(app_mod)
    await _add_tasks(sm, recheck.TASK_TYPE, [
        {"track": "employment", "fingerprint": "probe-a"},
        {"track": "consulting", "fingerprint": "probe-b"},
    ])
    await _two_queued(sm, recheck.TASK_TYPE)
    calls: list[str] = []

    async def evaluate(_sm, track, *, settings):  # the rows' evaluation
        calls.append(track)
        app_mod.set_paused(True)
        return {"seen": 0, "released": 0}

    monkeypatch.setattr(recheck, "recheck_track", evaluate)
    await _drain(recheck.drain, sm, settings=get_settings(), stop=asyncio.Event())
    first, second = await _tasks(sm, recheck.TASK_TYPE)
    _assert_first_done(first)
    _assert_second_unclaimed(second)
    assert calls == ["employment"]


@pytest.mark.usefixtures("example_operator_profile")
async def test_tier0_batch_stops_between_rows_under_a_hold(sm, held_state, monkeypatch):
    import asyncio

    from sqlalchemy import select

    from kestrel.config import get_settings
    from kestrel.db.models import Opportunity, Source, Task
    from kestrel.pipeline import tier0

    app_mod = held_state
    _start_unheld(app_mod)
    async with sm() as s:
        src = Source(track="employment", kind="greenhouse", name="probe-board", enabled=True,
                     origin="manual")
        s.add(src)
        await s.flush()
        rows = [
            Opportunity(source_id=src.id, title="Operations Analyst II", external_id=f"p{n}",
                        track="employment", opp_type="job_posting", remote_type="remote",
                        seen_count=1, ghost_score=0.1, stage="new", country="US")
            for n in (1, 2)
        ]
        s.add_all(rows)
        await s.commit()
        first_id, second_id = rows[0].id, rows[1].id
    real = tier0.evaluate_tier0
    seen: list[int] = []

    def evaluate(**kw):  # the row evaluation
        seen.append(kw["opp"].id)
        app_mod.set_paused(True)
        return real(**kw)

    monkeypatch.setattr(tier0, "evaluate_tier0", evaluate)
    await _drain(tier0.run_tier0_batch, sm, settings=get_settings(), stop=asyncio.Event())
    async with sm() as s:
        first = await s.get(Opportunity, first_id)
        second = await s.get(Opportunity, second_id)
        t1 = (await s.execute(select(Task).where(Task.type == "t1"))).scalars().all()
    assert first.stage == "t0_pass", f"the first row did not complete normally: {first.stage}"
    assert (second.stage, second.stage_reason, [t.opportunity_id for t in t1]) == (
        "new", None, [first_id]
    ), "the batch evaluated the second row under a hold"
    assert seen == [first_id]


async def test_story_builds_stop_between_units_under_a_hold(sm, held_state, monkeypatch):
    import asyncio

    from kestrel.config import get_settings
    from kestrel.interview import stories, story_task

    app_mod = held_state
    _start_unheld(app_mod)
    await _add_tasks(sm, story_task.TASK_TYPE, [{}, {}])
    await _two_queued(sm, story_task.TASK_TYPE)
    calls: list[int] = []

    async def consolidate(*_a, **_kw):  # the model call
        calls.append(1)
        app_mod.set_paused(True)
        return stories.ConsolidationResult()

    monkeypatch.setattr(stories, "consolidate_stories", consolidate)
    await _drain(story_task.drain_story_builds, sm, object(), get_settings(),
                 stop=asyncio.Event())
    first, second = await _tasks(sm, story_task.TASK_TYPE)
    _assert_first_done(first)
    _assert_second_unclaimed(second)
    assert calls == [1]


async def test_interview_questions_stop_between_units_under_a_hold(sm, held_state, monkeypatch):
    import asyncio

    from kestrel.config import get_settings
    from kestrel.interview import question_task as qt

    app_mod = held_state
    _start_unheld(app_mod)
    await _add_tasks(sm, qt.TASK_TYPE, [
        {"opportunity_id": 1, "pursuit_id": 1}, {"opportunity_id": 2, "pursuit_id": 2},
    ])
    await _two_queued(sm, qt.TASK_TYPE)
    calls: list[int] = []

    async def generate(_s, _client, _settings, *, opportunity_id, **_kw):  # the model call
        calls.append(opportunity_id)
        app_mod.set_paused(True)
        return qt.GenerateOutcome("stored", set_id=1)

    monkeypatch.setattr(qt, "generate_question_set", generate)
    await _drain(qt.drain_interview_questions, sm, object(), get_settings(),
                 stop=asyncio.Event())
    first, second = await _tasks(sm, qt.TASK_TYPE)
    _assert_first_done(first)
    _assert_second_unclaimed(second)
    assert calls == [1]


async def test_title_suggestions_stop_between_units_under_a_hold(sm, held_state, monkeypatch):
    import asyncio

    from kestrel.config import get_settings
    from kestrel.services import title_suggest as ts

    app_mod = held_state
    _start_unheld(app_mod)
    await _add_tasks(sm, ts.TASK_TYPE, [
        {"requested_at": "2026-01-01T00:00:00+00:00"},
        {"requested_at": "2026-01-02T00:00:00+00:00"},
    ])
    await _two_queued(sm, ts.TASK_TYPE)
    calls: list[str | None] = []

    async def generate(_s, _client, _settings, *, requested_at=None):  # the model call
        calls.append(requested_at)
        app_mod.set_paused(True)
        return ts.Outcome("stored")

    monkeypatch.setattr(ts, "generate", generate)
    await _drain(ts.drain_title_suggestions, sm, object(), get_settings(), stop=asyncio.Event())
    first, second = await _tasks(sm, ts.TASK_TYPE)
    _assert_first_done(first)
    _assert_second_unclaimed(second)
    assert calls == ["2026-01-01T00:00:00+00:00"]


async def test_org_summaries_stop_between_units_under_a_hold(sm, held_state, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from kestrel.config import get_settings
    from kestrel.db.models import Org
    from kestrel.research import org_summary as osum

    app_mod = held_state
    _start_unheld(app_mod)
    async with sm() as s:
        orgs = [Org(name=n, normalized_name=n.lower()) for n in ("Probe Mill", "Probe Yard")]
        s.add_all(orgs)
        await s.commit()
        org_ids = [o.id for o in orgs]
    for org_id in org_ids:
        async with sm() as s:
            assert await osum.refresh_summary(s, org_id)
            await s.commit()
    await _two_queued(sm, osum.TASK_TYPE)
    calls: list[int] = []

    async def acquire(_s, _org, _settings):  # the public page fetch
        return []

    async def summarize(_s, _client, org, _excerpts):  # the model call
        calls.append(org.id)
        app_mod.set_paused(True)
        return osum.Outcome("ok", model_called=True)

    monkeypatch.setattr(osum, "summarize", summarize)
    settings = get_settings()
    await _drain(osum.drain_org_summaries, sm, SimpleNamespace(settings=settings), settings,
                 acquire=acquire, stop=asyncio.Event())
    first, second = await _tasks(sm, osum.TASK_TYPE)
    _assert_first_done(first)
    _assert_second_unclaimed(second)
    assert calls == [org_ids[0]]


async def test_research_jobs_stop_between_units_under_a_hold(sm, held_state, monkeypatch):
    import asyncio

    from kestrel.config import get_settings
    from kestrel.db.models import Opportunity, Org
    from kestrel.research import jobs
    from kestrel.research.excerpts import ExcerptSet

    app_mod = held_state
    _start_unheld(app_mod)
    async with sm() as s:
        org = Org(name="Probe Works", normalized_name="probe works")
        s.add(org)
        await s.flush()
        opp = Opportunity(track="employment", opp_type="job_posting", title="Probe planner",
                          org_id=org.id)
        s.add(opp)
        await s.flush()
        assert await jobs.enqueue(s, opp, "company", get_settings())
        assert await jobs.enqueue(s, opp, "contacts", get_settings())
        await s.commit()
    tasks = sorted([*await _tasks(sm, jobs.TYPES[0]), *await _tasks(sm, jobs.TYPES[1])],
                   key=lambda t: t.id)
    assert len(tasks) == 2
    calls: list[int] = []

    async def acquire(*_a, **_kw):  # the public page fetch
        calls.append(1)
        app_mod.set_paused(True)
        return ExcerptSet()

    monkeypatch.setattr(jobs, "acquire_excerpts", acquire)
    await _drain(jobs.drain, sm, stop=asyncio.Event())
    first, second = sorted(
        [*await _tasks(sm, jobs.TYPES[0]), *await _tasks(sm, jobs.TYPES[1])], key=lambda t: t.id
    )
    _assert_first_done(first)
    _assert_second_unclaimed(second)
    assert calls == [1]


@pytest.fixture
def hold_state():
    """Every test starts unpaused with no maintenance hold and an idle cycle; the worker globals
    it may touch are put back as they were afterwards (KF-006)."""
    from kestrel.services import maintenance
    from kestrel.web import app as app_mod

    saved = {
        "paused": app_mod._paused.is_set(),
        "idle": app_mod._cycle_idle.is_set(),
        "owner": maintenance._owner,
        "loops": dict(app_mod._work_loops),
    }
    app_mod.set_paused(False)
    maintenance._owner = None
    app_mod._cycle_idle.set()
    yield app_mod
    app_mod.set_paused(saved["paused"])
    if saved["idle"]:
        app_mod._cycle_idle.set()
    else:
        app_mod._cycle_idle.clear()
    maintenance._owner = saved["owner"]
    app_mod._work_loops.clear()
    app_mod._work_loops.update(saved["loops"])


async def _add_task_ids(sm, task_type: str, payloads: list[dict]) -> list[int]:
    from kestrel.db.models import Task

    async with sm() as s:
        rows = [Task(type=task_type, payload=p, status="pending") for p in payloads]
        s.add_all(rows)
        await s.commit()
        return [r.id for r in rows]


async def _task(sm, task_id: int):
    from kestrel.db.models import Task

    async with sm() as s:
        return await s.get(Task, task_id)


async def _assert_first_done_second_unclaimed(sm, first_id: int, second_id: int) -> None:
    first = await _task(sm, first_id)
    second = await _task(sm, second_id)
    assert (first.status, first.attempts) == ("done", 1), (
        "the unit running when the hold came finishes normally, with one try spent")
    assert (second.status, second.attempts, second.lease_until, second.worker_id) == (
        "pending", 0, None, None), "a hold stops the drain before it claims the next unit"


def _engine_up(monkeypatch) -> None:
    from kestrel.pipeline import worker

    async def ready(*_a, **_kw):
        return True

    monkeypatch.setattr(worker, "local_engine_ready", ready)
    monkeypatch.setattr(worker, "ollama_answering", ready)
    monkeypatch.setattr(worker, "engine_lost_for", lambda *_a, **_kw: False)


async def test_suggestion_checks_stop_between_companies_under_a_hold(sm, hold_state, monkeypatch):
    from kestrel.services import source_suggestions as ss

    assert ss.MAX_PER_PASS >= 2  # the cap is not what stops the second check
    ids = await _add_task_ids(sm, ss.TASK_TYPE, [
        {"name": "Invented Lanternworks", "track": "employment"},
        {"name": "Invented Copperfield Trading", "track": "employment"},
    ])
    looked_up: list[str] = []

    async def board_lookup(name, track="employment", *, http=None):
        looked_up.append(name)
        hold_state.set_paused(True)  # the hold lands while the first board lookup runs
        return "none"

    monkeypatch.setattr(ss, "check_company", board_lookup)
    await _drain(ss.drain_checks, sm, stop=asyncio.Event())
    assert looked_up == ["Invented Lanternworks"], "a hold stops the drain after the first check"
    await _assert_first_done_second_unclaimed(sm, *ids)


async def test_follow_up_drafts_stop_between_units_under_a_hold(sm, hold_state, monkeypatch):
    from types import SimpleNamespace

    from kestrel.config import get_settings
    from kestrel.services import follow_up

    _engine_up(monkeypatch)
    ids = await _add_task_ids(sm, follow_up.TASK_TYPE, [{"pursuit_id": 101}, {"pursuit_id": 102}])
    written: list[int] = []

    async def model_call(session, client, task):
        written.append(task.id)
        hold_state.set_paused(True)  # the hold lands while the first draft's model call runs
        return {"result": {"subject": "Invented subject", "body": "Invented body."}}

    monkeypatch.setattr(follow_up, "_write", model_call)
    await _drain(follow_up.drain, sm, lambda cfg: SimpleNamespace(settings=cfg),
                 stop=asyncio.Event(), settings=get_settings())
    assert written == [ids[0]], "a hold stops the drain after the first draft"
    await _assert_first_done_second_unclaimed(sm, *ids)


async def test_liveness_cycle_stops_between_rows_under_a_hold(sm, hold_state):
    from kestrel.config import get_settings
    from kestrel.db.models import Opportunity, Org, Pursuit, Source
    from kestrel.intelligence.liveness import run_liveness_cycle

    async with sm() as s:
        org = Org(name="Invented Harborline", normalized_name="invented harborline")
        src = Source(track="employment", kind="greenhouse", name="invented board", enabled=True)
        s.add_all([org, src])
        await s.flush()
        ids = []
        for i in range(2):
            opp = Opportunity(
                track="employment", opp_type="job_posting", org_id=org.id, source_id=src.id,
                title=f"Invented role {i}", org_name="Invented Harborline",
                url=f"https://example.test/invented/{i}", liveness="live",
                liveness_checked_at=None,
            )
            s.add(opp)
            await s.flush()
            s.add(Pursuit(opportunity_id=opp.id, track="employment", status="shortlisted"))
            ids.append(opp.id)
        await s.commit()
    fetched: list[str] = []

    class Page:
        async def get_text(self, url: str, **kw) -> str:
            fetched.append(url)
            hold_state.set_paused(True)  # the hold lands while the first page is fetched
            return "We are actively hiring for this invented role."

    await _drain(run_liveness_cycle, sm, get_settings(), Page(), stop=asyncio.Event())
    async with sm() as s:
        first = await s.get(Opportunity, ids[0])
        second = await s.get(Opportunity, ids[1])
    assert first.liveness_checked_at is not None, "the row being read when the hold came finishes"
    assert fetched == ["https://example.test/invented/0"], (
        "a hold stops the liveness pass before it reads the next row")
    assert second.liveness_checked_at is None


async def test_sorting_model_training_stops_between_tracks_under_a_hold(
    sm, hold_state, monkeypatch
):
    from unittest.mock import AsyncMock

    from kestrel.config import get_settings
    from kestrel.learning import reranker, training

    settings = get_settings().model_copy(deep=True)
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    ids = await _add_task_ids(sm, training.TASK_TYPE, [
        {"track": "employment", "ratings": 0, "automatic": True},
        {"track": "consulting", "ratings": 0, "automatic": True},
    ])
    trained: list[str] = []

    async def fit(session, track, cfg):
        trained.append(track)
        hold_state.set_paused(True)  # the hold lands while the first track trains
        return reranker.TrainResult(track, 0, False, reason="invented: not better")

    monkeypatch.setattr(reranker, "train_reranker", fit)
    await _drain(training.run_cycle, sm, stop=asyncio.Event())
    assert trained == ["employment"], "a hold stops training after the first track"
    await _assert_first_done_second_unclaimed(sm, *ids)


async def test_prune_stops_between_batches_under_a_hold(sm, hold_state, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from kestrel.db.base import iso
    from kestrel.db.models import Task
    from kestrel.services import prune

    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(prune, "_now", lambda: now)
    monkeypatch.setattr(prune, "BATCH", 1)  # one row per batch: two prunable batches
    old = iso(now - timedelta(days=prune.TASK_KEEP_DAYS + 5))
    async with sm() as s:
        rows = [Task(type="invented_old_work", payload={}, status="done", updated_at=old)
                for _ in range(2)]
        s.add_all(rows)
        await s.commit()
        ids = [r.id for r in rows]
    real_sleep = asyncio.sleep

    async def between_batches(delay):
        hold_state.set_paused(True)  # the hold lands once the first batch has gone
        await real_sleep(delay)

    monkeypatch.setattr(prune.asyncio, "sleep", between_batches)
    await _drain(prune.prune_if_due, sm, stop=asyncio.Event())
    monkeypatch.setattr(prune.asyncio, "sleep", real_sleep)
    assert await _task(sm, ids[0]) is None, "the batch running when the hold came finishes"
    assert await _task(sm, ids[1]) is not None, "a hold stops the pass before the next batch"


def test_letter_drafts_stop_between_units_under_a_hold(hold_state, monkeypatch):
    from kestrel.config import get_settings
    from kestrel.db import migrate
    from kestrel.db.engine import get_sessionmaker, reset_engine
    from kestrel.docs import letter_task
    from kestrel.web.pages import role

    _engine_up(monkeypatch)
    migrate.run_migrations()
    made: list[int] = []

    async def model_call(opp_id):
        made.append(opp_id)
        hold_state.set_paused(True)  # the hold lands while the first draft's model call runs
        return {"ok": True, "render_id": None}

    monkeypatch.setattr(role, "_make_draft", model_call)

    async def go():
        try:
            sm = get_sessionmaker()
            ids = await _add_task_ids(sm, letter_task.TASK_TYPE,
                                   [{"opportunity_id": 9101}, {"opportunity_id": 9102}])
            await _drain(role.run_letter_drafts, stop=asyncio.Event(), settings=get_settings())
            assert made == [9101], "a hold stops the drain after the first draft"
            await _assert_first_done_second_unclaimed(sm, *ids)
        finally:
            await reset_engine()

    asyncio.run(go())


def test_the_drift_check_runs_only_outside_a_hold():
    """P2 (design 5a): the worker loop's awaited `check_drift` call sits under an `if` whose test
    calls `is_paused` or `halted`, so a hold stops the drift check as it stops the drains."""
    import ast
    from importlib import resources

    tree = ast.parse(resources.files("kestrel.web").joinpath("app.py").read_text("utf-8"))
    loop = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_worker_loop")
    parents = {c: p for p in ast.walk(loop) for c in ast.iter_child_nodes(p)}
    call = next(n for n in ast.walk(loop) if isinstance(n, ast.Await)
                and isinstance(n.value, ast.Call)
                and getattr(n.value.func, "id", getattr(n.value.func, "attr", "")) == "check_drift")

    def gates(test: ast.expr) -> bool:
        return any(isinstance(c, ast.Call)
                   and getattr(c.func, "id", getattr(c.func, "attr", "")) in ("is_paused", "halted")
                   for c in ast.walk(test))

    node, gated = call, False
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.If) and gates(node.test):
            gated = True
    assert gated, "check_drift runs with no hold gate: no enclosing if calls is_paused or halted"

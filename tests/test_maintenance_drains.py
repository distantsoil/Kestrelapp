"""#163 A3b: every drain reached from the worker loop or the lane stops claiming under a hold
(design 5a, I11).

The rows the S0 probes cover live in tests/test_maintenance_probe_drains.py. This file adds the
T-drain rows S0 had no probe for (the model check, and the pre-score drain the design's table
missed) and T-drain-manifest: an AST walk of the worker loop and the online lane in which every
awaited call is classified, so a new drain cannot be added without the per-claim hold check.

Offline: every model call and evaluation is a fake. Invented text only."""
from __future__ import annotations

import ast
import asyncio
from importlib import resources

import pytest

from tests.test_maintenance_probe_drains import (
    _add_task_ids,
    _assert_first_done_second_unclaimed,
    _drain,
    hold_state,  # noqa: F401 - the fixture, used by name
)


@pytest.fixture
def check_settings():
    from kestrel.config import load_settings

    s = load_settings()
    s.llm.tiers["tier1"] = s.llm.tiers["tier1"].model_copy(update={"model": "cur-quick"})
    s.llm.tiers["tier2"] = s.llm.tiers["tier2"].model_copy(update={"model": "cur-rate"})
    return s


async def test_model_checks_stop_between_checks_under_a_hold(
    sm, hold_state, check_settings, monkeypatch  # noqa: F811 - the fixture
):
    from kestrel.bench import check
    from kestrel.pipeline import worker

    async def answering(*_a, **_kw):
        return True

    monkeypatch.setattr(worker, "ollama_answering", answering)
    payload = {"steps": ["quick_screen"], "candidates": {}, "progress": {"done": 0, "total": 0,
               "step": "", "model": ""}, "requested_at": "2026-01-01T00:00:00+00:00"}
    ids = await _add_task_ids(sm, check.TASK_TYPE, [dict(payload), dict(payload)])
    ran: list[int] = []

    async def run_check(_sm, task, *_a, **_kw):  # the whole check of one task
        ran.append(task.id)
        hold_state.set_paused(True)  # the hold lands while the first check runs
        return check.RunOutcome("done")

    monkeypatch.setattr(check, "run_check", run_check)
    await _drain(check.drain_checks, sm, check_settings, make_client=None,
                 installed=lambda _s: [], stop=asyncio.Event())
    assert ran == [ids[0]], "a hold stops the model check drain after the first check"
    await _assert_first_done_second_unclaimed(sm, *ids)


async def test_prescore_drain_stops_between_units_under_a_hold(
    sm, hold_state, monkeypatch  # noqa: F811 - the fixture
):
    from kestrel.config import get_settings
    from kestrel.pipeline import prescore

    ids = await _add_task_ids(sm, prescore.TASK_TYPE, [{"decision": "invented-a"},
                                                       {"decision": "invented-b"}])
    calls: list[int] = []

    async def recompute(_sm, *, settings):  # the recomputation of one unit
        calls.append(1)
        hold_state.set_paused(True)  # the hold lands while the first unit runs
        return {"seen": 0, "changed": 0}

    monkeypatch.setattr(prescore, "recompute", recompute)
    await _drain(prescore.drain, sm, settings=get_settings(), stop=asyncio.Event())
    assert calls == [1], "a hold stops the pre-score drain after the first unit"
    await _assert_first_done_second_unclaimed(sm, *ids)


# ------------------------------------------------------------------------ T-drain-manifest

# Awaited calls that are one bounded step, claim no queue unit, or only wait (design 5a). Each is
# named exactly; a new awaited call fails the manifest until it is classified here or passes
# `halted=`.
SINGLE_STEPS = frozenset({
    # setup and cycle start
    "candidate.reclaim", "runlog.close_orphaned_runs", "take_run_request",
    "load_settings_with_db", "release_holds", "worker.sweep", "begin_engine_cycle",
    "worker.engine_skip_types", "runlog.has_pipeline_work", "worker.release_lane",
    # cycle bookkeeping
    "cycle.ensure_open", "cycle.record_scrapes", "cycle.record", "cycle.finish",
    "carried.finish", "deferred_count",
    # requests that only enqueue, in one transaction; a gated drain claims what they queue
    "queue_first_run_stories", "maybe_request", "request_weekly",
    # after the run (no database write) and the waits
    "_release_models_after_run", "_wait", "asyncio.wait_for",
})
# Worker methods that read `Worker._halted` before each claim themselves.
WORKER_DRAINS = frozenset({"worker.drain_scrapes", "worker.drain_embed", "worker.drain_tier"})
# Drains that read the hold before each claim through their own `paused=` default (design 5a,
# rows 705 and 714); their per-unit probe is test_letter_drafts_stop_between_units_under_a_hold.
OWN_HOLD_CHECK = frozenset({"run_letter_drafts", "run_queued"})
# A wrapper whose body passes the hold on (checked below, not by its call site).
WRAPPERS = {"_housekeeping": "prune_if_due"}
# One bounded step per track that claims no unit, gated by an enclosing `if not is_paused()`:
# test_the_drift_check_runs_only_outside_a_hold pins the gate (design 5a, row 766).
HOLD_GATED = frozenset({"check_drift"})


def _app_tree() -> ast.Module:
    return ast.parse(resources.files("kestrel.web").joinpath("app.py").read_text("utf-8"))


def _function(tree: ast.Module, name: str) -> ast.AsyncFunctionDef:
    return next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def _awaited_calls(fn: ast.AST) -> list[ast.Call]:
    return [n.value for n in ast.walk(fn)
            if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)]


def _passes_halted(call: ast.Call) -> bool:
    """`halted=` given to the call, or to a call built in its arguments (a functools.partial)."""
    return any(isinstance(k, ast.keyword) and k.arg == "halted" for k in ast.walk(call))


def _classify(call: ast.Call) -> str:
    name = ast.unparse(call.func)
    if name in SINGLE_STEPS:
        return "step"
    if name in WORKER_DRAINS or name in OWN_HOLD_CHECK or name in WRAPPERS or name in HOLD_GATED:
        return "self"
    return "drain" if _passes_halted(call) else f"UNCLASSIFIED {name}"


def test_every_awaited_call_in_the_worker_loop_and_lane_checks_the_hold_or_is_a_step():
    tree = _app_tree()
    found: set[str] = set()
    problems: list[str] = []
    for loop in ("_worker_loop", "_online_lane"):
        for call in _awaited_calls(_function(tree, loop)):
            name = ast.unparse(call.func)
            found.add(name)
            verdict = _classify(call)
            if verdict.startswith("UNCLASSIFIED"):
                problems.append(f"{loop}: {name} (line {call.lineno}) neither passes halted= "
                                f"nor is a named single step")
    assert problems == [], "\n".join(problems)
    stale = (SINGLE_STEPS | WORKER_DRAINS | OWN_HOLD_CHECK | set(WRAPPERS) | HOLD_GATED) - found
    assert stale == set(), f"manifest entries no awaited call uses: {sorted(stale)}"


def test_the_drains_the_manifest_requires_take_halted():
    """Every call the walk counts as a drain names a function that accepts `halted`, so the
    keyword reaches a real per-claim check (a mutation that drops the check fails its T-drain
    row)."""
    tree = _app_tree()
    drains = {ast.unparse(c.func) for loop in ("_worker_loop", "_online_lane")
              for c in _awaited_calls(_function(tree, loop)) if _classify(c) == "drain"}
    expected = {
        "recheck.drain", "prescore.drain", "run_tier0_batch", "drain_interview_questions",
        "drain_title_suggestions", "drain_org_summaries", "drain_research",
        "drain_suggestion_checks", "drain_follow_ups", "drain_checks", "_maybe_run_liveness",
        "train_sorting_models", "drain_story_builds",
    }
    assert drains == expected


def test_the_wrappers_pass_the_hold_on():
    tree = _app_tree()
    for wrapper, inner in WRAPPERS.items():
        calls = [c for c in _awaited_calls(_function(tree, wrapper))
                 if ast.unparse(c.func) == inner]
        assert calls, f"{wrapper} no longer awaits {inner}"
        assert all(_passes_halted(c) for c in calls), f"{wrapper} calls {inner} without halted="


def test_every_drain_function_takes_halted():
    import inspect

    from kestrel.bench.check import drain_checks
    from kestrel.intelligence.liveness import run_liveness_cycle
    from kestrel.interview.question_task import drain_interview_questions
    from kestrel.interview.story_task import drain_story_builds
    from kestrel.learning.training import run_cycle
    from kestrel.pipeline import prescore, recheck
    from kestrel.pipeline.tier0 import run_tier0_batch
    from kestrel.research.jobs import drain as drain_research
    from kestrel.research.org_summary import drain_org_summaries
    from kestrel.services.follow_up import drain as drain_follow_ups
    from kestrel.services.prune import prune, prune_if_due
    from kestrel.services.source_suggestions import drain_checks as drain_suggestion_checks
    from kestrel.services.title_suggest import drain_title_suggestions

    fns = (drain_checks, run_liveness_cycle, drain_interview_questions, run_cycle,
           prescore.drain, recheck.drain, run_tier0_batch, drain_research, drain_org_summaries,
           drain_follow_ups, prune, prune_if_due, drain_suggestion_checks,
           drain_title_suggestions, drain_story_builds)
    missing = [f"{f.__module__}.{f.__name__}" for f in fns
               if "halted" not in inspect.signature(f).parameters]
    assert missing == []


# ------------------------------------------------------------- A3: story builds between groups


async def test_a_story_build_stops_between_groups_under_a_hold_and_gives_its_task_back(sm):
    """#163 A3 (design 5 R2): a hold ends a story build between groups, after the group in
    flight, as its pass deadline does. The task goes back with no try spent and the group already
    written stays written."""
    from sqlalchemy import func, select

    from kestrel.config import get_settings
    from kestrel.db.models import Story, Task
    from kestrel.interview import story_task
    from tests.test_stories_no_lock import _db_file, _three_events
    from tests.test_story_build_passes import _Recording

    await _three_events(sm)
    async with sm() as s:
        assert await story_task.request_build(s)
    client = _Recording(_db_file(sm))
    held = await story_task.drain_story_builds(
        sm, client, get_settings(), halted=lambda: len(client.sent) >= 1
    )
    assert held == 0
    assert len(client.sent) == 1, "a hold lets only the group in flight be sent"
    async with sm() as s:
        task = (await s.execute(select(Task).where(Task.type == story_task.TASK_TYPE))
                ).scalar_one()
        stories = (await s.execute(select(func.count()).select_from(Story))).scalar_one()
    assert (task.status, task.attempts) == ("pending", 0), "given back, not a failure"
    assert stories == 1, "the group written before the hold stays written"

"""Local sorting-model scheduling, durable retries, and app-first controls (lane F4)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from sqlalchemy import select

from kestrel.config import get_settings
from kestrel.db.models import Evaluation, Label, Opportunity, Task, VerdictOverride
from kestrel.learning import reranker


async def _ratings(sm, n, *, offset=0):
    async with sm() as s:
        for i in range(n):
            opp = Opportunity(track="employment", opp_type="job_posting", title=f"Role {offset+i}")
            s.add(opp)
            await s.flush()
            s.add(Label(opportunity_id=opp.id, track="employment", score=3, source="manual"))
        await s.commit()


async def test_worker_attempts_training_at_floor_without_cli(sm, monkeypatch):
    from kestrel.db import engine
    from kestrel.learning import training
    from kestrel.pipeline.worker import TierStats, Worker
    from kestrel.services import setting_overrides
    from kestrel.web import app

    await _ratings(sm, 2)
    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 2
    monkeypatch.setattr(engine, "get_sessionmaker", lambda: sm)
    monkeypatch.setattr(setting_overrides, "load_settings_with_db",
                        AsyncMock(return_value=settings))
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    monkeypatch.setattr(Worker, "reclaim", AsyncMock(return_value=0))
    monkeypatch.setattr(Worker, "drain_scrapes", AsyncMock(return_value=TierStats()))
    monkeypatch.setattr(Worker, "drain_embed", AsyncMock())
    monkeypatch.setattr(Worker, "drain_tier", AsyncMock())
    monkeypatch.setattr(Worker, "release_lane", AsyncMock(return_value=0))
    monkeypatch.setattr(app, "is_paused", lambda: False)
    monkeypatch.setattr(app, "_maybe_run_liveness", AsyncMock())
    train = AsyncMock(return_value=reranker.TrainResult(
        "employment", 2, False, reason="not better"))
    monkeypatch.setattr(reranker, "train_reranker", train)
    monkeypatch.setattr(reranker, "check_drift", AsyncMock())
    stop = asyncio.Event()

    async def finish(*args):
        stop.set()

    monkeypatch.setattr(app, "_wait", finish)
    await asyncio.wait_for(app._worker_loop(stop), 20)
    assert train.await_count == 1
    async with sm() as s:
        tasks = list((await s.execute(select(Task).where(Task.type == "train_reranker"))).scalars())
    assert len(tasks) == 1 and tasks[0].status == "done"


async def test_failed_promotion_retries_after_50_more_ratings_and_survives_restart(sm, monkeypatch):
    from kestrel.learning import training

    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 2
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    train = AsyncMock(return_value=reranker.TrainResult(
        "employment", 2, False, reason="not better"))
    monkeypatch.setattr(reranker, "train_reranker", train)
    await _ratings(sm, 1)
    assert await training.run_cycle(sm) == 0
    await _ratings(sm, 1, offset=1)
    assert await training.run_cycle(sm) == 1
    assert await training.run_cycle(sm) == 0
    await _ratings(sm, 49, offset=2)
    assert await training.run_cycle(sm) == 0
    await _ratings(sm, 1, offset=51)
    # Queue, then abandon the caller. A new cycle sees the persisted work.
    async with sm() as s:
        assert "queued" in await training.request_training(s, "employment", automatic=True)
    assert await training.run_cycle(sm) == 1
    assert train.await_count == 2
    assert await training.run_cycle(sm) == 0


async def test_training_rechecks_off_switch_and_deduplicates_clicks(sm, monkeypatch):
    from kestrel.learning import training

    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 2
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    await _ratings(sm, 2)
    async with sm() as s:
        assert "queued" in await training.request_training(s, "employment")
        assert "already" in await training.request_training(s, "employment")
    settings.learning.build_model = False
    assert await training.run_cycle(sm) == 1
    async with sm() as s:
        tasks = list((await s.execute(select(Task))).scalars())
        assert len(tasks) == 1 and "switched off" in tasks[0].payload["result"]["reason"]
        assert "Turn on" in await training.request_training(s, "employment")


async def test_training_failure_is_retried_from_durable_task(sm, monkeypatch):
    from kestrel.learning import training

    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 2
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    train = AsyncMock(side_effect=[
        OSError("disk busy"), reranker.TrainResult("employment", 2, False)])
    monkeypatch.setattr(reranker, "train_reranker", train)
    await _ratings(sm, 2)
    assert await training.run_cycle(sm) == 0
    async with sm() as s:
        task = (await s.execute(select(Task))).scalar_one()
        assert task.status == "pending" and "disk busy" in task.last_error
        task.retry_at = None  # the backoff wait has passed (issue #153)
        await s.commit()
    assert await training.run_cycle(sm) == 1
    assert train.await_count == 2


async def test_historical_promotion_does_not_claim_model_is_currently_active(sm):
    from kestrel.learning import training

    async with sm() as s:
        s.add(Task(type=training.TASK_TYPE, status="done", payload={
            "track": "employment", "ratings": 200, "result": {"promoted": True},
        }))
        await s.commit()
        status = await training.state(s, "employment")
    assert "now in use" not in status["message"]
    assert "passed" in status["message"]


async def test_an_idle_cycle_reads_no_rating_and_a_new_one_still_trains_at_once(sm, monkeypatch):
    """The worker asks every 5 seconds whether to train (D-LEARN-39933). With nothing new it must
    not read every rating again; the cycle after the 50th new one must train."""
    from sqlalchemy import event

    from kestrel.learning import training

    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 2
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    monkeypatch.setattr(reranker, "train_reranker", AsyncMock(
        return_value=reranker.TrainResult("employment", 2, False, reason="not better")))
    await _ratings(sm, 5)
    async with sm() as s:
        s.add(VerdictOverride(opportunity_id=1, operator_score=2.0))
        await s.commit()
    assert await training.run_cycle(sm) == 1
    await _ratings(sm, 49, offset=5)
    read = []

    def seen(target, _context):
        read.append(type(target).__name__)

    for model in (Label, VerdictOverride, Evaluation):
        event.listen(model, "load", seen)
    try:
        assert await training.run_cycle(sm) == 0
    finally:
        for model in (Label, VerdictOverride, Evaluation):
            event.remove(model, "load", seen)
    assert read == []
    await _ratings(sm, 1, offset=54)
    assert await training.run_cycle(sm) == 1


async def test_the_ratings_training_waits_for_are_the_ones_it_would_learn_from(sm, monkeypatch):
    """The count that starts training equals `labeled_examples`, on both tracks: one per duplicate
    group, a rating without a score and a bulk decision left out."""
    from kestrel.learning import training
    from kestrel.learning.capture import bulk_marks, labeled_examples

    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 100
    monkeypatch.setattr(training, "load_settings_with_db", AsyncMock(return_value=settings))
    groups = [None, None, "", "g", "g", "g", None, None, None, None, "h", "h"]
    async with sm() as s:
        for i, group in enumerate(groups, 1):
            s.add(Opportunity(id=i, track="consulting" if i in (9, 10) else "employment",
                              opp_type="job_posting", title=f"Role {i}", dedup_group_id=group))
        await s.flush()
        for oid, score in ((1, 3.0), (1, 4.0), (2, None), (3, 2.0), (4, 5.0), (5, 1.0), (9, 3.0)):
            s.add(Label(opportunity_id=oid, score=score, source="manual",
                        track="consulting" if oid == 9 else "employment"))
        s.add(Label(opportunity_id=10, track="employment", score=3.0))  # rated under another track
        s.add(VerdictOverride(opportunity_id=1, operator_score=2.0))
        s.add(VerdictOverride(opportunity_id=6, operator_score=2.0))
        s.add(VerdictOverride(opportunity_id=7, operator_verdict="pass"))
        s.add(VerdictOverride(opportunity_id=8, operator_score=2.0,
                              dimension_corrections=bulk_marks()))
        s.add(VerdictOverride(opportunity_id=10, operator_score=2.0))
        s.add(VerdictOverride(opportunity_id=11, operator_score=2.0))
        await s.commit()
    counts = {}
    async with sm() as s:
        for track in ("employment", "consulting"):
            counts[track] = len(await labeled_examples(s, track))
            said = await training.request_training(s, track, automatic=True)
            assert f"({counts[track]} ratings so far)" in said
    assert counts == {"employment": 5, "consulting": 2}

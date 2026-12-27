"""Learning on a long history (D-LEARN-39932): SQLite refuses a statement with more than 32,766
values, so no reader may name every role or rating in one statement. Training, the reported case,
runs at its real size; the other readers run against a connection whose limit is set low, and must
answer exactly what they answer without it. All rows are invented."""

from __future__ import annotations

import sqlite3

import numpy as np
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel.config import get_settings
from kestrel.db.engine import make_async_engine
from kestrel.db.models import (
    Evaluation,
    Label,
    Opportunity,
    OpportunityEmbedding,
    RequirementCorrection,
    VerdictOverride,
)
from kestrel.learning import active, correction_lines, ledger, reranker
from kestrel.learning.capture import labeled_examples
from kestrel.llm.embeddings import current_model

TRACK = "employment"
MANY = 33_000  # past SQLite's 32,766 values in one statement
SEEN = "2026-07-20T00:00:00.000000+00:00"


def _role(oid: int, track: str = TRACK, **extra) -> dict:
    return {"id": oid, "track": track, "opp_type": "job_posting", "title": f"Invented role {oid}",
            "description_md": "Own the rota.", "first_seen_at": SEEN, **extra}


def _vector(oid: int, model: str, vec: list[float]) -> dict:
    return {"opportunity_id": oid, "model": model, "dims": len(vec),
            "vector": np.asarray(vec, dtype=np.float32).tobytes()}


async def test_training_runs_on_more_roles_than_one_statement_can_name(sm):
    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 8
    model = current_model(settings)
    async with sm() as s:
        await s.execute(insert(Opportunity), [_role(i) for i in range(1, MANY + 1)])
        await s.execute(insert(OpportunityEmbedding), [
            _vector(i, model, [i % 7, i % 11]) for i in range(1, MANY + 1)])
        await s.execute(insert(Label), [
            {"opportunity_id": oid, "track": TRACK, "score": 4.0, "verdict": "apply"}
            for oid in (1, 2, 3, 4, 5, 6, MANY - 2, MANY - 1, MANY)])
        await s.commit()
    async with sm() as s:
        result = await reranker.train_reranker(s, TRACK, settings)
    assert result.n_labeled == 9 and result.ml_model_id is not None


async def test_training_reads_the_same_rows_in_the_same_order(sm, monkeypatch):
    """The matrix the features are fitted on and the training rows, for a corpus of several
    chunks: roles in ascending order, this track and this embedding model only, the newest Tier 2
    score and Tier 1 verdict of each, the person's rating before Kestrel's score."""
    ids = list(range(1, 1301))
    mine = [i for i in ids if i % 5]  # every fifth role is on the other track
    embedded = [i for i in mine if i % 7]  # every seventh has a vector of another model
    rated = [i for i in embedded if i % 50 == 1]
    scored = [i for i in mine if i % 3 == 0]
    async with sm() as s:
        await s.execute(insert(Opportunity),
                        [_role(i, TRACK if i % 5 else "consulting") for i in reversed(ids)])
        await s.execute(insert(OpportunityEmbedding), [
            _vector(i, "m" if i % 7 else "other", [i, 1.0]) for i in reversed(ids)])
        await s.execute(insert(Label), [
            {"opportunity_id": i, "track": TRACK, "score": 5.0, "verdict": "apply"}
            for i in rated])
        for verdict, score in (("kill", 1.0), ("keep", 3.5)):  # the later pair stands
            await s.execute(insert(Evaluation), [
                {"opportunity_id": i, "tier": tier, "track": TRACK, "verdict": verdict,
                 "score": score} for i in reversed(scored) for tier in (1, 2)])
        await s.commit()
    fitted_on = []

    class Fitted:
        def transform(self, opp, org, vec):
            return np.asarray([opp.id, vec[0]])

    def fit(track, matrix):
        fitted_on.append(matrix[:, 0].tolist())
        return Fitted()

    built = []
    real_build = reranker.build_rows

    async def build(*a, **k):
        built.extend(await real_build(*a, **k))
        return built

    monkeypatch.setattr(reranker, "current_model", lambda settings: "m")
    monkeypatch.setattr(reranker, "fit_features", fit)
    monkeypatch.setattr(reranker, "build_rows", build)
    settings = get_settings().model_copy(deep=True)
    settings.learning.min_labels_for_reranker = 10**6  # stop before the fit: the rows are the test
    async with sm() as s:
        await reranker.train_reranker(s, TRACK, settings)
    assert fitted_on == [embedded]
    expected = [
        (i, 5.0 if i in rated else 3.5, i in rated, "apply" if i in rated else None,
         "keep" if i in scored else None)
        for i in embedded if i in rated or i in scored
    ]
    assert [(r.opp_id, r.target, r.labeled, r.operator_verdict, r.llm_verdict)
            for r in built] == expected
    assert [r.features.tolist() for r in built] == [[i, i] for i, *_ in expected]


# ------------------------------------------------------------------ the other readers of learning/
LIMIT = 600


@pytest.fixture
def low_limit(sm, monkeypatch):
    """A sessionmaker on `sm`'s database whose connections take at most LIMIT values."""
    engines = []

    def make():
        real = sqlite3.connect

        def connect(*a, **k):
            conn = real(*a, **k)
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, LIMIT)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)
        engines.append(make_async_engine(sm.kw["bind"].url.database))
        return async_sessionmaker(engines[-1], expire_on_commit=False)

    return make, engines


async def _uncertain(s):
    return [(u.opportunity.id, u.evaluation.id, u.uncertainty, u.components)
            for u in await active.rank_uncertain(s, TRACK, get_settings(), limit=10**6)]


async def _examples(s):
    return await labeled_examples(s, TRACK)


async def _promotion(s):
    return await reranker.promotion_status(s, TRACK, get_settings())


async def _ledger(s):
    return await ledger._rows(s, track=TRACK, limit=None, offset=0,
                              model=current_model(get_settings()))


async def _lines(s):
    return await correction_lines.lines_for(s, range(1, 1401))


async def _digest(s):
    return await correction_lines.dialog_digest(s, range(1, 1401))


@pytest.mark.parametrize("read", [_uncertain, _examples, _promotion, _ledger, _lines, _digest],
                         ids=lambda f: f.__name__.strip("_"))
async def test_learning_readers_answer_the_same_past_the_limit(sm, low_limit, read):
    make, engines = low_limit
    model = current_model(get_settings())
    n = 1400  # 1 to 700 rated in Calibrate, 701 to 1,400 on the role page, then 700 unrated
    async with sm() as s:
        await s.execute(insert(Opportunity), [_role(i) for i in range(1, n + 701)])
        await s.execute(insert(Evaluation), [
            {"id": 5000 + i, "opportunity_id": i, "tier": 2, "track": TRACK, "verdict": "consider",
             "score": 1.0 + i % 4, "weighted_score": 1.0 + i % 3, "dimensions": {"fit": i}}
            for i in range(1, n + 701)])
        await s.execute(insert(OpportunityEmbedding), [
            _vector(i, model, [i % 7 + 1, i % 11]) for i in range(1, n + 701)])
        await s.execute(insert(Label), [
            {"opportunity_id": i, "track": TRACK, "score": 4.0, "verdict": "apply"}
            for i in range(1, 701)])
        await s.execute(insert(VerdictOverride), [
            {"opportunity_id": i, "evaluation_id": 5000 + i, "operator_verdict": "pass",
             "operator_score": 1.0} for i in range(701, n + 1)])
        await s.execute(insert(RequirementCorrection), [
            {"track": TRACK, "opportunity_id": oid, "requirement_text": f"Invented need {oid}",
             "requirement_hash": f"{oid:040d}", "kestrel_state": "gap", "operator_state": "gap",
             "reason": "misread", "scope": "posting", "note": f"They mean rota {oid}."}
            for oid in (3, 1399)])
        await s.commit()
    async with sm() as s:
        before = await read(s)
        # The seed reaches past the limit; without this the comparison would prove nothing.
        assert len((await s.execute(select(Label.id))).all()) > LIMIT
    assert before
    try:
        async with make()() as s:
            assert await read(s) == before
    finally:
        for engine in engines:
            await engine.dispose()

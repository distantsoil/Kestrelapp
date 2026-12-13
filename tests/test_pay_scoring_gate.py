"""The learned ranker and pay with no read (issue 319 change 2, D-SCORE-921).

The ranker learned from pay figures it read as dollars a year, so a role whose posted pay cannot
be set against the person's floor is never decided by it: the gate steps aside before the ranker
is even loaded and the role goes to the model. Comparable pay and a role with no posted figure are
decided by the ranker as before. An online Tier 1 whose hosted plan refuses still refuses, and
nothing leaves the machine. The ranker is faked; the model is a respx mock. Invented data only."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import respx
from httpx import Response
from sqlalchemy import select

from kestrel.config import get_settings
from kestrel.db.models import Evaluation, Opportunity, OpportunityEmbedding, Org, Source, Task
from kestrel.llm.client import LLMClient
from kestrel.llm.embeddings import current_model, to_bytes
from kestrel.pipeline import reranker_gate
from kestrel.pipeline.profile import load_example_profile
from kestrel.pipeline.tier1 import handle_t1

_LOCAL_CHAT = "http://127.0.0.1:11434/v1/chat/completions"
_ACK = "2026-10-12T10:00:00+00:00"
_PAD = " " + "Details follow about the reporting work. " * 10


def _settings():
    s = get_settings()
    s.learning.build_model = True
    return s


def _hosted_settings():
    """Tier 1 on an online backend with Confidential mode on and no redaction map: the hosted
    plan refuses the send (as tests/test_hosted_mode.py sets up its refusal case)."""
    s = _settings()
    s.llm.tiers["tier1"].backend = "frontier"
    s.llm.tiers["tier1"].model = "invented/quick-model:free"
    s.llm.hosted_mode.enabled = True
    s.llm.hosted_mode.acknowledged_at = _ACK
    s.llm.hosted_mode.acknowledged_terms = s.llm.hosted_mode.disclosure_terms()
    s.confidential_mode = True
    return s


def _profiles() -> dict:
    emp = load_example_profile("employment")
    emp.employment_terms.comp_floor_usd = 65_000
    emp.employment_terms.comp_target_usd = 80_000
    return {"employment": emp, "consulting": load_example_profile("consulting")}


class _Ranker:
    """A fake `load_active_reranker` that records each call and returns a loaded model; with
    `predict_score` patched below it predicts a confident kill."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def __call__(self, session, track, *, embed_model=None):
        self.calls.append((track, embed_model))
        return SimpleNamespace(fitted=SimpleNamespace(embed_dim=4),
                               ml_model=SimpleNamespace(version="invented-r1"))


def _install_ranker(monkeypatch) -> _Ranker:
    fake = _Ranker()
    monkeypatch.setattr(reranker_gate, "load_active_reranker", fake)
    monkeypatch.setattr(reranker_gate, "predict_score", lambda *a, **k: 0.5)  # far below keep
    return fake


def _reply(content: str) -> Response:
    return Response(200, json={
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10},
    })


_KEEP = json.dumps({"verdict": "keep", "confidence": 0.9, "reason": "plausible",
                    "signals": ["function_match"]})


async def _seed(sm, settings, *, url: str, **pay) -> int:
    async with sm() as s:
        src = Source(track="employment", kind="greenhouse", name=f"src {url}", enabled=True)
        org = Org(name="Invented Fernway Ltd", normalized_name=f"invented fernway {url}")
        s.add_all([src, org])
        await s.flush()
        opp = Opportunity(
            track="employment", opp_type="job_posting", source_id=src.id, org_id=org.id,
            org_name="Invented Fernway Ltd", title="Operations Analyst", url=url,
            description_md="Own weekly reporting for two warehouses." + _PAD,
            location_raw="Remote", remote_type="remote", stage="t0_pass", version=1,
            seen_count=1, ghost_score=0.0, pre_score=0.5, comp_source="parsed", **pay,
        )
        s.add(opp)
        await s.flush()
        s.add(OpportunityEmbedding(opportunity_id=opp.id, model=current_model(settings),
                                   vector=to_bytes([0.1, 0.2, 0.3, 0.4]), dims=4))
        await s.commit()
        return opp.id


GBP = dict(comp_min=71_000, comp_max=76_000, comp_currency="GBP", comp_currency_known=True,
           comp_interval="year", comp_interval_known=True)
USD = dict(comp_min=71_000, comp_max=76_000, comp_currency="USD", comp_currency_known=True,
           comp_interval="year", comp_interval_known=True)


async def _evals(sm, oid: int) -> list[Evaluation]:
    async with sm() as s:
        return list((await s.execute(
            select(Evaluation).where(Evaluation.opportunity_id == oid))).scalars())


# ---------------------------------------------------------------------------------- G-1
async def test_g1_the_ranker_steps_aside_for_a_no_read_role_before_it_is_loaded(
        sm, monkeypatch):
    settings = _settings()
    fake = _install_ranker(monkeypatch)
    oid = await _seed(sm, settings, url="https://board.example.test/gbp", **GBP)

    async with sm() as s:
        opp = await s.get(Opportunity, oid)
        org = await s.get(Org, opp.org_id)
        source = await s.get(Source, opp.source_id)
        out = await reranker_gate.try_reranker_tier1(s, settings, opp, org, source)
    assert out is None
    assert fake.calls == [], "the ranker was loaded for a role with no read"
    assert await _evals(sm, oid) == []

    with respx.mock(assert_all_mocked=False, assert_all_called=False) as router:
        route = router.post(_LOCAL_CHAT).mock(return_value=_reply(_KEEP))
        router.route().mock(return_value=Response(404))
        async with httpx.AsyncClient() as http:
            await handle_t1(sm, LLMClient(settings, http=http), settings,
                            opportunity_id=oid, profiles=_profiles())
    assert route.call_count == 1, "the role did not reach the model"
    assert fake.calls == []
    evals = await _evals(sm, oid)
    assert len(evals) == 1
    assert evals[0].forced_by != "reranker"
    assert not (evals[0].model or "").startswith("reranker:")


# ---------------------------------------------------------------------------------- G-2
async def test_g2_control_stated_usd_and_no_figure_are_still_decided_by_the_ranker(
        sm, monkeypatch):
    settings = _settings()
    fake = _install_ranker(monkeypatch)
    usd = await _seed(sm, settings, url="https://board.example.test/usd", **USD)
    none_posted = await _seed(sm, settings, url="https://board.example.test/none")

    with respx.mock(assert_all_mocked=False, assert_all_called=False) as router:
        route = router.post(_LOCAL_CHAT).mock(return_value=_reply(_KEEP))
        router.route().mock(return_value=Response(404))
        async with httpx.AsyncClient() as http:
            for oid in (usd, none_posted):
                out = await handle_t1(sm, LLMClient(settings, http=http), settings,
                                      opportunity_id=oid, profiles=_profiles())
                assert out.action == "t1_reject"
    assert route.call_count == 0
    assert len(fake.calls) == 2
    for oid in (usd, none_posted):
        async with sm() as s:
            opp = await s.get(Opportunity, oid)
        assert opp.stage == "t1_reject" and opp.stage_reason.startswith("reranker kill")
        evals = await _evals(sm, oid)
        assert len(evals) == 1 and evals[0].forced_by == "reranker"
        assert evals[0].verdict == "kill"


# ---------------------------------------------------------------------------------- G-3
async def test_g3_online_refusal_still_ends_as_a_refusal_and_nothing_is_sent(sm, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented-test-key")
    settings = _hosted_settings()
    _install_ranker(monkeypatch)
    oid = await _seed(sm, settings, url="https://board.example.test/gbp", **GBP)

    with respx.mock(assert_all_mocked=False, assert_all_called=False) as router:
        router.route().mock(return_value=Response(404))
        async with httpx.AsyncClient() as http:
            out = await handle_t1(sm, LLMClient(settings, http=http), settings,
                                  opportunity_id=oid, profiles=_profiles())
        assert router.calls.call_count == 0, "a request left the machine"
    assert out.action == "promoted" and out.verdict == "keep"
    async with sm() as s:
        opp = await s.get(Opportunity, oid)
        t2 = (await s.execute(
            select(Task).where(Task.type == "t2", Task.opportunity_id == oid))).scalars().all()
    assert opp.stage == "t1_pass"
    assert len(t2) == 1
    evals = await _evals(sm, oid)
    assert len(evals) == 1 and evals[0].forced_by == "t1_hosted_refused"
    assert evals[0].verdict == "keep"

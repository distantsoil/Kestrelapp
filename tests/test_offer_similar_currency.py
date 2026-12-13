"""The offer bar draws the similar-roles range only beside a posting stated in US dollars
(issue 319, D-SCORE-920).

The person's offer, floor and target are US dollars. The similar-roles range comes from the comp
corpus in the posting's own currency, so for a posting in another currency, or one whose dollars
were assumed or never recorded, drawing it beside the dollar offer and printing it as dollars
would compare pay that Kestrel cannot compare. That range is neither drawn nor printed there
(the band's bracket, the "Similar roles pay" line, and the "Too few similar roles" count that
speaks for the same pool); the corpus line behind Show details, which names its own currency,
stays. A posting stated in US dollars is unchanged. Invented data only; nothing reaches a
network."""

from __future__ import annotations

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db.engine import make_async_engine
from kestrel.db.models import CompObservation, Offer, Opportunity, Org, Pursuit
from kestrel.web import offers_view as ov
from kestrel.web.pages import offers as offers_page
from kestrel.web.pages.offers import _build_cards
from tests import offers_seed


def _pool(currency: str, mids: list[float]) -> list[CompObservation]:
    return [CompObservation(normalized_title="operations analyst", geo_bucket="unknown",
                            min=m - 5_000, max=m + 5_000, currency=currency, interval="year",
                            currency_known=True, interval_known=True, source="structured")
            for m in mids]


async def _card_on(sm, monkeypatch, **posting) -> dict:
    """The one card on a role posted at 70,000 to 90,000 (stated US dollars a year unless
    `posting` says otherwise), with five or more similar roles stated in each currency used."""
    monkeypatch.setattr(offers_page, "_floor_target", lambda track: (65_000.0, 80_000.0))
    pay = dict(comp_min=70_000, comp_max=90_000, comp_currency="USD", comp_currency_known=True,
               comp_interval="year", comp_interval_known=True, comp_source="structured")
    async with sm() as s:
        s.add_all(_pool("USD", [70_000, 75_000, 80_000, 85_000, 90_000]))
        s.add_all(_pool("GBP", [40_000, 42_000, 44_000, 46_000, 48_000]))
        s.add_all(_pool("EUR", [50_000, 52_000, 54_000, 56_000, 58_000]))
        org = Org(name="Example Co", normalized_name="example co")
        s.add(org)
        await s.flush()
        opp = Opportunity(track="employment", opp_type="job_posting", org_id=org.id,
                          title="Operations Analyst", remote_type="remote", seen_count=1,
                          ghost_score=0.1, **{**pay, **posting})
        s.add(opp)
        await s.flush()
        pursuit = Pursuit(opportunity_id=opp.id, track="employment", status="offer")
        s.add(pursuit)
        await s.flush()
        s.add(Offer(pursuit_id=pursuit.id, base=80_000, status="written",
                    received_at="2026-01-01"))
        await s.commit()
    async with sm() as s:
        (card,) = await _build_cards(s, "employment", "%Y-%m-%d")
    return card


async def test_a_posting_stated_in_dollars_keeps_its_similar_range(sm, monkeypatch):
    card = await _card_on(sm, monkeypatch)
    assert card["band"]["similar"] is not None
    assert card["band"]["similar"]["label"] == "Similar roles · 5"
    assert card["bench"]["similar"] == "Similar roles pay $75k to $85k (5 roles)"
    assert card["bench"]["too_few"] is None
    assert card["corpus_line"].startswith("median $80,000 per year (n=5")


@pytest.mark.parametrize("posting", [
    pytest.param(dict(comp_currency="GBP"), id="gbp"),
    pytest.param(dict(comp_currency="EUR"), id="eur"),
    pytest.param(dict(comp_currency_known=False), id="assumed-usd"),
    pytest.param(dict(comp_currency_known=None), id="unrecorded-usd"),
    pytest.param(dict(comp_currency=None, comp_currency_known=None), id="null-currency"),
])
async def test_a_posting_not_in_stated_dollars_has_no_similar_range(sm, monkeypatch, posting):
    card = await _card_on(sm, monkeypatch, **posting)
    assert card["band"]["similar"] is None
    assert card["bench"]["similar"] is None
    assert card["bench"]["too_few"] is None and card["bench"]["too_few_note"] is None
    # What stays: the posted range in its own currency, and the corpus line.
    assert card["bench"]["posted_exact"].startswith("Posted range ")
    assert card["corpus_line"]


async def test_a_pound_posting_keeps_the_corpus_line_in_pounds(sm, monkeypatch):
    card = await _card_on(sm, monkeypatch, comp_currency="GBP")
    assert "£" in card["corpus_line"] and "$" not in card["corpus_line"]


def test_the_range_view_is_empty_when_the_card_says_it_is_not_in_dollars():
    kw = dict(track="employment", value=80_000.0, floor=65_000.0, target=80_000.0,
              posted=None, inside_posted=None)
    lines = ov.bench_lines(similar=None, similar_n=12, similar_in_dollars=False, **kw)
    assert (lines["similar"], lines["too_few"], lines["too_few_note"]) == (None, None, None)
    lines = ov.bench_lines(similar=None, similar_n=3, **kw)
    assert lines["too_few"] == "Too few similar roles (3)"


def _client():
    from fastapi.testclient import TestClient

    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False))


async def _make_larkspur(**posting) -> None:
    sm = async_sessionmaker(make_async_engine(paths.db_path()), expire_on_commit=False)
    async with sm() as s:
        s.add_all(CompObservation(
            normalized_title="senior operations analyst", geo_bucket="TX", min=60_000 + i * 1_000,
            max=70_000 + i * 1_000, currency="GBP", currency_known=True, interval="year",
        ) for i in range(12))
        await s.execute(update(Opportunity).where(
            Opportunity.title == "Senior Operations Analyst").values(**posting))
        await s.commit()


async def test_the_offers_page_draws_no_range_for_a_pound_posting():
    """Larkspur has twelve similar roles in dollars and twelve in pounds; posted in pounds, its
    card draws no bracket, no range line and no count, and says nothing new."""
    await offers_seed.seed_async()
    await _make_larkspur(comp_currency="GBP")
    with _client() as c:
        text = c.get("/offers").text
    flat = " ".join(text.split())
    assert "Similar roles · 12" not in text and "Similar roles pay" not in text
    assert text.count('class="of-band__sim"') == 0
    assert "Too few similar roles (12)" not in text
    assert "Posted range £118,000 to £142,000" in flat
    assert "None" not in text.split("of-bench")[1].split("</div>")[0]


async def test_the_offers_page_keeps_the_range_for_a_dollar_posting():
    await offers_seed.seed_async()
    with _client() as c:
        text = c.get("/offers").text
    assert "Similar roles · 12" in text and "(12 roles)" in text

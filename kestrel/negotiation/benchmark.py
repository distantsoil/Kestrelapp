"""Offer benchmarking (SPEC-MODULES 4.2). Grounded entirely in the operator's OWN accumulated data,
never model priors: the comp corpus for the normalized title / geography / organization size band,
the posting's stated band, real open competing offers, and the operator's own history.

Constraint 6 is the whole point here: the output is a range WITH its sample size, and under five
observations it says "insufficient data" rather than presenting a precise-looking number from three
points. The corpus is narrowed as tightly as five observations allow (title+geo+size), widening only
when a tighter cut is too thin, and the scope is always stated so the operator knows what they are
looking at."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.models import EngagementOffer, Offer, Opportunity, Org, Pursuit
from kestrel.intelligence.comp import MIN_OBSERVATIONS, CompRange, comp_range
from kestrel.negotiation.valuation import engagement_value, first_year_comp
from kestrel.pinned_day import pinned_day
from kestrel.rules.margin import floor_comparable

# CompRange / comp_range / MIN_OBSERVATIONS are the canonical comp-corpus query (SPEC-MODULES 6.1),
# re-exported here so the negotiation module keeps a single import surface.
__all__ = ["CompRange", "MIN_OBSERVATIONS", "OfferBenchmark", "benchmark_offer", "comp_range"]
_OPEN_STATUSES = ("verbal", "written")
# Mirrors services.pursuit_board.CLOSED_STATUSES (a layer above this one). `closed_at` alone is not
# enough: an imported application, or one closed through the MCP server, has no closing date.
_CLOSED_PURSUIT = ("accepted", "rejected", "withdrawn", "ghosted", "won", "lost", "no_response")


@dataclass
class OfferBenchmark:
    pursuit_id: int
    track: str
    offer_first_year: float | None
    stated_band: tuple[float | None, float | None] | None
    inside_stated_band: bool | None
    comp: CompRange
    competing: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    note: str = ""


def received_day(raw: str | None) -> date | None:
    """The day an offer was received, on this computer's clock. A day typed in the sheet is stored
    bare; a blank one is stored as a UTC timestamp, which near midnight names another day."""
    text = (raw or "").strip()
    try:
        if len(text) <= 10:
            return date.fromisoformat(text)
        return datetime.fromisoformat(text).astimezone().date()
    except ValueError:
        return None


def current_offers(offers: Iterable[Any]) -> list[Any]:
    """The current offer of each application, in application order: the one recorded last, whatever
    its date (the owner's choice, D-UI-39758)."""
    last = {o.pursuit_id: o for o in sorted(offers, key=lambda o: o.id)}
    return [last[k] for k in sorted(last)]


async def latest_offer(session: AsyncSession, pursuit_id: int, track: str) -> Any:
    model = EngagementOffer if track == "consulting" else Offer
    rows = (await session.execute(select(model).where(model.pursuit_id == pursuit_id))).scalars()
    return next(iter(current_offers(rows)), None)


async def benchmark_offer(session: AsyncSession, pursuit_id: int) -> OfferBenchmark | None:
    """Benchmark the pursuit's latest offer against the operator's own data. Employment offers get
    the salary comp corpus; consulting offers get engagement value and any competing engagement
    offers (there is no day-rate corpus in this stack, stated in the private decision log)."""
    pursuit = await session.get(Pursuit, pursuit_id)
    if pursuit is None:
        return None
    track = pursuit.track or "employment"
    offer = await latest_offer(session, pursuit_id, track)

    opp = await session.get(Opportunity, pursuit.opportunity_id) if pursuit.opportunity_id else None
    org = await session.get(Org, opp.org_id) if opp and opp.org_id else None

    if track == "consulting":
        first_year = engagement_value(offer) if offer else None
        comp = CompRange(n=0, sufficient=False, scope="no day-rate corpus", currency="USD")
        competing = await _competing(session, pursuit_id, "consulting")
        history = await _history(session, "consulting")
        note = "Consulting: no day-rate comp corpus here; compare against the stated scope."
        return OfferBenchmark(
            pursuit_id=pursuit_id, track=track, offer_first_year=first_year, stated_band=None,
            inside_stated_band=None, comp=comp, competing=competing, history=history, note=note,
        )

    first_year = first_year_comp(offer) if offer else None
    geo = (opp.state or opp.country or opp.city) if opp else None
    comp = await comp_range(
        session,
        normalized_title=(opp.title if opp else None),
        geo_bucket=geo,
        org_size_band=(org.size_band if org else None),
        currency=(opp.comp_currency if opp and opp.comp_currency else "USD"),
    )
    stated_band = None
    inside = None
    # A job-board estimate (comp_source "inferred") is not a stated band to hold an offer against.
    if (opp and opp.comp_source != "inferred"
            and (opp.comp_min is not None or opp.comp_max is not None)):
        stated_band = (opp.comp_min, opp.comp_max)
        base = getattr(offer, "base", None) if offer else None
        # An offer is dollars a year; only a band the posting stated in US dollars is held
        # against it. Another currency, or one assumed or unrecorded, keeps the band and gives
        # no inside or outside (owner, 2026-12-07, D-SCORE-920).
        if base is not None and floor_comparable(opp):
            lo = opp.comp_min if opp.comp_min is not None else float("-inf")
            hi = opp.comp_max if opp.comp_max is not None else float("inf")
            inside = lo <= base <= hi

    competing = await _competing(session, pursuit_id, "employment")
    history = await _history(session, "employment")
    return OfferBenchmark(
        pursuit_id=pursuit_id, track=track, offer_first_year=first_year, stated_band=stated_band,
        inside_stated_band=inside, comp=comp, competing=competing, history=history,
        note=comp.summary(),
    )


def _passed(deadline: str | None, on: date) -> bool:
    """The deadline is before `on`. Blank or unreadable says nothing, so it has not passed."""
    try:
        return date.fromisoformat((deadline or "").strip()[:10]) < on
    except ValueError:
        return False


async def _competing(session: AsyncSession, pursuit_id: int, track: str) -> list[dict]:
    """Real, currently-open offers on OTHER pursuits. Only these may ever justify a competing-offer
    script; the system never invents or implies an offer that does not exist (SPEC 4.3). Open means
    the current offer of an application that is not closed, with an open status and a deadline that
    has not passed (D-UI-39751, D-UI-39758)."""
    model = EngagementOffer if track == "consulting" else Offer
    rows = (
        (
            await session.execute(
                select(model)
                .join(Pursuit, Pursuit.id == model.pursuit_id)
                .where(
                    model.pursuit_id != pursuit_id,
                    Pursuit.track == track,
                    Pursuit.closed_at.is_(None),
                    Pursuit.status.not_in(_CLOSED_PURSUIT),
                )
            )
        )
        .scalars()
        .all()
    )
    on = pinned_day() or date.today()
    out = []
    for o in current_offers(rows):
        if o.status not in _OPEN_STATUSES or _passed(o.deadline, on):
            continue
        value = engagement_value(o) if track == "consulting" else first_year_comp(o)
        out.append({"pursuit_id": o.pursuit_id, "status": o.status, "value": value})
    return out


async def _history(session: AsyncSession, track: str) -> list[dict]:
    """What the operator has been offered and ACCEPTED before, for their own reference."""
    model = EngagementOffer if track == "consulting" else Offer
    rows = (
        (await session.execute(select(model).where(model.status == "accepted"))).scalars().all()
    )
    out = []
    for o in rows:
        value = engagement_value(o) if track == "consulting" else first_year_comp(o)
        out.append({"pursuit_id": o.pursuit_id, "value": value, "received_at": o.received_at})
    return out

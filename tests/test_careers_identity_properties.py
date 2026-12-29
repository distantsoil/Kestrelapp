"""Which careers page job is which, as properties over many invented pages (D-SRC-39724). Each job
has a true identity the matching never sees (its `validThrough` date); pages are shuffled, and
jobs are added, removed and renamed over the scans. Nothing touches the network."""

from __future__ import annotations

import random
from dataclasses import dataclass, replace

import pytest
from sqlalchemy import select

from kestrel.db.models import Opportunity, Source
from kestrel.ingest import jobposting as jp
from kestrel.ingest import runner
from kestrel.ingest.normalize import normalize_and_store
from tests.test_careers_identity import (  # noqa: F401  the fixture is used by every test
    _URL,
    _check,
    _job,
    _public_and_fast,
    _source,
)

# What a page puts in `identifier`, and the link it gives each job.
_IDENTS = ["number", "lettered", "company", "company with a digit", "none"]
_LINKS = ["own", "reused", "shared", "none"]


@dataclass(frozen=True)
class _Role:
    key: int  # the true identity
    title: str
    place: str
    text: str
    number: str
    slot: int = 0  # the address it has while the page reuses addresses


def _page(rng: random.Random, roles: list[_Role], ident: str, link: str, scan: int) -> list[dict]:
    letters = "abcdefghijklmnop"
    value = {"company": "Acme", "company with a digit": "Acme 7", "none": None}
    url = {"own": f"/jobs/{{key}}?utm_source=x{scan}&sid=s{scan}", "shared": "/apply",
           "none": None, "reused": "/openings/{slot}"}
    jobs = [
        _job(r.title, r.number if ident == "number" else f"role-{letters[r.key]}"
             if ident == "lettered" else value[ident],
             url[link] and url[link].format(key=r.key, slot=r.slot), r.place,
             description=f"<p>{r.text}</p>", validThrough=f"2999-01-{r.key:02d}")
        for r in roles]
    rng.shuffle(jobs)
    return jobs


@pytest.fixture
def stored(monkeypatch):
    """(true identity, row) for each job a scan stored, in order."""
    out: list[tuple[int, int]] = []

    async def _spy(session, raw, **kw):
        result = await normalize_and_store(session, raw, **kw)
        await session.flush()
        out.append((int(raw.raw["validThrough"][-2:]), result.opportunity.id))
        return result

    monkeypatch.setattr(runner, "normalize_and_store", _spy)
    return out


async def _written_by_the_base(sm, source_id: int, jobs: list[dict]) -> None:
    """The page stored as the released code stores it: each job under its identifier, else link."""
    async with sm() as s:
        source = await s.get(Source, source_id)
        for job in jobs:
            await normalize_and_store(s, jp.to_raw_posting(job, _URL), source=source)
            await s.flush()
        for row in (await s.execute(select(Opportunity))).scalars():
            row.raw = {k: row.raw[k] for k in ("validThrough", "identifier")}
        await s.commit()


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("link", _LINKS)
@pytest.mark.parametrize("ident", _IDENTS)
async def test_a_row_is_one_job_for_good(sm, stored, ident, link, seed):
    rng = random.Random(f"{ident}/{link}/{seed}")  # noqa: S311  repeatable test pages, no secret
    sid = await _source(sm)
    strong = ident in ("number", "lettered")
    # With nothing of its own to tell a job by, its title and place are what it is.
    facts = [(t, p, x) for t in ("Nurse", "Cook", "Driver") for p in ("Denver", "Boston")
             for x in ("Days on the ward.", "Nights on the ward.")] if strong else [
        (t, p, "Days on the ward.") for t in ("Nurse", "Cook", "Driver", "Welder", "Clerk", "Guard")
        for p in ("Denver", "Boston")]
    rng.shuffle(facts)
    # Every job differs in title, place or text; one number is on a job in two places.
    pool = [_Role(n, *f, number=f"R-{n}") for n, f in enumerate(facts, 1)]
    twin = next(r for r in pool[1:] if (r.title, r.text) == (pool[0].title, pool[0].text))
    pool = [pool[0], replace(twin, number=pool[0].number), *[r for r in pool[1:] if r != twin]]
    live = [replace(r, slot=n) for n, r in enumerate(pool[:5])]
    waiting = pool[5:]
    owner: dict[int, int] = {}  # row -> true identity
    rows_of: dict[int, set[int]] = {}
    if seed % 2:  # half of the databases were first written by the released code
        first = _page(rng, live, ident, link, 0)
        await _written_by_the_base(sm, sid, first)
        async with sm() as s:
            for row in (await s.execute(select(Opportunity))).scalars():
                # what the row shows now is the job a person acted on
                shown = [r.key for r in live if (r.title, r.text) == (row.title, row.description_md)
                         and (row.location_raw or "").startswith(r.place)]
                if shown:
                    owner[row.id] = shown[0]

    for scan in range(1, 4):
        renamed: set[int] = set()
        if scan > 1:
            gone = live.pop(rng.randrange(2, len(live)))
            live += [replace(waiting.pop(), slot=gone.slot), replace(waiting.pop(), slot=scan + 5)]
            n = rng.randrange(2, len(live) - 2)
            live[n] = replace(live[n], title=f"{live[n].title} {scan}")
            renamed = {live[n].key}
        states = []
        for again in range(2):  # the same jobs twice, in another order
            stored.clear()
            out, _ = await _check(sm, sid, *_page(rng, live, ident, link, 10 * scan + again))
            assert out.error is None and out.counts["fetched"] == len(live)
            assert len({row for _, row in stored}) == len(live)  # two jobs never write one row
            for key, row in stored:
                assert owner.setdefault(row, key) == key  # a row never becomes another job
                rows_of.setdefault(key, set()).add(row)
            states.append(await _state(sm))
        assert states[0] == states[1]  # an unchanged page changes nothing
        # A stored job does not come back as new, unless it was renamed on a page that gives
        # neither a number nor a link of its own: then it is a new row, from now on.
        came_back = {key for key, _ in stored if len(rows_of[key]) > 1}
        assert came_back <= (set() if strong or link == "own" else renamed)
        rows_of.update({key: {row} for key, row in stored})


async def _state(sm) -> list[tuple]:
    async with sm() as s:
        rows = (await s.execute(select(Opportunity).order_by(Opportunity.id))).scalars()
        return [(r.id, r.external_id, r.title, r.location_raw, r.description_md, r.version)
                for r in rows]

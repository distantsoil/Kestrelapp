"""Different jobs are never one group (SPEC.md 5.5, D-SRC-39691 to D-SRC-39696): the same title
at one employer in two known, different places is two jobs; a posting with no employer name is
not grouped by its title; nothing is grouped across tracks; and a group made before places were
compared comes apart when its postings are seen again, with everything the person did left on
its own posting. The other side is held too: copies of one job from several boards, the same
place written two ways, a remote job, several places and no place still group as before.
Invented employers and text; no network and no model."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from kestrel.db.base import utcnow_iso
from kestrel.db.models import Label, Opportunity, Pursuit, ScrapeRun, Source, Task
from kestrel.ingest.base import RawPosting
from kestrel.ingest.normalize import normalize_and_store
from kestrel.web.queries import listed_clause

ORG = "Harborlight Care Group"
TEXT = "Care for patients on a busy ward and keep clear records."


async def _source(session, *, kind="greenhouse", track="employment") -> Source:
    s = Source(track=track, kind=kind, name=f"{kind}-{track}", config={}, enabled=True)
    session.add(s)
    await session.flush()
    return s


def _raw(xid, place, *, title="Registered Nurse", org=ORG, text=TEXT, **more) -> RawPosting:
    return RawPosting(external_id=xid, url=f"https://jobs.example.test/{xid}", title=title,
                      org_name=org, location_raw=place, description_md=text, **more)


async def _store(session, source, *raws):
    return [await normalize_and_store(session, r, source=source) for r in raws]


async def _apply(session, opp) -> Pursuit:
    p = Pursuit(opportunity_id=opp.id, track=opp.track, status="applied",
                applied_at=utcnow_iso())
    session.add(p)
    await session.flush()
    return p


def _groups(results) -> list[str]:
    return [r.opportunity.dedup_group_id for r in results]


async def _listed(session) -> set[int]:
    return set((await session.execute(select(Opportunity.id).where(listed_clause()))).scalars())


# --- the reported cases -------------------------------------------------------------------


async def test_one_title_in_three_known_cities_is_three_listed_jobs(sm):
    async with sm() as session:
        gh = await _source(session)
        out = await _store(session, gh, _raw("n1", "Boston, MA"), _raw("n2", "Denver, CO"),
                           _raw("n3", "Austin, TX"))
        await session.flush()
        assert len(set(_groups(out))) == 3
        assert all(r.opportunity.is_canonical for r in out)
        assert await _listed(session) == {r.opportunity.id for r in out}


@pytest.mark.parametrize("first,second", [
    ("London, UK", "Manchester, UK"),  # two cities of one country outside the US
    ("Toronto, Canada", "Boston, MA"),  # two countries
    ("Portland, OR", "Portland, ME"),  # one city name in two states
])
async def test_known_different_places_elsewhere_are_two_jobs(sm, first, second):
    async with sm() as session:
        gh = await _source(session)
        out = await _store(session, gh, _raw("p1", first), _raw("p2", second))
        assert len(set(_groups(out))) == 2


async def test_a_posting_with_no_place_never_joins_two_cities_together(sm):
    async with sm() as session:
        gh, js = await _source(session), await _source(session, kind="jobspy")
        nowhere, = await _store(session, js, _raw("j0", None))
        boston, denver = await _store(session, gh, _raw("n1", "Boston, MA"),
                                      _raw("n2", "Denver, CO"))
        assert boston.opportunity.dedup_group_id == nowhere.opportunity.dedup_group_id
        assert denver.opportunity.dedup_group_id != boston.opportunity.dedup_group_id


async def test_applying_in_one_city_does_not_hide_the_job_in_another(sm):
    async with sm() as session:
        gh = await _source(session)
        boston, = await _store(session, gh, _raw("f1", "Boston, MA", title="Pharmacist"))
        await _apply(session, boston.opportunity)
        denver, = await _store(session, gh, _raw("f2", "Denver, CO", title="Pharmacist"))
        assert denver.suppressed is False
        assert denver.opportunity.archived_at is None
        assert denver.opportunity.stage_reason is None


async def test_postings_with_no_employer_name_are_not_one_job_by_their_title(sm):
    async with sm() as session:
        js = await _source(session, kind="jobspy")
        out = await _store(
            session, js,
            _raw("a1", None, title="Warehouse Lead", org=None, text="Run the night shift."),
            _raw("a2", None, title="Warehouse Lead", org=None, text="Plan the dock rota."),
            _raw("a3", None, title="Warehouse Lead", org=None, text=None),
            _raw("a4", None, title="Warehouse Lead", org=None, text=None),
        )
        assert len(set(_groups(out))) == 4


async def test_nothing_is_grouped_across_tracks(sm):
    async with sm() as session:
        emp = await _source(session, kind="jobspy")
        con = await _source(session, kind="rss", track="consulting")
        named = [(await _store(session, s, _raw(f"t-{s.track}", "Boston, MA")))[0]
                 for s in (emp, con)]
        nameless = [(await _store(session, s, _raw(f"u-{s.track}", None, org=None, text=None)))[0]
                    for s in (emp, con)]
        assert len(set(_groups(named))) == 2
        assert len(set(_groups(nameless))) == 2
        assert all(r.opportunity.is_canonical for r in named + nameless)


async def _old_group(session, source, *raws):
    """Postings as an earlier version stored them: one group, the first one listed."""
    opps = [r.opportunity for r in await _store(session, source, *raws)]
    for o in opps:
        o.dedup_group_id, o.is_canonical = "oldgroup00000000", o is opps[0]
    await session.flush()
    return opps


async def test_an_old_group_of_two_cities_comes_apart_and_loses_nothing(sm):
    async with sm() as session:
        gh = await _source(session)
        raws = [_raw("o1", "Boston, MA"), _raw("o2", "Denver, CO"), _raw("o3", "Austin, TX")]
        boston, denver, austin = await _old_group(session, gh, *raws)
        pursuit = await _apply(session, boston)
        pursuit.notes_md = "Spoke to the ward manager."
        # What the earlier version did to Denver on arrival, and what the person did to Austin.
        # A scan stores the hide, then the posting's embed task, then ends (D-SRC-39700).
        scan = ScrapeRun(source_id=gh.id)
        session.add(scan)
        await session.flush()
        denver.scrape_run_id = scan.id
        denver.archived_at, denver.archive_reason = utcnow_iso(), "applied"
        denver.stage_reason = f"Re-post of pursuit #{pursuit.id}"
        session.add(Task(type="embed", payload={"opportunity_id": denver.id}))
        await session.flush()
        scan.finished_at = utcnow_iso()
        austin.archived_at, austin.archive_reason = utcnow_iso(), "not_interested"
        session.add(Label(opportunity_id=austin.id, track="employment", verdict="skip", score=2.0))
        await session.flush()

        await _store(session, gh, *raws)  # the next scan sees all three again
        await session.flush()

        assert len({boston.dedup_group_id, denver.dedup_group_id, austin.dedup_group_id}) == 3
        assert boston.is_canonical and denver.is_canonical and austin.is_canonical
        # Denver was hidden by Kestrel as a re-post of a job it is not: shown again.
        assert (denver.archived_at, denver.archive_reason, denver.stage_reason) == (None,) * 3
        # What the person did stays where it was.
        assert austin.archived_at and austin.archive_reason == "not_interested"
        kept = (await session.execute(select(Pursuit))).scalars().one()
        assert (kept.opportunity_id, kept.status, kept.notes_md) == (
            boston.id, "applied", "Spoke to the ward manager.")
        label = (await session.execute(select(Label))).scalars().one()
        assert (label.opportunity_id, label.verdict) == (austin.id, "skip")
        assert len((await session.execute(select(Opportunity))).scalars().all()) == 3


async def test_an_old_group_across_tracks_or_of_nameless_postings_comes_apart(sm):
    async with sm() as session:
        emp = await _source(session, kind="jobspy")
        con = await _source(session, kind="rss", track="consulting")
        e_raw, c_raw = _raw("x1", "Boston, MA"), _raw("x2", "Boston, MA")
        e, = await _store(session, emp, e_raw)
        c, = await _store(session, con, c_raw)
        n_raws = [_raw("y1", None, title="Driver", org=None, text="Town routes."),
                  _raw("y2", None, title="Driver", org=None, text="Long haul.")]
        n1, n2 = await _old_group(session, emp, *n_raws)
        c.opportunity.dedup_group_id = e.opportunity.dedup_group_id
        c.opportunity.is_canonical = False
        await session.flush()

        await _store(session, con, c_raw)
        await _store(session, emp, *n_raws)
        await session.flush()

        assert c.opportunity.dedup_group_id != e.opportunity.dedup_group_id
        assert c.opportunity.is_canonical and e.opportunity.is_canonical
        assert n1.dedup_group_id != n2.dedup_group_id
        assert n1.is_canonical and n2.is_canonical


# --- what must not change -----------------------------------------------------------------


@pytest.mark.parametrize("places", [
    ("New York, NY", "NYC", None, "New York City, NY", "Brooklyn, NY"),  # one place, five ways
    ("Boston, MA", "Remote", "Remote - US", ""),  # a remote copy and an empty place
    ("Boston, MA; Denver, CO", "Denver, CO", "Boston, MA or Denver, CO", "Multiple locations"),
    ("London, UK", "Greater London, UK", "London Area, United Kingdom"),
])
async def test_copies_of_one_job_from_several_boards_stay_one_listed_job(sm, places):
    async with sm() as session:
        kinds = ("jobspy", "greenhouse", "lever", "adzuna", "usajobs")
        out = []
        for kind, place in zip(kinds, places, strict=False):
            source = await _source(session, kind=kind)
            out += await _store(session, source, _raw(f"c-{kind}", place))
        await session.flush()
        assert len(set(_groups(out))) == 1
        listed = [r.opportunity for r in out if r.opportunity.is_canonical]
        assert len(listed) == 1
        assert (await session.get(Source, listed[0].source_id)).kind in ("greenhouse", "lever")
        assert await _listed(session) == {listed[0].id}


async def test_a_remote_job_based_in_two_cities_is_one_job(sm):
    async with sm() as session:
        gh, lv = await _source(session), await _source(session, kind="lever")
        a, = await _store(session, gh, _raw("r1", "Boston, MA", is_remote=True))
        b, = await _store(session, lv, _raw("r2", "Denver, CO", is_remote=True))
        assert a.opportunity.dedup_group_id == b.opportunity.dedup_group_id


async def test_nameless_copies_with_the_same_title_and_text_stay_one_job(sm):
    async with sm() as session:
        js, az = await _source(session, kind="jobspy"), await _source(session, kind="adzuna")
        a, = await _store(session, js, _raw("m1", None, org=None))
        b, = await _store(session, az, _raw("m2", None, org=None))
        assert a.opportunity.dedup_group_id == b.opportunity.dedup_group_id


@pytest.mark.parametrize("place", ["Boston, MA", None, "Boston"])
async def test_a_repost_in_the_same_or_no_place_is_still_hidden(sm, place):
    async with sm() as session:
        gh, js = await _source(session), await _source(session, kind="jobspy")
        first, = await _store(session, gh, _raw("h1", "Boston, MA", title="Pharmacist"))
        pursuit = await _apply(session, first.opportunity)
        again, = await _store(session, js, _raw("h2", place, title="Pharmacist"))
        assert again.suppressed is True
        assert again.opportunity.archive_reason == "applied"
        assert again.opportunity.stage_reason == f"Re-post of pursuit #{pursuit.id}"


async def test_seeing_a_true_group_again_changes_nothing(sm):
    async with sm() as session:
        gh, js = await _source(session), await _source(session, kind="jobspy")
        raws = [(gh, _raw("k1", "Boston, MA")), (js, _raw("k2", "Boston")), (js, _raw("k3", None))]
        first = [(await _store(session, s, r))[0] for s, r in raws]
        pursuit = await _apply(session, first[0].opportunity)
        hidden = first[2].opportunity
        hidden.archived_at, hidden.archive_reason = utcnow_iso(), "applied"
        hidden.stage_reason = f"Re-post of pursuit #{pursuit.id}"
        before = [(o.dedup_group_id, o.is_canonical, o.archive_reason)
                  for o in (r.opportunity for r in first)]
        await session.flush()
        again = [(await _store(session, s, r))[0] for s, r in raws]
        await session.flush()
        assert [r.action for r in again] == ["reseen_unchanged"] * 3
        assert [(o.dedup_group_id, o.is_canonical, o.archive_reason)
                for o in (r.opportunity for r in again)] == before
        assert len({g for g, _c, _a in before}) == 1

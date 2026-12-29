"""A group an earlier version made wrongly is repaired whole, in one step (SPEC.md 5.5 "Old
groups", D-SRC-39698 to D-SRC-39702). The databases here are written by that version's own
grouping code (tests/normalize_at_c62b81c7.py) the way a scan stores postings: a scan record, the
posting, its embed task, a commit. Then the postings are seen again in every order of a small
group and in many random orders of a larger one. Held for each order: the same groups, one town's
copies in one group, a second scan that changes nothing, and nothing a person did moved or lost.
Invented employers and text; no network and no model."""

from __future__ import annotations

import asyncio
import itertools
import random

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.base import Base, utcnow_iso
from kestrel.db.engine import forget_engine, make_async_engine, reset_engine
from kestrel.db.models import Label, Opportunity, Pursuit, ScrapeRun, Source, Task
from kestrel.ingest import normalize as now
from kestrel.ingest.base import RawPosting
from kestrel.web.queries import listed_clause
from tests import normalize_at_c62b81c7 as before

TEXT = "Care for patients on a busy ward and keep clear records."
BOARDS = ("greenhouse", "lever", "jobspy", "adzuna", "usajobs", "workable")
# What a re-seen posting may change on its own row: the group, which copy is listed, and the
# sighting counters. Everything else must stay.
MOVES = {"dedup_group_id", "is_canonical", "last_seen_at", "seen_count", "ghost_score"}
HIDE = {"archived_at", "archive_reason", "stage_reason"}


async def _source(session, kind="greenhouse", track="employment") -> Source:
    s = Source(track=track, kind=kind, name=f"{kind}-{track}", config={}, enabled=True)
    session.add(s)
    await session.flush()
    return s


def _raw(xid, place, *, title="Registered Nurse", org="Harborlight Care Group", text=TEXT):
    return RawPosting(external_id=xid, url=f"https://jobs.example.test/{xid}", title=title,
                      org_name=org, location_raw=place, description_md=text)


async def _scan(session, items, code=now) -> list[Opportunity]:
    """One scan of (source, posting) pairs, stored as kestrel.ingest.runner stores them: the scan
    record, each posting with its embed task in a commit of its own, then the scan's end."""
    runs: dict[int, ScrapeRun] = {}
    out = []
    for source, raw in items:
        if source.id not in runs:
            runs[source.id] = ScrapeRun(source_id=source.id)
            session.add(runs[source.id])
            await session.flush()
        res = await code.normalize_and_store(session, raw, source=source,
                                             scrape_run=runs[source.id])
        if res.enqueue_embed:
            session.add(Task(type="embed", payload={"opportunity_id": res.opportunity.id}))
        await session.commit()
        out.append(res.opportunity)
    for run in runs.values():
        run.finished_at, run.status = utcnow_iso(), "ok"
    await session.commit()
    return out


async def _apply(session, opp) -> Pursuit:
    p = Pursuit(opportunity_id=opp.id, track=opp.track, status="applied",
                applied_at=utcnow_iso(), notes_md=f"Spoke to the manager about role {opp.id}.")
    session.add(p)
    await session.commit()
    return p


async def _everything(session, shown=()) -> dict:
    """Every row of every table, except what a re-seen posting may change, the scans and tasks
    the test's own re-scans add, and the hide of the postings named in `shown`."""
    await session.commit()
    out = {}
    for table in Base.metadata.sorted_tables:
        if table.name == "scrape_run":
            continue
        rows = (await session.execute(select(table).order_by(*table.primary_key.columns))).all()
        for row in rows:
            data = dict(row._mapping)
            if table.name == "opportunity":
                drop = MOVES | (HIDE if data["id"] in shown else set())
                data = {k: v for k, v in data.items() if k not in drop}
            out[(table.name, *(data[c.name] for c in table.primary_key.columns))] = data
    return out


def _parts(opps) -> set[frozenset[int]]:
    groups: dict[str, set[int]] = {}
    for i, o in enumerate(opps):
        groups.setdefault(o.dedup_group_id, set()).add(i)
    return {frozenset(g) for g in groups.values()}


async def _listed(session) -> set[int]:
    return set((await session.execute(select(Opportunity.id).where(listed_clause()))).scalars())


# --- blocker 1: Kestrel's own re-post hide, whichever posting is seen first ----------------


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["applied_first", "hidden_first"])
async def test_a_job_hidden_as_a_repost_of_another_citys_application_is_shown(sm, order):
    async with sm() as session:
        gh = await _source(session)
        items = [(gh, _raw("f1", "Boston, MA", title="Pharmacist")),
                 (gh, _raw("f2", "Denver, CO", title="Pharmacist"))]
        boston, = await _scan(session, items[:1], before)
        pursuit = await _apply(session, boston)
        denver, = await _scan(session, items[1:], before)
        assert denver.archived_at and denver.stage_reason == f"Re-post of pursuit #{pursuit.id}"
        kept = await _everything(session, shown={denver.id})
        for _ in range(3):
            await _scan(session, [items[i] for i in order])
        assert boston.dedup_group_id != denver.dedup_group_id
        assert (denver.archived_at, denver.archive_reason, denver.stage_reason) == (None,) * 3
        assert await _listed(session) == {boston.id, denver.id}
        assert await _everything(session, shown={denver.id}) == kept


async def test_a_repost_whose_application_is_in_its_own_part_stays_hidden(sm):
    async with sm() as session:
        gh, js = await _source(session), await _source(session, "jobspy")
        items = [(gh, _raw("k1", "Boston, MA", title="Pharmacist")),
                 (js, _raw("k2", "Boston, MA", title="Pharmacist")),
                 (gh, _raw("k3", "Denver, CO", title="Pharmacist"))]
        boston, = await _scan(session, items[:1], before)
        await _apply(session, boston)
        copy, denver = await _scan(session, items[1:], before)
        assert copy.archived_at and denver.archived_at
        kept = await _everything(session, shown={denver.id})
        await _scan(session, items)
        assert _parts([boston, copy, denver]) == {frozenset({0, 1}), frozenset({2})}
        assert denver.archived_at is None
        assert await _everything(session, shown={denver.id}) == kept  # the copy's hide included


async def test_a_hide_that_is_not_plainly_kestrels_own_is_never_undone(sm):
    """Stored without a scan and an embed task (pasted by hand, a restored database), a hide as
    a re-post cannot be told from one the person made: it stays (D-SRC-39700)."""
    async with sm() as session:
        gh = await _source(session)
        rb, rd = _raw("u1", "Boston, MA", title="Pharmacist"), _raw("u2", "Denver, CO",
                                                                    title="Pharmacist")
        boston = (await before.normalize_and_store(session, rb, source=gh)).opportunity
        await _apply(session, boston)
        denver = (await before.normalize_and_store(session, rd, source=gh)).opportunity
        await session.commit()
        kept = await _everything(session)
        for raw in (rd, rb, rd, rb):
            await now.normalize_and_store(session, raw, source=gh)
            await session.commit()
        assert boston.dedup_group_id != denver.dedup_group_id
        assert denver.archived_at and denver.archive_reason == "applied"
        assert await _everything(session) == kept


# --- blocker 2: one town's copies end in one group, in every order -------------------------


def _small_group(sources):
    gh, lv, js = sources[:3]
    return [(gh, _raw("b1", "Boston, MA")), (gh, _raw("b2", "Denver, CO")),
            (js, _raw("b3", "Boston, MA")), (lv, _raw("b4", None))]


@pytest.mark.parametrize("size", [3, 4])
@pytest.mark.timeout(240)  # near 60 s on GitHub's Windows computer (D-TEST-40495)
async def test_a_small_old_group_ends_the_same_in_every_order(sm, size):
    want = {3: {frozenset({0, 2}), frozenset({1})}, 4: {frozenset({0, 2, 3}), frozenset({1})}}
    seen = set()
    async with sm() as session:
        sources = [await _source(session, kind) for kind in BOARDS[:3]]
        for n, order in enumerate(itertools.permutations(range(size))):
            items = [(s, _raw(f"{r.external_id}-{n}", r.location_raw, org=f"Harborlight {n}"))
                     for s, r in _small_group(sources)[:size]]
            opps = await _scan(session, items, before)
            assert len(_parts(opps)) == 1  # the earlier version: one job
            kept = await _everything(session)
            await _scan(session, [items[i] for i in order])
            first = _parts(opps), tuple(o.is_canonical for o in opps)
            await _scan(session, [items[i] for i in reversed(order)])
            assert (_parts(opps), tuple(o.is_canonical for o in opps)) == first  # scan 2: no change
            assert await _everything(session) == kept
            seen.add((frozenset(first[0]), first[1]))
            assert first[0] == want[size], order
    assert len(seen) == 1  # the same parts and the same listed copies in every order


@pytest.mark.parametrize("some", [False, True], ids=["all_seen_again", "some_seen_again"])
@pytest.mark.timeout(240)  # near 60 s on GitHub's Windows computer (D-TEST-40495)
async def test_a_larger_old_group_ends_the_same_in_many_random_orders(sm, some):
    results = set()
    async with sm() as session:
        sources = [await _source(session, kind) for kind in BOARDS]
        for trial in range(16):
            rng = random.Random(trial)  # noqa: S311 (a seeded test, not a secret)
            size = rng.choice((10, 11, 12))
            org = f"Harborlight Care {trial}"
            places = (["Boston, MA", "Denver, CO"] * 6)[:size]
            if size > 10:
                places[10] = None  # a copy with no place sits with the first town
            items = [(sources[i % 6], _raw(f"t{trial}-{i}", place, org=org))
                     for i, place in enumerate(places)]
            # One town's first copy is applied for and one copy is hidden by the person before
            # the other postings arrive, so the earlier version hides the rest as re-posts.
            head = await _scan(session, items[:2], before)
            await _apply(session, head[0])
            head[1].archived_at, head[1].archive_reason = utcnow_iso(), "not_interested"
            session.add(Label(opportunity_id=head[1].id, track="employment", verdict="skip",
                              score=2.0))
            await session.commit()
            opps = head + await _scan(session, items[2:], before)
            assert len(_parts(opps)) == 1
            denver = {o.id for o in opps[2:] if o.location_raw == "Denver, CO"}
            kept = await _everything(session, shown=denver)
            states = []
            for _scan_number in range(3):
                order = list(range(size))
                rng.shuffle(order)
                if some:
                    order = order[: rng.randint(1, size - 1)]
                await _scan(session, [items[i] for i in order])
                states.append((_parts(opps), tuple(o.is_canonical for o in opps),
                               tuple(bool(o.archived_at) for o in opps)))
            assert states[0] == states[1] == states[2], trial  # the first scan settles it
            parts, listed, hidden = states[0]
            towns = {frozenset(i for i, p in enumerate(places) if p != "Denver, CO"),
                     frozenset(i for i, p in enumerate(places) if p == "Denver, CO")}
            assert parts == towns, trial
            assert sum(listed) == 2, trial
            # Denver's re-post hides are undone; Boston's (their application is with them) and
            # the person's own hide of the first Denver copy stay.
            assert [h for o, h in zip(opps, hidden, strict=True) if o.id in denver] == (
                [False] * len(denver)), trial
            assert await _everything(session, shown=denver) == kept, trial
            results.add((size, frozenset(parts), listed, hidden))
    assert len(results) == 3  # one result for each size, whatever the order


async def test_old_groups_across_tracks_and_of_nameless_postings_are_repaired_whole(sm):
    async with sm() as session:
        emp = await _source(session, "jobspy")
        con = await _source(session, "rss", track="consulting")
        tracks = [(emp, _raw("x1", "Boston, MA")), (con, _raw("x2", "Boston, MA")),
                  (emp, _raw("x3", "Boston, MA"))]
        nameless = [(emp, _raw("y1", None, title="Driver", org=None, text="Town routes.")),
                    (emp, _raw("y2", None, title="Driver", org=None, text="Long haul.")),
                    (emp, _raw("y3", None, title="Driver", org=None, text="Town routes."))]
        a = await _scan(session, tracks, before)
        b = await _scan(session, nameless, before)
        assert len(_parts(a)) == 1 and len(_parts(b)) == 1
        kept = await _everything(session)
        await _scan(session, [tracks[2], nameless[1]])  # one posting of each group is seen
        assert _parts(a) == {frozenset({0, 2}), frozenset({1})}
        assert _parts(b) == {frozenset({0, 2}), frozenset({1})}
        assert sum(o.is_canonical for o in a + b) == 4
        assert await _everything(session) == kept


# --- blocker 3: a person's hide, made through the real routes ------------------------------


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_repost_the_person_showed_and_hid_again_as_applied_stays_hidden():
    async def prepare():
        await reset_engine()
        migrate.run_migrations()

    asyncio.run(prepare())
    forget_engine()

    def run(fn):
        async def go():
            engine = make_async_engine(paths.db_path())
            try:
                async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                    return await fn(s)
            finally:
                await engine.dispose()

        out = asyncio.run(go())
        forget_engine()
        return out

    raws = [_raw("g1", "Boston, MA", title="Pharmacist"),
            _raw("g2", "Denver, CO", title="Pharmacist")]

    async def old_database(s):
        gh = await _source(s)
        boston, = await _scan(s, [(gh, raws[0])], before)
        await _apply(s, boston)
        denver, = await _scan(s, [(gh, raws[1])], before)
        assert denver.archive_reason == "applied" and denver.stage == "new"
        return gh.id, boston.id, denver.id

    source_id, boston_id, denver_id = run(old_database)

    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False)) as client:
        assert client.post(f"/opportunities/{denver_id}/role/put-back").status_code == 200

    async def hide_by_hand(s):
        denver = await s.get(Opportunity, denver_id)
        assert denver.archived_at is None
        denver.archived_at, denver.archive_reason = utcnow_iso(), "applied"
        await s.commit()

    run(hide_by_hand)

    async def scan_again(s):
        gh = await s.get(Source, source_id)
        denver = await s.get(Opportunity, denver_id)
        # The person's own hide landed, and it looks like the one Kestrel made on arrival.
        assert denver.archived_at and denver.archive_reason == "applied"
        assert denver.stage == "new" and denver.stage_reason.startswith("Re-post of pursuit")
        kept = await _everything(s)
        for order in ((1, 0), (0, 1)):
            await _scan(s, [(gh, raws[i]) for i in order])
        boston = await s.get(Opportunity, boston_id)
        assert boston.dedup_group_id != denver.dedup_group_id  # the group is still repaired
        assert denver.archived_at and denver.archive_reason == "applied"
        assert await _everything(s) == kept

    run(scan_again)


# --- a lower-case state is a state ----------------------------------------------------------


@pytest.mark.parametrize("places,groups", [
    (("Boston, MA", "boston, ma"), 1),
    (("portland, me", "portland, or"), 2),
    (("Portland, ME", "portland, me"), 1),
    (("Berlin, Germany", "berlin, de"), 1),  # "de" is Germany: the table has no Berlin, DE
])
async def test_a_lower_case_place_is_read_like_the_same_place_in_capitals(sm, places, groups):
    async with sm() as session:
        gh, js = await _source(session), await _source(session, "jobspy")
        opps = await _scan(session, [(gh, _raw("l1", places[0])), (js, _raw("l2", places[1]))])
        assert len(_parts(opps)) == groups

"""Which job on a careers page is which (D-SRC-39721): a page whose `identifier` holds the company
keeps every job, and a job stored before keeps its row from one check to the next. Every page is
invented and served by respx; nothing touches the network."""

from __future__ import annotations

import json

import pytest
import respx
from httpx import Response
from sqlalchemy import select

from kestrel.config import get_settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Label, Opportunity, Pursuit, Source
from kestrel.ingest import jobposting as jp
from kestrel.ingest.adapters import careers_page as cp
from kestrel.ingest.adapters.careers_page import CareersPageAdapter
from kestrel.ingest.http import HttpClient
from kestrel.ingest.normalize import normalize_and_store
from kestrel.ingest.runner import run_source

_HOST = "https://careers.example.org"
_URL = f"{_HOST}/jobs"


@pytest.fixture(autouse=True)
def _public_and_fast(monkeypatch):
    from kestrel.ingest import http as ingest_http

    async def _resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(ingest_http, "_resolve", _resolve)
    monkeypatch.setattr(cp, "_RATE", 0)


def _job(title: str, ident: object = "Acme", url: str | None = "own", place: str = "Denver",
         **over) -> dict:
    job = {
        "@type": "JobPosting", "title": title, "description": f"<p>{title} work in {place}.</p>",
        "hiringOrganization": {"name": "Acme"},
        "jobLocation": {"address": {"addressLocality": place, "addressCountry": "US"}},
    }
    if ident is not None:
        job["identifier"] = {"@type": "PropertyValue", "name": "Acme", "value": ident}
    if url == "own":
        job["url"] = f"/jobs/{title.lower().replace(' ', '-')}-{place.lower()}"
    elif url:
        job["url"] = url
    return {**job, **over}


def _html(*jobs: dict) -> str:
    return f'<script type="application/ld+json">{json.dumps(list(jobs))}</script>'


def _http() -> HttpClient:
    return HttpClient(
        user_agent=get_settings().ingest.user_agent, respect_robots=False, max_attempts=1
    )


async def _read(*jobs: dict):
    async with _http() as client:
        return await CareersPageAdapter().read_html(_html(*jobs), {"url": _URL}, client)


async def _source(sm) -> int:
    async with sm() as s:
        src = Source(track="employment", kind="careers_page", name="Acme", enabled=True,
                     config={"url": _URL}, cadence_hours=24)
        s.add(src)
        await s.commit()
        return src.id


async def _check(sm, source_id: int, *jobs: dict):
    """One check of the page as it is now; the stored rows afterwards, oldest first."""
    with respx.mock:
        respx.get(_URL).mock(return_value=Response(200, text=_html(*jobs)))
        async with _http() as http:
            out = await run_source(sm, source_id, http=http)
    async with sm() as s:
        rows = (await s.execute(select(Opportunity).order_by(Opportunity.id))).scalars().all()
    return out, rows


# --------------------------------------------------------------------------- one page
async def test_an_identifier_that_names_the_company_keeps_every_job():
    got = await _read(_job("Welder"), _job("Driver"), _job("Cook"))
    assert [p.title for p in got] == ["Welder", "Driver", "Cook"]
    assert [p.external_id for p in got] == [
        f"{_URL}/welder-denver", f"{_URL}/driver-denver", f"{_URL}/cook-denver"]


@pytest.mark.parametrize("url", [None, _URL, f"{_HOST}/apply"])
@pytest.mark.parametrize("ident", ["Acme", None])
async def test_jobs_that_share_one_link_or_have_none_are_all_kept(url, ident):
    got = await _read(_job("Nurse", ident, url), _job("Nurse", ident, url, "Boston"),
                      _job("Cook", ident, url))
    assert [(p.title, p.location_raw) for p in got] == [
        ("Nurse", "Denver, US"), ("Nurse", "Boston, US"), ("Cook", "Denver, US")]
    assert len({p.external_id for p in got}) == 3


async def test_an_identifier_of_its_own_is_still_the_id_and_a_repeated_job_is_one():
    got = await _read(_job("Welder", "R-1"), _job("Driver", 2), _job("Welder", "R-1"))
    assert [p.external_id for p in got] == ["R-1", "2"]


async def test_two_texts_under_one_link_title_and_place_are_two_jobs():
    got = await _read(_job("Nurse", None, None, description="<p>Days.</p>"),
                      _job("Nurse", None, None, description="<p>Nights.</p>"))
    assert len(got) == 2 and len({p.external_id for p in got}) == 2


async def test_a_job_kestrel_cannot_read_is_counted_and_the_rest_are_kept():
    odd = _job("Odd", "R-2", baseSalary={"value": {"value": 10**400, "unitText": "YEAR"}})
    empty = _job("No text", "R-3", None, description="")
    got = await _read(_job("Welder", "R-1"), odd, empty)
    assert [p.title for p in got] == ["Welder"]
    assert got.partial_error is not None and "2 jobs" in got.partial_error


# --------------------------------------------------------------------- check after check
async def test_a_job_stored_under_the_company_name_keeps_its_row(sm):
    sid = await _source(sm)
    _, rows = await _check(sm, sid, _job("Welder"))
    assert [(r.title, r.external_id) for r in rows] == [("Welder", "Acme")]  # an old row's id
    out, rows = await _check(sm, sid, _job("Driver"), _job("Welder"))
    assert [r.title for r in rows] == ["Welder", "Driver"] and out.counts["new"] == 1
    # Welder is gone; the page's one job must not take its row
    out, rows = await _check(sm, sid, _job("Driver"))
    assert [r.title for r in rows] == ["Welder", "Driver"] and out.counts["new"] == 0
    out, rows = await _check(sm, sid, _job("Cook"))
    assert [r.title for r in rows] == ["Welder", "Driver", "Cook"] and out.counts["new"] == 1
    out, rows = await _check(sm, sid, _job("Cook"), _job("Welder"), _job("Driver"))
    assert len(rows) == 3 and out.counts["new"] == 0


async def test_without_links_a_job_still_keeps_its_row(sm):
    sid = await _source(sm)
    await _check(sm, sid, _job("Welder", url=None))
    out, rows = await _check(sm, sid, _job("Cook", url=None), _job("Welder", url=None))
    assert [r.title for r in rows] == ["Welder", "Cook"] and out.counts["new"] == 1
    out, rows = await _check(sm, sid, _job("Cook", url=None))
    assert [r.title for r in rows] == ["Welder", "Cook"] and out.counts["new"] == 0


async def test_two_jobs_with_one_title_never_share_a_row(sm):
    sid = await _source(sm)
    one = _job("Nurse", url="/jobs/1", description="<p>Days on ward one.</p>")
    two = _job("Nurse", url="/jobs/2", description="<p>Nights on ward two.</p>")
    await _check(sm, sid, one)
    out, rows = await _check(sm, sid, two, one)
    assert [r.url for r in rows] == [f"{_URL}/1", f"{_URL}/2"] and out.counts["new"] == 1
    out, rows = await _check(sm, sid, two)
    assert len(rows) == 2 and out.counts["new"] == 0


async def test_a_real_job_number_survives_a_new_link_or_a_new_title(sm):
    """The case that must not change: a job number of its own still finds its row."""
    sid = await _source(sm)
    await _check(sm, sid, _job("Welder", "R-1"), _job("Driver", "R-2"))
    out, rows = await _check(sm, sid, _job("Welder", "R-1", "/openings/welder"),
                             _job("Senior Driver", "R-2", "/jobs/driver-denver"))
    assert out.counts["new"] == 0 and len(rows) == 2
    assert rows[1].title == "Senior Driver" and rows[1].external_id == "R-2"
    # a link made from the title changes with it; the job number still finds the row
    out, rows = await _check(sm, sid, _job("Welder", "R-1"), _job("Lead Driver", "R-2"))
    assert out.counts["new"] == 0 and rows[1].title == "Lead Driver"


# ------------------------------------------------- the decision table, a row at a time (review r1)
def _nurse(ident, url, text="Days on ward one.", place="Denver", **over):
    return _job("Nurse", ident, url, place, description=f"<p>{text}</p>", **over)


def _shown(rows) -> list[tuple]:
    return [(r.title, r.description_md) for r in rows]


@pytest.fixture(params=["this release", "the release before"])
def scan(request, sm):
    """`_check`, with the first page also stored the way the released code stored it."""
    first = {"todo": request.param == "the release before"}

    async def _scan(sid: int, *jobs: dict):
        if first.pop("todo", False):
            async with sm() as s:
                source = await s.get(Source, sid)
                for job in jobs:
                    await normalize_and_store(s, jp.to_raw_posting(job, _URL), source=source)
                    await s.flush()
                for row in (await s.execute(select(Opportunity))).scalars():
                    row.raw = {k: row.raw[k] for k in ("validThrough", "identifier")}
                await s.commit()
        return await _check(sm, sid, *jobs)

    return _scan


async def test_a_job_never_takes_the_row_of_another_number_on_a_shared_link(sm, scan):
    sid = await _source(sm)
    welder, driver = _job("Welder", "R-1", "/apply"), _job("Driver", "R-2", "/apply")
    await scan(sid, welder, driver)
    out, rows = await scan(sid, driver)
    assert [r.title for r in rows] == ["Welder", "Driver"] and out.counts["new"] == 0
    assert [r.version for r in rows] == [1, 1]


@pytest.mark.parametrize("next_page", ["swapped", "first closed"])
async def test_two_numbers_with_one_title_and_place_keep_their_rows(sm, scan, next_page):
    sid = await _source(sm)
    one, two = _nurse("R-1", None), _nurse("R-2", None, "Nights on ward two.")
    _, before = await scan(sid, one, two)
    out, rows = await scan(sid, *([two, one] if next_page == "swapped" else [two]))
    assert _shown(rows) == _shown(before) and [r.version for r in rows] == [1, 1]
    assert out.counts["new"] == 0


async def test_a_new_number_on_a_reused_link_is_a_new_job(sm, scan):
    sid = await _source(sm)
    await scan(sid, _job("Welder", "R-1", "/jobs/current"))
    _, rows = await scan(sid, _job("Cook", "R-7", "/jobs/current"))
    assert [r.title for r in rows] == ["Welder", "Cook"]
    # even with the title, place and text of the job before it
    _, rows = await scan(sid, _job("Cook", "R-9", "/jobs/current"))
    assert [r.title for r in rows] == ["Welder", "Cook", "Cook"]


@pytest.mark.parametrize("ident", [None, "Acme"])
async def test_two_texts_under_one_link_title_and_place_keep_their_rows(sm, ident):
    sid = await _source(sm)
    jobs = [_nurse(ident, None), _nurse(ident, None, "Nights on ward two.")]
    _, before = await _check(sm, sid, *jobs)
    for page in (jobs, jobs[::-1], jobs, jobs[1:]):
        out, rows = await _check(sm, sid, *page)
        assert _shown(rows) == _shown(before) and [r.version for r in rows] == [1, 1]
        assert out.counts["new"] == 0


async def test_one_repeated_number_does_not_stop_the_others_from_matching(sm, scan):
    sid = await _source(sm)
    both = [_nurse("R-1", None), _nurse("R-1", None, place="Boston")]
    await scan(sid, *both, _job("Driver", "R-2"))
    _, before = await _check(sm, sid, *both, _job("Driver", "R-2"))
    out, rows = await _check(sm, sid, *both, _job("Lead Driver", "R-2"))
    assert out.counts["new"] == 0 and len(rows) == len(before) == 3
    assert "Lead Driver" in [r.title for r in rows]


@pytest.mark.parametrize("query", ["sid={}", "utm_source=a{}&utm_campaign=b{}", "gclid={}"])
async def test_a_changing_tracking_parameter_does_not_make_a_new_job(sm, scan, query):
    sid = await _source(sm)

    def page(n):
        q = query.replace("{}", str(n))
        return [_job("Welder", "Acme", f"/jobs/1?{q}"), _job("Driver", "Acme", f"/jobs/2?{q}")]

    _, before = await scan(sid, *page(0))
    assert len(before) == 2
    for n in (1, 2):
        out, rows = await scan(sid, *page(n))
        assert len(rows) == 2 and out.counts["new"] == 0
        assert _shown(rows) == _shown(before)


async def test_a_parameter_that_may_be_the_job_is_kept_in_the_link(sm):
    sid = await _source(sm)
    one, two = (_nurse("Acme", f"/view?ref={n}&utm_source=x") for n in (1, 2))
    out, rows = await _check(sm, sid, one, two)
    assert len(rows) == 2 and out.counts["new"] == 2
    _, rows = await _check(sm, sid, two)
    assert len(rows) == 2


@pytest.mark.parametrize("ident", ["Acme", "4521", None])
async def test_two_links_with_the_same_words_are_two_jobs(sm, ident):
    sid = await _source(sm)
    jobs = [_nurse(ident, "/jobs/1"), _nurse(ident, "/jobs/2")]
    out, rows = await _check(sm, sid, *jobs)
    assert out.counts["fetched"] == 2 and len(rows) == 2 and out.status == "ok"
    out, rows = await _check(sm, sid, *jobs[::-1])
    assert len(rows) == 2 and out.counts["new"] == 0


async def test_jobs_nothing_tells_apart_are_one_and_the_other_is_counted():
    got = await _read(_nurse("Acme", None), _nurse("Acme", None), _job("Cook", "Acme", None))
    assert len(got) == 2
    assert got.partial_error == (
        "careers.example.org listed 1 job Kestrel could not tell apart from another on the page. "
        "It was left out, and the rest were kept.")


async def test_a_replacement_with_a_company_identifier_and_one_link_is_a_new_job(sm, scan):
    """The next job at a link every job shares: nothing says it is the job before it."""
    sid = await _source(sm)
    for ident in ("Acme", None):
        await scan(sid, _job("Welder", ident, "/apply"))
        out, rows = await scan(sid, _job("Driver", ident, "/apply"))
        assert [r.title for r in rows] == ["Welder", "Driver"]


async def test_a_link_of_its_own_keeps_a_job_through_a_new_title(sm):
    sid = await _source(sm)
    await _check(sm, sid, _job("Welder", "Acme", "/jobs/1"), _job("Driver", "Acme", "/jobs/2"))
    out, rows = await _check(sm, sid, _job("Lead Welder", "Acme", "/jobs/1"),
                             _job("Driver", "Acme", "/jobs/2"))
    assert out.counts["new"] == 0 and [r.title for r in rows] == ["Lead Welder", "Driver"]


async def test_a_job_whose_text_differs_only_in_a_link_keeps_its_row(sm):
    sid = await _source(sm)
    jobs = [_nurse(None, None, f"Apply at https://apply.example.org/{n}") for n in (1, 2)]
    await _check(sm, sid, *jobs)
    out, rows = await _check(sm, sid, *jobs[::-1])
    assert len(rows) == 2 and out.counts["new"] == 0


async def test_one_text_that_cannot_be_converted_costs_only_its_own_job(sm):
    sid = await _source(sm)
    deep = _nurse("R-2", None, "<div>" * 3000 + "deep" + "</div>" * 3000)
    for _ in range(2):
        _, rows = await _check(sm, sid, _job("Welder", "R-1"), deep)
        assert "Welder" in [r.title for r in rows]


async def test_a_role_from_an_earlier_release_keeps_its_row_beside_its_look_alike(sm, scan):
    """Two links with one title, place and text: the row stored under the company is the first."""
    sid = await _source(sm)
    jobs = [_nurse("Acme", "/jobs/1"), _nurse("Acme", "/jobs/2")]
    for page in (jobs, jobs[::-1]):
        _, rows = await scan(sid, *page)
        assert [r.url for r in rows] == [f"{_URL}/1", f"{_URL}/2"]


# ------------------------------------------------ what makes it the same job (the redesign, r2)
@pytest.fixture(params=["untouched", "applied", "hidden", "rated"])
def acted(request, sm):
    """What a person did to the first stored role before the page changed."""

    async def _act() -> None:
        async with sm() as s:
            row = (await s.execute(select(Opportunity).order_by(Opportunity.id))).scalars().first()
            extra = {
                "untouched": [],
                "applied": [Pursuit(opportunity_id=row.id, track="employment", status="applied")],
                "hidden": [],
                "rated": [Label(opportunity_id=row.id, track="employment", verdict="strong")],
            }[request.param]
            s.add_all(extra)
            row.archived_at = utcnow_iso() if request.param == "hidden" else None
            await s.commit()

    return _act


def _text(text: str) -> dict:
    return {"description": f"<p>{text}</p>"}


_ONE, _TWO = "/openings/1", "/openings/2"
_LONG = "We build and repair steel frames for bridges. " + " ".join(f"Duty{n}." for n in range(40))


@pytest.mark.parametrize(("before", "after"), [
    pytest.param(("weld-lead", "drive-east"), "cook-nights", id="lettered ids"),
    pytest.param(("Shop", "Fleet"), "Kitchen", id="departments"),
    pytest.param(("D1", "D2"), "D3", id="department codes"),
    pytest.param(("D1", "D2"), "D1", id="the same department code"),
    pytest.param(("R-1", "R-2"), None, id="a number, then none"),
    pytest.param((None, "R-2"), "R-3", id="none, then a number"),
    pytest.param((None, None), None, id="no identifiers"),
    pytest.param(("Acme", "Acme"), "Acme", id="the company"),
])
async def test_a_reused_link_never_moves_a_role(sm, scan, acted, before, after):
    sid = await _source(sm)
    driver = _job("Driver", before[1], _TWO)
    _, rows = await scan(sid, _job("Welder", before[0], _ONE), driver)
    kept = (rows[0].title, rows[0].description_md)
    await acted()
    _, rows = await _check(sm, sid, _job("Cook", after, _ONE), driver)
    assert (rows[0].title, rows[0].description_md) == kept
    assert sorted(r.title for r in rows) == ["Cook", "Driver", "Welder"]


@pytest.mark.parametrize("jobs", [
    pytest.param([("weld-lead", None), ("drive-east", None)], id="lettered ids, no link"),
    pytest.param([("R-1", None)], id="a lone number, no link"),
    pytest.param([("R-1", "/apply"), ("R-2", "/apply")], id="numbers, one shared link"),
    pytest.param([(None, None), (None, None)], id="nothing"),
    pytest.param([("Acme", None), ("Acme", None)], id="the company, no link"),
    pytest.param([(None, "/apply"), (None, "/apply")], id="one shared link"),
    pytest.param([(None, "/jobs/1"), (None, "/jobs/2")], id="own links"),
])
async def test_an_edited_text_updates_its_own_row(sm, acted, jobs):
    sid = await _source(sm)
    page = [_job(t, i, u) for t, (i, u) in zip(("Welder", "Driver"), jobs, strict=False)]
    await _check(sm, sid, *page)
    await acted()
    _, before = await _check(sm, sid, *page)
    page[0] = {**page[0], **_text("Now with a bonus.")}
    out, rows = await _check(sm, sid, *page[::-1])
    assert out.counts["new"] == 0 and len(rows) == len(before)
    assert (rows[0].title, rows[0].description_md) == ("Welder", "Now with a bonus.")


@pytest.mark.parametrize("link", [None, "own"])
async def test_a_lone_number_keeps_its_row_through_a_new_title(sm, scan, acted, link):
    sid = await _source(sm)
    await scan(sid, _job("Welder", "R-1", link))
    await acted()
    out, rows = await _check(sm, sid, _job("Senior Welder", "R-1", link))
    assert [r.title for r in rows] == ["Senior Welder"] and out.counts["new"] == 0


async def test_with_two_candidates_an_edited_text_is_a_new_role(sm):
    sid = await _source(sm)
    days, nights = _nurse(None, None), _nurse(None, None, "Nights on ward two.")
    _, before = await _check(sm, sid, days, nights)
    _, rows = await _check(sm, sid, _nurse(None, None, "Ward three."),
                           _nurse(None, None, "Ward four, weekends only."))
    assert _shown(rows)[:2] == _shown(before) and len(rows) == 4


async def test_a_number_that_appears_beside_the_same_words_keeps_the_row(sm):
    sid = await _source(sm)
    await _check(sm, sid, _job("Welder", None, _ONE), _job("Driver", None, _TWO))
    out, rows = await _check(sm, sid, _job("Welder", "R-1", _ONE), _job("Driver", "R-2", _TWO))
    assert len(rows) == 2 and out.counts["new"] == 0
    _, rows = await _check(sm, sid, _job("Welder", "R-9", _ONE), _job("Driver", "R-2", _TWO))
    assert len(rows) == 3  # the number is remembered, and another one is another job


async def test_the_same_long_text_under_a_new_name_keeps_the_row(sm):
    sid = await _source(sm)
    other = _job("Driver", None, _TWO)
    await _check(sm, sid, _job("Welder", None, _ONE, **_text(_LONG)), other)
    out, rows = await _check(sm, sid, _job("Fabricator", None, _ONE, **_text(_LONG)), other)
    assert [r.title for r in rows] == ["Fabricator", "Driver"] and out.counts["new"] == 0


@pytest.mark.parametrize(("ident", "link"), [
    (None, None), (None, _ONE), ("Acme", None), ("Acme", _ONE)])
async def test_a_job_that_left_is_not_overwritten_by_a_later_opening(sm, ident, link):
    sid = await _source(sm)
    driver = _job("Driver", ident, _TWO if link else None)
    await _check(sm, sid, _nurse(ident, link), driver)
    _, before = await _check(sm, sid, driver)
    _, rows = await _check(sm, sid, _nurse(ident, link, "Ward three, weekends."), driver)
    assert _shown(rows)[:2] == _shown(before) and len(rows) == 3


@pytest.mark.parametrize("gap", [False, True], ids=["next check", "after a check without either"])
@pytest.mark.parametrize("ident", ["Acme", "Kitchen"])
async def test_two_jobs_in_one_company_template_are_two_jobs(sm, scan, acted, ident, gap):
    """Cook closes and Housekeeper opens: the same company text and one line about the job."""
    sid = await _source(sm)
    driver = _job("Driver", "Fleet", _TWO)
    cook = _job("Cook", ident, "/jobs/cook", **_text(_LONG + " You cook lunch."))
    _, rows = await scan(sid, cook, driver)
    kept = (rows[0].title, rows[0].description_md)
    await acted()
    if gap:
        await _check(sm, sid, driver)
    housekeeper = _job("Housekeeper", ident, "/jobs/housekeeper",
                       **_text(_LONG + " You clean rooms."))
    out, rows = await _check(sm, sid, housekeeper, driver)
    assert (rows[0].title, rows[0].description_md) == kept
    assert [r.title for r in rows] == ["Cook", "Driver", "Housekeeper"]
    assert out.counts["new"] == 1


@pytest.mark.parametrize("link", [None, _ONE])
async def test_an_applied_job_never_takes_another_long_text(sm, link):
    sid = await _source(sm)
    driver = _job("Driver", None, _TWO if link else None)
    _, rows = await _check(sm, sid, _nurse(None, link, _LONG), driver)
    await _applied(sm, rows[0].id)
    edited = _LONG + " Now with a bonus."
    _, rows = await _check(sm, sid, _nurse(None, link, edited), driver)
    assert len(rows) == 2 and rows[0].description_md == edited
    other = "Care for patients at night. " + " ".join(f"Task{n}." for n in range(40))
    _, rows = await _check(sm, sid, _nurse(None, link, other), driver)
    assert len(rows) == 3 and rows[0].description_md == edited


@pytest.mark.parametrize("ident", [None, "Acme", "R-1"])
async def test_a_job_that_left_and_came_back_with_a_small_edit_is_the_same(sm, ident):
    sid = await _source(sm)
    driver = _job("Driver", ident if ident != "R-1" else "R-2", None)
    await _check(sm, sid, _nurse(ident, None, _LONG), driver)
    await _check(sm, sid, driver)
    out, rows = await _check(sm, sid, _nurse(ident, None, _LONG + " Now with a bonus."), driver)
    assert len(rows) == 2 and out.counts["new"] == 0


async def _applied(sm, row_id: int) -> int:
    async with sm() as s:
        pursuit = Pursuit(opportunity_id=row_id, track="employment", status="applied")
        s.add(pursuit)
        await s.commit()
        return pursuit.id


async def test_a_copy_of_an_applied_job_is_kept_and_names_the_application(sm):
    """SPEC 5.6: the same employer and title is a re-post, hidden with its reason, never lost."""
    sid = await _source(sm)
    _, rows = await _check(sm, sid, _nurse("R-1", None), _nurse("R-2", None, "Nights."))
    pursuit = await _applied(sm, rows[0].id)
    _, rows = await _check(sm, sid, _nurse("R-3", None, "Ward three."))
    assert len(rows) == 3 and rows[0].archived_at is None
    assert (rows[2].archive_reason, rows[2].stage_reason) == (
        "applied", f"Re-post of pursuit #{pursuit}")


async def test_an_applied_job_back_under_another_title_is_listed(sm):
    sid = await _source(sm)
    _, rows = await _check(sm, sid, _job("Welder", "R-1", _ONE))
    await _applied(sm, rows[0].id)
    _, rows = await _check(sm, sid, _job("Fabricator", "R-1", "/openings/9"))
    assert [(r.title, r.archived_at) for r in rows] == [("Welder", None), ("Fabricator", None)]

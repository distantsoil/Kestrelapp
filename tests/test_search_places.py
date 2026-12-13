"""Search places (issue 287, D-SRC-654): a ZIP code or a metro name as a short list of places.

Offline: the bundled Census tables are read from the package, and no test here touches a
network. The places are public facts (large US cities); no private place appears."""

from __future__ import annotations

import copy
import socket
import sys
import types

import pandas as pd
import pytest

from kestrel.ingest import places
from kestrel.ingest.adapters.jobspy import JobSpyAdapter
from kestrel.ingest.places import MAX_PLACES, expand_search_places


def _fake_jobspy(monkeypatch, calls):
    fake = types.ModuleType("jobspy")

    def scrape_jobs(**kw):
        calls.append(kw)
        return pd.DataFrame()

    fake.scrape_jobs = scrape_jobs
    monkeypatch.setitem(sys.modules, "jobspy", fake)


def _config(**extra):
    return {"site_name": ["indeed", "glassdoor", "zip_recruiter"], "search_term": "analyst",
            **extra}


# ---- the pure function --------------------------------------------------------------------

def test_a_metro_name_gives_its_largest_principal_cities_first():
    result = expand_search_places("Dallas-Fort Worth", 50)
    assert result.kind == "metro"
    assert result.places[:3] == ("Dallas, TX", "Fort Worth, TX", "Arlington, TX")


def test_a_metro_name_with_a_state_or_the_word_metro_resolves():
    full = expand_search_places("Dallas-Fort Worth, TX", 50).places
    assert full == expand_search_places("Dallas-Fort Worth", 50).places
    assert expand_search_places("New York metro", 50).places[0] == "New York, NY"
    assert expand_search_places("Portland metro area, ME", 50).places[0] == "Portland, ME"


def test_a_zip_gives_its_home_place_then_the_largest_towns_in_the_radius():
    result = expand_search_places("75201", 30)
    assert result.kind == "zip"
    assert result.places[0] == "Dallas, TX"
    assert "Arlington, TX" in result.places and "Plano, TX" in result.places


def test_a_zip_plus_four_is_read_as_its_zip():
    assert expand_search_places("75201-1234", 30) == expand_search_places("75201", 30)


def test_the_list_is_capped_ordered_and_has_no_duplicates():
    for text in ("75201", "10001", "Dallas-Fort Worth", "Boston metro", "San Francisco-Oakland"):
        found = expand_search_places(text, 100).places
        assert 1 <= len(found) <= MAX_PLACES
        assert len({p.lower() for p in found}) == len(found)
    assert len(expand_search_places("10001", 100, cap=2).places) == 2
    assert len(expand_search_places("10001", 100, cap=99).places) == MAX_PLACES


def test_neighbours_are_inside_the_radius_and_a_tiny_radius_gives_only_the_home_place():
    data = places._load()
    point = data.zips["75201"]
    for radius in (10, 30, 60):
        for text in expand_search_places("75201", radius).places[1:]:
            place = data.by_key[text.lower()]
            assert places.miles_between(point, (place.lat, place.lon)) <= radius
    assert expand_search_places("75201", 1).places == ("Dallas, TX",)


def test_a_missing_or_bad_radius_uses_the_default():
    base = expand_search_places("75201", places.DEFAULT_RADIUS_MILES)
    for bad in (None, "", "far", 0, -5, float("nan")):
        assert expand_search_places("75201", bad) == base


@pytest.mark.parametrize("text, reason", [
    ("99999", "unknown_zip"),
    ("00000", "unknown_zip"),
    ("Austin, TX", "not_a_zip_or_metro"),  # a city is a place, not a metro
    ("Exampleville", "not_a_zip_or_metro"),
    ("Zzyzx-Nowhere", "unknown_metro"),
    ("Portland metro", "ambiguous_metro"),
    ("M5V 3L9", "not_us"),  # a Canadian postal code (the not-US message, W2)
    ("SW1A 1AA", "not_us"),  # a UK postcode
    ("Remote", "remote"),
    ("", "no_location"),
    ("   ", "no_location"),
])
def test_anything_it_does_not_know_is_a_plain_empty_answer(text, reason):
    result = expand_search_places(text, 50)
    assert result.places == () and result.kind == "none" and result.reason == reason


@pytest.mark.parametrize("value", [None, 5, 7.5, ["75201"], {"a": 1}, b"75201"])
def test_a_non_text_location_never_raises(value):
    assert expand_search_places(value, 50).places == ()


def test_damaged_data_gives_no_places_and_no_crash(monkeypatch):
    places._load.cache_clear()
    monkeypatch.setattr(places, "_rows", lambda name: (_ for _ in ()).throw(OSError("gone")))
    try:
        assert expand_search_places("75201", 50).places == ()
        assert expand_search_places("Dallas-Fort Worth", 50).places == ()
    finally:
        places._load.cache_clear()


def test_no_network_is_used(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("places must not open a connection")

    places._load.cache_clear()
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    try:
        assert expand_search_places("75201", 50).places
        assert expand_search_places("Dallas-Fort Worth", 50).places
    finally:
        places._load.cache_clear()


# ---- the search path ----------------------------------------------------------------------

def _sites_and_locations(calls):
    return [(tuple(c["site_name"]), c.get("location")) for c in calls]


async def test_a_metro_search_asks_bare_place_boards_for_each_place(monkeypatch):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    await JobSpyAdapter().fetch(_config(location="Dallas-Fort Worth", distance=40))
    asked = _sites_and_locations(calls)
    expected = expand_search_places("Dallas-Fort Worth", 40).places
    # Indeed keeps the text as typed; Glassdoor and ZipRecruiter get each place.
    assert (("indeed",), "Dallas-Fort Worth") in asked
    for place in expected:
        assert (("glassdoor",), place) in asked
        assert (("zip_recruiter",), place) in asked
    assert not [a for a in asked if a[0] != ("indeed",) and a[1] == "Dallas-Fort Worth"]
    assert all(c["distance"] == 40 for c in calls)  # the miles setting is still sent everywhere


async def test_glassdoor_places_still_fetch_the_body(monkeypatch):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    await JobSpyAdapter().fetch(_config(location="75201"))
    glassdoor = [c for c in calls if c["site_name"] == ["glassdoor"]]
    assert len(glassdoor) == len(expand_search_places("75201", None).places)
    assert all(c["fetch_description"] is True for c in glassdoor)
    assert not any("fetch_description" in c for c in calls if "glassdoor" not in c["site_name"])


async def test_the_stored_location_and_the_remote_class_do_not_change(monkeypatch):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    config = _config(location="Dallas-Fort Worth", distance=40)
    before = copy.deepcopy(config)
    await JobSpyAdapter().fetch(config)
    assert config == before  # location (and everything else) exactly as stored
    assert "is_remote" not in config and "expand_places" not in config


async def test_a_remote_search_is_never_given_a_metro(monkeypatch):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    await JobSpyAdapter().fetch(
        {"site_name": ["glassdoor", "zip_recruiter"], "search_term": "analyst",
         "location": "Dallas-Fort Worth", "is_remote": True})
    assert {c.get("location") for c in calls} == {"Dallas-Fort Worth"}


@pytest.mark.parametrize("location", ["Austin, TX", "99999", "Exampleville", "M5V 3L9", None])
async def test_an_unknown_place_is_searched_exactly_as_before(monkeypatch, location):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    config = _config(**({} if location is None else {"location": location}))
    await JobSpyAdapter().fetch(config)
    assert len(calls) == 2  # the other boards, and Glassdoor with its own call: as on the base
    assert {c.get("location") for c in calls} == {location}


async def test_expansion_can_be_turned_off_in_the_source_settings(monkeypatch):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    await JobSpyAdapter().fetch(_config(location="Dallas-Fort Worth", expand_places=False))
    assert len(calls) == 2
    assert {c["location"] for c in calls} == {"Dallas-Fort Worth"}
    assert all("expand_places" not in c for c in calls)  # never forwarded to JobSpy


async def test_an_indeed_only_or_google_only_search_is_unchanged(monkeypatch):
    calls: list[dict] = []
    _fake_jobspy(monkeypatch, calls)
    await JobSpyAdapter().fetch({"site_name": ["indeed", "google"], "search_term": "x",
                                 "location": "Dallas-Fort Worth"})
    assert len(calls) == 1 and calls[0]["location"] == "Dallas-Fort Worth"


async def test_one_failing_place_keeps_the_rest_and_is_one_notice_per_board(monkeypatch):
    fake = types.ModuleType("jobspy")
    seen: list[str] = []

    def scrape_jobs(**kw):
        seen.append(kw["location"])
        if kw["location"] in ("Fort Worth, TX", "Dallas, TX"):
            raise RuntimeError("blocked")
        return pd.DataFrame()

    fake.scrape_jobs = scrape_jobs
    monkeypatch.setitem(sys.modules, "jobspy", fake)
    batch = await JobSpyAdapter().fetch(
        {"site_name": ["glassdoor", "zip_recruiter"], "search_term": "x",
         "location": "Dallas-Fort Worth"})
    assert {"Dallas, TX", "Fort Worth, TX", "Arlington, TX"} <= set(seen)
    # Glassdoor and ZipRecruiter each have their own call group: one sentence each, never one per
    # place (without the dedupe the failing place would not be the only repeat: 5 places x 2).
    sentences = [n.sentence for n in batch.notices]
    assert len(sentences) == len(set(sentences)) == 2


async def test_the_same_posting_found_in_two_towns_is_stored_once(monkeypatch, sm):
    """Overlapping places return the same job: one stored opportunity (source and external id)."""
    from sqlalchemy import func, select

    from kestrel.db.models import Opportunity, Source
    from kestrel.ingest.normalize import normalize_and_store

    row = {"title": "Data Analyst", "company": "Sample Corp", "location": "Irving, TX",
           "job_url": "https://example.test/job/1", "id": "job-1", "description": "A role.",
           "description_format": "markdown", "is_remote": False, "site": "glassdoor"}
    fake = types.ModuleType("jobspy")
    fake.scrape_jobs = lambda **kw: pd.DataFrame([row])
    monkeypatch.setitem(sys.modules, "jobspy", fake)
    batch = await JobSpyAdapter().fetch(
        {"site_name": ["glassdoor"], "search_term": "analyst", "location": "Dallas-Fort Worth"})
    assert len(batch) == len(expand_search_places("Dallas-Fort Worth", None).places) > 1
    async with sm() as session:
        src = Source(track="employment", kind="jobspy", name="s", config={}, enabled=True)
        session.add(src)
        await session.flush()
        for raw in batch:
            await normalize_and_store(session, raw, source=src)
        await session.commit()
        count = (await session.execute(select(func.count()).select_from(Opportunity))).scalar()
        stored = (await session.execute(select(Opportunity.location_raw))).scalars().all()
    assert count == 1
    assert stored == ["Irving, TX"]  # the board's own text, not a place we sent


@pytest.mark.parametrize("zip_code", ["94105", "94110", "94102", "94107"])
def test_a_san_francisco_zip_includes_san_francisco_within_25_miles(zip_code):
    result = expand_search_places(zip_code, 25)
    assert "San Francisco, CA" in result.places
    # San Francisco is the largest place within a few miles of every one of these ZIPs, so it is
    # the home place; Oakland and Berkeley follow as neighbours.
    assert result.places[0] == "San Francisco, CA"
    assert "Oakland, CA" in result.places


def test_honolulu_is_sent_as_honolulu():
    assert expand_search_places("Urban Honolulu metro", 25).places[0] == "Honolulu, HI"
    assert "Honolulu, HI" in expand_search_places("96813", 25).places
    assert not [p for p in expand_search_places("96813", 25).places if "CDP" in p]

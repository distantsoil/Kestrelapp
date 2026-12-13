"""#219 slice 11 (116b): the careers-page measurement, a read-only count of how many of the
employers behind the person's own roles have a page Kestrel can read.

Invariants under test:
- One request per employer, a GET, with robots.txt checked, the public-address guard on and the
  1 per second limit; no second request to a page of the list and nothing sent that names the
  person (no query, no body, no header beyond the shared client's User-Agent).
- Exactly four outcomes. A page that cannot be placed is "no page", never "JavaScript only".
- The data file is opened read-only and is byte-for-byte unchanged afterwards.
- A share under MIN_SAMPLE employers reads "too few to tell" (hard rule 6).
Offline: respx answers every request; employers and addresses are invented."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import httpx
import pytest
import respx
from httpx import Response

from kestrel import paths
from kestrel.config import get_settings
from kestrel.db import migrate
from kestrel.ingest import careers_measure as cm
from kestrel.ingest.http import HttpClient

FIX = Path(__file__).parent / "fixtures" / "careers"


@pytest.fixture(autouse=True)
def _public_and_fast(monkeypatch):
    from kestrel.ingest import http as ingest_http

    async def _resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(ingest_http, "_resolve", _resolve)
    monkeypatch.setattr(cm, "RATE", 0)


def _client() -> HttpClient:
    return HttpClient(
        user_agent=get_settings().ingest.user_agent, respect_robots=True, max_attempts=1
    )


def _robots(host: str, body: str = "", status: int = 404):
    respx.get(f"https://{host}/robots.txt").mock(return_value=Response(status, text=body))


def _page(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


async def _measure(urls: list[str]) -> list[cm.Outcome]:
    async with _client() as client:
        return await cm.measure(urls, client)


# ------------------------------------------------------------------------- the four outcomes
@respx.mock
async def test_each_page_lands_in_exactly_one_outcome_in_the_order_given():
    _robots("jsonld.example")
    respx.get("https://jsonld.example/careers").mock(
        return_value=Response(200, text=_page("list_jsonld.html"))
    )
    _robots("links.example")
    respx.get("https://links.example/careers").mock(
        return_value=Response(200, text=_page("list_links.html"))
    )
    _robots("shell.example")
    respx.get("https://shell.example/careers").mock(
        return_value=Response(200, text=_page("js_only.html"))
    )
    _robots("closed.example", "User-agent: *\nDisallow: /\n", status=200)
    _robots("gone.example")
    respx.get("https://gone.example/careers").mock(return_value=Response(404))
    _robots("down.example")
    respx.get("https://down.example/careers").mock(return_value=Response(500))
    _robots("quiet.example")
    respx.get("https://quiet.example/careers").mock(
        side_effect=httpx.ConnectError("refused (invented library detail)")
    )
    got = await _measure(
        [
            "https://jsonld.example/careers",
            "https://links.example/careers",
            "https://shell.example/careers",
            "https://closed.example/careers",
            "https://gone.example/careers",
            "https://down.example/careers",
            "https://quiet.example/careers",
        ]
    )
    assert got == [
        cm.Outcome.READABLE,
        cm.Outcome.READABLE,
        cm.Outcome.JS_ONLY,
        cm.Outcome.ROBOTS_BLOCKED,
        cm.Outcome.NO_PAGE,
        cm.Outcome.NO_PAGE,
        cm.Outcome.NO_PAGE,
    ]


@respx.mock
async def test_a_page_whose_markup_names_a_hiring_system_is_readable_though_it_lists_no_jobs():
    _robots("built.example")
    shell = "<html><body><script src='https://brightfield.recruitee.com/api/offers'></script>"
    respx.get("https://built.example/careers").mock(
        return_value=Response(200, text=shell + "</body></html>")
    )
    assert await _measure(["https://built.example/careers"]) == [cm.Outcome.READABLE]


@respx.mock
async def test_a_link_to_a_known_hiring_system_is_readable_with_no_request_at_all():
    got = await _measure(["https://boards.greenhouse.io/brightfield"])
    assert got == [cm.Outcome.READABLE]
    assert len(respx.calls) == 0


@respx.mock
async def test_a_private_address_is_no_page_and_nothing_is_sent_to_it():
    got = await _measure(["http://127.0.0.1/careers", "http://10.1.2.3:8080/jobs"])
    assert got == [cm.Outcome.NO_PAGE, cm.Outcome.NO_PAGE]
    assert len(respx.calls) == 0


# ------------------------------------------------------------------------ what is sent
@respx.mock
async def test_one_get_per_employer_to_the_address_given_and_nothing_else_is_sent(monkeypatch):
    _robots("jsonld.example")
    page = respx.get("https://jsonld.example/careers").mock(
        return_value=Response(200, text=_page("list_jsonld.html"))
    )
    asked: list[dict] = []
    real = HttpClient.request

    async def spy(self, method, url, **kw):
        asked.append({"method": method, "url": url, **kw})
        return await real(self, method, url, **kw)

    monkeypatch.setattr(HttpClient, "request", spy)
    await _measure(["https://jsonld.example/careers"])
    assert page.call_count == 1
    assert len(asked) == 1  # no detail page of the list is followed
    one = asked[0]
    assert (one["method"], one["url"]) == ("GET", "https://jsonld.example/careers")
    assert one["check_robots"] is True and one["public_only"] is True
    assert one["rate_per_sec"] == cm.RATE  # the pace is passed to the client, not skipped
    assert not one.get("json") and not one.get("headers")
    assert page.calls[0].request.url.query == b""
    assert page.calls[0].request.content == b""


def test_the_pace_is_at_most_one_request_a_second_per_site():
    assert 0 < cm.DEFAULT_RATE <= 1.0


# ------------------------------------------------------------------- choosing the addresses
def test_one_address_per_employer_newest_first_skipping_hidden_and_other_schemes():
    rows = [  # (org_id, url, hidden), newest role first
        (1, "https://a.example/job/1", False),
        (1, "https://a.example/job/0", False),
        (2, "javascript:alert(1)", False),
        (2, "https://b.example/job/9", False),
        (3, "https://hidden.example/job/1", True),
        (4, "file:///etc/passwd", False),
        (8, "ftp://files.example/job/1", False),
        (5, "", False),
        (5, None, False),
        (6, "http://c.example/jobs/2", False),
        (None, "https://orphan.example/job/1", False),
        (7, "https://a.example/job/1", False),
    ]
    assert cm.pick_addresses(rows) == [
        "https://a.example/job/1",
        "https://b.example/job/9",
        "http://c.example/jobs/2",
        "https://a.example/job/1",
    ]


def test_the_list_is_capped_and_the_cap_is_reported():
    rows = [(i, f"https://e{i}.example/job/1", False) for i in range(1, cm.MAX_EMPLOYERS + 31)]
    picked = cm.pick_addresses(rows)
    assert len(picked) == cm.MAX_EMPLOYERS
    assert picked == [f"https://e{i}.example/job/1" for i in range(1, cm.MAX_EMPLOYERS + 1)]


# ------------------------------------------------------------------------ the report
def test_a_share_under_the_sample_floor_is_too_few_to_tell():
    lines = cm.summary([cm.Outcome.READABLE] * 3 + [cm.Outcome.JS_ONLY])
    assert lines[0] == "4 employers measured"
    assert "readable: 3 (too few to tell)" in lines
    assert "JavaScript only: 1 (too few to tell)" in lines
    assert "robots.txt blocked: 0 (too few to tell)" in lines


def test_a_share_at_the_floor_is_shown_as_a_percent():
    lines = cm.summary([cm.Outcome.READABLE] * 6 + [cm.Outcome.JS_ONLY] * 4)
    assert lines == [
        "10 employers measured",
        "readable: 6 (60%)",
        "JavaScript only: 4 (40%)",
        "robots.txt blocked: 0 (0%)",
        "no page: 0 (0%)",
    ]


def test_an_empty_list_says_nothing_was_measured():
    assert cm.summary([]) == ["0 employers measured"]


# ----------------------------------------------------------- reading the data file read-only
def _make_db() -> Path:
    from sqlalchemy.orm import Session

    from kestrel.db.engine import make_sync_engine
    from kestrel.db.models import Opportunity, Org

    paths.ensure_dirs()
    migrate.run_migrations()
    db = paths.db_path()
    engine = make_sync_engine(db)
    try:
        with Session(engine) as session:
            session.add_all(
                [
                    Org(id=1, name="Org One", normalized_name="orgone"),
                    Org(id=2, name="Org Two", normalized_name="orgtwo"),
                    Org(
                        id=3,
                        name="Org Three",
                        normalized_name="orgthree",
                        hidden_at="2026-01-01T00:00:00+00:00",
                    ),
                ]
            )
            session.flush()
            for org_id, url, seen in [
                (1, "https://one.example/job/old", "2026-01-01T00:00:00+00:00"),
                (1, "https://one.example/job/new", "2026-02-01T00:00:00+00:00"),
                (2, "https://two.example/job/1", "2026-01-15T00:00:00+00:00"),
                (3, "https://three.example/job/1", "2026-03-01T00:00:00+00:00"),
            ]:
                session.add(
                    Opportunity(
                        track="employment", opp_type="job", org_id=org_id, url=url,
                        last_seen_at=seen,
                    )
                )
            session.commit()
    finally:
        engine.dispose()
    return db


pytestmark_db = pytest.mark.usefixtures("_isolate_data_home")


@pytestmark_db
def test_the_addresses_are_one_per_visible_employer_newest_role_first(monkeypatch):
    db = _make_db()
    opened: list[str] = []
    real = sqlite3.connect

    def spy(target, *a, **kw):
        opened.append(str(target))
        return real(target, *a, **kw)

    monkeypatch.setattr(cm.sqlite3, "connect", spy)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    assert cm.addresses_from_file(db) == [
        "https://one.example/job/new",
        "https://two.example/job/1",
    ]
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert len(opened) == 1 and "mode=ro" in opened[0]


# ------------------------------------------------- one pace across every host (review round 1)
class _FakeTime:
    """A clock the test owns: sleeping moves it, nothing waits for real."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _paced_client(fake: _FakeTime):
    from kestrel.ingest.http import GlobalPacer

    return cm.make_client(
        get_settings().ingest.user_agent, 30.0,
        pacer=GlobalPacer(cm.GLOBAL_RATE, clock=fake.clock, sleep=fake.sleep),
    )


@respx.mock
async def test_requests_to_different_hosts_are_one_second_apart_robots_included():
    fake = _FakeTime()
    seen: list[tuple[float, str]] = []

    def answer(request):
        seen.append((fake.now, str(request.url)))
        if request.url.path == "/robots.txt":
            return Response(404)
        return Response(200, text=_page("js_only.html"))

    hosts = ["a.example", "b.example", "c.example", "d.example"]
    for h in hosts:
        respx.get(f"https://{h}/robots.txt").mock(side_effect=answer)
        respx.get(f"https://{h}/careers").mock(side_effect=answer)
    async with _paced_client(fake) as client:
        got = await cm.measure([f"https://{h}/careers" for h in hosts], client)
    assert got == [cm.Outcome.JS_ONLY] * 4
    assert [u for _, u in seen] == [
        f"https://{h}{p}" for h in hosts for p in ("/robots.txt", "/careers")
    ]
    gaps = [b[0] - a[0] for a, b in zip(seen, seen[1:], strict=False)]
    assert len(gaps) == 7 and all(g >= 1.0 - 1e-9 for g in gaps)
    assert seen[-1][0] - seen[0][0] >= 7.0 - 1e-9


@respx.mock
async def test_a_redirect_hop_is_paced_like_any_other_request_on_the_careers_page():
    fake = _FakeTime()
    seen: list[float] = []

    def stamp(response):
        def _answer(request):
            seen.append(fake.now)
            return response

        return _answer

    respx.get("https://hop.example/robots.txt").mock(side_effect=stamp(Response(404)))
    respx.get("https://hop.example/careers").mock(
        side_effect=stamp(Response(302, headers={"location": "https://hop.example/careers/en"}))
    )
    respx.get("https://hop.example/careers/en").mock(
        side_effect=stamp(Response(200, text=_page("js_only.html")))
    )
    async with _paced_client(fake) as client:
        got = await cm.measure(["https://hop.example/careers"], client)
    assert got == [cm.Outcome.JS_ONLY]
    assert len(seen) == 3  # robots.txt, the page, the page it points to
    assert [b - a >= 1.0 - 1e-9 for a, b in zip(seen, seen[1:], strict=False)] == [True, True]


@respx.mock
async def test_a_redirect_hop_is_paced_on_the_robots_txt_read_too():
    fake = _FakeTime()
    seen: list[float] = []

    def stamp(response):
        def _answer(request):
            seen.append(fake.now)
            return response

        return _answer

    respx.get("https://rob.example/robots.txt").mock(
        side_effect=stamp(Response(301, headers={"location": "https://rob.example/rules.txt"}))
    )
    respx.get("https://rob.example/rules.txt").mock(side_effect=stamp(Response(404)))
    respx.get("https://rob.example/careers").mock(
        side_effect=stamp(Response(200, text=_page("js_only.html")))
    )
    async with _paced_client(fake) as client:
        got = await cm.measure(["https://rob.example/careers"], client)
    assert got == [cm.Outcome.JS_ONLY]
    assert len(seen) == 3  # robots.txt, where it points, then the page
    assert [b - a >= 1.0 - 1e-9 for a, b in zip(seen, seen[1:], strict=False)] == [True, True]


@respx.mock
async def test_a_link_to_a_known_hiring_system_is_not_paced_because_it_sends_nothing():
    fake = _FakeTime()
    async with _paced_client(fake) as client:
        got = await cm.measure(["https://boards.greenhouse.io/a", "https://boards.greenhouse.io/b"],
                               client)
    assert got == [cm.Outcome.READABLE] * 2 and fake.slept == [] and len(respx.calls) == 0


def test_the_global_pace_is_one_request_a_second_and_the_run_time_is_what_it_says():
    assert cm.GLOBAL_RATE == 1.0
    # two requests an employer (robots.txt, then the page) at one a second
    assert cm.MAX_EMPLOYERS * 2 / cm.GLOBAL_RATE == cm.WORST_CASE_SECONDS


def test_the_pacer_spaces_calls_by_the_rate_and_the_first_call_is_free():
    import asyncio

    from kestrel.ingest.http import GlobalPacer

    fake = _FakeTime()
    pacer = GlobalPacer(2.0, clock=fake.clock, sleep=fake.sleep)

    async def go():
        for _ in range(4):
            await pacer.wait()

    asyncio.run(go())
    assert fake.slept == [0.5, 0.5, 0.5]
    with pytest.raises(ValueError):
        GlobalPacer(0)

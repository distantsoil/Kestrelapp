"""Kestrel never contacts LinkedIn (D-SRC-5 and its addendum of 2026-12-24).

A LinkedIn link pasted into "Add a role" is kept as the role's address and never opened, not
even for robots.txt. The refusal lives in the one client every page fetch goes through, so a
stored link (the still-open check), an employer page and a redirect from another site are
refused the same way. Every request here is answered by respx; none reaches a network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
import respx
from sqlalchemy import select

from kestrel.db.models import Opportunity, Pursuit
from kestrel.ingest.http import HttpClient
from tests.test_pursuit_board import _PAGE, _fresh, _run

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

SENTENCE = "Kestrel does not open LinkedIn links."
LINKS = [
    "https://www.linkedin.com/jobs/view/123",
    "https://uk.linkedin.com/jobs/view/123",     # a country subdomain
    "https://LinkedIn.com./jobs/view/123",       # case and a trailing dot
    "https://lnkd.in/invented",                  # its short links
    "https://www.linkedin.cn/jobs/view/123",
    # Other full stops, which the sender reads as "." (U+3002, U+FF0E, U+FF61).
    "https://www\u3002linkedin\u3002com/jobs/view/123",
    "https://www\uff0elinkedin\uff0ecom/jobs/view/123",
    "https://lnkd\uff61in/invented",
]


def _any_linkedin():
    """Routes for every LinkedIn host: a call to one is a request Kestrel must not make."""
    return [respx.route(host__regex=r"(?i)(.*\.)?(linkedin\.com|linkedin\.cn|lnkd\.in)\.?")
            .mock(return_value=httpx.Response(200, text=_PAGE))]


def _client() -> HttpClient:
    return HttpClient(user_agent="kestrel-tests (invented@example.com)", max_attempts=1)


@pytest.mark.parametrize("url", LINKS)
@pytest.mark.parametrize("public_only", [False, True])
@respx.mock
def test_the_client_makes_no_request_to_linkedin_robots_included(url, public_only):
    routes = _any_linkedin()

    async def go():
        async with _client() as http:
            await http.request("GET", url, check_robots=True, public_only=public_only)

    with pytest.raises(httpx.HTTPError) as caught:
        asyncio.run(go())
    assert SENTENCE in str(caught.value)
    assert not any(r.called for r in routes)


@pytest.mark.parametrize("public_only", [False, True])
@respx.mock
def test_a_redirect_from_another_site_to_linkedin_is_not_followed(public_only):
    routes = _any_linkedin()
    respx.get("https://jobs.example.com/r").mock(return_value=httpx.Response(
        302, headers={"location": "https://www.linkedin.com/jobs/view/9"}))

    async def go():
        async with _client() as http:
            await http.request("GET", "https://jobs.example.com/r", public_only=public_only)

    with pytest.raises(httpx.HTTPError) as caught:
        asyncio.run(go())
    assert SENTENCE in str(caught.value)
    assert not any(r.called for r in routes)


@respx.mock
def test_another_site_is_still_read():
    """The case that must not change."""
    respx.get("https://jobs.example.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nAllow: /\n"))
    page = respx.get("https://jobs.example.com/a").mock(
        return_value=httpx.Response(200, text=_PAGE))

    async def go():
        async with _client() as http:
            return await http.get_text("https://jobs.example.com/a", check_robots=True,
                                       public_only=True)

    assert asyncio.run(go()) == _PAGE and page.called


@respx.mock
def test_a_pasted_linkedin_link_with_text_is_added_and_never_opened():
    routes = _any_linkedin()
    link = "https://www.linkedin.com/jobs/view/123"
    text = "Director of Invented Things. " + "Own the invented strategy. " * 20
    c = _fresh()
    with c:
        answer = c.post("/pursuits/add", data={"url": link, "text": text}).text
    assert not any(r.called for r in routes)
    assert SENTENCE in answer and "Added to your list" in answer
    assert _run(lambda s: s.scalar(select(Opportunity.url))) == link
    assert _run(lambda s: s.scalar(select(Pursuit.id))) is not None


@respx.mock
def test_a_pasted_linkedin_link_alone_asks_for_the_text_and_adds_nothing():
    routes = _any_linkedin()
    c = _fresh()
    with c:
        answer = c.post("/pursuits/add", data={"url": "https://lnkd.in/invented"}).text
    assert not any(r.called for r in routes)
    assert SENTENCE in answer and "Paste the posting text and try again." in answer
    assert _run(lambda s: s.scalar(select(Opportunity.id))) is None


@pytest.mark.parametrize("link", LINKS[5:])
@respx.mock
def test_a_link_written_with_other_full_stops_is_kept_and_never_opened(link):
    """The reported case: the host was judged as typed, and the sender read it as LinkedIn."""
    routes = _any_linkedin()
    text = "Director of Invented Things. " + "Own the invented strategy. " * 20
    c = _fresh()
    with c:
        answer = c.post("/pursuits/add", data={"url": link, "text": text}).text
        alone = c.post("/pursuits/add", data={"url": link}).text
    assert not any(r.called for r in routes)
    assert SENTENCE in answer and "Added to your list" in answer
    assert SENTENCE in alone and "Paste the posting text and try again." in alone
    assert _run(lambda s: s.scalar(select(Opportunity.url))) == link


@respx.mock
def test_the_still_open_check_leaves_a_linkedin_role_as_it_was():
    """A stored LinkedIn address (pasted by hand) is never fetched, and never counts as closed."""
    from kestrel.intelligence.liveness import check_liveness

    routes = _any_linkedin()
    opp = SimpleNamespace(url="https://www.linkedin.com/jobs/view/123", liveness="live",
                          liveness_strikes=0, liveness_checked_at=None, closed_reason=None, id=1)

    async def go(session):  # the check records that the role waits its turn
        async with _client() as http:
            return await check_liveness(session, http, opp, notify=False)

    with _fresh():
        assert _run(go) == "live"
    assert not any(r.called for r in routes)
    assert (opp.liveness, opp.liveness_strikes, opp.closed_reason) == ("live", 0, None)


@respx.mock
def test_an_employer_page_on_linkedin_is_not_read():
    from kestrel.ingest.employer_links import _read_page

    routes = _any_linkedin()

    async def go():
        async with _client() as http:
            return await _read_page("https://www.linkedin.com/company/invented/jobs", http)

    assert asyncio.run(go()) is None
    assert not any(r.called for r in routes)

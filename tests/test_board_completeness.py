"""A company board, feed or page that was not read in full says so, and keeps what was read
(D-SRC-39722, D-SRC-39723). Every reply is invented and served by a stand-in client; nothing
touches the network."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from kestrel import paths
from kestrel.config import get_settings
from kestrel.db.models import Opportunity, Source
from kestrel.ingest import failure_code as fc
from kestrel.ingest.adapters import get_adapter
from kestrel.ingest.base import AdapterError
from kestrel.ingest.runner import run_source
from kestrel.ingest.scheduler import due_sources
from kestrel.ingest.signal_runner import run_signal_source
from kestrel.ingest.signal_sources import get_signal_source

_CID = "5d2f7a90-3c41-4e8b-9a16-0b7e4c2d8f11"
_CONFIG = {
    "workday": {"tenant": "example", "dc": "wd5", "site": "External"},
    "smartrecruiters": {"company": "ExampleCo"},
    "adp": {"cid": _CID},
    "workable": {"slug": "example-co"},
    "rippling": {"slug": "example-co"},
    "paylocity": {"board_id": _CID},
}
_SIX = list(_CONFIG)
_PAGED = ["workday", "smartrecruiters", "adp", "workable"]


def _error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        str(status), request=request, response=httpx.Response(status, request=request))


class _Board:
    """An invented board of `jobs` roles of one kind. `list_fails` maps the number of a list
    request (from 0) to what it raises or answers; `detail_fails` maps a role's number."""

    def __init__(self, kind: str, jobs: int, *, total: object = "jobs", list_fails=None,
                 detail_fails=None) -> None:
        self.kind, self.jobs = kind, jobs
        self.total = jobs if total == "jobs" else total
        self.list_fails, self.detail_fails = list_fails or {}, detail_fails or {}
        self.lists = self.details = 0

    # the client's own methods
    async def get_json(self, url, **_kw):
        return self._answer(url, None)

    async def get_text(self, url, **_kw):
        return self._answer(url, None)

    async def post_json(self, url, *, json, **_kw):
        return self._answer(url, json)

    def _fail(self, how, url):
        if isinstance(how, int):
            raise _error(how, url)
        if isinstance(how, Exception):
            raise how
        return how

    def _answer(self, url, body):
        role = self._role_number(url, body)
        if role is None:
            n, self.lists = self.lists, self.lists + 1
            return self._fail(self.list_fails[n], url) if n in self.list_fails else (
                self._list(url, body, n))
        self.details += 1
        if role in self.detail_fails:
            return self._fail(self.detail_fails[role], url)
        return self._detail(role)

    def _role_number(self, url, body) -> int | None:
        path = urlsplit(url).path
        if body is not None or path.endswith(("/jobs", "/postings", "/job-requisitions")):
            return None
        found = re.search(r"(\d+)$", path)
        return int(found.group(1)) if found and "/jobs/All/" not in path else None

    def _window(self, start: int, size: int) -> range:
        return range(start, min(start + size, self.jobs))

    def _list(self, url, body, n):
        query = parse_qs(urlsplit(url).query)
        if self.kind == "workday":
            return {"total": self.total, "jobPostings": [
                {"title": f"Role {i}", "externalPath": f"/job/R{i}", "bulletFields": [f"R{i}"]}
                for i in self._window(body["offset"], 20)]}
        if self.kind == "smartrecruiters":
            return {"totalFound": self.total, "content": [
                {"id": str(i), "name": f"Role {i}"}
                for i in self._window(int(query["offset"][0]), 100)]}
        if self.kind == "adp":
            return {"meta": {"totalNumber": self.total}, "jobRequisitions": [
                {"itemID": str(i), "requisitionTitle": f"Role {i}"}
                for i in self._window(int(query["$skip"][0]) - 1, 20)]}
        if self.kind == "workable":
            more = (n + 1) * 50 < self.jobs
            return {"total": self.total, **({"nextPage": f"t{n + 1}"} if more else {}),
                    "results": [{"shortcode": str(i), "title": f"Role {i}", "state": "published"}
                                for i in self._window(n * 50, 50)]}
        if self.kind == "rippling":
            return [{"uuid": str(i), "name": f"Role {i}"} for i in range(self.jobs)]
        rows = [{"JobId": i, "JobTitle": f"Role {i}"} for i in range(self.jobs)]
        return f"window.pageData = {json.dumps({'ModuleTitle': 'Example Co', 'Jobs': rows})};"

    def _detail(self, i):
        if self.kind == "workday":
            return {"jobPostingInfo": {"jobRequisitionId": f"R{i}", "jobDescription": "<p>x</p>"}}
        return "<html></html>" if self.kind == "paylocity" else {}


async def _fetch(board: _Board, **config):
    return await get_adapter(board.kind).fetch({**_CONFIG[board.kind], **config}, board)


def _kinds(batch) -> list[str]:
    return [n.kind.value for n in batch.notices]


# ------------------------------------------------------------------------ Kestrel's own limit
@pytest.mark.parametrize("kind", _SIX)
async def test_a_board_past_the_limit_says_how_many_jobs_were_left_out(kind):
    got = await _fetch(_Board(kind, 900))
    assert len(got) == 200 and _kinds(got) == ["capped"]
    assert "first 200 jobs" in got.partial_error and "700 more" in got.partial_error


@pytest.mark.parametrize("kind", ["workday", "smartrecruiters", "adp"])
async def test_a_board_that_gives_no_count_still_says_it_stopped_at_the_limit(kind):
    got = await _fetch(_Board(kind, 900, total=None))
    assert len(got) == 200 and _kinds(got) == ["capped"]
    assert "first 200 jobs" in got.partial_error and "more" not in got.partial_error


@pytest.mark.parametrize("kind", _SIX)
@pytest.mark.parametrize("jobs", [0, 3, 200])
async def test_a_board_read_in_full_is_a_clean_check(kind, jobs):
    """The case that must not change."""
    got = await _fetch(_Board(kind, jobs))
    assert len(got) == jobs and got.partial_error is None


async def test_workday_pages_that_repeat_no_total_are_read_to_the_end():
    """Only the first page carries the count here; the later ones say 0 (constructed)."""
    board = _Board("workday", 70)
    whole = board._list
    board._list = lambda url, body, n: {**whole(url, body, n), **({"total": 0} if n else {})}
    got = await _fetch(board)
    assert len(got) == 70 and got.partial_error is None


@pytest.mark.parametrize("kind", _PAGED)
async def test_a_board_that_sends_fewer_jobs_than_it_counts_says_so(kind):
    got = await _fetch(_Board(kind, 30, total=45))
    assert len(got) == 30 and _kinds(got) == ["stopped"]
    assert "15 more jobs" in got.partial_error


# ---------------------------------------------------------------- a page that fails part way
@pytest.mark.parametrize("kind", _PAGED)
@pytest.mark.parametrize(
    ("how", "notice", "code"),
    [
        (429, "rate_limited", fc.RATE_LIMITED),
        (503, "server_error", fc.SERVER_ERROR),
        (404, "stopped", fc.PARTIAL),
        (httpx.ConnectError("invented library detail"), "stopped", fc.PARTIAL),
        (ValueError("invented library detail"), "stopped", fc.PARTIAL),
        (["not a page"], "stopped", fc.PARTIAL),
    ],
    ids=["429", "503", "404", "network", "not json", "wrong shape"],
)
async def test_a_later_page_that_fails_keeps_what_was_read(kind, how, notice, code):
    got = await _fetch(_Board(kind, 150, list_fails={1: how}))
    read = {"workday": 20, "smartrecruiters": 100, "adp": 20, "workable": 50}[kind]
    assert len(got) == read and _kinds(got) == [notice]
    assert f"{150 - read} of its roles were left out" in got.partial_error
    assert "invented library detail" not in got.partial_error
    assert fc.code_for_notices(got.notices, fallback=fc.PARTIAL) == code


@pytest.mark.parametrize("kind", _PAGED)
@pytest.mark.parametrize("how", [404, 429, ["not a page"]], ids=str)
async def test_a_first_page_that_fails_is_still_a_failed_check(kind, how):
    """The case that must not change: nothing was read."""
    with pytest.raises(AdapterError):
        await _fetch(_Board(kind, 150, list_fails={0: how}))


@pytest.mark.parametrize("kind", _SIX)
async def test_a_429_on_one_role_loses_only_that_role(kind):
    got = await _fetch(_Board(kind, 10, detail_fails={6: 429}))
    assert len(got) == 9 and _kinds(got) == ["rate_limited"]
    assert "1 of its roles was left out" in got.partial_error


@pytest.mark.parametrize("kind", _SIX)
async def test_a_board_that_keeps_answering_429_is_not_asked_for_every_role(kind):
    board = _Board(kind, 50, detail_fails={i: 429 for i in range(6, 50)})
    got = await _fetch(board)
    assert len(got) == 6 and board.details == 9 and _kinds(got) == ["rate_limited"]
    assert "44 of its roles were left out" in got.partial_error


@pytest.mark.parametrize("kind", _SIX)
async def test_a_role_page_that_is_not_what_was_asked_for_loses_only_that_role(kind):
    how = 404 if kind == "paylocity" else ValueError("not json")
    got = await _fetch(_Board(kind, 5, detail_fails={2: how}))
    assert len(got) == 4 and _kinds(got) == ["body_unread"]


# ------------------------------------------------------------------------------ odd records
class _Reply:
    def __init__(self, reply) -> None:
        self.reply = reply

    async def get_json(self, _url, **_kw):
        return self.reply


_HUGE = 10**400  # a number no float holds
_ODD = {
    "lever": ({"company": "example"}, lambda rows: rows,
              {"id": "1", "text": "Good"},
              {"id": "2", "text": "Odd", "salaryRange": {"min": _HUGE}}),
    "ashby": ({"token": "example"}, lambda rows: {"jobs": rows},
              {"id": "1", "title": "Good"},
              {"id": "2", "title": "Odd", "compensation": {"compensationTiers": 5}}),
    "greenhouse": ({"token": "example"}, lambda rows: {"jobs": rows},
                   {"id": 1, "title": "Good"}, {"id": 2, "title": "Odd", "metadata": 5}),
    "recruitee": ({"slug": "example"}, lambda rows: {"offers": rows},
                  {"id": 1, "title": "Good"},
                  {"id": 2, "title": "Odd", "salary": {"min": _HUGE}}),
}


@pytest.mark.parametrize("kind", list(_ODD))
async def test_one_odd_record_is_counted_and_the_rest_of_the_board_is_kept(kind):
    config, wrap, good, odd = _ODD[kind]
    got = await get_adapter(kind).fetch(config, _Reply(wrap([odd, good, "junk"])))
    assert [p.external_id for p in got] == ["1"]
    assert _kinds(got) == ["stopped"] and "2 jobs Kestrel could not read" in got.partial_error
    clean = await get_adapter(kind).fetch(config, _Reply(wrap([good])))
    assert len(clean) == 1 and clean.partial_error is None


@pytest.mark.parametrize(
    ("kind", "config", "reply"),
    [
        ("jobvite", {"company_eid": "invented1"},
         "<result><job><title>No id</title></job><job><id>1</id></job></result>"),
        ("personio", {"slug": "example"},
         "<workzag-jobs><position/><position><id>1</id></position></workzag-jobs>"),
        ("breezy", {"slug": "example"}, [{"name": "No id"}, {"friendly_id": "1", "name": "Good"}]),
        ("teamtailor", {"domain": "jobs.example.org"},
         {"items": [{"title": "No id"}, {"id": "1", "title": "Good"}]}),
    ],
    ids=["jobvite", "personio", "breezy", "teamtailor"],
)
async def test_a_record_with_no_id_is_counted_on_every_company_board(kind, config, reply):
    class _Client:
        async def get_json(self, _url, **_kw):
            return reply

        async def get_text(self, url, **_kw):
            return reply if url.endswith("/xml") else "<html></html>"

        async def request(self, _method, url, **_kw):
            return httpx.Response(200, text=reply, request=httpx.Request("GET", url))

    got = await get_adapter(kind).fetch(config, _Client())
    assert [p.external_id for p in got] == ["1"]
    assert "1 job Kestrel could not read" in got.partial_error


async def test_a_lever_date_no_calendar_holds_costs_the_date_not_the_role():
    rows = [{"id": "1", "text": "Odd date", "createdAt": 1e30}, {"id": "2", "text": "Good"}]
    got = await get_adapter("lever").fetch({"company": "example"}, _Reply(rows))
    assert [p.external_id for p in got] == ["1", "2"] and got[0].date_posted is None
    assert got.partial_error is None


@pytest.mark.parametrize("kind", ["adp", "rippling", "paylocity", "workable", "smartrecruiters"])
async def test_a_listed_record_with_no_id_is_counted(kind):
    board = _Board(kind, 3)
    whole = board._list

    def with_odd(url, body, n):
        page = whole(url, body, n)
        if n:
            return page  # the odd record is on the first page only
        if kind == "paylocity":
            return page.replace('"Jobs": [', '"Jobs": [{"JobTitle": "No id"}, ')
        rows = page if isinstance(page, list) else page[
            {"adp": "jobRequisitions", "workable": "results", "smartrecruiters": "content"}[kind]]
        rows.append({"state": "published"})
        return page

    board._list, board.total = with_odd, None
    got = await _fetch(board)
    assert len(got) == 3 and "1 job Kestrel could not read" in got.partial_error


# --------------------------------------------------------------------------- the stored run
async def _add_source(sm, **fields) -> int:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    paths.config_dir().joinpath("profile.yml").write_text(
        "employment:\n  employment_terms:\n    target_titles: []\n", encoding="utf-8")
    async with sm() as s:
        src = Source(name="Example Co", enabled=True, cadence_hours=24, **fields)
        s.add(src)
        await s.commit()
        return src.id


async def test_a_partial_check_closes_nothing_and_the_next_check_still_runs(sm):
    sid = await _add_source(
        sm, track="employment", kind="workday", config=_CONFIG["workday"])
    out = await run_source(sm, sid, http=_Board("workday", 40))
    assert out.status == "ok" and out.counts["new"] == 40

    def facts(rows):
        return {r.external_id: (r.stage, r.archived_at, r.liveness, r.liveness_strikes,
                                r.last_seen_at, r.seen_count) for r in rows}

    async with sm() as s:
        before = facts((await s.execute(select(Opportunity))).scalars())
    for _ in range(4):  # more than the three failures that switch a source off
        out = await run_source(sm, sid, http=_Board("workday", 40, list_fails={1: 503}))
        assert out.status == "partial" and out.counts["fetched"] == 20 and out.counts["new"] == 0
    async with sm() as s:
        after = facts((await s.execute(select(Opportunity))).scalars())
        src = await s.get(Source, sid)
        assert src.enabled and src.consecutive_failures == 0
        src.last_run_at = "2020-01-01T00:00:00Z"
        await s.commit()
    unread = [f"R{i}" for i in range(20, 40)]
    assert {k: after[k] for k in unread} == {k: before[k] for k in unread}
    async with sm() as s:
        assert sid in [src.id for src in await due_sources(s)]
    out = await run_source(sm, sid, http=_Board("workday", 40))
    assert out.status == "ok" and out.counts["reseen"] == 40


# ------------------------------------------------------------------- feeds and portfolio pages
_GOOD_FEED = ("<rss><channel><item><title>Example Co opens an office</title>"
              "<link>https://news.example.org/1</link></item></channel></rss>")
_GOOD_PAGE = '<a href="https://widgets.example.org/">Example Widgets</a>'


class _Sites:
    def __init__(self, **sites) -> None:
        self.sites = sites

    async def get_text(self, url, **_kw):
        how = self.sites[urlsplit(url).hostname.split(".")[0]]
        if isinstance(how, int):
            raise _error(how, url)
        if isinstance(how, Exception):
            raise how
        return how


def _signal_config(kind: str, *names: str) -> dict:
    urls = [f"https://{n}.example.org/private-token" for n in names]
    return {"feeds": urls} if kind == "rss" else {
        "firms": [{"name": f"Firm {n}", "url": u} for n, u in zip(names, urls, strict=True)]}


@pytest.mark.parametrize(("kind", "good"), [("rss", _GOOD_FEED), ("pe_portfolio", _GOOD_PAGE)])
@pytest.mark.parametrize(
    ("how", "words"),
    [
        (404, "answered 404"),
        (PermissionError("invented library detail"), "robots.txt"),
        (httpx.ConnectError("invented library detail"), "could not be reached"),
    ],
    ids=["404", "robots", "network"],
)
async def test_a_broken_feed_or_page_beside_a_good_one_is_said(kind, good, how, words):
    source = get_signal_source(kind)
    got = await source.fetch(_signal_config(kind, "good", "bad"), _Sites(good=good, bad=how))
    assert len(got) == 1 and len(got.fetch_errors) == 1
    said = got.fetch_errors[0]
    assert said.count("bad.example.org") == 1 and words in said
    assert "private-token" not in said and "invented library detail" not in said
    clean = await source.fetch(_signal_config(kind, "good"), _Sites(good=good))
    assert len(clean) == 1 and clean.fetch_errors == []


@pytest.mark.parametrize("body", ["<<<", "<html><p>Moved</p></html>",
                                  "<!DOCTYPE x><rss><channel/></rss>"])
async def test_a_feed_address_that_answers_with_something_else_is_said(body):
    got = await get_signal_source("rss").fetch(
        _signal_config("rss", "good", "bad"), _Sites(good=_GOOD_FEED, bad=body))
    assert len(got) == 1 and "did not send a news feed" in got.fetch_errors[0]
    empty = await get_signal_source("rss").fetch(
        _signal_config("rss", "empty"), _Sites(empty="<rss><channel/></rss>"))
    assert empty == [] and empty.fetch_errors == []  # a feed with no news is not broken


@pytest.mark.parametrize("kind", ["rss", "pe_portfolio"])
async def test_feeds_that_all_fail_are_a_failed_check_not_a_clean_one(sm, kind):
    sid = await _add_source(sm, track="consulting", kind=kind, config=_signal_config(
        kind, "one", "two"))
    out = await run_signal_source(
        sm, sid, http=_Sites(one=404, two=404), client=None, settings=get_settings())
    assert out.status == "partial" and out.error.count("one.example.org") == 1
    async with sm() as s:
        assert (await s.get(Source, sid)).consecutive_failures == 1


# ------------------------------------------------------------- totals, repeats, odd addresses
_PER_PAGE = {"workday": 20, "smartrecruiters": 100, "adp": 20, "workable": 50}


@pytest.mark.parametrize("kind", _PAGED)
@pytest.mark.parametrize("total", [1, 7])
async def test_a_total_that_is_too_low_does_not_end_the_reading(kind, total):
    got = await _fetch(_Board(kind, 150, total=total))
    assert len(got) == 150 and got.partial_error is None
    got = await _fetch(_Board(kind, 900, total=total))
    assert len(got) == 200 and _kinds(got) == ["capped"]


@pytest.mark.parametrize("kind", _PAGED)
async def test_a_healthy_board_gets_no_extra_request(kind):
    size = _PER_PAGE[kind]
    board = _Board(kind, size * 2)
    await _fetch(board, max_results=500)
    assert board.lists == 2 and board.details == size * 2


# With no total only Workable, which still offers a next page, has said there is more.
@pytest.mark.parametrize(("total", "kind", "said"), [
    *(("jobs", kind, f"{_PER_PAGE[kind] * 2} more jobs") for kind in _PAGED),
    (None, "workable", "did not send all of its jobs"),
    *((None, kind, None) for kind in _PAGED if kind != "workable"),
])
async def test_a_board_that_repeats_a_page_is_not_read_twice(total, kind, said):
    size = _PER_PAGE[kind]
    board = _Board(kind, size * 3, total=total)
    window = board._window
    board._window = lambda start, n: window(0, n)
    got = await _fetch(board)
    ids = [p.external_id for p in got]
    assert len(ids) == len(set(ids)) == size and board.lists == 2
    assert _kinds(got) == ["stopped"] * (said is not None)
    assert (said or "") in (got.partial_error or "")


@pytest.mark.parametrize("kind", _PAGED)
async def test_a_list_that_moves_while_it_is_read_says_a_job_was_missed(kind):
    board = _Board(kind, _PER_PAGE[kind] + 10)
    window = board._window
    board._window = lambda start, n: window(max(start - 1, 0), n if start == 0 else 10)
    got = await _fetch(board)
    ids = [p.external_id for p in got]
    assert len(ids) == len(set(ids)) == _PER_PAGE[kind] + 9
    assert _kinds(got) == ["stopped"] and "1 more job than it sent" in got.partial_error


@pytest.mark.parametrize("kind", _SIX)
async def test_an_address_no_client_can_open_loses_only_that_role(kind):
    got = await _fetch(_Board(kind, 5, detail_fails={2: httpx.InvalidURL("invented detail")}))
    assert len(got) == 4 and _kinds(got) == ["body_unread"]
    assert "details of 1 of its roles" in got.partial_error
    assert "It was left out" in got.partial_error and "invented" not in got.partial_error


async def test_a_bad_address_from_breezy_personio_or_a_search_board_costs_only_its_text():
    from kestrel.ingest.adapters import breezy, personio
    from kestrel.ingest.employer_links import _read_page

    class _Bad:
        async def get_text(self, _url, **_kw):
            raise httpx.InvalidURL("invented detail")

        async def request(self, *_a, **_kw):
            raise httpx.InvalidURL("invented detail")

    assert await breezy._read_page("example", "1", _Bad()) == "body_unread"
    assert await personio._read_page("https://example.org", "1", _Bad()) == "body_unread"
    assert await _read_page("https://example.org/a\nb", _Bad()) is None
    assert await _read_page("http://[bad", _Bad()) is None
    assert await get_adapter("careers_page")._get("https://example.org/1", _Bad()) == "body_unread"


async def test_nothing_is_said_to_be_kept_when_nothing_was():
    odd = {"id": "2", "text": "Odd", "salaryRange": {"min": _HUGE}}
    got = await get_adapter("lever").fetch({"company": "example"}, _Reply([odd]))
    assert not got and got.partial_error.endswith("It was left out.")


@pytest.mark.parametrize("kind", ["rss", "pe_portfolio"])
@pytest.mark.parametrize("sites", [{"one": 429, "two": 429}, {"one": 429, "two": 404}], ids=str)
async def test_feeds_that_were_slowed_down_never_switch_the_source_off(sm, kind, sites):
    sid = await _add_source(sm, track="consulting", kind=kind, config=_signal_config(kind, *sites))
    for _ in range(4):
        out = await run_signal_source(
            sm, sid, http=_Sites(**sites), client=None, settings=get_settings())
        assert out.status == "partial" and "one.example.org answered 429" in out.error
    async with sm() as s:
        source = await s.get(Source, sid)
        assert source.enabled and source.consecutive_failures == 0

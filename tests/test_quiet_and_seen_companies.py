"""#219 first slice (D-SRC-652, D-SRC-653): the Quiet note on a source that found nothing for five
clean checks in a row, and Companies you keep seeing with a confirm-each Follow.

Invariants under test:
- Quiet needs QUIET_RUNS (5) clean empty checks in a row; a failed or partial check, or one with
  an error, ends the count. A Quiet source stays on, and its pill, tiles and count are unchanged.
- The seen list is built from local rows only: showing it sends no request and queues no check.
- Nothing is followed or looked up until Follow is pressed for that company; Follow uses the
  existing board lookup (source_suggestions.check_company); Yes, follow sends no request.
- Confidential mode: the current employer is never listed or followed; with no employer known
  the list is empty.
Offline: respx answers every request. Company names are invented."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx
from sqlalchemy import func, select

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
from kestrel.db.models import (
    DocMaster,
    DocSection,
    Opportunity,
    Org,
    Pursuit,
    ScrapeRun,
    Setting,
    Source,
    Task,
)
from kestrel.ingest.orgs import normalized_name
from kestrel.services import seen_companies as sc
from kestrel.services import source_suggestions as ss
from kestrel.services import tracks
from kestrel.web import source_view as sv
from kestrel.web.app import build_app

HX = {"HX-Request": "true"}
GH_JOBS = {
    "jobs": [
        {
            "id": 1,
            "title": "Planner",
            "absolute_url": "https://example.test/1",
            "location": {"name": "Remote"},
            "content": "x",
            "updated_at": "2026-01-01",
        }
    ]
}


# ------------------------------------------------------------------------------ Quiet (pure)
def _src(**kw) -> Source:
    base = {
        "id": 1,
        "track": "employment",
        "kind": "greenhouse",
        "name": "Brightfield Labs",
        "config": {"token": "brightfield"},
        "enabled": True,
        "consecutive_failures": 0,
        "origin": "custom",
        "last_run_at": None,
    }
    base.update(kw)
    return Source(**base)


def _r(
    status: str = "ok", fetched: int | None = 0, error: str | None = None, **counts
) -> ScrapeRun:
    c: dict = {"new": 0, "errors": 0, **counts}
    if fetched is not None:
        c["fetched"] = fetched
    return ScrapeRun(source_id=1, status=status, counts=c, error=error)


def test_four_clean_empty_checks_are_not_quiet_and_five_are():
    assert sv.QUIET_RUNS == 5
    assert sv.quiet_note(_src(), [_r()] * 4 + [_r(fetched=3)]) == ""
    assert sv.quiet_note(_src(), [_r()] * 5 + [_r(fetched=3)]) == (
        "Found nothing in the last 5 checks."
    )
    assert sv.quiet_note(_src(), [_r()] * 7) == "Found nothing in the last 7 checks."


@pytest.mark.parametrize(
    "breaker",
    [
        _r(status="failed", error="boom"),
        _r(status="partial", error="part of it"),
        _r(status="partial"),
        _r(error="something went wrong"),  # ok with error text is not clean
        _r(errors=2),  # postings that could not be saved
        _r(error_code="SRC-010"),  # a stored problem code
        _r(fetched=None),  # an old row with no found count: unknown
        _r(fetched=4),  # it found roles
    ],
    ids=[
        "failed",
        "partial-error",
        "partial",
        "ok-with-error",
        "posting-errors",
        "code",
        "no-count",
        "found-some",
    ],
)
def test_a_check_that_is_not_clean_and_empty_ends_the_count(breaker):
    # The newest four are clean and empty, then the breaker, then five more clean empty checks.
    runs = [_r()] * 4 + [breaker] + [_r()] * 5
    assert sv.quiet_note(_src(), runs) == ""
    # The same break as the newest check: the count starts again from nothing.
    assert sv.quiet_note(_src(), [breaker] + [_r()] * 9) == ""


def test_a_check_still_running_neither_counts_nor_breaks_the_count():
    runs = [ScrapeRun(source_id=1, status="running", counts={})] + [_r()] * 5
    assert sv.quiet_note(_src(), runs) == "Found nothing in the last 5 checks."


def test_a_source_that_is_off_or_a_search_of_always_empty_boards_is_never_quiet():
    assert sv.quiet_note(_src(enabled=False), [_r()] * 6) == ""
    always = _src(
        kind="jobspy", config={"search_term": "planner", "site_name": ["zip_recruiter", "google"]}
    )
    assert sv.quiet_note(always, [_r()] * 6) == ""
    mixed = _src(
        kind="jobspy", config={"search_term": "planner", "site_name": ["indeed", "zip_recruiter"]}
    )
    assert sv.quiet_note(mixed, [_r()] * 6) == "Found nothing in the last 6 checks."


def test_the_always_empty_sites_are_the_ones_the_add_a_search_sheet_says_find_nothing():
    from kestrel.web.pages.sources_ui import BOARDS

    assert sv.ALWAYS_EMPTY_SITES == {site for site, _l, why in BOARDS if why}


def test_a_quiet_source_keeps_its_healthy_pill_its_switch_and_its_tile_count():
    views = [sv.build_view(_src(), [_r()] * 6)]
    v = views[0]
    assert v.quiet == "Found nothing in the last 6 checks." and v.quiet_label == "Quiet"
    assert (v.health, v.health_label, v.tone, v.reason) == ("g", "Healthy", "good", "")
    assert v.enabled is True
    assert sv.grade(_src(), [_r()] * 6, None) == ("g", "", "")
    assert sv.health_counts(views) == {"g": 1, "w": 0, "b": 0}


# ------------------------------------------------------------------------- database fixtures
@pytest.fixture(autouse=True)
def _fresh():
    tracks.forget_cache()
    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    migrate.run_migrations()
    forget_engine()
    yield
    tracks.forget_cache()
    asyncio.run(reset_engine())


def _run(coro):
    async def wrap():
        try:
            return await coro
        finally:
            await reset_engine()

    return asyncio.run(wrap())


def _client():
    from fastapi.testclient import TestClient

    return TestClient(
        build_app(worker=False), base_url="http://127.0.0.1", client=("127.0.0.1", 12345)
    )


def _roles(
    org: str,
    n: int,
    *,
    track: str = "employment",
    copies: int = 0,
    hidden: bool = False,
    pursued: bool = False,
) -> None:
    async def go():
        async with get_sessionmaker()() as s:
            o = Org(
                name=org,
                normalized_name=normalized_name(org),
                hidden_at="2026-01-01T00:00:00+00:00" if hidden else None,
            )
            s.add(o)
            await s.flush()
            for i in range(n):
                s.add(
                    Opportunity(
                        track=track,
                        opp_type="job",
                        external_id=f"{org}-{i}",
                        title=f"Role {i}",
                        org_name=org,
                        org_id=o.id,
                    )
                )
            for i in range(copies):
                s.add(
                    Opportunity(
                        track=track,
                        opp_type="job",
                        external_id=f"{org}-c{i}",
                        title="Copy",
                        org_name=org,
                        org_id=o.id,
                        is_canonical=False,
                    )
                )
            await s.flush()
            if pursued:
                first = (
                    await s.scalars(select(Opportunity.id).where(Opportunity.org_id == o.id))
                ).first()
                s.add(Pursuit(opportunity_id=first, track=track, status="applied"))
            await s.commit()

    _run(go())


def _add(*rows) -> None:
    async def go():
        async with get_sessionmaker()() as s:
            s.add_all(rows)
            await s.commit()

    _run(go())


def _seen(track: str = "employment", names: tuple[str, ...] = ()) -> list[dict]:
    async def go():
        async with get_sessionmaker()() as s:
            stored = list((await s.scalars(select(Source.name))).all())
            return await sc.seen_companies(s, track, stored + list(names))

    return _run(go())


def _count(model, *where) -> int:
    async def go():
        async with get_sessionmaker()() as s:
            return int(await s.scalar(select(func.count()).select_from(model).where(*where)))

    return _run(go())


# ------------------------------------------------------------------- Quiet through the runner
def test_a_board_that_answers_empty_five_times_stays_on_and_reads_quiet_on_sources():
    from kestrel.config import get_settings
    from kestrel.ingest.http import HttpClient
    from kestrel.ingest.runner import run_source

    _add(
        Source(
            track="employment",
            kind="greenhouse",
            name="Brightfield Labs",
            config={"token": "brightfield"},
            enabled=True,
            origin="custom",
        )
    )

    async def five():
        sm = get_sessionmaker()
        async with HttpClient(
            user_agent=get_settings().ingest.user_agent, respect_robots=False
        ) as http:
            outs = [await run_source(sm, 1, http=http) for _ in range(5)]
        async with sm() as s:
            return outs, await s.get(Source, 1)

    with respx.mock(assert_all_called=False) as mock:
        mock.route().mock(return_value=httpx.Response(200, json={"jobs": []}))
        outs, src = _run(five())
    assert [o.status for o in outs] == ["ok"] * 5
    assert src.enabled is True and src.consecutive_failures == 0
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        body = c.get("/sources").text
    assert mock.calls.call_count == 0
    row = body.split('id="src-row-1"')[1].split('data-testid="source-details"')[0]
    assert 'data-health="g"' in row and "Healthy</span>" in row
    assert 'data-testid="quiet-tag">Quiet<' in row
    assert "Found nothing in the last 5 checks." in row
    assert 'data-testid="source-switch" checked' in row


# ----------------------------------------------------------------- the seen list: local only
def test_the_list_is_built_only_from_roles_already_stored_and_says_how_many():
    _roles("Brightfield Labs", 4)
    _roles("Copperline Works", 3, copies=5)  # copies are not counted twice
    _roles("Duskwater Supply", 2, copies=4)  # 2 roles: below the line
    _roles("Emberly Studio", 5, hidden=True)  # a hidden company is never suggested
    _roles("Fernhollow Group", 5, pursued=True)  # on Suggested companies already
    _roles("Glimmerset Inc", 6)  # covered by a source below
    _roles("Harborlight Co", 6, track="consulting")
    rows = _seen(names=("Glimmerset",))
    assert [(r["name"], r["roles"], r["note"], r["state"]) for r in rows] == [
        ("Brightfield Labs", 4, "Seen in 4 roles", "new"),
        ("Copperline Works", 3, "Seen in 3 roles", "new"),
    ]
    assert _seen(track="consulting") == []


def test_a_dismissed_company_is_not_listed_again():
    _roles("Brightfield Labs", 4)

    async def go():
        async with get_sessionmaker()() as s:
            await ss.dismiss(s, "employment", "Brightfield Labs")
            await s.commit()

    _run(go())
    assert _seen() == []


def test_showing_the_page_sends_nothing_queues_nothing_and_adds_nothing():
    _roles("Brightfield Labs", 4)
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        mock.route().mock(return_value=httpx.Response(200, json=GH_JOBS))
        body = c.get("/sources").text
        c.get("/sources/list", headers=HX)
        calls = mock.calls.call_count
    assert calls == 0
    assert 'data-testid="group-seen"' in body and "Seen in 4 roles" in body
    assert 'data-testid="seen-follow"' in body
    assert _count(Task) == 0
    assert _count(Source) == 0
    assert _seen()[0]["state"] == "new"


# --------------------------------------------------------------------- Follow, then Yes
def test_follow_runs_the_existing_lookup_for_that_company_only_and_adds_nothing(monkeypatch):
    _roles("Brightfield Labs", 4)
    _roles("Copperline Works", 3)
    asked: list[tuple[str, str]] = []
    real = ss.check_company

    async def spy(name, track="employment", *, http=None):
        asked.append((name, track))
        return await real(name, track, http=http)

    monkeypatch.setattr(ss, "check_company", spy)
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        mock.route(host="boards-api.greenhouse.io").mock(
            return_value=httpx.Response(200, json=GH_JOBS)
        )
        mock.route().mock(return_value=httpx.Response(404))
        r = c.post("/sources/seen/follow", data={"name": "Brightfield Labs"}, headers=HX)
        sent = [str(call.request.url) for call in mock.calls]
    assert asked == [("Brightfield Labs", "employment")]
    assert sent and all("brightfield" in u for u in sent)
    assert _count(Source) == 0
    assert 'data-testid="seen-confirm"' in r.text and "Found on Greenhouse" in r.text
    states = {row["name"]: row["state"] for row in _seen()}
    assert states == {"Brightfield Labs": "found", "Copperline Works": "new"}


def test_yes_follow_adds_the_found_board_and_sends_no_request():
    _roles("Brightfield Labs", 4)
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        mock.route(host="boards-api.greenhouse.io").mock(
            return_value=httpx.Response(200, json=GH_JOBS)
        )
        mock.route().mock(return_value=httpx.Response(404))
        c.post("/sources/seen/follow", data={"name": "Brightfield Labs"}, headers=HX)
        before = mock.calls.call_count
        r = c.post("/sources/seen/confirm", data={"name": "Brightfield Labs"}, headers=HX)
        after = mock.calls.call_count
    assert before > 0 and after == before
    assert "Following Brightfield Labs" in r.headers["HX-Trigger"]
    assert _count(Source, Source.origin == "suggested", Source.kind == "greenhouse") == 1
    assert _seen() == []  # covered now


def test_yes_before_follow_adds_nothing_and_sends_nothing():
    _roles("Brightfield Labs", 4)
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        mock.route().mock(return_value=httpx.Response(200, json=GH_JOBS))
        r = c.post("/sources/seen/confirm", data={"name": "Brightfield Labs"}, headers=HX)
        calls = mock.calls.call_count
    assert calls == 0 and _count(Source) == 0
    assert "Nothing was added" in r.headers["HX-Trigger"]


def test_follow_for_a_company_the_list_does_not_offer_sends_nothing(monkeypatch):
    _roles("Duskwater Supply", 2)  # below the line, so not offered
    asked: list[str] = []

    async def spy(name, track="employment", *, http=None):
        asked.append(name)
        return "found"

    monkeypatch.setattr(ss, "check_company", spy)
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        mock.route().mock(return_value=httpx.Response(200, json=GH_JOBS))
        c.post("/sources/seen/follow", data={"name": "Duskwater Supply"}, headers=HX)
        c.post("/sources/seen/follow", data={"name": "Anything Typed Here"}, headers=HX)
        calls = mock.calls.call_count
    assert asked == [] and calls == 0 and _count(Source) == 0


# ------------------------------------------------------------------------ Confidential mode
def _employer(label: str) -> None:
    async def go():
        async with get_sessionmaker()() as s:
            master = DocMaster(track="employment", name="Resume", doc_kind="resume")
            s.add(master)
            await s.flush()
            s.add(
                DocSection(
                    doc_master_id=master.id,
                    section_kind="experience",
                    sort_order=0,
                    org_label=label,
                    org_label_redacted="A logistics firm",
                )
            )
            await s.commit()

    _run(go())


def _confidential() -> None:
    _add(Setting(key="confidential_mode", value=True))


def test_confidential_mode_never_lists_or_follows_the_current_employer(monkeypatch):
    from kestrel.docs.current_employer import load_employer_map

    _roles("Brightfield Labs", 4)
    _roles("Copperline Works", 5)
    _employer("Copperline Works")
    _confidential()

    async def has_map():
        async with get_sessionmaker()() as s:
            return bool(await load_employer_map(s))

    assert _run(has_map())  # precondition: Kestrel knows the employer
    assert [r["name"] for r in _seen()] == ["Brightfield Labs"]
    asked: list[str] = []

    async def spy(name, track="employment", *, http=None):
        asked.append(name)
        return "found"

    monkeypatch.setattr(ss, "check_company", spy)
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        mock.route().mock(return_value=httpx.Response(200, json=GH_JOBS))
        body = c.get("/sources").text
        c.post("/sources/seen/follow", data={"name": "Copperline Works"}, headers=HX)
        calls = mock.calls.call_count
    assert "Copperline" not in body.split('data-testid="group-seen"')[1].split("</section>")[0]
    assert asked == [] and calls == 0


def test_confidential_mode_with_no_employer_known_lists_nothing():
    _roles("Brightfield Labs", 4)
    _confidential()
    assert _seen() == []
    with _client() as c:
        body = c.get("/sources").text
    assert 'data-testid="group-seen"' not in body


def test_the_row_text_and_the_send_line_are_the_ones_the_owner_signs_off():
    assert sc.TITLE == "Companies you keep seeing"
    assert "sends the company name to Greenhouse, Lever, Ashby and SmartRecruiters" in sc.NOTE
    assert "Nothing is followed until you say yes." in sc.NOTE
    assert sc.seen_words(1) == "Seen in 1 role" and sc.seen_words(3) == "Seen in 3 roles"


def test_two_yes_presses_at_once_follow_the_company_once(monkeypatch):
    """A double click or two tabs: two Yes, follow requests pass the duplicate check together.
    The second must end as "already one of your sources", never a second row. Each request is
    held just after its check until the other has checked too, or for at most hold_s when the
    other cannot (the fix makes the second wait for the first's write lock, so it checks only
    after the first committed)."""
    from kestrel.web.pages import sources_ui

    _roles("Brightfield Labs", 4)

    async def remember():
        async with get_sessionmaker()() as s:
            await ss.record_board_lookup(
                s, "Brightfield Labs", found=True, platform="Greenhouse", jobs=1,
                kind="greenhouse", config={"token": "brightfield"}, company="Brightfield Labs")
            await s.commit()

    _run(remember())
    hold_s = 1.0
    arrived: list[int] = []
    real = sources_ui._existing

    async def held(session, spec):
        found = await real(session, spec)  # the check runs, then waits for the other press
        arrived.append(1)
        for _ in range(int(hold_s / 0.02)):
            if len(arrived) >= 2:
                break
            await asyncio.sleep(0.02)
        return found

    monkeypatch.setattr(sources_ui, "_existing", held)

    async def both():
        app = build_app(worker=False)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
                press = {"data": {"name": "Brightfield Labs"}, "headers": HX}
                got = await asyncio.gather(c.post("/sources/seen/confirm", **press),
                                           c.post("/sources/seen/confirm", **press))
            return [r.headers.get("HX-Trigger", "") for r in got]
        finally:
            await reset_engine()

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="boards-api.greenhouse.io").mock(
            return_value=httpx.Response(200, json=GH_JOBS))
        replies = asyncio.run(both())
        calls = mock.calls.call_count
    assert calls == 0
    assert _count(Source, Source.origin == "suggested") == 1
    assert sum("Following Brightfield Labs" in r for r in replies) == 1, replies
    assert sum("already one of your sources" in r for r in replies) == 1, replies


def test_a_second_yes_after_the_first_finished_says_it_is_already_a_source():
    _roles("Brightfield Labs", 4)

    async def remember():
        async with get_sessionmaker()() as s:
            await ss.record_board_lookup(
                s, "Brightfield Labs", found=True, platform="Greenhouse", jobs=1,
                kind="greenhouse", config={"token": "brightfield"}, company="Brightfield Labs")
            await s.commit()

    _run(remember())
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        first = c.post("/sources/seen/confirm", data={"name": "Brightfield Labs"}, headers=HX)
        second = c.post("/sources/seen/confirm", data={"name": "Brightfield Labs"}, headers=HX)
        calls = mock.calls.call_count
    assert calls == 0
    assert "Following Brightfield Labs" in first.headers["HX-Trigger"]
    assert "already one of your sources" in second.headers["HX-Trigger"]
    assert _count(Source) == 1


def test_a_coded_problem_row_links_its_code_while_a_quiet_row_keeps_its_own_line():
    """After #174G (D-ERR-987): the problem line of a source row shows its code through
    errors.code_tag, a link to the code's Help entry, and the Quiet row beside it keeps its tag
    and its own sentence with no code."""
    _add(
        Source(id=1, track="employment", kind="greenhouse", name="Brightfield Labs",
               config={"token": "brightfield"}, enabled=True, origin="custom"),
        Source(id=2, track="employment", kind="lever", name="Copperline Works",
               config={"company": "copperline"}, enabled=True, origin="custom",
               consecutive_failures=1),
    )
    _add(
        *[ScrapeRun(source_id=1, status="ok", counts={"fetched": 0, "new": 0, "errors": 0},
                    started_at=f"2026-11-0{i}T00:00:00+00:00") for i in range(1, 6)],
        ScrapeRun(source_id=2, status="failed", error="AdapterError: HTTP 404 Not Found",
                  counts={"error_code": "SRC-008"}, started_at="2026-11-05T00:00:00+00:00"),
    )
    with respx.mock(assert_all_called=False) as mock, _client() as c:
        body = c.get("/sources").text
    assert mock.calls.call_count == 0
    coded = body.split('id="src-row-2"')[1].split('data-testid="source-details"')[0]
    quiet = body.split('id="src-row-1"')[1].split('data-testid="source-details"')[0]
    assert 'data-testid="source-code" href="/help#src-008">Code SRC-008</a>' in coded
    assert 'class="src-code k-code-link"' in coded
    assert 'data-testid="quiet-tag">Quiet<' not in coded
    assert 'data-testid="quiet-tag">Quiet<' in quiet
    assert 'data-testid="source-quiet">Found nothing in the last 5 checks.<' in quiet
    assert "source-code" not in quiet

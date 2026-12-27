"""The role's own actions: Shortlist, Research, Find contacts, Archive and Put it back, through the
Role page's routes (kestrel/web/pages/role.py). They were written for the old decision panel's
routes, which are gone (D-ARCH-40143); what they check still holds.

A throwaway engine seeds a per-test sqlite file, the cached engine is forgotten so TestClient's app
builds its own on its own loop, and post-request DB assertions open a brand-new engine (never the
cached one) to avoid the cross-loop aiosqlite trap. Research is patched, so no test reaches the
network."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine, reset_engine
from kestrel.db.models import Contact, DocMaster, Opportunity, Org, OrgResearch, Pursuit

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _wipe_db() -> None:
    for suffix in ("", "-wal", "-shm"):
        p = paths.db_path().with_name(paths.db_path().name + suffix)
        p.unlink(missing_ok=True)


async def _seed() -> dict[str, int]:
    await reset_engine()
    _wipe_db()
    migrate.run_migrations()
    engine = make_async_engine(paths.db_path())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        org = Org(name="Beacon Robotics", normalized_name="beacon robotics")
        s.add(org)
        await s.flush()

        opp = Opportunity(
            track="employment", opp_type="job_posting", title="Head of Data",
            org_id=org.id, org_name=org.name, url="https://x/employment-1",
            stage="t2_done", ghost_score=0.1,
        )
        s.add(opp)

        consulting_opp = Opportunity(
            track="consulting", opp_type="rfp", title="Fractional CTO engagement",
            org_id=org.id, org_name=org.name, url="https://x/consulting-1",
            stage="t2_done", ghost_score=0.1,
        )
        s.add(consulting_opp)

        master = DocMaster(track="employment", name="Standard Resume", doc_kind="resume")
        s.add(master)

        await s.commit()
        ids = {
            "org_id": org.id,
            "opp_id": opp.id,
            "consulting_opp_id": consulting_opp.id,
            "master_id": master.id,
        }
    await engine.dispose()
    forget_engine()  # TestClient builds its own engine on its own loop
    return ids


async def _pursuit(opp_id: int) -> Pursuit | None:
    engine = make_async_engine(paths.db_path())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        row = (
            await s.execute(select(Pursuit).where(Pursuit.opportunity_id == opp_id))
        ).scalar_one_or_none()
    await engine.dispose()
    return row


async def _pursuit_count(opp_id: int) -> int:
    engine = make_async_engine(paths.db_path())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        n = (
            await s.execute(
                select(func.count()).select_from(Pursuit).where(Pursuit.opportunity_id == opp_id)
            )
        ).scalar_one()
    await engine.dispose()
    return n


async def _archived_at(opp_id: int) -> str | None:
    engine = make_async_engine(paths.db_path())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
    await engine.dispose()
    return opp.archived_at if opp else None


def _client() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False))


def _said(r) -> str:
    """The sentence the toast shows for an action."""
    return json.loads(r.headers["HX-Trigger"])["k-toast"]["message"]


# ============================================================================ 1. Shortlist
def test_shortlist_creates_pursuit_and_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = asyncio.run(_seed())
    with _client() as c:
        r1 = c.post(f"/opportunities/{ids['opp_id']}/role/shortlist")
        assert r1.status_code == 200
        assert "Shortlisted." in _said(r1)

        r2 = c.post(f"/opportunities/{ids['opp_id']}/role/shortlist")  # second click: no duplicate
        assert r2.status_code == 200
        assert "Already on your shortlist" in _said(r2)

    assert asyncio.run(_pursuit_count(ids["opp_id"])) == 1
    row = asyncio.run(_pursuit(ids["opp_id"]))
    assert row is not None
    assert row.track == "employment"
    assert row.status == "shortlisted"


def test_the_role_page_offers_an_applied_on_date_defaulting_to_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#129: the role actions panel offers a date for "I applied" (defaulting to and capped at
    today) instead of always forcing today."""
    from datetime import date

    ids = asyncio.run(_seed())
    with _client() as c:
        html = c.get(f"/opportunities/{ids['opp_id']}/role/side").text
    assert 'name="applied_on"' in html and 'data-testid="applied-on-date"' in html
    today = date.today().isoformat()
    assert f'value="{today}"' in html and f'max="{today}"' in html


def test_shortlist_uses_the_consulting_track_status_not_employment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PURSUIT_STATUS differs per track; the route must look up the track's own first status
    rather than assuming the employment value applies everywhere."""
    from kestrel.db.enums import PURSUIT_STATUS

    ids = asyncio.run(_seed())
    with _client() as c:
        r = c.post(f"/opportunities/{ids['consulting_opp_id']}/role/shortlist")
        assert r.status_code == 200

    row = asyncio.run(_pursuit(ids["consulting_opp_id"]))
    assert row is not None
    assert row.track == "consulting"
    assert row.status == PURSUIT_STATUS["consulting"][0]


# ============================================================================ 2. Tailor


# ============================================================================ 3. Research
def test_research_queues_and_returns_without_fetching(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = asyncio.run(_seed())

    async def fake_research_org(session, client, org, *, settings, http=None, operator_paste=None):
        return OrgResearch(
            org_id=org.id, summary_md="ok",
            signals=[{"category": "hiring", "statement": "opening a new office"}],
            insufficient_sources=False,
        )

    monkeypatch.setattr(
        "kestrel.research.jobs.research_org", fake_research_org
    )
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "company"})
        assert r.status_code == 200
        assert "Queued" in _said(r) and "Organization tab" in _said(r)


def test_research_backend_failure_cannot_block_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = asyncio.run(_seed())

    async def fake_research_org(*args, **kwargs):
        raise RuntimeError("model backend unreachable")

    monkeypatch.setattr(
        "kestrel.research.jobs.research_org", fake_research_org
    )
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "company"})
        assert r.status_code == 200
        assert "Queued" in _said(r)
        assert "model backend unreachable" not in r.text + _said(r)
        assert "Research failed" not in _said(r)


def test_research_without_a_linked_org_renders_inline_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asyncio.run(_seed())
    ids2 = asyncio.run(_seed_no_org())

    async def unreachable(*args, **kwargs):
        raise AssertionError("research_org must not be called with no linked org")

    monkeypatch.setattr("kestrel.research.jobs.research_org", unreachable)
    with _client() as c:
        r = c.post(f"/opportunities/{ids2['opp_id']}/role/research", data={"kind": "company"})
        assert r.status_code == 200
        assert "No company is linked to this role yet." in _said(r)


async def _seed_no_org() -> dict[str, int]:
    engine = make_async_engine(paths.db_path())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        opp = Opportunity(
            track="employment", opp_type="job_posting", title="No Org Role",
            url="https://x/no-org", stage="t2_done", ghost_score=0.1,
        )
        s.add(opp)
        await s.commit()
        opp_id = opp.id
    await engine.dispose()
    return {"opp_id": opp_id}


# ============================================================================ 4. Find contacts
def test_find_contacts_queues_without_fetching(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = asyncio.run(_seed())

    async def fake_discover_contacts(session, client, org, excerpts, *, opportunity=None,
                                      make_drafts=True):
        return [Contact(org_id=org.id, name="Jane Doe", contact_type="hiring_manager")]

    monkeypatch.setattr(
        "kestrel.research.jobs.discover_contacts", fake_discover_contacts
    )
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "contacts"})
        assert r.status_code == 200
        assert "Queued" in _said(r) and "Organization tab" in _said(r)


def test_requests_do_not_run_or_log_model_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import structlog

    ids = asyncio.run(_seed())

    async def boom(*args, **kwargs):
        raise RuntimeError("model backend unreachable")

    monkeypatch.setattr("kestrel.research.jobs.research_org", boom)
    monkeypatch.setattr("kestrel.research.jobs.discover_contacts", boom)
    with _client() as c, structlog.testing.capture_logs() as logs:
        c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "company"})
        c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "contacts"})
    assert not any(e["event"] in ("research_failed", "find_contacts_failed") for e in logs)


def test_contact_backend_failure_cannot_block_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = asyncio.run(_seed())

    async def fake_discover_contacts(*args, **kwargs):
        raise RuntimeError("quarantined: schema mismatch")

    monkeypatch.setattr(
        "kestrel.research.jobs.discover_contacts", fake_discover_contacts
    )
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "contacts"})
        assert r.status_code == 200
        assert "Queued" in _said(r)
        assert "quarantined: schema mismatch" not in r.text + _said(r)


# ============================================================================ 5. Prep pack


# ============================================================================ 6. Archive
def test_archive_round_trips() -> None:
    ids = asyncio.run(_seed())
    with _client() as c:
        r1 = c.post(f"/opportunities/{ids['opp_id']}/role/archive")
        assert r1.status_code == 200 and "Archived." in _said(r1)
        at = asyncio.run(_archived_at(ids["opp_id"]))
        assert at

        r2 = c.post(f"/opportunities/{ids['opp_id']}/role/archive")  # idempotent second click
        assert r2.status_code == 200 and asyncio.run(_archived_at(ids["opp_id"])) == at

        for _ in range(2):  # the second click finds nothing to put back
            r3 = c.post(f"/opportunities/{ids['opp_id']}/role/put-back")
            assert r3.status_code == 200 and "Back in Pipeline." in _said(r3)

    assert asyncio.run(_archived_at(ids["opp_id"])) is None


# ============================================================================ never-500 guard
def test_unknown_opportunity_never_500s_on_any_action(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_seed())
    bogus = 999999
    with _client() as c:
        for action in ("shortlist", "research", "archive", "not-for-me", "applied"):
            r = c.post(f"/opportunities/{bogus}/role/{action}")
            assert r.status_code == 200, f"{action} -> {r.status_code}"
            assert "gone" in _said(r), f"{action} -> {r.text}"


def test_detail_page_shows_document_masters_on_first_render(monkeypatch):
    """The actions partial needs `masters`, which get_detail does not supply. Without the merge in
    routes_pages the FIRST render of every opportunity claimed there were no document masters, and
    the claim silently corrected itself as soon as the operator clicked any button. A false negative
    that repairs itself on interaction is the kind a test has to catch, because a human clicks
    before they read."""
    ids = asyncio.run(_seed())  # seeds one active employment DocMaster
    with _client() as c:
        r = c.get(f"/opportunities/{ids['opp_id']}")
    assert r.status_code == 200
    assert "No active document masters" not in r.text
    with _client() as c:
        c.post(f"/opportunities/{ids['opp_id']}/role/shortlist")
        tab = c.get(f"/opportunities/{ids['opp_id']}/tab/documents")
    assert "/renders/new?master_id=" in tab.text


def test_detail_page_keeps_confidential_redaction_after_the_actions_merge(monkeypatch):
    """The actions context deliberately does NOT return opp/org. Merging those in would overwrite
    the rows the detail route has already redacted for confidential mode and put the real employer
    name back on the page, which is a privacy regression rather than a cosmetic one."""
    from kestrel.web.pages.opportunity_actions import action_context

    ids = asyncio.run(_seed())

    async def _keys():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            ctx = await action_context(s, ids["opp_id"])
        await engine.dispose()
        return set(ctx)

    keys = asyncio.run(_keys())
    assert keys == {"pursuit", "pursuit_column", "masters"}
    assert not keys & {"opp", "org"}


def test_archived_opportunities_leave_the_active_pipeline(monkeypatch):
    """Archive promises "hidden from the active pipeline". Filtering only the list query would
    leave archived items still flowing through Tier 0 into the tiers, burning LLM calls on work the
    operator explicitly set aside. Today's half is in test_today.py (worth_a_look skips them)."""
    import inspect

    from kestrel.pipeline import tier0

    assert "archived_at.is_(None)" in inspect.getsource(tier0.run_tier0_batch), (
        "Tier 0 still sweeps archived opportunities"
    )


def test_research_action_leaves_the_shared_service_to_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = asyncio.run(_seed())
    seen: list[str] = []

    import kestrel.services.org_research as svc

    real = svc.run_org_research

    async def spy(session, org, **kw):
        seen.append(org.name)
        return await real(session, org, **kw)

    monkeypatch.setattr("kestrel.services.org_research.run_org_research", spy)

    async def fake_research_org(session, client, org, *, settings, http=None, operator_paste=None):
        return OrgResearch(org_id=org.id, summary_md=None, signals=[], insufficient_sources=True)

    monkeypatch.setattr("kestrel.research.jobs.research_org", fake_research_org)
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "company"})
        assert r.status_code == 200
        assert "Queued" in _said(r)
    assert seen == []


def test_research_that_cannot_be_queued_shows_kestrels_sentence_not_the_errors_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kestrel.research import jobs

    ids = asyncio.run(_seed())

    async def _refuses(*args, **kwargs):
        raise ValueError("1 validation error for Settings: value 'invented-stored-value'")

    monkeypatch.setattr(jobs, "enqueue", _refuses)
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "company"})
    assert r.status_code == 200
    assert "invented-stored-value" not in r.text + _said(r) and "validation error" not in _said(r)
    assert jobs.ENQUEUE_FALLBACK in _said(r)


def test_research_refused_for_a_missing_company_says_so_in_kestrels_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role whose company record is gone (its link still set): the real queue refuses it, and
    its own sentence reaches the page word for word."""
    import sqlite3

    ids = asyncio.run(_seed())
    forget_engine()
    con = sqlite3.connect(paths.db_path())
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("DELETE FROM org WHERE id = (SELECT org_id FROM opportunity WHERE id = ?)",
                    (ids["opp_id"],))
        con.commit()
    finally:
        con.close()
    with _client() as c:
        r = c.post(f"/opportunities/{ids['opp_id']}/role/research", data={"kind": "company"})
    assert r.status_code == 200
    assert "No company is linked to this role yet." in _said(r)

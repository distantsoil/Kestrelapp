"""GATE (Phase 6): drive the real review UI in a browser. Seed fixture data, load /opportunities,
filter, open a detail, submit an override, and confirm the verdict_override row exists and the UI
reflects it — with no uncaught JS errors on any page.

The server runs on its own thread/loop with the app-wide engine; this test seeds and verifies with
its OWN throwaway engine against the same WAL database file, so no engine is shared across loops
(the cross-loop aiosqlite trap). Skips cleanly if Edge/Playwright cannot launch (e.g. cloud CI)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.base import iso
from kestrel.db.engine import make_async_engine, reset_engine
from kestrel.db.models import Evaluation, Opportunity, Org, Source, VerdictOverride
from kestrel.web import queries
from kestrel.web.serve import running_server  # at import, so a frozen test clock reaches it
from tests import today_seed
from tests.browser import launch_sync

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _wipe_db() -> None:
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)


async def _seed(first_seen_at: str) -> int:
    await reset_engine()  # release any cached app engine so the server creates its own on its loop
    _wipe_db()  # fresh db: _isolate_data_home gives this test its OWN app-db file (function-scoped)
    migrate.run_migrations()
    engine = make_async_engine(paths.db_path())
    from sqlalchemy.ext.asyncio import async_sessionmaker

    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        org = Org(name="Acme Corp", normalized_name="acme corp", sector="technology")
        src = Source(track="employment", kind="greenhouse", name="board", enabled=True)
        s.add_all([org, src])
        await s.flush()
        opp = Opportunity(
            track="employment", opp_type="job_posting", org_id=org.id, source_id=src.id,
            title="VP of Information Technology", org_name="Acme Corp", url="https://x/1",
            description_md="Own IT strategy and security for a services firm.", stage="t2_done",
            ghost_score=0.1, comp_min=200000, comp_max=250000, comp_currency="USD",
            comp_interval="year", first_seen_at=first_seen_at,
        )
        s.add(opp)
        await s.flush()
        opp_id = opp.id
        s.add(
            Evaluation(
                opportunity_id=opp.id, tier=2, track="employment", verdict="apply",
                verdict_model="apply", score=4.3, weighted_score=4.2, needs_review=False,
                dimensions={"role_fit": {"score": 4.5, "why": "strong ownership"},
                            "domain_match": {"score": 4.0, "why": "good overlap"}},
                blocks={"a_role_summary": {"what_this_actually_is": "A real IT leadership role."}},
                blockers=[], legitimacy={"status": "clean", "signals": []},
            )
        )
        await s.commit()
    await engine.dispose()
    return opp_id


async def _override_count(opp_id: int) -> int:
    engine = make_async_engine(paths.db_path())
    from sqlalchemy.ext.asyncio import async_sessionmaker

    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        n = (
            await s.execute(
                select(func.count())
                .select_from(VerdictOverride)
                .where(VerdictOverride.opportunity_id == opp_id)
            )
        ).scalar_one()
    await engine.dispose()
    return n


def test_review_ui_end_to_end(monkeypatch):
    from playwright.sync_api import sync_playwright

    # The role is found today, so Your call leaves it out (step 2: today's roles wait in Top
    # matches, queries.needs_decision_clause). Its first_seen_at is set here, an hour into the
    # local day the app's "new today" cut is pinned to, so a test that crosses local midnight
    # keeps the same day (D-TEST-880 pattern; D-TEST-TBD-122-1).
    today_seed.pin_today(monkeypatch)
    day_start = datetime.fromisoformat(queries.local_day_start_iso())
    opp_id = asyncio.run(_seed(iso(day_start + timedelta(hours=1))))

    with running_server(worker=False) as base:
        with sync_playwright() as p:
            browser = launch_sync(p)
            page = browser.new_page()
            errors: list[str] = []

            def _console(m):
                if m.type == "error":
                    errors.append(f"console:{m.text}")

            page.on("console", _console)
            page.on("pageerror", lambda e: errors.append(f"pageerror:{e}"))

            # 1. the triage list shows the seeded opportunity as a row with its fit pill
            page.goto(f"{base}/opportunities")
            page.wait_for_selector("text=VP of Information Technology")
            assert page.is_visible(f"#row-{opp_id} [data-fit]")

            # 2. a chip narrows server-side (Your call removes it; clicking again restores)
            page.click("[data-chip=needs_review]")
            page.wait_for_selector("text=Nothing matches these filters")
            page.click("[data-chip=needs_review]")
            page.wait_for_selector("text=VP of Information Technology")

            # 3. a row click slides the panel in, with its own URL, the ring and the footer
            page.click(f"#row-{opp_id} .pl-title__t")
            page.wait_for_selector("#pl-panel.is-open [data-kind=role]")
            assert "of 5" in page.get_attribute("#pl-panel .pl-ring", "aria-label")
            assert "A real IT leadership role." in page.inner_text("#pl-panel")  # the summary
            assert page.is_visible("[data-testid=panel-shortlist]")
            assert page.is_visible("[data-testid=panel-not-for-me]")
            assert f"open={opp_id}" in page.url

            # 4. Shortlist: the panel and the row both change, and the agree label lands
            page.click("[data-testid=panel-shortlist]")
            page.wait_for_selector("[data-testid=panel-on-list]")
            page.wait_for_selector(f"#row-{opp_id} [data-testid=on-shortlist]")
            assert "On my shortlist" in page.inner_text(f"#row-{opp_id} [data-testid=on-shortlist]")

            # 5. the full page is one click away
            page.click("[data-testid=panel-open]")
            page.wait_for_url(f"**/opportunities/{opp_id}")

            browser.close()

    # 5. the agree label from Add to my list exists, and the UI reflected it (above)
    assert asyncio.run(_override_count(opp_id)) == 1
    assert errors == [], f"JS errors on page: {errors}"

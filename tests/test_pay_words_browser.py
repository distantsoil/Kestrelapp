"""Pay with one stated end says which end it is, on the Roles list and the role page, in Chromium
and WebKit, light, dark and 390 wide. Set KESTREL_LIVE_BROWSER=1. Invented roles."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import Opportunity, Org, Source
from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_role_id_search import _fresh

pytestmark = [
    pytest.mark.usefixtures("_isolate_data_home"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

# WebKit stands in for the macOS and Linux windows; the Windows window is Edge.
_ENGINES = ["chromium"] if sys.platform == "win32" else ["chromium", "webkit"]
_PAY = {
    "Kiln Planner": (85_000.0, None, "$85,000 or more"),
    "Rivet Counter": (None, 90_000.0, "$90,000 or less"),
    "Quarry Clerk": (85_000.0, 90_000.0, "$85,000 to $90,000"),
}


async def _seed() -> dict[str, int]:
    engine = make_async_engine(paths.db_path())
    async with async_sessionmaker(engine)() as s:
        src = Source(track="employment", kind="greenhouse", name="b", enabled=True)
        org = Org(name="Marlowe Ironworks", normalized_name="marlowe ironworks")
        s.add_all([src, org])
        await s.flush()
        rows = [
            Opportunity(track="employment", opp_type="job_posting", org_id=org.id,
                        source_id=src.id, title=title, org_name=org.name,
                        url=f"https://x.invalid/{i}", stage="t1_pass", comp_min=lo, comp_max=hi,
                        comp_currency="USD", comp_currency_known=True, comp_interval="year",
                        comp_interval_known=True, comp_source="parsed")
            for i, (title, (lo, hi, _)) in enumerate(_PAY.items())
        ]
        s.add_all(rows)
        await s.flush()
        ids = {r.title: r.id for r in rows}
        await s.commit()
    await engine.dispose()
    forget_engine()
    return ids


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 390)])
@pytest.mark.parametrize("engine", _ENGINES)
def test_one_stated_end_of_the_pay_is_named(engine, theme, width):
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    _fresh()
    ids = asyncio.run(_seed())
    out = os.environ.get("KESTREL_SHOTS")
    with running_server(worker=False) as base, sync_playwright() as p:
        if engine == "webkit":
            try:
                browser = p.webkit.launch()
            except PlaywrightError as exc:  # not installed here: say so, never pass silently
                pytest.skip(f"Browser unavailable: webkit ({type(exc).__name__})")
        else:
            browser = launch_sync(p)
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=theme).new_page()

        def shot(name: str) -> None:
            if out:
                page.screenshot(path=f"{out}/{name}-{engine}-{theme}-{width}.png")

        page.goto(f"{base}/opportunities?track=employment")
        page.wait_for_selector('[data-testid="pl-row"]')
        wait_for_layout(page)
        listed = page.locator("body").inner_text()
        for _, _, words in _PAY.values():
            assert words in listed
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        shot("list")
        for title, (_, _, words) in _PAY.items():
            page.goto(f"{base}/opportunities/{ids[title]}")
            wait_for_layout(page)
            assert words in page.locator("body").inner_text(), title
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            shot(title.split()[0].lower())
        browser.close()

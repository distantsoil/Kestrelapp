"""Issue #195: at phone width the role page's tab strip scrolls sideways (D-UI-934), and the
active tab is kept inside the strip's box: opening a role on its History tab at 390 shows History
(and its underline) without a swipe. Only the strip scrolls, never the page, and nothing moves on
a wide window. Light and dark.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os

import pytest

from tests import role_seed
from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_STATE_JS = """() => {
  const s = document.getElementById('rl-tabs');
  const a = s.querySelector('a.is-on');
  const sb = s.getBoundingClientRect(), ab = a.getBoundingClientRect();
  const main = document.querySelector('.k-main');
  return {inside: ab.left >= sb.left - 1 && ab.right <= sb.right + 1, tab: a.dataset.tab,
          stripScroll: s.scrollLeft,
          pageScroll: window.scrollY + (main ? main.scrollTop : 0)};
}"""


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = asyncio.run(role_seed.seed_async())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_the_active_tab_is_in_view_and_the_page_does_not_move(live, theme, width):
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": width, "height": 844}, color_scheme=theme)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/opportunities/{ids['strong']}/history")
        page.wait_for_selector("#rl-tabs a.is-on")
        wait_for_layout(page)
        st = page.evaluate(_STATE_JS)
        assert st["tab"] == "history", st
        assert st["inside"], (theme, width, st)
        assert st["pageScroll"] == 0, (theme, width, st)
        # On a wide window every tab fits, so the strip never scrolls; at 390 it must have.
        assert (st["stripScroll"] == 0) is (width >= 1280), (theme, width, st)
    finally:
        ctx.close()

"""Issue #195 cause 1: the top row's search button never shows "Search or jump to..." cut. At
phone width the Ctrl K hint is hidden and the button takes the free width; at 400 px and under it
is a round icon button whose label stays its accessible name; at 1280 the hint shows. Light and
dark, 320 to 1280. The crawl found the label cut to about 77 px under the hint on every page at
390.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests.browser import launch_sync, wait_for_app_ready, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_FIT_JS = """() => {
  const t = document.querySelector('[data-testid=search] .k-search__text');
  const k = document.querySelector('[data-testid=search] kbd');
  const kb = k.getBoundingClientRect();
  const b = document.querySelector('[data-testid=search]').getBoundingClientRect();
  return {cut: t.clientWidth > 2 && t.scrollWidth > t.clientWidth + 1, text: t.clientWidth,
          iconOnly: t.clientWidth <= 2, button: [b.width, b.height],
          kbd: getComputedStyle(k).display !== 'none' && kb.width > 0,
          wide: document.documentElement.scrollWidth > innerWidth + 1};
}"""


@pytest.fixture(scope="module")
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web.serve import running_server

    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [320, 380, 390, 420, 1280])
def test_the_search_label_is_whole(live, theme, width):
    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": 800}, color_scheme=theme)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/help")
        wait_for_app_ready(page)
        wait_for_layout(page)
        fit = page.evaluate(_FIT_JS)
        assert not fit["cut"] and not fit["wide"], (theme, width, fit)
        assert fit["kbd"] is (width > 700), (theme, width, fit)
        # Up to 400 px the button is a round icon; its label is still its accessible name.
        assert fit["iconOnly"] is (width <= 400), (theme, width, fit)
        name = page.get_by_test_id("search").evaluate(
            "b => b.querySelector('.k-search__text').textContent.trim()")
        assert name == "Search or jump to...", name
    finally:
        ctx.close()

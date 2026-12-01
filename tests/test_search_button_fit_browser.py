"""Issue #195 cause 1: the top row's search button never shows "Search or jump to..." cut. At
phone width the Ctrl K hint is hidden and the button takes the free width; at 400 px and under it
is a round icon button whose label stays its accessible name; at 1280 the hint shows. Light and
dark, 320 to 1280. The crawl found the label cut to about 77 px under the hint on every page at
390.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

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

# Tables the top row's own requests read (/status/rail, /status/counts, /notifications/bell,
# /updates/banner). Unmigrated, each answered "no such table" after seconds of traceback, and
# under -n 4 the polls never let wait_for_layout's no-.htmx-request condition hold (D-TEST-904).
_TOP_ROW_TABLES = {"task", "setting", "notification", "opportunity"}


def _served_tables() -> set[str]:
    """The tables in the database the served app reads now. It resolves paths.db_path() per
    request, and that follows this test's own data home."""
    from kestrel import paths

    db = paths.db_path()
    if not db.exists():
        return set()
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        return {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}


# Function scope, like every other *_browser.py `live` (D-TEST-904): the per-test autouse
# _isolate_data_home moves KESTREL_DATA_HOME to a new empty home after a module fixture has
# migrated, so a module-scoped server served an unmigrated database to every test.
@pytest.fixture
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
    missing = _TOP_ROW_TABLES - _served_tables()
    assert not missing, f"the served database is not migrated: missing {sorted(missing)}"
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
